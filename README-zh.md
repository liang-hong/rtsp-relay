# RTSP Relay 说明书

本仓库用于在 Jetson Orin NX 上将摄像头 `RTSP/H.265` 转为 `H.264`，再通过本机 MediaMTX 对外发布。

---

## 一、推荐方案

推荐使用：`systemd + gst-launch-1.0 + MediaMTX`

### 1. 文件需求

仓库中主要文件：

```text
rtsp-relay/
├─ rtsp-relay-gst.service
├─ mediamtx.service
├─ mediamtx_v1.19.3_linux_arm64.tar.gz
└─ README-zh.md
```

系统需具备：

- Jetson Orin NX / Ubuntu 20.04
- `gst-launch-1.0`
- `nvv4l2decoder`
- `nvv4l2h264enc`

快速检查：

```bash
gst-launch-1.0 --version
gst-inspect-1.0 nvv4l2decoder
gst-inspect-1.0 nvv4l2h264enc
```

### 2. 安装与使用

#### 2.1 安装仓库中的 MediaMTX

```bash
# 拉取仓库
cd ~
git clone http://ub20tglh.local:3000/ub20tg/rtsp-relay.git
cd rtsp-relay
# 安装 MediaMTX
tar -xzf mediamtx_v1.19.3_linux_arm64.tar.gz
sudo install mediamtx /usr/local/bin/
sudo mkdir -p /etc/mediamtx
sudo mv mediamtx.yml /etc/mediamtx/
# 安装 MediaMTX 服务
sudo cp mediamtx.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mediamtx.service
```

检查：

```bash
systemctl status mediamtx.service
```

#### 2.2 安装并启动转发服务

```bash
sudo cp rtsp-relay-gst.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rtsp-relay-gst.service
```

检查：

```bash
systemctl status rtsp-relay-gst.service
```

常用命令：

```bash
sudo systemctl restart rtsp-relay-gst.service # 重启服务
sudo systemctl stop rtsp-relay-gst.service # 停止服务
journalctl -u rtsp-relay-gst.service -n 50 # 查看日志
```

视频流拉流/查看地址：
- RTSP: `rtsp://<Jetson_IP>:8554/camera`
- HLS: `http://<Jetson_IP>:8888/camera/index.m3u8`
- WebRTC: `http://<Jetson_IP>:8889/camera`

### 3. 可修改的重要参数

修改 `rtsp-relay-gst.service` 里的 `ExecStart=`：

- 输入地址：`location=rtsp://192.168.144.25:8554/main.264`
- 输出码率：`bitrate=500000`
- 输出路径：`rtmp://127.0.0.1:1935/camera`
- 拉流延迟：`latency=200`

修改后重新安装并启动转发服务

---

## 二、备用方案

备用方案为：`Python + gst-launch-1.0 + MediaMTX`

### 1. 文件需求

```text
rtsp-relay/
├─ rtsp-relay.py
├─ rtsp-relay.service
├─ mediamtx.service
├─ mediamtx_v1.19.3_linux_arm64.tar.gz
└─ README-zh.md
```

### 2. 安装与使用

MediaMTX 安装方式与推荐方案相同。

手动运行：

```bash
python3 /home/nvidia/rtsp-relay/rtsp-relay.py --bitrate 500
```

安装 service：

```bash
sudo cp /home/nvidia/rtsp-relay/rtsp-relay.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rtsp-relay.service
```

### 3. 可修改的重要参数

可改位置有两处：

1. `/home/nvidia/rtsp-relay/rtsp-relay.py`
   - `INPUT_RTSP`
   - `OUTPUT_PATH`
   - `DEFAULT_BITRATE_KBPS`

2. `/home/nvidia/rtsp-relay/rtsp-relay.service`
   - `ExecStart=... --bitrate 500`

这个方案需要同时维护脚本常量和 service 参数，所以仅作为备用。
