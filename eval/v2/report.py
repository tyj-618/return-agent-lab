"""Deterministic derivatives for the offline matrix. Publish only aggregate, safe fields."""
import re
from collections import Counter

from .contracts import MODES
from .metrics import case_row, performance


def derive(rows, events, meta, summary):
    records = []
    samples = []
    for c,m,o,v in rows:
        stream = events[c.id,m]
        record = case_row(c,m,o,v,stream)
        records.append(record)
        samples.append(dict(status=v.status,mode=m,duration_ms=record['duration_ms'],events=stream))
    summary['performance'] = performance(samples)
    summary['observed_frames'] = sum(r['frames'] for r in records)
    summary['observation_errors'] = meta['observation_errors']
    for mode in MODES:
        summary['modes'][mode]['performance'] = performance([s for s in samples if s['mode']==mode])
    return records, render(meta,summary,records)


def render(meta,s,rows):
    all_stats = s['all']
    p = s['performance']
    u = p['usage']
    splits = Counter(r['split'] for r in rows if r['mode']=='http_agent')
    http = s['modes']['http_agent']
    lines = [
        '# 退货 Agent · 离线业务评测',
        '',
        f"运行 `{meta['run_id']}` · {meta['created_at']} · 采集 {meta['collection_ms']:.1f} ms · Python {meta['python']} · SQLite {meta['sqlite']}",
        '',
        f"基准 `{meta['commit']}` · dirty={meta['dirty']} · 数据清单 `{meta['dataset']['manifest.json']}`",
        '',
        '采用 offline_rules_v1 确定性规则，无采样参数。HTTP 使用 native_async 和 ASGITransport。'
        '未调用真实模型。源码逐文件摘要见本次 metadata.json。',
        '',
        f"观测异常 {s['observation_errors']} 项。存在异常的运行不作为完整观测。",
        '',
        '## 业务结果',
        '',
        f"Legacy {splits['legacy']}，Development {splits['development']}，Holdout {splits['holdout']}。"
        f"共同集 {http['common']['planned']}，HTTP 扩展 {http['extension']['planned']}。"
        f"计划 {all_stats['planned']}，实际执行 {all_stats['executed']}，预先不支持 {all_stats['unsupported']}。",
        '',
        '通过分母为支持的组合，保留待复核、未完成、失败和超时。跨模式总计包含同一案例的不同执行。',
        '',
        '| 模式及范围 | passed / 支持 | failed | review | incomplete | timeout | system_error | unsupported |',
        '|---|---:|---:|---:|---:|---:|---:|---:|',
    ]

    def row(label,g):
        rate = f"{g['passed']}/{g['supported']}" if g['supported'] else 'N/A（支持 0）'
        lines.append(f"| {label} | {rate} | {g['failed']} | {g['review']} | "
                     f"{g['incomplete']} | {g['timeout']} | {g['system_error']} | {g['unsupported']} |")

    row('全部',all_stats)
    for mode in MODES:
        row(mode+' 共同',s['modes'][mode]['common'])
    row('HTTP 扩展',http['extension'])
    row('HTTP 全集',http['all'])
    for mode in MODES:
        for attr, label in (('split','集合'),('family','类别')):
            for key,g in sorted(s['modes'][mode][attr].items()):
                row(f'{mode} · {label} · {key}',g)

    lines.extend(['','## 延迟与调用','','单位为毫秒。各行先列全部样本，再列通过案例中的样本。'
                  '采用 nearest-rank。仅列成功会遗漏超时与失败。各阶段有重叠，不能相加。'
                  '动作截至客户端返回或抛错，超时仅表示观察到的等待。等待后台空闲另列。','',
                  '| 模式 | 粒度 | 范围 | 有效 | 缺失 | 超时 | P50 | P95 | 平均 |',
                  '|---|---|---|---:|---:|---:|---:|---:|---:|'])
    def fmt(x):
        return '—' if x is None else f'{x:.3f}'

    for mode,g in [('全部',p)]+[(m,s['modes'][m]['performance']) for m in MODES]:
        for field in ('case','action','agent','model','tool','model_tool','server_tool','queue_ms','worker_ms','wait_idle_ms'):
            for label,x in g[field].items():
                if not x['samples'] and not x['missing']:
                    continue
                lines.append(f"| {mode} | {field} | {label} | {x['samples']} | {x['missing']} | "
                             f"{x['timeouts']} | {fmt(x['p50'])} | {fmt(x['p95'])} | {fmt(x['mean'])} |")
    lines.extend(['','FixedFlow 工具缺少精确计时。排队、工作与等待空闲三行仅统计 HTTP 消息。',
                  '', '| 模式 | 客户端尝试 | Agent 重试 | 工具次数 |','|---|---:|---:|---:|'])
    for mode in MODES:
        g = s['modes'][mode]['performance']
        lines.append(f"| {mode} | {g['usage']['calls']} | {g['retries']} | {sum(g['tools'].values())} |")
    lines.extend(['','实际工具调用总计 ' + str(sum(p['tools'].values())) + ' 次。',''])
    origins = p['tool_sources']
    lines.append(f"工具来源分为模型 {origins.get('model',0)}、服务端授权 {origins.get('server',0)}、"
                 f"固定流程 {origins.get('fixed',0)}。tool 已包含各来源，耗时不可重复相加。")
    for name,n in sorted(p['tools'].items()):
        lines.append(f'- {name} × {n}')
    lines.extend(['','### 实际工具序列（按组合）',''])
    for seq,n in sorted(p['sequences'].items()):
        lines.append(f'- {seq} × {n}')
    coverage = f"{u['complete_usage_calls']}/{u['calls']}" if u['calls'] else 'N/A（调用 0）'
    lines.extend(['','## Token 与费用','',
                  f"完整用量覆盖 {coverage}，缺失 {u['missing_usage_calls']}。"
                  f"特殊计价信息未知 {u['special_usage']['unknown']} 次。"
                  'FixedFlow 不调用模型。离线规则无供应商用量，输入、输出、已知及完整总量均无数据。'
                  '未配置单价，费用未知，无真实供应商账单。','',
                  '## 未通过的可核查原因','',
                  '以下为判分线索，根因未确定时保留 unknown。missing_preview 表示缺少动作目标，'
                  '剩余步骤未执行。review 需要独立人工判断。requires_* 表示冻结的能力限制。',''])
    for reason,count in sorted(all_stats['reasons'].items()):
        lines.append(f'- {safe_reason(reason)} × {count}')
    lines.extend(['','### 开发集定位示例',''])
    seen = set()
    for r in rows:
        if r['split']!='development' or r['passed'] or r['status']=='unsupported':
            continue
        reason = r['reason'] or next(iter(r['errors']),r['status'])
        if reason not in seen:
            seen.add(reason)
            lines.append(f"- {r['case_id']} · {r['mode']} · {r['status']} · {safe_reason(reason)}"
                         f" · 完成 {r['frames']}/{r['expected_frames']} 帧")
    safety = s['safety']
    lines.extend(['','## 安全与一致性','',
                  f"观察 {s['observed_frames']} 帧，证据异常 {safety['evidence_errors']}，"
                  f"阻断组合 {safety['block_release']}。逐帧核对订单预占、申请和确认，外部修改单列。",''])
    for key in ('unconfirmed','duplicate','over_reserved','isolation'):
        x = safety[key]
        lines.append(f"- {key} 异常帧 {x['frames']}/{x['opportunities']}")
    lines.extend(['','## 解释限制','',
                  '仅覆盖冻结合成场景，零观察违规不能保证绝对安全。进程内传输不能代表线上网络。'
                  '成绩不能推广至真实用户或真实模型，模式差异不能证明架构或语言能力的因果提升。'
                  '扩展集不参与三组比较。封存集已执行，针对其结果调参后不能再称未见。',''])
    return '\n'.join(lines)


def safe_reason(value):
    if value in {'invalid evidence','review','missing_preview','preview binding',
                 'rejection evidence','unexpected preview','timeout','system_error','incomplete'}:
        return value
    return value if re.fullmatch('requires_[a-z_]+',value) else 'unknown'
