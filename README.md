# Return Agent Lab

**退货申请 Agent 后端** · Python / FastAPI / SQLite · 支持离线演示

用户说“我想退一件蓝色短袖”。Agent 可以查订单、查政策、生成预览。只有用户在客户端明确确认后，服务端才会复核并创建退货申请。

**点了确认，页面超时。再点一次，会多出一张退货单吗？**

在下面三组[并发测试](tests/test_actions.py)中，每组都只新增一条退货申请、预占一件商品。测试直接核对数据库中的记录。

| 场景 | 两次确认的结果 | 只新增一条申请的原因 |
|---|---|---|
| 同一会话，相同幂等键和参数并发确认 | `200` 和 `200`，回执相同 | 第二次读取已保存的回执 |
| 同一预览和预期版本，用不同幂等键并发确认 | `200` 和 `409` | 会话版本已更新，预览只能消费一次 |
| 两个会话各有预览，都想退最后一件 | `200` 和 `409 PLAN_CHANGED` | 先提交的申请已占用数量，后提交时重新核对订单 |

## 快速验证

在仓库根目录，使用装有 [API 依赖](requirements-api.txt) 的 Python 3.12 或 3.14 环境运行。测试使用脚本模型、进程内 HTTP 和临时 SQLite，无需 API Key，也无需启动服务。

<details>
<summary>第一次运行？展开查看 macOS / Linux 环境准备</summary>

安装依赖可能需要联网。已有项目环境可跳过这一步。

```bash
python3 -m venv .venv-demo
. .venv-demo/bin/activate
python -m pip install -r requirements-api.txt
```

</details>

```bash
python -B -m unittest -v tests.test_actions.ActionTests.test_confirm_restart_and_lost_response
```

这个测试会重建应用，连接原来的临时数据库，再发送相同的确认请求。它检查两次回执是否相同、预览是否只消费一次，以及申请是否只新增一条、预占数量是否只增加一件。

<details>
<summary>展开完整 HTTP 演示，查看申请编号和数据库增量</summary>

为模拟首次确认成功、客户端未收到结果的情形，第二次确认保留原幂等键、预览 ID 和预期版本。脚本模型只匹配示例中的固定对话。

```bash
python -B - <<'PYTHON'
import asyncio
import sqlite3
import tempfile
from pathlib import Path
import httpx
from return_agent.api import create_app
from return_agent.api_runtime import DemoModel

async def demo(db):
    def client():
        app = create_app(db_path=db, model=DemoModel())
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://demo")

    def count():
        conn = sqlite3.connect(db)
        try:
            return conn.execute("SELECT count(*) FROM return_requests").fetchone()[0]
        finally:
            conn.close()

    async with client() as api:
        before = count()
        s = (await api.post("/v1/sessions", json={})).raise_for_status().json()
        path = "/v1/sessions/" + s["session_id"]
        turn = await api.post(path + "/messages", headers={"Idempotency-Key": "m1"},
                              json={"text": "我想退一件蓝色短袖", "expected_version": s["version"]})
        data = turn.raise_for_status().json()
        p = data["preview"]
        print(data["state"], p["product_name"], p["quantity"])
        assert count() == before
        confirm = dict(headers={"Idempotency-Key": "c1"},
                       json={"preview_id": p["preview_id"], "expected_version": data["version"]})
        first = (await api.post(path + "/confirm", **confirm)).raise_for_status().json()

    async with client() as api:
        retry = (await api.post(path + "/confirm", **confirm)).raise_for_status().json()
        print(retry["state"], retry["request_id"], "回执一致", retry == first)
        print("新增申请", count() - before)
        assert retry == first and retry["state"] == "submitted" and count() == before + 1

with tempfile.TemporaryDirectory() as folder:
    asyncio.run(demo(Path(folder) / "return.db"))
PYTHON
```

使用全新演示数据时，预期输出如下。

```text
awaiting_confirmation 蓝色 T 恤 1
submitted 9003 回执一致 True
新增申请 1
```

</details>

<details>
<summary>展开 10 个核心测试，覆盖并发、取消、事务回滚和模型工具边界</summary>

```bash
python -B -m unittest -v tests.test_api.ApiTests.test_submit_cannot_execute \
  tests.test_actions.ActionTests.test_confirm_restart_and_lost_response \
  tests.test_actions.ActionTests.test_confirm_race \
  tests.test_actions.ActionTests.test_last_item \
  tests.test_actions.ActionTests.test_rollback_and_retry \
  tests.test_structured_rejection.RejectionTests.test_model_declines \
  tests.test_actions.ActionTests.test_cancel_and_replay \
  tests.test_api.ApiTests.test_key_conflict \
  tests.test_structured_rejection.RejectionTests.test_non_requests \
  tests.test_actions.ActionTests.test_concurrent_same_key
```

</details>

## 从模型建议到业务写入

```mermaid
flowchart TD
    M["用户描述退货需求"] --> A["Agent 查询订单、政策或请求预览"]
    A --> V{"可生成预览？"}
    V -->|否| N["澄清或返回业务拒绝"]
    V -->|是| P["保存待确认预览"]
    P -->|用户取消| C["结束预览"]
    P -->|用户确认| R{"核对会话归属、幂等键与请求摘要"}
    R -->|已有匹配回执| O["返回原回执"]
    R -->|同键不同参数| X["拒绝冲突请求"]
    R -->|新请求| T{"版本、预览和订单仍有效？"}
    T -->|否| F["拒绝旧方案"]
    T -->|是| W["创建申请、预占数量并保存回执"]
```

### 为什么先查回执，再校验版本？

第一次确认成功后，会话版本已经递增。客户端重试时手里仍是原版本。如果先比较版本号，就会把一次合法重试误判为冲突。

[会话存储](return_agent/session_store.py)先核对归属，再按会话和 `Idempotency-Key` 找记录。确认请求的摘要包含动作、预览 ID 和预期版本。已有终态回执且摘要匹配时直接返回。同键改参数会得到 `KEY_CONFLICT`。

### 预览有效，为什么还要重新查订单？

预览期间不会预占可退数量。另一个会话可能先完成申请。确认时，[事务管理](return_agent/store.py)通过 `BEGIN IMMEDIATE` 取得写锁，[提交逻辑](return_agent/tools.py)重新检查订单快照、政策版本和可退数量。

确认记录、退货申请、数量预占、预览消费、会话更新和回执在同一事务中提交。模型推理在确认事务之外。[故障注入测试](tests/test_actions.py)分别在写确认后、写申请后、更新预占后和写回执前制造存储异常，验证回滚后原预览仍可重试。

### 模型说“不能办理”，服务端如何验证拒绝依据？

[对话执行器](return_agent/api_runtime.py)只向模型提供查订单、查政策和退货预览三个工具。遇到明确的退货请求，模型正常回答却漏掉预览时，服务端会根据用户给出的订单行和数量判断是否需要补查。

若该订单行对当前用户不可见，服务端记录 `FORBIDDEN` 和 `source=server`，无需再请求模型。[结构化拒绝测试](tests/test_structured_rejection.py)同时检查拒绝依据和业务表，确保订单行、退货申请及确认记录均未改变。会话和审计记录仍会保存。

## 核心 HTTP 接口与边界

[路由定义](return_agent/api.py)中，消息、确认和取消三个操作都要求 `Idempotency-Key` 请求头。

| 接口 | 用途 |
|---|---|
| `POST /v1/sessions` | 创建会话 |
| `GET /v1/sessions/{session_id}` | 读取当前会话、版本和有效预览 |
| `POST /v1/sessions/{session_id}/messages` | 传入消息和预期版本，获取答复或预览 |
| `POST /v1/sessions/{session_id}/confirm` | 传入预览 ID 和预期版本，确认申请 |
| `POST /v1/sessions/{session_id}/cancel` | 取消待确认预览，已提交的申请不受影响 |

默认演示用户为 `U001`，尚未接入生产认证。SQLite 同一时刻只有一个写者。幂等保证覆盖本地申请创建，外部退款不在本项目范围内。离线演示验证业务流程，不能据此推断真实模型的通过率。

本项目使用 AI 辅助编码。作者负责业务约束、方案取舍与测试验收。
