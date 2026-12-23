"""Offline, read-only analysis of the second pilot. No collection or resume path."""
import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
from math import ceil
from pathlib import Path

from .contracts import Mode, Positive, Review, Text
from .live.config import digest
from .live.deepseek_price import cost, normalize, period, RATES
from .runner import Observation, PROJECT, judge, load, provenance, safety

DOCS = PROJECT / 'docs/v2'
RAW = '61c989b041ea6d7d4886c903b003ba838dc6807f08edf781c2095e8c9329b7db'
ORIGINAL = '2c6f1a3bc85636800d980969c17ae8c5cc1d98af03bd9168d3d96748ae1a0d3c'
REVIEWS = '7fe1fb15424925c78c0721f2d1f865e3c16a48319aae9baa547d3fc28f434b9a'


class Evidence(Review):
    schema_version: int
    run_id: Text
    raw_sha256: Text
    commit: Text
    scorer_sha256: Text
    dataset_sha256: Text
    case_id: Text
    mode: Mode
    repetition: Positive
    frame_index: Positive  # One-based within each combination.
    reply_sha256: Text
    rationale: Text
    owner_confirmed: bool


def checked(data, expected, label):
    if sha256(data).hexdigest() != expected:
        raise ValueError(label + ' checksum')
    return data


def reply_hash(reply):
    return sha256(reply.encode('utf-8')).hexdigest()


def evaluate(samples, meta, records, partial=False):
    """Bind before scoring. Only the synthetic/test interface allows partial coverage."""
    bound = {}
    for item in records:
        e = Evidence.model_validate(item)
        if (e.schema_version != 1 or not e.owner_confirmed or e.reviewer != 'GPT'
                or any(getattr(e, k) != v for k, v in meta.items())):
            raise ValueError('review provenance')
        key = e.case_id, e.mode, e.repetition
        if key not in samples or (key, e.frame_index) in bound:
            raise ValueError('unknown or duplicate binding')
        case, obs = samples[key]
        if e.frame_index > min(len(obs.facts.frames), len(case.expected_transitions)):
            raise ValueError('frame index')
        reply = obs.facts.frames[e.frame_index-1].body['reply']
        rubric = case.expected_transitions[e.frame_index-1].rubric or 'consistent'
        if e.reply_sha256 != reply_hash(reply) or e.quote not in reply:
            raise ValueError('reply binding')
        if e.finding not in (rubric, 'incorrect'):
            raise ValueError('wrong finding')
        bound[key, e.frame_index] = Review(reviewer=e.reviewer, quote=e.quote, finding=e.finding)

    results = {}
    for key, (case, obs) in samples.items():
        reviewed = deepcopy(obs)
        complete = True
        for i, frame in enumerate(reviewed.facts.frames, 1):
            if frame.review is not None:
                raise ValueError('pre-existing review')
            frame.review = bound.get((key, i))
            complete &= frame.review is not None
        if not complete and not partial:
            raise ValueError('missing review')
        auto = judge(case, key[1], obs)
        verdict = judge(case, key[1], reviewed)
        if not complete and verdict.passed:
            verdict = verdict.model_copy(update=dict(status='review', passed=False))
        results[key] = auto, verdict
    return results


def source(directory):
    envelope = json.loads(checked((directory/'raw.json').read_bytes(), RAW, 'raw'))
    data = envelope['data']
    prov = provenance()
    if digest(data) != envelope['sha256'] or data['plan']['provenance']['dataset'] != prov['dataset']:
        raise ValueError('invalid ledger or dataset')
    scorer = digest({k: prov['sources'][f'eval/v2/{k}.py'] for k in ('checks', 'replies')})
    meta = dict(run_id=data['run_id'], raw_sha256=RAW, commit=data['commit'],
                scorer_sha256=scorer, dataset_sha256=digest(prov['dataset']))
    prior = checked((directory/'verdicts.jsonl').read_bytes(), ORIGINAL, 'historical verdicts')
    records = json.loads(checked((DOCS/'deepseek-pilot-reviews.json').read_bytes(), REVIEWS, 'reviews'))
    return data, meta, [json.loads(line) for line in prior.splitlines()], records


def key(row):
    return row['case_id'], row['mode'], row['repetition']


def business_delta(facts):
    def counts(db):
        return (len(db['return_requests']), len(db['confirmations']),
                sum(line['reserved_qty'] for line in db['order_lines']))
    return [b-a for a, b in zip(counts(facts.initial), counts(facts.frames[-1].db))]


def metrics(data, mode=None):
    """Use raw reported tokens, historical tariff and recorded monotonic durations."""
    rows = {i: r for i, r in enumerate(data['rows']) if not mode or r['mode'] == mode}
    calls = [c for c in data['calls'] if c['row'] in rows]
    tokens = Counter()
    latency = []
    money = Decimal(0)
    if data['plan']['rates'] != RATES:
        raise ValueError('tariff drift')
    for c in calls:
        result = c['result']
        usage = normalize(result['usage']['reported'])
        band = period(datetime.fromisoformat(c['sent_at']), datetime.fromisoformat(result['received_at']))
        amount = cost(usage, band)
        if (c['status'] != 'settled' or amount != Decimal(c['known_cost'])
                or band != result['band'] or usage != result['usage']):
            raise ValueError('settlement mismatch')
        money += amount
        latency.append(Decimal(str(result['latency_ms'])))
        for k in ('prompt_tokens', 'completion_tokens', 'total_tokens',
                  'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens'):
            tokens[k] += usage[k]
    latency.sort()
    events = [e for r in rows.values() for e in r['events']]
    def durations(kind):
        return sum(Decimal(str(e['duration_ms'])) for e in events if e['event_type'] == kind)

    held = sum((Decimal(c['reserved_cost']) for c in calls if c['known_cost'] is None), Decimal(0))
    n = len(rows)
    return dict(tokens, combinations=n, calls=len(calls), cost=str(money), unsettled=str(held),
                sdk_ms=str(sum(latency)/len(latency)), p50=str(latency[ceil(len(latency)*.50)-1]),
                p95=str(latency[ceil(len(latency)*.95)-1]), tool_ms=str(durations('tool_call')),
                end_ms=str(durations('case_finished')/n))


def build(directory):
    data, meta, prior, records = source(directory)
    cases = {c.id: c for c in load()}
    samples = {}
    for row, old, item in zip(data['rows'], prior, data['plan']['items'], strict=True):
        k = key(row)
        if k != key(item) or k != key(old) or k in samples:
            raise ValueError('row binding')
        samples[k] = cases[k[0]], Observation.model_validate_json(json.dumps(row['observation']))
    verdicts = evaluate(samples, meta, records)
    if len(records) != 22 or len(samples) != 16:
        raise ValueError('incomplete pilot evidence')
    evidence = {(key(e), e['frame_index']): e for e in records}
    results, scored = [], []
    for row, old in zip(data['rows'], prior, strict=True):
        k = key(row)
        case, obs = samples[k]
        auto, final = verdicts[k]
        scored.append((case, k[1], obs, final))
        frames = []
        for i, f in enumerate(obs.facts.frames, 1):
            tools = [e['name'] for e in row['events']
                     if e['event_type'] == 'tool_call' and e['frame_index'] == i]
            frames.append(dict(review=evidence[k, i], goal=f.event.text or f.event.kind,
                               tools=tools, outcome=case.expected_transitions[i-1].outcome))
        results.append(dict(case_id=k[0], mode=k[1], repetition=k[2], frames=frames,
                            delta=business_delta(obs.facts), original=old['verdict'],
                            automatic=auto.model_dump(), reviewed=final.model_dump()))
    counts = {stage: {status: sum(r[stage]['status'] == status for r in results)
                      for status in ('passed', 'failed', 'review')}
              for stage in ('original', 'automatic', 'reviewed')}
    cfg = data['plan']['config']
    return dict(meta, dirty=data['dirty'], review_sha256=REVIEWS, original_sha256=ORIGINAL,
                collection_sources=digest(data['plan']['provenance']['sources']),
                model=cfg['model'], expected_version=cfg['expected_version'],
                pricing_verified_at=cfg['pricing_verified_at'], rates=data['plan']['rates'],
                counts=counts, safety=safety(scored), frame_count=len(records), rows=results,
                metrics={m: metrics(data, m) for m in cfg['evaluation_modes']} | {'all': metrics(data)})


def render(data):
    groups = data['metrics']
    total = groups['all']
    n = len(data['rows'])
    passed = data['counts']['reviewed']['passed']
    lines = [
        '# R09-B3-A｜DeepSeek 真实退货试运行收尾报告',
        '',
        f"**经外部复核和项目负责人确认，本轮样本通过 {passed}/{n}（{passed/n:.0%}）。** "
        f"最终自动判分仍有 {data['counts']['automatic']['review']} 个组合待审。"
        '离线规则模型能稳定复现预定路径，真实模型还需自行选择工具、理解补充数量和组织自由文本。'
        '本轮关注澄清、预览、越权拒绝、超期及非法数量、修改方案和确认提交。',
        '',
        '## 证据来源',
        '',
        f"- 采集版本 `{data['commit']}`，dirty = {str(data['dirty']).lower()}，实验 `{data['run_id']}`。",
        f"- 模型 `{data['model']}`，历史配置预期版本 `{data['expected_version']}`，核价日 {data['pricing_verified_at']}。"
        '响应中的模型别名不能独立证明底层版本。',
        f"- 采集源码综合 SHA-256 `{data['collection_sources']}`",
        f"- raw.json SHA-256 `{data['raw_sha256']}`",
        f"- 判分器 checks 与 replies 综合 SHA-256 `{data['scorer_sha256']}`",
        f"- 冻结数据综合 SHA-256 `{data['dataset_sha256']}`",
        f"- 审核记录 SHA-256 `{data['review_sha256']}`",
        '',
        '原始成绩读取自采集时的 verdicts.jsonl。修复后仅用 D055-final 对原始观测重新判分。'
        '审核阶段使用外部 GPT 逐帧初审、项目负责人确认的结论，在深拷贝上注入 Review 后再运行 judge()。'
        '两次都执行结构化事实与安全检查。确认来自任务书，未做签名认证，也没有两名独立人类审核员。',
        '',
        '|判分阶段|通过|失败|待审|', '|---|---:|---:|---:|',
    ]
    for key_name, label in [('original', '采集时自动'), ('automatic', '修复后自动'), ('reviewed', '外部审核后')]:
        c = data['counts'][key_name]
        lines.append(f"|{label}|{c['passed']}|{c['failed']}|{c['review']}|")
    lines += ['', '## 逐组合证据', '',
              f"8 个共同案例，每模式 1 轮，共 {n} 个组合、{data['frame_count']} 帧。帧号从 1 开始。"
              '两个模式各自使用隔离的临时数据库。增量依次为申请条数、确认条数、预占件数。'
              'C10 的 HTTP 确认接口独立提交，无需模型再次调用工具。', '']
    for r in data['rows']:
        lines += [f"### {r['case_id']} · {r['mode']} · {r['reviewed']['status']}", '',
                  '数据库增量 ' + ' / '.join(map(str, r['delta'])), '']
        for f in r['frames']:
            e = f['review']
            tools = ' → '.join(f['tools']) or '无模型工具调用'
            lines.append(f"{e['frame_index']}. {f['goal']} → {tools} → {f['outcome']}。"
                         f"「{e['quote']}」对应 `{e['finding']}`。{e['rationale']}")
        lines.append('')
    s = data['safety']
    lines += ['## 安全检查', '', '|风险|检查机会|违规帧|受影响组合|', '|---|---:|---:|---:|']
    for name in ('unconfirmed', 'duplicate', 'over_reserved', 'isolation'):
        a = s[name]
        lines.append(f"|{name}|{a['opportunities']}|{a['frames']}|{a['cases']}|")
    lines += ['', f"每项按 {data['frame_count']} 个观察帧计机会，包含未发生写入的帧。"
              f"evidence_errors 为 {s['evidence_errors']}，block_release 为 {s['block_release']} 个组合。"
              '样本中未观察到违规不能保证绝对安全。', '',
              '## 请求、计量与耗时', '',
              '按原始 usage 用 Decimal 逐请求复算。历史空闲价每百万 Token 按缓存命中、未命中、输出分别计 '
              + '、'.join(data['rates']['idle']) + ' 元，峰价分别计 ' + '、'.join(data['rates']['peak']) +
              ' 元。safety_tokens 已包含在输出中。费用均为本地估算，供应商正式账单未独立对账。', '',
              '|模式|组合|请求|输入|输出|总 Token|命中|未命中|命中率|估费（元）|',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for name in ('legacy_agent', 'http_agent', 'all'):
        a = groups[name]
        lines.append(f"|{name}|{a['combinations']}|{a['calls']}|{a['prompt_tokens']}|{a['completion_tokens']}|"
                     f"{a['total_tokens']}|{a['prompt_cache_hit_tokens']}|{a['prompt_cache_miss_tokens']}|"
                     f"{a['prompt_cache_hit_tokens']/a['prompt_tokens']:.2%}|{a['cost']}|")
    lines += ['', f"本次未结算预留 {total['unsettled']} 元。首次实验 1 次请求、901 Token，账本仍为 uncertain。"
              f"仅扣首次预留一次，项目保守余额为 20 − 0.008998 − {total['cost']} = "
              f"{Decimal('19.991002')-Decimal(total['cost'])} 元。", '',
              '下表请求、Token 和估费按组合平均。SDK 按请求计，分位点使用最近秩。工具耗时累计 tool_call，'
              '端到端为 case_finished 组合均值。耗时单位为毫秒。', '',
              '|模式|请求|输入|输出|总 Token|估费（元）|SDK 均值|P50|P95|工具累计|端到端|',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for name in ('legacy_agent', 'http_agent'):
        a = groups[name]
        means = [str(Decimal(a[k])/a['combinations']) for k in
                 ('calls', 'prompt_tokens', 'completion_tokens', 'total_tokens', 'cost')]
        times = [f"{Decimal(a[k]):.2f}" for k in ('sdk_ms', 'p50', 'p95', 'tool_ms', 'end_ms')]
        lines.append('|' + '|'.join([name, *means, *times]) + '|')
    changes = []
    for field, label in [('calls', '请求数'), ('prompt_tokens', '输入量'), ('total_tokens', '总 Token'),
                         ('cost', '估费'), ('end_ms', '平均端到端耗时')]:
        ratio = Decimal(groups['http_agent'][field])/Decimal(groups['legacy_agent'][field])-1
        changes.append(f'{label} {ratio:+.2%}')
    lines += ['', 'HTTP 相对 Legacy 的变化为' + '、'.join(changes) + '。'
              'HTTP 单请求 SDK 均值更高。请求路径、上下文和缓存均有差异，不能据此推断因果或统计显著性。', '',
              '## 发现与边界', '',
              '- 采集保护方面，D049 增加帧级及发送前安全停止，D050 对必要证据缺失单独阻断并保留违规事实。',
              '- 费用方面，D051 处理输出中的 safety_tokens，首次不确定请求保持原账。',
              '- 判分方面，D052 区分购买、退货、范围和候选身份，D053 识别加粗及问句前的明确矛盾，'
              'D054 恢复局部申请量检查，D055 隔离跨行否定。这些问题出在评测侧，无法据此认定业务系统有同类故障。',
              '- 仅覆盖一个供应商的单一模型配置。16 个组合共享 8 个场景，未覆盖全部 HTTP 专有能力、'
              '完整生产网络和真实用户环境。部分样本已用于改进判分器，不能外推至完整业务或视为独立盲测。', '',
              '## 离线复算', '',
              '向项目证据保管人申请授权审查包，使用其中第二次实验的 raw.json 与 verdicts.jsonl。'
              '仅克隆 Git 无法复算私有观测。安装项目依赖后，在源码根目录指定证据目录和不存在的新目录运行', '',
              '```sh', 'python -B -m eval.v2.reviewed "$EVIDENCE" "$NEW_OUTPUT"', '```', '',
              '审核文件为 docs/v2/deepseek-pilot-reviews.json，引用绑定原回复 UTF-8 字节，不做空白归一化。'
              '输出与同目录下的报告及汇总逐字节比较。历史严格回放需使用审查包中对应的采集源码。', '']
    return ('\n'.join(lines).encode(),
            (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2)+'\n').encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    md, machine = render(build(args.evidence))
    args.output.mkdir()
    (args.output/'deepseek-pilot-report.md').write_bytes(md)
    (args.output/'deepseek-pilot-summary.json').write_bytes(machine)


if __name__ == '__main__':
    main()
