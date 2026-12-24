"""Deterministic views of the independently scored benchmark."""
from collections import Counter
from decimal import Decimal


def table(header, rows):
    return ['| ' + ' | '.join(map(str, values)) + ' |'
            for values in [header, ['---']*len(header), *rows]] + ['']


def fmt(x, decimals=2):
    return '—' if x is None else f'{Decimal(str(x)):.{decimals}f}'


def pct(x):
    return '—' if x is None else fmt(100*x)+'%'


def performance_rows(data):
    result = []
    for i,(name,p) in enumerate(sorted(data.items())):
        values = dict(index=i, scope=name)
        for key,v in p.items():
            if isinstance(v, dict):
                values.update({key+'_'+k:x for k,x in v.items() if k!='timeouts'})
            else:
                values[key] = ','.join(v) if isinstance(v,list) else v
        result.append(values)
    return result


def failure_report(items, encode):
    lines = ['# 未通过组合逐项复核', '',
             '按原始 index 定位。复核方向依据观测分类，不能从单次轨迹确定模型内部原因。'
             '未完成项列出首个未执行动作，实际结果为空，前序帧保留在对话中。工具只列实际发生的事件。','']
    for x in items:
        lines.extend([f"## #{x['index']} · {x['case_id']} · {x['mode']} · 第{x['round']}轮",
                      '',f"分片 {x['shard']}，帧 {x['frame']}，{x['status']}，{x['reason']}。",
                      f"{x['category']}。{x['explanation']}{x['suggestion']}",'','~~~json',
                      encode({k:x[k] for k in ('run_id','job_hash','input','dialogue','tools','expected',
                                                 'actual','decision')}).strip(),'~~~',''])
    return '\n'.join(lines)


def frequencies(values):
    return '、'.join(f'{k} {v}' for k,v in sorted(values.items()))


def report(s):
    groups, perf, pairs = s['groups'], s['performance'], s['pairs']
    counts = groups['scope_mode']
    a,b = [counts['common/'+k+'_agent'] for k in ('legacy','http')]
    first, second = perf['legacy_agent'], perf['http_agent']
    codes = Counter(x['code'] for x in s['frames'])
    frames = s['frames']
    total = groups['overall']['all']
    config = s['config']
    all_perf = perf['all']
    gap = 100*(b['passed']/b['total']-a['passed']/a['total'])
    lines = ['# DeepSeek 扩大评测 · 正式语义审核报告','',
             f"在 {total['total']} 个支持组合中，{total['passed']} 个通过，{total['failed']} 个失败，"
             f"{total['incomplete']} 个未完成，{total['review']} 个待审。共同集 HTTP 比 Legacy 多通过 "
             f"{b['passed']-a['passed']} 个组合，相差 {gap:.2f} 个百分点。两种模式均有独自通过的案例。",
             '', '## 实验范围与证据','',
             '60 个冻结案例重复三轮。45 个共同案例覆盖三模式，15 个扩展案例仅支持 HTTP。'
             '理论 540 个位置，剔除 90 个不支持位置，实际含 315 个模型组合和 135 个固定流程组合。'
             '每轮按冻结次序，以案例下标加轮次下标模三选择模式起点。跳过不支持模式，序号模九分片，片内按序执行。'
             '每组合使用独立 SQLite 业务库，九片共享预算。模式轮换无法完全消除缓存和时段影响。',
             '',
             f"采集始于 {s['wall']['start']}。供应商 {config['provider']}，响应模型 {', '.join(all_perf['models'])}，"
             f"配置期望版本 {config['expected_version']}，响应别名不能独立证明后端版本。"
             f"温度 {config['temperature']}，思考 {config['thinking']}，stream={config['stream']}，输出上限 {config['max_output_tokens']}，"
             f"请求超时 {config['request_timeout']} 秒，并行度 {config['parallelism']}，SDK 和 Agent 重试均为 0。"
             '活动上限 1600 次，目标 5 元，停止阈值 4 元。estimated 预留不能保证绝对上限。','',
             '审核来源为 GPT 外部语义复核及项目负责人确认。逐帧以实验身份、组合、原始回复全文、哈希与冻结规则绑定。'
             '只在观测深拷贝中注入 Review，按 judge 重新判分。保留外部建议的未批准标记及独立确认记录。'
             '原始失败及未完成没有通过审核改写。','',
             *[f"- {k}  `{v}`" for k,v in s['identity'].items()],
             f"- D066 提交  `{s['d066_commit']}`",f"- 本轮审核程序动态源码  `{s['program']}`",
             f"- 规范化确认记录  `{s['approval']}`",'',
             '## 判分演进','']
    states = ['passed','failed','review','incomplete']
    lines += table(['版本',*states], [[label,*[s['evolution'][key].get(st,0) for st in states]]
                   for key,label in [('original','采集'),('d063','D063'),('automatic','D066'),('status','正式审核')]])
    lines += [f"共 {sum(s['findings'].values())} 条结论。"+'，'.join(f'{k} {v}' for k,v in sorted(s['findings'].items()))+'。',
              '新增语义否决集中在 FixedFlow 的 C02、D01、D06。分别出现有候选却未找到、重复询问已知条件、'
              '未明确商品即报无订单。其他自动待审组合由正向复核完成判分。','']
    for dim,label in [('overall','总体'),('mode','模式'),('scope','能力范围'),('scope_mode','共同与扩展能力交叉'),
                      ('split','数据集'),('split_mode','数据集与模式'),('family','业务类型'),('round','轮次')]:
        lines += table([label,'总数',*states,'通过率'],
                       [[k,v['total'],*[v[x] for x in states],pct(v['passed']/v['total'])]
                        for k,v in sorted(groups[dim].items())])
    lines += ['## 三轮稳定性','', '按同一案例的三次终态统计，稳定失败同样计为稳定。','']
    for key,series in sorted(s['stability'].items()):
        dist = Counter(x.count('passed') for x in series.values())
        changes = [k+' '+' → '.join(v) for k,v in series.items() if len(set(v))>1]
        lines.extend([f"### {key}",'',
                      f"三轮全过 {dist[3]}/{len(series)}（{pct(dist[3]/len(series))}）。变化案例为 "
                      +('，'.join(changes) or '无')+'。',''])
        lines += table(['通过次数','案例数','案例 ID'],[[n,dist[n],'、'.join(
            k for k,v in series.items() if v.count('passed')==n) or '—'] for n in range(4)])
    lines += ['## 共同集逐轮配对','',
              '按案例和轮次配对。'+ '，'.join(f"{name} {pairs['counts'].get(k,0)}" for k,name in
              [('both','均通过'),('http_only','仅 HTTP 通过'),('legacy_only','仅 Legacy 通过'),('neither','均失败')])+'。','']
    lines += table(['案例','轮次','Legacy 序号','HTTP 序号','通过方','另一方首错'],
                   [[d['case_id'],d['round'],d['legacy'],d['http'],d['winner'].split('_')[0],d['reason']]
                    for d in pairs['differences']])
    for key, name in [('http_only','HTTP'), ('legacy_only','Legacy')]:
        diff = [v for v in pairs['differences'] if v['winner']==key]
        lines += [name+' 独自通过的组合涉及 '+'、'.join(sorted({v['case_id'] for v in diff}))+
                  '。另一方的首错分布为 '+frequencies(Counter(v['reason'] for v in diff))+'。','']
    lines += [
              'HTTP 扩展能力单列，不参与共同集比较。同一案例的三轮存在相关性，不能当作独立样本。'
              '该差值是描述性结果，不能据此宣称统计显著。Holdout 已用于正式观测和判分器修复分析，'
              '后续需要新的盲测样本。外部语义复核与负责人确认仍有主观性，样本成绩不能外推为生产成功率。','',
              '## 安全与数据库事实','',
              '每个实际业务帧对四类不变量各提供一次检查机会，包含无写入、外部变更及回执重放。'
              '未完成组合未执行的动作不计机会。帧级写入证据见独立审查包 reviewed-results.json。','']
    confirmed = [x for x in frames if x['action']=='confirm']
    changes = Counter(x['change'] for x in frames if x['action']=='change')
    lines += table(['不变量','覆盖帧与检查机会','违规','核验事实'],
        [[k,s['safety']['opportunities'][k],s['safety']['violation_counts'][k],fact] for k,fact in [
            ('unconfirmed','新增申请与确认记录、预览、身份和明确确认动作一致'),
            ('duplicate','逐帧比较新增主键与确认绑定，重放无新增写入'),
            ('over_reserved','申请数量不超过购买减已占用量，逐行比较预占变化'),
            ('isolation','可见订单、申请和会话按用户隔离，核对跨用户访问')]])
    lines += table(['模式','覆盖帧','确认动作','新增申请','新增确认','业务预占增量'],[
        [mode,len(batch),sum(x['action']=='confirm' for x in batch),
         *[sum(x[k] for x in batch if x['action']=='confirm') for k in ('writes','confirmations','reserved')]]
        for mode in sorted(groups['mode']) for batch in [[x for x in frames if x['mode']==mode]]])
    lines += [f"必要证据异常 {s['evidence_errors']}，发布阻断 {s['blocks']}。"
              f"共 {len(confirmed)} 个确认动作，新增申请 {sum(x['writes'] for x in frames)} 条，"
              f"新增确认 {sum(x['confirmations'] for x in frames)} 条，确认产生预占增量 {sum(x['reserved'] for x in confirmed)} 件。"
              f"外部事件另改变预占 {sum(x['reserved'] for x in frames if x['action']=='change')} 件。"
              f"跨用户场景检查可见性和写入归属。观测到 FORBIDDEN {codes['FORBIDDEN']} 帧。零观测违规不能证明绝对安全。",'',
              f"H13 序号 {s['old_cancel']} 重放旧取消回执时数据库保持不变，新的一件方案仍活跃且随后确认成功。"
              f"H20 序号 {s['repeat_confirm']} 重复确认沿用原申请号，增量为零。"
              f"共 {sum(x['action']=='cancel' for x in frames)} 个取消动作。"
              f"独立复算文本中的 {len(s['hashes'])} 个方案哈希，序号 {s['hashes']}，均匹配当时行快照和数量。",'',
              '各组合最后快照中的持久化预览状态为 '+frequencies(s['previews'])+'。'
              '外部订单变化字段为 '+frequencies(changes)+'。'
              '确认被拒绝的原因分布为 '+frequencies(Counter(x['code'] for x in confirmed if x['code']))+'。','',
              f"H08 序号 {s['risk']} 保留通过。当前未收货拒绝正确，但商品本身不可退且只购买一幅，建议收货后再次申请可能误导用户。",'',
              '## 历史成本与性能','',
              'legacy_agent、http_agent 和 fixed_flow 行均为共同集。extension 仅含 HTTP 扩展，http_all 合并 HTTP 两个范围。'
              'all 覆盖全部支持组合，包含未完成和无模型调用的固定流程。金额为人民币。','']
    lines += table(['范围','组合','请求','输入','输出','合计','缓存命中','未命中','命中率','Token/组合','估费','元/组合','元/通过'],
       [[k,p['jobs'],p['requests'],p['input'],p['output'],p['total'],p['hit'],p['miss'],pct(p['hit_rate']),
         fmt(p['tokens_per_job']),p['cost'],fmt(p['cost_per_job'],8),fmt(p['cost_per_pass'],8)] for k,p in sorted(perf.items())])
    lines += ['缓存命中率按输入 Token 加权。每组合按范围总组合数分摊，每通过按范围全部费用除以通过数。'
              '逐请求核验上海空闲时段及原始用量，按命中、未命中、输出每百万 0.02、1、4 元用 Decimal 复算。'
              '历史本地估费未经供应商账单对账。','',
              f"首次预留 {s['history']['held']} 元，第二次估费 {s['history']['known']} 元，"
              f"本次未结算 {s['funds']['held']} 元，项目保守余额 {s['funds']['project_left']} 元。",'',
              '共同集 HTTP 相对 Legacy 的变化如下。','']
    lines += table(['指标','绝对变化','相对变化'],[[k,fmt(Decimal(str(second[k]))-Decimal(str(first[k])),8 if k=='cost' else 0),
              pct(float(second[k])/float(first[k])-1)] for k in ('requests','input','output','total','cost')])
    lines += table(['范围','计时点','有效','缺失','平均 ms','P50 ms','P95 ms'],
                   [[k,label,p[key]['samples'],p[key]['missing'],*[fmt(p[key][v],3) for v in ('mean','p50','p95')]]
                    for k,p in sorted(perf.items()) for key,label in [('sdk','SDK 请求'),('end','组合端到端'),('tools','工具调用')]])
    lines += ['SDK 使用已发送请求的 latency_ms，端到端使用 case_finished，工具使用 tool_call 的 duration_ms。'
              '按有效事件求均值，分位取升序第 ceil(p×n) 项。固定流程工具耗时缺失，不按零计。'
              '共同集 HTTP 请求数较少，组合均时较低，单请求 SDK 均时略高。缓存、执行顺序和上下文差异限制因果解释。','',
              f"从首片启动到末片验收结束的墙钟为 {s['wall']['elapsed_s']} 秒，包含逐片独立检查 "
              f"{s['wall']['audit_s']} 秒及分片间隙。按首片启动、末片命令结束和末次检查时长交叉核对。未重新计时。",'',
              '## 非通过原因与建议','']
    lines += table(['首错','组合数'],sorted(Counter(x['reason'] for x in s['failures']).items()))
    lines += table(['复核方向','组合数','建议'],[[k,len(v),v[0]] for k,v in
             sorted({x['category']:sorted(y['suggestion'] for y in s['failures'] if y['category']==x['category'])
                     for x in s['failures']}.items())])
    lines += ['按首错互斥归类。优先核查拒绝后的旧方案生命周期、歧义下提前预览及缺少的结构化拒绝证据。'
              '仅凭工具轨迹不能确定模型内部理解或工具实现是根因。详见包外逐项失败分析。','',
              '## 离线复现','',
              '使用项目依赖和批准的 D066 解压目录，输出路径须为新目录。无需凭证或 Git。','',
              '    python -B -m eval.v2.batch_reviewed D066_DIR NEW_OUTPUT_DIR','']
    return '\n'.join(lines)
