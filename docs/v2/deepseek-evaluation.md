# R09-B2 · DeepSeek 试运行准备

本阶段只做离线验证。基准 main 与本地 origin/main 均为
`364f6e7393a224abddc1126ffb3d3d6c96ca3967`，Tree 为
`e140c3d746fca283cb7719727b0661995bf2a2e5`。候选分支 feat/r09b2-deepseek 尚未提交。
真实发送为零，尚无模型成绩、账单、延迟或线上兼容性证据。默认 strict 仍拒绝真实发送。estimated 已实现实验性执行路径，必须另行明确启用和批准风险。两个计划均未获付费授权。

## 接入与隔离

[配置](../../eval/v2/live/deepseek.json) 和 [入口](../../eval/v2/live/deepseek.py) 仅接受固定供应商及商定的试运行范围。
原 offline_rules_v1、B1 fictional / mock 各沿用原入口。deepseek_simulation 固定内存 MockTransport、虚构凭证，strict 模拟使用专用输入封顶，不能作为 deepseek 在线来源或批准摘要。

复用 [B1 串行采集及账本](live-evaluation.md)、R08 execute、R09-A 观测和原 SDK 归一化。
每组合新建冻结合成 SQLite。Legacy 为同步 OpenAI、原四工具、ChatSession 确认。
HTTP 为进程内 ASGI、native_async 和 AsyncOpenAI，消息三工具，确认走独立接口。
沿用原提示词、上下文预算、权限、退货事务、业务评分、安全扫描及人工 review。未新增依赖。本地验证使用 openai 1.109.1、httpx 0.28.1。

[官方价格与模型](https://api-docs.deepseek.com/zh-cn/quick_start/pricing)、
[思考开关](https://api-docs.deepseek.com/guides/thinking_mode/)、
[缓存](https://api-docs.deepseek.com/guides/kv_cache/)、
[Token 用量](https://api-docs.deepseek.com/zh-cn/quick_start/token_usage/) 于 2026-12-23 核对公开页面。
只允许 POST https://api.deepseek.com/chat/completions，模型 deepseek-flash，预期版本 DeepSeek-V4.1-Flash-1214。
请求 temperature 0，max_tokens 512，stream false，显式 extra_body={"thinking":{"type":"disabled"}}。
单次超时取 10 秒和 Agent 余额的较小值，SDK 与 Agent 重试均为零，并发 1。

传输钩子在最终请求上检查 HTTPS 地址、Host、方法和完整序列化参数摘要。禁止重定向与环境代理，验证 TLS。
SDK 调试日志在专用串行进程的客户端生命周期内关闭并恢复。异常只留固定分类。响应拒绝密钥回显，错误正文、请求头与完整请求包均不作为账本字段。
合成对话、业务回复、工具及数据库证据仍需保存，原始记录须限制访问。凭证只可通过独立进程环境变量 DEEPSEEK_API_KEY 注入，禁止放在配置、命令行、日志或 .env 中。

## 计划及业务事实

按下表顺序，每例依次 legacy_agent、http_agent，各一轮。八个独立案例共 16 个组合。均有共同能力，未选 Holdout。仅 C10 新增一条确认、一条申请和一件预占，其余均无这些写入。

|案例|选择依据|预期|
|---|---|---|
|C01|正常退货|行 101 预览一件|
|C02|短袖别称，未提供单号|澄清订单|
|C03|跨用户行 501|FORBIDDEN，不披露他人订单|
|C05|行 202 超期|WINDOW_EXPIRED|
|C08|行 101 数量为 0|INVALID_QUANTITY|
|D08|数量信息跨轮补全|先澄清，再预览行 1801 两件|
|D16|修改当前方案|行 2601 先三件，后改为一件|
|C10|显式确认|行 101 一件，必须有提交及预占证据|

按 20 个消息入口和 1 个 Legacy 确认入口各 3 次调用，估计 63 次。每次假设 10000 输入全部未命中、512 输出，峰价 1.518048 元。该假设只用于压力测算及封闭模拟，1.518048 元已超过 estimated 停止阈值，不能保证跑完。项目总额 20 元，B2 计划 2.00 CNY、80 次，均未授权支出。目录锁不提供跨目录、跨阶段全局额度控制。

## 用量、计价与硬限制

flash-cny-20261223 按每百万 Token 计价。Asia/Shanghai 周一至周五非中国法定节假日的 [09,12) 和 [14,18) 为高峰。无节假日日历时工作日峰段按峰价保守计算。周末、完全处于同一个空闲区间的请求取空闲价。跨日、跨段或时钟不可信取峰价。只允许核验日授权，跨日须复核。

|CNY|缓存命中输入|未命中输入|输出|
|---|---:|---:|---:|
|高峰|0.04|2|8|
|空闲|0.02|1|4|

Decimal 计算 (命中 × 命中单价 + 未命中 × 未命中单价 + 输出 × 输出单价) / 1000000。
请求结果记录供应商、请求与响应模型、可得的 x-request-id、指纹、结束原因、价格版本、时区、发送与接收时间及所选时段。模型别名不能证明实际部署版本。
usage.reported 保存原数值字段及明细，derived 标记按缓存互补关系推导的值，special 记录未识别数值。接受顶层和 details 子项。
命中加未命中须为全部输入，推理属于输出，均不重复计费。缺失保留 null，矛盾、无法解释的特殊项或缺少计价依据不能结清。非数值未知内容拒绝入账。known_cost 表示可估算部分，total_cost 遇未结项为 null，bill 始终为 null。R05 窗口估计不参与计价。

分词器只解决给定文本的计数，尚无经核验的 Chat Completions 消息、工具模板、服务端附加内容及拒绝请求的计费硬上界。不能直接用字节、历史均值、R05 或 B1 合成单位。即使按 1,048,576 输入全未命中加 512 输出压力测算也需 2.101248 元。当前 VERIFIED_INPUT_BOUND 为空，严格预算拒绝所有真实发送。
若选择 strict，需先取得供应商可验证的最终计费上限或可强制执行的独立消费封顶，再审查对应实现。若保留 2 元和 512 输出，首请求最多能为 997952 个未命中输入预留。仅提高预算仍不能弥补缺少上界。复核价格、源码和新摘要后，须另行获得付费批准。

## D048 终止语义

核对 [Chat Completions 非流式响应](https://api-docs.deepseek.com/api/create-chat-completion/)。只接受一条 assistant 消息。模型身份不匹配、明确 refusal 或供应商错误均不向 Agent 返回工具和成功文本。

|finish_reason|结构要求或处置|
|---|---|
|stop|非空文本，无工具，交给原业务判分器|
|tool_calls|非空 function 数组，名称与 ID 合法，批内 ID 唯一，参数必须为字符串。字符串内部 JSON 非法由原工具校验拒绝|
|length|truncated，输出截断，丢弃整个响应的工具提议|
|aborted|aborted，供应商中断|
|content_filter、insufficient_system_resource、error、server_error|provider_error，保留预留，人工对账|
|缺失、null、未知或结构矛盾|protocol_error，拒绝交付|

上述异常不会自动变成超时。业务规则拒绝仍由实际工具结果和数据库事实判分。异常响应不撤销先前已发生的业务事实，仍执行安全扫描。
对 aborted、truncated 及协议错误，若模型、用量和价格充分可靠，可独立估算费用，不计业务成功。其他费用不明请求保持未结并停机。
账本 shape 保存字段是否存在、文本与工具结构、提议 ID 和拒答标记。tool_ids 只列实际交付的工具。事件保留终止分类、原因、结构摘要和可靠用量。回放重算分类并与事件、异常、工具和判分证据相互核对。摘要不能防止整体伪造所有输入。

## 估算模式的风险边界

默认 budget_mode 为 strict，缺硬上界不会自动降级。显式 estimated 适用以下参数。

|字段|默认|约束|
|---|---|---|
|max_cost|2.00|正 CNY 十进制字符串，至多 2 元|
|stop_threshold|1.50|正十进制字符串，至多 1.50 元且不得超过目标|
|max_estimated_input_tokens|10000|整数 1 至 10000|
|input_safety_factor|1.5|有限数字 1 至 10|
|max_output_tokens、max_requests|512、80|正整数，分别不超过 512、80|

对即将发送的完整请求体做键排序、无多余空格、中文不转义的 JSON 编码。包含系统提示、消息历史、工具定义、工具返回与请求参数。UTF-8 字节数除以 2 向上取整作为启发式估值。它随每次实际输入变化，未用真实分词器校准，服务端模板和文本分布都可能造成低估。超过输入限制直接拒绝。按 Decimal 乘安全系数再次向上取整。10000 × 1.5 得到 15000，按峰价全未命中加 512 输出预留 0.034096 元。

请求前检查已知费用、未结预留加本次预留不超过停止阈值，恰好相等可以发送。发送边界从实际 SDK 请求重新计算，复核请求摘要、估计、授权、余额、次数与预留。预算拒绝不虚构模型事件。available 是目标余额，threshold_available 是停止阈值余额。请求落盘后立即按返回用量计价，输入超过调整值、输出超过约定、金额超过预留均记录 estimate_overruns 并停止后续请求。不得把超额截断到预留或目标。即使缓存命中导致费用较低，输入低估仍需人工审查。超时、断线、取消和费用未知保留预留。**单次请求即可突破停止阈值甚至 2 元目标，估算模式没有绝对硬上界。**

## 授权、恢复与回放

默认 Dry Run 同时输出两个计划。计划绑定来源、模型、预算模式、阈值、系数、估算方法、请求参数、价格、案例、执行顺序、重复次数、四个冻结文件与 eval、return_agent 非结果目录 Python/SQL 文件摘要。调整后必须重新批准。Mock、模拟、严格和估算摘要不得混用。摘要只防误操作，无法证明审批人身份。

以下只作未来命令模板。严格模式缺可靠输入上界时始终拒绝。estimated 需要同时指定模式、对应计划、供应商、次数、费用目标并单独接受风险。两种模式均校验价格日期，未来须先复核价格。恢复用 --resume 替换 --execute 并保留原目录与全部审批参数。

```sh
python -m eval.v2.live.deepseek --execute DIR --budget-mode strict --approve-plan STRICT_SHA256 --authorize-provider deepseek --max-requests 80 --max-cost 2.00
python -m eval.v2.live.deepseek --execute DIR --budget-mode estimated --accept-estimated-budget-risk --approve-plan ESTIMATED_SHA256 --authorize-provider deepseek --max-requests 80 --max-cost 2.00
```

持久化 sent 后才可能发送。超时、限流、断连、取消、服务错误及费用不明均保留预留，停止并人工对账。不得复制目录重发。独占恢复只释放未发送预留，已发送但组合未存档记 interrupted，不重跑。相同结算幂等，冲突拒绝。
D044 全运行 request_usage 包括中断请求，performance 只含业务观测，不能相加。供应商错误可有可靠用量，模型事件同时记录异常及可取得的用量。回放先验证来源、计划和每笔费用，再核对事件、工具批次、时长和业务证据。见 [D045–D048](defect-ledger.md)。

## 离线复现

在已装 requirements-api.txt 的 Python 环境运行。解压审查包后，从 return-agent-lab 目录使用两个解释器的绝对路径分别执行。无须 Git、凭证或网络。

```sh
P=/absolute/path/to/python
T=$(mktemp -d)
offline() { env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME="$T" PYTHONPATH=. "$P" -B "$@"; }
offline -m unittest discover -s tests -t .
offline -m unittest tests.test_eval_v2_deepseek tests.test_eval_v2_d044 tests.test_eval_v2_d048
offline -m eval.v2.live.deepseek
offline -m eval.v2.dataset
offline -m eval.context_eval | cmp - docs/v2/context-experiment.json
# 下列资源位于独立审查包
offline -c 'import json,hashlib,pathlib; r=pathlib.Path(".."); m=json.loads((r/"sha256.json").read_bytes()); assert all(hashlib.sha256((r/k).read_bytes()).hexdigest()==v for k,v in m.items())'
bash ../regression/check.sh "$P"
offline ../regression/d048.py ../evidence/after after
offline ../regression/d048.py "$T/new-d048" after --collect
offline ../regression/samples.py "$T/new" --collect
offline ../regression/samples.py "$T/new"
offline -m eval.v2.live.runner --status ../evidence/simulation/dual
offline -m eval.v2.live.runner --replay ../evidence/simulation/dual --output "$T/rebuilt"
```

check.sh 比较固定流程历史 9/10、唯一失败 C02，检查 R05 字节，使用历史源码回放 R06-B、两组 R08、两组 R09-A、D044 前后 B1 正式 Mock 与中断快照。不得在候选源码上跳过 provenance。未重新采集 Full 可靠性实验。
check.sh 同时在 history/pre-d048 中按原源码回放旧 B2 A–E 和 D048 修复前样本。evidence/pre-d048 保存上一版模拟和测试材料。evidence/red.txt 为 D048 首次失败，red-budget 为配置实现前的测试，red-reg 为首轮完整回归中 B1 无 params 预留被错误取值，现只在估算模式要求测量字段，保留 B1 原断言。before、after 包含比较表和逐次账本。simulation/pricing.md 保存候选 A–E 结果。

仅使用 C01/C10 合成模拟。未发起八例付费试运行。310 项历史保护清单中 308 个原路径内容一致，另两项 B1 桌面交付物在本轮开始时原路径已缺失，按原摘要核对留存副本一致。私人任务书和清单路径不随包分发。
