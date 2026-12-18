# R04-B · 持久化业务预览与生命周期

R04-A 建立业务快照。R04-B 增加[正式确认和取消](confirmation-and-cancellation.md)，只有确认接口能从 HTTP 创建退货申请。

## 数据结构与归属

```mermaid
erDiagram
    chat_sessions ||--o{ chat_turns : "完整轮次"
    chat_sessions ||--o{ operations : "执行与回执"
    chat_sessions ||--o{ previews : "会话与用户"
    order_lines ||--o{ previews : "订单行与用户"
    previews o|--o| confirmations : "消费时唯一绑定"
    order_lines ||--o{ confirmations : "原业务确认"
    order_lines ||--o{ return_requests : "申请"
    confirmations o|--o| return_requests : "原提交链路"
    previews {
        TEXT preview_id PK
        TEXT session_id FK
        TEXT owner_id FK
        INTEGER order_line_id FK
        INTEGER quantity
        TEXT product_name
        TEXT plan_hash
        TEXT policy_version
        TEXT status
        TEXT confirmation_id UK,FK
        TEXT created_at
        TEXT expires_at
        TEXT updated_at
    }
```

- `previews` 是 SQLite 当前预览的唯一业务来源。两个复合外键共享 owner_id，分别引用会话和订单行的 ID 与用户组合。数据库禁止跨用户绑定。quantity 限制为正整数。confirmation_id 可空、唯一并引用 confirmations，仅 consumed 必须绑定，绑定后禁止更新或替换。
- 部分唯一索引 `one_active_preview` 限制每会话至多一条 active。按会话和用户一次 LEFT JOIN 读取，免去维护 active_preview_id。chat_sessions.state 是同步更新的界面状态，实际响应依据关联到的有效预览。chat_sessions.preview_json 仅保留旧列，迁移后为 NULL，触发器拒绝重新写入非空值。
- 更新触发器禁止修改预览编号、归属、订单行、数量、商品名、哈希、规则版本和有效期。终态禁止变更状态。插入触发器防止 INSERT OR REPLACE 绕过终态或覆盖当前预览。业务流程不删除历史预览。
- 回执和历史消息只记录过去发生的操作。即使回执仍有旧 preview_id，读取回执也不会写入 previews。内存仓储仅支持进程内的展示和测试。

## 状态与时间

```mermaid
stateDiagram-v2
    [*] --> active: 成功工具方案通过两次复核
    active --> active: 文字确认保留原记录
    active --> superseded: 新普通消息提交成功
    active --> expired: 当前时间达到到期时间
    active --> consumed: 确认
    active --> cancelled: 取消
    active --> invalid: 业务失效
```

确认和取消成功分别进入 consumed、cancelled，会话版本加一，状态为 submitted、cancelled。确认时订单或规则变化进入 invalid，会话与到期时一样回到 idle，版本不变。active 的自环不更新预览。新普通消息成功时先处理到期，再替换仍有效的旧预览。新消息没有成功方案时进入 idle。业务拒绝可以是正常完成的消息。模型或存储异常、方案变化、丢失执行权均不能废弃此前有效的预览。

时间统一为 UTC。以预览工具成功时的时钟为 created_at，expires_at 固定为该时间加 30 分钟。同一轮内相同订单行和数量即使重复预览，也沿用首次成功时的哈希、商品名称与时间。最后一次预览失败会清空本轮候选方案。模型完成、新进程启动、提示文字和回执重放都不会续期。

有效条件为 status=active 且 now < expires_at。没有定时扫描。GET 发现到期后在短事务中重新按条件检查并标记 expired，清除待确认状态，不推进版本，不生成轮次。并发替换产生的新预览会按其自身到期时间重新判断。成功消息提交也会惰性清理。未访问的到期行可能暂时仍标记 active，判断有效性必须同时比较时间。文字“确认提交”只保存提示和轮次，版本加一，不调用模型，不创建确认或退货申请。重放按 R03 契约返回原始回执，当前状态请读取 GET。

## 方案来源与事务

1. 阶段 A 沿用 R03 的短事务，核对用户、回执、版本及租约，取得 attempt_id。成功重放直接返回。
2. 阶段 B 在写事务外运行只读 Agent。preview_return_request 使用现有 validate_return_request、POLICY_VERSION 和 compute_plan_hash。工具从生成方案的同一订单行取得 data.product_name，和 plan 同级，原 plan 四字段与哈希算法保持不变。PreviewAgent 保存首次成功方案副本、时间和商品名称，不从模型回复提取商品名。SessionService._run 按用户回查，分别核对首次名称和方案哈希。通过后使用首次工具名称生成不可变 PreviewSnapshot，服务端分配 ID。公开字段不包含 plan_hash。
3. 阶段 C 在 BEGIN IMMEDIATE 后检查会话、用户、版本、键、attempt_id、processing 和租约。SQLiteSessions 使用同一连接回查订单行，对比原始哈希和首次成功工具返回的商品名。复算只用于比较，写入值始终来自工具。订单行不可见或不一致返回 409 PLAN_CHANGED，保留旧会话、轮次和预览，失败记录无成功回执。
4. 同一事务内处理到期和替换、写入预览、更新会话状态和版本、追加完整轮次。最后再次以 attempt_id 和有效租约为条件，保存成功回执并释放执行权。任一步出错整体回滚，随后按 R03 规则只清理自己的执行记录。没有嵌套写事务，模型调用不持有 SQLite 写锁。

## 历史迁移与回退

- 以下描述升级到 v3 的中间步骤，当前程序会在同一事务继续执行 [v4 迁移](session-persistence.md#初始化备份和回退)。原 v3 程序对空库依次执行 schema.sql、schema_v2.sql、schema_v3.sql。v1 仅执行后两份，v2 仅执行最后一份。全部 DDL、旧展示状态清理、可选空库种子和 user_version=3 在同一事务提交。v3 重启不重复迁移，更高版本拒绝降级。两个实例启动通过 BEGIN IMMEDIATE 串行判定版本。
- 旧 preview_json 缺少可信原始哈希，不能用当前订单补算。历史待确认或带展示预览的会话切换到 idle，清空旧列，将最近回复改为重新预览提示，保留会话 ID、所有者、版本、完整历史轮次和原始成功回执。即使旧预览时间未到，也不导入 previews。使用新键和当前版本重新发送需求。
- 先停止写入，按[备份与副本演练](session-persistence.md#初始化备份和回退)制作独立备份，核对原业务表、聊天轮次、回执、外键和完整性。新版 CLI 共用迁移入口，也应先备份。禁止混跑不同 schema 版本的进程。迁移异常自动回滚。上线后若需回退，先停写、封存现状，再在干净路径恢复迁移前备份和对应程序。单改版本号不能恢复旧状态，备份后产生的数据需另行处理。

## 验证与后续边界

执行 `python -m unittest tests.test_session_migration tests.test_persistence` 和 `python -m unittest discover -s tests -t .`。测试使用临时文件、脚本模型、注入时钟、独立连接和事件屏障。在预览插入后、会话更新时、成功回执写入时分别注入 SQLite 错误，核对旧预览和版本、历史及业务数据。

v3 的事务内复核保证发布时的快照一致性。事务提交后订单仍可变化。R04-B 在独立确认动作的同一业务写事务中重新检查所属用户、版本、当前 active 记录、有效期、首次商品名称、原哈希、规则版本与可退数量，并原子绑定确认、写申请、预占、消费预览和保存回执。取消仅关闭有效预览，不写订单、确认和申请。当前复合外键也会限制具有历史预览的订单行被直接删除或更改所有者。历史记录暂无清理机制。
