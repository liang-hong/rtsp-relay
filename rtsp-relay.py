#!/usr/bin/env python3
import argparse
import fcntl
import os
import signal
import socket
import struct
import shutil
import subprocess
import sys
import time

# exit codes:
#   0 -> normal exit (Ctrl+C)
#   2 -> preflight permanent failure (no retry)
# 124 -> killed by timeout(1) (external)
EXIT_OK = 0
EXIT_PREFLIGHT = 2

# config: input source
INPUT_RTSP = "rtsp://192.168.144.25:8554/main.264"
# config: mediamtx publish path
OUTPUT_PATH = "camera"
# config: mediamtx local endpoint
MEDIAMTX_HOST = "127.0.0.1"
# config: RTSP -> client port
MEDIAMTX_RTSP_PORT = 8554
# config: RTMP -> ingest port
MEDIAMTX_RTMP_PORT = 1935
# config: default H.264 bitrate kbps
DEFAULT_BITRATE_KBPS = 500
# config: reconnect interval seconds
RECONNECT_DELAY = 5

# preflight: gst-launch-1.0 binary name
GST_BIN = "gst-launch-1.0"
# preflight: required gstreamer elements (fail permanently if missing)
REQUIRED_ELEMENTS = [
    "rtspsrc",        # RTSP pull
    "rtph265depay",   # RTP H265 depay
    "h265parse",      # H265 parser
    "nvv4l2decoder",  # NVIDIA HEVC hardware decode (NVDEC)
    "nvv4l2h264enc",  # NVIDIA H264 hardware encode (NVENC)
    "h264parse",      # H264 parser
    "flvmux",         # FLV mux
    "rtmpsink",       # RTMP push
]
# preflight: TCP connect timeout for readiness probes
PROBE_TIMEOUT = 1.0

# runtime: gstreamer subprocess
proc = None
# runtime: shutdown flag
shutdown = False


# args: parse --bitrate
def parse_args():
    p = argparse.ArgumentParser(description="RTSP Relay with NVIDIA hardware decode/encode")
    p.add_argument("--bitrate", type=int, default=DEFAULT_BITRATE_KBPS,
                   help="Output H.264 bitrate in kbps (default: {})".format(DEFAULT_BITRATE_KBPS))
    return p.parse_args()


# preflight: GST_BIN binary + all REQUIRED_ELEMENTS loaded
# returns True on success; prints + returns False on any missing
def preflight_check():
    ok = True
    # binary check
    bin_path = shutil.which(GST_BIN)
    if not bin_path:
        print("[rtsp-relay] PREFLIGHT FAIL: '{}' executable not found in PATH".format(GST_BIN))
        print("[rtsp-relay]   Hint: apt install gstreamer1.0-tools gstreamer1.0-plugins-...")
        ok = False
    else:
        print("[rtsp-relay] PREFLIGHT OK : {} -> {}".format(GST_BIN, bin_path))

    # plugin check: for each element, run gst-inspect-1.0 element
    missing = []
    for elem in REQUIRED_ELEMENTS:
        try:
            r = subprocess.run(
                ["gst-inspect-1.0", elem],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if r.returncode != 0:
                missing.append(elem)
        except Exception:
            missing.append(elem)
    if missing:
        print("[rtsp-relay] PREFLIGHT FAIL: missing GStreamer elements: {}".format(", ".join(missing)))
        print("[rtsp-relay]   nvv4l2decoder/nvv4l2h264enc: NVIDIA JetPack gstreamer packages required")
        print("[rtsp-relay]   rtmpsink/rtspsrc: apt install gstreamer1.0-plugins-bad (rtmpsink) + good/ugly")
        ok = False
    else:
        print("[rtsp-relay] PREFLIGHT OK : all {} GStreamer elements present".format(len(REQUIRED_ELEMENTS)))

    return ok


# probe: TCP connect to host:port, True if open (timeout=PROBE_TIMEOUT seconds)
def _tcp_probe(host, port):
    try:
        s = socket.create_connection((host, port), timeout=PROBE_TIMEOUT)
        s.close()
        return True
    except OSError:
        return False


# probe: MediaMTX RTMP ingest (localhost:1935) reachable?
def mediamtx_ready():
    return _tcp_probe(MEDIAMTX_HOST, MEDIAMTX_RTMP_PORT)


# probe: input camera RTSP source reachable? (best-effort)
def camera_reachable():
    try:
        host_port = INPUT_RTSP.split("/")[2]  # e.g. "192.168.144.25:8554"
        host, port = host_port.rsplit(":", 1)
        return _tcp_probe(host, int(port))
    except (ValueError, IndexError):
        return True  # can't parse -> skip probe


# find 192.168.5.x on any interface
def find_lan_ip():
    prefix = "192.168.5."
    try:
        # method 1: netifaces
        import netifaces
    except ImportError:
        # method 2: fallback route -> socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip.startswith(prefix):
                return ip
        except Exception:
            pass
        finally:
            s.close()
        # method 3: ioctl common ifaces
        for ifname in [b"eth0", b"eth1", b"wlan0", b"wlan1"]:
            ip = _get_ip_from_iface(ifname)
            if ip and ip.startswith(prefix):
                return ip
        return None

    # netifaces: iterate all interfaces
    for iface in netifaces.interfaces():
        addrs = netifaces.ifaddresses(iface)
        if netifaces.AF_INET not in addrs:
            continue
        for addr in addrs[netifaces.AF_INET]:
            ip = addr.get("addr", "")
            if ip.startswith(prefix):
                return ip
    return None


# ioctl SIOCGIFADDR -> IPv4 of iface
def _get_ip_from_iface(ifname_bytes):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        return socket.inet_ntoa(fcntl.ioctl(
            s.fileno(),
            0x8915,
            struct.pack("256s", ifname_bytes[:15])
        )[20:24])
    except OSError:
        return None
    finally:
        s.close()


# pipeline: H265 RTSP -> NVDEC -> NVENC H264 -> RTMP
def build_pipeline(bitrate_kbps):
    # kbps -> bps
    bitrate_bps = bitrate_kbps * 1000
    output_rtmp = "rtmp://{}:{}/{}".format(MEDIAMTX_HOST, MEDIAMTX_RTMP_PORT, OUTPUT_PATH)
    return [
        "gst-launch-1.0", "-e",
        "rtspsrc",
        "location={}".format(INPUT_RTSP),
        "latency=200",
        "protocols=tcp",
        "!",
        "rtph265depay",  # RTP H265 -> ES H265
        "!",
        "h265parse",     # H265 stream parser
        "!",
        "nvv4l2decoder", # NVDEC: H265 -> NV12 NVMM
        "!",
        "video/x-raw(memory:NVMM),format=NV12",  # caps: NVMM NV12
        "!",
        "nvv4l2h264enc", # NVENC: NV12 -> H264
        "bitrate={}".format(bitrate_bps),
        "preset-level=1",   # UltraFastPreset
        "profile=2",        # Main Profile
        "iframeinterval=60",# IDR every 60 frames
        "!",
        "h264parse",     # H264 stream parser
        "config-interval=1",  # inject SPS/PPS every 1 frame
        "!",
        "flvmux",        # H264 -> FLV container
        "streamable=true",
        "!",
        "rtmpsink",      # FLV -> RTMP push to MediaMTX
        "location={}".format(output_rtmp),
    ]


# subprocess lifecycle: SIGINT -> TERM -> KILL
def stop_proc():
    global proc
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)  # graceful: -e EOS
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()  # SIGTERM
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()  # SIGKILL
    except Exception:
        try:
            proc.kill()  # last resort
        except Exception:
            pass
    proc = None


# signal: Ctrl+C / SIGTERM handler
def handle_sigint(signum, frame):
    global shutdown
    shutdown = True
    print("\n[rtsp-relay] Received Ctrl+C, shutting down...")
    stop_proc()


# main loop: preflight -> start -> monitor -> reconnect
def main():
    global proc, shutdown
    args = parse_args()
    signal.signal(signal.SIGINT, handle_sigint)
    signal.signal(signal.SIGTERM, handle_sigint)

    # ---- preflight (run ONCE before loop; PERMANENT failures -> exit 2) ----
    print("[rtsp-relay] === preflight ===")
    if not preflight_check():
        print("[rtsp-relay] === preflight FAILED, exit code {} (no retry) ===".format(EXIT_PREFLIGHT))
        sys.exit(EXIT_PREFLIGHT)
    print("[rtsp-relay] === preflight PASSED ===")

    # IP discovery -> print client URLs
    lan_ip = find_lan_ip()
    if lan_ip:
        print("[rtsp-relay] Found LAN IP: {}".format(lan_ip))
        print("[rtsp-relay] Output URL (RTSP): rtsp://{}:{}/{}".format(lan_ip, MEDIAMTX_RTSP_PORT, OUTPUT_PATH))
        print("[rtsp-relay] Output URL (HLS) : http://{}:8888/{}/index.m3u8".format(lan_ip, OUTPUT_PATH))
    else:
        print("[rtsp-relay] WARNING: Could not find 192.168.5.x IP on any interface (network may still be coming up)")
    print("[rtsp-relay] Input : {}".format(INPUT_RTSP))
    print("[rtsp-relay] Bitrate: {} kbps".format(args.bitrate))

    pipeline = build_pipeline(args.bitrate)
    print("[rtsp-relay] Pipeline: {}".format(" ".join(pipeline)))

    # permanent retry loop
    attempt = 0
    while not shutdown:
        attempt += 1
        # ---- transient readiness probes (per attempt; still enter retry on failure) ----
        mediamtx_ok = mediamtx_ready()
        camera_ok = camera_reachable()
        print("[rtsp-relay] Starting attempt #{}...".format(attempt))
        print("[rtsp-relay]   probe: MediaMTX RTMP {}:{} -> {}".format(
            MEDIAMTX_HOST, MEDIAMTX_RTMP_PORT, "OK" if mediamtx_ok else "NOT READY"))
        print("[rtsp-relay]   probe: Camera {} -> {}".format(
            INPUT_RTSP.split("/")[2], "OK" if camera_ok else "NOT REACHABLE"))
        if not mediamtx_ok:
            print("[rtsp-relay]   Hint: MediaMTX not ready. Wait {}s or run: systemctl status mediamtx".format(
                RECONNECT_DELAY))
        if not camera_ok:
            print("[rtsp-relay]   Hint: Camera unreachable. Check cable / 192.168.144.x route")

        try:
            # spawn gst-launch-1.0 subprocess
            proc = subprocess.Popen(
                pipeline,
                stdout=None,
                stderr=None,
            )
        except FileNotFoundError:
            # should have been caught by preflight; defensive
            print("[rtsp-relay] ERROR: gst-launch-1.0 not found. Is GStreamer installed?")
            sys.exit(EXIT_PREFLIGHT)
        except Exception as e:
            print("[rtsp-relay] Failed to start: {}".format(e))
            if shutdown:
                break
            print("[rtsp-relay] Waiting {}s before retry...".format(RECONNECT_DELAY))
            time.sleep(RECONNECT_DELAY)
            continue

        # block until gst process exit
        ret = proc.wait()
        proc = None
        if shutdown:
            break
        print("[rtsp-relay] GStreamer exited with code {}".format(ret))
        # reconnect delay: 0.1s x N for fast shutdown response
        print("[rtsp-relay] Waiting {}s before retry...".format(RECONNECT_DELAY))
        for _ in range(RECONNECT_DELAY * 10):
            if shutdown:
                break
            time.sleep(0.1)

    print("[rtsp-relay] Goodbye.")
    sys.exit(EXIT_OK)


if __name__ == "__main__":
    main()
