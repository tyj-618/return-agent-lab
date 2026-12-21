# R06-B 原生异步 Agent

## 开发前设计记录

基准 b861366893db6748f9d3db1d7f85f7e02fc63d89。R06-A 中 POST messages 已是异步路由。FIFO 负责准入和等待超时，后台 driver 等待专用线程运行整个 SessionService.message。线程在推理期间占用一个执行槽，同时保留只读连接。登记 attempt 和加载历史先完成，模型等待期间无写事务。最后一次短写事务复核租约、版本、业务快照，更新会话与回执，ExecutionControl 在物理提交前裁决发布与撤销。迟到清理受 attempt_id 约束。

Agent.run 追加用户消息，按轮检查模型、工具和连续错误上限。每次模型尝试重建上下文并核算预算，SDK 将首个 choice 规范化，保留工具原始参数、解析错误和 usage。无工具时结束，否则依次执行整批、追加按 ID 配对的结果并维护计划。HTTP PreviewAgent 只允许三个只读工具，按商品行和数量保留首次成功方案、名称与时间。CLI 和历史评测保留同步四工具及完整历史。

设计选择是让同一个生成器保留循环局部变量，只交出模型请求和单个工具请求。两个驱动分别返回值或异常。相比手写状态枚举，重试、Trace、整批结束清理仍在原控制流中。代价是维护者需要理解生成器暂停点。HTTP 原生路径用独立任务等待异步模型，登记、历史、各工具、复核与提交分别调度为有界阻塞单元，连接只在所属线程存活。保留原仓储和一次性发布权。计时器撤销发布资格并结束 HTTP 等待，真实任务退出后才让出名额。

## 实际路径

```text
POST messages → Pydantic / identity → BoundedAgentExecutor.run → FIFO
  sync_threaded → 专用线程 → message → run → chat
  native_async  → 协程 → message_async → run_async → await model.chat
                     ↘ 有界线程池 → acquire / load_history / 各工具 / 复核 / commit
                     ↘ 独立清理线程 → fail(attempt_id)
两条路径 → Agent._steps + _call_model → PreviewAgent._execute
        → SessionService._result / _publish → 原仓储事务
```

- `Agent.run` 和 `PreviewAgent.run_async` 驱动同一生成器。ModelCall、ToolCall 标出 I/O 暂停点，驱动通过 send 送回结果或异常。_exchange 在原调用点重新抛错，重试、预算、工具参数检查、错误计数、Trace 和 usage 均复用。每个请求有独立 Agent。工具按原顺序逐个完成，结果和工具 ID 一一对应。当前轮全部工具结果保留，下一次尝试重新构建 R05 窗口。
- 异步 SDK 使用 OpenAI 1.109.1 的 AsyncOpenAI，实际 await completions.create。两个适配器共用 _options 与 _normalize，保留 text、finish_reason、usage、arguments_raw、非法参数的 parse_error。SDK 默认重试 0，普通 LLMError 由 Agent 最多重试 2 次。原生 SDK APITimeoutError 单独映射到 504。同步客户端沿用原来的 SDK 错误重试路径。错误仅带异常类型和整数状态码。测试只用模拟 SDK。
- 默认无密钥。工厂参数 async_model_factory 是同步无参构造器，在 lifespan 所在循环创建异步实例。应用排空后等待其异步 close。外部 async_model 由调用者关闭。使用 ASGITransport 时显式进入 app.router.lifespan_context(app) 才会运行工厂。内建脚本和外部注入可直接测试。AsyncLLMClient 在构造、使用、关闭时绑定同一事件循环，每个应用实例有自己的调度器。自定义客户端须支持并发，不可跨不兼容事件循环共享。
- 同步模式保留整轮连接。原生模式只有工具工作单元拿到显式 connection，每次在工作线程内打开、启用 query_only、查询、关闭。最终复核另开只读连接。文件库可以在两次读取之间改变，因此仍保留首次商品名称、plan_hash、policy_version、时间及提交前、写事务内、正式确认三次复核。内存演示每次重建相同只读种子。数据库结构与退货规则未变。

## 资源、时限和取消

默认 8 个 Agent 槽、16 个 FIFO 等待位、排队上限 2 秒、请求 60 秒、单次模型 30 秒。blocking_workers 默认等于槽数。每个已准入原生 Agent 至多有一个模型子任务或一个普通阻塞单元。每个进程的每个应用实例独立计数。同步模式池线程少于槽数时，提交到池内等待的工作仍占槽。原生模式的清理另有 1 个线程，撤销和异常清理均按 attempt_id 条件更新，可重复执行。同步兼容模式沿用独立默认执行器清理。健康检查、创建、读取和正式动作走框架原同步路由。

从消息执行器入口起使用单调时钟，排队和前序工作消耗同一预算。上下文、重试、工具、模型和最终提交均有检查点，局部截止时间只能缩短总时限。调用前取剩余请求、Agent 和单次上限的最小值，等于截止时间算超时。模型计时不含窗口构建。HTTP 等待由独立 Future 和计时器结束，避免 wait_for 等待不配合的模型完成取消。直接在 HTTP 之外调用 run_async 且不传 control 时仅用 asyncio.timeout 合作式取消，不具备 HTTP 的准入与撤销保护。

|事件|处理|
|---|---|
|拒绝或排队超时|503 AGENT_BUSY 或 QUEUE_TIMEOUT，未登记|
|调用方任务取消|保留 CancelledError，移除排队者或撤销运行者，尝试取消模型子任务|
|总时限、局部时限、单次模型超时|504 MODEL_TIMEOUT，计时器无需等待迟到模型|
|模型自行抛出取消|清理后 503 AGENT_UNAVAILABLE，按原键可重试|
|调度 driver 取消|撤销、503，继续跟踪实际任务及异常|
|SQLite 工作已经启动|不跨线程关闭连接，等待工作退出，登记竞态下再次清理|
|旧租约或同会话竞争|409 LEASE_LOST 或 SESSION_BUSY，旧 attempt 不得清理新持有者|
|关闭|拒绝新消息，唤醒等待者，撤销未发布工作，原生模式排空后关池和自建客户端|

撤销与发布复用一次性锁。撤销先发生时事务回滚。发布先发生时即便调用方已取消，物理提交成功仍可重放，提交失败则回滚并清理。槽位持续到后台工作实际结束。单次取消不能强制中断同步线程或永久吞掉取消的模型，后者会延迟关闭。SQLite 锁等待、事件循环长时间被占用、同步上下文计算和阻塞的第三方回调都会影响时限精度。未监听真实 TCP 断连，无动态续租。异常释放失败仍依赖 UTC 租约恢复。

## 验证与实验

开发环境为 macOS arm64、Python 3.12.14 / 3.14.7、FastAPI 0.168.0、Pydantic 2.14.4、HTTPX 0.28.1、Uvicorn 0.56.0。首轮 20 项测试在新增接口前报缺失 run_async、AsyncLLMClient 和工厂参数，实验测试起初报缺失 eval.async_eval。原 374 项加 35 项，两版均 409/409。差分测试对相同脚本核对停止原因、调用与参数、工具关联、上下文、Trace、回复、业务拒绝、结构化预览、持久化轮次及状态。另有假时钟、取消屏障、同键恢复、物理提交失败、并行只读工具和跨实例租约接管测试。

[正式对比记录](async-experiment.json)使用 Python 3.14.7、SQLite 3.53.1、ASGITransport 和临时文件库。每种模式单独预热 4 请求，正式 A、B 组各规模交替顺序运行 5 次。每请求相同输入、两个模拟模型调用各等待 25 ms、中间一次 query_orders、相同工具 ID 和上下文摘要。共 770 次正常比较请求，全部成功，无重试、拒绝或超时。两边均 8 槽、32 等待位、排队 10 秒、请求 30 秒、单次 10 秒。A 组 8 个普通阻塞线程，B 组 2 个，清理和框架路由另计。

|组 / 请求数|模式|成功|累计秒|成功/秒|模型峰值|等待线程峰值|DB 线程峰值|请求 P50 / P95 / P99 ms|排队 P95 ms|
|---|---|---:|---:|---:|---:|---:|---:|---|---:|
|A / 1|sync_threaded|5|0.317047|15.77|1|1|1|63.674 / 64.511 / 64.511|0.003|
|A / 1|native_async|5|0.282752|17.68|1|0|1|56.621 / 56.929 / 56.929|0.003|
|A / 4|sync_threaded|20|0.367668|54.4|4|4|4|64.504 / 74.534 / 74.792|0.003|
|A / 4|native_async|20|0.330085|60.59|4|0|4|59.053 / 65.906 / 65.94|0.004|
|A / 8|sync_threaded|40|0.803087|49.81|7|7|8|77.91 / 159.659 / 193.413|0.003|
|A / 8|native_async|40|0.530678|75.38|8|0|8|67.234 / 121.269 / 122.72|0.004|
|A / 16|sync_threaded|80|0.890549|89.83|8|8|8|128.05 / 164.661 / 200.101|101.126|
|A / 16|native_async|80|0.813153|98.38|8|0|8|111.199 / 164.164 / 169.552|107.15|
|A / 32|sync_threaded|160|1.508272|106.08|8|8|8|188.05 / 281.154 / 312.679|218.423|
|A / 32|native_async|160|1.343737|119.07|8|0|8|165.623 / 257.332 / 273.583|200.622|
|B / 16|sync_threaded|80|2.64218|30.28|2|2|2|269.966 / 521.417 / 536.074|253.582|
|B / 16|native_async|80|0.689438|116.04|8|0|2|85.684 / 136.186 / 140.057|69.804|

每轮首个请求开始至最后响应结束为墙钟区间，成功总数除以累计区间得到成功吞吐。逐请求 start、end 和工作区间均为相对纳秒。合并五轮样本，分位数按升序第 ceil(p×N) 个值。queue_wait_ms 只含准入排队，未计算线程池内部等待。model、db、cleanup 的四列分别是线程标识、开始、结束、请求下标。清理下标为空。对区间端点扫描，统计重叠调用和同时忙碌的不同线程。模型等待线程排除事件循环线程。DB 包括仓储操作及工具查询区间，不含探针、清理、只读连接初始化及单独的回复复核。cleanup 单列。before、after 与请求 ID、键、动作、trace_id、响应摘要用于回执重建、业务数量、版本、轮次和外键核验。

B 组实测相同两个阻塞线程下，模型峰值 2 与 8。A 组 16 请求时原生模式排队 P95 反而更高，响应 P95 接近。结果受种子数据、文件锁、调度与短样本波动影响，不推断真实网络、付费模型吞吐、任务成功率或成本。

C 组两种模式各执行合作取消、忽略取消后迟到、总预算 0.5 秒超时。同步合作依赖显式停止信号，异步使用 Task.cancel。四次取消、两次超时均无成功回执或业务改变，迟到时仍占槽，最终全部排空。D 组各 4 个请求同时等待时，健康检查、独立会话读取均 200，4 次事件循环心跳全部落在等待区间。共 68 个正式批次、784 次请求。回放重算计时、峰值、输入一致性、工作顺序、数据库副作用和探针；重跑时随机 ID 和耗时会变化。

## 历史回归与来源

- 固定流程明细与 20261019-200123-baseline.json 一致，9/10，C02 保持原行为。R05 JSON 逐字节相同。
- [同步容量复跑](r06b-sync-experiment.json) 8 组 87 请求，33 成功、49 拒绝、1 会话冲突、2 排队超时、1 执行超时、1 取消。
- R07 仍跑默认同步路径。quick-b8ccfe2532f6 为 45/45 轮，255 请求。fault-322e5fd5d007 为 9/9 恢复，18 次计划中有 1 次预期断线。process-ffecd60032e4 为 5/5 恢复。full-4aea9d92be68 为 500/500 轮，8700 请求，3780 成功、4920 预期冲突，申请、确认、预占各增 2094。无异常冲突、锁超时或不变量失败。
- 历史同步实验及 quick-2662b7c3509e、fault-8c06aee1fa48、process-c804c96d27fa、full-5be0148daf36 的 136 项 SHA-256 对照基准 Git 内容。新同步容量与 R07 共 136 项对照工作区，异步实验另有 25 项。新 R07 元数据保留基准 commit 和 dirty=true。旧数据未回填。原 141 文件逐项比对保持一致。

## V2-D030 复核与 SDK 兼容性

在两种模式下，SDK 内部重试默认均为 0。下列结果使用真实应用工厂、文件 SQLite、模拟的 OpenAI SDK 和可控单调时钟。默认 Agent 允许额外重试两次。

|触发条件|sync_threaded|native_async|
|---|---|---|
|请求仍有预算，SDK 每次立即抛出 APITimeoutError|LLMError，3 次调用，503 AGENT_UNAVAILABLE|TimeoutError，1 次调用，504 MODEL_TIMEOUT|
|首次调用抛出同一异常时恰好达到服务端总截止时间|1 次，504 MODEL_TIMEOUT|1 次，504 MODEL_TIMEOUT|

第一行保留同步兼容行为。第二行由请求时间预算阻止重试。服务端先到期也可能在尚未调用模型时结束请求。以上测试核验已有有效预览、版本、历史、成功回执和业务数据不变，失败操作无租约和成功响应，原成功键可重放。

新判分器在每批内按物理线程检查半开区间。同步模型等待和数据库工作共享检查，原生模型协程等待不占普通工作线程。清理仍单列。组内其他轮次的正确峰值不能替代逐批验证。原 409 项测试保留，新增 7 项线程检查和 3 项 SDK HTTP 测试，两版 Python 各 419/419。

[修复前记录](async-experiment.json)与[修复后一次完整复跑](async-experiment-d030.json)各 68 批、784 次请求，均为 778 成功、4 取消和 2 次预期超时。每份 3905 个普通阻塞区间均无同线程重叠。每份的 25 个来源哈希独立核验，唯一变化为 eval/async_eval.py。旧数据仍保留原始 SHA-256。R06-A 与 R07 的源码清单不含此文件，沿用原结果回放。新旧八组 R07 报告均逐字节复现。

|每秒成功请求|旧同步|旧原生|新同步|新原生|
|---|---:|---:|---:|---:|
|A / 1|15.77|17.68|15.56|17.61|
|A / 4|54.40|60.59|55.36|60.93|
|A / 8|49.81|75.38|53.91|70.00|
|A / 16|89.83|98.38|78.68|94.47|
|A / 32|106.08|119.07|99.45|117.68|
|B / 16|30.28|116.04|29.90|117.25|

B 组两次运行均为两个普通阻塞线程，同步与原生模型并发峰值分别为 2、8。仅判分发生变化，吞吐波动不能归因为服务性能变化。

旧记录直接用新 CLI 的 --replay 会触发来源不匹配。以下命令在临时目录还原旧源码并核对哈希，使用当前判分器重算旧汇总。新记录使用下节的 CLI 命令。

```bash
python -B - <<'PY'
import hashlib, json, subprocess, tempfile
from pathlib import Path
from eval.async_eval import replay, sources
old = json.loads(Path('docs/v2/async-experiment.json').read_bytes())
with tempfile.TemporaryDirectory() as folder:
    original = Path(folder)/'async_eval.py'
    subprocess.run(['patch', '-s', '-o', str(original), 'eval/async_eval.py'],
                   input=Path('docs/v2/async-eval-before-d030.patch').read_bytes(), check=True)
    hashes = sources()
    hashes['eval/async_eval.py'] = hashlib.sha256(original.read_bytes()).hexdigest()
    assert hashes == old['sha256']
    assert replay(old) == old['summary']
    print('Original source and replay verified')
PY
```

## 离线运行与复算

按 [API 文档](api.md) 安装依赖。以下命令在仓库根目录执行，启动后用另一终端发送示例请求。默认同步模式只需将 create_native_app 换为 create_app。

```bash
python -m uvicorn return_agent.api:create_native_app --factory --host 127.0.0.1 --port 8000 --workers 1
```

```bash
base=http://127.0.0.1:8000/v1/sessions
sid=$(curl -fsS -H 'Content-Type: application/json' -d '{}' "$base" | python -c 'import json,sys; print(json.load(sys.stdin)["session_id"])')
curl -fsS -H 'Content-Type: application/json' -H 'Idempotency-Key: local-1' \
  -d '{"text":"我想退一件蓝色短袖","expected_version":0}' "$base/$sid/messages"
```

```bash
python -B -m unittest discover -s tests -t .
python -B -m eval.context_eval | cmp - docs/v2/context-experiment.json
python -B -m eval.async_eval --replay docs/v2/async-experiment-d030.json
out=$(mktemp -d)
python -B -m eval.async_eval > "$out/async.json"
python -B -m eval.async_eval --replay "$out/async.json"
python -B -m eval.execution_eval > "$out/sync.json"
for id in quick-b8ccfe2532f6 fault-322e5fd5d007 process-ffecd60032e4 full-4aea9d92be68; do
  python -B -m eval.reliability.report "eval/reliability/results/$id"
done
for mode in quick fault process full; do python -B -m eval.reliability.runner "$mode"; done
python -B - <<'PY'
import json
from pathlib import Path
from eval.run_eval import CASES, run_case
rows = [run_case(c, 'offline', baseline=True) for c in CASES]
assert rows == json.loads(Path('eval/results/20261019-200123-baseline.json').read_text())['results']
print([r['id'] for r in rows if not r['passed']])
PY
```

## 独立审查打包

在本次未提交的工作区运行。只取基准已跟踪路径、列出的新增成果和各轮可靠性数据。另存基准源码用于无 Git 环境中的历史哈希校验。压缩包不含本地任务书、.env、数据库、虚拟环境或 Git 凭据。基准副本仅供核验。解压后在 return-agent-lab 目录运行测试。

```bash
python -B - <<'PY'
import hashlib, json, subprocess, tempfile, zipfile
from pathlib import Path

base = 'b861366893db6748f9d3db1d7f85f7e02fc63d89'
def git(*args):
    return subprocess.check_output(['git', *args])

paths = set(git('ls-tree', '-r', '--name-only', base).decode().splitlines())
paths.update('''docs/v2/native-async-agent.md docs/v2/async-experiment.json
docs/v2/async-experiment-d030.json docs/v2/async-eval-before-d030.patch
docs/v2/r06b-sync-experiment.json eval/async_eval.py tests/test_async_agent.py
tests/test_async_api.py tests/test_async_llm.py tests/test_async_eval.py'''.split())
for name in ('metadata.json', 'requests.jsonl', 'rounds.jsonl', 'summary.json', 'report.md'):
    paths.update(str(p) for p in Path('eval/reliability/results').glob('*/'+name))
out = Path(tempfile.mkdtemp())/'r06b-review.zip'
manifest = {}
with zipfile.ZipFile(out, 'x', zipfile.ZIP_DEFLATED) as z:
    def put(name, data):
        z.writestr(name, data)
        manifest[name] = hashlib.sha256(data).hexdigest()
    for name in sorted(paths):
        p = Path(name)
        assert not p.is_symlink() and p.name != '.env' and p.suffix not in ('.db', '.sqlite', '.pyc')
        put('return-agent-lab/'+name, p.read_bytes())
        if name.startswith(('return_agent/', 'eval/reliability/','eval/execution_eval.py')) and p.suffix in ('.py','.sql'):
            put('baseline/'+name, git('show', base+':'+name))
    original = out.parent/'async_eval.py'
    subprocess.run(['patch', '-s', '-o', str(original), 'eval/async_eval.py'],
                   input=Path('docs/v2/async-eval-before-d030.patch').read_bytes(), check=True)
    old = json.loads(Path('docs/v2/async-experiment.json').read_bytes())
    assert hashlib.sha256(original.read_bytes()).hexdigest() == old['sha256']['eval/async_eval.py']
    put('before-d030/eval/async_eval.py', original.read_bytes())
    z.writestr('sha256.json', json.dumps(manifest, indent=2))
print(out)
PY
```
