# RTSP Relay 说明书

基于 NVIDIA Jetson Orin NX 硬件编解码的 RTSP 转码中继程序。将 H.265 摄像头流通过 NVDEC/NVENC 硬件转码为 H.264，推送到本机 MediaMTX，供局域网客户端拉流。

---

## 一、程序结构

### 1.1 文件构成

```
rtsp-relay/
└── rtsp-relay.py    # 主程序（单文件，无外部依赖）
```

### 1.2 模块划分（单文件内逻辑分层）

| 区域 | 位置 | 职责 |
|---|---|---|
| **退出码常量** | L13–L18 | EXIT_OK=0（正常退出）、EXIT_PREFLIGHT=2（预检永久失败） |
| **常量配置** | L20–L33 | 输入 RTSP 地址、MediaMTX 端点、默认码率 500 kbps、重连间隔 5s |
| **预检清单** | L35–L49 | GST_BIN 名称、REQUIRED_ELEMENTS 8 个元素列表、PROBE_TIMEOUT 1s |
| **全局状态** | L51–L54 | `proc`(子进程句柄)、`shutdown`(退出标志) |
| **参数解析** | `parse_args()` L57–L62 | 解析唯一 CLI 参数 `--bitrate` |
| **永久预检** | `preflight_check()` L65–L100 | gst-launch-1.0 二进制 + 8 个插件，失败 exit(2) 不重试 |
| **TCP 探针辅助** | `_tcp_probe(host, port)` L103–L110 | 1 秒超时 TCP connect，端口开放返回 True |
| **MediaMTX 探针** | `mediamtx_ready()` L113–L115 | 探 `127.0.0.1:1935` 端口，自启时序问题排错 |
| **摄像头探针** | `camera_reachable()` L118–L125 | 从 URL 解析 host:port 探 192.168.144.25:8554 |
| **IP 查找** | `find_lan_ip()` L128–L161 | 三级降级查找 192.168.5.x 网卡地址 |
| **ioctl 辅助** | `_get_ip_from_iface()` L165–L176 | 直接 ioctl 读指定接口 IPv4 |
| **Pipeline 构建** | `build_pipeline()` L180–L213 | H265 RTSP → NVDEC → NVENC H264 → RTMP 命令行数组 |
| **子进程管理** | `stop_proc()` L216–L237 | 三级停止：SIGINT 5s → SIGTERM 3s → SIGKILL |
| **信号处理** | `handle_sigint()` L240–L246 | Ctrl+C / SIGTERM → 置退出标志 + 停子进程 |
| **主循环** | `main()` L249–L328 | 预检 → IP → 探针 → 启动子进程 → 监控 → 掉线 5s 重连，永久重试 |

### 1.3 设计模式：Python 管理 + GStreamer 子进程

- Python 负责：参数、IP 查找、监控、重连、退出
- GStreamer (`gst-launch-1.0`) 负责：RTSP 拉流 → 硬件解码 → 硬件编码 → RTMP 推流
- 隔离：GStreamer 崩溃不影响 Python 主循环，重启策略简单可靠

---

## 二、处理流程

### 2.1 整体链路

```
摄像头（H.265 1280×720）
    │
    ▼  rtsp://192.168.144.25:8554/main.264
RTSP 拉流 (rtspsrc, TCP)
    │  RTP H265
    ▼
rtph265depay → h265parse
    │  ES H265
    ▼
──────── NVDEC 硬件解码（Jetson）────────
nvv4l2decoder
    │  NV12 NVMM memory
    ▼
capsfilter (video/x-raw(memory:NVMM),format=NV12)
    │
    ▼
──────── NVENC 硬件编码（Jetson）────────
nvv4l2h264enc (bitrate, Main, UltraFast, IDR=60)
    │  H.264 码流
    ▼
h264parse (config-interval=1, 每帧注入 SPS/PPS)
    │
    ▼
flvmux (streamable=true, FLV 封装)
    │  FLV over TCP
    ▼
rtmpsink  ──▶  MediaMTX (localhost:1935/camera)
                    │
                    ■── RTSP   → rtsp://192.168.5.x:8554/camera   ← 客户端
                    ■── HLS    → http://192.168.5.x:8888/camera/index.m3u8
                    ■── WebRTC → http://192.168.5.x:8889/camera
```

### 2.2 主循环时序

```
启动
  │
  ├─ parse_args()           读 --bitrate
  ├─ 注册 SIGINT/SIGTERM
  │
  ├─ ═══ preflight (仅运行 1 次) ═══
  │     ├─ shutil.which(gst-launch-1.0)         二进制存在？
  │     └─ 对 8 个元素分别跑 gst-inspect-1.0   插件全部加载？
  │           ├─ 全部通过 → 继续
  │           └─ 任一缺失 → 打印 FAIL + 安装提示
  │                         sys.exit(2) 不重试
  │
  ├─ find_lan_ip()          打印输出 URL (RTSP/HLS)
  ├─ build_pipeline()       生成命令行数组
  │
  ▼ 永久重试 while not shutdown:
  ├─ attempt++
  ├─ ═══ readiness probe (每次 attempt) ═══
  │     ├─ mediamtx_ready()  TCP 127.0.0.1:1935  OK / NOT READY + Hint
  │     └─ camera_reachable() TCP 192.168.144.25:8554 OK / NOT REACHABLE + Hint
  │
  ├─ Popen(gst-launch-1.0 ...)  ← 子进程
  │     │
  │     └─ proc.wait()          阻塞等待退出
  │
  ├─ if shutdown → break + Goodbye + exit(0)
  └─ else:
        打印退出码
        等待 5 秒（0.1s×50 细分，可快速响应 Ctrl+C）
        → 回到循环头重试
```

### 2.3 子进程停止时序（Ctrl+C 触发）

```
SIGINT / SIGTERM
  │
  ├─ shutdown = True
  ├─ stop_proc():
  │     ├─ proc.poll() is alive?
  │     │    ├─ send_signal(SIGINT)   ← -e 让 gst-launch 发 EOS 停
  │     │    │    wait 5s → 超时
  │     │    ├─ terminate()           ← SIGTERM
  │     │    │    wait 3s → 超时
  │     │    └─ kill()                ← SIGKILL 保底
  │     └─ (异常兜底) 最后再一次 kill()
  └─ proc = None
```

---

## 三、使用方法

### 3.1 前置依赖

| 项目 | 要求 | 检查命令 |
|---|---|---|
| 系统 | Ubuntu 20.04 (Jetson Orin NX) | `cat /etc/os-release` |
| Python | ≥ 3.8 | `python3 --version` |
| GStreamer 1.0 | 1.16+，含 NV 插件 | `gst-launch-1.0 --version` |
| nvv4l2decoder | 可用 | `gst-inspect-1.0 nvv4l2decoder \| head -3` |
| nvv4l2h264enc | 可用 | `gst-inspect-1.0 nvv4l2h264enc \| head -3` |
| rtmpsink | 可用 | `gst-inspect-1.0 rtmpsink \| head -3` |
| MediaMTX | 已启动，监听 :8554/:1935 | `systemctl status mediamtx` |

可选：`pip install netifaces`（若未安装将自动回退至 ioctl 方案）

### 3.2 启动命令

```bash
# 最简方式（默认 500 kbps，如需修改请改 DEFAULT_BITRATE_KBPS 常量）
python3 rtsp-relay.py

# 指定码率
python3 rtsp-relay.py --bitrate 700
python3 rtsp-relay.py --bitrate 1200

# 加执行权限后
chmod +x rtsp-relay.py
./rtsp-relay.py --bitrate 800
```

### 3.3 停止

按 `Ctrl+C` 即可，脚本会逐级关闭 GStreamer 子进程后打印 `[rtsp-relay] Goodbye.`。

### 3.4 客户端播放

| 协议 | 地址 | 播放器 |
|---|---|---|
| RTSP | `rtsp://192.168.5.61:8554/camera` | VLC、ffplay、gst-play-1.0 |
| HLS | `http://192.168.5.61:8888/camera/index.m3u8` | 浏览器、VLC |
| WebRTC | `http://192.168.5.61:8889/camera` | 浏览器（MediaMTX 内置页） |

---

## 四、启动检查机制（新增）

本脚本内置**两级启动检查**，专门为开机自启场景（systemd / Startup Applications）而设计，解决两类典型问题：
1. **永久故障**（如 JetPack 升级弄丢 NV 插件、PATH 缺 gst）：立即退出并返回明确码，不做无意义重试
2. **启动时序**（如 mediamtx 没起来、网卡未就绪、摄像头电源没开）：给出明确提示，再走正常 5 秒重连

### 4.1 永久预检 Preflight（只运行 1 次，不通过 → exit 2）

**触发时机**：`main()` 开头，`parse_args()` 之后、`find_lan_ip()` 之前

**检查项 1：gst-launch-1.0 二进制存在**
- 方法：`shutil.which("gst-launch-1.0")`
- 失败：打印 PREFLIGHT FAIL + 安装提示

**检查项 2：8 个 GStreamer 必需元素全部可用**
- 对 `REQUIRED_ELEMENTS` 列表每项各调一次 `gst-inspect-1.0 <elem>`，返回码 0 视为通过
- 缺失清单：`rtspsrc`, `rtph265depay`, `h265parse`, `nvv4l2decoder`, `nvv4l2h264enc`, `h264parse`, `flvmux`, `rtmpsink`
- 失败：列出缺失元素并给出对应安装提示（NV 插件 / 普通插件）

**为什么只跑 1 次？**
这几项依赖（JetPack / apt 包）不会在运行中凭空出现。在开机自启场景如果每 5 秒刷一次 `apt install ...`，会把 journal 日志灌满。让 systemd 的 `Restart=on-failure + RestartPreventExitStatus=2` 来处理即可。

### 4.2 就绪探针 Readiness Probe（每轮 attempt 前跑）

**触发时机**：进入 while 循环后，每次 `Popen` 启动子进程之前

探针都是 1 秒超时的轻量 TCP connect，不发送任何协议请求，所以速度很快、副作用很小。

#### 探针 A：MediaMTX RTMP ingest（127.0.0.1:1935）
- 失败时输出：
  ```
  probe: MediaMTX RTMP 127.0.0.1:1935 -> NOT READY
    Hint: MediaMTX not ready. Wait 5s or run: systemctl status mediamtx
  ```
- 典型场景：systemd 忘写 `After=mediamtx.service`；或 mediamtx 自己崩溃重启中

#### 探针 B：摄像头 RTSP 端口（192.168.144.25:8554）
- 失败时输出：
  ```
  probe: Camera 192.168.144.25:8554 -> NOT REACHABLE
    Hint: Camera unreachable. Check cable / 192.168.144.x route
  ```
- 典型场景：无人机冷启动时摄像头还在初始化（等 10–20 秒正常）；网线/电源线松脱；192.168.144.x 网段路由尚未就绪

**注意**：探针失败只是打印提示 + Hint，**仍照常启动 gst 子进程**。因为 TCP 端口打开 ≠ RTSP 服务就绪，gst-launch 自己的 rtspsrc 握手失败才是最终依据。探针只做"早发现早提示"用。

---

## 五、退出码约定（配合自启策略）

| 退出码 | 含义 | 触发条件 | 建议自启策略 |
|---|---|---|---|
| **0** (EXIT_OK) | 正常退出 | 用户 Ctrl+C 或 SIGTERM 信号 | 不重启（Restart=on-failure 即可） |
| **2** (EXIT_PREFLIGHT) | 预检永久失败 | gst 二进制/任意 8 个插件缺失 | **禁止重试**（`RestartPreventExitStatus=2`），修环境后手动启动 |
| **1** / 其他 | 启动异常 | Popen 抛其它非 FileNotFoundError（极端情况） | 让 systemd 按 Restart=on-failure 重试 |
| **124** | 被外部 timeout(1) 杀 | 手动测试时用了 `timeout N python3 ...` | 与自启无关 |

---

## 六、开机自启配置（两种方式）

### 6.1 推荐：systemd service（无头启动、随网络/服务就绪）

**优点**：不需要登录桌面；可配置 `After=mediamtx.service` 避免时序问题；日志查 `journalctl -u rtsp-relay`。

新建 `/etc/systemd/system/rtsp-relay.service`：
```ini
[Unit]
Description=RTSP Relay (NVDEC H265 -> NVENC H264 -> MediaMTX)
Documentation=file:///home/nvidia/rtsp-relay/README-zh.md
# 关键：等网络 + mediamtx 就绪再启动，否则 probe 会一直 NOT READY
After=network-online.target mediamtx.service
Wants=network-online.target mediamtx.service

[Service]
Type=simple
User=nvidia
WorkingDirectory=/home/nvidia/rtsp-relay
# 可按需修改 --bitrate；不用参数则走 DEFAULT_BITRATE_KBPS 常量
ExecStart=/usr/bin/python3 /home/nvidia/rtsp-relay/rtsp-relay.py --bitrate 500
Restart=on-failure
RestartSec=8
# 永久失败（预检 exit 2）不重试，避免日志刷屏
RestartPreventExitStatus=2
StandardOutput=journal
StandardError=journal
# 收到 systemctl stop 时走 SIGTERM → 信号处理器 → SIGINT 给 gst → EOS 停
KillSignal=SIGTERM
TimeoutStopSec=12

[Install]
WantedBy=multi-user.target
```

启用命令：
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now rtsp-relay.service
```

运维命令：
```bash
sudo systemctl status rtsp-relay.service       # 状态
journalctl -u rtsp-relay.service -f             # 实时日志
sudo systemctl restart rtsp-relay.service       # 重启（改 --bitrate 后）
sudo systemctl disable --now rtsp-relay.service # 停+禁用自启
```

### 6.2 备选：GNOME Startup Applications（桌面登录后才启动）

适用场景：有显示器/桌面会话，需要手动登录后启动。

1. 打开 **Startup Applications** 应用
2. 点 Add：
   - **Name**：RTSP Relay
   - **Command**：`/usr/bin/python3 /home/nvidia/rtsp-relay/rtsp-relay.py --bitrate 500`
   - **Comment**：NVDEC+NVENC RTSP 转码中继
3. 保存，下次登录桌面会自动启动

**缺点**：必须等 nvidia 用户登录桌面后才启动，无头/远程设备不推荐。
