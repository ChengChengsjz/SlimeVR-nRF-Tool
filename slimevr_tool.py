#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SlimeVR Tracker / Receiver Tool

一块窗口里完成：
  - 设备识别（Tracker 0x7692 / Receiver 0x7690），串口列表自动刷新
  - UF2 刷写（自动进 DFU -> 等 NICENANO 盘 -> 写入 -> 等重启）
  - 串口控制台 + 常用命令按钮（info / pkts / quat / pair / add / clear ...）
  - 直接调编译脚本

设计要点：
  - 串口列表每秒轮询一次。插拔设备时列表立即更新，已选端口消失会自动清除，
    不会像原来的 PowerShell 菜单那样一直沿用旧的 COM 号。
"""

import ctypes
import json
import os
import queue
import re
import subprocess
import struct
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # pragma: no cover
    serial = None

APP_NAME = "SlimeVR Tracker/Receiver Tool"
APP_VERSION = "1.0"

VID_SLIMEVR = 0x1209
PID_TRACKER = 0x7692
PID_RECEIVER = 0x7690
UF2_VOLUME_LABEL = "NICENANO"
BAUD = 115200

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

TRACKER_COMMANDS = [
    ("Info", "info"),
    ("包计数", "pkts"),
    ("四元数", "quat"),
    ("Uptime", "uptime"),
    ("自检", "selftest"),
    ("硬件诊断", "diag"),
    ("引脚自检", "pintest"),
    ("进入配对", "pair"),
    ("重启", "reboot"),
    ("进入 DFU", "dfu"),
]

RECEIVER_COMMANDS = [
    ("Info", "info"),
    ("已配对列表", "list"),
    ("Uptime", "uptime"),
    ("重启", "reboot"),
    ("进入 DFU", "dfu"),
    ("清空配对", "clear"),
]


# --------------------------------------------------------------------------
# 路径
# --------------------------------------------------------------------------
def app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


CONFIG_NAME = "tool.config.json"


def read_tool_config() -> dict:
    """读取工具目录下的 tool.config.json（可配置 firmwareRoot 等）。"""
    path = os.path.join(app_dir(), CONFIG_NAME)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8-sig") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def save_tool_config(fw_root: str) -> bool:
    """把 firmwareRoot 写回 tool.config.json（保留其它键）。"""
    path = os.path.join(app_dir(), CONFIG_NAME)
    cfg = read_tool_config()
    cfg["firmwareRoot"] = fw_root
    cfg.setdefault("_comment", "固件仓库根目录（绝对路径）。可用环境变量 SLIMEVR_FW_ROOT 覆盖。")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        return True
    except Exception:
        return False


def find_cc_root() -> str:
    """定位固件仓库根目录（含 SlimeVR-Tracker-nRF 与 build 的那一层）。

    优先级：环境变量 SLIMEVR_FW_ROOT > tool.config.json 的 firmwareRoot >
    自身/上级目录自动探测。
    """
    env = os.environ.get("SLIMEVR_FW_ROOT", "").strip()
    if env and os.path.isdir(env):
        return os.path.abspath(env)

    cfg = read_tool_config()
    fw = str(cfg.get("firmwareRoot", "")).strip()
    if fw:
        if not os.path.isabs(fw):
            fw = os.path.abspath(os.path.join(app_dir(), fw))
        if os.path.isdir(fw):
            return fw

    here = app_dir()
    # 只认同一个标志：固件仓库根目录下必有应用目录 SlimeVR-Tracker-nRF。
    # 不用 "有 build 目录" 这种弱判据——工具自己的 build/（PyInstaller 产物）
    # 会命中，最后拼出 .../build/build 这种错路径。
    cand = here
    for _ in range(6):
        if os.path.isdir(os.path.join(cand, "SlimeVR-Tracker-nRF")):
            return cand
        parent = os.path.dirname(cand)
        if parent == cand:
            break
        cand = parent
    return here


# --------------------------------------------------------------------------
# 卷 / 串口探测
# --------------------------------------------------------------------------
def _volume_label(root):
    buf = ctypes.create_unicode_buffer(261)
    try:
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            root, buf, 261, None, None, None, None, 0
        )
    except OSError:
        return ""
    return buf.value.upper() if ok else ""


def find_uf2_volume():
    """找出处于 UF2 引导模式的盘，返回盘根（如 'F:\\'），没有则 None。

    不能只认 NICENANO：不同厂家的 NICE!NANO 克隆用各自卷标，例如
    DXNICEBOOT。所以优先匹配已知卷标，再退化为"根目录同时有
    INFO_UF2.TXT 和 INDEX.HTM"的通用判定。
    """
    known = {UF2_VOLUME_LABEL, "DXNICEBOOT", "NICENANO", "NRF52840", "UF2BOOT"}
    fallback = None
    for code in range(ord("A"), ord("Z") + 1):
        root = "%s:\\" % chr(code)
        if not os.path.exists(root):
            continue
        label = _volume_label(root)
        if label in known:
            return root
        if fallback is None:
            try:
                if (os.path.isfile(os.path.join(root, "INFO_UF2.TXT"))
                        and os.path.isfile(os.path.join(root, "INDEX.HTM"))):
                    fallback = root
            except OSError:
                pass
    return fallback


def list_devices():
    """返回 [(port, kind, description, serial_number)]，kind 为 tracker/receiver/other。"""
    if serial is None:
        return []
    devices = []
    for info in serial.tools.list_ports.comports():
        vid, pid = info.vid, info.pid
        if vid == VID_SLIMEVR and pid == PID_TRACKER:
            kind = "tracker"
        elif vid == VID_SLIMEVR and pid == PID_RECEIVER:
            kind = "receiver"
        else:
            kind = "other"
        devices.append(
            (info.device, kind, info.description or "", info.serial_number or "")
        )
    devices.sort(key=lambda d: (d[1] != "tracker", d[1] != "receiver", d[0]))
    return devices


# --------------------------------------------------------------------------
# 串口会话
# --------------------------------------------------------------------------
class SerialSession:
    def __init__(self, port, on_data, on_close):
        self.port = port
        self.on_data = on_data
        self.on_close = on_close
        self._ser = None
        self._stop = threading.Event()
        self._thread = None

    def open(self):
        self._ser = serial.Serial(self.port, BAUD, timeout=0.15, write_timeout=1.0)
        try:
            self._ser.dtr = True
        except Exception:
            pass
        self._stop.clear()
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _reader(self):
        while not self._stop.is_set():
            try:
                chunk = self._ser.read(4096) if self._ser else b""
            except Exception as exc:  # 端口被拔掉
                if not self._stop.is_set():
                    self.on_close("串口读取中断: %s" % exc)
                return
            if chunk:
                self.on_data(chunk.decode("utf-8", "replace"))
            else:
                time.sleep(0.02)

    def write(self, text: str) -> bool:
        if not self._ser:
            return False
        try:
            self._ser.write(text.encode("utf-8", "replace"))
            self._ser.flush()
            return True
        except Exception:
            return False

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
        try:
            if self._ser and self._ser.is_open:
                self._ser.close()
        except Exception:
            pass
        self._ser = None

    @property
    def is_open(self):
        return self._ser is not None and self._ser.is_open




# --------------------------------------------------------------------------
# UF2 布局兼容性检查（防止把 0x1000 固件刷进 SoftDevice 布局的板子）
# --------------------------------------------------------------------------
UF2_MAGIC0 = 0x0A324655
UF2_MAGIC1 = 0x9E5D5157
UF2_SD_BASE = 0x26000  # 带 SoftDevice 的 bootloader：应用必须从这里开始


def uf2_base_addr(path):
    """读 UF2 第一块的落盘地址，识别固件的应用基址。"""
    try:
        with open(path, "rb") as fh:
            hdr = fh.read(32)
        m0, m1, _flags, addr = struct.unpack("<4I", hdr[:16])
        if m0 == UF2_MAGIC0 and m1 == UF2_MAGIC1:
            return addr
    except Exception:
        pass
    return None


def volume_app_base(root):
    """用盘里的 CURRENT.UF2（上一个应用镜像的备份）反推 bootloader 的应用基址。

    比 INFO_UF2.TXT 里的 SoftDevice 行可靠：有些 nice!nano 克隆的
    INFO_UF2.TXT 是模板残留（写着 SoftDevice: S140），实际应用仍在 0x1000。
    """
    try:
        path = os.path.join(root, "CURRENT.UF2")
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as fh:
            off = 0
            for _ in range(64):
                fh.seek(off)
                hdr = fh.read(32)
                if len(hdr) < 32:
                    return None
                m0, m1, _flags, addr = struct.unpack("<4I", hdr[:16])
                if m0 == UF2_MAGIC0 and m1 == UF2_MAGIC1 and addr:
                    return addr
                off += 512
    except Exception:
        return None
    return None


def volume_bootloader_info(root):
    """返回 (是否 SoftDevice 布局, INFO_UF2.TXT 文本)；读不到返回 (None, "")。

    注意不能只看有没有 "SoftDevice" 这个词：无 SoftDevice 的板子同样会写
    `SoftDevice: not found`，按关键词判断会把普通板子误判成 SD 布局。
    """
    try:
        info = os.path.join(root, "INFO_UF2.TXT")
        if not os.path.isfile(info):
            return None, ""
        txt = open(info, encoding="utf-8", errors="replace").read()
        m = re.search(r"SoftDevice:\s*([^\r\n]*)", txt, re.IGNORECASE)
        if not m:
            return False, txt          # 没有该字段 = 无 SoftDevice
        val = m.group(1).strip().lower()
        has_sd = bool(val) and ("not found" not in val) and (val not in ("none", "no", "-"))
        return has_sd, txt
    except Exception:
        return None, ""


def check_layout_match(uf2, root):
    """检查固件基址与目标板 bootloader 布局是否匹配。

    返回 (ok, message)。ok=False 时不要写入 —— 基址不匹配会覆盖 bootloader/
    SoftDevice 且应用不会被跳转到，表现为刷完不启动。
    """
    base = uf2_base_addr(uf2)
    if base is None:
        return True, ""

    # 优先用 CURRENT.UF2 的实际基址判断布局（最可靠）
    app_base = volume_app_base(root)
    if app_base is not None:
        wants_sd = app_base >= UF2_SD_BASE
        if wants_sd and base < UF2_SD_BASE:
            return False, ("目标板原有固件在 0x%X（SoftDevice 布局），"
                           "而该固件基址是 0x%X。请改用 -SoftDevice/-Daxiong 编译的固件。" % (app_base, base))
        if (not wants_sd) and base >= UF2_SD_BASE:
            return False, ("目标板原有固件在 0x%X（无 SoftDevice 布局），"
                           "而该固件基址是 0x%X。请改用普通固件。" % (app_base, base))
        return True, ""

    needs_sd, info = volume_bootloader_info(root)
    if needs_sd is None:
        return True, ""  # 判断不了就不拦
    if needs_sd and base < UF2_SD_BASE:
        return False, (
            "目标板是 SoftDevice 布局（%s），应用应从 0x%X 开始，"
            "而该固件基址是 0x%X。\n\n请改用 -Daxiong 编译的固件"
            "（fake-daxiong.uf2 / latest-daxiong.uf2）。"
            % (info.strip().replace("\n", " / "), UF2_SD_BASE, base))
    if (not needs_sd) and base >= UF2_SD_BASE:
        return False, (
            "目标板不是 SoftDevice 布局，而该固件基址是 0x%X。\n\n"
            "请改用不带 -daxiong 的固件。" % base)
    return True, ""

# --------------------------------------------------------------------------
# 串口强制抢占
# --------------------------------------------------------------------------
def is_admin() -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def com_pnp_instance_id(port: str) -> str:
    """返回 COMx 对应的 PnP InstanceId，用于禁用/启用该串口设备。"""
    script = (
        "Get-PnpDevice -Class Ports -ErrorAction SilentlyContinue | "
        "Where-Object { $_.FriendlyName -match '\\(%s\\)' } | "
        "Select-Object -First 1 -ExpandProperty InstanceId" % port
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return (r.stdout or "").strip()
    except Exception:
        return ""


def takeover_com(port: str):
    """禁用再启用对应的串口设备，强制打断所有占用者。

    Windows 没有用户态的"抢串口"接口，但把设备在 PnP 层禁用再启用会让
    所有持有该句柄的进程立刻失效，重新启用后端口即可被本工具打开。
    需要管理员权限。
    """
    inst = com_pnp_instance_id(port)
    if not inst:
        return False, "找不到 %s 对应的串口设备（可能已拔出）" % port
    for verb in ("Disable-PnpDevice", "Enable-PnpDevice"):
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                 "%s -InstanceId '%s' -Confirm:$false" % (verb, inst)],
                capture_output=True, text=True, timeout=40,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as exc:
            return False, "%s 调用失败: %s" % (verb, exc)
        if r.returncode != 0:
            msg = ((r.stderr or "") + (r.stdout or "")).strip()
            return False, "%s 失败: %s" % (verb, msg or "退出码 %d" % r.returncode)
        time.sleep(1.2)
    return True, inst


def relaunch_elevated(port: str) -> bool:
    """以管理员身份重新启动本 exe，执行 --takeover-port。"""
    try:
        import ctypes

        exe = sys.executable
        params = '--takeover-port %s --wait 8' % port
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
        return rc > 32
    except Exception:
        return False


# --------------------------------------------------------------------------
# 主窗口
# --------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("%s  v%s" % (APP_NAME, APP_VERSION))
        self.geometry("1180x760")
        self.minsize(980, 640)

        self.cc_root = find_cc_root()
        self.build_dir = os.path.join(self.cc_root, "build")

        self.session = None
        self.connected_port = None
        self.connected_kind = None

        self._log_queue = queue.Queue()
        self._ui_queue = queue.Queue()
        self._last_port_sig = None
        self._busy = False

        self._build_ui()
        self._refresh_firmware()
        self._refresh_ports(force=True)
        self.after(200, self._drain_queues)
        self.after(1000, self._poll_ports)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- UI ----------------
    def _build_ui(self):
        pad = dict(padx=8, pady=6)

        # 顶部：设备选择
        top = ttk.Frame(self)
        top.pack(fill="x", **pad)

        ttk.Label(top, text="设备类型:").pack(side="left")
        self.kind_var = tk.StringVar(value="tracker")
        ttk.Radiobutton(top, text="Tracker", value="tracker", variable=self.kind_var,
                        command=self._refresh_ports).pack(side="left", padx=(4, 2))
        ttk.Radiobutton(top, text="Receiver", value="receiver", variable=self.kind_var,
                        command=self._refresh_ports).pack(side="left", padx=(0, 10))
        ttk.Radiobutton(top, text="全部", value="all", variable=self.kind_var,
                        command=self._refresh_ports).pack(side="left", padx=(0, 12))

        ttk.Label(top, text="串口:").pack(side="left")
        self.port_var = tk.StringVar()
        self.port_combo = ttk.Combobox(top, textvariable=self.port_var, width=34,
                                       state="readonly", values=[])
        self.port_combo.pack(side="left", padx=(4, 6))
        ttk.Button(top, text="刷新", width=6, command=lambda: self._refresh_ports(force=True)).pack(side="left")

        self.connect_btn = ttk.Button(top, text="连接", width=8, command=self._toggle_connect)
        self.takeover_btn = ttk.Button(top, text="强制抢占", width=10,
                                        command=self._force_takeover)
        self.connect_btn.pack(side="left", padx=8)
        self.takeover_btn.pack(side="left")

        self.status_var = tk.StringVar(value="未连接")
        ttk.Label(top, textvariable=self.status_var, foreground="#0a7").pack(side="left", padx=6)

        self.count_var = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.count_var, foreground="#888").pack(side="left", padx=6)

        # 中部：左侧动作 + 右侧命令
        mid = ttk.Frame(self)
        mid.pack(fill="x", **pad)

        # 左：固件刷写
        flash_box = ttk.LabelFrame(mid, text="固件刷写（UF2）")
        flash_box.pack(side="left", fill="both", expand=True, padx=(0, 8))

        row = ttk.Frame(flash_box)
        row.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Label(row, text="固件:").pack(side="left")
        self.fw_var = tk.StringVar()
        self.fw_combo = ttk.Combobox(row, textvariable=self.fw_var, width=52, state="readonly")
        self.fw_combo.pack(side="left", padx=(4, 6), fill="x", expand=True)
        ttk.Button(row, text="浏览…", width=8, command=self._browse_fw).pack(side="left")
        ttk.Button(row, text="重扫", width=6, command=self._refresh_firmware).pack(side="left", padx=4)
        ttk.Button(row, text="设置固件目录…", width=13,
                   command=self._pick_fw_root).pack(side="left", padx=(0, 4))

        self.fw_info = tk.StringVar(value="")
        ttk.Label(flash_box, textvariable=self.fw_info, foreground="#666").pack(anchor="w", padx=10)

        row2 = ttk.Frame(flash_box)
        row2.pack(fill="x", padx=8, pady=8)
        ttk.Button(row2, text="刷入所选固件", command=self._flash_selected).pack(side="left")
        ttk.Button(row2, text="只进入 DFU", command=self._enter_dfu_only).pack(side="left", padx=6)
        ttk.Button(row2, text="打开 build 目录", command=self._open_build_dir).pack(side="left", padx=6)

        row3 = ttk.Frame(flash_box)
        row3.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(row3, text="编译正式固件", command=lambda: self._run_build("official")).pack(side="left")
        ttk.Button(row3, text="编译排障固件", command=lambda: self._run_build("fake")).pack(side="left", padx=6)

        # 右：命令
        cmd_box = ttk.LabelFrame(mid, text="设备命令")
        cmd_box.pack(side="left", fill="both", expand=False)
        self.cmd_frame = ttk.Frame(cmd_box)
        self.cmd_frame.pack(fill="both", expand=True, padx=8, pady=8)
        self._render_commands()

        # 底部：控制台
        con_box = ttk.LabelFrame(self, text="串口控制台")
        con_box.pack(fill="both", expand=True, **pad)

        self.console = tk.Text(con_box, wrap="word", height=18, bg="#101418", fg="#d6dde6",
                               insertbackground="#d6dde6", font=("Consolas", 9))
        self.console.pack(fill="both", expand=True, padx=8, pady=(8, 4))
        self.console.tag_configure("tx", foreground="#7fd1ff")
        self.console.tag_configure("sys", foreground="#8fbf6f")
        self.console.tag_configure("err", foreground="#ff8080")
        self.console.configure(state="disabled")

        bottom = ttk.Frame(con_box)
        bottom.pack(fill="x", padx=8, pady=(0, 8))
        self.input_var = tk.StringVar()
        self.entry = ttk.Entry(bottom, textvariable=self.input_var)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", lambda e: self._send_input())
        self.entry.bind("<Up>", lambda e: self._history(-1))
        self.entry.bind("<Down>", lambda e: self._history(1))
        ttk.Button(bottom, text="发送", width=8, command=self._send_input).pack(side="left", padx=6)
        ttk.Button(bottom, text="清屏", width=8, command=self._clear_console).pack(side="left")
        ttk.Button(bottom, text="保存日志", width=10, command=self._save_log).pack(side="left", padx=6)

        self._history_items = []
        self._history_idx = 0

        self._log("工作区: %s" % self.cc_root, "sys")

    def _render_commands(self):
        for child in self.cmd_frame.winfo_children():
            child.destroy()
        kind = self.kind_var.get()
        items = TRACKER_COMMANDS if kind == "tracker" else RECEIVER_COMMANDS
        for i, (label, cmd) in enumerate(items):
            btn = ttk.Button(self.cmd_frame, text=label, width=16,
                             command=lambda c=cmd: self._send_command(c))
            btn.grid(row=i // 2, column=i % 2, padx=3, pady=3, sticky="ew")

        if kind == "receiver":
            r = (len(items) + 1) // 2
            ttk.Label(self.cmd_frame, text="手动添加 tracker:").grid(
                row=r, column=0, columnspan=2, sticky="w", pady=(8, 0))
            self.add_addr_var = tk.StringVar()
            ttk.Entry(self.cmd_frame, textvariable=self.add_addr_var, width=18).grid(
                row=r + 1, column=0, sticky="ew", padx=3, pady=3)
            ttk.Button(self.cmd_frame, text="Add tracker", width=16,
                       command=self._add_tracker).grid(row=r + 1, column=1, padx=3, pady=3, sticky="ew")

    # ---------------- 日志 ----------------
    def _log(self, text, tag=None):
        self.console.configure(state="normal")
        self.console.insert("end", text if text.endswith("\n") else text + "\n", tag)
        self.console.see("end")
        self.console.configure(state="disabled")

    def _log_raw(self, text):
        if not text:
            return
        clean = ANSI_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
        self.console.configure(state="normal")
        self.console.insert("end", clean)
        self.console.see("end")
        self.console.configure(state="disabled")

    def _clear_console(self):
        self.console.configure(state="normal")
        self.console.delete("1.0", "end")
        self.console.configure(state="disabled")

    def _save_log(self):
        path = filedialog.asksaveasfilename(defaultextension=".log",
                                            filetypes=[("日志", "*.log"), ("所有文件", "*.*")])
        if not path:
            return
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(self.console.get("1.0", "end"))
        self._log("已保存日志: %s" % path, "sys")

    # ---------------- 端口轮询 ----------------
    def _poll_ports(self):
        try:
            self._refresh_ports(force=False)
        finally:
            self.after(1000, self._poll_ports)

    def _current_kind_filter(self):
        kind = self.kind_var.get()
        return kind

    def _refresh_ports(self, force=False):
        devices = list_devices()
        kind = self._current_kind_filter()

        n_tracker = sum(1 for d in devices if d[1] == "tracker")
        n_receiver = sum(1 for d in devices if d[1] == "receiver")
        self.count_var.set("已发现: Tracker %d / Receiver %d" % (n_tracker, n_receiver))

        if kind == "all":
            shown = [d for d in devices if d[1] in ("tracker", "receiver")]
        else:
            shown = [d for d in devices if d[1] == kind]

        labels = []
        for port, k, desc, sn in shown:
            tag = "Tracker" if k == "tracker" else "Receiver"
            labels.append("%s  [%s] %s" % (port, tag, sn or desc))

        sig = tuple(labels)
        if force or sig != self._last_port_sig:
            prev_empty = not self._last_port_sig
            self._last_port_sig = sig
            self.port_combo["values"] = labels
            # 已选端口消失 -> 清空，绝不沿用旧选择
            if self.port_var.get() not in labels:
                if not self.connected_port:
                    self.port_var.set(labels[0] if labels else "")
            if not labels:
                self.port_var.set("")
            # 类型选对但该类型没插设备时给出明确提示
            if not labels and devices and not prev_empty:
                other = "Receiver" if kind == "tracker" else "Tracker"
                self._log("当前没有 %s 设备；已发现 %d 个 %s。可切换设备类型。"
                          % ("Tracker" if kind == "tracker" else "Receiver",
                             n_receiver if kind == "tracker" else n_tracker, other), "err")

        # 已连接端口被拔掉 -> 断开
        if self.connected_port:
            present = {d[0] for d in devices}
            if self.connected_port not in present:
                self._log("检测到 %s 已拔出，自动断开。" % self.connected_port, "err")
                self._disconnect()

        if kind == "tracker" and self.connected_kind == "receiver":
            self._disconnect()
        if kind == "receiver" and self.connected_kind == "tracker":
            self._disconnect()

    def _selected_port(self):
        label = self.port_var.get()
        if not label:
            return None
        return label.split()[0]

    # ---------------- 连接 ----------------
    def _force_takeover(self):
        """清除指定 COM 的占用：把该串口设备禁用再启用。"""
        port = self._selected_port() or self.connected_port
        if not port:
            messagebox.showwarning(APP_NAME, "先选择一个串口。")
            return
        if not messagebox.askyesno(
                APP_NAME,
                "将对 %s 做「禁用 -> 启用」设备操作，强制打断所有占用者。\n\n"
                "正在使用该串口的程序会立刻断开。继续吗？" % port):
            return
        if not is_admin():
            if relaunch_elevated(port):
                self._log("已请求管理员权限执行抢占，请在 UAC 对话框确认；"
                          "完成后重新点「连接」。", "sys")
            else:
                self._log("需要管理员权限才能强制抢占，请右键以管理员身份运行本程序。", "err")
            return
        self._log("正在强制释放 %s …" % port, "sys")
        ok, msg = takeover_com(port)
        if ok:
            self._log("已重建串口设备（%s），占用已清除，可以重新连接。" % msg, "sys")
            self._refresh_ports(force=True)
        else:
            self._log("抢占失败: %s" % msg, "err")

    def _toggle_connect(self):
        if self.session and self.session.is_open:
            self._disconnect()
        else:
            self._connect()

    def _connect(self, port=None):
        port = port or self._selected_port()
        if not port:
            messagebox.showwarning(APP_NAME, "没有可用串口。请插上设备并确认类型选择正确。")
            return
        kind = self.kind_var.get()
        if kind == "all":
            for dev in list_devices():
                if dev[0] == port:
                    kind = dev[1]
                    break
        try:
            self.session = SerialSession(port, self._on_serial_data,
                                         lambda msg: self._ui_queue.put(("close", msg)))
            self.session.open()
        except Exception as exc:
            self.session = None
            messagebox.showerror(APP_NAME, "打开 %s 失败：\n%s\n\n（若被别的程序占用，先关闭该程序）"
                                 % (port, exc))
            return
        self.connected_port = port
        self.connected_kind = kind
        self.connect_btn.configure(text="断开")
        self.status_var.set("已连接 %s（%s）" % (port, "Tracker" if kind == "tracker" else "Receiver"))
        self._log("已连接 %s" % port, "sys")
        self._send_command("info")

    def _disconnect(self):
        if self.session:
            self.session.close()
        self.session = None
        self.connected_port = None
        self.connected_kind = None
        self.connect_btn.configure(text="连接")
        self.status_var.set("未连接")

    def _on_serial_data(self, text):
        self._ui_queue.put(("data", text))

    def _drain_queues(self):
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "data":
                    self._log_raw(payload)
                elif kind == "close":
                    self._log(payload, "err")
                    self._disconnect()
                elif kind == "ui_disconnect":
                    self.connect_btn.configure(text="连接")
                    self.status_var.set("未连接")
                elif kind == "reconnect":
                    self._reconnect_to(payload[0], payload[1] if len(payload) > 1 else "")
                elif kind == "log":
                    if payload[0] == "__refresh_fw__":
                        self._refresh_firmware()
                    else:
                        self._log(payload[0], payload[1] if len(payload) > 1 else None)
        except queue.Empty:
            pass
        self.after(150, self._drain_queues)

    # ---------------- 发送 ----------------
    def _send_command(self, cmd):
        if not (self.session and self.session.is_open):
            self._log("未连接，命令未发送: %s" % cmd, "err")
            return
        self.session.write("\r\n%s\r\n" % cmd)
        self._log("-> %s" % cmd, "tx")

    def _send_input(self):
        text = self.input_var.get().strip()
        if not text:
            return
        self.input_var.set("")
        self._history_items.append(text)
        self._history_idx = len(self._history_items)
        self._send_command(text)

    def _history(self, delta):
        if not self._history_items:
            return "break"
        self._history_idx = max(0, min(len(self._history_items), self._history_idx + delta))
        if self._history_idx < len(self._history_items):
            self.input_var.set(self._history_items[self._history_idx])
        else:
            self.input_var.set("")
        return "break"

    def _add_tracker(self):
        addr = getattr(self, "add_addr_var", tk.StringVar()).get().strip().lower()
        if not re.fullmatch(r"[0-9a-f]{12}", addr):
            messagebox.showwarning(APP_NAME, "地址必须是 12 位小写十六进制，例如 1058a95b4606")
            return
        self._send_command("add %s" % addr)

    # ---------------- 固件 ----------------
    def _refresh_firmware(self):
        items = []
        if os.path.isdir(self.build_dir):
            for name in sorted(os.listdir(self.build_dir)):
                if not name.lower().endswith(".uf2"):
                    continue
                full = os.path.join(self.build_dir, name)
                if not os.path.isfile(full):
                    continue
                prio = 0 if name == "fake.uf2" else (1 if name == "latest.uf2" else 2)
                items.append((prio, name, full))
            items.sort(key=lambda x: (x[0], x[1]))
        labels = [it[1] for it in items]
        self._fw_paths = {it[1]: it[2] for it in items}
        self.fw_combo["values"] = labels
        if labels and self.fw_var.get() not in labels:
            self.fw_var.set(labels[0])

        # 列表为空时把原因说清楚，避免"固件列表莫名变空"
        if not items:
            if not os.path.isdir(self.build_dir):
                self._log("固件目录不存在: %s" % self.build_dir, "err")
                self._log("请在 tool.config.json 里把 firmwareRoot 指向固件仓库，"
                          "或设置环境变量 SLIMEVR_FW_ROOT。", "err")
            else:
                self._log("固件目录里没有 .uf2: %s" % self.build_dir, "err")
                self._log("先编译一次（正式固件 / 排障固件按钮），或用「浏览…」手选。", "sys")
        self._update_fw_info()

    def _pick_fw_root(self):
        """选择固件仓库目录（必须是含 SlimeVR-Tracker-nRF 的那一层），写回配置。"""
        init = self.cc_root if os.path.isdir(self.cc_root) else os.path.dirname(app_dir())
        path = filedialog.askdirectory(title="选择固件仓库目录（含 SlimeVR-Tracker-nRF）",
                                       initialdir=init, mustexist=True)
        if not path:
            return
        path = os.path.abspath(path)
        if not os.path.isdir(os.path.join(path, "SlimeVR-Tracker-nRF")):
            self._log("选中的目录不是固件仓库根目录：里面没有 SlimeVR-Tracker-nRF 子目录。", "err")
            self._log("请选中形如 ...\\SlimeVR-Tracker-nRF-CC 的那一层（它的下一级才是 app 目录）。", "sys")
            return
        if not save_tool_config(path):
            self._log("写入 tool.config.json 失败，可能没有写权限。", "err")
            return
        self.cc_root = path
        self.build_dir = os.path.join(self.cc_root, "build")
        self._log("固件目录已设为: %s" % self.cc_root, "sys")
        self._refresh_firmware()

    def _browse_fw(self):
        path = filedialog.askopenfilename(title="选择 UF2 固件",
                                          filetypes=[("UF2 固件", "*.uf2"), ("所有文件", "*.*")])
        if not path:
            return
        name = os.path.basename(path)
        self._fw_paths[name] = path
        values = list(self.fw_combo["values"])
        if name not in values:
            values.append(name)
            self.fw_combo["values"] = values
        self.fw_var.set(name)
        self._update_fw_info()

    def _update_fw_info(self):
        path = getattr(self, "_fw_paths", {}).get(self.fw_var.get())
        if not path or not os.path.isfile(path):
            self.fw_info.set("未找到固件 | 固件目录: %s" % self.build_dir)
            return
        st = os.stat(path)
        self.fw_info.set("%s  |  %.0f KB  |  %s" % (
            path, st.st_size / 1024.0,
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))))

    def _open_build_dir(self):
        if os.path.isdir(self.build_dir):
            os.startfile(self.build_dir)
        else:
            messagebox.showinfo(APP_NAME, "build 目录还不存在，先编译一次。")

    def _flash_selected(self):
        path = getattr(self, "_fw_paths", {}).get(self.fw_var.get())
        if not path or not os.path.isfile(path):
            messagebox.showwarning(APP_NAME, "没有可刷的固件。")
            return
        threading.Thread(target=self._flash_worker, args=(path,), daemon=True).start()

    def _enter_dfu_only(self):
        port = self.connected_port or self._selected_port()
        if not port:
            messagebox.showwarning(APP_NAME, "没有可用串口。")
            return
        threading.Thread(target=self._dfu_worker, args=(port, False), daemon=True).start()

    def _log_threadsafe(self, text, tag=None):
        self._ui_queue.put(("log", (text, tag)))

    def _release_port(self, port):
        """刷写前先放掉本进程自己占着的串口。

        Windows 串口是独占的：如果 GUI 还连着 COMx，再开一次会直接
        PermissionError(13)，表现为“无法发送 dfu”。
        """
        sess = self.session
        if sess is None:
            return
        if port and self.connected_port and self.connected_port.lower() != port.lower():
            return
        try:
            sess.close()
        except Exception:
            pass
        self.session = None
        self.connected_port = None
        self.connected_kind = None
        self._ui_queue.put(("ui_disconnect", None))
        self._log_threadsafe("已断开串口以便进入 UF2 引导。", "sys")
        time.sleep(0.3)  # 等 Windows 真正释放句柄

    def _dfu_worker(self, port, then_flash, uf2=None):
        self._busy = True
        # 刷写后设备会重新枚举，记下序列号以便复位后找回同一个设备
        serial_hint = next((sn for p_, k_, d_, sn in list_devices() if p_ == port), "")
        try:
            vol = find_uf2_volume()
            if vol:
                self._log_threadsafe("设备已处于 UF2 引导: %s" % vol, "sys")
            else:
                self._release_port(port)
                self._log_threadsafe("向 %s 发送 dfu …" % port, "sys")
                try:
                    ser = serial.Serial(port, BAUD, timeout=0.2, write_timeout=1.0)
                    ser.dtr = True
                    time.sleep(0.4)
                    ser.write(b"\r\ndfu\r\n")
                    ser.flush()
                    time.sleep(0.3)
                    ser.close()
                except Exception as exc:
                    self._log_threadsafe("串口 %s 无法发送 dfu: %s" % (port, exc), "err")
                    if ("PermissionError" in type(exc).__name__
                            or "拒绝访问" in str(exc)
                            or "Access is denied" in str(exc)):
                        self._log_threadsafe(
                            "%s 正被其它程序占用（Windows 串口独占）。常见占用方："
                            "SlimeVR Server 的串口控制台、另一个 SlimeVRTool 实例、"
                            "nRF Connect 或串口助手。关掉/断开后重试。" % port, "err")
                    self._log_threadsafe("也可以手动双击复位键进入 UF2 引导。", "err")

                self._log_threadsafe("等待 NICENANO 盘出现（最多 40 秒）…", "sys")
                deadline = time.time() + 40
                while time.time() < deadline and not vol:
                    vol = find_uf2_volume()
                    if not vol:
                        time.sleep(0.3)

            if not vol:
                self._log_threadsafe("没等到 NICENANO 盘，操作中止。", "err")
                return
            self._log_threadsafe("UF2 引导就绪: %s" % vol, "sys")

            if not then_flash:
                self._log_threadsafe(
                    "注意：UF2 引导模式下设备只有 U 盘、没有串口，所以无法再用串口命令退出。",
                    "sys")
                self._log_threadsafe(
                    "退出方式：① 刷入任意固件  ② 按复位键  ③ 等待引导超时自动重启。", "sys")
                self._log_threadsafe("正在等待设备自动回到固件…", "sys")
                t0 = time.time()
                deadline = time.time() + 120
                while time.time() < deadline:
                    if not find_uf2_volume():
                        while time.time() < deadline:
                            if any(d[0] == port for d in list_devices()):
                                self._log_threadsafe(
                                    "设备已退出 DFU，串口 %s 恢复（用时 %.1f 秒）"
                                    % (port, time.time() - t0), "sys")
                                return
                            time.sleep(0.3)
                        break
                    time.sleep(0.3)
                self._log_threadsafe("等待超时；如果一直停在引导模式，按一下复位键即可。", "err")
                return

            if then_flash and uf2:
                ok_layout, why = check_layout_match(uf2, vol)
                if not ok_layout:
                    self._log_threadsafe("拒绝刷写：固件布局与目标板不匹配。", "err")
                    self._log_threadsafe(why, "err")
                    return
                self._log_threadsafe("写入 %s …" % os.path.basename(uf2), "sys")
                dest = os.path.join(vol, "zephyr.uf2")
                try:
                    with open(uf2, "rb") as src, open(dest, "wb") as dst:
                        dst.write(src.read())
                except Exception as exc:
                    self._log_threadsafe("写入失败: %s（设备重启属正常，可重试一次）" % exc, "err")
                    return
                self._log_threadsafe("已写入，等待设备重启…", "sys")
                deadline = time.time() + 40
                while time.time() < deadline:
                    if not find_uf2_volume():
                        self._log_threadsafe("刷写完成 ✅", "sys")
                        self._auto_reconnect(port, serial_hint)
                        return
                    time.sleep(0.3)
                self._log_threadsafe("写入完成，但盘符仍在（可能需手动重新插拔）。", "err")
        finally:
            self._busy = False

    def _auto_reconnect(self, old_port, serial_hint):
        """刷写完成后等设备重新枚举出串口，并自动重连。"""
        self._log_threadsafe("等待设备重新枚举串口（最多 25 秒）…", "sys")
        deadline = time.time() + 25
        target = None
        while time.time() < deadline:
            devs = list_devices()
            if serial_hint:
                target = next((p_ for p_, k_, d_, sn in devs if sn == serial_hint), None)
            if not target:
                target = next((p_ for p_, k_, d_, sn in devs if p_ == old_port), None)
            if target:
                break
            time.sleep(0.4)

        if not target:
            self._log_threadsafe("没等到串口恢复，可手动点「连接」重试。", "err")
            return
        self._log_threadsafe("串口 %s 已恢复，自动重连…" % target, "sys")
        self._ui_queue.put(("reconnect", (target, serial_hint)))

    def _reconnect_to(self, port, serial_hint=""):
        """刷写后重连：直接在设备列表里按序列号/端口找，找到就连，不依赖下拉框。

        设备重新枚举时状态会闪变（出现->消失->再出现），端口号也可能变，
        所以这里以 list_devices() 的实时结果为准，并保留重试。
        """
        if self.session:
            self._disconnect()

        target = None
        for _ in range(20):  # 最多约 10 秒
            devs = list_devices()
            if serial_hint:
                target = next((d[0] for d in devs if d[3] == serial_hint), None)
            if not target:
                target = next((d[0] for d in devs if d[0] == port), None)
            if target:
                break
            time.sleep(0.5)

        if not target:
            ports = ", ".join(d[0] for d in list_devices()) or "无"
            self._log("重连失败：没等到目标设备（当前串口: %s）。请手动点「连接」。" % ports, "err")
            return

        self._refresh_ports(force=True)
        # 下拉框里有就顺手选中，保证界面显示与实际连接一致
        for idx, label in enumerate(self.port_combo["values"]):
            if str(label).split()[0] == target:
                self.port_combo.current(idx)
                break
        self._connect(target)

    def _flash_worker(self, uf2):
        port = self.connected_port or self._selected_port()
        if not port:
            vol = find_uf2_volume()
            if not vol:
                self._log_threadsafe("没有串口也没有 UF2 盘，无法刷写。", "err")
                self._busy = False
                return
            self._flash_via_volume(uf2, vol)
            return
        self._dfu_worker(port, True, uf2)

    def _flash_via_volume(self, uf2, vol):
        self._log_threadsafe("直接写入 %s …" % vol, "sys")
        try:
            with open(uf2, "rb") as src, open(os.path.join(vol, "zephyr.uf2"), "wb") as dst:
                dst.write(src.read())
            self._log_threadsafe("已写入，等待设备重启…", "sys")
        except Exception as exc:
            self._log_threadsafe("写入失败: %s" % exc, "err")

    # ---------------- 编译 ----------------
    def _run_build(self, which):
        script = os.path.join(app_dir(),
                              "build-fake.ps1" if which == "fake" else "build-official.ps1")
        if not os.path.isfile(script):
            messagebox.showerror(APP_NAME, "找不到编译脚本: %s" % script)
            return
        if self._busy:
            return
        self._busy = True
        name = "排障固件" if which == "fake" else "正式固件"
        self._log("开始编译%s …（耗时数分钟）" % name, "sys")

        def worker():
            try:
                proc = subprocess.Popen(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script,
                     "-FirmwareRoot", self.cc_root],
                    cwd=self.cc_root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                for raw in proc.stdout:
                    line = raw.decode("utf-8", "replace").rstrip()
                    if line:
                        self._log_threadsafe(line)
                proc.wait()
                self._log_threadsafe("编译%s结束，退出码 %d" % (name, proc.returncode),
                                     "sys" if proc.returncode == 0 else "err")
                self._ui_queue.put(("log", ("__refresh_fw__", None)))
            finally:
                self._busy = False

        threading.Thread(target=worker, daemon=True).start()

    # ---------------- 关闭 ----------------
    def _on_close(self):
        self._disconnect()
        self.destroy()



# --------------------------------------------------------------------------
# 命令行模式（GUI 之外的第二种入口）
# --------------------------------------------------------------------------
CLI_HELP = """SlimeVRTool 命令行

用法:
  SlimeVRTool.exe                              启动图形界面
  SlimeVRTool.exe --list                       列出串口设备
  SlimeVRTool.exe --port COM30 info            发送命令并打印输出
  SlimeVRTool.exe --port COM30 pintest --seconds 8
  SlimeVRTool.exe --port COM30 "info;pintest"  多条命令用 ; 分隔

参数:
  --list           列出串口（带 tracker / receiver 分类）
  --port <COMx>    目标串口
  --seconds <n>    每条命令发送后等待输出的秒数（默认 5）
  --raw            原样输出，不去掉 ANSI 颜色码

常用命令: info / uptime / diag / pintest / pkts / quat / selftest / pair / reboot / dfu
"""


def _hide_console():
    """GUI 模式隐藏自带的控制台窗口（exe 以 --console 打包，便于命令行输出）。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:
        pass


def cli_main(argv) -> int:
    if serial is None:
        print("缺少 pyserial，请先 pip install pyserial", file=sys.stderr)
        return 2

    if "--list" in argv:
        devs = list_devices()
        if not devs:
            print("未找到串口设备")
            return 0
        for port, kind, desc, sn in devs:
            print("%-8s %-9s %s %s" % (port, kind, desc, sn))
        return 0

    if "--flash" in argv:
        i = argv.index("--flash")
        if i + 1 >= len(argv):
            print("--flash 后需要 uf2 路径", file=sys.stderr)
            return 2
        uf2 = argv[i + 1]
        if not os.path.isfile(uf2):
            print("找不到固件: %s" % uf2, file=sys.stderr)
            return 2

        port = None
        if "--port" in argv:
            j = argv.index("--port")
            if j + 1 < len(argv):
                port = argv[j + 1]
        if not port:
            tr = [d for d in list_devices() if d[1] == "tracker"]
            if len(tr) == 1:
                port = tr[0][0]
            elif tr:
                print("检测到多个 tracker，请用 --port 指定: %s" % ", ".join(d[0] for d in tr))
                return 2
        serial_hint = next((d[3] for d in list_devices() if d[0] == port), "")
        print("目标: %s (%s)  固件: %s" % (port or "UF2 盘", serial_hint or "-", os.path.basename(uf2)))

        vol = find_uf2_volume()
        if not vol:
            if not port:
                print("没有串口也没有 UF2 盘", file=sys.stderr)
                return 1
            try:
                ser = serial.Serial(port, BAUD, timeout=0.2, write_timeout=1.0)
                ser.dtr = True
                time.sleep(0.4)
                ser.write(b"\r\ndfu\r\n")
                ser.flush()
                time.sleep(0.3)
                ser.close()
                print("已发送 dfu")
            except Exception as exc:
                print("发送 dfu 失败: %s" % exc, file=sys.stderr)
                return 1
            deadline = time.time() + 40
            while time.time() < deadline and not vol:
                vol = find_uf2_volume()
                if not vol:
                    time.sleep(0.3)
        if not vol:
            print("没等到 NICENANO 盘", file=sys.stderr)
            return 1

        ok_layout, why = check_layout_match(uf2, vol)
        if not ok_layout:
            print("拒绝刷写：固件布局与目标板不匹配", file=sys.stderr)
            print(why)
            return 4
        print("UF2: %s，写入中…" % vol)
        try:
            with open(uf2, "rb") as src, open(os.path.join(vol, "zephyr.uf2"), "wb") as dst:
                dst.write(src.read())
        except Exception as exc:
            print("写入失败: %s" % exc, file=sys.stderr)
            return 1

        deadline = time.time() + 40
        while time.time() < deadline:
            if not find_uf2_volume():
                print("刷写完成")
                break
            time.sleep(0.3)
        else:
            print("盘符仍在（需手动重新插拔）", file=sys.stderr)
            return 1

        # 等设备重新枚举
        print("等待设备重新枚举…")
        deadline = time.time() + 30
        found = None
        while time.time() < deadline:
            devs = list_devices()
            if serial_hint:
                found = next((d[0] for d in devs if d[3] == serial_hint), None)
            if not found and port:
                found = next((d[0] for d in devs if d[0] == port), None)
            if found:
                break
            time.sleep(0.4)
        if found:
            print("设备已恢复: %s" % found)
            return 0
        print("没等到设备恢复（可手动插拔）", file=sys.stderr)
        return 1

    if "--where" in argv:
        dbg = [
            ("app_dir", app_dir()),
            ("config", os.path.join(app_dir(), CONFIG_NAME)),
            ("config_exists", os.path.isfile(os.path.join(app_dir(), CONFIG_NAME))),
            ("config_content", read_tool_config()),
            ("env SLIMEVR_FW_ROOT", os.environ.get("SLIMEVR_FW_ROOT", "")),
            ("fw_root", find_cc_root()),
            ("build_dir", os.path.join(find_cc_root(), "build")),
            ("build_exists", os.path.isdir(os.path.join(find_cc_root(), "build"))),
        ]
        for k, v in dbg:
            print("%-20s %s" % (k, v))
        bd = os.path.join(find_cc_root(), "build")
        if os.path.isdir(bd):
            uf2 = [f for f in os.listdir(bd) if f.lower().endswith(".uf2")]
            print("%-20s %s" % ("uf2_files", ", ".join(sorted(uf2)) or "(none)"))
        return 0

    if "--takeover-port" in argv:
        i = argv.index("--takeover-port")
        if i + 1 >= len(argv):
            print("--takeover-port 后需要串口号，例如 --takeover-port COM32", file=sys.stderr)
            return 2
        port = argv[i + 1]
        if not is_admin():
            print("需要管理员权限：请以管理员身份运行", file=sys.stderr)
            return 3
        ok, msg = takeover_com(port)
        print(("OK " + msg) if ok else ("FAIL " + msg))
        if "--wait" in argv:
            j = argv.index("--wait")
            if j + 1 < len(argv):
                try:
                    time.sleep(float(argv[j + 1]))
                except ValueError:
                    pass
        return 0 if ok else 1

    if "--port" not in argv:
        print(CLI_HELP)
        return 0

    i = argv.index("--port")
    if i + 1 >= len(argv):
        print("--port 后需要串口号，例如 --port COM30", file=sys.stderr)
        return 2
    port = argv[i + 1]
    rest = argv[:i] + argv[i + 2:]

    seconds = 5.0
    if "--seconds" in rest:
        j = rest.index("--seconds")
        if j + 1 < len(rest):
            try:
                seconds = float(rest[j + 1])
            except ValueError:
                pass
            rest = rest[:j] + rest[j + 2:]

    raw = "--raw" in rest
    rest = [a for a in rest if not a.startswith("--")]
    if not rest:
        print("缺少要发送的命令", file=sys.stderr)
        return 2

    cmds = [c.strip() for c in re.split(r"[;\n]+", " ".join(rest)) if c.strip()]

    try:
        ser = serial.Serial(port, BAUD, timeout=0.15, write_timeout=1.0)
        try:
            ser.dtr = True
        except Exception:
            pass
    except Exception as exc:
        print("打开 %s 失败: %s" % (port, exc), file=sys.stderr)
        return 1

    def emit(text):
        if not raw:
            text = ANSI_RE.sub("", text)
        sys.stdout.write(text)
        sys.stdout.flush()

    try:
        time.sleep(0.6)
        pending = ser.read(65536)
        if pending:
            emit(pending.decode("utf-8", "replace"))
        for cmd in cmds:
            ser.write(("\r\n%s\r\n" % cmd).encode("utf-8", "replace"))
            ser.flush()
            deadline = time.time() + seconds
            while time.time() < deadline:
                chunk = ser.read(4096)
                if chunk:
                    emit(chunk.decode("utf-8", "replace"))
                else:
                    time.sleep(0.02)
            sys.stdout.write("\n")
            sys.stdout.flush()
    finally:
        try:
            ser.close()
        except Exception:
            pass
    return 0


def main():
    argv = sys.argv[1:]
    if argv:
        raise SystemExit(cli_main(argv))
    if serial is None:
        _hide_console()
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(APP_NAME, "缺少 pyserial，请先运行：\n\npip install pyserial")
        return
    try:
        app = App()
    except Exception:
        # 初始化失败时把控制台留着，并把 traceback 也弹出来，
        # 否则 --console 打包 + 自动隐藏窗口会导致"双击没反应"。
        import traceback

        traceback.print_exc()
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(APP_NAME, "启动失败：\n\n" + traceback.format_exc(limit=3))
        except Exception:
            pass
        return
    _hide_console()
    app.mainloop()


if __name__ == "__main__":
    main()
