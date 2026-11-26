# 值班调试台：双 worker 临时 DEBUG / 日志级别管理 / 事件循环卡顿诊断

值班排查时，让两个**相互独立的 Python worker 进程**（`worker1`、`worker2`，各跑同一个样例模块
`worker_service/sample_module.py`）短时多记日志。一个 FastAPI 调试页可以：

- 修改样例模块的**常规日志级别**（DEBUG/INFO/WARNING/ERROR）；
- 开启限时 **DEBUG**，并可多次**续开**（以新的绝对截止时间为准）；
- DEBUG 期间收到的新常规级别先**挂起**，到期才应用；
- **暂停 / 恢复**任一 worker 接收配置（管理端对该 worker 的拉取返回 503，模拟配置通道中断）；
- 一键（或分别）**触发两边写样例日志**，网页查看每个进程的**实际级别、截止时间、挂起级别、连通状态和日志流**；
- **卡顿诊断**：在每张进程卡片上触发 3 秒**同步阻塞**或等长**异步等待**；事件循环连续
  1 秒未推进即采集循环线程的真实 Python 调用栈，worker 主 HTTP 接口恢复前就能在调试页看到，
  恢复后回填卡顿时长，每进程只留本次运行最近一次卡顿。

## 1. 快速开始（Docker Compose）

```bash
docker compose up --build -d
```

| 入口 | 地址 | 说明 |
| --- | --- | --- |
| 调试页面 | http://localhost:8000/ | 管理 FastAPI + 静态调试页 |
| worker1 直连 | http://localhost:8001/local/state | 实际级别 / 截止时间 / 错误 |
| worker1 日志 | http://localhost:8001/local/logs?limit=200 | 样例模块环形缓冲日志 |
| worker2 直连 | http://localhost:8002/local/state | 同上 |
| worker2 日志 | http://localhost:8002/local/logs?limit=200 | 同上 |
| worker1 旁路诊断 | http://localhost:9101/diag | 独立线程服务，循环阻塞时仍可响应 |
| worker2 旁路诊断 | http://localhost:9102/diag | 同上 |

停止：

```bash
docker compose down          # 保留数据卷（截止时间不丢）
docker compose down -v       # 连同持久化卷一起删除
```

三个服务共用同一个镜像（根目录 `Dockerfile`），由 compose 的 `command` / 环境变量区分角色。
管理端配置持久化在命名卷 `admin-data`（容器内 `/data/admin/admin-config.json`），
每个 worker 的“最后收到的级别 + 截止时间”持久化在 `worker1-data` / `worker2-data`。

### 一键场景自检（仅用 Python 标准库）

Compose 启动并暴露上述宿主端口后，在仓库根目录执行：

```bash
python3 scripts/e2e_check.py
# 若端口不同：
ADMIN_URL=http://127.0.0.1:8000 \
WORKER1_URL=http://127.0.0.1:8001 \
WORKER2_URL=http://127.0.0.1:8002 \
python3 scripts/e2e_check.py
```

覆盖：常规级别过滤、DEBUG 期间级别挂起与到期应用、暂停下发后断连到期、重连跳过已过期窗口、
续开跨过原截止时刻、一键两边写日志、暂停相互独立、卡顿诊断（同步阻塞抓栈、异步等待/暂停不报、
只留最近一次、进程隔离、失联未知）。本地多端口试跑时用 `WORKER1_DIAG_DIRECT` /
`WORKER2_DIAG_DIRECT` 覆盖旁路诊断地址（默认 `http://127.0.0.1:9101` / `9102`）。

## 2. 推荐手工验收路径

1. 打开 http://localhost:8000/ ，能看到两张 worker 卡片，实际级别均为 `INFO`，日志页每 5 秒有心跳。
2. 某张卡片选 `WARNING` → “下发并更新常规级别”，再点“写样例日志”：
   返回 `emitted=[WARNING, ERROR]`、`suppressed=[DEBUG, INFO]`，日志区也只有 WARNING/ERROR。
3. “DEBUG 时长”填 `10` → “开启 / 重设 DEBUG”：徽章变紫 `DEBUG`，出现倒计时，日志开始滚动 DEBUG 行。
4. DEBUG 中把常规级别改成 `ERROR` 并下发：页面显示“待生效 ERROR”，实际级别仍是 DEBUG。
   10 秒后倒计时结束，实际级别变 ERROR，并能看到“先挂起 / 到期后应用”的 `[level-control]` 日志。
5. **断连到期**：开一个 6 秒 DEBUG → 点“暂停接收配置”，按钮变“恢复接收配置”，通道徽章显示 503。
   **不要点恢复**，等到第 6 秒：worker 靠本地看门狗自行恢复 INFO，日志出现
   “到达最后收到的截止时间……未依赖管理端指令自行结束 DEBUG”。再点恢复，状态保持 INFO，
   并出现“重连后收到的 DEBUG 截止时间……已过期，跳过”。
6. **续开**：开一个 6 秒 DEBUG，立刻把时长改成 `20` 点“续开此时长”，管理端截止时间变成
   “原截止 +20s”；等过最初的 6 秒，页面仍为 DEBUG、剩余约 16~20 秒。
7. **管理服务重启**：开一个 10 分钟 DEBUG，然后 `docker compose restart admin`
   （或 `docker compose down && docker compose up -d`，**不要加 `-v`**），
   刷新页面：管理端记录的截止时间与重启前完全一致，恢复下发后 worker 仍按该绝对时刻到期。
8. 顶部“📝 两边同时写样例日志”：两张卡片都出现新的 `[sample #… via=web-console]` 日志。
9. **卡顿诊断（同步阻塞）**：在 worker1 卡片点“🐢 触发 3 秒同步阻塞”。约 1 秒后徽章变红
   “卡顿中…”，面板显示已卡时长与完整调用栈（栈顶为 `diagnostics.py → synchronous_block →
   time.sleep`）；此时直连 `http://localhost:8001/healthz` 会超时，而
   `http://localhost:9101/diag` 始终秒回。约 3 秒后徽章变“最近一次卡顿（已恢复）”，
   恢复时刻与卡顿时长（约 3.1 秒）回填，栈保留可查。
10. **卡顿诊断（异步等待 / 不报卡顿）**：点“💤 触发 3 秒异步等待”，请求约 3 秒正常返回，
    徽章不会出现“卡顿中”，最近一次卡顿记录不变。再点“暂停接收配置”等 3 秒，同样不报卡顿。
11. **进程隔离与重启语义**：对 worker1 触发同步阻塞期间，worker2 卡片诊断仍显示“循环正常”且
    推进时间持续更新；`docker compose restart worker1` 后，worker1 卡顿面板回到“循环正常”，
    重启前的旧栈不再出现。把管理端的 `WORKER2_DIAG_URL` 改错（或停掉 worker2），
    worker2 徽章显示“诊断失联 · 未知”，不展示陈旧栈。

## 3. 设计与关键语义

### 3.1 配置模型（管理端持久化的期望状态）

```json
{
  "regular_level": "INFO",
  "regular_rev": 3,
  "debug_deadline": "2026-11-25T03:35:00.716277Z",
  "debug_started_at": "...",
  "debug_renewals": 1,
  "paused": false
}
```

- 全链路使用带时区的 **UTC ISO8601 绝对截止时刻**，不是“剩余秒数”。因此管理端重启不会重新计时。
- `regular_rev` 在常规级别每次实际变化时 +1，worker 据此区分“新级别”和重复轮询到的旧配置。
- “续开”在管理端把新截止时间计算为 `max(当前未过截止时间, now) + seconds`；
  worker 收到后直接用新值覆盖旧值（以新截止时间为准）。

### 3.2 worker 状态机（`worker_service/state.py`）

worker 每 1 秒（compose 中 `POLL_INTERVAL=1.0`）GET `http://admin:8000/config/{worker_id}`：

- **200 + 配置**：应用配置（见下）。
- **503**：管理端人工暂停下发，响应不含任何配置，按“通道中断”处理。
- **连接异常 / 管理服务宕机重启**：记录错误，但不改变当前级别与截止时间。

收到配置时：

1. 若配置中的截止时间仍在未来 → sample logger 立即设为 DEBUG；
   此时若带了更新的 `regular_rev`，只写入 `pending_regular_*`，**不改动当前 logger 级别**。
2. 若截止时间为空或已过 → DEBUG 结束：若有挂起级别则应用挂起级别，否则恢复最后应用的常规级别。
3. 一个 **0.2 秒本地看门狗**独立检查最后收到的绝对截止时间；即使永远拉不到配置，
   到点也会自行结束 DEBUG、恢复级别并写一条 `[level-control]` 日志。
4. 重连后收到的同一过期截止时间只提示一次“跳过该调试窗口”，不会重新进入 DEBUG。
5. 最后收到的级别 / rev / pending / 截止时间原子写入本地 JSON；worker 进程重启后：
   截止时间仍在未来就继续 DEBUG，已过期则直接按常规级别运行并清理旧值。

### 3.3 可观测性

- sample logger 同时挂：stdout handler（`docker compose logs worker1` 可见）和
  容量 1000 的进程内环形缓冲 handler（`/local/logs` 与网页日志面板使用，支持 `after_id` 增量轮询）。
- 后台心跳每 5 秒写一条 DEBUG 明细、每 15 秒写一条 INFO 进展，开启 DEBUG 后日志面板会自动滚动。
- 写样例接口返回每一级别是 `emitted` 还是 `suppressed`，可直接核对级别是否真的生效。

### 3.4 卡顿诊断（`worker_service/diagnostics.py`）

- **心跳与判定**：事件循环内有一个 0.1 秒周期的心跳任务，每次被调度就刷新“循环最近推进时间”；
  独立的守护监控线程每 0.1 秒检查一次，发现循环连续 **1 秒**没有推进即判定卡顿，并用
  `sys._current_frames()` 采集**循环线程当前真实的 Python 调用栈**（含文件名、行号、函数、源码行），
  卡顿期间每 0.5 秒刷新一次栈。
- **为什么需要旁路端口**：同步阻塞（如 `time.sleep`）会卡住整个事件循环，worker 主 HTTP 端口
  （8000）在这 3 秒内无响应。诊断 HTTP 服务跑在**独立守护线程**上（容器内 9101/9102，
  stdlib `ThreadingHTTPServer`，零新增第三方依赖），监控线程与它都不依赖事件循环，因此
  调试页在主接口恢复前就能拿到 `stalling` 状态与调用栈。
- **恢复与保留**：循环恢复推进的瞬间状态转 `recovered`，按 `恢复时刻 − 卡顿前最后推进时刻`
  回填完整卡顿时长。卡顿记录**纯内存**保存，每个进程只保留本次运行的**最近一次**；
  进程重启后监控对象重建，旧栈不可能被报成当前卡顿（worker 持久化文件不含任何卡顿数据）。
- **两种触发**：
  - `POST /local/diagnose/block` → `time.sleep(3)` 同步阻塞，循环停摆，必报卡顿，栈顶停在
    `diagnostics.py` 的 `synchronous_block`；
  - `POST /local/diagnose/await` → `await asyncio.sleep(3)` 异步等待，循环仍在调度其它任务，
    心跳照常，**不报卡顿**。
- **不报卡顿的场景**：异步等待期间循环健康；“暂停接收配置”只影响配置轮询（管理端 503），
  心跳与监控均不受影响。两个 worker 的监控/旁路服务完全独立，一个进程阻塞时另一个照常刷新。
- **诊断失联**：管理端 `/api/diagnosis` 聚合各 worker 旁路端口，连不上时该 worker 返回
  `diag=null` + `diag_error`，前端明确显示“诊断失联 · 未知”，绝不展示陈旧数据冒充当前状态。
  该接口与 `/api/overview` 刻意分开：后者在 worker 主端口超时时会被拖慢，旁路聚合始终快速返回。

## 4. HTTP API 摘要

管理端（http://localhost:8000）：

```text
GET  /                                  调试页面
GET  /healthz
GET  /api/overview                      两个 worker 的期望配置 + 实时状态
POST /api/workers/{id}/level            {"level":"WARNING"}
POST /api/workers/{id}/debug/start      {"seconds":30}
POST /api/workers/{id}/debug/renew      {"seconds":120}
POST /api/workers/{id}/debug/cancel
POST /api/workers/{id}/pause
POST /api/workers/{id}/resume
POST /api/workers/{id}/sample-logs
POST /api/sample-logs/write-all
POST /api/workers/{id}/diagnose/block    {"seconds":3} 同步阻塞（报卡顿）
POST /api/workers/{id}/diagnose/await    {"seconds":3} 异步等待（不报卡顿）
GET  /api/diagnosis                       旁路端口聚合卡顿状态/调用栈（失联标未知）
GET  /api/workers/{id}/logs?limit=200[&after_id=N]
GET  /config/{id}                       worker 轮询用；paused 时 503
```

worker 本地（compose 网络内 `:8000`，宿主机 `8001/8002`）：

```text
GET  /healthz
GET  /local/state                       含内嵌 stall_diagnosis 快照
GET  /local/logs?limit=200&after_id=0&level=DEBUG,INFO
POST /local/write-sample
POST /local/diagnose/block              3 秒同步阻塞（请求自身也会被卡住约 3 秒）
POST /local/diagnose/await              3 秒异步等待（正常返回，不报卡顿）
GET  /local/diagnosis                   主端口诊断快照（循环阻塞时同样无响应，属预期）
```

worker 旁路诊断端口（独立线程，compose 网络内 `:9101/:9102`，宿主机同号）：

```text
GET  /diag                              卡顿状态 + 最近一次卡顿（含完整调用栈），循环阻塞时仍可响应
GET  /healthz
```

## 5. 已实现功能（对照需求）

- [x] FastAPI 调试页 + 两个独立 Python worker 进程，各跑样例模块。
- [x] 网页修改模块常规日志级别，worker 秒级生效并真实过滤日志（返回 emitted/suppressed）。
- [x] 网页开启临时 DEBUG（自定义秒数 + 10s/30s/60s/5m/30m 快捷项）。
- [x] 网页“续开”，下发新的绝对截止时间，worker 以新时间为准。
- [x] DEBUG 期间新常规级别挂起，到期（本地看门狗或下一次配置）才应用，UI 显示 pending。
- [x] 断连自治：收不到配置也按最后收到的截止时间结束 DEBUG、恢复最后收到的常规级别。
- [x] 重连跳过已过期的 DEBUG 窗口，不反复进入。
- [x] 管理端配置 / 原截止时间 / 暂停状态 JSON 持久化到命名卷，新进程重启后原样沿用。
- [x] worker 本地也持久化最后收到的级别与截止时间，覆盖“worker 重启 / 管理端彻底不可达”。
- [x] 网页按 worker 暂停 / 恢复配置接收（管理端 `/config` 返回 503），两个 worker 相互独立。
- [x] 网页分别或一键两边写样例日志；查看实际级别、倒计时、本地/管理端两份截止时间、
      最近成功轮询、连续失败、错误信息与彩色日志流（自动刷新、级别过滤、清空显示）。
- [x] 每张进程卡片带**卡顿诊断**：网页触发 3 秒同步阻塞或等长异步等待；循环连续 1 秒未推进即
      采集循环线程真实 Python 调用栈，经独立旁路端口在主 HTTP 恢复前可见，恢复后回填时长；
      每进程只留本次运行最近一次卡顿；异步等待/暂停接收不报卡顿；进程间互不影响；
      诊断失联显示“未知”；进程重启后旧栈不会报成当前卡顿。
- [x] Dockerfile + docker-compose.yml（admin/worker1/worker2 + 3 个命名卷 + 健康检查
      + worker 旁路诊断端口 9101/9102 映射）。
- [x] 零第三方依赖的端到端自检脚本 `scripts/e2e_check.py`。

## 6. 实测结果

### 6.0 执行环境说明（2026-11-25 初版 / 2026-11-26 卡顿诊断增量，UTC）

两个工作日的编码环境中都没有 docker CLI / daemon（`docker: command not found`，
无 `/var/run/docker.sock`），因此**未能在本机字面执行 `docker compose up --build`**。
作为替代，使用 Python 3.11 venv（按 `requirements.txt` 精确版本安装）按 `docker-compose.yml`
中完全相同的 uvicorn 入口（`admin_service.main:app` / `worker_service.main:app`）和环境变量，
在 `127.0.0.1` 的多组高端口实跑了三个（及多组）进程，并把管理端数据目录、worker 数据目录
指到临时目录，对真实 HTTP 接口和真实网页 JS 做了验证。compose YAML 已通过解析与不变量检查
（服务、端口——含 9101/9102 旁路诊断、卷、Dockerfile `COPY common` 均一致）。

### 6.1 端到端场景自检：`48 passed, 0 failed`（2026-11-26，含 33 项既有回归 + 15 项卡顿诊断）

既有 33 项在新代码上零回归（关键结果与初版一致，摘录）：

- 常规级别 WARNING：写样例返回 `emitted=['WARNING','ERROR']`、`suppressed=['DEBUG','INFO']`。
- DEBUG 中下发 ERROR：实际级别保持 DEBUG，`pending=ERROR rev=4`；8 秒窗口到期后 6.0s 内
  实际级别变 ERROR、pending 清空，且有“先挂起 / 到期后应用”日志。
- **断连到期（暂停下发，不恢复）**：暂停后 `GET /config/worker1` 返回 `503 {"paused":true}`；
  worker 在截止时刻后 **+0.09s**（看门狗周期 0.2s）自行恢复 INFO，`local_expiry_count≥1`，
  暂停期间再观察 2 秒不会重新进入 DEBUG；恢复后保持 INFO，并记录“已过期，跳过”。
- **续开**：6s 窗口续开 20s，worker 截止时间变化量实测 **delta=20.0s**；
  等待 8.5s（已超过最初 6s 截止）后仍为 DEBUG，`remaining=16.49s`。
- 一键两边写样例：两个 worker 均无错误，日志都能查到 `via=web-console`。
- 暂停 worker2 时：`/config/worker2=503`，而 `/config/worker1=200`，互不影响。

### 6.2 网页前端 jsdom 冒烟（2026-11-26 增量后 `18 passed, 0 failed`；初版 15 项）

环境中没有无头浏览器，因此安装 jsdom 加载真实 `index.html` + `app.js`，
把 fetch 指向真实运行的管理服务。初版 15 项验证：两张卡片渲染、实际级别徽章、通道状态、
日志面板渲染 40+ 行、点“写样例日志”出现序号与 emitted/suppressed、样例日志进入面板、
网页下发 WARNING 后徽章跟随、暂停/恢复按钮文案与 503 徽章、DEBUG 倒计时显示“1 分 59 秒”、
全程无 JS 运行时错误 / 未处理 Promise 异常。

2026-11-26 新增的卡顿诊断冒烟项：两张卡片各渲染诊断面板与两个触发按钮、同步阻塞后徽章
实时变“卡顿中…”且面板出现含 `synchronous_block/time.sleep` 的真实栈、元信息实时显示已卡时长、
恢复后徽章转“最近一次卡顿（已恢复）”并回填时长与恢复时刻、异步等待不误报、
模拟 `/api/diagnosis` 故障时显示“诊断失联 · 未知”且隐藏陈旧栈、恢复连接后自动回正。

### 6.3 管理服务重启沿用原截止时间：PASS

写入 `debug_deadline=2026-11-25T03:47:42.545187Z` 后，用**同一数据目录启动一个全新 admin
uvicorn 进程**（等价于容器重启后新进程读命名卷），`/api/overview` 读出的截止时间逐字符相同；
另一轮还验证了常规级别与 `paused=true` 同样被恢复。

### 6.4 管理端彻底不可达的自治：PASS（比暂停 503 更强）

给一个全新 worker 预置“最后收到的”状态文件（WARNING rev42 + 5 秒后的截止时间），
并把 `ADMIN_URL` 指向无监听的端口。启动后：

- 立即按持久化状态进入 DEBUG；
- 5 秒后自行恢复 WARNING，`local_expiry_count=1`；
- `last_poll_success_at=None`（从未成功收到过配置），`last_error=ConnectError`；
- 状态文件被改写为 `debug_deadline: null`。

另外验证：预置 2020 年过期截止时间启动时，worker 直接以 ERROR 常规级别运行并清理旧截止时间。

### 6.5 其他实测交互

- “暂停期间把级别改成 ERROR，2.2 秒内 worker 仍为 INFO；恢复后秒级变 ERROR”：PASS。
- `GET /`、`/static/styles.css`、`/static/app.js`、`/healthz` 均为 200 且 Content-Type 正确。

### 6.6 卡顿诊断实测（2026-11-26，UTC）

在真实 uvicorn 三进程拓扑上实测（另跑两轮独立脚本，共 12 + 18 条断言全过，并固化进 e2e 第 7 节）：

- **同步阻塞时序**：触发后 **t+1.01s** 旁路诊断即报 `stalling`（阈值 1.0s + 0.1s 检查周期），
  同期 worker 主端口 `/healthz` 短超时探测无响应；旁路 `GET /diag` 在整个阻塞期间始终秒回，
  管理端 `/api/diagnosis` 在主接口恢复前就能给出卡顿。约 3 秒后转 `recovered`，
  实测回填 `stall_seconds≈3.1s`，`recovered_at` 已回填。
- **调用栈真实性**：栈帧自 uvicorn/starlette 路由一路到
  `worker_service/main.py: diagnose_block → synchronous_block`、
  `worker_service/diagnostics.py: time.sleep(...)`，文件/行号/函数/源码行齐全。
- **监控对真实卡顿也有效**：未人为触发阻塞的 worker2 被抓到一次 1.552s 的自然卡顿，
  栈顶停在配置轮询 `state.persist() → os.replace` 同步文件 I/O——证明不是只对演示函数有效。
- **异步等待不报**：`await asyncio.sleep(3)` 请求 3.01s 正常返回，轮询全程无 `stalling`，
  最近一次卡顿记录保持不变。
- **暂停不报**：暂停接收配置 3.2 秒（`/config` 实测 503），`loop_healthy=true`、无新卡顿。
- **只留最近一次**：连续两次同步阻塞，第二次的 `detected_at` 覆盖第一次，快照里始终只有单条记录。
- **进程隔离**：worker1 阻塞期间，worker2 旁路诊断可连通、`last_loop_progress_at` 持续推进。
- **重启语义**：用独立数据目录/端口新起的 worker 进程，启动即 `healthy`、`stall=null`，
  旧进程的栈不会出现（卡顿状态纯内存，不写持久化文件）。
- **诊断失联**：把管理端 `WORKER2_DIAG_URL` 指到无监听端口，`/api/diagnosis` 仍 200，
  worker2 条目为 `diag=null` + `diag_error=ConnectError`，前端显示“诊断失联 · 未知”。

## 7. 未完成项 / 已知限制

1. **未在本环境真正执行 `docker compose up --build`**（无 Docker）。Docker 镜像构建、
   compose 网络内 DNS（`http://admin:8000`、`http://worker1:8000`）未在本机实跑；
   已用相同入口/环境的本地多进程 + compose 静态校验最大程度替代，首次在有 Docker 的机器上
   建议先跑一次 `docker compose up --build` 与 `scripts/e2e_check.py`。
2. **未做真实浏览器视觉/点击验证与截图**；前端经 jsdom 对接真实后端验证，未做像素级 UI 走查。
3. 调试页/API **没有鉴权、登录与 HTTPS**，定位是内网值班临时工具；端口 8000/8001/8002 与
   旁路诊断 9101/9102 直接暴露在宿主网卡上，如需跨网段使用请放到反向代理/VPN 后并加鉴权。
4. “暂停接收配置”是**管理端应用层不下发配置（503）**来模拟断连，并未调用
   `docker network disconnect`；真实网络中断 / 管理进程宕机场景由 6.4 的 dead-ADMIN_URL 测试覆盖。
5. 网页日志来自各进程内最近 1000 条环形缓冲；长期归档依赖 stdout 被 Docker
   日志驱动收集，未接 ELK/Loki 等中心日志。
6. 目前只内置两个固定 worker（`WORKER_IDS` / compose 服务）；新增进程需要同时加服务定义与
   `WORKER{n}_URL` / `WORKER{n}_DIAG_URL` 环境变量，尚未做动态注册。
7. 卡顿诊断针对 **asyncio 事件循环线程**（uvicorn 单 worker 进程模型）：监控的是循环是否持续
   被调度，纯 CPU 密集型同步代码与同步 I/O 阻塞都能抓到栈；但其它线程池里的阻塞不会让循环
   停摆，因此不在本诊断范围内。旁路诊断服务是明文 stdlib HTTP、无鉴权，仅适合内网。
8. 卡顿判定阈值（1 秒）、检查/心跳周期（0.1 秒）、演示等待时长（3 秒）目前是
   `worker_service/diagnostics.py` 中的模块常量，未做成环境变量或网页可配项。
