# R04-C + R07 · 并发一致性、事务故障与恢复

基准为 R04-B 合并提交 `06d9ac0882166ad8c9caca3d05b8809d907eec6d`。项目负责人指定五个竞争场景、故障位置、恢复要求和验收指标。AI 实现独立运行器、判分器、脚本实验、CLI 边界修正和本地记录。独立源码和实验数据审查待完成。

## 复现

在仓库根目录使用已安装 requirements-api.txt 的 Python 3.12 或 3.14。不需要模型密钥。每轮新建临时文件库，运行结束后释放。原始日志及报告写入 Git 忽略目录 `eval/reliability/results/<run_id>/`，每次新建独立目录。

```bash
python -B -m unittest discover -s tests -t .
python -B -m unittest tests.test_reliability
python -B -m eval.reliability.runner quick
python -B -m eval.reliability.runner full
python -B -m eval.reliability.runner fault
python -B -m eval.reliability.runner process
python -B -m eval.reliability.runner quick --case C --sizes 2 5 10 --repeat 3 --seed 42
python -B -m eval.reliability.runner fault --case receipt
python -B -m eval.reliability.runner process --case late
```

默认 seed 42 控制同一轮请求分配到两个应用的顺序。操作系统调度、胜者、UUID 和时间不会固定。macOS 如限制 sysctl 查询，可用 RELIABILITY_CPU 提供已核实的处理器型号。框架引用项目已有的 FastAPI、HTTPX 和 AnyIO。正式运行无需加载 unittest。

### 离线复算

将 run 替换为实际运行目录。第一条验证命令重算并逐字比较 summary.json 与 report.md，失败返回非零退出码。后两条只需要 metadata.json、rounds.jsonl、requests.jsonl 和判分代码，可以在没有原数据库和原报告时独立重建。不会请求接口。

```bash
run=eval/reliability/results/full-3f2235ac2c19
python -B -m eval.reliability.report "$run"
python -B -m eval.reliability.report "$run" --emit json
python -B -m eval.reliability.report "$run" --emit markdown
```

- runner.py 保存计划、Git HEAD、工作区 dirty、Python 与 SQL 源文件 SHA-256、环境、种子和配置。运行未提交代码时必须同时核对源码哈希。先写计划，每轮结束刷新两份日志。进程中断导致的缺失轮次按未完成处理。JSON 损坏时解析失败，不补造结果。
- scenarios.py 使用真实临时 SQLite 文件和独立连接。脚本模型按合成订单行调用原预览工具，与测试夹具一样使用 create_app、可控 UTC 时钟及 HTTPX ASGITransport。每轮都准备有效预览和版本 1。记录数据库前后快照、业务差值、预览与确认关联、每张表摘要和外键异常。历史只保留轮次编号和摘要。每条请求保留动作、键、编号、状态、错误码、trace_id、规范化响应摘要和单调时间戳。输出不保存对话全文。
- recovery.py 只在临时库、实验包装器或独立子进程中注入故障。保存故障前、故障后与重试完成后的状态。checks.py 逐轮核对 HTTP 和数据库，metrics.py 分场景和并发量汇总，report.py 复用同一判分逻辑。summary.json 中 failures 对应原始轮次 id。
- 测试用人工变异覆盖重复申请、重复确认、错误数量、绑定、历史、快照、版本、回执、外键与部分写入，另检查分位数、吞吐量、无响应、缺失恢复结果和跨轮隔离。

## 竞争场景

| 场景 | 工作负载 | 每轮预期 |
|---|---|---|
| A | 同会话、预览、键和版本确认 | N 个 200 及同一份回执，申请、确认、预占和新轮次各 1 |
| B | 同预览不同键确认 | 1 个 200，余下 409 VERSION_CONFLICT |
| C | 同预览不同键，取消 floor(N/2) 个，其余确认 | 1 个 200，余下 409 VERSION_CONFLICT。确认胜则消费一次，取消胜则无业务写入 |
| D | N 个会话预览订单行 101 的最后一件 | 1 个 200，余下 409 PLAN_CHANGED，失败预览 invalid 并保存拒绝 |
| E | N 个会话和 N 个合成独立订单行 | N 个 200，各申请 1 件，分别核对预占 |

quick 为 2、5、10 各三轮。full 为 2、5、10、20、50 各二十轮。每轮同一进程、两个 FastAPI 实例，按索引交替分配。异步 Barrier 在客户端调度层释放任务，阻塞式服务由 AnyIO 工作线程执行，单轮不要求全部线程同时到达。屏障等待上限 15 秒，竞争批次 60 秒，清理等待 10 秒，外层异步轮次 120 秒。SQLite busy_timeout 为 5000 ms。超时为协作式保护，不能强行终止已进入本地代码的线程。

### 口径

- planned_rounds / completed_rounds 以计划轮次为分母。竞争轮所有响应齐全并取得最终快照才算完成。correct_rounds 还须所有判定通过，业务正确率为正确轮数除以计划轮数。异常及缺失不会提升正确率。
- planned_requests / completed_requests 以计划竞争请求为分母。有 HTTP 响应才计完成。准备会话、预览、初始化和 GET 不计入。successful_responses 为 HTTP 200，包含 A 的回放。expected_conflicts 按表中场景及错误码识别，其他 409 为 unexpected_conflicts。其余 HTTP 错误及无响应为 unexpected_errors。lock_timeouts 单独统计包装异常链中确认的 StoreTimeout，可与错误重叠。可用性看响应完成情况和系统错误数。
- duplicate_requests_created、duplicate_confirmations 以每轮允许的业务写入数为基准，按超额记录数与按订单行重复数取较大值再求和。excessive_reservations 统计超过预期增量或购买量的订单行次数，incorrect_reservations 包含少预占。每轮逐行比较。种子申请 9001、9002 单独留摘要。
- invalid_preview_bindings 按原预览逐条检查终态、不可变快照及消费关联。partial_transaction_writes 指最终写入组合不符或注入前后出现不应有的变化，按异常轮次计。incorrect_version_advances 统计会话版本不符次数及每轮历史编号集合不符次数。inconsistent_receipts 按回执内容、键集合、申请编号及准备回执的失败检查项计。foreign_key_violations 为检查返回的行数。这些指标可重叠，判分失败详情按轮次排查。
- 性能时钟采用 perf_counter_ns。单请求从发起 ASGI 请求到响应返回，包含线程排队。每轮 wall_ns 从最早请求发起到最后响应完成。批次吞吐量为该组完成请求总数除以该组各轮 wall_ns 之和换算的秒数。初始化、预览准备、事后快照及写盘均排除。成功、预期冲突和全部响应分别统计 mean、P50、P95、P99、max，分位数取升序第 ceil(p × n) 项，空样本为 null。报告中 RPS 始终是组内全部完成响应的吞吐量。
- entered 到 left 的最大重叠数表示同时进入仓储的工作线程数，含等锁者。begin 度量进入仓储到获得事务的时间，包含连接开销。SQLite 同时只有一个写者。进程内 ASGI 数据不能外推为 TCP 网络、真实模型或生产性能。

## 故障与恢复

fault 的 confirmation、request、reservation、used、consumed、session、turn、receipt 使用触发器在创建确认、创建申请、增加预占、确认变为 used、消费预览、更新会话、写入历史之后及插入回执之前中止。预期 503 STORE_UNAVAILABLE，并比较七表摘要与业务字段，要求原预览仍 active。lost 在服务提交后丢弃响应并模拟连接重置。对全部场景通过另一个应用用原键重试，检查最终唯一申请和回执，响应丢失场景另要求中间状态与最终状态相同。

process 使用父进程准备数据库和两个 spawn 子进程共享同一文件。子进程在 registered 登记完成、model 模型调用中、uncommitted 已增加预占但未提交、committed 已提交但未交回客户端这四点分别 os._exit(17)。新进程先首次读取数据库，再初始化应用、GET 恢复会话、重放准备回执并重试。late 让旧进程暂停在脚本模型内，新进程在租约到期后接管，释放旧进程后要求 LEASE_LOST 且数据库与胜者提交后完全一致。进程 join 与管道接收各有 30 秒上限，模型暂停上限 45 秒。

恢复组以每个注入场景为一轮，recovery_successes / recovery_failures 按计划轮次报告。completed_rounds 要求取齐规定的实验结果，包括预期断线。请求数另计能在进程中观测的注入、探测、重试、迟到请求，强制退出本身按 exitcode 计，准备请求不计。预期 503 和人为断线单列，非预期异常另计。db_ns 是重启首次连接和首次查询耗时，包含可能的 SQLite 恢复开销。app_ns 为仓储及应用初始化。retry_ns 为重试请求。restart_to_result_ns 另包含解释器启动、模块加载、读取、探测、重试及进程通信。lease_simulated_s 是模拟时间，实际不等待 90 秒。实验不涉及主机掉电、真实网络丢包或多主机部署。

## 本地实测记录

最终四次运行采用同一套源码，均为 dirty 工作区，源码摘要见各自 metadata.json。环境为 Apple M5、macOS 26.6.2 arm64、Python 3.14.7、SQLite 3.53.1、DELETE 日志、5000 ms busy_timeout、AnyIO 40 个线程令牌，未使用真实 LLM。单独查询芯片型号后在受限环境通过 RELIABILITY_CPU 传入。下表校验值针对原始轮次日志，重新运行会产生新编号与测量值。

|run_id|rounds.jsonl SHA-256|
|---|---|
|quick-591ba0c41bda|`610f46b57bda0b3b987ffd3d1f452809a21414558b5a79e9403794d0507198d6`|
|full-3f2235ac2c19|`513b3e27053a557f0ad2951745a59d5b4a4aefc960331199b1ef39d875c1ffbb`|
|fault-42b70e778386|`4e824da3acda54650f2e0b3f0fa8c79efa4f98b40e6a795759311dbe3f7ef34f`|
|process-e7129a831df1|`2155cc738d7c283c1103625612349aa36e0e3d153d52298adfa9a18d7f0b0eac`|

quick 45/45 轮，255 次响应，129 次成功和 126 次预期冲突。full 500/500 轮，8,700 次响应中 3,780 次成功、4,920 次预期冲突。没有非预期错误、锁超时、重复申请、重复确认、错误预占、无效绑定、部分写入、错误版本、回执不一致或外键异常。每个场景 100 轮，A/B/D 分别新增 100 笔申请，C 确认胜 54 次、取消胜 46 次，E 新增 1,740 笔。申请总增量、确认总增量和预占总增量均为 2,094。正式竞争批次合计 108.399 秒。

|场景|发起数|仓储峰值|P50 ms|P95 ms|P99 ms|请求/秒|
|---|---:|---:|---:|---:|---:|---:|
|A|2|2|1.55|2.18|2.39|905.05|
|A|5|5|4.81|24.11|24.18|259.88|
|A|10|10|12.68|70.20|99.95|125.06|
|A|20|20|17.91|161.16|219.04|121.01|
|A|50|40|33.74|376.33|587.59|106.95|
|B|2|2|1.94|2.54|5.64|844.34|
|B|5|5|2.89|23.83|24.07|287.28|
|B|10|10|7.84|70.08|100.65|145.30|
|B|20|20|16.61|157.94|217.76|130.35|
|B|50|40|32.24|241.01|382.02|142.86|
|C|2|2|1.94|2.25|2.91|898.63|
|C|5|5|4.77|23.97|24.09|265.22|
|C|10|10|10.53|99.42|130.25|121.21|
|C|20|20|17.28|157.91|165.22|125.16|
|C|50|40|32.86|273.13|381.32|133.53|
|D|2|2|2.27|2.54|2.94|787.10|
|D|5|5|5.43|24.28|24.39|203.80|
|D|10|10|25.35|130.62|162.14|75.36|
|D|20|20|69.56|477.50|584.98|44.84|
|D|50|40|72.39|892.19|1203.84|49.44|
|E|2|2|2.13|2.67|2.93|748.40|
|E|5|5|5.53|24.55|24.62|208.50|
|E|10|10|26.18|159.64|162.33|70.30|
|E|20|20|71.06|586.38|796.73|34.65|
|E|50|40|74.47|996.55|1208.72|45.76|

故障 9/9 轮恢复。8 次预期 503 均整体回滚，1 次预期断线发生在提交后，9 次重试全部 200。进程 5/5 轮恢复，包含四次退出及一次迟到拒绝。以下耗时各为单次观测，无法推断稳定分位数。

|位置|首次读库 ms|应用初始化 ms|重试 ms|模拟租约秒|
|---|---:|---:|---:|---:|
|registered|0.391|7.797|2.374|90|
|model|0.363|7.657|2.240|90|
|uncommitted|0.399|7.616|1.564|0|
|committed|0.401|7.589|0.685|0|
|late|0.390|7.727|2.152|90|

四组运行分别在独立临时目录中仅用三份原始文件重算，JSON 与 Markdown 均逐字节一致。初版四组运行另行保留，未合并计数。初版框架的人工变异失败见[缺陷台账](defect-ledger.md)。完整原始数据保留在本地忽略目录，分享实验时须单独附带日志和源码版本。

## 第二轮独立审查后的判分补充

独立审查提出三项漏检和源码副本兼容问题。AI 先用合成数据的临时副本建立反例，再修改判分器。失败证据见[缺陷台账 V2-D016 至 V2-D019](defect-ledger.md)。本轮保留原业务实现、数据库、实验场景与历史结果。

- 消息恢复以准备阶段的唯一会话和预览为参照，核对最终会话、轮次、操作、业务数据及预览关联。registered、model、late 的最终会话须为 idle、版本 2、无申请编号。轮次按会话和整数编号组成多重集合，必须恰好为 1、2。布尔值不能充当轮次。原 prepare 回执须保留，go 从 processing 到 succeeded。HTTP 路径动作 messages 对应数据库动作 message，响应摘要、trace_id、会话、键、状态和编号须一致。原预览仅允许状态改为 superseded 和更新记录时间。late 单独检查旧执行者失败且数据库保持胜者快照。缺失必要字段不得推断为合法空值。
- 订单数组按 [reserved_qty, purchased_qty] 保存。两项必须为整数。所有行的购买量保持原值，非目标预占增量为零。incorrect_reservations 现在也计购买量变化或数量格式错误。excessive_reservations 仍比较预期增量及购买上限。行集合差异计入 partial_transaction_writes。消息恢复仍核对整份订单数量快照。
- 计划、实际轮次各自的 id 必须唯一。按 id 关联后，严格核对 case、n、iteration 的值和类型。存在未记录轮次的请求、请求会话与预览不属于本轮准备数据、未知或重复编号均抛出 ValueError。没有原始记录和请求的计划轮次作为 missing 保留在失败分母中。
- 不带 .git 的源码副本记录 commit=null、dirty=null，两个值均为未知。不能由 null 推断工作区干净。源码 SHA-256 仍可逐文件核对。缺少 Git 元数据时不向上查找其他项目的仓库。
- 重放能检测上述字段间的不一致。若多份原始记录同时受到协调修改，仍需外部保存的 SHA-256 或其他独立证据。响应摘要用于相等性比较，不能从摘要还原完整响应正文。

新增反例与正常对照可通过 `python -B -m unittest tests.test_reliability_review -v` 单独运行。首次运行 36 个测试方法，含多组参数化场景，共记录 70 个断言失败、4 个错误。追加布尔轮次反例后，在修复前又复现三个子测试失败。最终新增 37 个方法，原有 260 项均保留。Python 3.12.14、3.14.7 均通过 297 项，另在无 .git 的独立副本通过 Python 3.14.7 全套。

上节四组历史数据在独立临时目录分别回放，原始汇总与 Markdown 均一致。历史记录的源码哈希继续标识当时的运行代码。下面的新运行采用修改后的源码，随机种子和规模保持不变。两次独立运行的竞争胜者及计时可以不同，不合并计算。

|新运行目录（位于 eval/reliability/results/）|rounds.jsonl SHA-256|
|---|---|
|quick-bc1a2cabfdb6|`ee0ddd266ac2cb36a4582891a700d537f7f5b1f952c82abec7cbaecc562fbd34`|
|full-ef6c1a28a35e|`42f3ac1425b2f712e3cc497ce69655e5863c8d9307e2498bb2920da41621812f`|
|fault-48e083b71fde|`cb8704b8760719cc3d1ee45928d88eb836dc95b33ceac87765b2382f326f6f42`|
|process-d1272c68b3a0|`0afca32dc6bb8d15400d21a236148e9337b3f909fd37ea101f34ab8ba0d408f6`|

四组新旧运行的 summary.totals 分别一致。Quick 45/45 轮，255 请求，129 成功、126 预期冲突。Full 500/500 轮，8,700 请求，3,780 成功、4,920 预期冲突，25 个场景与并发组合的 counts 全部一致。没有观察到非预期错误、锁超时、重复写入、错误预占、回执或外键异常。Fault 9/9 恢复（18 次尝试中 1 次预期断线），Process 5/5 恢复。

独立重跑中，Quick 的 C 场景确认胜出从 6 次变为 5 次，新增申请、确认、预占各从 84 降至 83。Full 的 C 场景确认胜出从 54 次变为 55 次，三项各从 2,094 增至 2,095。每轮仍只有一个胜者。Full 批次墙钟总和由 108.399 秒变为 113.636 秒。以上变化来自不同运行，旧数据本身重算的结果未变化。

对八组运行分别在临时目录只提供 metadata.json、rounds.jsonl、requests.jsonl，使用 --emit 重建的 JSON 和 Markdown 均与各自保存的文件逐字节一致。四组旧目录的 20 个文件前后 SHA-256 全部相同。四组新运行各记录 27 个与当前源码匹配的 SHA-256。
