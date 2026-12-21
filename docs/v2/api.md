# R06-B · 本地退货 API

本版本演示建会话、对话、生成预览、确认和取消。默认身份为模拟用户 U001，默认模型是离线脚本 DemoModel。脚本只识别下方示例句，其余普通输入返回使用提示。脚本读取查询结果，再请求现有预览工具校验。本地 HTTP 验证只检验服务链路。它没有真实模型回退路径，不能用来衡量自然语言理解能力。

## 安装和运行

在项目根目录使用 Python 3.12 或 3.14。本地已在 3.12.14 和 3.14.7 验证。requirements-api.txt 引用原 requirements.txt，纯 CLI 使用者可继续只安装原依赖。完整测试套件需要 API 依赖。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-api.txt
python -m unittest discover -s tests -t .
python -m uvicorn return_agent.api:create_app --factory --host 127.0.0.1 --port 8000 --workers 1
```

已有 uv 虚拟环境时可用 `uv pip install --python .venv/bin/python -r requirements-api.txt`。无需 .env 和 API Key。用浏览器打开 [Swagger UI](http://127.0.0.1:8000/docs)，选择接口后点击 Try it out。机器可读契约见 [OpenAPI JSON](http://127.0.0.1:8000/openapi.json)。服务只适合单进程本机演示，切勿暴露到公网。

## 原生异步离线启动

```bash
python -m uvicorn return_agent.api:create_native_app --factory --host 127.0.0.1 --port 8000 --workers 1
```

两种模式使用下文相同的接口、样例和本地演示数据。默认 `sync_threaded` 使用 model。选择 `create_app(execution_mode="native_async")` 时默认使用无密钥 AsyncDemoModel，也可注入 async_model 或 async_model_factory。不要同时提供两种客户端。应用仅负责关闭工厂创建的客户端。详见[原生异步设计与复现实验](native-async-agent.md)。

## HTTP 模型输入

每次模型调用和重试都会重新选择完整历史后缀。默认估算输入上限为 6656，包含系统指令、工具定义和本轮全部消息。工厂支持注入 `context_builder` 和 `context_observer`。详见[预算配置与逐调用实验](context-budget.md)。窗口只影响模型输入，数据库仍保存完整历史。超限时停止本轮，不发布新预览、不推进版本。

## 预览兼容性

SQLite 以 previews 为当前预览来源，原始方案哈希仅保存在内部。生成时间取工具成功时刻，30 分钟后到期。GET 可惰性标记到期，不改变版本。旧 v2 展示预览在迁移时失效，原回执保留，需用新键重新生成。发布前和写事务中都会核验订单快照。若失败，GET 仍可读取此前有效的预览。详见[预览生命周期](preview-lifecycle.md)。

## 请求路径与模块

```mermaid
flowchart TD
    A[HTTP] --> B[FastAPI 路由 / Pydantic / 身份依赖]
    B -->|消息| Q[专用执行器与有界 FIFO]
    Q --> C[SessionService]
    B -->|创建、读取、确认、取消| C
    C --> D[SessionRepository / SQLiteSessions]
    D -->|确认或取消| L[确定性短事务与回执]
    L --> K
    D --> E{消息类型}
    E -->|文字确认| F[仅提示独立确认操作]
    E -->|普通消息| G[PreviewAgent 共享执行循环]
    G --> W[按完整轮次构建独立窗口]
    W --> H[脚本或注入的模型]
    H --> G
    G --> I[查询订单 / 查询规则 / 预览]
    I --> J[原有 validation / policy / store]
    J --> K[(SQLite 演示数据)]
```

- `return_agent/api.py` 定义工厂、路由、请求与响应模型、错误格式。消息入口使用 async def，默认在线程池运行同步服务，原生模式直接等待模型协程并在线程池执行 SQLite 单元。其他同步路由仍由 FastAPI 调度。健康检查仅报告服务存活。
- `return_agent/execution.py` 管理每个应用的准入、队列、超时和撤销。工厂支持 execution_config、monotonic、execution_observer。默认 8 个工作槽、16 个等待位、最多排队 2 秒。见[受限并发与实验](bounded-execution.md)。
- `return_agent/service.py` 编排消息执行。`return_agent/session_store.py` 提供 SQLiteSessions 和可注入的 MemorySessions。默认 API 在独立的 `return_agent/data/sessions.db` 持久化会话和回执，仅新建空库时初始化业务种子。普通消息使用独立的 query_only 业务连接。详见[迁移与重启恢复](session-persistence.md)。
- `return_agent/api_runtime.py` 每轮新建 PreviewAgent，恢复该会话的历史，成功后才保存新轮次。ApiTrace 仅向调试日志输出事件类型、步骤和追踪编号。服务端从成功的工具方案读取订单行、数量和规则版本，保存工具首次返回的商品名并按用户回查核对，生成预览编号和有效期。回复文本没有生成预览的权限。
- `return_agent/agent.py` 通过 tool_schemas 和 allowed_tools 分别约束模型可见工具和实际执行。HTTP 仅允许 query_orders、get_return_policy、preview_return_request。CLI 和旧评测仍使用四工具。直接复用 ChatSession.handle 会在“确认提交”时创建确认记录并再次运行模型，因此 HTTP 入口单独处理这句话。

工厂支持 `create_app(model=..., identity=..., clock=..., sessions=..., connect=..., db_path=...)`。model 实现同步 chat(messages, tools, timeout)，不在共享客户端保存会话上下文。identity 是无参 FastAPI 依赖，测试可覆盖 current_user。clock 返回带时区的 UTC datetime，预览按该时钟计时，Agent 超时预算沿用单调时钟。sessions 实现 SessionRepository。connect 每次返回单独的已初始化 SQLite 连接，需兼容 store.connect 的行格式。

## 接口契约

| 方法和路径 | 输入 | 成功响应 |
|---|---|---|
| GET /health | 无 | 200，status 为 ok |
| POST /v1/sessions | JSON 空对象 {} | 201，session_id、version=0、state=idle |
| GET /v1/sessions/{session_id} | 路径会话 ID | 200，session_id、version、state、reply、preview、request_id |
| POST /v1/sessions/{session_id}/messages | Idempotency-Key 头及 JSON 消息 | 200，session_id、version、state、reply、preview、trace_id、reason_code |
| POST /v1/sessions/{session_id}/confirm | Idempotency-Key、preview_id、expected_version | 200，submitted，含 request_id 和原预览编号 |
| POST /v1/sessions/{session_id}/cancel | 同上 | 200，cancelled，不撤销已有申请 |

所有请求体都拒绝额外字段，包括 current_user_id。消息 text 必须为字符串，去首尾空白后 1–2000 字符。expected_version 必须为非负整数，拒绝布尔值和数字字符串。Idempotency-Key 去首尾空白后不得为空。

先检查会话归属，再按会话和键查成功回执，最后校验版本。同键且规范化 text 和 expected_version 均相同，返回原响应（含原 trace_id），无需更新版本即可重试。新消息成功后版本加一。执行失败记录状态与摘要，未写成功回执，不推进版本。同键同参且版本仍匹配可重试。重放历史响应不代表当前状态，读取最新状态请用 GET。即使已超过 30 分钟，重放仍返回原始 expires_at 和当时的状态，不重新运行模型，不激活过期预览，也不覆盖后续版本、回复或新预览。

初始 reply、preview 为 null。普通消息成功后替换旧预览，最后一次预览失败时不保留之前的成功结果。有效预览对应 awaiting_confirmation，从工具成功时起有效 30 分钟。过期后 GET 返回 idle 和空预览，读取不改变版本。业务拒绝仍返回 200，reason_code 取自工具，例如 INSUFFICIENT_QUANTITY。文字“确认提交”更新最近回复，版本加一。保留有效预览的原编号和 expires_at，不续期，只保存会话轮次和回执，不调用模型，不创建确认记录或退货申请，不改变任何订单行的 reserved_qty。正式操作见[确认和取消契约、错误码与重试](confirmation-and-cancellation.md)。三个写动作共享幂等键，显式操作只接受非空 preview_id 和 expected_version。成功后版本加一，GET 返回空预览和最新回复，仅 submitted 有申请编号。

## 用 curl 验证

在另一个终端按顺序执行。首次创建会话返回类似 `{"session_id":"abc","version":0,"state":"idle"}` 的对象。以下命令自动提取真实编号。

```bash
base=http://127.0.0.1:8000
curl -sS "$base/health"
sid=$(curl -sS -H 'Content-Type: application/json' -d '{}' "$base/v1/sessions" |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["session_id"])')
url="$base/v1/sessions/$sid"
curl -sS "$url"

curl -sS "$url/messages" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-1' \
  -d '{"text":"我想退一件蓝色短袖","expected_version":0}'

curl -sS "$url/messages" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-2' \
  -d '{"text":"确认提交","expected_version":1}'
curl -sS "$url"
```

继续在临时演示库操作。文字提示后版本为 2。下面默认确认，若要取消则先改为 action=cancel。重放时重复最后一条 curl，保留原 body 和键。

```bash
action=confirm
body=$(curl -sS "$url" | python3 -c 'import json,sys; s=json.load(sys.stdin); print(json.dumps(dict(preview_id=s["preview"]["preview_id"],expected_version=s["version"])))')
curl -sS "$url/$action" -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-3' -d "$body"
```

首条消息的响应示例（编号已简写）如下。

```json
{
  "session_id": "abc",
  "version": 1,
  "state": "awaiting_confirmation",
  "reply": "订单行 101，退货数量 1（规则版本 policy-v1）。仅供预览，尚未提交。",
  "preview": {
    "preview_id": "p1",
    "product_name": "蓝色 T 恤",
    "order_line_id": 101,
    "quantity": 1,
    "policy_version": "policy-v1",
    "expires_at": "2026-12-14T09:38:34.090569Z"
  },
  "trace_id": "t1",
  "reason_code": null
}
```

重复发送 demo-1 可验证重放。换新键却仍传版本 0 可复现以下错误。

```json
{"code":"VERSION_CONFLICT","message":"请重新读取会话版本","trace_id":"t2","retryable":false}
```

| HTTP | code | 处理 |
|---|---|---|
| 404 | SESSION_NOT_FOUND | 会话不存在或不属于当前用户 |
| 409 | KEY_CONFLICT | 同键异参，有新意图时使用新键 |
| 409 | VERSION_CONFLICT | 重新读取会话，再决定是否发送 |
| 409 | SESSION_BUSY | 有效租约内已有请求执行，稍后重试 |
| 409 | LEASE_LOST | 本次执行权已失效，先查询最新会话 |
| 409 | PLAN_CHANGED | 发布前或事务内订单行不可见、快照不一致，请重新预览 |
| 422 | INVALID_REQUEST | 检查请求体和幂等键 |
| 422 | CONTEXT_BUDGET_EXCEEDED | 本轮必要内容超过预算，检查输入、工具结果大小或服务配置，retryable=false |
| 500 | CONTEXT_PROTOCOL_ERROR | 消息顺序或工具调用与结果关联异常，检查历史和模型适配器，retryable=false |
| 503 | AGENT_BUSY | 消息容量已满或应用正在关闭，稍后使用原键重试 |
| 503 | QUEUE_TIMEOUT | 等待容量超时，未登记执行权，稍后使用原键重试 |
| 503 | AGENT_UNAVAILABLE / STORE_UNAVAILABLE | 模型失败、循环未正常结束或存储不可用，稍后重试 |
| 504 | MODEL_TIMEOUT | Agent 超时或客户端抛出 TimeoutError，稍后重试 |

503、504 的 retryable 为 true，模型内部异常细节不回传。

### SDK 超时与服务端截止时间

当请求仍有充足预算、SDK 默认关闭内部重试且每次立即抛出 OpenAI APITimeoutError 时，两条路径有以下兼容差异。

|模式|异常处理|SDK 调用次数|HTTP 结果|
|---|---|---:|---|
|sync_threaded（默认）|同步客户端包装为 LLMError，Agent 额外重试两次|3|503 AGENT_UNAVAILABLE|
|native_async|异步客户端映射为 TimeoutError，停止重试|1|504 MODEL_TIMEOUT|

当首次调用异常返回时已达到服务端请求截止时间，两种模式均只调用一次并返回 504 MODEL_TIMEOUT。实际调用次数受剩余预算限制。单独的 FIFO 排队上限先耗尽时仍为 503 QUEUE_TIMEOUT。上述模型失败不会推进版本、追加历史、替换当前预览或产生成功回执。失败操作按 attempt_id 清理，调用方可使用原幂等键重试。

消息路由先完成请求校验和身份依赖，再统一准入，包括文字确认和重放。满载时可以先于 404、409 或成功重放返回 503。获得容量后才在仓储核对所有权、幂等键和版本。收到 504 或响应丢失时，提交可能已赢得发布权，请先用原键和原参数重试。任务取消与底层网络断连的区别见执行文档。

## 限制与后续衔接

默认 SQLite 模式支持重启后恢复已提交轮次和原回执。内存替代实现不提供跨进程恢复。身份仍为模拟依赖，历史和回执没有自动清理策略。确认和取消仅支持 SQLite 仓储，MemorySessions 仅供消息测试，显式操作返回 503。
