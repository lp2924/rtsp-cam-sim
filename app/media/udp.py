"""UDP 输出：让同一路视频源除了 RTSP 之外，再按实时速率把 MPEG-TS 直接发到 UDP/RTP。

为什么不复用 ``rtsp/server.py`` 里的自研 RTP 打包器？
  · RTSP 需要多客户端会话共享、按会话维护 SSRC / 时间戳 / RTCP，还要处理中途接入；
  · UDP 输出没有握手、没有会话，目的只是一个固定地址，本质是「像摄像机一样持续吐流」，
    交给 ffmpeg 的 udp / rtp muxer 最省事，也更接近真实设备的输出形态；
  · 因此这里不需要 TS 解复用和逐帧节流，直接让 ffmpeg 负责打包与发送。

关键点：本地文件一定要带 ``-re``（按实时速率读取），否则 ffmpeg 会全速读完整个文件，
瞬间把码流灌满网络，接收端只能看到丢包花屏。
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from typing import Deque, List, Optional, Tuple

from ..models import StreamSpec, is_network_source
from . import bilibili
from .pipeline import CREATE_NO_WINDOW, build_udp_cmd

# RTP 形态要额外落一份 SDP：VLC 能直接吃 rtp://@host:port，
# 但 ffmpeg 家族（ffplay / ffprobe）收纯 RTP 必须靠 SDP 才知道负载是 MPEG-TS。
_SAFE_ID_RE = re.compile(r"[^0-9A-Za-z_.-]+")


def sdp_dir() -> str:
    """SDP 落盘目录：优先 %LOCALAPPDATA%\\RtspCamSim\\sdp，退回到系统临时目录。"""
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    path = os.path.join(base, "RtspCamSim", "sdp")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        path = os.path.join(tempfile.gettempdir(), "RtspCamSim-sdp")
        os.makedirs(path, exist_ok=True)
    return path


def sdp_path_for(spec: StreamSpec) -> str:
    stem = _SAFE_ID_RE.sub("_", f"{spec.id}-{spec.udp_port}")
    return os.path.join(sdp_dir(), f"{stem}.sdp")

# ffmpeg `-progress` 输出的键值行；只关心帧数，其余键直接忽略（避免刷日志）
_PROGRESS_KEYS = {
    "fps", "bitrate", "total_size", "out_time_us", "out_time_ms", "out_time",
    "dup_frames", "drop_frames", "speed", "progress", "stream_0_0_q",
}
_FRAME_RE = re.compile(r"^frame=(\d+)$")
_PROGRESS_RE = re.compile(r"^([a-z0-9_]+)=(.*)$")


class UdpSender:
    """一路 UDP 输出（一个 ffmpeg 进程，不参与 RTSP 会话管理）。"""

    kind = "udp"

    def __init__(self, spec: StreamSpec, ffmpeg: str, *, preset: str = "veryfast",
                 rtsp_input_transport: str = "tcp", bilibili_cookie: str = "",
                 bilibili_require_fhd: bool = True, log=None):
        self.spec = spec
        self.ffmpeg = ffmpeg
        self.preset = preset
        self.rtsp_input_transport = rtsp_input_transport
        self.bilibili_cookie = bilibili_cookie
        self.bilibili_require_fhd = bilibili_require_fhd
        self.is_network = is_network_source(spec.source)
        self.loop = bool(getattr(spec, "loop", True))
        self._log = log or (lambda level, msg: None)
        self._bili_info: Optional[dict] = None
        self.source_note = ""

        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._stopping = False
        self._err_lines: Deque[str] = deque(maxlen=30)

        self.state = "idle"                 # idle / starting / running / error / stopped
        self.last_error = ""
        self.frame_count = 0                # 累计出帧数（跨多次进程/循环）
        self._frame_base = 0                # 本轮进程启动时的累计值，progress 的 frame= 是每进程计数
        self.byte_count = 0
        self.sdp_path = ""                  # RTP 形态下落的 SDP 文件（mpegts 为空）
        self._last_clean_eof = False
        self.started_at = 0.0

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        if not self.spec.source.strip():
            self.state = "error"
            self.last_error = "未设置视频源"
            self._log("error", f"[{self.spec.name}] {self.last_error}")
            return
        if not self.is_network and not os.path.isfile(self.spec.source):
            self.state = "error"
            self.last_error = f"视频文件不存在：{self.spec.source}"
            self._log("error", f"[{self.spec.name}] {self.last_error}")
            return
        self._stopping = False
        self.state = "starting"
        self.last_error = ""
        self._err_lines.clear()
        self.frame_count = 0
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._run, name=f"udp-{self.spec.id}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopping = True
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=4)
        self._thread = None
        if self.state != "error":
            self.state = "stopped"
        self._log("info", f"[{self.spec.name}] 已停止")

    @property
    def running(self) -> bool:
        return self.state in ("starting", "running")

    @property
    def client_count(self) -> int:
        """UDP 是无连接协议，统计不到接收端数量，界面统一显示「—」。"""
        return 0

    # ------------------------------------------------------------------ #
    def _resolve_source(self) -> Tuple[str, List[str]]:
        """哔哩哔哩视频页换成直链（每次重连都重新解析，直链签名会过期）。"""
        source = self.spec.source
        if not bilibili.is_bilibili_url(source):
            return source, []
        info = bilibili.resolve(
            source, cookie=self.bilibili_cookie,
            min_height=1080 if self.bilibili_require_fhd else 0,
        )
        self._bili_info = info
        self.source_note = (f"{info['title'][:24]}｜{info['width']}×{info['height']} "
                            f"{info['quality_name']} {info['codecs']}")
        self._log("info", f"[{self.spec.name}] 已解析哔哩哔哩：{self.source_note}")
        return info["url"], bilibili.ffmpeg_input_args(info)

    def _run(self) -> None:
        attempt = 0
        loops = 0
        while not self._stopping:
            self._run_once()
            if self._stopping:
                break
            if self._last_clean_eof:
                attempt = 0
                if not self.loop:
                    self.state = "stopped"
                    self._log("info", f"[{self.spec.name}] 播放结束，UDP 输出已停止（未开启循环）")
                    break
                loops += 1
                self.state = "starting"
                self._log("info", f"[{self.spec.name}] 播放结束，第 {loops} 次循环重播")
                self._pause(0.2)
                continue
            if not self.is_network:
                break
            attempt += 1
            delay = min(30, 3 * attempt)
            self.state = "starting"
            self._log("warn", f"[{self.spec.name}] 视频源中断，{delay} 秒后第 {attempt} 次重连")
            self._pause(delay)

    def _pause(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while not self._stopping:
            left = end - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(0.2, left))

    def _run_once(self) -> None:
        spec = self.spec
        frames0 = self.frame_count
        self._frame_base = frames0          # 新进程的 frame= 从 1 重新数，加回这个基数才是累计值
        self._last_clean_eof = False
        try:
            source, input_args = self._resolve_source()
        except bilibili.ResolveError as exc:
            self.state = "error"
            self.last_error = f"哔哩哔哩解析失败：{exc}"
            self._log("error", f"[{spec.name}] {self.last_error}")
            return

        target = spec.udp_send_url()
        sdp_file = ""
        if (spec.udp_format or "mpegts").lower() == "rtp":
            try:
                sdp_file = sdp_path_for(spec)
            except OSError as exc:               # 目录不可写也不影响发送，只是没有 SDP
                self._log("warn", f"[{spec.name}] 无法创建 SDP 目录：{exc}")
                sdp_file = ""
        self.sdp_path = sdp_file
        cmd = build_udp_cmd(
            self.ffmpeg, source, target,
            codec=spec.codec, width=spec.width, height=spec.height,
            fps=spec.fps, kbps=spec.kbps, udp_format=spec.udp_format,
            ttl=spec.udp_ttl, preset=self.preset,
            rtsp_input_transport=self.rtsp_input_transport,
            network=self.is_network, loop=self.loop, input_args=input_args,
            sdp_file=sdp_file or None,
        )
        log_text = " ".join(cmd)
        if self._bili_info:                     # 别把 SESSDATA 写进日志
            log_text = bilibili.mask_secret(log_text, self._bili_info)
        self._log("info", f"[{spec.name}] UDP 发送：{log_text}")
        if sdp_file:
            self._log("info", f"[{spec.name}] RTP 的 SDP 文件：{sdp_file}"
                              f"（ffplay/ffprobe 用它收流，VLC 可直接开 {spec.udp_url()}）")

        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, bufsize=0, creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            self.state = "error"
            self.last_error = f"无法启动 ffmpeg：{exc}"
            self._log("error", f"[{spec.name}] {self.last_error}")
            return

        self._proc = proc
        drain = threading.Thread(target=self._drain, args=(proc,), daemon=True)
        drain.start()

        begun = time.monotonic()
        while not self._stopping and proc.poll() is None:
            if self.state == "starting" and self.frame_count > frames0:
                self.state = "running"
                self.last_error = ""            # 恢复了就把上一轮的报错清掉
                self._log("info", f"[{spec.name}] 正在发送：{spec.udp_url()}"
                                  f"（{spec.udp_format_text}）")
            elif self.state == "starting" and time.monotonic() - begun > 8:
                # 没有进度输出但进程还活着：按已启动处理，避免界面一直卡在「启动中」
                self.state = "running"
                self.last_error = ""
                self._log("warn", f"[{spec.name}] 未收到进度输出，进程仍在运行"
                                  f"（{spec.udp_url()}）")
            time.sleep(0.15)

        rc = proc.poll()
        if self._stopping:
            return
        # 等一会儿 stderr 收尾：进程刚退出时最后几行可能还在管道里，
        # 不等就会读到空尾巴，界面只剩一句「意外退出」，什么线索都没有
        drain.join(timeout=1.5)
        # rc=0 且（出过帧 或 已经正常跑了几秒）= 这段片子播完了，不是故障。
        # 短片子（2 秒）可能来不及打一条 frame= 进度，所以留了时间兜底。
        ran_seconds = time.monotonic() - begun
        if rc == 0 and (self.frame_count > frames0 or ran_seconds > 5):
            self._last_clean_eof = True
            self.last_error = ""
        elif self.state != "error":
            self.state = "error"
            tail = "\n".join(list(self._err_lines)[-3:])
            if not tail:
                tail = (f"ffmpeg 已退出（返回码 {rc}），没有任何错误输出；"
                        f"多为视频源断流/直链失效导致的空退出，稍后会自动重连")
            self.last_error = tail
            self._log("error", f"[{spec.name}] UDP 输出失败：{tail}")

    # ------------------------------------------------------------------ #
    def _drain(self, proc: subprocess.Popen) -> None:
        """读 stderr：解析 -progress 的帧数，其余按告警记录。"""
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                matched = _FRAME_RE.match(line)
                if matched:
                    # frame= 是「本进程」的计数，从 1 重新数；加基数还原成累计值，
                    # 否则每轮循环都会把界面上的帧数打回去，还会让「正常播完」被误判成失败
                    self.frame_count = self._frame_base + int(matched.group(1))
                    if self.state == "starting" and self.frame_count > 0:
                        self.state = "running"
                    continue
                key = _PROGRESS_RE.match(line)
                if key and key.group(1) in _PROGRESS_KEYS:
                    continue                    # 进度块的其它字段，不写日志
                self._err_lines.append(line)
                if not self._stopping and self.state != "error":
                    self._log("warn", f"[{self.spec.name}] {line}")
        except Exception:
            pass
