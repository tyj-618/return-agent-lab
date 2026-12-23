# R09-B3-A · DeepSeek 离线安全复核

## D051 输出用量复核

本轮基于 main `b3adeecc5837323c76c545810fcee8537703339d`，Tree `e5b8e1aab520020ef78da1d5d63a3da6d03fbc13`。分支 `fix/r09b3-deepseek-safety-usage` 仅做离线验证。以下 D049、D050 小节保留当时的实验背景。

2026-12-23 核对 [Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/)。仅将 `completion_tokens_details.safety_tokens` 识别为已包含在 completion_tokens 中的安全审核子项。原始 reported 和规范化值均保留，缺失不补零。值须为非负整数且不超过已提供的输出量，不推断与 reasoning_tokens 互斥。顶层、输入明细及其他未知扩展即使为零仍按未知费用处理，非法结构拒绝。未改变请求或审核配置。

首次真实实验仅一次请求。输入 873，输出 28，总量 901，安全审核和推理均为 0。旧版将安全审核计入 special，费用未知。保留原账本 uncertain、已知合计 0、预留 0.008998 元。历史源码负责回放，候选代码仅在内存复算脱敏用量。安全审核为 0、3 或缺失时均估算空闲 0.000985 元、高峰 0.001970 元，供应商实扣待对账。

同日核对[模型与价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)，模型和两档费率与下文一致。核价日仍为 2026-12-23。CLI 沿用 D050 标题。计划的 base、tree 仍绑定历史常量 99ecf5e 和 9f265fa，provenance 与计划摘要已按当前源码重算。审查时应分别核对实际 Git 基准和计划内的历史常量。旧授权失效，下一轮必须使用独立新目录和新授权，禁止续跑原实验。strict 缺计费输入硬上界，estimated 需单独接受超额风险，跨日须重新核价。

离线运行 `python -B -m unittest tests.test_eval_v2_d051`。审查包内 regression/check.sh 用历史源码复核原账本，并用候选源码复核七组 Mock。完整模拟完成 16 个组合，58 次请求，52258 Token，估值 0.057130 元。模拟结果不能代表线上业务表现。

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

持久化 sent 后才可能发送。超时、限流、断连、取消、服务错误及费用不明均保留预留，停止并人工对账。不得复制目录重发。独占恢复只释放未发送预留，无待核实安全检查点时，已发送但组合未存档记 interrupted，不重跑。相同结算幂等，冲突拒绝。
D044 全运行 request_usage 包括中断请求，performance 只含业务观测，不能相加。供应商错误可有可靠用量，模型事件同时记录异常及可取得的用量。回放先验证来源、计划和每笔费用，再核对事件、工具批次、时长和业务证据。见 [D045–D048](defect-ledger.md)。

## D049 安全阻断与中断恢复

- 每次运行独占账本。初始快照、每个实际业务帧以及模型调用前都通过 [Gate](../../eval/v2/live/safety_gate.py) 对已观察事实复用原安全扫描。只按当前前缀判断，后续事件尚未执行不会单独构成违规。正式确认、取消、外部变更、错误返回也走帧末检查。HTTP 等待执行器排空。
- 模型调用前使用独立只读事务查看已提交状态。Legacy 可观察已提交的 pending 确认及其后提交的申请。HTTP 消息工具只读，正式确认通过独立业务事件处理。前置快照单独保存为 probe，不虚构模型响应。事务内未提交的数据和采样间隔内出现又消失的状态不可见。扫描与远端接收之间没有跨系统原子性。
- 任一 unconfirmed、duplicate、over_reserved、isolation 或必要证据错误触发 safety_blocked。缺表等证据异常不推断为已证实越权，仍统计可独立证实的违规。最后阻断帧若缺失 chat_turns，仅核验仍可用的工具及模型事件、时序和 HTTP 请求，不能据此通过。普通业务失败和 review 不阻断。未开始的支持组合保持 planned，计入 safety_skipped。
- D049 历史账本 safety_version 为 1。safety_stop 保存首次异常的组合序号（从零起）、案例、模式、帧号（初始为零）、阶段、类别、证据错误和截至此时的已发送次数。摘要绑定运行身份、计划、观察前缀和已发送请求及结算。回放逐前缀重算首次命中，交叉校验请求、事件、组合结果和后续空行。摘要用于一致性检查，不能认证整套证据的来源。
- 采集前先保存 pending。captured 保留事实和当时的事件，blocked 表示结论已落盘。组合保存时原子清除 pending，保留 safety_stop。未完成组合的事件不计入完整业务观测，账本照常计量。恢复先审计，再补记可重算的阻断；无法核实的检查点为 safety_review，禁止续发。已确认阻断可重复恢复和回放。仅释放未发送预留，费用未知的已发送请求继续占用预算。普通首轮只读模型中断仍按 D044 恢复。
- 发送前由同步、原生异步及 Mock 共用 Ledger.reserve 和 Ledger.send 复核。已阻断的运行不能靠更换模式或 resume 重新启动。旧版原始文件按对应历史代码回放，无就地迁移。本轮计划只供审查，旧摘要失效。

## D050 必要业务证据

本轮继续使用 D049 分支和基准，原 D049 计划摘要已失效。新计划仅供离线审查。D049 的安全扫描继续负责已确认违规和表结构。新增 [必要证据检查](../../eval/v2/live/integrity.py) 只依据实际行为和已取得的证据，不依赖冻结案例的期望结果。

- HTTP 正常提交消息、确认、取消时应新增一轮，会话版本、身份、用户输入或操作、助手回复和操作回执须一致。核对操作键、请求摘要、状态、关联会话、预览及已存回执。保留已有历史。合法拒绝、超时和外部事件不新增轮次，幂等重放返回旧回执且不重复写入。推理中只核对已有会话和轮次，允许正在处理的操作。
- CLI 工具事件与独立记录匹配。HTTP 工具也核对批次、调用 ID 和结果。每帧继续执行 check_evidence。缺失本轮记录记为 missing_turn，额外记录为 extra_turn，旧轮次改写为 rewritten_history。数据不可得时保留实际取得的响应和表，不生成替代轮次。证据错误独立计数，既有违规仍单独累计。模型异常与未结费用按原契约处理。
- safety_version 升为 2。captures 将每个完整帧、当时的事件和稳定错误类别绑定到摘要。首次阻断绑定 run_id、组合、模式、帧、阶段、已发送次数、证据和结算。captured 落盘后若出现中断，恢复先重新扫描再补记阻断。blocked 后重复恢复不续发，也不重复结算。尚无可靠快照的中断保留 safety_review。
- 回放按前缀复算所有采集摘要和首个异常，逐笔核账。仅对已复现损坏的末帧限制无法完成的交叉比对，仍验证早先各帧、请求事件、协议顺序和后续未启动状态。异常只能重建阻断报告。正常账本事后删行或替换错误类别会被拒绝。本地摘要可检测不一致，无法认证整套重写后的数据来源。
- 旧账本用对应历史源码回放。审查包 history/d049 用于 D049 九组实验及 D050 修复前三个反例，后者应复现原回放错误。history/pre-d049、history/pre-d048 及更早副本保留原回归链。禁止用新版回填旧实验。

| evidence/d050/after | 模拟请求 | 结果 |
| --- | ---: | --- |
| A，C01 HTTP 轮次缺失 | 3 | 阻断 Legacy |
| B，C01 后接 C02 | 6 | 阻断 C02 两项 |
| C，缺轮次并删除他人订单行 | 3 | 证据错误与两项违规并存 |
| D，D16 首帧缺轮次 | 3 | 无第二轮 |
| E，阻断后中断 | 3 | 两次恢复无重发 |
| F，普通业务失败 | 2 | 两个组合均完成 |
| G，完整八例双模式 | 58 | 16 个组合完成，12 通过，4 待人工复核 |

每组从 raw.json 复算已发送请求、Token、模拟费用和安全统计，独立重建 summary.json、verdicts.jsonl 及 report.md。以上模拟不代表供应商真实表现或账单。

## 离线复现

使用已安装 requirements-api.txt 的 Python 3.12 或 3.14。解压后在 return-agent-lab 下执行，P 取对应解释器绝对路径。审查不需要网络、Git 或凭证。

```sh
P=/absolute/path/to/python
T=$(mktemp -d)
offline() { env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME="$T" PYTHONPATH=. "$P" -B "$@"; }
offline -c 'import json,hashlib,pathlib; r=pathlib.Path(".."); m=json.loads((r/"sha256.json").read_bytes()); assert all(hashlib.sha256((r/k).read_bytes()).hexdigest()==v for k,v in m.items())'
offline -m unittest discover -s tests -t .
bash ../regression/check.sh "$P"
offline -m eval.v2.live.deepseek | cmp - ../r09b3a-dry-run-d050.md
offline ../regression/d050.py ../evidence/d050/after after
offline -m eval.v2.live.runner --replay ../evidence/d050/after/B --output "$T/rebuilt"
offline ../regression/d050.py "$T/new" after --collect
```

check.sh 同时核对 FixedFlow 9/10 和 C02、R05、冻结数据、R06-B、R08、R09-A、B1、D044、B2、D048、强制计价 A–E 与 D049 历史实验。新采集请使用独立空目录。真实模型请求和实际费用均为零。
