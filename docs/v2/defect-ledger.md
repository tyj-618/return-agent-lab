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
