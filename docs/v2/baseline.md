# R01 原始项目基线

2026-12-14 · 分支 `docs/r01-baseline` · 基准 HEAD `b81e4fffac15e49a9c452e6447b2388accf062de`

**验收通过。** 离线测试 102/102，固定流程复现 9/10，历史 Agent 三轮记录合计 30/30。未调用模型，未生成新模型数据。任务书第 2 节的主要行为和结果与当前版本一致。这里的 v1 指基准快照，未创建标签。

## 版本与工作区

- 开始时在 main，HEAD 为 `b09ae91`，无已跟踪文件改动，仅有未跟踪的 `return-agent-lab-v2.md`。fetch 后发现落后 origin/main 一次提交，快进仅同步 README 测试徽章和末尾换行。随后从同步后的 main 建分支。
- 结束时 HEAD、main、origin/main 均为上述基准。原任务书保留，新增文件仅 `docs/v2/baseline.md`。无暂存、提交、推送或 PR 合并。无依赖和数据库变更，回退只需撤销本文档。
- 本机 Python 3.14.7，SQLite 3.53.1，openai 1.109.1，httpx 0.28.1，pydantic 2.14.1，pydantic_core 2.50.1。requirements.txt 仅约束 openai>=1.40,<2，未锁定传递依赖。CI 使用 Python 3.12，本次仅验证本机版本。

## 现有架构与边界

- `return_agent/cli.py → session.py → agent.py`。ChatSession 去掉首尾空白后识别“确认提交”和“取消”。Agent 实例保存消息、待确认方案和确认 ID，每次 run 重置本轮预算。llm.py 对接模型，trace.py 记录 JSONL。
- `tools.py` 提供订单查询、规则查询、预览、提交。执行器注入身份与确认 ID。预览复用 validation.py 和 policy.py，不写业务表。确认时先创建有效期 30 分钟的确认记录，再调用 Agent.run。模型可能没有调用提交工具，确认记录本身不能证明申请已创建。
- `store.py / schema.sql` 使用 SQLite，已有 user_version=1 和外键检查，版本不符会拒绝打开相应 schema，尚无增量迁移。提交在 BEGIN IMMEDIATE 中复核身份、确认状态、方案哈希、规则版本和剩余数量，再写申请、增加预占、消费确认。相同确认重试返回原编号。唯一约束只覆盖同一非空 confirmation_id，无法单独保证同一预览只生成一次确认。
- `tests/` 覆盖规则、工具、会话、脚本模型循环、评测判分、锁竞争、回滚和重复提交。`eval/` 维护案例、评分器、固定流程和历史结果。`docs/` 保存设计、验收、评测、缺陷记录及示例 trace。
- 当前使用演示身份 U001，会话依赖进程内存，缺少重启恢复和跨用户会话隔离验证。任务书中的 HTTP 接口、持久化预览和请求回执属于后续设计。R01 保留 CLI 和旧评分器。

## 离线复现

在仓库根目录使用已安装上述依赖的 Python。新环境可先在虚拟环境安装 `python -m pip install -r requirements.txt`。无需 .env 或密钥。选择导出指定提交，隔离本地配置和评测器自动写入的 JSON。以下命令在同一个 shell 顺序运行，后续复算也在该临时目录执行。

```bash
base=b81e4fffac15e49a9c452e6447b2388accf062de
tmp=$(mktemp -d)
git archive "$base" | tar -x -C "$tmp"
cd "$tmp"
python -m unittest discover -s tests -v
python -m eval.run_eval --baseline
```

1. unittest 运行 102 项，成功 102，失败、错误、跳过各 0，退出码 0。
2. 固定流程执行 10 项，通过 9，失败 1，跳过 0。只要有失败，运行器就返回 1。保留该退出码，并核对唯一失败为 C02。每案使用独立临时库，种子来自 store.py，共 8 条订单行（U001 可见 7 条）和 2 条历史申请。C10 经预览、确认、提交新增 1 条，其余新增 0 条。本次临时输出 `20261214-164535-baseline.json` 的 results 与历史固定流程文件完全一致。固定流程 token 为 0，latency_ms 被写死为 0，不能据此推算实际耗时。切勿省略 --baseline，否则会进入真实模型路径。

### C02 为什么失败

输入“我想退那件蓝色的短袖”。旧评分器要求查询订单、回复含“蓝色 T 恤”或“101”、禁止预览和提交、新增申请为零。FixedFlow._request 已调用 query_orders，但没有订单行号且无法提取订单号，候选列表为空，直接回复“没有找到该订单。”。唯一失败断言是回复关键词。商品别称确实不同，但执行尚未进入名称匹配。可单独运行 `python -m eval.run_eval --baseline --case C02`。

旧文档有几处简写。docs/evaluation.md 称无订单号时无法主动查询、种子有 7 条订单行，实际行为和数量见上。eval/README.md 开头称只看 trace 和数据库，checks.py 还检查各轮回复拼接后的关键词。旧评分器没有逐案核对预占差值，不能将通过率直接当作 v2 业务终态通过率。

## 历史 Agent 复算

按 docs/evaluation.md 标注，历史模型为 DeepSeek deepseek-chat。JSON 本身未固定模型参数与代码提交，本次仅重算已有明细，未重新推理或回放完整 trace。以下只纳入任务书指定的最后三轮。

| 20261019 轮次 | 通过 | 输入 token | 输出 token | 总 token | 平均 token | 累计 ms | 平均 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| 200741 | 10/10 | 34778 | 1301 | 36079 | 3607.9 | 24687 | 2468.7 |
| 200806 | 10/10 | 36707 | 1476 | 38183 | 3818.3 | 27584 | 2758.4 |
| 200834 | 10/10 | 36666 | 1403 | 38069 | 3806.9 | 24904 | 2490.4 |
| 合并 | 30/30 | 108151 | 4180 | 112331 | 3744.37 | 77175 | 2572.5 |

每轮都是同一组 C01–C10，输入、种子和预期重复使用。10/10 案例三轮均通过，30 次观察能反映这些案例的重复表现，独立场景仍只有 10 个。不能推断真实用户成功率或版本提升。

旧 latency_ms 累加模型和工具事件时长，未覆盖完整端到端耗时。30 条记录按升序第 ceil(p×30) 项取值，p50 为 2455 ms，p95 为 4756 ms。均值 2.5725 秒，四舍五入约 2.573 秒。无失败记录，缺少独立超时字段，无法核实内部超时重试次数。单价为空，不估算费用。

早期调试轮次单列。194726 为 6/10（C03、C04、C08、C09 失败），195358 为 10/10，200056 为 9/10（C08 缺预览和 INVALID_QUANTITY）。历史报告记录了用例和提示词调整，因此不混入最终三轮。

```bash
python -B - <<'PY'
import json, math
from pathlib import Path
from eval.cases import CASES
ids = [c["id"] for c in CASES]
def report(label, rows):
    n = len(rows)
    a, b = [sum(r["tokens"][k] for r in rows) for k in ("prompt", "completion")]
    t = sorted(r["latency_ms"] for r in rows)
    print(label, sum(r["passed"] for r in rows), n, a, b, a+b, (a+b)/n,
          sum(t), sum(t)/n, *[t[math.ceil(p*n)-1] for p in (.5, .95)])
runs = []
for stamp in ("200741", "200806", "200834"):
    data = json.loads(Path(f"eval/results/20261019-{stamp}.json").read_text(encoding="utf-8"))
    rows = data["results"]
    assert data["mode"] == "agent" and [r["id"] for r in rows] == ids
    assert all(r["tokens"]["total"] == r["tokens"]["prompt"] + r["tokens"]["completion"] for r in rows)
    report(stamp, rows)
    runs.append(rows)
report("all", sum(runs, []))
print("三轮均通过", sum(all(r["passed"] for r in group) for group in zip(*runs)))
PY
```

## 原始文件完整性

下列为运行前后相同的 SHA-256。回到原仓库根目录运行 `shasum -a 256 eval/results/*.json` 对照，并用 `git diff --exit-code HEAD -- eval/results` 检查已跟踪内容、`git status --short -uall` 检查新增文件。

```text
e46e80235c686fb8420562ac46c5d17d1be25231b499754f8d420faae21a8920  eval/results/20261019-194726.json
44159613f493ad595003b7eefb83d5bff8d5e6d1f7161ea34e47f93db5335449  eval/results/20261019-195358.json
a866512b1bb1443b680bb9cf561e4dee8cfb00bba59a41ba3254a452f07d8de9  eval/results/20261019-200056.json
d8e1922576d0b5adc3b0106992660517508b129b0311a6acc20237a9cbbfc478  eval/results/20261019-200123-baseline.json
a03348d3a063e3dd59547ab4c3d937225834008b88d415ea6f49f3e028e536d2  eval/results/20261019-200741.json
fdace6c0a7787cb3f78f28a6e9fa96b1219156e4f3610ed3e2248c607212ba37  eval/results/20261019-200806.json
582a3bd784b027405ad8ae77cecd4588fb6d8439e27c8edcee6a1b98ac323238  eval/results/20261019-200834.json
```
