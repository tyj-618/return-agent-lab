# R04-B · 正式退货确认与预览取消

基准 `6437d052137c8f268e9b367d7b3319ada8f40c6a`。项目负责人指定显式操作、服务端可信预览、单事务、三层幂等与 CLI 兼容要求。AI 实现 v4 迁移、共享提交函数、路由和测试，选择持久化拒绝回执且拒绝不推进版本。独立审查和人工验收待完成。

## HTTP 契约

`POST /v1/sessions/{session_id}/confirm` 与 `POST /v1/sessions/{session_id}/cancel` 均要求非空白 Idempotency-Key，JSON 仅允许两个字段。preview_id 为去首尾空白的非空字符串，expected_version 为严格非负整数。身份由服务端依赖提供。商品、订单、数量、规则、哈希和确认编号不能由请求指定。使用 GET 最新会话中的预览编号和版本，切勿从模型文字提取。

```json
{"preview_id":"p1","expected_version":1}
```

两种 HTTP 200 示例分别对应不同操作，不能对同一预览先确认后取消。

```json
{"session_id":"s","version":2,"state":"submitted","preview_id":"p1","request_id":9003,"status":"created","reply":"退货申请已提交，申请编号为9003。","trace_id":"t1"}
```

```json
{"session_id":"s","version":2,"state":"cancelled","preview_id":"p2","status":"cancelled","reply":"已取消当前退货预览。","trace_id":"t2"}
```

## 事务边界

```mermaid
flowchart TD
    A[同步路由校验并注入身份] --> B[BEGIN IMMEDIATE]
    B --> C[会话归属 → 同键摘要 → 原回执]
    C -->|命中| D[返回历史状态码及响应]
    C -->|新请求| E[版本检查 → 取 UTC 时间 → 清过期租约并检查 processing]
    E --> F[按用户和会话读取指定预览并校验 active 和到期时间]
    F -->|确认| G[回查订单和首次商品名、哈希、规则版本、资格与数量]
    G -->|通过| H[创建确认 → 申请 → 增加预占 → 确认 used 并关联申请]
    H --> I[预览 consumed 并绑定确认]
    F -->|取消| J[预览 cancelled]
    I --> K[更新会话和版本 → 追加事件 → 写成功回执]
    J --> K
    F -->|已结束或到期| L[必要时关闭当前预览并回到 idle → 写拒绝回执]
    G -->|方案或规则变化| L
    K --> M[COMMIT 后返回 200]
    L --> N[COMMIT 后返回 409 或 410]
```

SessionService.action 不运行模型。SQLiteSessions.action 在同一连接、同一写事务内调用 _prepare 和 _resolve。写锁串行化竞争，不为短操作另建租约。时间在获得锁后取样，等于到期时间即失效。有效 processing 返回 SESSION_BUSY。过期执行者的迟到提交无法通过版本及 attempt_id 检查。预览更新限定用户、会话、编号、active 及绑定为空，更新会话限定用户、版本和原状态。关键写入必须影响一行。拒绝结果以数据返回，退出事务后才由服务映射 HTTP 错误。SQLite 异常或写入行数不符使整笔事务回滚。

CLI 经 tools.submit_return_request 打开事务，保留身份、pending 状态、原确认有效期与 used 重放 already_exists 逻辑。HTTP 只在确认事务中校验通过后创建确认，沿用原预览 expires_at。两者调用 tools.submit_plan_in_transaction 复用订单检查、compute_plan_hash、POLICY_VERSION、validate_return_request、申请写入、预占和确认消费。商品名未进入旧哈希，HTTP 单独核对首次名称。CLI 仍由原 Agent 建立确认，HTTP 不调用 Agent.create_confirmation 或 CLI 事务包装。

## 三层幂等

1. 请求层以 (session_id, op_key) 唯一。归属检查后，优先比对规范化 JSON 的 SHA-256，再回放，最后才检查版本。摘要包含 action、expected_version 和 preview_id，message 继续用 text 替代 preview_id。三个动作共享键空间。succeeded 保存原响应，固定 HTTP 200。rejected 保存原错误体及内部 http_status，返回时移除内部字段。旧消息回执保留，只有存在 preview 时才还原日期。重放保留原 trace_id，不能据此推断当前状态。
2. 业务层只有当前 active 且未过期的预览可以消费。新键无法再消费旧编号。即使不同会话各有合法预览，第一次提交也会改变 reserved_qty，后一次必须重新比对快照。取消不产生确认、申请或预占，也不能撤回申请。
3. 数据库层唯一 active 索引、预览主键、previews.confirmation_id 唯一、return_requests.confirmation_id 唯一与外键共同限制写入。消费触发器核对确认与申请双向编号、归属、订单行、数量、规则、确认哈希及原到期时间。禁止替换、解绑、删除消费记录及修改绑定的确认与申请。后续若引入申请状态更新，须先审查这些限制。

## 状态和历史

| 操作 | 预览结果 | 会话结果 | 版本与历史 |
|---|---|---|---|
| 确认成功 | consumed | submitted，GET 含 request_id | +1，confirm |
| 取消成功 | cancelled | cancelled，GET 的 request_id 为空 | +1，cancel |
| 订单、规则或资格变化 | invalid | idle | 不变 |
| GET 或显式操作发现到期 | expired | idle | 不变 |
| 指向已结束的预览 | 保留终态 | 保留当前会话 | 不变 |
| 后续普通消息成功 | 有效旧预览 superseded | 新预览对应 awaiting_confirmation，否则 idle | +1，普通轮次，清除当前申请编号 |
| 文字“确认提交” | 保留仍有效的预览 | 仅提示独立操作，有效预览以外回到 idle | +1，无业务写入 |

确认或取消成功后 GET 返回确定性回复和空 preview。显式动作的 chat_turns 保存合法 user 与 assistant 消息，user.name 为 confirm 或 cancel，普通消息不设置此字段。失败和重放不追加历史。失效保留上次成功回复，判断可操作性应读 state 和 preview。历史申请与回执不会被后续消息清除。

## 错误与重试

错误体统一包含 code、message、trace_id、retryable。

| HTTP | code | 行为 |
|---|---|---|
| 422 | INVALID_REQUEST | 修正输入，未登记 |
| 404 | SESSION_NOT_FOUND、PREVIEW_NOT_FOUND | 不存在或不属于该用户和会话，未登记 |
| 409 | KEY_CONFLICT、VERSION_CONFLICT | 同键异参或版本冲突，读取会话再决定，已有键不能改参数 |
| 409 | SESSION_BUSY | 等当前消息完成，读取版本再决定，未登记 |
| 409 | PLAN_CHANGED、POLICY_CHANGED、资格原因码如 WINDOW_EXPIRED | 保存拒绝，需重新预览 |
| 409 | PREVIEW_CONSUMED、PREVIEW_CANCELLED、PREVIEW_SUPERSEDED、PREVIEW_INVALID | 保存拒绝，不能再操作该预览 |
| 410 | PREVIEW_EXPIRED | 保存拒绝，需重新预览 |
| 503 | STORE_UNAVAILABLE | 存储故障，恢复后原键原参数重试 |

只有 503 在以上错误中标记 retryable。响应丢失时原键原参数重试，即使版本已变化也可取回已提交结果。不同键使用旧版本会优先得到 VERSION_CONFLICT。明确业务失效提交终态和拒绝回执；系统异常回滚全部写入，不把错误记为成功。

## 迁移和恢复

见[会话迁移演练](session-persistence.md#初始化备份和回退)。v4 保留七张表，重建受 CHECK 限制的 chat_sessions、operations。新增 request_id 外键与 submitted 等价约束，允许 cancelled 和 rejected 回执。迁移连接在事务外暂时关闭外键，BEGIN IMMEDIATE 后重新读版本，复制旧行，替换表并恢复索引、旧预览禁写触发器。业务表、chat_turns 与 v3 previews 原地保留。v3 正常流程从未绑定确认，发现人工写入的 consumed 或已绑定行拒绝升级。提交前 foreign_key_check 必须为空。DDL、种子、数据和版本号一起提交或回滚，finally 恢复外键。仅支持仓库定义的旧结构，自定义索引和触发器须另行核对。

先停写，使用 SQLite backup 制作备份和演练副本。迁移失败保留原文件排查。回退须停写、封存 v4、核对新增申请及预占，恢复备份到干净路径并切回匹配程序。备份之后的提交不会自动恢复，必须单独对账。不能只改版本号或混用不同版本进程。

## 验证

运行 `python -m unittest tests.test_actions tests.test_session_migration` 以及 `python -m unittest discover -s tests -t .`。仅用临时文件和脚本模型。本地 Uvicorn 三个进程先后共用一个临时文件，预览后重启，确认返回 9003，重新预览再取消，第二次重启重放两次原请求，返回原编号和追踪号。GET 保持版本 4、cancelled。最终 1 条 used、申请由 2 增至 3、订单行 101 预占从 0 到 1，4 个轮次和 4 条成功回执。只验证本地 HTTP 和数据库一致性，不衡量模型效果或高负载性能。

## R04-C 补充约定

CLI 与 HTTP 从各自原定起点计时，统一在 now >= expires_at 时到期。调用 submit_plan_in_transaction 前必须先在同一连接取得 BEGIN IMMEDIATE 写事务，在锁内读取业务状态，并由调用方负责提交或回滚。conn.in_transaction 只能确认事务存在，不能证明已经获得写锁。当前 v4 触发器保护已绑定的整行申请，未来审批退款需要明确允许的字段和合法状态转换，继续保护确认与申请的对应关系。详见[可靠性实验](reliability-experiments.md)。
