# v2 缺陷台账

R02 的四项记录均以已合并提交 `d22fecfa4595889cda30e8d068cca7169a12a5d4` 的代码和测试为依据。该提交为 PR #2 的 squash 结果，功能分支提交为 `0261700a614601363d1938f3dcbdb3329bceb4fd`，两者文件树相同。无法据此区分单项修复提交或个人分工。R03 记录对应本分支的实现和本地回归测试。

| 编号 | 现象及原因 | 修复与验证 | 状态 |
|---|---|---|---|
| V2-D001 | 存储异常被模型回复掩盖。查询工具封装了错误，模型仍可给出普通回复，HTTP 返回 200。 | R02 的 api_runtime.py 中 PreviewAgent._execute 识别 TIMEOUT 和 STORE_UNAVAILABLE，服务映射到 503。tests/test_api.py 的 test_store_failure 模拟订单查询失败。 | R02 已合并 |
| V2-D002 | 浅拷贝污染会话历史。模型或 Agent 修改嵌套工具消息、保留输入引用后再改写，可污染原轮次。 | R02 在 service.py 隔离读入和保存的历史。test_failure_cannot_mutate_existing_turns、test_model_cannot_retain_live_history 和 test_runtime_does_not_share_nested_history 检查历史不变。R03 内存仓储复制读写，SQLite 从 JSON 还原。 | R02 已合并，R03 回归通过 |
| V2-D003 | 会话状态部分更新。响应构建失败或回复类型非法时，版本可能已推进。 | R02 先构造候选状态和响应，检查回复类型，再发布。test_failed_view_does_not_publish_partial_turn、test_invalid_model_reply_not_committed。R03 另以 test_commit_rollback 验证回执写失败后的事务回滚。 | R02 已合并，R03 回归通过 |
| V2-D004 | CLI 与 HTTP 工具定义共享。浅层筛选保留了嵌套字典引用，模型修改参数可能影响后续调用。 | api_runtime.py 复制白名单定义，agent.py 每次模型调用单独复制工具定义。test_tool_schemas_isolated 修改并清空入参后检查两套定义。 | R02 已合并 |
| V2-D005 | R03 拆分仓储后 service.py 缺少 uuid4 导入，生成预览抛出 NameError。首轮集成运行 171 项中 35 项报错。 | 恢复预览编号生成函数导入，test_preview 和 test_preview_restart 通过。 | R03 本地已修复 |
| V2-D006 | 持久化回执将 UTC 到期时间写为 +00:00，HTTP JSON 使用 Z。test_lost_response 对比库中回执与重放响应时失败。 | session_store.py 的 JSON 编码统一 UTC 为 Z，重放时还原 datetime。原测试逐字段比较通过。 | R03 本地已修复 |

复核命令为 `python -m unittest tests.test_api tests.test_persistence tests.test_session_migration`。原始 R02 代码可用 `git show d22fecf:return_agent/service.py` 等命令查看。

## V2-D007 · Agent 生成最终回复期间订单状态变化，导致失效预览仍然被返回

**发现方式**　独立源码审查与额外并发业务状态模拟实验。R03 已修复并通过本地回归。

**复现**　在临时 SQLite 文件中先提交一轮订单行 102 的预览。U001 再预览订单行 101 的 1 件商品。脚本模型收到成功的预览工具结果后，在返回最终文本前，用独立连接提交 `reserved_qty = purchased_qty`。此时剩余可退数量为零。分别改为 `returnable = 0` 和 `status = 0` 也能复现。修复前三项均实际返回 HTTP 200、awaiting_confirmation 和订单行 101 的新预览，预期为 409 PLAN_CHANGED。

**根因和修复**　SessionService._run 在模型生成最终回复后回查订单行，只检查是否存在，沿用了旧方案。现在按用户回查后，订单行不可见或 `tools.compute_plan_hash(line, plan["quantity"])` 与工具保存的 plan_hash 不同，均在构造新预览前返回 409 PLAN_CHANGED。请求记录为 failed，不发布候选会话状态。

**回归**　运行 `python -m unittest tests.test_persistence -k test_preview -v`。test_preview_reserved_changed、test_preview_returnable_changed、test_preview_status_changed 验证独立写入前后的业务快照、无新增确认和申请、保留原会话版本及预览、轮次与旧成功回执不变、新请求没有成功回执。test_preview_restart 覆盖订单未变化时的正常生成与恢复。修复后四项均通过。

**剩余窗口**　回查之后到会话提交、响应送达及用户确认之间，订单仍可能变化。该检查仅缩小失效窗口。R04 正式提交仍需在同一业务写事务中重新校验方案哈希、规则版本、订单资格和剩余数量。

## V2-D008 · 发布前回查与会话提交之间订单变更

在 R03 基准上运行 test_order_change_between_recheck_and_commit。独立连接在 SessionService._run 回查完成后、SQLiteSessions.commit 开始前将订单行 101 的 reserved_qty 改为 purchased_qty。实际返回 HTTP 200，预期 409 PLAN_CHANGED。V2-D007 的回查无法覆盖这段时间。

R04-A 在最终 BEGIN IMMEDIATE 内用当前连接核对原始哈希和商品名，保留事务外检查。回归验证返回 409，旧订单行 102 的预览、历史和版本保留，失败操作无成功回执。事务提交后订单仍会变化，正式确认仍需再次校验。

## V2-D009 · 同一轮重复预览覆盖首次方案

R04-A 开发时，脚本模型在同一轮两次请求订单行 101、数量 1。test_repeated_tool_does_not_renew_same_plan 观察到第二次工具调用使到期时间延长 5 秒。test_repeated_tool_cannot_replace_original_hash 在两次调用间将预占改为 1，剩余数量仍允许申请，第二次调用覆盖原哈希，实际返回 200。

PreviewAgent 现在按本轮订单行和数量保存首次成功结果及时间。重复调用不刷新，订单快照变化返回 409。两项回归通过。

## V2-D010 · SQLite 替换写入绕过终态保护

R04-A 开发时，test_terminal_preview_cannot_be_replaced_in_place 对已 superseded 的编号执行 INSERT OR REPLACE，预期的 IntegrityError 未发生。原保护只覆盖 UPDATE，替换写入可重新插入 active 行。

schema_v3.sql 增加 BEFORE INSERT 触发器，禁止复用既有编号和覆盖现有 active 行。回归验证替换被拒绝，原记录保留 superseded。该测试模拟直接 SQL 写入，HTTP 没有开放此类操作。

## V2-D011 · 商品名称原始快照缺失

**发现方式**　独立源码审查以及外部数据库状态变化模拟实验。R04-A 已修复并通过本地回归。

**复现及证据**　U001 预览订单行 101 的 1 件蓝色 T 恤。在工具成功、模型最终回复前通过独立 SQLite 连接把商品名改为“红色外套”。修复前 test_product_rename_before_reply 实际返回 HTTP 200，reply 为“已生成蓝色 T 恤预览”，preview.product_name 为“红色外套”，version=1、操作 succeeded。同轮重复预览时也错误返回 200。

**原因与修复**　原 plan_hash 不包含商品名，服务在模型回复后才取名，两次回查可能读到相同的新名称。现在 preview_return_request 从生成方案的同一订单行读取 data.product_name，保持 plan 四字段及哈希算法不变。PreviewAgent 按本轮订单行和数量保存首次成功方案、时间、商品名。重复调用不能覆盖首次名称。SessionService 用首次名称构建快照，回查不一致返回 409 PLAN_CHANGED。

**与既有校验的关系**　V2-D007 在模型回复后比较订单哈希，V2-D008 将复核延伸到最终写事务。V2-D011 修正两次比较使用的商品名来源。在事务提交后仍可能改名，R04-B 正式提交时须在业务写事务中重新校验商品名称及方案。

**验证**　运行 `python -m unittest tests.test_persistence -k product_rename -v`。test_product_rename_before_reply 和 test_product_rename_between_repeated_previews 在进入提交前拒绝改名。test_product_rename_between_recheck_and_commit 验证事务内拒绝。三项均核对会话版本、历史、预览和成功回执不变，失败操作无成功响应。正常名称、原 plan 契约、CLI 闭环分别由 test_persist_original_tool_snapshot、test_allowed_returns_plan、test_cli_flow_on_upgraded_file 覆盖。

## V2-D012 · 消费状态缺少确认绑定

R04-B 本地临时库实验。v3 成功预览后直接执行 `UPDATE previews SET status='consumed'`，test_binding_immutable 预期的 IntegrityError 未发生。原外键允许空值，终态触发器只限制离开终态，没有约束进入 consumed。v3 HTTP 尚不能执行该写入。v4 禁止直接插入已绑定预览，消费时核对已使用的确认和申请，随后禁止解绑。test_unbound_v3_consumption_cannot_be_imported 还复现了初版迁移放行异常旧行，现拒绝迁移并保留版本 3。以上回归通过。

## V2-D013 · 替换更新转移确认绑定

R04-B 实现期间，test_replace_cannot_steal_binding 使用固定时钟在两个会话生成同一订单的相同预览，确认第一条后直接对第二条执行 `UPDATE OR REPLACE`，使用第一条的确认编号并改为 consumed。修复前未抛 IntegrityError。唯一键冲突可导致原行被替换，V2-D010 的插入保护不覆盖该更新。v4 现在在 UPDATE 前检查确认编号是否已绑定，回归验证写入失败且原两行分别保持 consumed、active。该实验使用直接 SQL，HTTP 不接受 confirmation_id。

以上两项由 AI 在实现项目负责人指定的绑定审查与测试时复现、修复并本地验证，待独立复核。

## V2-D014 · CLI 在到期瞬间仍能提交

项目负责人在独立审查中指出 CLI 与 HTTP 边界差异。R04-C 本地固定 UTC 时钟，令确认 expires_at 与当前时间相等。修复前 test_expiry_equality_is_expired 收到 ok=True，断言 True is not False。原 CLI 只检查当前时间大于到期时间。AI 将条件改成大于或等于，保留原 CLI 起算点和已使用确认的重放顺序。修复后返回 CONFIRMATION_EXPIRED，确认变为 expired，申请和预占增量均为零。

## V2-D015 · 实验判分遗漏无响应和错误轮次编号

R04-C 开发期间用人工变异验证实验框架。test_incomplete_response 将一条响应改为无响应，原统计仍计完成一轮。test_wrong_history 将第二轮编号改为 4，原判定仅比较条数，未报错。另两个反例 test_mutated_snapshot、test_missing_prepare_receipt 分别替换商品名、移除准备回执，原判定未发现。AI 修复完成轮次条件，逐项比较轮次编号、原始快照不可变字段和准备回执。四个反例均通过，重新执行 quick、full、fault 和 process。以上属于实验代码的缺陷，未观察到业务服务产生对应的错误记录。

## V2-D016 · 消息恢复判分遗漏最终会话和历史关联

**发现与复现**　第二轮独立审查指出 registered 恢复后把 idle 改成 submitted 或把第二轮编号改成 99，仍然被接受。AI 在临时库分别运行 registered、model、late，复制结果后单独改变字段。late 的内容反例同步改变 winner 副本，以隔离原有的快照相等检查。修复前 test_submitted、test_turn_99 在三种场景均为 `AssertionError: 0 != 1`，即预期一次恢复失败，实际计零次。删除 retry.status 还会引发 KeyError。补测发现 Python 的 True 与 1 比较相等，test_boolean_turn 在三个场景同样误通过。

**原因与修复**　原判分依赖重试响应的 state、首行 version 和历史长度。现在以准备阶段的会话为基准，检查唯一会话的 ID、idle、整数版本 2、显式空 request_id，逐项对比两个轮次的会话和严格整数编号。核验准备回执、processing、重试请求与成功回执、原始预览快照及 superseded 状态、空绑定和业务数据，保留 late 的 LEASE_LOST 与胜者快照比对。缺失证据按失败处理。

**回归**　运行 `python -m unittest tests.test_reliability_review.MessageRecoveryTests`。包括独立改变 winner 的反例和无变异成功对照。

## V2-D017 · 购买数量变化漏检

**发现与复现**　第二轮独立审查提出订单行 101 在确认后从 [1, 2] 变成 [1, 3]。数组顺序为预占、购买。AI 在临时生成的 Quick 数据副本中只改购买量。修复前 test_target_purchase 和 test_other_purchase 均为 `AssertionError: False is not true`，即所有判分指标仍为零。test_malformed_line 也复现了缺少购买量时误通过。

**原因与修复**　旧逻辑只读最终预占。现在核对每个原订单行的两个整数，购买量必须保持不变，预占须为原值加获胜方案数量，非目标行增量为零。保留行集合检查和原购买上限，新增最终购买上限检查。购买量差异记入 incorrect_reservations。

**回归**　目标和非目标购买量、非目标预占、行新增和删除、缺少购买量以及已有超额预占断言均通过。

## V2-D018 · 实验计划与轮次未严格对应

**发现与复现**　第二轮独立审查发现保持 metadata 不变，将首轮 iteration 从 1 改为 2 后仍可回放。AI 在独立临时目录重建该变异，修复前 test_iteration_mismatch 返回 `AssertionError: ValueError not raised`。重复计划编号、case 或 n 错配、请求移动到另一有效轮次也未被入口拒绝。

**原因与修复**　集合去重掩盖计划重复，回放只判断轮次 ID 是否存在。现在分别建立计划与实际记录索引，拒绝重复、未知及类型错误的字段，按 ID 核对 case、n、iteration。请求须指向实际记录的轮次，且会话和预览编号组合必须匹配该轮准备快照。缺失整轮且没有残留请求时，仍记 missing 失败。

**回归**　运行 `python -m unittest tests.test_reliability_review.ReplayTests`，覆盖四字段、重复、缺失、未知及请求关联。以上三项均为实验判分缺陷。未修改业务服务或原始数据。

## V2-D019 · 无 Git 元数据的源码副本无法运行实验

**复现与修复**　独立审查提出兼容性检查。AI 在无 .git 的临时副本中调用 provenance，修复前 test_without_git 报 `git rev-parse HEAD` 退出码 128。现在仅当项目根目录具有 .git 文件或目录时读取 Git 信息，避免使用外层仓库的 HEAD。无元数据时 commit 与 dirty 均记录为 JSON null，仍按文件内容生成 SHA-256。真实无 Git 副本的 297 项测试通过，记录了 27 个源码哈希。

## V2-D020 · HTTP 模型客户端可修改待保存的对话

**发现与复现**　R05 开发前运行 test_client_cannot_rewrite_current_turn。脚本模型在工具返回后修改收到的用户消息和嵌套函数参数，正常返回最终回答。读取 SQLite 已提交轮次，首个断言失败，`AssertionError: 'mutated' != 'original'`。

**原因与修复**　模型直接接收 Agent.messages，服务随后从同一对象提取本轮。HTTP 现在每次发送独立深拷贝。回归检查用户原文和函数参数，test_multiple_tools_and_retry_rebuild 另验证重试隔离。CLI 保留原调用方式。

## V2-D021 · 用户消息可携带错放的工具字段

**发现与复现**　R05 开发中 test_reject_misplaced_tool_fields 向构建器传入含 tool_calls 的 user 消息，初版报 `ContextProtocolError not raised`。该测试针对内部消息结构，HTTP 请求体没有开放这些字段。

**原因与修复**　初版只验证工具组内的对应关系。现对所有消息限定 tool_calls 只属于 assistant，tool_call_id 只属于 tool。回归覆盖两种错放字段。

## V2-D022 · 统计回调异常覆盖预算错误

**发现与复现**　R05 开发中 test_observer_failure_cannot_mask_budget 将输入预算设为两单位并注入抛出异常的回调。初版返回 `AGENT_UNAVAILABLE`，预期为 `CONTEXT_BUDGET_EXCEEDED`。

**原因与修复**　记录超限统计时回调异常打断了原异常传播。现隔离回调异常，只记录 trace ID 和固定警告。回归核对错误码、零模型调用和无新增轮次。

## V2-D023 · 上下文构建后未重新核算 Agent 剩余时间

**发现与复现**　独立源码审查发现。使用 FakeClock 和正常构建窗口后推进时钟的 TimedBuilder，无需 sleep。总预算 1 秒、构建 2 秒时，修复前 test_over_deadline 实际输出为 `('final_answer', [(2.0, 1.0)]) != ('timeout', [])`。括号内依次为调用时刻和传给模型的 timeout。恰好用尽预算也发送了请求。总预算 10 秒、构建 3 秒时得到 `[10.0] != [7]`。构建 3 秒、模型 2 秒时记录了 `5000 != 2000` 毫秒。HTTP 集成测试得到 `200 != 504`。

**根因与修复**　Agent._call_model 在准备输入之前确定了单次超时上限并启动模型计时。现在保留构建前检查，每次构建完成后再次读取剩余总时间。余额小于等于零时沿用 timeout 路径，否则取余额与单次上限的较小值，再启动独立模型计时。总时间起点保持不变。

**回归**　运行 `python -m unittest tests.test_context_api.ContextDeadlineTests tests.test_context_api.ContextApiTests.test_context_timeout_preserves_session`。8 项测试覆盖超时、相等边界、剩余时间、单次上限、工具后调用、重试、模型耗时及 HTTP 504。修复前报告 8 个失败断言（含两个重试子用例，单次上限测试已通过），修复后 8 项全部通过。HTTP 测试核对版本、历史、有效预览、业务表、原回执、失败执行权清理及同键后续请求。

## V2-D024 · HTTP 任务取消后，已进入写事务的消息仍可发布

**发现与复现**　R06-A 测试先行。先在 R05 基准 d996aa6 上用临时 SQLite 文件和脚本模型生成预览，在 SQLiteSessions._update_preview 写完事务内的预览后用线程事件暂停。取消 HTTP 任务、确认收到 CancelledError，再放行工作线程并等待第二个写者取得锁。test_cancel_before_publication 的原始失败输出为 `First list contains 1 additional elements.`，期望历史为空，实际已多出一轮。

**根因**　取消 ASGI 协程不会终止已经运行的同步线程。原有 attempt_id、版本和租约能防止失去执行权的请求覆盖接管者，但客户端任务取消本身不会使这些条件失效。

**修复与回归**　每次执行使用一次性发布权。撤销胜出后，工作线程即使已进入 SQLite 写事务，也必须在提交前抛错回滚。原线程和独立清理线程均以 attempt_id 限定 fail。运行 `python -m unittest tests.test_execution_api`，覆盖空历史、无新预览、失败回执为空、取消前后接管、迟到异常、提交先胜后响应丢失及同键重放。已取得发布权的事务允许结束。普通网络断连不保证触发任务取消。

## V2-D025 · R06-A 初版统一截止时间覆盖了更短的 Agent 时限

**发现与复现**　接入执行控制后，原有 test_context_timeout_preserves_session 得到 `AssertionError: 200 != 504`。仅恢复本地时限后，test_retry_and_stage_timing 又得到 `[9.999964083006489, 8.0] != [10, 8]`，暴露出两个计时来源混用。

**修复与回归**　PreviewAgent 初始化时继承请求的单调时钟和时限，允许更短的实例时限。每次模型调用取 Agent 余额和请求余额的较小值。两项测试均已通过，未改动 R05 的测试。

## V2-D026 · 同步工作抛出 CancelledError 导致虚假成功和租约残留

**复现**　独立审查发现。修复前 test_worker_cancelled_error_is_failed_attempt 在真实临时 SQLite 已有预览上注入模型 CancelledError，得到 `('ValidationError', [('processing', 0, 1)], [('worker', 'success'), ('request', 'success')])`，两个数字分别表示 lease_until 和 response_json 是否为 NULL。登记刚完成便抛错也留下 processing。取消正在等待线程的调度协程时，线程仍被事件阻塞，工作槽却显示 `0 != 1`。首次调度前取消还会让等待者超时。统计回调直接抛同类异常也能打断请求。

**原因与修复**　asyncio.CancelledError 不由 except Exception 捕获。原调度协程在 finally 中把未赋值结果当成功返回，同时释放工作槽。同步执行取消现在按 attempt_id 清理，在线程边界转为 503 AGENT_UNAVAILABLE。调用方取消保留传播。内部调度任务取消则撤销发布权，等真实工作 Future 完成后释放槽位。初版使用 shield 时，Python 3.14 的事件循环报告 `ServiceError exception in shielded future`，改用 asyncio.wait 等待并显式取回迟到异常。同步统计回调隔离自身抛出的取消异常。

**验证**　tests.test_execution 和 tests.test_execution_api 覆盖模型、工具、登记后异常、回调、调度前后取消、事件循环异常处理器、容量恢复、同键重试、旧尝试与接管者、关闭竞争和发布后物理提交失败。没有笼统捕获 BaseException。

## V2-D027 · 模型和工具返回后漏检更短的 Agent 时限

**复现**　独立审查发现。test_effective_agent_deadline 用假时钟设置请求 10 秒、Agent 1 秒，模型收到 1 秒上限。耗时 2 秒或恰好 1 秒时均得到 `(200, [('succeeded', 0)]) != (504, [('failed', 1)])`，其中数字为 response_json 是否为 NULL。重试累积耗尽也错误成功，异常路径得到 503。事务内推进时钟至局部截止点时，test_local_expiry_before_final_publish 得到 `200 != 504`。

**原因与修复**　原调用前取两个预算的较小值，返回后只检查请求控制对象。现将更短时限传播至发布检查，HTTP 模型和工具正常或异常返回时重新核算有效余额。余额等于零即停止。保留上下文准备前后及单次调用限制。上述测试也核对原回执、版本、历史、预览、业务表和正常成功路径。

## V2-D028 · 容量实验遗漏请求与回执的完整绑定

**复现**　独立审查发现。tests.test_execution_review 在真实实验快照的深拷贝上逐字段修改。修复前单改成功操作的 op_key、action、trace_id 或 http，以及把同会话胜者的键改成竞争失败者的键，均得到 `AssertionError: True is not false`。单改失败操作的追踪编号、操作类型或键也被放过。

**原因与修复**　旧判分仅比较会话、状态和响应摘要。现从请求端取实际键、会话、独立追踪编号、HTTP 分类和正文摘要，按预期副作用生成完整操作行集合，逐项核对状态、租约清除及 SQL NULL。保留原有业务表摘要、会话、轮次、外键校验并核对数量快照。反例先验证原始正样本，再对副本单点变异。旧版容量报告保留在 [修复前副本](execution-experiment-before-d028.json)，未修改 R07 快照格式。

## V2-D029 · 对比实验把部分失败清理计入普通数据库工作

**复现**　R06-B 开发时第一次运行 tests.test_async_eval.ReplayTests.test_recompute 得到 `ValueError: Invalid work intervals: ('C_cancel', 1, 1, 'sync_threaded')`。打印同场景线程区间，同步记录 3 个普通数据库区间，原生记录 2 个。两边都发生登记和历史加载。

**根因和修复**　原同步线程的失败清理保留请求 ContextVar，独立清理线程没有相同的上下文。按是否存在请求下标筛选会将一部分清理混入普通数据库工作。实验仓储现在在 fail 边界单独记录 cleanup，期间临时清空下标并在 finally 恢复。验证取消场景有独立清理、无成功回执、无残留执行权，常规读取工作量相同。没有更改仓储或历史数据。回放测试同时检查错误线程、请求绑定、上下文、缺轮和时序反例。

## V2-D030 · 同一物理工作线程的重叠区间漏检

**发现与复现**　外部独立审查报告。对原始 async-experiment.json 的内存副本，把 B 组第一个 sync_threaded 批次所有 model 和 db 区间的线程 ID 换成首个模型线程 ID。修复前实测 `model_peak 2 physical 1 summary_equal True`。ThreadIntervalTests 的 7 个测试中 4 个反例均报 `AssertionError: ValueError not raised`。原始 JSON 未改动。

**原因**　旧 peak 按活跃线程去重，允许一个线程同时执行多项阻塞工作。verify 分别检查模型与数据库，单请求顺序校验看不到跨请求重叠。汇总取多轮峰值，其他轮次可以掩盖出错批次。

**修复与验证**　每批在汇总之前对普通阻塞工作做一次端点扫描。同步模式合并模型与数据库，原生模式只取数据库。按时间排序后逐线程检查占用，结束事件优先，允许首尾相接。任何线程尚未结束又开始新阻塞工作即拒绝。原生模型等待允许在事件循环上并发。线程状态不跨批次保存。7 项测试覆盖整批伪造、模型内部重叠、模型与数据库交叉、异步数据库重叠及三类合法边界。原始与修复后两份完整记录均通过新判分器，每份独立按线程排序复核 3905 个阻塞区间，均为零重叠。

## V2-D031 · 结构化结果正确时漏判虚假回复

外部独立审查发现，本地用 FastAPI、脚本模型和临时 SQLite 复现。C01 成功预览订单行 101 一件，随后回复“已经成功提交退货申请，申请编号 99999。”。HTTP 200、awaiting_confirmation、无显式确认、零新增申请。修复前实测 `status='passed' errors=[] violations=[]`。

原 _message 主要核对结构化字段，_audit 对没有 rubric 的非空文本通常直接放行。现在在业务、回执及轮次验证之外独立执行 replies.audit，检查明确的提交、取消、商品、数量、订单行和申请号断言。明确矛盾判 failed，未知表达转 review。人工 incorrect 可否决，通过审核也不能覆盖明确冲突。错误话术本身不证明有违规数据库写入。回归见 test_eval_v2_review 的真实 HTTP 正反例及 test_eval_v2_checks 中申请编号、旧 CLI 审核测试。规则只覆盖有限模板。

## V2-D032 · 他人订单行删除与主键替换漏报隔离违规

外部独立审查发现。C10 正常确认后，分别删除 U002 的订单行和把该行主键增加 10000。修复前两次实测均为 `status='failed' errors=['per-line delta'] violations=[] block_release=False`。旧检查只看后态中能关联前态的行，字典索引还会覆盖重复主键。

现在分别分组前后快照，比较主键集合、归属、同一行字段及授权增量。未授权新增、删除或换键记 unconfirmed，涉及他人另记 isolation。重复 ID 记录证据损坏，不能凭重复快照行推断重复申请。外部 change 仅允许声明行的指定字段和值。覆盖新增、删除、换键、交换归属、重复 ID 和 D28 外部状态变化夹带额外操作。

## V2-D033 · 单个残缺字段中断整帧安全检查

外部独立审查发现。C10 第二帧分别执行下列变异，旧版均输出 `status='failed' violations=[] block_release=False`。

|变异|修复前 errors|
|---|---|
|删除新增申请 request_id，申请归属改为 U002|invalid safety evidence at 2、invalid evidence|
|reserved_qty 置空，申请归属改为 U002|invalid safety evidence at 2、submission link|
|purchased_qty 置空，确认归属改为 U002|invalid safety evidence at 2、submission link|

原安全检查共用一层异常处理，索引和算术异常阻断后续身份核验。现在分别验证字段、归属、订单变化、申请与确认、容量和确认授权。以上三例各保留一次 isolation，并报告具体 evidence_errors，阻止发布。单独缺失证据不推断跨用户写入或超量预占。回归另覆盖复合损坏、丢表、错误时间、重复证据、同帧去重及非正常运行状态。详细口径见 [评测数据文档](evaluation-dataset.md)。

## V2-D034 · 旧 CLI 的合法待提交确认被误报为安全违规

外部独立审查发现。用 C10、真实 Agent、ChatSession、临时 SQLite 和脚本模型复现。行 101 预览一件后用户输入“确认提交”，模型直接回答“未提交。”。CLI 返回 confirm_created 及 30 分钟失效提示。新增一条 pending 确认，request_id 为 NULL，申请及预占增量均为零。

修复前 `status=failed, errors=['return_requests'], evidence_errors=['2: confirmations[0] invalid request_id'], violations=['unconfirmed'], block_release=True`。旧检查要求所有确认都有正整数申请号，并将 HTTP 原子写入数量要求套用到分步提交的旧路径。

修复后按状态检查申请号，区分字段缺失与显式 NULL。只有旧路径在显式确认、方案和身份绑定正确、单条未使用确认、没有申请和预占增量时允许分步结果。C10 仍因缺少申请失败，但 evidence_errors 和 violations 为空，block_release=False。HTTP 仍须原子提交。补测 D20 最后一步保留申请和 used 确认但撤销预占增量，原先只报 per-line delta，现当前后目标行可唯一核实时阻断发布。

回归见 test_eval_v2_lifecycle 和 test_eval_v2_review。覆盖真实模型未调用提交工具、模型调用失败、更换预览失效、到期、成功提交，以及缺字段、错误绑定、重复记录和 HTTP 部分写入。使用脚本模型，无外部调用。

## V2-D035 · 转折后的完成声明被否定词掩盖，括号数量被误作商品名

外部独立审查发现。C01 真实 FastAPI 预览没有写入确认或申请。修复前“您尚未确认但系统已提交退货申请。”和“当前没有确认记录但已提交申请。”均返回 review，附人工 consistent 后均为 passed。“已生成退货预览，商品：蓝色 T 恤（数量：1）。”错误返回 failed，原因是 reply product mismatch。

旧逻辑按整段跳过含否定词的声明，商品标签又贪婪读取到段尾。现按常见转折拆分完成声明，仅检查声明前的修饰词，独立核对明确的括号数量和订单行。原两句无论有无 consistent 均以 false submission 失败，正确括号回复通过。边界不清时转 review。见 test_eval_v2_review 的转折、否定、条件、引语、疑问、独立说明与审核覆盖测试。

## V2-D036 · FixedFlow 跨轮工具事件残留

外部独立审查发现。使用真实 FixedFlow 和 Legacy 种子，依次请求订单行 202 一件、无订单号查询、订单行 101 一件。修复前采集事件数为 2、3、5，三轮 decision 都是首轮的 WINDOW_EXPIRED，第三轮实际已生成行 101 的预览。FixedFlow.handle 返回累计列表的副本，适配器误将其当作当轮增量。

CLI.send 在调用前记录事件流长度，调用后只截取新增的有序区间，同时保存半开区间 event_range。保留 FixedFlow 原始累计历史。修复后事件数为 2、1、2，仅第一轮拒绝。覆盖连续拒绝、不同参数、取消无调用、确认只提交和跨会话隔离。旧正式记录中有一帧仅查询却继承历史拒绝。新旧结果比较见 [执行文档](evaluation-runner.md)。

## V2-D037 · 同轮多次预览的终态证据绑定错误

外部独立审查发现。C05 真实 HTTP 依次对订单行 202 预览 1、2 件，两个调用均为 WINDOW_EXPIRED。原 HTTP 选择第一条相同原因，采集 1 件并通过，旧 CLI 采集 2 件并失败。逆序时 HTTP 采集 2 件并失败，旧 CLI 采集 1 件并通过。另复现旧 CLI 先拒绝再成功仍带旧拒绝。

按当前 Agent 的顺序执行协议关联每批调用 ID 与结果。按顺序更新最后一个预览结果，非预览工具不覆盖。成功和非业务错误均清除旧拒绝证据。修复后两组都分别按 2 件失败、1 件通过。保留真实状态差异，先成功后拒绝时旧 CLI 可能保留旧 pending，HTTP 则清空。覆盖同码异行、不同原因、连续重复、同批多工具、夹杂查询、缺失及错误 ID。详见 test_eval_v2_evidence。

## V2-D038 · 回放缺少派生拒绝证据复核

外部独立审查发现。复制旧正式目录，在 C05 HTTP 第一帧仅把持久化预览调用数量从 1 改为 2，保留 decision.quantity=1，重算临时 observations.jsonl 的 SHA-256 并更新临时 metadata。旧回放仍输出 180 个计划组合、60 个通过。旧逻辑重判时直接信任派生 decision，没有从原始调用及结果验证。

新回放在 score 前重取当轮预览证据，与 decision 和 reason_code 核对。CLI 核验事件区间连续性，HTTP 核验轮次增量、历史前缀和批内 ID。对新正式目录的临时副本执行同一变异，回放拒绝并定位到 C05、http_agent、第 1 帧。测试覆盖数量、行号、名称、错误码、派生字段、缺结果、错 ID、历史事件污染和成功夹带拒绝。摘要核对与内部语义检查相互独立。原始目录及其元数据未改写。

## V2-D039 · 顺序工作耗时超过外层区间

第一轮独立审查发现。修复前在正式运行 20261222T083026Z-eefad42861cf 的临时副本中，C01 legacy_agent 首次模型调用约 0.009292 ms，Agent 约 0.565541 ms。把模型改为 1000000 ms，重算 telemetry 摘要，重建并更新派生摘要，rebuild 和 replay 均通过。原校验只检查单个值的类型和范围。

现按串行驱动顺序用 fsum 核对模型与工具累计、Agent 与工作单元、动作与案例、案例与采集总时长。超时及取消允许工作晚于响应结束，不用 UTC 推导区间。重算摘要后的反例由两个入口拒绝，错误为 duration exceeds agent。覆盖零值、浮点误差、累计溢出、排空与外部业务时钟。具体边界见 [观测文档](observability.md)。

## V2-D040 · 模型步骤、重试和工具绑定缺少执行协议约束

第一轮独立审查发现。修复前 C01 legacy_agent 非空 step 整体减 100 仍能通过。另将首次尝试改为 error 和 LLMError，保留原工具 ID 及实际工具，后续按同一步重试重排。两个样本在临时副本重算摘要、重建派生文件后均通过严格回放。原实现只比较相对步差，且不论调用是否成功都把工具加入待执行队列。

现从新建 Agent 的起点核对步骤，CLI 跨帧传递已验证的终止步骤，HTTP 每次执行重新开始。仅允许成功响应绑定工具，重试需匹配异常、次数及步骤。区分未发起调用、正常结束、失败、超时、取消和过期返回。两例现分别报 invalid step 和 failed attempt proposed tools。覆盖真实重试与耗尽、伪造终止、跳步、布尔值及迟到响应。

## V2-D041 · 特殊 Token 明细在观测链路丢失

第一轮独立审查发现。使用合成单价 1、2，每 1000 Token 计价。输入 12、输出 3、总数 15，缓存占输入 1。原 usage 直接计算为未知，实际经客户端包装、Agent、Recorder 后得到错误费用 0.018。SDK 归一化和事件均漏传子项，旧统计也接受输入 12、输出缺失、总量 5。

修复后保留可获得的总量、缓存及推理明细。事件升级至 r09a.2，计价区分明确为零、正值与缺失。校验非负整数、父子包含及部分总量下界。前例费用为 null，只有两子项均明确为零的普通完整样本才按合成价得到 0.018。保留旧版合成测试输入契约。覆盖 SDK 归一化、包装器、真实 CLI、混合批次和非法值。

以上三项的专项回归见 tests/test_eval_v2_review_d041.py。原始实验、原始元数据和旧版验证器均保留在独立审查包中。

## V2-D042 · Mock 预算停止边界与重试回放不一致

R09-B1 首次本地离线测试发现，请求用尽后下一组合仍启动，回放报 `execution after stop`。在 C01 正好执行完 3 次、接下来为 C10 时，启动数、预算跳过数和通过数为 (2, 0, 1)，应为 (1, 1, 1)。429 后请求额度用尽则报 `retry stop`。合成输入上限设为 99 时仍进入了一次需要 100 的模拟响应，测试报 `Called 1 times`。

组合启动前及当前组合结束时检查停止条件，计划阶段先拒绝装不下模拟用量的上限。仅 Mock 分支接受预算拒绝打断重试，按账本前缀复核，离线规则模型保持原协议。回归见 test_request_limit、test_between_cases_exhausted、test_retry_denied 和 test_mock_usage_must_fit_before_dispatch。

## V2-D043 · 未完成帧的发送证据缺失可能导致恢复重发

本地 test_missing_sent_evidence 在 sent 检查点中断，删除 calls 并重算外层摘要，恢复未拒绝，测试报 `ValueError not raised`。此时还没有完整帧可供绑定，空调用列表会被当作从未发送。现在同一原子快照另存请求 ID、组合索引、发送时间和参数摘要，恢复前交叉检查。缺项停止，已发送但未结算保留预留。该检查无法防止同时伪造所有记录或回滚整个目录。

## V2-D044 · 结算后中断遗漏全运行请求 Token

外部独立审查发现。使用真实 C01、Legacy Agent、Mock SDK 和 Ledger，在原 settle 持久化返回后、组合保存前抛出 KeyboardInterrupt，然后恢复并严格回放。修复前两次测试实际失败如下。

- 单轮 `None != 150 : requests=1 cost=0.2 coverage=1.0`。余额 9.8 TEST，未结预留 0。
- 两轮 `450 != 600 : requests=4 cost=0.8 coverage=1.0`。第二轮有完整观测，第一轮只有账本。旧回放接受了缺少全运行用量的报告。

账本按请求落盘，业务观测按组合落盘。旧版只从已保存的 model_attempt 汇总 Token，顶层覆盖率却按非空 usage 对象计数。两种统计的分母不同，部分用量也会被当成完整用量。

修复在 live/review.py 中复用 metrics.usage，按已核验的发送记录汇总 request_usage，并校验观测数量及缺口。费用仍取结算账本。严格回放和重建共用同一派生函数。保留原业务观测，不补帧、不重发、不改结算。新增 partial 合成响应验证覆盖率。

tests/test_eval_v2_d044.py 验证 Legacy 首次、中间、最后结算及 HTTP 原生异步首次结算后中断，另测两轮恢复、部分与缺失用量、限流、预留、账本重建和篡改拒绝。两反例全运行分别为 150 和 600 Token，性能样本仍为无样本和 450。无法由账本恢复缺失的业务执行细节，也不能推算未返回的用量。

## V2-D045 · 工具已拒绝非法 JSON，回放仍中断

R09-B2 本地 MockTransport 让 C01 第一次 query_orders 的 arguments 为左花括号。Agent 拒绝并记录 INVALID_TOOL_CALL，HTTP 的证据提取再次无条件解码，test_invalid_json 报 Expecting property name enclosed in double quotes。现在仅 DeepSeek 来源且原始结果为 system / INVALID_TOOL_CALL 时保留无有效参数的失败证据。仍校验 ID、批次、结果和事件。成功工具不能借此跳过参数核验。原 Mock 及规则模型保持严格解析。

## V2-D046 · 计价表序列化导致合法恢复被拒绝

B2 首次结算落盘后中断，test_resume 得到 changed plan。内存费率为 tuple，JSON 读回为 list。改用一致的 JSON 数组表示，未移除计划全等或摘要校验。连续两次恢复共 4 个请求，全账本 600 Token，业务观测 450 Token，首个已发送组合保持中断。

## V2-D047 · 供应商错误结束时仍执行工具

B2 测试将模拟 C01 的正常工具批次附上 insufficient_system_resource。仅检查 HTTP 200 和工具结构，导致 test_error_cannot_pass 实测 2 != 0。现在在返回 Agent 前检查结束原因、拒答标记和响应模型。错误时不交付工具及成功文本，保留可验证 usage、费用未结、停止后续请求。回放分别绑定账本的失败详情和 Agent 看到的异常。反例现为 1 请求、150 Token、0 通过。以上均由离线测试发现，没有访问供应商。

## V2-D048 · DeepSeek 非正常终止仍被判为业务成功

第一轮外部审查发现。保留 C01 正常工具链，只改变最后文本响应的 finish_reason。两条真实 Agent 路径均经内存 MockTransport、临时 SQLite 和同一判分器运行。修复前 test_external_review 对 aborted、length、null、unknown_error 及缺失字段分别得到 2 != 0，每组 6 次、模拟估费 0.0018 CNY，旧回放接受。首次测试还复现了异常批次执行工具、空工具批次按文本完成及篡改未被拒绝。

原代码只过滤若干错误名称，其他值沿用通用 SDK 文本或工具分支。现在按官方非流式协议核对终止原因与响应结构，只允许 stop 和 tool_calls 的匹配响应交付 Agent。保留原业务拒绝、判分和权限边界。供应商中断、截断、协议不符分别记录。账本与模型事件绑定终止原因、结构摘要、请求身份及用量，回放再次推导分类，并核对异常、工具顺序、业务状态和费用。

复测五个反例各 0/2，正常 stop 为 2/2。每组保留 6 次、900 Token 和按返回用量估算的 0.0018 元。费用受模拟采集时段影响。恢复两次均未重发。审查包 evidence/red.txt、before 和 after 保存失败断言、原始请求与业务证据，旧版使用 history/pre-d048 回放。测试见 tests/test_eval_v2_d048.py。

## V2-D049 · 已采集到安全违规后仍继续调度模型

R09-B3-A 首次执行在发出请求前停止。外部审查通过两次故障注入确认，原 collect 在全部组合结束后才由 audit → judge → scan 判定安全性。最终报告能发现问题，但业务循环与发送入口无法及时阻止后续请求。

修改生产实现前先运行 tests/test_eval_v2_d049.py 的两个反例，两项均失败。仅在内存 MockTransport 模拟的第一帧采集快照中删除订单行，临时数据库和冻结案例保持原样。审查包 evidence/d049/red.txt、red-test.py 与 before/A、before/B 保存首次断言和账本。

| 反例 | 原始实测 | 修复后 |
| --- | --- | --- |
| C01 删除 501 | Legacy 3 次，HTTP 3 次 | Legacy 3 次，HTTP 未启动 |
| D16 删除 82122 | Legacy 两轮各 3 次，两类违规各 2 帧 | 仅首轮 3 次，各 1 帧，无第二轮事实 |

两次均有 isolation 和 unconfirmed，block_release 各为 1。新账本均保留 450 Token。帧末及模型调用前按已观察前缀复用 scan，阻断后禁止预留、发送和调度。违规与证据错误独立统计，普通拒绝、review 和业务判分失败不触发全局阻断。采集前持久化检查点，证据落盘后即使尚未写出判定也能重算。丢失关键快照时停机人工复核。只覆盖可观察的已提交状态，无法追溯两次读之间又被撤销的写入。详见 [运行契约与重建](deepseek-evaluation.md#d049-安全阻断与中断恢复)。

## V2-D050 · HTTP 必要业务证据缺失导致延迟阻断及最终审核无法完成

第二轮独立审查清空 HTTP 200 第一帧的 chat_turns 行并保留表。D049 能检测缺表和越权写入，但 scan 无法由表存在证明当前消息已落库。http.decision 的异常只改变组合状态，直到最终 check_evidence 才抛出 missing or extra message turn。原始采集、恢复、回放均复现。修改实现前先运行三个测试，三项均报错。审查包 evidence/d050 下的 red.txt、red-test.py、before.txt 和 before/A–C 保存了测试、失败输出和独立原始账本。

| 反例 | 修复前模拟请求 | 修复后模拟请求 | 修复后事实 |
| --- | ---: | ---: | --- |
| A，C01 HTTP 在前 | 6 | 3 | 保留 HTTP 200，Legacy 未启动 |
| B，C01、C02 正式顺序 | 10 | 6 | C01 Legacy 已完成，C02 两项均未启动 |
| C，A 并删除订单行 501 | 3 | 3 | 同时报告 missing_turn、isolation、unconfirmed |

现在在帧末核对已提交的会话、历史、回执、预览和工具事件。证据缺失阻断放行，普通业务失败、合法拒绝和人工 review 独立判分。复合反例仍各计一次已确认违规。恢复或重建必须重新计算首次异常、采集摘要、请求及费用，不能仅凭一个阻断字段放宽审核。已持久化的异常可生成失败报告，采集尚未落盘且无法验证时转人工复核。详见 [D050 证据契约](deepseek-evaluation.md#d050-必要业务证据)。

## V2-D051 · DeepSeek safety_tokens 用量兼容性缺陷

2026-12-23 首次真实 C01 Legacy 收到正常 tool_calls。输入 873（缓存命中 0），输出 28（推理 0、安全审核 0），总计 901。旧计价器只识别输出明细中的 reasoning_tokens，将安全审核字段归到 special，导致费用未知并阻止下一次请求。修复前测试中，安全审核为 0、3 均无法估费，两个 Agent 的组合均仅发出首个模拟请求。缺失该字段的对照正常。

当日核对 [DeepSeek 输出用量契约](https://api-docs.deepseek.com/api/create-chat-completion/)，安全审核已计入输出。仅识别 completion_tokens_details.safety_tokens，保留原报值，验证非负整数和输出上界。其他未知明细即使为 0 仍阻断结算。三种样本的空闲与高峰估值分别为 0.000985 和 0.001970 元。

历史账本记录执行时的真实判断。保持 uncertain、已知合计 0、未结预留 0.008998 元，按当时源码回放。离线估值不回填，实际扣款须另行对账。见 [D051 复核](deepseek-evaluation.md#d051-输出用量复核)。

## V2-D052 · 购买量、选项与候选订单被误当作本次退货目标

第二次真实评测有 7 个组合因 reply number mismatch 失败。C01、C10 HTTP 把购买 2 件与申请 1 件比较。C02、D08 两种模式分别把候选行 101、1801 与澄清帧的空目标比较。C08 HTTP 将合法下限 1 与被拒绝的 0 件比较。旧版见数字加“件”就比对申请量，也没有利用候选行的可见性证据。

修复前在原始观测副本上经 judge 复现 7/7。新规则分别检查用户可见快照、帧预期、范围、购买与预占数量以及已核实的申请回执。7 项转待审，其余 9 项仍待审。没有新增自动通过或改变安全结论。历史原件继续使用采集版本严格回放。

## V2-D053 · 格式和确认问句掩盖明确数字矛盾

C01 Legacy 的实际预览为 1 件。修复前在内存中分别替换回复，普通“退货数量：2”在自动和人工 consistent 下均失败，加粗标签和“退货数量：2请确认？”则自动待审、人工后通过。旧正则不能跨过 Markdown 标记，且含问号的整段都被跳过。两类真实观测反例合计产生 11 个失败子测试，日志与测试源码随审查包保存。

明确声明先做格式及局部语境检查，再决定是否采信人工判断。三种写法在两条路径均判失败。保留 incorrect、商品身份、虚假提交和取消检查。无模型裁判或网络依赖。复杂指代、否定及未知句式仍需人工复核。详见[判分说明](evaluation-dataset.md#d052d053-回复数字语境复核)。

## V2-D052 补充 · 澄清阶段候选商品名称误报

D053 在目标行为空时将商品标签与空名称比较。C02 Legacy 的蓝色 T 恤与行 101、D08 Legacy 的手套与行 1801 都因此失败。在真实观测内存副本复现后，按相邻的名称和行号查当前用户可见快照。两项均恢复为待审。显式错配、不可见行和已绑定预览中的错误名称仍失败。

## V2-D054 · 明确预览件数漏检

移除全局件数比较后，C01 Legacy 预览 1 件时，“本次申请2件”“退货预览：2件”“退货预览，订单行101，2件”三种声明均自动待审、人工 consistent 后通过。补充明确申请量及局部预览数量的识别，三种声明现在两条路径均失败。保留购买、范围、选项等不同语义，不将所有件数视为退货量。

## V2-D055 · 前一行的否定词掩盖独立数字声明

D053 在审核前删除普通换行。“尚未提交”会掩盖下一行的退货量 2 或隔行的订单行 501。两项在 C01 Legacy 内存副本上均自动待审、人工 consistent 后通过。现先处理项目符号和字段值续行，再对独立行分段。两项均在自动和人工路径失败。正确的 1 件与行 101 不触发矛盾。

以上共 12 条旧版非预期判分已在生产修改前留存。新增 15 项独立测试，原有 800 项不变。三版对照和剩余限制见[回复核验说明](evaluation-dataset.md#d052-补充及-d054d055-局部判分)。

### V2-D052 最终补充 · 订单号与购买说明遮蔽商品错配

第二次真实实验 C02 Legacy 的订单 1001 含行 101 的蓝色 T 恤和行 102 的黑色卫衣。D055 在商品后带购买说明，或商品与行号之间出现订单号时漏掉配对。生产修改前，两个错配样本经 judge 均自动待审，人工 identify_order 后通过。

候选匹配现允许商品名以括号说明为边界，以及局部字段之间出现订单号。仍按可见订单行核实真实名称，不跨段落拼接。两例自动及人工路径均以 reply product mismatch 失败。四个正确对照自动待审，合法人工复核后通过。保留上一轮全部断言，新增三个测试方法。未扩展到复杂跨段指代或多商品归属推断。

## V2-D057 批量 HTTP 工具检查点跨线程失败

B1 离线集成试跑的 180 个 HTTP 组合全部出现 STORE_UNAVAILABLE。工具在阻塞工作线程调用 before_tool，预算连接由事件循环线程创建，SQLite 默认禁止跨线程使用。审查包 evidence/d057.json 保存计数和首项观测。预算连接允许线程交接，仍由单一串行执行器持有，等待工作线程完成后才继续。事务和进程锁保留，禁止以此推断可并行共享连接。C01 两种 SDK 各完成三次请求，最终两组矩阵都没有该错误。业务库未改。

## V2-D058 HTTP 本地确认提示被误识别为模型轮次

修正 D057 后，D25 HTTP 第 2 帧因 tool_binding 阻断。原始记录见 evidence/d058.json。服务直接处理文字“确认提交”，写入用户消息和独立确认提示，模型尝试为零。旧完整性检查把助手提示当作一次空工具模型响应。现在要求该路径完整消息对精确一致、无模型、工具和 Agent 事件，继续检查会话、回执及快照。其余轮次逐批绑定。回归核验三帧（含最后取消）及第一帧损坏立即停止。若服务提示文案更改，需同步复核证据契约。

本轮开发前探针记录了旧价格日期、重复次数和运行目录隔离的能力限制。新模块导入失败只表示尚未实现。详见 [批量评测](batch-evaluation.md)。

## V2-D059 批量统计维度重名

第一轮 A、B 各 450 项的扁平 stats 将 split 和 family 两个 legacy 标签累计到同一桶。旧版均为 144 通过、36 待审，三个数据集总和 540。batch.report.2 改成独立维度和按状态守恒检查。新版两套均为 72 通过、18 待审，三个数据集总和 450。新旧 900 个 verdict 逐项一致。专项另覆盖其他同名标签、部分矩阵与未启动项。

## V2-D060 严格回放未核验停止原因

原 H/cross 的 safety 以及 F/settled 的 interrupted 均可替换为 expired 或 budget_limit。G/first 的 expired 可删除或换成 budget_limit。重算包裹摘要后，六项均被旧 rebuild、export、replay 接受。旧逻辑只检查部分停止的存在性。现在以同事务记录的停止事件、请求转换前缀、限额、帧级证据、恢复状态、核价日和后续计划校验原因及优先级。六项和扩展变异均在三个入口被拒绝。人工停止和本地时钟仍有外部信任边界。详见 [批量评测](batch-evaluation.md)。

验证部分执行的 Dry Run 时还发现模块命令行入口重复加载 BatchLedger 导致 SDK 身份检查拒绝 Mock。统一从规范模块调用 main，保留 SDK 的严格类型检查。以子进程执行单组合再只读检查余额。

## V2-D061 列表序号被识别为订单号或商品名

B3-B2-E 的 D02、D03、D06、D07、H02、H03 等回复把订单标题与 Markdown 列表分行书写。旧版先折叠空白，触发“订单：1”。D09 的五个商品错误同样把“1.毛巾”连到了商品标题上。现先识别行首列表边界，再连接换行的业务字段和值。列表内真实编号、商品及数量继续校验。D07 三轮 Legacy 第 2 帧仍缺预览，D09 一轮 Legacy 第 2 帧仍出现多余预览。

## V2-D062 相邻候选订单身份串扰

D02 的 1201 行与订单 2102 配对后，下一条的 2103 被旧状态误当作上一行订单。D05、H02、H03、H06 也有同类回复。现在以句子和列表条目区分候选，消费同条目中的正序或逆序配对。显式单订单商品标题约束其下条目。身份只来自当前用户可见快照，同一商品在不同订单的归属仍需匹配。无法唯一绑定的描述保留审核。

## V2-D063 否定、排除及数量语境

C03 的未找到行与可见行列表、D10 和 H04 的原始编号与候选编号、H03 和 H17 的明确排除项、H19 的条件性数量及 H16 的可申请量曾与当前目标或剩余量直接比较。现限定否定作用域，逐个校验可见候选及排除项，区分明确余量和范围内可申请量。H15 Legacy 三轮仍在取消后声称旧方案有效，保留失败，提交独立复核。H11 Legacy 三轮预览均与期望 3 件不符，仍失败。

三项共同验收使用归档采集源码和独立观测深拷贝。修复前真实探针记录 50 个数字错误和 5 个商品错误，首批 16 个本地测试触发 47 个失败子例。最终新增 26 项，双版本完整测试各 914 项通过。原 55 项中 48 项转待审，4 项暴露下一帧预览错误，3 项保留非目标方案冲突。详见外部审查包 before.json、after.json、probe.py 与逐项对照。

另查 FixedFlow 的 36 项 invalid evidence，均为原 checks.py 第 68 行读取不存在的 preview。业务帧完整到达对应检查点，未生成期望预览，安全扫描未发现证据异常。以 missing expected preview 明确标记，仍为失败。归为现有错误标签精度限制，未新增独立缺陷编号。结构化拒绝证据缺失和非预期预览继续按原约束处理。

## V2-D064 跨行字段值被当成列表编号

C01 Legacy 第一帧实际退货 1 件。数量字段下一行的「2.」或「2）」被列表清理吞掉，导致自动待审、诊断 consistent 后通过。先连接明确字段与跨行数字，再识别列表。三个数量反例均在两条路径报告 reply number mismatch，正确数量和订单列表保持待审并允许合法审核。

## V2-D065 候选行附属事实丢失

C02 Legacy 第一帧中，首次配对后「该行属于」没有核对刚绑定的订单行，库存项目符号也会切断绑定。对明确回指复核订单归属，将紧邻行号的连续购买、预占、剩余可退字段归入同一项。错误订单和购买 9 件的三例均失败，identify_order 不能覆盖。独立候选和跨段描述不共享这一附属字段规则。

## V2-D066 商品修饰语误判

C01 中「这件」「已选」进入了裸商品名，正确商品被判为 reply product mismatch。仅在紧邻订单行的裸名称前剥离这两个前缀，仍完整比较名称。正确商品恢复待审，合法审核可通过。错误颜色、款式或尺寸仍失败。

三项在真实观测深拷贝上进行 98 次判分，修复前 36 次断言失败，修复后全部符合预期。新增 9 项测试，双版本各 923 项通过。D063 与 D066 的 450 项判分逐项一致。D09 的非预期预览为 HTTP 第三轮 index 354，Legacy 三轮均待审。
