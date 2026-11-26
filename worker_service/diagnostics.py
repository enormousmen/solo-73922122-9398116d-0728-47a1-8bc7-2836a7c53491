"""事件循环卡顿诊断：监控线程 + 旁路诊断 HTTP 服务 + 演示用阻塞/等待函数。

设计要点（对应需求）：

1. 事件循环里有一个 0.1s 周期的心跳任务，每次被调度就调用 :meth:`LoopMonitor.loop_beat`
   记录“循环最近一次推进时间”。
2. 独立的守护监控线程每 0.1s 检查一次：循环连续 ``STALL_THRESHOLD_SECONDS``（1 秒）
   没有推进，就用 ``sys._current_frames()`` 采集**循环线程当前真实的 Python 调用栈**。
3. 监控线程与诊断 HTTP 服务都跑在事件循环之外的独立线程/端口上：即使循环线程被
   同步代码（如 ``time.sleep``）彻底阻塞，worker 主 HTTP 接口无响应，调试页仍能通过
   旁路端口拿到卡顿栈。
4. 卡顿记录纯内存保存，且每个进程只保留本次运行的最近一次；进程重启后监控对象重建，
   旧栈不可能被报成当前卡顿。
5. ``await asyncio.sleep(...)`` 期间循环仍在调度其它任务，心跳照常，不会报卡顿；
   “暂停接收配置”只影响配置轮询，也不会触发卡顿。
"""
from __future__ import annotations

import copy
import json
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from common.timeutil import to_iso, utcnow

# 连续多久未推进判定为卡顿
STALL_THRESHOLD_SECONDS = 1.0
# 监控线程检查周期 / 循环心跳周期
MONITOR_INTERVAL_SECONDS = 0.1
HEARTBEAT_INTERVAL_SECONDS = 0.1
# 卡顿中栈的刷新周期
STACK_REFRESH_SECONDS = 0.5
# 演示用等待时长（题目要求 3 秒）
BLOCK_SECONDS = 3.0


def synchronous_block(seconds: float = BLOCK_SECONDS) -> None:
    """故意同步阻塞事件循环线程（演示用）。

    ``time.sleep`` 不会让出事件循环，调用期间该 worker 的所有 asyncio 任务
    （含全部 HTTP 处理）都停住，监控线程会在 1 秒后抓到停在本函数里的调用栈。
    """
    time.sleep(float(seconds))


class LoopMonitor:
    """持有卡顿状态并在独立线程中监控事件循环推进情况。"""

    def __init__(self, worker_id: str, diag_port: int):
        self.worker_id = worker_id
        self.diag_port = int(diag_port)

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._http_server: Optional[DiagHTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None

        self._loop_thread_ident: Optional[int] = None
        self._loop_thread_name: Optional[str] = None
        # 循环最近一次推进的单调时钟与墙上时间
        self._last_beat_mono: float = time.monotonic()
        self._last_beat_wall: str = to_iso(utcnow())
        # 本次卡顿的起点（检测瞬间冻结的最后推进时刻）
        self._frozen_stall_start_mono: Optional[float] = None
        self._last_stack_capture_mono: float = 0.0
        # 最近一次卡顿记录（每个进程只留这一条；新卡顿覆盖旧卡顿）
        self._stall: Optional[Dict[str, Any]] = None
        self._stall_open: bool = False

    # ------------------------------------------------------------ 生命周期
    def attach(self, loop_thread: Optional[threading.Thread] = None) -> None:
        """绑定事件循环线程（必须在事件循环线程内、loop 启动后调用）。"""
        thread = loop_thread or threading.current_thread()
        self._loop_thread_ident = thread.ident
        self._loop_thread_name = thread.name
        # 绑定时刻先打一个点，避免启动初期被误判
        self._last_beat_mono = time.monotonic()
        self._last_beat_wall = to_iso(utcnow())

    def start(self) -> None:
        """启动监控线程与旁路诊断 HTTP 服务（均为守护线程，不阻止进程退出）。"""
        self._http_server = DiagHTTPServer(("0.0.0.0", self.diag_port), self)
        self._http_thread = threading.Thread(
            target=self._http_server.serve_forever,
            name=f"{self.worker_id}-diag-http",
            daemon=True,
        )
        self._http_thread.start()

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"{self.worker_id}-stall-monitor", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._http_server is not None:
            try:
                self._http_server.shutdown()
                self._http_server.server_close()
            except Exception:  # noqa: BLE001 - 关闭路径尽力而为
                pass

    # ------------------------------------------------------------ 循环心跳
    def loop_beat(self) -> None:
        """事件循环心跳任务调用：表示循环刚刚成功推进了一次。"""
        with self._lock:
            self._last_beat_mono = time.monotonic()
            self._last_beat_wall = to_iso(utcnow())

    # ------------------------------------------------------------ 监控主循环
    def _run(self) -> None:
        while not self._stop_event.wait(MONITOR_INTERVAL_SECONDS):
            try:
                self._check_once()
            except Exception:  # noqa: BLE001 - 监控线程永不退出
                traceback.print_exc()

    def _check_once(self) -> None:
        now_mono = time.monotonic()
        now_wall = to_iso(utcnow())
        with self._lock:
            gap = now_mono - self._last_beat_mono
            if gap >= STALL_THRESHOLD_SECONDS:
                if not self._stall_open:
                    # 首次检测到卡顿：冻结起点并抓栈
                    self._stall_open = True
                    self._frozen_stall_start_mono = self._last_beat_mono
                    frames, stack_text = self._capture_stack_locked()
                    self._last_stack_capture_mono = now_mono
                    self._stall = {
                        "status": "stalling",
                        "threshold_seconds": STALL_THRESHOLD_SECONDS,
                        "started_at": self._last_beat_wall,
                        "detected_at": now_wall,
                        "recovered_at": None,
                        "stall_seconds": round(gap, 3),
                        "stack_captured_at": now_wall,
                        "loop_thread_ident": self._loop_thread_ident,
                        "loop_thread_name": self._loop_thread_name,
                        "frames": frames,
                        "stack_text": stack_text,
                    }
                else:
                    # 卡顿持续：刷新时长，周期性刷新栈，保证栈是“当前”栈
                    assert self._stall is not None
                    self._stall["stall_seconds"] = round(gap, 3)
                    if now_mono - self._last_stack_capture_mono >= STACK_REFRESH_SECONDS:
                        frames, stack_text = self._capture_stack_locked()
                        self._last_stack_capture_mono = now_mono
                        self._stall["frames"] = frames
                        self._stall["stack_text"] = stack_text
                        self._stall["stack_captured_at"] = now_wall
                return

            if self._stall_open:
                # 循环恢复推进：回填完整卡顿时长，状态转 recovered，记录保留
                assert self._stall is not None and self._frozen_stall_start_mono is not None
                duration = now_mono - self._frozen_stall_start_mono
                self._stall["status"] = "recovered"
                self._stall["recovered_at"] = now_wall
                self._stall["stall_seconds"] = round(duration, 3)
                self._stall_open = False
                self._frozen_stall_start_mono = None

    def _capture_stack_locked(self) -> Tuple[List[Dict[str, Any]], str]:
        """采集事件循环线程当前真实的 Python 调用栈。"""
        if self._loop_thread_ident is None:
            return [], ""
        frame = sys._current_frames().get(self._loop_thread_ident)
        if frame is None:
            return [], ""
        extracted = traceback.extract_stack(frame)
        frames = [
            {
                "file": item.filename,
                "line": item.lineno,
                "func": item.name,
                "code": item.line or "",
            }
            for item in extracted
        ]
        text = "".join(traceback.format_list(extracted))
        return frames, text

    # ------------------------------------------------------------ 对外快照
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "worker_id": self.worker_id,
                "diag_port": self.diag_port,
                "status": self._stall["status"] if self._stall else "healthy",
                "loop_healthy": not self._stall_open,
                "stall_open": self._stall_open,
                "threshold_seconds": STALL_THRESHOLD_SECONDS,
                "last_loop_progress_at": self._last_beat_wall,
                "monitor_thread_alive": bool(self._thread and self._thread.is_alive()),
                "stall": copy.deepcopy(self._stall),
                "server_time": to_iso(utcnow()),
            }


class _DiagRequestHandler(BaseHTTPRequestHandler):
    server: "DiagHTTPServer"

    def _write_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server 命名约定
        path = urlsplit(self.path).path
        if path == "/diag":
            self._write_json(200, self.server.monitor.snapshot())
        elif path == "/healthz":
            self._write_json(200, {"status": "ok", "role": "stall-diag"})
        else:
            self._write_json(404, {"detail": f"unknown diag path: {path}"})

    def log_message(self, *args: Any) -> None:  # 静默，不污染容器 stdout
        return


class DiagHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, monitor: LoopMonitor):
        self.monitor = monitor
        super().__init__(server_address, _DiagRequestHandler)
