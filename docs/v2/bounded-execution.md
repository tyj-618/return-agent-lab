# R06-A · 异步服务入口与受限 Agent 并发

本文记录 `sync_threaded` 兼容路径。R06-B 的[原生异步路径](native-async-agent.md)沿用 FIFO 和发布权，active_workers 表示在途 Agent 数。原生模式的 worker_execution_ms 含协程等待，实际线程占用需另行测量。原生模式另设一个清理线程，并在关闭客户端前等待真实工作结束。

R05 的同步 FastAPI 消息路由由框架线程池调度。长时间阻塞的模型与其他同步接口共享线程资源，取消等待响应的任务也无法阻止线程继续提交。R06-A 只改造消息调度。Agent、模型 chat、工具和 SQLite 仍为同步调用，CLI 与直接调用 SessionService.message 的入口保持兼容。

## 调用路径

```mermaid
flowchart TD
    A[请求校验与服务端身份] --> B[async 消息路由]
    B --> C{工作容量}
    C -->|有空位| D[专用工作线程]
    C -->|可等待| Q[FIFO 队列]
    C -->|已满| X[503 AGENT_BUSY]
    Q -->|到期| Y[503 QUEUE_TIMEOUT 或 504 MODEL_TIMEOUT]
    Q -->|轮到| D
    D --> E[Attempt 与 acquire]
    E -->|有回执| R[返回原结果]
    E -->|新请求| F[加载历史并执行原同步 Agent]
    F --> G[上下文、模型、工具循环]
    G --> H[SQLite 写事务与发布权检查]
    H -->|取得发布权| R
    H -->|撤销已胜出| I[回滚及 fail]
    B -->|任务取消或总超时| J[撤销并独立调度条件清理]
    J --> H
```

创建、查询、健康检查、正式 confirm 和 cancel 沿用框架同步路由，不占 Agent 线程。图中的消息分支也涵盖文字“确认提交”，它走原有确定性提示路径，不调用模型。正式动作继续执行原有事务。相同会话仍可能返回 SESSION_BUSY，容量和会话执行权是两项不同的限制。

## 配置和准入

```python
from return_agent.api import create_app
from return_agent.execution import ExecutionConfig

app = create_app(execution_config=ExecutionConfig(
    max_workers=8, max_queue_size=16, queue_timeout_seconds=2,
    total_timeout_seconds=60, llm_call_timeout_seconds=30,
))
```

每个应用在单一 ASGI 事件循环上拥有独立 BoundedAgentExecutor。应用工厂构建对象，线程按需启动。没有导入时启动的后台线程。线程池的 max_workers 只限制同时工作的线程数，直接提交可无限堆积任务。这里由事件循环管理运行集合和 deque，每个获得槽位的工作才会提交到池中。满载时最多 8 个已准入加 16 个等待者，队列设为 0 则无法立即执行就拒绝。多进程、多应用的上限分别计算。

- 请求模型和身份依赖先由 FastAPI 处理。消息统一排队，不预读回执。已满返回 503 AGENT_BUSY，可能先于不存在的会话、版本冲突和幂等重放。进入服务后先核验归属，再查幂等、版本及活跃执行权。不会在过载时直接向请求方返回未校验的回执。
- FIFO 仅保证分配顺序，线程实际启动顺序可能不同。等待者可取消移除，超时不登记 attempt、不调用模型。每次出队再核对等待时间。默认排队上限 2 秒，返回 503 QUEUE_TIMEOUT。总预算更短或同时到期时优先返回 504 MODEL_TIMEOUT。以上错误均可重试，保留 trace_id。
- 等待回复的 Future 与工作任务分离。请求提前结束后，已提交的同步线程继续占槽，只有实际执行结束、后台任务取回结果后才向队首分配槽位。工作线程异常同样走释放路径。上下文变量随请求复制，保留原可靠性实验的跟踪关联。
- 工作线程开始后才创建 Attempt、生成 attempt_id 和登记执行权。每次仓储操作在调用线程中创建并关闭连接，Agent 使用独立 query_only 连接。模型等待期间不持有写事务。清理线程另开连接，不关闭模型线程的连接。

## 截止时间和状态转换

从消息路由进入执行器开始计算 `deadline = monotonic_start + total_timeout_seconds`。不含此前的 HTTP 解析、身份依赖与之后的响应传输。排队、线程启动、登记、历史读取、上下文准备、模型及重试、工具和最终发布前检查共用余额。排队计时器取排队上限和总预算的较小值。事件循环用相对计时器唤醒，工作线程用可注入 monotonic 核对；测试假时钟的推进不会自动唤醒事件循环的定时器。

每次准备输入前后、模型返回或异常后、每个工具执行前后都检查预算。传给 chat 的 timeout 受剩余时间和单次上限共同约束。服务提交前再次检查，仓储在最终发布点复核。进程内单调时间不写入数据库。租约、预览仍使用独立 UTC 业务时钟。SQLite 原租约为 90 秒，默认总预算 60 秒。若自定义时限超过租约，原持有者仍可能在发布前因租约失效获得 LEASE_LOST，不会续租。

| 发生位置 | 客户端或服务端行为 | 后台与数据状态 |
|---|---|---|
| 排队 | 取消、排队超时或总超时 | 移除等待者，无操作行 |
| 取得槽位、登记之前 | 取消或 504 | 入口和仓储检查撤销状态，跳过执行或清理并发登记 |
| 登记后直到最后写入前 | 取消或 504 | 跳过后续模型和工具，失败清理，迟到结果丢弃 |
| 写事务已开始，撤销先胜 | 取消或 504 | 发布检查抛错，预览、轮次、版本、成功回执一起回滚 |
| 发布先胜、响应未收到 | 取消或 504 仍有可能 | 允许提交完成，丢失响应时用原键原参数重放 |
| 关闭应用 | 新请求和等待者收到 503，运行请求停止等待 | 撤销未获发布权的工作，已运行线程自行退出 |

### 三种取消来源与有效时限

| 来源 | 请求结果 | 清理和指标 |
|---|---|---|
| 调用方取消正在等待的 HTTP 任务 | 原样传播 CancelledError | 撤销执行权，记录 cancelled；迟到通知为 discarded |
| 同步模型、工具或登记包装器主动抛出 CancelledError | 503 AGENT_UNAVAILABLE，可用原键重试 | 原工作线程按 attempt_id 清理，在线程边界将异常转换成服务错误，worker 和 request 均不记成功 |
| 内部调度任务被取消 | 仍在等待的请求收到 503 AGENT_UNAVAILABLE | 通过任务完成回调撤销，覆盖协程首次运行前的取消。已经提交的工作 Future 继续跟踪，完成后才释放槽位并取回异常 |

调度协程用 asyncio.wait 等待工作 Future。调度任务取消不会把取消传播到工作 Future。关闭、超时或调用方已结束等待时不重复交付。同步执行指标与上下文统计回调自身抛出的 CancelledError 仅记录警告。未捕获 KeyboardInterrupt 或 SystemExit。发布权已胜出时仍按下节处理。

Agent 启动时只允许缩短请求截止时间。上下文构建前后、模型正常与异常返回、重试、工具前后均遵守局部和请求时限，任一余额为零即超时。更短的预算也约束事务内发布。事件循环原有总预算定时器没有重置；局部时限由同步检查点执行，忽略 timeout 的阻塞调用可能晚于局部时限才返回 504。单次模型上限继续限定传给客户端的 timeout。

### 取消与提交的竞争规则

每次请求拥有独立 ExecutionControl。revoke 和 publish 竞争同一个只尝试一次的非阻塞 Lock，胜者不释放该标记。这里没有等待对方释放的临界区。撤销信号在请求协程收到 CancelledError、定时器到期或执行器关闭时发出。单纯调用 task.cancel() 到协程实际处理取消之间仍有调度窗口。

SQLite 在写事务内核对 owner、version、attempt_id、processing 和 lease_until，执行暂存写入及原有的回执条件更新，然后在离开事务前竞争发布权并检查截止时间。内存仓储在会话锁内、修改历史之前竞争。取得发布权是**决定是否允许提交**的线性化点，物理 COMMIT 仍可能失败或跨过截止时间。发布已胜出的请求不会因响应丢失被撤销，业务事实以数据库为准。

取消清理通过事件循环的默认执行器独立运行 fail，不依赖已满的 Agent 池。清理可能先于 acquire 完成，原线程在登记后还会检查并再次清理。原子条件限制为本次 attempt_id；旧线程迟到失败也无法释放接管者。清理异步完成，立即重试可能先收到 SESSION_BUSY。若 SQLite 清理失败，仍由租约到期兜底。内存仓储只处理进程内活跃标识。

## 生命周期、计时与限制

FastAPI lifespan 退出时调用 await app.state.executor.close()。关闭操作可重复调用，拒绝新消息，撤销排队和运行任务，在线程中调用 shutdown(wait=False, cancel_futures=True)。独立后台任务持有引用并取回异常。HTTPX ASGITransport 默认不启动 lifespan，测试可以直接调用工厂，显式使用 app.router.lifespan_context(app) 验证退出。测试需要等清理全部完成时，先放行脚本模型，再 await app.state.executor.wait_idle()。该等待适用于应用仍在运行的循环。

同步 Python 线程无法强杀。永久卡住的客户端会长期占槽，甚至影响解释器退出。关闭不保证所有线程立即结束。事件循环完全停止后不能保证继续收到完成指标。这里只处理协程任务取消、服务端超时和应用关闭，未主动监听 ASGI http.disconnect，未验证真实网络断连。原始 CLI 和直接同步入口不经过 HTTP 资源限制。

默认 DemoModel 不保存会话状态。工厂注入的同一模型对象可能由不同线程同时调用，必须可并发使用，不能把上一轮消息存放在共享对象中。真实客户端的连接复用和取消能力未在本次验证。

通过 create_app(execution_observer=callback) 接收元数据。回调在事件循环上同步执行，应快速返回，异常仅记录固定警告及 trace_id。默认不写用户或订单正文。app.state.executor.snapshot() 返回当前槽位、队列长度、两个峰值和累计计数。

| 指标 | 含义 |
|---|---|
| queue_wait_ms | 从准入请求到分配工作槽，未获槽位则到等待结束。包含少量调度开销 |
| worker_execution_ms | 工作线程真正开始到退出，包含数据库和上下文，运行中为当前已用时间 |
| model_duration_ms | 所有已返回或已抛错的 chat 调用耗时之和，包含失败重试，不含上下文构建 |
| total_duration_ms | request 事件为进入执行器到响应交付路由或取消，worker 事件为进入执行器到后台完成通知 |
| active_workers / queued_requests | 含启动中与后台未退出的工作槽数，以及等待者数。独立模型峰值另由实验在 chat 内记录 |
| rejected_requests / queue_timeout_count / execution_timeout_count | 拒绝、排队上限先到、总预算或模型超时次数 |
| cancelled_count / late_result_discarded_count | 请求任务取消次数、请求已结束后被丢弃的后台完成通知次数，包含迟到异常 |

queued 和 started 记录入队与槽位分配。按 trace_id 关联 request 和 worker，二者是同一次执行的两个观察点，不能相加。拒绝和纯排队失败没有 worker 样本。超时响应时尚在执行的 chat 时长可在稍后的 worker 事件查看。丢弃完成通知本身无法证明数据库已回滚，需要独立查询数据库。

## 离线实验

[原始记录](execution-experiment.json)包含运行环境、20 个源码哈希、每个场景的配置、各类结果的分位数、逐请求 samples 和后台 workers。使用 macOS arm64、Python 3.14.7、SQLite 3.53.1、FastAPI 0.168.0、HTTPX 0.28.1。每组启用全新临时 SQLite 文件，通过 ASGITransport 运行。线程事件让回声模型停在 chat 内；达到目标模型并发、队列占满且拒绝计数达到预期后，先检查健康接口再释放。模型内部独立计数，避免仅凭总耗时推断重叠。

四组相同突发负载，每组 20 个不同会话、4 个等待位、排队上限 5 秒、总上限 60 秒。表内分位数为 P50 / P95 / P99，单位毫秒，按排序后第 ceil(p × 样本数) 项取值。拒绝与成功分别计算。

| 槽位 / 模型峰值 | 等待峰值 | 成功 | 拒绝 | 成功等待 | 成功总耗时 | 拒绝总耗时 |
|---|---:|---:|---:|---|---|---|
| 1 / 1 | 4 | 5 | 15 | 4.909 / 7.854 / 7.854 | 6.494 / 9.380 / 9.380 | 0.002 / 0.005 / 0.005 |
| 2 / 2 | 4 | 6 | 14 | 4.660 / 9.610 / 9.610 | 8.030 / 13.108 / 13.108 | 0.002 / 0.004 / 0.004 |
| 4 / 4 | 4 | 8 | 12 | 0.003 / 17.830 / 17.830 | 17.889 / 36.458 / 36.458 | 0.002 / 0.004 / 0.004 |
| 8 / 8 | 4 | 12 | 8 | 0.001 / 76.792 / 76.792 | 79.821 / 165.456 / 165.456 | 0.002 / 0.003 / 0.003 |

其余四组分别验证边界条件。

- 同一会话两个请求竞争，1 次成功、1 次 SESSION_BUSY，模型峰值 1。
- 1 个槽位、2 个等待位、排队上限 0.5 秒，先进入的请求成功、2 次 QUEUE_TIMEOUT。
- 主动取消一次，request 在 2.359 ms 结束，后台完成通知在 4.979 ms 到达。
- 设定执行预算 0.5 秒，脚本忽略 timeout。请求在 501.268 ms 返回 MODEL_TIMEOUT，后台完成通知在 504.441 ms 到达。

8 组共 87 个请求，33 次成功、49 次拒绝、1 次同会话冲突、2 次排队超时、1 次执行超时、1 次取消。两次后台迟到均丢弃。8 次健康检查均为 200。每组排空后检查会话、版本、轮次、回执摘要、无遗留 processing、外键和预览、申请、确认、订单全表摘要，未发现不一致。

这是基于事件的容量实验。屏障等待、SQLite 单写者和线程调度都会影响时长，小样本中 P95 和 P99 可能相同。扩容组等待更多模型进入后才放行，成功请求耗时也可能增加。不能以快速拒绝或这些合成延迟推算吞吐收益、真实网络延迟或大模型能力。

### 复算请求和回执

保留[修复前报告](execution-experiment-before-d028.json)，SHA-256 为 `4cc6050a45ca224c5117721ad03beae87edb7b4fd0ee0a2409e67ef757de785d`。旧报告缺少逐请求数据库事实，无法用新版完整核对绑定关系。

新版每组 request_facts 按发起顺序保存合成会话 ID、消息键、操作类型、结果、HTTP 状态和响应摘要。通过请求任务的上下文变量关联执行指标中的 trace_id，收到 HTTP 响应时另核对正文中的 trace_id。取消时没有 HTTP 响应，状态和摘要为 null。samples 和 workers 可用追踪编号关联。before 和 after 记录临时数据库的数量、版本、轮次、操作、外键及表摘要，不保存消息正文、模型输入或密钥。工作排空后才读取最终快照。

| 场景 | 本实验预期数据库事实 |
|---|---|
| 成功 200 | 同会话、同键、message、同追踪编号、succeeded、租约清空、成功响应摘要匹配，版本和轮次各增加一次 |
| 已登记后取消或执行超时 504 | 唯一对应 failed 行，租约与成功回执均为 SQL NULL，版本不变 |
| 排队超时、容量拒绝 503 | 无操作行，无新轮次 |
| 同会话竞争 409 | 失败者无操作行，成功回执只能绑定胜者 |

上述时序由实验事件控制，取消和超时均发生在模型阻塞期间。错误响应可以有 HTTP 摘要，但数据库失败行不得有回执。判分器按完整行多重集比较，检查重复、遗漏和错误关联。可在仓库根目录复算已保存的报告。

```bash
python -B - <<'PY'
import json
from pathlib import Path
from eval.execution_eval import consistent, percentiles

data = json.loads(Path("docs/v2/execution-experiment.json").read_text())
for r in data["runs"]:
    assert consistent(r["before"], r["after"], r["request_facts"])
    assert len(r["request_facts"]) == len(r["samples"]) == r["requests"]
    for code, stats in r["timings"].items():
        assert stats == percentiles([s for s in r["samples"] if s["outcome"] == code])
print(sum(r["requests"] for r in data["runs"]))
PY
```

## 复现与回退

在装有 requirements-api.txt 依赖的 Python 3.12 或 3.14 环境，从仓库根目录运行。将新实验写入独立文件，避免覆盖已留存的测量。

```bash
python -B -m unittest tests.test_execution tests.test_execution_api tests.test_execution_review
python -B -m unittest discover -s tests -t .
python -B -m eval.execution_eval > "$(mktemp)"
python -B -m eval.context_eval | cmp - docs/v2/context-experiment.json
for mode in quick fault process full; do python -B -m eval.reliability.runner "$mode"; done
```

执行实验的时长随调度变化，复验应核对结果计数、峰值和数据库断言。R05 的确定性上下文实验仍可逐字节比较。此阶段没有新增依赖或迁移，回退时先停止接收请求并排空工作，再部署 R05 代码。后续 R06-B 可沿用执行权、截止时间与业务提交边界，原生异步模型和共享循环的适配仍待实现。
