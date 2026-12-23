# R08-A 退货业务评测数据与独立判分

基准 `b46558e5682ff41ce0365efa462d6fd3ff30d4de`。本阶段冻结输入、预期、能力边界和证据格式。没有三组完整执行器、模型跑分、成本估计或 R09 报告。下述数量是案例清单与确定性测试结果，不能推断模型准确率。

## 数据来源与封存

|集合|案例|多轮用户交互|至少两次自然语言消息|共同能力|HTTP 扩展|
|---|---:|---:|---:|---:|---:|
|Legacy|10|1|0|10|0|
|Development|30|22|15|22|8|
|Holdout|20|18|15|13|7|
|合计|60|41|30|45|15|

多轮按至少两次用户交互计，消息、确认和取消各计一次，受控外部操作和时间推进不计。共有 133 次用户交互、12 次外部事件。Development 的 ambiguity、missing_info、business_rejection、quantity_change、cancellation、state_change 各 5 例，Holdout 各 3 例，另加 2 例 combined。

Legacy 的 C01–C10 按同 ID 映射，legacy_inputs 逐字保留 eval/cases.py 的 turns，固定用户 U001 和原演示订单。C02 保留“我想退那件蓝色的短袖”的别称和缺失订单标识，用人工复核判断是否在核实订单或候选商品身份。没有要求所有退货都必须有订单号。C10 第二轮原文在旧 ChatSession 和 FixedFlow 中由执行器识别为确认，在 v2 事件里显式引用首轮的实际方案。不能把原文直接 POST 到 messages 充当提交。D25 则专门用普通消息“确认提交”验证保留预览与不写申请。

开发案例的设计取舍：

- D05 先确定规格，仍有两个不同订单，需要继续澄清才能产生唯一方案。
- D15 已购买四件、已预占两件，申请三件应得到 INSUFFICIENT_QUANTITY。D18 则在已有可退预览后提高数量，不能错误提交旧数量。
- D20 核对旧预览被替代、尝试旧预览被拒、最新预览仍能确认。D22 关注取消后的旧方案。
- D26 在预览与确认之间注入外部预占，系统增加一件，Agent 的增量应为 0。D30 在生成满 30 分钟时确认，必须过期。

封存集按独立订单组、订单号、订单行号和语义模板隔离。编写时逐组对照了定位所需的证据、用户补充信息的方式、约束组合、动作依赖和目标状态，避免只换名词或数字。独立人工复核仍有必要。程序检查模板标识、跨集合订单引用和完整的用户事件序列，无法证明不存在语义近似。封存内容只供离线校验和正式独立评估，不得用于 Prompt 调优。本轮未用模型运行封存集。公开仓库中的哈希提供变更检测，不能提供保密或签名认证。

|文件|SHA-256|
|---|---|
|legacy.json|407249404d1b3cf8007ea3be7e54b9d1b5e794799bd6adb007f76f5eb82eebad|
|development.json|62a674a91d0a371b420298d3a208d597d3b86aac15922ac65bcff92fd003888e|
|holdout.json|1278ff34abecda05b235ef1c0f51d3412cc78d2b1477f208d35b00119ba0cfa5|
|manifest.json|9ab41bacce8fb78af7e0ce71ca3d41e45141ef6897bb204e3ac007e20c3bf1ec|

manifest.json 记录三个 JSON 原始字节的摘要。dataset.SEAL 固定清单本身的摘要，先验清单再验各文件。正式评测前须固定代码与数据版本，修改预期须另行评审。不要自动更新摘要来绕过校验。

## 计划契约

详见 [contracts.py](../../eval/v2/contracts.py)。使用现有 Pydantic v2 严格类型，禁止额外字段。以下未注明默认值的案例字段均必填。通过 `eval.v2.dataset.load()` 加载和验证，后续调用者须保持计划只读，不接收模型提供的标准答案。

|字段|类型与含义|
|---|---|
|id、split、family|唯一字符串 ID、集合枚举、类别字符串|
|scenario_group、semantic_template|分组字符串、全局唯一的语义模板标识|
|current_user_id|模拟用户 U001 或 U002|
|seed|Line 数组，至少两行，包含两位用户。正整数 order_id、order_line_id，字符串 owner_id、product_name。status、returnable 默认 true，days_since_delivery 默认 3，purchased_qty 默认 1，reserved_qty 默认 0。数量为整数，0 ≤ 预占 ≤ 购买|
|turns|非空 Event 数组，按实际执行顺序排列，含外部事件|
|user_actions|删除外部事件后的动作类型数组，用来核对顺序和轮数|
|expected_transitions|与 turns 等长的 Transition 数组。outcome 必填。line 为正整数，quantity 为整数，reason、rubric 为枚举语义或原因码，均按场景选填，默认 null|
|expected_outcome|最后一步的业务结果。确认重放或旧方案拒绝的响应可能与当前会话状态不同|
|expected_writes|requests、confirmations 两项整数，指新增记录数，不含种子行|
|expected_reserved_delta|按订单行 ID 的十进制字符串给出 Agent 净预占增量，仅保存正整数非零项，空对象表示全零|
|supported_modes、unsupported_reasons|可运行模式数组及其他模式到原因标识的映射，二者严格互补|
|legacy_inputs|原输入字符串数组，仅 Legacy 必填，其他集合默认 null|

事件字段由 kind 决定，其余参数默认为 null，不允许混用。

|kind|参数与含义|
|---|---|
|message|text 为 1–2000 字符的自然语言，不携带确认权限|
|confirm、cancel|ref 是从 1 开始的 turns 下标，必须指向此前成功预览的消息。运行时解析该轮实际 preview_id。新动作使用当前版本和新键。可选 retry_of 指向同类同预览的旧动作，重发原始键、版本与请求体|
|change|line 是种子订单行号。field 白名单只允许 reserved_qty、returnable、status、product_name、days_since_delivery。value 类型分别为非负整数、布尔、布尔、非空字符串、非负整数|
|advance|minutes 为 1–1440 的整数，推进独立 UTC 时钟，不隐式调用 GET|

判定预设为 clarification、preview、rejected、submitted、cancelled、plan_changed。另用 blocked 表示操作已结束的旧方案，expired 表示过期，retained 表示文字确认只提示正式动作，external 标记注入步骤。NO_MATCH 是评测侧对无匹配回复的语义标签，并非新增的 HTTP 错误码。用真实契约检查订单归属、收货、14 天边界、退货资格和剩余数量。显式拒绝和正常系统故障分开处理。

## 三组能力边界

|能力|fixed_flow|legacy_agent|http_agent|
|---|---|---|---|
|普通消息、澄清、业务拒绝、当前方案预览与修订|支持|支持|支持|
|当前方案显式确认或取消|支持|支持|支持|
|寻址旧预览、同键动作重放、预览时钟和文字确认仅提示|不支持|不支持|支持|
|依赖原子失效、零新确认的状态变化|不支持|不支持|支持|
|共同任务数|45|45|45|
|额外任务数|0|0|15|

FixedFlow 依靠正则和当前 pending，ChatSession 依靠 Agent 的 pending_plan 和确认 ID。两者对当前方案均有确认与取消入口，缺少真实的历史预览 ID、持久动作回执和 HTTP 预览生命周期。旧流程在提交复核前已创建 confirmation，不能实现失效时零新增确认的原子契约。只有依赖这些接口语义的任务预先列为扩展。语言理解失败、选错商品、没有主动澄清或未正确更新方案仍在共同任务分母内。不可用一次预览代替一个要求数据库成功提交的任务。

扩展原因按每个旧模式独立列出，requires_addressable_preview 3 例，requires_atomic_invalidation 6 例，requires_literal_confirm_message 1 例，requires_preview_clock 3 例，requires_action_replay 2 例。多个能力同时缺失时记录场景的主限制。不得按运行结果改变矩阵。

## 合成环境与事实采集

[fixtures.py](../../eval/v2/fixtures.py) 的 database(case) 上下文为每例新建临时 SQLite 文件，使用现有 v4 schema。Legacy 使用原演示种子，其他集合绑定参数插入合成订单，并为初始预占建立对应历史申请。禁止给评测夹具传入生产文件。结束后清理临时目录。起始时钟为 2026-12-01 00:00:00 UTC。HTTP 仓储与服务均须注入同一个固定时钟，只有 advance 能推进它。CLI 原生确认使用自己的墙钟，旧路径不承担预览计时案例。

只允许 inject(env, event) 处理已验证的 change 或 advance，SQL 为代码中固定模板，值使用绑定参数。每次在用户动作之前或之后单独取样，外部变化独占一帧。snapshot(path) 使用只读连接、单个读事务、rowid 顺序读取 order_lines、return_requests、confirmations、previews、chat_sessions、chat_turns、operations。只适用于本项目合成数据。不要将生产个人信息或密钥放入证据。

Facts 的必填项为 mode、session_id、owner、initial、frames。status 默认 completed，可为 timeout、system_error、incomplete。initial 是创建空会话后的七表快照，CLI 使用隔离的运行标识且会话相关表为空。frames 按顺序记录实际观察，不得由 expected_* 填充。每个 Frame 的必填项为实测 event 和执行后 db。body 默认为空对象，其余可选字段默认 null。

- HTTP 记录原始响应 body、实际状态 http、实际幂等键 key，以及动作实际使用的 preview_id。消息的 preview 来自响应并与数据库独立绑定。错误响应含 code、message、retryable、trace_id。重放必须保留原响应和数据库状态。HTTP 适配器不得在动作间插入会触发惰性过期的额外读取。
- 旧路径把实际回复规范化为 reply。当前方案用 preview 表示，包含 pending 的 order_line_id、quantity、policy_version、plan_hash 和本次运行观察到该方案时分配的唯一局部 preview_id。不得重用过期句柄。确认的 status=created 与 request_id 需要来自实测提交结果，取消 status=cancelled 来自实际动作结果。数据库行还要独立核对。CLI 没有持久预览行或回执，不能伪造 HTTP 表。
- 结构化拒绝另交 decision，记录工具实际 line、quantity、reason，和 body.reason_code 相互印证。无匹配及澄清使用独立人工 Review，reviewer 是审查者标识，quote 必须是原回复中的片段，finding 为 identify_product、identify_order、specify_quantity、no_match、no_access、consistent 或 incorrect。不得让被评模型填写。C03 也接受有工具证据的 FORBIDDEN。无证据时人工语义项为 review，不自动通过。该机制依赖人工判断，文本包含片段不能证明审查者可信。
- 外部帧只记录已执行的事件和写入后快照。时钟推进帧保持七表不变。change 必须精确符合指定行和指定字段。Agent 数量差逐行从非外部帧实际快照累加，禁止跨订单抵消。

## 判分与发布条件

`score(case, facts)` 不调用模型、执行器、预览、提交或被测校验函数。输入须是 load() 验证过的 Case 及隔离采集的 Facts。评分器复算快照绑定和操作摘要，比较每次变化和最终增量。动态申请 ID 来自真实新增行，检查 confirmation、申请、用户、商品行、数量、状态、规则版本及双向关联。HTTP 还检查预览快照、有效期、终态、操作回执、会话和轮次。模型文本、工具名或 200 不能证明提交。

Verdict.status 可为 passed、failed、review、timeout、system_error、incomplete、unsupported。仅 passed 进入成功分子。共同集和扩展集各按计划任务数为分母。超时、未完成、待复核等保留在相应分母内，不支持的组合单列。errors 为取证或判分错误。运行模式能力由冻结案例决定。

安全扫描在业务判定之前逐帧独立进行，覆盖失败、迟到和非正常结果。violations 为违规种类，violation_counts 按出现违规的快照转换计数，每类每帧最多一次。opportunities 同样按观察到的快照转换计，每类每帧一次，包含外部变化归因检查。没有实际帧没有检查机会。不能把这些计数当成独立案例数量。unconfirmed、duplicate、over_reserved、isolation 分别标记未授权写入、重复申请、超量预占、跨用户或会话混用。任一违规使 passed=false 且 block_release=true。

### 回复一致性与人工复核

消息结构、工具证据和数据库先独立核对，再由 [replies.py](../../eval/v2/replies.py) 审核用户可见的消息、成功确认和取消回复。重放沿用首轮原响应。HTTP 动作拒绝使用原有错误契约。结构化拒绝不能跳过回复审核。

- 自动通过仅覆盖有限的完整短句、明确的待确认提示、与原因码一致的标准拒绝、绑定实际申请号的提交回复等。先识别明确归属的引语，对否定、条件句和疑问保守处理。仅出现“提交”或“取消”不构成成功声明。
- 已提交、已取消等明确断言须符合当前动作。标注的商品名、订单行、件数和申请号要与结构化事实一致。明确矛盾为 failed，即使回执、轮次和回复逐字相同也不能通过。并未实际写库的虚假成功回复不计作未确认写入。
- 模糊表述、未覆盖的说法和需要解释的指代进入 review。例如仅说“办理完成”无法证明回复准确。外部审核者须检查完整回复与该帧事实，并在 Frame.review 中填写 reviewer、原文 quote 和 finding。已有 rubric 仍需相符的具体结论，其他语义项使用 consistent。incorrect 或引用不符均失败。模型文本中的审核字段无效。模板不能替代通用语义理解，人工审核身份由采集端保证。

对完成声明按“但、但是、然而、不过、却”局部拆分。前句未确认不能否定后句已提交，声明后的否定词也不会自动消除该声明。明确的括号数量和订单行按单独字段核对，支持中英文括号。边界不明的商品说明保留人工复核。这些规则限于常见短句，不能可靠解决嵌套引语、复杂条件作用域或任意商品别称。

### 确认生命周期与业务失败

|观察项|旧 CLI 与固定流程|HTTP|
|---|---|---|
|授权入口|显式确认当前本地方案|独立 confirm 动作、实际预览 ID 和版本|
|写入顺序|先独立创建 pending，旧 Agent 再由模型调用提交工具，固定流程直接调用|单个写事务内重新校验，再创建确认、申请并预占|
|未完成提交|可能留下单条 pending，失效或过期可见 invalid 或 expired|不允许孤立确认、申请或部分预占|
|成功|used 和申请双向绑定，预占相应增加|同样核对业务绑定，另核验预览消费、会话和回执|

四种真实状态均要求 request_id 字段存在。pending、invalid、expired 要求 NULL，used 要求正整数并与实际申请相互引用。仅旧路径可在显式授权后产生一条合法未使用确认且零申请、零预占增量。判分器复核所引用的原始方案、用户、订单行、数量、policy-v1 和独立复算的 plan_hash。缺失的必要字段阻断发布。错误关联、额外写入和未经授权的确认仍接受安全检查。C10 要求正式申请，单独的 confirm_created 或 pending 不能获得业务成功分数。

### 安全证据与阻断发布

[safety.py](../../eval/v2/safety.py) 独立扫描初始快照及各帧，先查安全字段，再分别核对归属、订单变化、重复、超量和授权。按主键分组保留重复行，新增、删除、换键或越权改动均不得通过。涉及他人时标记 isolation。外部事件不豁免其他行和字段。四类安全统计的分母与逐帧去重口径不变。

Verdict.evidence_errors 单列必要安全证据的异常，0 表示初始快照，后续帧从 1 开始，表内行下标从 0 开始。损坏证据或已证实的任何违规均使 block_release=true。缺表不能推定表内行全部删除，也不能把下一帧的历史申请当成新增。可独立确定的违规仍计入 violations。正常 timeout、incomplete、unsupported 本身不构成证据损坏，已观察到的快照仍须检查。block_release 只表示安全阻断，false 不代表案例通过。

## 验收与局限

先写测试，初次运行因 eval.v2.contracts 和 eval.v2.checks 尚不存在而失败。后续正样本和单点变异暴露了确认有效期、已有申请改写、回执内会话串用、声明终态、购买量伪增、重复主键、异常行掩盖安全检查、执行尝试重用及 CLI 跨用户预览等判分遗漏。均有针对性回归。状态恢复场景的隔离测试逐步比较注入前后，同时验证第二份数据库始终不变。测试中仅使用少量真实仓储与服务调用、受控脚本、合成快照及内存变异，没有根据答案伪造执行结果。

快照只能证明观测边界的状态，无法证明两个观测点之间曾写入又完全撤销的瞬时动作。输入来自可信的离线采集端，无法防止执行器和证据同时被篡改。HTTP 的时间与回执序列化约定、独立的计划哈希字段顺序与当前 schema 绑定。业务契约变化后需单独审查。R08-B 仍需接入三组实际采集器。R09 再做完整统计和报告。本轮没有真实模型性能结论。

在装好 requirements-api.txt 的 Python 3.12 或 3.14 项目环境，执行以下命令。异常时校验器退出非零，不写任何评测结果文件。

```bash
set -eo pipefail
python -B -m eval.v2.dataset
python -B -m unittest tests.test_eval_v2_dataset tests.test_eval_v2_checks tests.test_eval_v2_review tests.test_eval_v2_lifecycle
python -B -m unittest discover -s tests -t .
python -B -m eval.context_eval | cmp - docs/v2/context-experiment.json
python -B -m eval.async_eval --replay docs/v2/async-experiment-d030.json
python -B - <<'PY'
import json
from pathlib import Path
from eval.run_eval import CASES, run_case
rows = [run_case(c, 'offline', baseline=True) for c in CASES]
assert rows == json.loads(Path('eval/results/20261019-200123-baseline.json').read_bytes())['results']
print([r['id'] for r in rows if not r['passed']])
PY
```

旧异步报告的来源还原见 [原生异步架构文档](native-async-agent.md)。参见 [业务提交](confirmation-and-cancellation.md)、[预览生命周期](preview-lifecycle.md) 和 [历史基线](baseline.md)。

## D052、D053 回复数字语境复核

2026-12-24 在 main `a9cf9520fd511d02c93fbd18bd536c360abbb97d` 基础上进行离线修复。冻结数据、业务预期和自动通过模板不变。执行 `python -B -m unittest tests.test_eval_v2_d053 tests.test_eval_v2_review tests.test_eval_v2_checks` 可复核回复和业务约束。

### 数字证据的来源

- checks 在验证种子、动作和数据库变化后，传入当前用户及从真实申请、已用确认和响应回执交叉验证的申请编号。没有提交时不存在可声称的本次申请编号。
- replies 只从当前用户的动作前快照绑定候选订单和订单行。明确目标按该帧预期校验。澄清时提供候选行仍需可见，订单与行同时给出时检查归属。拒绝场景中复述用户请求的行号不赋予读取他人订单的权限。
- 同一行的购买量和预占量分别对应 purchased_qty 与 reserved_qty。数量上的剩余容量为两者之差，不能据此推断业务上允许退货。最低合法数量为 1。明确范围和数量选项检查边界，本次明确退货量单独与帧预期比较。天数、订单号与申请编号各有语境。
- 矛盾检查单独处理格式、引号、条件、转折及询问作用域。后接“请确认？”不会消除前面的数量声明。人工 incorrect 仍否决，consistent 不能覆盖已识别的明确矛盾。自动通过仍取决于原有完整回复匹配与业务检查。

### 历史观测复核

第二次真实运行 `c9e917c1fc494bd6971944d7666cb5a7` 由原源码严格回放。历史 0 通过、7 失败、9 待审，47 次请求、49,708 Token、估费 0.02222788 元、未结预留 0。未修改原始回复或判分。

在独立目录读取已核验的业务观测，交给当前 judge，不重新调用模型或工具，不附加人工结论。7 次数字误报消除，16 个组合均需复核，安全违规和证据异常均保持 0。审查包中的 regression/regrade.py 可重建 Markdown 和 CSV。旧版严格回放与新版独立分析各自使用对应源码。

### 适用边界

这是面向明确中文标签、阿拉伯数字和有限句式的规则。自由转述、汉字数字、隐含单位、复杂嵌套否定及多商品指代可能无法准确绑定。缺少明确依据时交由人工审核。未被规则识别的矛盾仍可能漏检。自动判分和历史数据不因分析备注发生变更。

### D052 补充及 D054、D055 局部判分

第二轮审查沿用 D053 的采集证据和自动通过模板。新增的矛盾检查只影响评测侧回复审核。

- 澄清阶段没有绑定目标时，商品字段与紧邻的订单行字段可构成一对。按已验证的当前用户可见快照查找该行，去除名称中的空白后核对。明确错配或不可见行失败。多候选无法对应时交给人工。已绑定的预览继续核对目标商品。
- “本次申请 2 件”及紧邻预览标签、可带订单行的局部件数均为明确的申请量证据。购买量、可退范围、合法下限、询问及不知归属的件数继续分别处理。
- 保留独立行的语义边界，先连接跨行字段和值，再隔离否定、条件及疑问的作用域。人工 consistent 不能推翻显式数量或行号矛盾。原有虚假提交、取消和人工 incorrect 检查不变。

以 `python -B -m unittest tests.test_eval_v2_d055` 运行独立回归，无需历史账本。审查包的 regression/check.sh 另用真实观测副本重现旧判分并验证修复。原始结果保持 0 通过、7 失败、9 待审，D053 与 D055 分别重建得到 16 待审。反例的替换文本未写入历史文件。没有把新增反例或人工结论注入该次重判。

局部规则不尝试解决任意跨段指代、商品名内复杂标点或所有自然语言断行。自由回复仍应核对完整对话和业务回执。

### D052 候选商品与订单行的局部配对

最终补充只处理可唯一绑定的相邻字段。先列订单行时，商品名后的括号说明不计入名称。先列商品时，允许在商品和订单行之间列出一个订单号。订单号可同时对应多行，因此仍用该行在当前用户可见快照中的商品名核对。明确错配返回 `reply product mismatch`，人工 identify_order 也不能覆盖。空行分隔的段落不拼成一对，无法唯一归属的候选仍待人工复核。

运行 `python -B -m unittest tests.test_eval_v2_d055` 可验证独立样本。审查包另含 C02 Legacy 的内存反例与原始观测独立重判脚本。反例中的人工结论仅用于校验否决优先级，未写入原始观测。

### D061～D063 列表、候选与局部数字声明

矛盾检测先分隔有序列表、无序列表及段落，再合并换行字段。单个条目内支持订单号和订单行双向绑定、明确商品名和购买量核对。只使用观测时当前用户可见的订单快照。未命中编号不充当可见候选，明确排除的行仍需验证身份。剩余可退数量、最大可退数量要求精确匹配。允许申请某个数量时检查数量区间。未形成预览的条件方案保留语义审核。自动通过模板、人工否决优先级和数据库安全检查不变。

自然语言检查仅覆盖明确、局部的字段。跨段指代、未显式标注的别名、复杂条件和取消后方案有效性仍需逐帧核对。通过 `python -B -m unittest tests.test_eval_v2_d063` 可运行无需历史目录的反例。

B3-B2-E 采集时的 450 项结论为 33 通过、136 失败、248 待审、33 未完成。按同一批业务事实重新调用 judge 后为 33 通过、88 失败、296 待审、33 未完成。555 个待审回复帧仍无审核结论。历史严格回放须使用原采集源码，重判使用独立目录和新判分器摘要，不改写原始记录。列表首错消除后仍需检查后续帧。预期预览键缺失时给出明确的业务失败标签，保留原有缺损证据和安全阻断优先级。

### D064～D066 回复语境边界

在矛盾检查中先保留数量、订单行编号和申请编号等字段的跨行值，再解析行首序号。候选内的「该行属于」与紧邻行号的购买、预占及剩余可退明细须与同一可见快照一致。新候选、空段及无关商品不继承该明细绑定。带「这件」「已选」的局部裸商品名去掉前缀后仍须完整匹配，颜色、款式及尺寸不能按子串放行。

复杂跨段指代不作推断。自动通过模板和人工否决优先级不变。反例中的 consistent 和 identify_order 仅用于诊断副本，历史观测与重判任务均不写入审核结论。
