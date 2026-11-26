#!/usr/bin/env python3
"""端到端场景自检：常规级别、调试期挂起、断连到期、重连跳过、续开、双进程写日志。

只依赖 Python 标准库。默认对应 docker compose 暴露到宿主机的端口：
    ADMIN_URL   http://127.0.0.1:8000
    WORKER1_URL http://127.0.0.1:8001
    WORKER2_URL http://127.0.0.1:8002

本地多端口试跑时可用环境变量覆盖。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

ADMIN = os.getenv("ADMIN_URL", "http://127.0.0.1:8000").rstrip("/")
W1 = os.getenv("WORKER1_URL", "http://127.0.0.1:8001").rstrip("/")
W2 = os.getenv("WORKER2_URL", "http://127.0.0.1:8002").rstrip("/")

PASS = 0
FAIL = 0


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✅ PASS  {name}" + (f" — {detail}" if detail else ""), flush=True)
    else:
        FAIL += 1
        print(f"  ❌ FAIL  {name}" + (f" — {detail}" if detail else ""), flush=True)


def request(method: str, url: str, body=None, timeout: float = 8.0):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = raw
        return e.code, parsed


def wait_for(desc: str, fn, timeout: float = 12.0, interval: float = 0.25):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"等待超时: {desc}; 最后状态={last!r}")


def wait_state(desc: str, predicate, base: str = W1, timeout: float = 12.0):
    """等到 state 满足 predicate，并返回该 state 快照。"""
    def _check():
        s = state(base)
        return s if predicate(s) else None
    return wait_for(desc, _check, timeout=timeout)


def state(base: str):
    code, data = request("GET", f"{base}/local/state")
    assert code == 200, f"state http {code}"
    return data


def admin_overview():
    code, data = request("GET", f"{ADMIN}/api/overview")
    assert code == 200
    return data


def set_level(wid, level):
    return request("POST", f"{ADMIN}/api/workers/{wid}/level", {"level": level})


def start_debug(wid, seconds):
    return request("POST", f"{ADMIN}/api/workers/{wid}/debug/start", {"seconds": seconds})


def renew_debug(wid, seconds):
    return request("POST", f"{ADMIN}/api/workers/{wid}/debug/renew", {"seconds": seconds})


def cancel_debug(wid):
    return request("POST", f"{ADMIN}/api/workers/{wid}/debug/cancel")


def pause(wid):
    return request("POST", f"{ADMIN}/api/workers/{wid}/pause")


def resume(wid):
    return request("POST", f"{ADMIN}/api/workers/{wid}/resume")


def worker_diag(base: str):
    """从 worker 主地址推导旁路诊断地址：同主机，端口取 DIAG_DIRECT 映射。

    compose 暴露 9101/9102；本地多端口试跑通过 WORKER{1,2}_DIAG_DIRECT 覆盖。
    """
    mapping = {
        W1: os.getenv("WORKER1_DIAG_DIRECT", "http://127.0.0.1:9101"),
        W2: os.getenv("WORKER2_DIAG_DIRECT", "http://127.0.0.1:9102"),
    }
    return mapping.get(base, base)


def diag_snapshot(base: str):
    code, data = request("GET", f"{worker_diag(base)}/diag", timeout=3)
    assert code == 200, f"diag http {code}: {data}"
    return data


def admin_diagnosis():
    code, data = request("GET", f"{ADMIN}/api/diagnosis", timeout=5)
    assert code == 200, f"api/diagnosis http {code}"
    return data


def trigger_diag(wid: str, mode: str, seconds: float = 3.0):
    return request(
        "POST",
        f"{ADMIN}/api/workers/{wid}/diagnose/{mode}",
        {"seconds": seconds},
        timeout=10,
    )


def wait_diag(base: str, status: str, timeout: float = 8.0):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        d = diag_snapshot(base)
        last = d["stall"]["status"] if d["stall"] else "healthy"
        if last == status:
            return d
        time.sleep(0.15)
    raise AssertionError(f"等待 diag={status} 超时，最后={last}")


def short_probe(url: str, timeout: float = 0.7):
    """短超时探测：成功返回状态码；超时/连接失败返回 None（不抛异常）。"""
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except Exception:  # noqa: BLE001 - 探测场景：任何失败都视为无响应
        return None


def worker_logs(base, limit=1000):
    code, data = request("GET", f"{base}/local/logs?limit={limit}")
    assert code == 200
    return data["logs"]


def has_log(base, substring, since_id=0):
    code, data = request("GET", f"{base}/local/logs?after_id={since_id}&limit=1000")
    return any(substring in r["message"] for r in data.get("logs", []))


def wait_log(base, substring, timeout=6.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if any(substring in r["message"] for r in worker_logs(base)):
            return True
        time.sleep(0.3)
    return False


def reset_worker(wid, base):
    try:
        resume(wid)
        cancel_debug(wid)
        set_level(wid, "INFO")
        time.sleep(1.2)
    except Exception as exc:  # noqa: BLE001
        log(f"cleanup {wid} error: {exc}")


def main() -> int:
    log(f"ADMIN={ADMIN} W1={W1} W2={W2}")

    # ------------------------------------------------ 0. 存活
    log("== 0. 服务存活 ==")
    for name, base in (("admin", ADMIN), ("worker1", W1), ("worker2", W2)):
        try:
            code, _ = request("GET", f"{base}/healthz", timeout=4)
            check(f"{name} /healthz", code == 200, f"HTTP {code}")
        except Exception as exc:  # noqa: BLE001
            check(f"{name} /healthz", False, str(exc))
            log("基础服务不可用，终止。请先 docker compose up 或启动本地进程。")
            return 2

    ov = admin_overview()
    ids = [w["id"] for w in ov["workers"]]
    check("overview 含 worker1/worker2", ids == ["worker1", "worker2"], str(ids))

    try:
        # ---------------------------------------- 1. 常规级别真正过滤日志
        log("== 1. 常规级别下发并生效（WARNING 过滤 INFO/DEBUG） ==")
        set_level("worker1", "WARNING")
        st = wait_state("worker1 actual WARNING", lambda s: s["actual_level"] == "WARNING")
        check("worker1 实际级别变为 WARNING", st["actual_level"] == "WARNING",
              f"rev={st['applied_regular_rev']}")
        code, res = request("POST", f"{W1}/local/write-sample")
        check("写样例返回 emitted/suppressed", code == 200 and "emitted" in res)
        check("WARNING 时输出 WARNING+ERROR",
              set(res["emitted"]) == {"WARNING", "ERROR"}, str(res["emitted"]))
        check("WARNING 时抑制 DEBUG+INFO",
              set(res["suppressed"]) == {"DEBUG", "INFO"}, str(res["suppressed"]))

        set_level("worker1", "INFO")
        wait_state("back to INFO", lambda s: s["actual_level"] == "INFO")

        # ---------------------------------------- 2. DEBUG 期间新常规级别挂起
        log("== 2. DEBUG 期间收到的新常规级别挂起，到期才应用 ==")
        start_debug("worker1", 8)
        st = wait_state("enter DEBUG",
                        lambda s: s["debug_active"] and s["actual_level"] == "DEBUG")
        check("开启后实际级别=DEBUG", st["actual_level"] == "DEBUG", st["debug_deadline"])

        set_level("worker1", "ERROR")
        time.sleep(1.6)  # 等轮询收到
        st = state(W1)
        check("DEBUG 中实际级别仍为 DEBUG", st["actual_level"] == "DEBUG")
        check("新级别 ERROR 处于 pending", st["pending_regular_level"] == "ERROR",
              f"pending={st['pending_regular_level']} rev={st['pending_regular_rev']}")

        t0 = time.monotonic()
        st = wait_state("expire then apply ERROR",
                        lambda s: s["actual_level"] == "ERROR" and not s["debug_active"],
                        timeout=12)
        elapsed = time.monotonic() - t0
        check("到期后应用挂起的 ERROR", st["actual_level"] == "ERROR" and not st["pending_regular_level"],
              f"等待 {elapsed:.1f}s, pending={st['pending_regular_level']}")
        check("日志记录“先挂起/到期生效”", wait_log(W1, "先挂起") and wait_log(W1, "到期后应用"))
        set_level("worker1", "INFO")
        wait_state("reset INFO", lambda s: s["actual_level"] == "INFO")

        # ---------------------------------------- 3. 断连到期（核心）
        log("== 3. 暂停下发（模拟断连）后，worker 按最后截止时间自行到期 ==")
        set_level("worker1", "INFO")
        wait_state("info again", lambda s: s["actual_level"] == "INFO")
        start_debug("worker1", 6)
        st = wait_state("debug on before pause", lambda s: s["debug_active"])
        deadline = datetime.fromisoformat(st["debug_deadline"].replace("Z", "+00:00"))

        code, cfg = pause("worker1")
        check("管理端暂停成功", code == 200)
        time.sleep(1.3)
        code, body = request("GET", f"{ADMIN}/config/worker1")
        check("暂停后 /config/worker1 返回 503 且无配置", code == 503 and isinstance(body, dict) and body.get("paused") is True,
              f"status={code}")

        st = wait_state("local expiry while paused",
                        lambda s: not s["debug_active"] and s["actual_level"] == "INFO",
                        timeout=11)
        # 与绝对截止时间比较（多进程共享宿主时钟）
        now = datetime.now(timezone.utc)
        lateness = (now - deadline).total_seconds()
        check("断连状态下自行结束 DEBUG 并恢复 INFO", True,
              f"相对截止时刻偏差 {lateness:+.2f}s（看门狗 0.2s + 轮询间隔）")
        check("到期动作发生在截止后 3 秒内（本地时钟自治）", 0 <= lateness < 3.0,
              f"lateness={lateness:.2f}s")
        check("本地到期计数增加", st["local_expiry_count"] >= 1, f"count={st['local_expiry_count']}")
        check("样例日志中有自行到期记录", wait_log(W1, "自行结束 DEBUG"))

        # 关键：仍处于暂停时，级别必须已经恢复（上面 wait 已保证），再等 2 秒确认不会反复
        time.sleep(2.0)
        st = state(W1)
        check("暂停期间不会重新进入 DEBUG", (not st["debug_active"]) and st["actual_level"] == "INFO")

        code, _ = resume("worker1")
        check("恢复下发成功", code == 200)
        time.sleep(1.8)
        st = state(W1)
        check("重连后仍保持 INFO（过期 DEBUG 被跳过）",
              st["actual_level"] == "INFO" and not st["debug_active"])
        check("重连跳过过期窗口有日志", wait_log(W1, "已过期") or wait_log(W1, "过期"))

        # ---------------------------------------- 4. 续开
        log("== 4. 续开：新截止时间生效，跨过原截止时刻仍保持 DEBUG ==")
        start_debug("worker1", 6)
        st = wait_state("debug started for renew", lambda s: s["debug_active"])
        d1 = st["debug_deadline"]
        renew_debug("worker1", 20)
        st = wait_state("deadline updated by renew",
                        lambda s: s["debug_deadline"] not in (None, d1) and s["debug_active"])
        d2 = st["debug_deadline"]
        delta = (datetime.fromisoformat(d2.replace("Z", "+00:00"))
                 - datetime.fromisoformat(d1.replace("Z", "+00:00"))).total_seconds()
        check("新截止时间 ≈ 原截止 + 20s", 18.5 <= delta <= 21.5, f"delta={delta:.1f}s d1={d1} d2={d2}")
        check("日志记录续开", wait_log(W1, "续开"))

        log("  …等待跨过最初的 6s 截止时刻（共等 8.5s）")
        time.sleep(8.5)
        st = state(W1)
        check("超过原截止时间后仍为 DEBUG（续开生效）",
              st["debug_active"] and st["actual_level"] == "DEBUG",
              f"remaining={st['seconds_remaining']}s")
        check("新窗口剩余时间合理(>12s)", st["seconds_remaining"] > 12,
              f"remaining={st['seconds_remaining']}")
        cancel_debug("worker1")
        st = wait_state("cancel -> INFO",
                        lambda s: s["actual_level"] == "INFO" and not s["debug_active"], timeout=6)
        check("取消后恢复 INFO", st["actual_level"] == "INFO")

        # ---------------------------------------- 5. 两边写样例日志
        log("== 5. 一键两边写样例日志 + 日志可查 ==")
        code, data = request("POST", f"{ADMIN}/api/sample-logs/write-all")
        check("write-all HTTP 200 且两边成功",
              code == 200 and all(v["error"] is None for v in data["workers"].values()),
              json.dumps({k: v["error"] for k, v in data["workers"].items()}, ensure_ascii=False))
        check("worker1 日志可查到 web-console 样例", wait_log(W1, "via=web-console"))
        check("worker2 日志可查到 web-console 样例", wait_log(W2, "via=web-console"))

        # ---------------------------------------- 6. 暂停相互独立
        log("== 6. 暂停 worker2 不影响 worker1 ==")
        pause("worker2")
        time.sleep(1.2)
        c2, _ = request("GET", f"{ADMIN}/config/worker2")
        c1, cfg1 = request("GET", f"{ADMIN}/config/worker1")
        check("worker2 /config=503", c2 == 503)
        check("worker1 /config=200 且仍有配置", c1 == 200 and cfg1.get("worker_id") == "worker1")
        resume("worker2")
        time.sleep(1.0)

        # ---------------------------------------- 7. 事件循环卡顿诊断
        log("== 7. 卡顿诊断：同步阻塞抓栈 / 异步等待不报 / 暂停不报 / 只留最近一次 / 进程隔离 ==")
        import threading as _threading

        # 7.0 初始：旁路诊断可达，循环健康（允许保留历史 recovered 记录，e2e 可重复运行）
        d0 = diag_snapshot(W1)
        baseline_detected = (d0.get("stall") or {}).get("detected_at")
        check("worker1 旁路诊断可达且循环健康、监控线程存活",
              d0["loop_healthy"] is True and d0["stall_open"] is False
              and d0["monitor_thread_alive"] is True,
              f"threshold={d0['threshold_seconds']}s baseline={baseline_detected}")

        # 7.1 同步阻塞：管理端聚合先于 worker 主接口恢复给出 stalling + 真实调用栈
        def _fire_block(wid, holder, secs=3.0):
            holder["r"] = trigger_diag(wid, "block", secs)

        holder: dict = {}
        th = _threading.Thread(target=_fire_block, args=("worker1", holder), daemon=True)
        th.start()
        stalling = wait_diag(W1, "stalling", timeout=6)
        check("同步阻塞约 1 秒后旁路诊断报 stalling", stalling["stall"]["status"] == "stalling",
              f"已卡 {stalling['stall']['stall_seconds']}s")
        check("卡顿中拿到循环线程真实 Python 调用栈",
              bool(stalling["stall"]["stack_text"])
              and "synchronous_block" in stalling["stall"]["stack_text"]
              and "time.sleep" in stalling["stall"]["stack_text"])
        check("卡顿记录含起点/检测时刻/阈值",
              stalling["stall"]["started_at"] and stalling["stall"]["detected_at"]
              and stalling["stall"]["threshold_seconds"] == 1.0)
        # 阻塞期间 worker 主 HTTP 接口确实无响应（短超时探测）
        t_probe = time.monotonic()
        probe_code = short_probe(f"{W1}/healthz", timeout=0.7)
        probe_dt = time.monotonic() - t_probe
        check("阻塞期间 worker 主接口无响应（超时/连接失败）",
              probe_code is None or probe_code != 200, f"code={probe_code} dt={probe_dt:.2f}s")
        # 管理端 /api/diagnosis 同一时刻也能看到（走旁路，不被主端口拖累）
        ov = admin_diagnosis()
        w1diag = next(w for w in ov["workers"] if w["id"] == "worker1")
        check("管理端 /api/diagnosis 在主接口恢复前给出卡顿",
              w1diag["diag_error"] is None and w1diag["diag"]["stall"]["status"] == "stalling")
        th.join(timeout=10)

        recovered = wait_diag(W1, "recovered", timeout=8)
        check("循环恢复后状态转 recovered 并回填时长",
              recovered["stall"]["status"] == "recovered"
              and recovered["stall"]["recovered_at"] is not None
              and 2.8 <= recovered["stall"]["stall_seconds"] <= 4.0,
              f"stall_seconds={recovered['stall']['stall_seconds']}")
        first_detected = recovered["stall"]["detected_at"]

        # 7.2 只保留本次运行最近一次卡顿：再触发一次，记录被覆盖
        holder2: dict = {}
        th2 = _threading.Thread(target=_fire_block, args=("worker1", holder2), daemon=True)
        th2.start()
        wait_diag(W1, "stalling", timeout=6)
        th2.join(timeout=10)
        rec2 = wait_diag(W1, "recovered", timeout=8)
        check("第二次卡顿覆盖第一次（每个进程只留最近一次）",
              rec2["stall"]["detected_at"] != first_detected
              and "synchronous_block" in rec2["stall"]["stack_text"],
              f"{first_detected} -> {rec2['stall']['detected_at']}")

        # 7.3 异步等待等长 3 秒：请求正常返回，且全程不报卡顿
        t0 = time.monotonic()
        code, aw = trigger_diag("worker1", "await", 3.0)
        dt = time.monotonic() - t0
        check("异步等待请求 3 秒后正常返回（未被阻塞）", code == 200 and 2.7 <= dt <= 4.5,
              f"code={code} dt={dt:.2f}s")
        d_await = diag_snapshot(W1)
        check("异步等待未产生新卡顿（仍为上一条 recovered，无 stalling）",
              d_await["stall_open"] is False and d_await["stall"]["status"] == "recovered"
              and d_await["stall"]["detected_at"] == rec2["stall"]["detected_at"])

        # 7.4 暂停接收配置不报卡顿
        pause("worker1")
        time.sleep(3.2)
        d_paused = diag_snapshot(W1)
        check("暂停接收配置 3 秒不报卡顿（循环健康、无新 stalling）",
              d_paused["loop_healthy"] is True and d_paused["stall_open"] is False
              and d_paused["stall"]["detected_at"] == rec2["stall"]["detected_at"])
        resume("worker1")

        # 7.5 进程隔离：worker1 阻塞期间 worker2 诊断照常刷新
        prog2_before = diag_snapshot(W2)["last_loop_progress_at"]
        holder3: dict = {}
        th3 = _threading.Thread(target=_fire_block, args=("worker1", holder3), daemon=True)
        th3.start()
        time.sleep(1.6)  # worker1 处于 stalling
        d1_mid = diag_snapshot(W1)
        d2_mid = diag_snapshot(W2)
        check("worker1 卡顿时 worker2 旁路诊断照常且循环在推进",
              d1_mid["stall"]["status"] == "stalling"
              and (d2_mid["stall"] is None or d2_mid["stall"]["status"] in ("healthy", "recovered"))
              and d2_mid["last_loop_progress_at"] != prog2_before)
        th3.join(timeout=10)
        wait_diag(W1, "recovered", timeout=8)

        # 7.6 管理端聚合的容错：worker2 始终有独立条目，互不串数据
        ov2 = admin_diagnosis()
        ids = sorted(w["id"] for w in ov2["workers"])
        check("/api/diagnosis 始终返回两个 worker 的独立条目", ids == ["worker1", "worker2"])
        for w in ov2["workers"]:
            check(f"{w['id']} 诊断条目可连通（无 diag_error）", w["diag_error"] is None)

    except Exception as exc:  # noqa: BLE001
        check("场景执行", False, f"{type(exc).__name__}: {exc}")
        import traceback
        traceback.print_exc()
    finally:
        log("== 清理：恢复两边为接收 + INFO ==")
        reset_worker("worker1", W1)
        reset_worker("worker2", W2)

    print(f"\n结果：{PASS} passed, {FAIL} failed", flush=True)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
