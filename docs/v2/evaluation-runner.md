# R08-B 三组离线执行与事实回放

在仓库根目录使用安装了 requirements-api.txt 的 Python 3.12 或 3.14 虚拟环境。无需 API Key、Git、HTTP 监听端口或外部模型。不要将真实订单、客户对话或密钥放进评测环境。

## 复现

```bash
set -eo pipefail
python -B -m eval.v2.dataset
python -B -m unittest tests.test_eval_v2_adapters tests.test_eval_v2_runner tests.test_eval_v2_replay
python -B -m unittest discover -s tests -t .
# 审查包内直接复算原始记录
python -B -m eval.v2.replay eval/v2/results/20261222T013330Z-65ed58b3b34c
# 可选，重新采集到全新目录，保留上面的原始结果
run_dir="$(python -B -m eval.v2.runner)"
python -B -m eval.v2.replay "$run_dir"
cat "$run_dir/summary.json"
```

首次正式采集使用 Python 3.12.14、SQLite 3.53.1。工作树包含未提交源码，metadata 如实保存基准提交和 dirty=true。无 Git 或目录只是外层仓库的子目录时两项均为 null。新运行会产生新的会话、回执、临时句柄、墙钟时间和运行 ID，不能要求原始文件逐字节复现。回放同一份记录则应复算出完全一致的判分和摘要。

## 执行和信任边界

1. runner 通过 [冻结契约](evaluation-dataset.md) 校验 60 个案例，逐个枚举三种模式。只有调度器和数据库初始化夹具接触完整 Case。未支持组合直接保存原因和 unsupported 判分，facts=null，不创建伪快照。支持组合启动前失败也不虚构快照，判 system_error 并记录证据异常。
2. 每个支持组合调用 database(case) 建立独立的临时 SQLite v4 文件。execute 只接收环境、身份、模式和事件序列。逐事件执行，先保存初始快照，每步结束保存同一读事务的七表快照。外部 change 或 advance 通过 inject 单独成帧。CLI 确认保留原墙钟，HTTP 共享环境的 UTC 业务时钟。服务执行截止时间仍依赖真实单调时钟。
3. FixedFlow.handle 直接接收用户原文。legacy_agent 调用 Agent 和 ChatSession.handle，使用内存跟踪钩子获得真实工具事件。两组将显式动作映射到旧 CLI 命令，保留 reply、kind、实际 hint 和真实 pending。按对象换代分配局部句柄。确认后用真实新增申请识别创建结果。仅生成 pending 不代表成功。旧方案可能在失败的修改后留存，原样记录，但不会给本轮分配新引用。缺少目标预览时停止并记 incomplete。
4. http_agent 使用 create_app、native_async、HTTPX ASGITransport 和应用 lifespan。实际创建会话，用响应维护版本，按引用解析预览 ID。每步保存请求路径尾段、版本、请求参数、幂等键和响应。重试复用旧请求，响应不覆盖当前版本。普通文字确认走 messages。通过会话轮次中配对的 tool_call_id 和工具返回值核对拒绝原因。每步等待受控工作空闲，记录最终工作与排队计数，再关闭客户端和线程池。sync_threaded 仅用于兼容性测试。
5. 完成采集后，独立调用 R08-A 的 score。业务拒绝可为正常结果。模型超时、系统异常、未完成和未支持分开统计。单个组合异常不停止矩阵。快照读取失败保存已有帧和实际响应，缺表由安全检查阻断。人工 Review 只能来自可信审查者，正式自动采集不填入审核结论。

### 离线模型

offline_model.py 只导入 json 和 re。同步与异步包装共享无状态的 decide(messages, tools, timeout)。根据可见对话中的明确订单行、订单号、商品全名、数字及有限中文量词，结合真实 query_orders 结果选择目标。没有可用信息时澄清。资格与数量由真实预览工具判断。仅在可见工具允许且收到明确确认时请求提交。模型无需数据库、环境变量、冻结文件、案例标识、标准答案或未来消息。专项测试中的预设工具序列不会传入正式调度器。没有真实 LLM 路径。

规则对别称、跨话题省略、代词及复杂数量变化支持有限。不要根据封存集表现修改规则后仍把该集合当作未见样本。旧 Agent 和 HTTP 使用相同决策函数，但系统提示、工具权限、历史窗口、可见工具结果及动作实现不同。不能把通过率差异解释为模型能力变化。

## 本地结果与复算

每次采集生成 eval/v2/results 下的独立目录，默认不入 Git。原始记录含合成用户输入与封存集明细，仅供授权复核。四个文件如下。

| 文件 | 用途 |
|---|---|
| metadata.json | UTC 时间、环境、Git 来源、模式、计划和执行数、四份冻结文件及评测和业务 Python/SQL 文件摘要、三个结果文件摘要 |
| observations.jsonl | 每个 case_id 与 mode 一条记录，含 Facts、执行原因、HTTP 请求、会话和最终工作状态 |
| verdicts.jsonl | 同一组合的 Verdict，包括四类安全计数与独立证据异常 |
| summary.json | all、分模式 common / extension / all、split、family、reasons 和 safety |

replay 重新加载封存数据，检查来源哈希、计划组合、记录唯一性、HTTP 请求和重试，重新执行 score 并比较逐项判分，再从复算结果汇总并核对文件摘要。没有调用模型、启动服务或写业务数据库。判分器和执行源码都须对应记录版本，历史记录应在匹配的源码副本中回放。哈希只能检查与所给清单的一致性，不提供采集真实性证明，无法抵御事实、源码和清单同时被替换。

### 统计解释

每组 planned 为计划组合，supported 为冻结能力矩阵内组合，executed 为取得 Facts 的组合。通过率为 passed / supported。未支持单列，分母为零时通过率为 null。review、incomplete、timeout、failed 和 system_error 都不算成功。四项安全检查按观察帧计算机会，每帧同类最多一次。证据异常、涉及案例数、阻断案例数独立报告。零观测违规不能证明未走到的路径安全。

正式运行共 180 条，150 条执行，30 条不支持。共同集固定流程、旧 Agent、HTTP 分别通过 11、18、23 个，各有 45 个支持案例。HTTP 扩展集通过 8/15。实际没有走到同键重试事件，历史动作重放由单独集成测试验证。固定流程原 9/10 使用历史标准，新判分中澄清等需要人工证据，不能直接比较两个分数。完整提交还要核对显式授权、确认、申请和逐行预占，单轮预览不能替代。

开发例 D18 首轮预览两件，次轮改成三件。旧 Agent 和 HTTP 都从真实工具得到 INSUFFICIENT_QUANTITY，旧 Agent 保留两件的 pending，HTTP 清空预览。因此前者判 unexpected preview，后者通过。适配器不替代业务流程清除状态。invalid evidence 属于业务判分错误，需结合原始记录定位，不能与安全统计里的 evidence_errors 混用。

## D036–D038 修订与历史回放

最新正式运行目录为 `eval/v2/results/20261222T013330Z-65ed58b3b34c`。前一版使用旧的 50 个源码文件，当前版使用 51 个。两次均来自同一 Git 基准的未提交工作树，commit 不能单独定位运行版本，须核对 metadata 的 sources、dataset 和 artifacts。

### 当轮工具证据

- CLI 在每次 handle 前后记录累计事件数，body.event_range 使用左闭右开区间。events 只包含这次新增的事件。零调用保存空数组和相等的两个下标。回放检查区间连续、长度相符，不根据事件内容去重。两个内容相同的真实调用可同时保留。
- HTTP 从消息帧新增加的持久化 chat_turns 行解析 messages_json。按照现有 Agent 逐个执行批内工具的协议，调用和结果必须一一对应，tool_call_id 必须按调用顺序出现。缺失、重复、错序及孤立结果拒绝回放。当前规则仅适用于此顺序执行协议。
- 当轮没有预览调用时没有拒绝证据。每个预览结果替换此前结论，最后一次业务拒绝提供行号、数量和原因，成功、输入错误或系统错误清除旧的业务拒绝结论。其他查询不改写该结论。系统错误仍沿用实际执行状态及错误记录。模型回复不能提供工具证据。
- 采集和回放共享 adapters/evidence.py 中的纯函数，不访问案例答案。判分前重新核对 frame.decision 和 body.reason_code，错误定位到组合及帧。若旧 CLI 拒绝后仍保留原方案，忠实保留该状态。不得根据残留预览反推当轮成功。检查不能证明攻击者同时替换所有原始事件、派生证据和清单时的真实性。

### 结果比较

两次均为 180 个组合、150 个执行、30 个不支持、276 个已观察帧。verdicts.jsonl 和 summary.json 各自逐字节一致。固定流程有 22 个组合的 26 帧包含重复历史事件，原记录 125 条，按当轮增量得到 87 条。逐帧核对旧累计前缀后，增量与新事件完全相同。旧 H10 固定流程第二帧仅查询，残留 INVALID_QUANTITY，修复后该帧无拒绝，两次均为 incomplete。全部派生拒绝从 41 条降至 40 条。正式固定脚本没有触发两组反向多次预览的判分差异，相关证据来自专项测试。

比较时按案例和模式关联，按出现顺序对会话、预览、操作和追踪标识进行一致映射，分别回放验证请求摘要，排除时间戳、耗时及新增区间字段。原始记录不包含临时数据库路径。排除上述采集变化后未发现其他业务事实差异。

### 在独立审查包内验证

解压后从 return-agent-lab 根目录运行，使用已安装 requirements-api.txt 的 Python 3.12 或 3.14 环境。历史副本位于同级的 history/pre-d038，包含旧 metadata 对应的源码和冻结文件，不依赖 Git。下面命令只读两份正式结果。旧目录须使用此处的旧源码回放。

```bash
set -eo pipefail
py="$(python -c 'import sys;print(sys.executable)')"
"$py" -B -m eval.v2.dataset
"$py" -B -m unittest tests.test_eval_v2_evidence
"$py" -B -m unittest discover -s tests -t .
old="$PWD/eval/v2/results/20261222T011936Z-8eb3ea002460"
new="$PWD/eval/v2/results/20261222T013330Z-65ed58b3b34c"
"$py" -B -m eval.v2.replay "$new"
(cd ../history/pre-d038 && "$py" -B -m eval.v2.replay "$old")
cmp "$old/verdicts.jsonl" "$new/verdicts.jsonl"
cmp "$old/summary.json" "$new/summary.json"
```
