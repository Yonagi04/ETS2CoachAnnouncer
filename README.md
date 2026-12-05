# ETS2 Coach Announcer (Sidecar v0.4)

面向 **Euro Truck Simulator 2（1.62.x + 官方 Coaches DLC，Windows x64）** 的多语客车语音报站系统，由一个极简原生 SCS 遥测桥 DLL 与独立的 Python 播报/局域网 Web 控制台组成。

> **设计原则**：游戏内仅加载最小化的官方 SDK 遥测桥（只读游戏回调并写入本机共享内存，不修改游戏状态、不注入 UI、不在游戏进程内播放音频、不依赖 SPF）；语音合成、提示音、缓存、日志与局域网 Web 控制台全部在外部 Python 进程运行。

---

## 核心特性

- **四语神经语音串播（Edge Neural TTS）**：默认按 **English → 中文 → Deutsch → 日本語** 顺序串播，开箱即用微软神经网络音色（无需在 Windows 手动安装德/日系统语音包），零显卡占用，不影响游戏帧率。
- **三层音源优先级 + 离线缓存**：优先播放预录 16-bit PCM WAV（`audio/<lang>/<sha256>.wav`）→ 本地缓存（`audio/cache/`，合成一次后可全离线复用）→ Edge TTS 实时合成 → 离线/失败自动回退 Windows SAPI。
- **客车广播“叮咚”提示音**：内置双音柔和 PA 前奏提示音（`E5 → C5`），也支持指定自定义 16-bit PCM WAV；四语串播前只响一次，音量与开关均可独立调节。
- **接单后整线后台预合成（Pre-warming）**：收到新合同线路后自动在后台预合成整条线路所有站点的播报，行车到达触发点时实现零延迟播放。
- **局域网 Web 控制台（手机 / 平板 / 浏览器）**：启动实时模式时自动拉起轻量 Web 服务（默认 `0.0.0.0:8765`），同 Wi-Fi 下的手机或平板可直接作为车内广播中控屏：
  - 实时查看当前线路、各站四语译名、坐标状态、车速、区间、下一站距离与预热进度；
  - 一键在**电脑扬声器播报**或**手机/浏览器本机试听**任意站点/场景，支持随时停止与自定义临时插播；
  - 滑动实时调节播报音量（0%～200%）、提示音、文案风格、语种顺序、四语音色与语速，并一键保存回配置文件。
- **完整欧洲城市与景点多语词典与坐标**：
  - [station-names.json](station-names.json) 收录全部 **391 个 ETS2 城市**（含兼容别名共 402 条）与全部 **137 个观光景点（Viewpoints）** 的英/中/德/日规范译名，100% 覆盖随包 416 个客运站、观光站与景点；
  - [station-map-ets2-1.62.tsv](station-map-ets2-1.62.tsv) 随包提供 **416 条**标准地图客运站/观光站/观景点坐标，日常运行无需联网查坐标。
- **四套广播文案风格**：内置 `formal`（完整仪式感，默认）、`warm`（正式温和）、`concise`（简洁大巴）、`current`（极简短句），覆盖始发欢迎、途经再发车、中途预告、中途到达、终点预告、终点到达六大场景。

---

## 环境要求

- **操作系统**：Windows 10 / 11 x64（实时遥测与 PC 扬声器播放需要 Windows；单元测试、`--demo --no-voice` 与 `--ui` 浏览器试听支持跨平台）
- **游戏版本**：Euro Truck Simulator 2 1.62.x + 官方 Coaches DLC
- **Python**：Python 3.9+（64 位）

---

## 快速开始

### 方式 A：直接下载 GitHub Release 压缩包（推荐，免安装 Python）

1. 在 GitHub Releases 下载 `ETS2CoachAnnouncer-v0.4-win64.zip` 并解压到任意目录。
2. 退出 ETS2，将压缩包内的 **`ETS2CoachSidecar.dll`** 复制到 ETS2 安装目录的 `bin\win_x64\plugins\`。
3. 启动 ETS2 并接取客运合同，双击运行 **`ETS2CoachAnnouncer.exe`** 即可：
   - 终端会显示实时站点与手机可访问的局域网控制台地址（默认 `http://192.168.x.x:8765`）；
   - 配置文件 `coach-settings.json`、音频缓存 `audio/cache/` 与日志均保存在 `.exe` 同级目录，重启后持久保留；
   - 不进游戏想先试听或调参，可在终端运行 `.\ETS2CoachAnnouncer.exe --ui --open` 或 `.\ETS2CoachAnnouncer.exe --preview`。

### 方式 B：从源码运行（Python 3.9+）

#### 1. 安装依赖

```powershell
py -3 -m pip install -r requirements.txt
```

> 仅 Edge TTS 语音合成与 MP3 解码需要 `edge-tts` 和 `soundfile`；纯预录 WAV 或 Windows SAPI 模式无需第三方依赖。

#### 2. 不开游戏先体验（控制台 UI 或命令行试听）

```powershell
# 启动独立局域网控制台，并自动打开本机浏览器（终端会同时打印手机可访问的局域网 IP）
py -3 coach.py --ui --open

# 或直接用命令行试听一条完整的四语始发播报 + 提示音
py -3 coach.py --preview

# 试跑一次模拟线路（仅查看文字与事件）
py -3 coach.py --demo --no-voice
```

#### 3. 安装遥测桥 DLL 并进游戏试跑

1. 退出 ETS2，确认游戏插件目录 `bin\win_x64\plugins` 下没有残留旧版第三方报站 DLL 冲突。
2. 将仓库根目录的 **`ETS2CoachSidecar.dll`** 复制到 ETS2 安装目录的 `bin\win_x64\plugins\`。
3. 启动 ETS2 并接取一个官方客运合同。
4. 在项目目录运行：
   ```powershell
   py -3 coach.py
   ```
   终端会显示完整线路、当前区间与站名、发车状态、坐标可用性，以及局域网 Web 控制台地址（例如 `http://192.168.1.x:8765`），同一 Wi-Fi 下的手机/平板直接访问即可实时监控与控制。

> **手机无法访问局域网地址时**：请在 Windows Defender 防火墙首次弹窗时允许程序访问「专用网络」，或手动放行 TCP 端口 `8765` 的入站规则。

---

## 播报触发逻辑

1. **发车播报（`welcome` / `next`）**：每段离站并持续行驶约 1.5 秒后触发（始发段播报包含终点站的欢迎词，途经段播报下一站提示）。
2. **到站前预告（`approach` / `approach_terminal`）**：默认在距离目标站约 **5000 游戏米** 且连续接近时触发（`--threshold` 可调，`0` 表示关闭预告）。
   - 中途站根据 DLL 提供的世界坐标与地图比例尺结合 [station-map-ets2-1.62.tsv](station-map-ets2-1.62.tsv) 换算距离；
   - 终点站使用游戏 GPS 导航剩余里程（有坐标时取两者较大值过滤误触发）。
3. **确认到站（`arrive` / `arrive_terminal`）**：仅在官方 SDK 确认实际到站或合同完成后触发（`sdk_arrival` / `sdk_completion`），不会因驶入市区或在路口停车误报。
4. **防重叠与打断**：到站、切换区间、游戏暂停或断开遥测时，会自动停止未播完的旧语音。

---

## 常用命令行参数

| 命令 | 说明 |
| :--- | :--- |
| `py -3 coach.py` | 实时模式，自动启动局域网 Web 控制台（默认 `0.0.0.0:8765`） |
| `py -3 coach.py --ui --open` | 独立启动控制台 UI 并打开浏览器（无需启动游戏） |
| `py -3 coach.py --web-port 9000` | 指定控制台端口（`--no-web` 可关闭 Web 服务） |
| `py -3 coach.py --preview [场景]` | 快速试听单个场景（`welcome`/`next`/`approach`/`arrive`/`approach_terminal`/`arrive_terminal`） |
| `py -3 coach.py --preview approach --stop wien` | 试听指定城市 ID 的四语播报 |
| `py -3 coach.py --preview arrive --lang zh --voice zh-CN-YunyangNeural --rate -6%` | 试听指定单语音色与语速 |
| `py -3 coach.py --list-voices [--lang de]` | 列出当前引擎可用音色（加 `--engine sapi` 查看系统音色） |
| `py -3 coach.py --lang zh` / `--style concise` / `--volume 140` | 临时覆盖语种、文案风格或播放音量（0～200） |
| `py -3 coach.py --no-chime` / `--no-prewarm` | 临时关闭提示音或后台整线预合成 |
| `py -3 coach.py --map custom.tsv` | 为地图 Mod 指定自定义站点坐标 TSV（格式：`line\|tourist\|viewpoint 站点ID X Z`） |
| `py -3 coach.py --export-audio-plan audio-plan.json` | 导出模拟线路的文案与预录 WAV 文件名清单 |

---

## 配置文件说明（`coach-settings.json`）

可通过 Web 控制台界面直接调节并保存，也可手动编辑 [coach-settings.json](coach-settings.json)：

```json
{
  "languages": ["en", "zh", "de", "ja"],
  "tts_engine": "edge",
  "fallback_engine": "sapi",
  "volume": 120,
  "rate": -1,
  "rates": {
    "en": "-4%",
    "zh": "-4%",
    "de": "-4%",
    "ja": "-4%"
  },
  "gap_ms": 350,
  "style": "formal",
  "voices": {
    "en": "en-GB-SoniaNeural",
    "zh": "zh-CN-XiaoxiaoNeural",
    "de": "de-DE-TanjaNeural",
    "ja": "ja-JP-NanamiNeural"
  },
  "sapi_voices": {},
  "chime": {
    "enabled": true,
    "volume": 75,
    "gap_ms": 220,
    "file": null
  },
  "prewarm": true,
  "audio_dir": "audio",
  "names_file": "station-names.json"
}
```

- **预录离线音频**：将 16-bit PCM WAV（单声道或双声道）按清单中的 `audio_file` 路径放入 `audio/<lang>/<sha256>.wav`，即可最高优先级覆盖 TTS。也可先用 `--no-voice --log ride1.jsonl` 跑一趟再运行 `py -3 tools/export_audio_plan.py ride1.jsonl` 生成实际线路录音清单。
- **文案与站名自定义**：广播模版位于 [announcements.json](announcements.json)，城市四语词典位于 [station-names.json](station-names.json)。

---

## 目录结构

```text
├── bridge.cpp / bridge.def / include/   # 原生 SCS SDK 1.17 遥测桥 DLL 源码与头文件
├── ETS2CoachSidecar.dll                 # 预编译 Windows x64 遥测桥（V2 共享内存协议）
├── coach.py                             # 主程序：遥测读取、状态机、事件日志与 CLI
├── speech.py                            # 多语播报引擎：Edge TTS、SAPI 回退、提示音、缓存与预热
├── webui.py                             # 局域网 Web 控制台后端（Python 标准库）
├── web/                                 # 响应式 Web 控制台前端（HTML / CSS / JS）
├── coach-settings.json                  # 默认运行配置
├── announcements.json                   # 四套风格 × 四语 × 六场景广播文案
├── station-names.json                   # 欧洲城市与 137 个观光景点四语译名词典
├── station-map-ets2-1.62.tsv            # ETS2 1.62 标准地图 416 条站点/观景点坐标
├── tools/                               # 坐标导出脚本与日志录音清单工具
├── samples/                             # 72 条文案样例与预生成音频清单
├── test_coach.py / test_speech.py / test_webui.py / test_bridge.cpp  # 自动化测试
└── SHA256SUMS.txt                       # 关键发布文件 SHA-256 校验值
```

---

## 从源码编译 DLL、打包 EXE 与运行测试

### 打包独立单文件 EXE 与 Release 压缩包

需要安装 `pyinstaller`（`py -3 -m pip install pyinstaller`）：

```powershell
py -3 tools/build_release.py --version v0.4
```

脚本会使用 [ETS2CoachAnnouncer.spec](ETS2CoachAnnouncer.spec) 构建独立免安装 `dist/ETS2CoachAnnouncer.exe`（内置 Web 前端、默认文案、全图城市与景点四语词典、416 站坐标与 Edge TTS / soundfile 运行时），并打包可直接上传 GitHub Releases 的 `release/ETS2CoachAnnouncer-v0.4-win64.zip`。

仓库还附带 [.github/workflows/release.yml](.github/workflows/release.yml)：在 GitHub 推送 `v*` 标签（例如 `git tag v0.4.0 && git push origin v0.4.0`）时会自动在 Windows Runner 上编译 DLL、跑全量测试、打包 EXE/ZIP 并自动创建 GitHub Release。

### 编译 `ETS2CoachSidecar.dll`

- **MinGW-w64**：
  ```powershell
  g++ -std=c++17 -O2 -static -shared -Iinclude bridge.cpp bridge.def -o ETS2CoachSidecar.dll
  ```
- **Visual Studio x64 Developer Command Prompt**：
  ```powershell
  cl /nologo /std:c++17 /EHsc /O2 /MT /LD /Iinclude bridge.cpp /link /DEF:bridge.def /OUT:ETS2CoachSidecar.dll
  ```

### 运行单元测试

```powershell
# Python 单元测试（状态机、四语播报、Edge TTS 缓存/回退、提示音、全图译名覆盖与 Web API）
py -3 -m unittest -v test_coach test_speech test_webui

# 可选：同时验证 C++ 原生解析与 Windows 共享内存端到端传输（无需启动游戏）
g++ -std=c++17 -Iinclude test_bridge.cpp -o "$env:TEMP\etscoach-test-bridge.exe"
& "$env:TEMP\etscoach-test-bridge.exe"
$env:COACH_BRIDGE_TEST = "$env:TEMP\etscoach-test-bridge.exe"
py -3 -m unittest -v test_coach test_speech test_webui
```

---

## 已知限制与回滚

- **回滚方式**：如游戏加入 DLL 后出现启动异常，退出游戏和脚本并将 `bin\win_x64\plugins\ETS2CoachSidecar.dll` 移出即可彻底回滚。正常退出游戏后若立即重开，建议先关闭旧的 `coach.py` 进程以释放共享内存句柄。
- **地图 Mod 与距离估算**：中途站预告依赖站点坐标的直线距离估算，使用地图 Mod 时请通过 `--map` 提供对应坐标；缺少坐标的站点仍正常触发出发与确认到站播报。
- **协议上限**：共享内存 V2 协议最多支持 128 段（129 站）的合同。

---

## 致谢与许可说明

- **SCS Telemetry SDK 1.17**（`include/`）：Copyright (C) 2016 SCS Software，MIT 许可，详见 [sdk_license.txt](sdk_license.txt) 与 [官方文档](https://modding.scssoft.com/wiki/Documentation/Engine/SDK/Telemetry)。
- **标准地图坐标表**（[station-map-ets2-1.62.tsv](station-map-ets2-1.62.tsv)）：源自 [Nethercap / Truck Dash](https://github.com/Nethercap/truck-companion/blob/731cea845d3968e7e14a42105b2e7fd3142a5d14/docs/data/pois-ets2.json)，以 GNU AGPL v3 分发，详见 [NOTICE-STATION-MAP.txt](NOTICE-STATION-MAP.txt) 与 [TRUCKDASH-LICENSE.txt](TRUCKDASH-LICENSE.txt)，可通过 `py -3 tools/import_station_map.py` 校验复现。
- **功能参考**：[YSLier/ETS2-CoachAnnouncer](https://github.com/YSLier/ETS2-CoachAnnouncer)。
