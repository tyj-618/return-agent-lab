# R09-A 离线评测观测与复算

[本轮自动报告](offline-evaluation-report.md) · [数据集](evaluation-dataset.md) · [R08 适配器](evaluation-runner.md)

## 使用

从项目根目录运行。选择安装了原 requirements-api.txt 的 Python 3.12 或 3.14。无需配置模型密钥。正式运行目录留在本地，审查包中包含对应副本。Git 检出不含原始目录，可用 runner 单独采集新一轮。

```bash
set -eo pipefail
python -B -m unittest discover -s tests -t .
python -B -m eval.v2.dataset
# 可选的新采集，不覆盖任何已有目录
run=$(python -B -m eval.v2.runner)
python -B -m eval.v2.replay "$run"
# 审查包中的正式记录
run=eval/v2/results/20261222T095611Z-3de746c77b58
python -B -m eval.v2.replay "$run"
out=$(mktemp -d)
python -B -m eval.v2.replay "$run" --output "$out/rebuilt"
for f in verdicts.jsonl case_metrics.jsonl summary.json report.md; do
    cmp "$run/$f" "$out/rebuilt/$f"
done
cmp "$run/report.md" docs/v2/offline-evaluation-report.md
```

## 采集边界

1. runner 只为受支持组合开启 Recorder。run_id 对应一次运行，case_id 对应一个冻结案例，mode 对应适配器。frame_index 从 1 开始，包括外部动作，案例开始记 0。event_index 在每个组合内从 1 连续递增。trace_id 来自 HTTP 请求或回执，幂等重放可能复用原回执 ID。无对应标识时为 null。时间戳使用 UTC，只用于定位。
2. return_agent.trace.observed 在 Agent.run、PreviewAgent.run_async 和基类工具分派入口读取 ContextVar。未开启时直接执行原函数。已有异步任务和线程执行器传递上下文，每个组合独立分配，退出即恢复。评测只包装实际注入的 chat 方法，同步、异步保持原协议。没有向业务层引入评测包，没有把事件、案例标识或答案拼入消息。生产 API 仍只记录诊断元数据。
3. 只有进入客户端 chat 才记 model_attempt。step 是本 Agent 的模型步骤，attempt_index 在同一步内从 1 开始，后续为 Agent 重试。调用前预算耗尽只留停止事实。成功、普通异常、模型主动超时、截止耗尽和取消分别记录，异常仅保留类别。同步 SDK 的超时仍包装成 LLMError 允许重试，异步 SDK 的主动超时仍映射 TimeoutError。调度器因截止而取消模型时保留 CancelledError 和 MODEL_TIMEOUT 两层证据。已返回的模型结果仍可能在后续提交前因截止被丢弃。客户端调用数不能推断底层网络尝试数。
4. 工具统计以进入分派器为准。未执行的超预算请求不计。权限拒绝、解析失败、系统错误和业务拒绝与成功分列。业务规则返回 INVALID_QUANTITY 属于业务拒绝。FixedFlow 取本轮事件增量，无单工具计时或调用 ID。HTTP 独立确认和取消只产生动作，不模拟工具。评测无外部观测平台。sink 异常记录错误，业务异常照常传播，不重放业务。严格回放拒绝有采集错误的记录。进程被强制终止时不能保证未写出的组合可恢复。
5. observations.jsonl 保存合成夹具事实，telemetry.jsonl 只记事件，不含用户文本、工具参数或异常详情。原始文件含封存样本，仅供独立复核。verdicts.jsonl 复用 R08 判断。case_metrics.jsonl 包含每组合状态、实际帧数、停止、用量、安全与数据库差值。HTTP 终态取最后数据库会话，CLI 取最近非外部响应状态或种类。每步按前后快照核对新增及预占，change、advance 单列，agent 只累计非外部动作，包含 FixedFlow 与显式操作。缺少快照时不推算最终净变化。summary.json 和 report.md 由同一统计生成。展示文档只列汇总及开发集定位。

## 计时与统计

持续时间为单调时钟毫秒，Recorder 可注入 clock，执行器复用自身的单调时钟。业务 advance 只改变夹具 UTC 时间。每个粒度各自计时，不相加。

|指标|起止点|
|---|---|
|collection_ms|矩阵遍历及原始落盘，不含判分和渲染|
|case|进入 run_one 至其返回，含夹具、初始化、快照和关闭|
|action|CLI handle 或 HTTP client.post 调用至返回或抛错，不含外部注入与后续快照|
|agent|run 或 run_async 调用至退出，含上下文、重试与工具等待|
|model|客户端 chat 进入至返回或抛错，不含上下文构建|
|tool|基类工具分派含参数和权限检查至返回或抛错，不含异步线程调度|
|queue_ms、worker_ms|HTTP 消息进入执行器至准入或离队，工作开始至实际退出|
|wait_idle_ms|响应解析后额外等待执行器空闲的时间，包含等待调用自身开销|

动作超时只能说明等到了何时。后台可能稍后退出，worker 与动作可重叠。all 包含全部实际样本，passed 只取业务判分通过组合中的样本。时延按有效样本升序取第 ceil(p × n) 项，空集返回 null。缺失与超时独立列示。筛掉失败会改变延迟分布，方向不固定。unsupported 保留判分，无事件或耗时。启动失败保留尝试的案例墙钟，不虚构动作。

## 用量与单价

model_attempt 保存 prompt_tokens、completion_tokens、total_tokens、cached_tokens 和 reasoning_tokens，缺失保持 null。known_total_tokens 只加已返回的总量，total_tokens 在每次均有输入输出时由两项汇总计算。单独返回总量也不能完整分项计价。零有效，布尔、负值、字符串和矛盾总量拒绝。R05 估算不参与。usage(calls, price) 接受显式合成定价，例如以下独立测试。按输入输出分别乘 Decimal 单价后除计价单位。一次只接受一个模型、供应商、币种和版本。known_cost 只计可定价部分，完整 cost 在缺用量、缺价或特殊缓存及推理计价时保持未知。费用计算只支持普通分项，不能当作账单。正式规则模型不配置单价。

```bash
python -B -m unittest tests.test_eval_v2_metrics
```

强制样本 A 至 E 在 test_reference 中。5 个计划，4 个支持，2 个通过，失败和超时各 1 个。排序后 100、200、300、1000 ms 的 P50、P95、均值分别为 200、1000、400。通过子集为 100、300 ms。完整用量 2/4，完整费用未知。

## 第一轮复核后的校验边界

### 单调区间

模型和工具在同一 Agent 内顺序执行，含失败重试。先逐项验证有限非负数，再用 math.fsum 检查累计耗时不超过 Agent，因而单项也不能超过。CLI 的 Agent 包含在 handle 中，HTTP 的 Agent 包含在实际 worker 中。排队在工作前，成功请求包含两者。仅对上界比较允许 0.000001 ms（1 ns）绝对误差或 1e-12 相对误差，取较大者，吸收秒差换算毫秒及求和的舍入误差。

超时或取消可能先返回，不能要求 worker 在请求结束前退出。每帧给整个案例贡献的时间下界取 max(动作 + 响应后等待空闲, 排队 + 工作)。响应解析等未计时间可能落在两区间之间。各帧依次排空后执行，取下界之和与案例墙钟比较。串行案例总和再与 collection_ms 比较。外部帧不生成请求耗时。以上约束针对正式 runner 的同源单调时钟及顺序调度，不能直接套用到并行案例。

### 模型步骤

Legacy 的 Agent 在同一组合中复用，首次模型步骤为 1，跨帧延续。HTTP 每次真正进入 Agent 时从 1 开始。独立动作、外部变化及 FixedFlow 不消耗模型步骤。仅 LLMError 可触发同一步递增尝试，最多再试两次。调用前预算耗尽可能已经递增 step，但没有对应尝试。仅成功返回的工具批次能按 ID 顺序执行。截止后才返回的响应可能仍有工具提议，禁止执行。停止时结合异常、最后调用、剩余工具和预算校验。客户端响应与最后模型返回是不同层次的事实。

### 特殊计价与展示

归一化保留顶层字段，也读取 prompt_tokens_details.cached_tokens 和 completion_tokens_details.reasoning_tokens。按当前契约，缓存属于输入，推理属于输出。两者不重复计入总量。若缺父项，已知子项作为该方向下界。任一正值为 present，两项均明确为零为 absent，其他情况为 unknown。后两种语言层面的“无数据”和“返回零”在计算中分开。present 和 unknown 不计完整费用，也不把该调用混入已知普通费用。旧合成单元测试的无版本 model_attempt 在 synthetic 价格下且两个子项键均省略时，沿用原普通计价约定。该约定不适用于版本化记录或裸 SDK 用量。未支持其他供应商的特殊拆分规则。报告对集合与业务类别分别标注，零支持行显示 N/A 并保留支持及未支持数。

## 历史来源

本轮 R09 记录使用 r09a.2。严格回放检查 Python、SQL 和四份冻结文件的完整哈希映射，以及事件结构、来源、计数、工具绑定、判分、派生字节和摘要。--output 仅需 metadata.json、observations.jsonl 与 telemetry.jsonl，输出目录必须不存在。摘要不能证明采集本身真实，无法从业务快照独立证明精确耗时或没有留下其他证据的失败尝试。重新运行有新的 ID 和耗时。同一份记录复算不读取当前时间，不运行 Agent 或写业务库。

旧记录只能按原版本复算，不补历史用量。以下从解压后 return-agent-lab 目录运行。history/r08 为 e15b740a1e0d870ee3f718ca5042a068a3e36c4d 的运行源码及冻结数据，history/pre-d038 来自已验收的 R08 审查包。历史 metadata 保留当时基准与 dirty。附加容量回归独立存放。history/pre-d041 取自验收 ZIP，专用于 r09a.1 及当时的容量复核，不给旧事件补字段。

```bash
root=$PWD
(cd ../history/pre-d038 && python -B -m eval.v2.replay "$root/eval/v2/results/20261222T011936Z-8eb3ea002460")
(cd ../history/r08 && python -B -m eval.v2.replay "$root/eval/v2/results/20261222T013330Z-65ed58b3b34c")
(cd ../history/r08 && python -B -m eval.async_eval --replay "$root/docs/v2/async-experiment-d030.json")
(cd ../history/pre-d041 && python -B -m eval.v2.replay "$root/eval/v2/results/20261222T083026Z-eefad42861cf")
(cd ../history/pre-d041 && python -B -m eval.async_eval --replay "$root/../regression/async.json")
python -B -m eval.context_eval | cmp - docs/v2/context-experiment.json
```
