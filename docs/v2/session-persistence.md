# R04-B · SQLite 会话持久化与执行权

基准为 R04-A 合并提交 `6437d052137c8f268e9b367d7b3319ada8f40c6a`。提供[六个 HTTP 接口](api.md)、模拟身份和离线脚本模型。默认 `create_app()` 在工厂调用时初始化 `return_agent/data/sessions.db`，模块导入不会连接数据库。原 CLI 默认使用另一个文件 `return_agent/data/demo.db`。本次验证只用临时文件。

## 存储结构

```mermaid
erDiagram
    chat_sessions ||--o{ previews : "归属"
    order_lines ||--o{ previews : "快照"
    chat_sessions ||--o{ chat_turns : "完整轮次"
    chat_sessions ||--o{ operations : "请求回执"
    chat_sessions {
        TEXT session_id PK
        TEXT owner_id
        INTEGER version
        TEXT state
        TEXT preview_json
        INTEGER request_id FK
        TEXT last_reply
        TEXT created_at
        TEXT updated_at
    }
    chat_turns {
        TEXT session_id PK,FK
        INTEGER turn_no PK
        TEXT messages_json
        TEXT usage_json
        TEXT created_at
    }
    operations {
        TEXT session_id PK,FK
        TEXT op_key PK
        TEXT action
        TEXT payload_digest
        TEXT status
        TEXT response_json
        TEXT trace_id
        TEXT attempt_id
        TEXT lease_until
        TEXT created_at
        TEXT updated_at
    }
    order_lines ||--o{ confirmations : "订单行"
    order_lines ||--o{ return_requests : "申请"
    confirmations o|--o| return_requests : "确认绑定"
```

原业务表保留。v3 以 previews 为业务快照来源，同时按用户绑定会话和订单行。preview_json 退役并保持 NULL。GET 发现过期时以短事务标记 expired 和 idle，不推进会话版本。旧展示预览失效并提示重新生成，历史成功回执原样保留。详见[预览生命周期](preview-lifecycle.md)。

每个成功消息产生一个 turn_no，等于新版本号。messages_json 仅保存本轮用户消息、assistant 消息、工具调用及其对应结果，保留调用 ID 和参数原文。系统提示词每次从运行时代码构造。文字“确认提交”也保存用户和提示回复，推进版本，保留仍有效的预览和到期时间，不调用模型、不写业务表。usage_json 当前留空，不能将其解读为零消耗。

## 初始化、备份和回退

1. 迁移已有文件前先停止写入，使用 SQLite 备份接口制作独立备份；再复制一份测试副本。只对副本演练迁移，核对三张业务表的行内容、外键与完整性，再安排实际切换。CLI 也调用共享的 init_schema，启动新版 CLI 前同样要备份其 v1、v2 或 v3 文件。
2. `store.init_schema` 在迁移连接临时关闭外键后进入 BEGIN IMMEDIATE，再读取 user_version。空库按顺序执行 schema.sql 至 schema_v4.sql。v1、v2、v3 仅运行高于自身版本的脚本。v4 原子替换会话和操作表，恢复索引及触发器，仅全新 API 库初始化种子。提交前执行 foreign_key_check 并设置版本 4，最终恢复外键。用 sqlite3.complete_statement 分割完整语句，避免 executescript 隐式提交。
3. v4 重启只核对表是否齐全，不重建、不重新播种。非空无版本库、缺少业务表或未知更高版本拒绝启动。运行时检查不等于完整结构审计。迁移失败回滚本次 DDL 和版本号。
4. 回退时停止所有写入并封存现状，恢复迁移前备份到干净路径，使用匹配旧版本的程序打开，验证版本、行数据和完整性。新库中迁移后的会话不会出现在旧备份中。不要只改 user_version，也不要混用旧的 WAL 或 journal 文件。

下面的命令只读取指定的源文件，目标目录必须新建。执行前设置 SOURCE 为演练用的 v1、v2 或 v3 文件路径，先停写。备份和演练文件应留在仓库外。

```bash
python - "$SOURCE" <<'PY'
import sqlite3, sys, tempfile
from contextlib import closing
from pathlib import Path
from return_agent import store

src = Path(sys.argv[1]).resolve(strict=True)
out = Path(tempfile.mkdtemp(prefix="r04b-check-"))
with closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)) as original:
    version = original.execute("PRAGMA user_version").fetchone()[0]
    assert version in (1, 2, 3)
    for name in ("backup.db", "trial.db"):
        with closing(sqlite3.connect(out / name)) as copy:
            original.backup(copy)
with closing(store.connect(out / "trial.db")) as db:
    def business():
        return [db.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall()
                for t in tables]
    tables = ["order_lines", "return_requests", "confirmations"]
    if version >= 2:
        tables.extend(["chat_turns", "operations"])
    if version == 3:
        tables.append("previews")
    before = business()
    store.init_schema(db)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 4
    assert business() == before
    assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
print(out)
PY
```

## 显式操作

v4 允许 submitted、cancelled 两种新会话状态。request_id 仅在 submitted 存在。confirm、cancel 与 message 共用会话内的键、摘要冲突检查和租约检查。显式操作在单一写事务内直接保存 succeeded 或 rejected，后者含 HTTP 状态码，重放优先于版本比较。历史通过 user.name 标记动作。详见[确认与取消](confirmation-and-cancellation.md)。

## 消息请求生命周期

```mermaid
sequenceDiagram
    participant C as 客户端
    participant S as SessionService
    participant D as SQLiteSessions
    participant A as PreviewAgent
    C->>S: text + expected_version + key
    S->>D: A 登记执行权
    D->>D: BEGIN IMMEDIATE，检查归属、回执、版本、租约
    D-->>S: COMMIT 后返回快照或原回执
    opt 本次获得执行权
        S->>D: 加载 turn_no 不超过快照版本的历史
        S->>A: B 独立 Agent 和只读业务连接
        A-->>S: 本轮消息与预览
        S->>D: C 短事务提交候选结果
        D->>D: 复核执行权和方案，写预览、版本、轮次和回执
        D-->>S: COMMIT 或整体回滚
    end
    S-->>C: 响应或结构化错误
```

### A · 登记

先按 session_id 和 owner_id 查会话，不可见返回 404。请求摘要为 action=message、去首尾空白的 text、严格非负整数 expected_version 的键排序紧凑 JSON，UTF-8 编码后计算 SHA-256。幂等键在会话内唯一，trace_id 不参与摘要。

依次处理同键异参 409 KEY_CONFLICT、成功重放、版本不匹配 409 VERSION_CONFLICT。再按 UTC 时间处理过期记录。有效执行者存在时返回 409 SESSION_BUSY，未获得执行权的新键不会被登记。新执行生成独立 attempt_id 和 90 秒租约。写锁获取后才取租约时间。部分唯一索引限制每会话最多一行 processing。

### B · 执行

仓储加载对应版本的历史后关闭读取连接。同步兼容模式的工作线程每轮打开独立业务连接，启用 PRAGMA query_only=ON，使用后关闭。此时没有会话写事务。模型在事务外执行，能同时处理不同会话。同一文件的其他会话此时可以提交。仓储连接单独开启和关闭，默认连接均启用外键和 5000 ms busy_timeout。没有强制切换 WAL，短事务已满足本地演示，仍需接受 SQLite 单写者与锁等待的限制。

### C · 提交与失败

将本轮序列化后进入短事务。先核验版本和执行权，再用同一写连接比对订单快照并更新预览生命周期，构造最终回执。方案不符返回 409 PLAN_CHANGED。按会话、所属用户、原版本条件更新会话并插入轮次。最后按 session_id、op_key、attempt_id、processing 和 lease_until 大于当前时间条件更新回执。任一条件不符返回 409 LEASE_LOST，事务内前面的写入也回滚。阶段 C 只在全部检查通过时对外可见。模型失败、超时、存储异常或构建响应失败时，单独短事务只释放本 attempt 仍持有的 processing 行。清理也遇到存储故障时，租约过期后可接管。

## 消息操作状态机

```mermaid
stateDiagram-v2
    [*] --> processing: 首次登记
    processing --> succeeded: 原版本和执行权均有效
    processing --> failed: 当前执行失败
    processing --> expired: 到期后清理或接管
    failed --> processing: 同键同参重新登记
    expired --> processing: 同键同参重新登记
    succeeded --> succeeded: 重放原回执
```

- 到期采用惰性处理。过期记录在下一次有效登记或失败清理时标记 expired。同键重试复用该行并换 attempt_id，异键接管保留旧行。重试仍需版本匹配。每个键仅保留最近一次尝试，不提供逐次审计日志。
- Agent 的执行预算为 60 秒，租约额外预留 30 秒给读取、线程调度和提交。没有续租。超时阻塞的旧模型调用可能与新调用重叠，只有当前持有者可提交。系统时钟跳变会影响租约，演练用可注入 UTC 时钟。
- 成功回执优先于版本检查。重启后或响应丢失后，携带原键及原请求重试可取回原 trace_id 和业务结果，不新增轮次。GET 才表示当前有效状态。
- 进程在阶段 A 后中断时，已提交轮次仍可读取。租约到期后模型可能再次执行并产生重复费用。该机制保证会话成功提交不重复，无法保证外部模型只执行一次。
- `create_app(sessions=MemorySessions())` 用于进程内测试。它没有数据库租约或重启恢复。显式注入 SQLiteSessions 时，应给仓储和应用传入相同的时钟。传入 connect 时须每次新建兼容 store.connect 的业务连接。

## 验证与限制

在 API 虚拟环境中执行 `python -m unittest tests.test_session_migration tests.test_persistence`，全套运行 `python -m unittest discover -s tests -t .`。测试使用真实临时文件、独立应用实例、事件、屏障和可调时钟。子进程分别验证登记后强制退出、提交后退出。故障触发器在回执更新时中断事务，验证版本及轮次回滚。

R03 验证时先后启动两个 Uvicorn 进程共用一个临时文件。首次创建会话并预览，重启后 GET 与原键重放均恢复预览，版本为 1，轮次为 1，操作为 succeeded，完整性检查通过。HTTP 验证使用固定脚本模型。

R06-A 的[异步服务入口](bounded-execution.md)在取得工作容量后才 acquire。消息提交在同一写事务内完成原有条件更新，然后竞争发布权。撤销先到会抛错回滚全部未提交写入，发布先到则允许事务完成。独立线程清理和原工作线程失败清理都通过同一 attempt_id 限定，重复清理无法释放接管者。执行控制对象不会写入数据库，原有 UTC 租约校验仍生效。正式确认和取消事务保持原样。

当前只用于模拟身份和合成数据。对话、工具结果及回执以明文存放，暂无淘汰或多主机协调。仅恢复完整已提交轮次。R05 的[上下文裁剪](context-budget.md)只影响模型输入。内存仓储不支持正式消费或取消。

## R06-B 异步编排

[原生异步模式](native-async-agent.md)把登记、加载、顺序工具、方案复核、提交和失败清理分别作为完整的同步单元调度。一次调用中的连接由同一工作线程创建、使用和关闭。模型等待期间没有业务连接。文件库各单元可见其他连接已提交的变化，最终发布仍经过 SQLiteSessions.commit 的事务内复核。MemorySessions 搭配 demo_connection 时，每个只读单元建立内容相同但相互独立的内存种子库，不提供跨连接业务写入可见性。需要验证订单变化或正式动作时请用同一文件库。
