"""worker 服务：轮询管理端配置 + 本地到期看门狗 + 样例日志/状态 API。"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, Query
from pydantic import BaseModel, Field

from common.timeutil import to_iso, utcnow
from worker_service import sample_module
from worker_service.diagnostics import (
    BLOCK_SECONDS,
    HEARTBEAT_INTERVAL_SECONDS,
    LoopMonitor,
    synchronous_block,
)
from worker_service.state import WorkerState

# ---------------------------------------------------------------- 环境配置
WORKER_ID = os.getenv("WORKER_ID", "worker1")
ADMIN_URL = os.getenv("ADMIN_URL", "http://admin:8000").rstrip("/")
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "1.0"))
DATA_DIR = Path(os.getenv("WORKER_DATA_DIR", f".runtime/{WORKER_ID}-data"))
HEARTBEAT_INTERVAL = float(os.getenv("HEARTBEAT_INTERVAL", "5.0"))
# 旁路诊断端口（独立线程的 stdlib HTTP 服务，循环阻塞时仍可响应）
DIAG_PORT = int(os.getenv("DIAG_PORT", "9101"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
)
# 轮询很频繁，屏蔽 httpx/httpcore 的逐请求 INFO，避免淹没样例日志
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
ops_logger = logging.getLogger("worker_service")

ring = sample_module.configure()
state = WorkerState(WORKER_ID, DATA_DIR)
# 卡顿监控（纯内存；进程重启即重建，旧卡顿栈不会被带过来）
monitor = LoopMonitor(WORKER_ID, DIAG_PORT)


async def poll_config_loop(app: FastAPI) -> None:
    """周期性拉取配置。任何失败都不影响本地看门狗按最后截止时间到期。"""
    client: httpx.AsyncClient = app.state.http
    url = f"{ADMIN_URL}/config/{WORKER_ID}"
    while True:
        state.last_poll_attempt_at = to_iso(utcnow())
        try:
            resp = await client.get(url, timeout=httpx.Timeout(4.0, connect=2.0))
            if resp.status_code == 503:
                # 管理端人工暂停下发：收不到任何配置内容，按“通道中断”处理
                first = state.consecutive_failures == 0
                state.consecutive_failures += 1
                state.delivery_paused = True
                state.last_error = "管理端已暂停向该进程下发配置 (HTTP 503)"
                if first:
                    ops_logger.warning("%s: config delivery paused by admin", WORKER_ID)
            else:
                resp.raise_for_status()
                cfg = resp.json()
                recovered = state.consecutive_failures > 0 or state.delivery_paused
                state.apply_config(cfg)
                state.consecutive_failures = 0
                state.delivery_paused = False
                state.last_error = None
                state.last_poll_success_at = to_iso(utcnow())
                if recovered:
                    ops_logger.info("%s: config channel restored", WORKER_ID)
        except Exception as exc:  # noqa: BLE001 - 轮询循环必须永不退出
            first = state.consecutive_failures == 0
            state.consecutive_failures += 1
            state.delivery_paused = False
            state.last_error = f"{type(exc).__name__}: {exc}"
            if first:
                ops_logger.warning(
                    "%s: config poll failed (%s); keep last deadline %s",
                    WORKER_ID,
                    state.last_error,
                    to_iso(state.debug_deadline),
                )
        await asyncio.sleep(POLL_INTERVAL)


async def deadline_watchdog_loop() -> None:
    """每 0.2 秒检查本地截止时间：到点自行结束 DEBUG。"""
    while True:
        try:
            state.expire_locally_if_due()
        except Exception as exc:  # noqa: BLE001
            ops_logger.exception("watchdog error: %s", exc)
        await asyncio.sleep(0.2)


async def heartbeat_loop() -> None:
    tick = 0
    # 启动后稍等，避免和启动日志挤在一起
    await asyncio.sleep(2.0)
    while True:
        tick += 1
        try:
            sample_module.heartbeat_tick(tick)
        except Exception as exc:  # noqa: BLE001
            ops_logger.exception("heartbeat error: %s", exc)
        await asyncio.sleep(HEARTBEAT_INTERVAL)


async def loop_progress_heartbeat() -> None:
    """0.1s 心跳：只要事件循环还能调度任务，就持续刷新“最近推进时间”。

    同步阻塞循环线程时该任务停摆，监控线程据此在 1 秒后判定卡顿；
    而 ``await asyncio.sleep`` 期间循环仍在调度，心跳照常，不会误报。
    """
    while True:
        monitor.loop_beat()
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = httpx.AsyncClient()
    # 在事件循环线程内绑定，监控线程才能抓对线程的调用栈；随后启动旁路线程
    monitor.attach()
    monitor.start()
    tasks = [
        asyncio.create_task(poll_config_loop(app), name="poll-config"),
        asyncio.create_task(deadline_watchdog_loop(), name="deadline-watchdog"),
        asyncio.create_task(heartbeat_loop(), name="heartbeat"),
        asyncio.create_task(loop_progress_heartbeat(), name="loop-progress-heartbeat"),
    ]
    ops_logger.info(
        "worker %s started: admin=%s poll=%.1fs data=%s actual_level=%s deadline=%s diag_port=%s",
        WORKER_ID,
        ADMIN_URL,
        POLL_INTERVAL,
        DATA_DIR,
        sample_module.actual_level_name(),
        to_iso(state.debug_deadline),
        DIAG_PORT,
    )
    try:
        yield
    finally:
        monitor.stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await app.state.http.aclose()


app = FastAPI(title=f"worker {WORKER_ID}", lifespan=lifespan)


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "worker_id": WORKER_ID}


@app.get("/local/state")
async def get_state():
    snap = state.snapshot()
    snap["stall_diagnosis"] = monitor.snapshot()
    return snap


@app.get("/local/logs")
async def get_logs(
    limit: int = Query(200, ge=1, le=1000),
    after_id: int = Query(0, ge=0),
    level: Optional[str] = Query(None),
):
    levels = [lv.strip() for lv in level.split(",")] if level else None
    return {
        "worker_id": WORKER_ID,
        **ring.query(limit=limit, after_id=after_id, levels=levels),
    }


@app.post("/local/write-sample")
async def write_sample():
    result = sample_module.write_sample_batch(origin="web-console")
    result["worker_id"] = WORKER_ID
    return result


# ---------------------------------------------------------------- 卡顿诊断
class DiagnoseRequest(BaseModel):
    seconds: float = Field(default=BLOCK_SECONDS, gt=0, le=30.0)


@app.post("/local/diagnose/block")
async def diagnose_block(body: Optional[DiagnoseRequest] = None):
    """触发 3 秒**同步阻塞**（time.sleep）：整个事件循环停住，应被诊断为卡顿。

    注意：该请求自身也会被阻塞到循环恢复后才能返回；调试页不依赖它的响应，
    而是通过旁路诊断端口（DIAG_PORT）在循环恢复前就看到状态与调用栈。
    """
    seconds = body.seconds if body else BLOCK_SECONDS
    ops_logger.warning(
        "%s: diagnose sync block for %.1fs (event loop will stall)", WORKER_ID, seconds
    )
    # 故意同步阻塞：在返回前再补一个心跳点，确保恢复瞬间被监控线程识别
    synchronous_block(seconds)
    monitor.loop_beat()
    return {
        "worker_id": WORKER_ID,
        "mode": "sync-block",
        "seconds": seconds,
        "note": "同步阻塞已结束，事件循环已恢复；请查看旁路诊断中的卡顿栈",
        "diagnosis": monitor.snapshot(),
    }


@app.post("/local/diagnose/await")
async def diagnose_await(body: Optional[DiagnoseRequest] = None):
    """触发等长的**异步等待**（asyncio.sleep）：循环照常调度，不应报卡顿。"""
    seconds = body.seconds if body else BLOCK_SECONDS
    ops_logger.info(
        "%s: diagnose async await for %.1fs (event loop keeps running)", WORKER_ID, seconds
    )
    await asyncio.sleep(float(seconds))
    return {
        "worker_id": WORKER_ID,
        "mode": "async-await",
        "seconds": seconds,
        "note": "异步等待结束；期间事件循环正常推进，诊断状态应保持 healthy",
        "diagnosis": monitor.snapshot(),
    }


@app.get("/local/diagnosis")
async def get_diagnosis():
    """主端口上的诊断快照（循环阻塞时本接口同样无法响应，属预期）。"""
    return monitor.snapshot()
