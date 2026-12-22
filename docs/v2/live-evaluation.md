# R09-B1 · 模型评测适配与预算保护

## 边界与调用路径

|来源|执行入口|数据与授权|
|---|---|---|
|offline_rules_v1|原 eval.v2.runner|R09-A 原契约，模型名固定，用量缺失|
|mock|eval.v2.live.runner|b1.mock.1，确认当前计划摘要后，SDK 仅连接内存 httpx.MockTransport|
|真实供应商|本阶段禁止|没有线上开关、地址、真实报价或凭证解析器，也拒绝将历史记录改成该来源|

每个 case_id、mode、repetition 组合重新创建合成 SQLite 与会话。FixedFlow 不构造 SDK，不预留费用。Legacy 使用同步 OpenAI、Agent、ChatSession 和原四工具，显式确认后仍需模型调用提交工具。HTTP 使用 AsyncOpenAI、原 FastAPI 生命周期、ASGITransport 和 native_async。保留三工具白名单、独立确认和取消、原有期限、执行权及上下文裁剪。没有给模型增加提交权限。

两条路径都从 R08 execute 注入客户端。测试响应由 decide 根据 SDK 序列化后的消息和工具生成，模型不接收案例预期。复用原响应归一化、R09-A Recorder、R08 业务与安全判分、工具证据及延迟统计。模型、参数、种子和用户输入相同。原提示词、上下文、工具定义及调用次数可不同，params 记录请求体、首条消息和工具摘要。没有对封存失败案例做优化。

## 配置和授权

示例为 eval/v2/live/example.json。严格拒绝额外字段、错误类型、非有限数、重复或未知案例。修改配置请另存 JSON。

|字段|约束|
|---|---|
|provider、model、base_url、api_key_env|fictional，mock-v1 或 mock-v2，固定 https://provider.invalid/v1 和 FICTIONAL_MOCK_KEY 占位名。无凭证值|
|temperature、request_timeout|0 至 2，超时大于 0 且不超过 60 秒，取 Agent 剩余单次预算与配置较小者|
|max_input_tokens、max_output_tokens|输入最多 1000000，缺失上界用 null。输出 1 至 65536，通过 max_tokens 传入 SDK。合成用量必须能放入上限|
|provider_max_retries、agent_max_retries|前者只能为 0，后者 0 至 2。每次重试独立预留|
|evaluation_modes、case_ids、repetitions|冻结集合及三种入口的有序子集，重复 1 至 10 次。能力外保留 unsupported|
|max_requests、max_cost、currency|1 至 10000，正十进制字符串，TEST|
|pricing_source、pricing_version、pricing_verified_at|mock-contract、synthetic-v1、2026-12-22。日期仅标识固定样本，不证明真实价格时效|
|input_price、output_price、unit_tokens|正十进制字符串，最多 8 位小数，单位限 1、1000 或 1000000|
|cache_read_price、cache_write_price、reasoning|可声明非负价格或 null，推理 included 或 unknown。仅无单列缓存价且推理含于输出时有此模拟上界|

默认 Dry Run 仅读取配置、案例和本地源码，不构造 SDK。摘要绑定完整配置、脚本、执行顺序、冻结数据及源码 SHA-256。未批准、变更计划或未知上界均拒绝执行。摘要是防误操作校验，没有签名，也不能用于线上授权。实验入口仅自动批准代码内的固定模拟样本。

## 计价、停止与恢复

Dry Run 按每个 Agent 用户动作 3 次满额请求估算，不能用于准入。Mock 对整个实际序列化请求设每合成输入单位 256 字节的封套限制，含系统消息、历史、工具定义、结果和参数。合成输入固定 100 或 200，输出 50。该服务仅承诺合成费用不高于输入和输出上限按普通价之和，包含所有特殊项。此约定不能用于推算真实分词或价格。

Decimal 预留 = (输入上限 × 输入价 + 输出上限 × 输出价) / 单位。请求数上限乘以预留给出未考虑总预算的上界，可实际预留的总金额还受 max_cost 约束。可用金额 = 预算 − 已知费用 − 未结预留。先检查组合和模型尝试，再写 reserved，传输边界复核请求包、次数、费用、未结项，持久化 sent 后才进入模拟服务。sent 表示已跨过不可安全重试点，异常退出恰好在发送前时也保守计数。

usage 来自模拟 SDK 响应。cached_tokens、reasoning_tokens 为子项，不重复累计。特殊项不明或非零时保持完整费用未知。供应商账单 bill 始终 null。只有合成契约明确规定 429 未收费时才结算为零并允许 Agent 重试。超时、断连、取消、500、缺用量和无法计价均保留预留，停止后续调用。已知费用为零不代表总费用为零。

单机串行，目录 flock 排他。raw.json 包含计划、运行标识、Git 来源、组合、请求账本、发送索引、观测和数据库快照。同目录临时文件 fsync 后原子替换并同步目录。写入失败停止。相同请求 ID 的相同结算幂等，冲突拒绝。恢复前重算来源、校验原始摘要及内部绑定。仅未发送的预留可释放重做。已发送的中断组合不重跑，未结请求转 uncertain。完整保存的组合也不重跑。中断可能缺少最后一帧，保留已写账本，不能构造成功证据。锁限同一物理目录，复制、回滚或同时伪造全部证据不能靠本地摘要防御。每次按完整快照写入，适合小计划。

## 结果与回放

按序核对请求身份、参数、合成响应版本、异常、模型事件、工具协议、时间包含关系、Token 数学关系和费用守恒。R09-A 的 offline_rules_v1 校验仍默认启用，只有来源验证后的 Mock 使用扩展约束。请求 ID 绑定在模型事件上。脚本只在采集时运行，回放不初始化模型、不访问业务数据库，使用合成契约核对用量与结果类别。相同源码可在无 Git 环境重建。摘要验证一致性，不能证明供应商真实收到请求。

summary.json 区分执行状态与业务 verdict。completed 表示采集结束，业务可失败或未完成。passed 的分母为全部支持组合，包括未启动项。budget_skipped 为预算阻止的未启动数，费用未知停止另计。usage_coverage 分母为全部已发送请求。performance 只从可取得的完整帧提取模型统计，中断时应以顶层账本为准。安全统计仅覆盖已采集证据。verdicts.jsonl 每个计划项一行，缺失判分为 null。report.md 为简报。异常只留分类，SDK 使用虚构凭证、禁用环境代理。请求头、凭证和供应商异常正文不作为证据保存。原始业务记录仅限本项目合成数据。

## 离线验收

测试先行首次运行报 `ModuleNotFoundError: No module named 'eval.v2.live'`。后续失败及修复见 V2-D042 和 V2-D043。原 641 项加 33 项专项测试。样本目录 eval/v2/results/mock-b1-20261222T145245Z 使用 C01 和 C10，均为 Mock。

|实验|尝试|已知 TEST|保留 TEST|结果|
|---|---:|---:|---:|---|
|三模式|14|2.8|0|6/6，FixedFlow 零请求|
|首次限流重试|9|1.6|0|2/2|
|请求用尽|1|0.2|0|停止|
|金额不足|1|0.2|0|余 0.2，下一次需 0.4|
|异步超时|1|0|0.4|费用未知|
|组合保存后中断恢复|8|1.6|0|2/2，检查点前缀不变|
|共同能力对照|14|2.8|0|Legacy 2/2 用 8 次，HTTP 2/2 用 6 次|
|固定预算|3|0.5|0.4|0.2 + 0.3 后超时，余 0.1，额外 0.2 预留拒绝|

另验证修改模型后旧授权拒绝，未创建运行目录。中断通过检查点异常注入模拟，不代表物理断电实验。以上数字无法推断真实模型效果、上线成本或网络性能。

## 复现

从项目根目录，使用安装现有 requirements-api.txt 的 Python。建议使用空环境，避免继承任何用户凭证。仅在新的空父目录下执行写操作。

```bash
P="$PWD/.venv/py312/bin/python"
T=$(mktemp -d)
offline() { env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME="$T" "$P" -B "$@"; }
offline -m unittest discover -s tests -t .
offline -m unittest tests.test_eval_v2_live.LiveTests.test_reference
offline -m eval.v2.live.runner --config eval/v2/live/example.json --dry-run
# 审核上一步输出后手动填写摘要
HASH='填写本次计划摘要'
offline -m eval.v2.live.runner --mock "$T/demo" --approve-mock "$HASH"
offline -m eval.v2.live.runner --status "$T/demo"
offline -m eval.v2.live.runner --resume "$T/demo" --approve-mock "$HASH"
offline -m eval.v2.live.runner --replay "$T/demo"
offline -m eval.v2.live.runner --replay "$T/demo" --output "$T/derived"
offline -m eval.v2.live.experiments --collect-mock "$T/suite"
offline -m eval.v2.live.experiments --verify eval/v2/results/mock-b1-20261222T145245Z
offline -m eval.v2.dataset
offline -m eval.context_eval | cmp - docs/v2/context-experiment.json
```

脚本参数 --script 需在计划、执行和恢复时一致。--status 仅检查原始账本，--replay 比较派生文件，--output 只向新目录重建。审查包另含 regression/check.sh，用当前项目根目录执行 `bash ../regression/check.sh "$P"`，按各自历史源码核对固定流程、R06-B、R08 与 R09-A。

## 后续试运行建议

真实执行需另行批准。先核对具体供应商、允许地址及重定向策略、模型版本、SDK、价格有效期、上下文容量、特殊计费上限和异常对账，再建立独立授权与凭证隔离。建议仅从少量公开共同能力案例、单次重复开始。价格、上界或授权不完整时保持禁止。B1 未实现该在线阶段。

## D044 · 请求和观测的统计边界

外部审查在结算完成、组合保存前注入中断。旧报告中单次请求有可靠的 100 输入和 50 输出，却只见性能样本总量 null。两轮运行中，第一轮中断、第二轮完成，旧回放显示 450，账本合计 600。失败断言及根因见缺陷台账。

|字段|统计范围|
|---|---|
|request_usage.calls|按唯一请求 ID 核验后，每条有 sent_at 的请求计一次，包括发送后中断。reserved 和 released 不计|
|complete_usage_calls、partial_usage_calls、missing_usage_calls|请求口径互斥。输入与输出均有为完整，主用量字段仅部分可得为部分，均不可得为缺失|
|request_usage.coverage、顶层 usage_coverage|完整请求数除以全部已发送数，没有请求时为 null|
|known_prompt_tokens、known_completion_tokens、known_total_tokens|分别合计可靠返回的各字段。字段完全不可得时为 null，不从费用反推|
|total_tokens、special_usage|全部请求输入和输出均完整时才给出总量。缓存、推理子项不重复计入，特殊用量分为存在、不存在、未知|
|known_cost、reserved_cost、total_cost|来自独立核算的结算与预留。完整 Token 不保证已结清，429 可有已知零费用且没有用量|
|observed_calls、unobserved_calls|已绑定完整组合观测的尝试，以及仅见于运行中或中断组合的已发送请求。两者之和必须等于 calls|
|performance.usage|仅覆盖已保存的业务观测，沿用 R09-A 口径，其中 missing 包含 partial。不可与账本用量相加|

原始账本结构及恢复语义不变。完整组合仍要求请求与模型事件逐个绑定。中断时保留 interrupted 和空观测，业务通过分母不变。HTTP 注入在子任务捕获结算后的 KeyboardInterrupt，向父任务发出取消并等待清理，避免中断整个事件循环。模拟故障不能证明物理断电耐久性。

修复前目录 mock-b1-20261222T130814Z 使用审查包 history/pre-d044 内的源码。新目录 mock-b1-20261222T145245Z 使用当前源码。摘要随源码变化，历史文件不迁移。专项测试 4 个方法含参数化子测试，原有 674 项保留。两轮样本全运行 400 输入、200 输出、600 总量，已知费用 0.8 TEST。已观测 3 次、缺少观测 1 次，业务通过 1/2。

在解压后的 return-agent-lab 目录运行以下命令。regression/check.sh 同时校验前后两个版本、故障记录、强制预算样本和独立重建。faults 目录按版本保存注入点快照、恢复后的账本和报告。脚本 inject.py 的参数须为新目录。

```bash
offline -m unittest tests.test_eval_v2_d044
bash ../regression/check.sh "$P"
env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME="$T" PYTHONPATH=. "$P" -B ../regression/inject.py "$T/fresh-faults"
```
