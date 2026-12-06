# SlimeVR-nRF-Tool

Tracker / Receiver 的图形化刷写与调试工具，**独立于固件仓库**。

- `SlimeVRTool.exe`：单文件 GUI（无需安装 Python），同时支持命令行模式
- `slimevr_tool.py`：源码
- `build-exe.ps1`：打包 exe
- `build-fake.ps1` / `build-official.ps1` / `apply-patches.ps1`：**工具自带的固件构建流水线**
- `tool.config.json`：指向固件仓库的路径配置

## 和固件仓库的关系

工具不包含固件代码，只做两件事：

1. 读取固件仓库 `build\` 目录下的 `*.uf2` 并刷进板子
2. 调用**本仓库自带**的构建脚本去编译固件仓库

固件仓库通过 `tool.config.json` 的 `firmwareRoot` 指定：

```json
{
  "firmwareRoot": "..\\!Firmware\\SlimeVR-Tracker-nRF-CC"
}
```

相对路径以本目录为基准。也可用环境变量覆盖：

```powershell
$env:SLIMEVR_FW_ROOT = "E:\Project\SlimeVR\!Firmware\SlimeVR-Tracker-nRF-CC"
```

优先级：`SLIMEVR_FW_ROOT` > `tool.config.json` > 自动探测（向上找含
`SlimeVR-Tracker-nRF` 的目录）。

## 为什么构建脚本也放在这里

固件仓库里的 `scripts\build-*.ps1` 是给纯命令行/CI 用的。工具需要能对**任意**
固件树编译，所以这里保留了同一套流水线，额外支持：

```powershell
build-fake.ps1     -FirmwareRoot <固件仓库>   # 排障固件 -> build\fake.uf2
build-official.ps1 -FirmwareRoot <固件仓库>   # 正式固件 -> build\latest.uf2
build-official.ps1 -FirmwareRoot <固件仓库> -Daxiong   # SoftDevice 布局第三方板
```

不带 `-FirmwareRoot` 时按 `Split-Path $PSScriptRoot -Parent` 回退（兼容旧布局）。

命名约定：给 Daxiong NICE NANO 这类带 SoftDevice 的板子编译的固件都带
`-daxiong` 后缀（`fake-daxiong.uf2` / `latest-daxiong.uf2`），应用基址
`0x26000`，与本厂板（`0x1000`）互不通用。

## 图形界面

```
SlimeVRTool.exe
```

- 按 VID/PID 自动区分 `Tracker = 1209:7692` / `Receiver = 1209:7690`
- 串口列表每秒刷新，已选端口被拔会立刻断开
- 固件下拉框列出固件仓库 `build\*.uf2`
- 一键：`dfu` → 等 UF2 盘 → 写入 → 等设备重新枚举 → **自动重连**
- 「强制抢占」：串口被别的程序占用时，对该设备做 PnP 禁用→启用（需管理员，自动提权）
- 刷写前检查「固件基址 vs 板子 bootloader 布局」，不匹配直接拒绝（防变砖）
- 自动识别任意 UF2 盘（`NICENANO` / `DXNICEBOOT` 等）

### 设备命令按钮

| Tracker | Receiver |
|---|---|
| Info / 包计数 / 四元数 / Uptime | Info / 已配对列表 / Uptime |
| 自检 / 硬件诊断 / 引脚自检 | 重启 / 进入 DFU / 清空配对 |
| 进入配对 / 重启 / 进入 DFU | 手动 `add <12位小写十六进制>` |

- `pintest` 检查 8 根传感器接口引脚（MISO/MOSI/SCK/CS/INT/VCC/GND/CLK）
- `pkts` 打印各类传输包发送计数与 `server_protocol`
- `quat` 打印当前融合四元数

## 命令行模式

```powershell
SlimeVRTool.exe --list                          # 列出串口
SlimeVRTool.exe --port COM30 info               # 发命令并打印输出
SlimeVRTool.exe --port COM30 pintest --seconds 8
SlimeVRTool.exe --flash build\fake.uf2 --port COM30   # 无界面刷写
SlimeVRTool.exe --takeover-port COM30           # 强制释放端口（需管理员）
```

| 参数 | 说明 |
|---|---|
| `--list` | 列出串口（tracker/receiver 分类） |
| `--port <COMx>` | 目标串口 |
| `--seconds <n>` | 收集输出的秒数（默认 5） |
| `--raw` | 保留 ANSI 颜色码 |
| `--flash <uf2>` | 进 DFU → 写盘 → 等重新枚举 |
| `--takeover-port <COMx>` | 禁用/启用该串口设备以清除占用 |

## 从源码构建 exe

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File build-exe.ps1
```

产物：`SlimeVRTool.exe`（单文件，约 11 MB）。依赖 Python 3.12 + `pyserial` + `pyinstaller`。

## 直接跑源码

```powershell
<python> slimevr_tool.py
```
