"""Immutable, date-scoped batch contracts. Reading a quote never authorizes a call."""
import json
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, model_validator

from ..contracts import MODES
from ..runner import encode, load, provenance
from .config import Config, Money, digest
from .deepseek import DeepSeek, EXAMPLE
from .budget import reserve_limit

DAY = '2026-12-23'  # reproducible simulation clock only
ZONE = ZoneInfo('Asia/Shanghai')
PROJECT_ID = 'return-agent-lab'
CAMPAIGN = 'r09-b3-expanded'
HISTORY = {'requests': 48, 'known': '0.02222788', 'held': '0.008998'}
RATE = Annotated[str, Field(pattern=r'^(0|[1-9][0-9]{0,3})(\.[0-9]{1,6})?$')]
Triple = tuple[RATE, RATE, RATE]


def unique(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError('duplicate JSON key')
        out[k] = v
    return out


def strict_json(raw):
    def invalid(_):
        raise ValueError('nonfinite number')
    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)


class Snapshot(BaseModel):
    model_config = Config.model_config
    schema_version: Literal['batch.price.1']
    provider: Literal['deepseek']
    model: Literal['deepseek-flash']
    expected_version: Literal['DeepSeek-V4.1-Flash-1214']
    currency: Literal['CNY']
    unit_tokens: int = Field(ge=1000000, le=1000000)
    verified_at: str
    effective_date: str
    timezone: Literal['Asia/Shanghai']
    source: Literal['https://api-docs.deepseek.com/zh-cn/quick_start/pricing']
    contract: Literal['hit-miss-output.v1']
    schedule: Literal['weekday[09:00,12:00)+[14:00,18:00);else-idle;cross-band-or-date-peak']
    special: Literal['reasoning+safety-in-output;unknown-hold']
    peak: Triple
    idle: Triple

    @model_validator(mode='after')
    def valid(self):
        if date.fromisoformat(self.verified_at).isoformat() != self.verified_at or self.verified_at != self.effective_date:
            raise ValueError('one Shanghai calendar day required')
        for rates in (self.peak, self.idle):
            hit, miss, output = map(Decimal, rates)
            if not 0 < hit <= miss or output <= 0:
                raise ValueError('invalid tariff')
        if any(Decimal(a)<Decimal(b) for a,b in zip(self.peak,self.idle)):
            raise ValueError('peak must bound both periods')
        return self

    def check(self, today):
        if today != self.effective_date:
            raise ValueError('expired or future snapshot')


def parse_snapshot(raw, today):
    # Round-trip only after duplicate/non-finite checks. Validate wire types strictly.
    data = strict_json(raw)
    if type(data) is not dict or type(data.get('unit_tokens')) is not int:
        raise ValueError('price unit')
    snap = Snapshot.model_validate_json(encode(data))
    snap.check(today)
    return snap


def example():
    return parse_snapshot(Path(__file__).with_name('batch-price.example.json').read_bytes(), DAY)


class Limits(BaseModel):
    model_config = Config.model_config
    project: Money = '20'
    target: Money = '5'
    threshold: Money = '4'
    requests: int = Field(default=1600, ge=1, le=10000)
    shard_cost: Money = '4'
    shard_requests: int = Field(default=1600, ge=1, le=10000)

    @model_validator(mode='after')
    def valid(self):
        if not (0 < Decimal(self.threshold) <= Decimal(self.target) <= Decimal(self.project) <= 20
                and 0 < Decimal(self.shard_cost) <= 20):
            raise ValueError('budget bounds')
        return self


class BatchConfig(DeepSeek):
    """Separate from the historical B2 plan. Keep its SDK parameter allowlist."""
    snapshot: Snapshot
    pricing_verified_at: str
    pricing_version: str
    repetitions: int = Field(ge=3, le=3)
    max_requests: int = Field(ge=1, le=10000)
    evaluation_modes: tuple[Literal['fixed_flow','legacy_agent','http_agent'], ...]

    @model_validator(mode='after')
    def valid(self):
        if (self.stream or self.pricing_verified_at != self.snapshot.verified_at
                or self.pricing_version != digest(self.snapshot.model_dump(mode='json'))
                or not 0 < Decimal(self.stop_threshold) <= Decimal(self.max_cost) <= 20):
            raise ValueError('invalid batch config')
        return self


def matrix(shards):
    if type(shards) is not int or not 1 <= shards <= 450:
        raise ValueError('invalid shard count')
    rows = []
    cases = load()
    for repetition in range(1,4):
        for index, case in enumerate(cases):
            first = (index + repetition - 1) % 3
            for mode in MODES[first:] + MODES[:first]:
                if mode in case.supported_modes:
                    rows.append(dict(case_id=case.id,mode=mode,repetition=repetition,
                                     supported=True,shard=len(rows)%shards))
    keys = {(r['case_id'],r['mode'],r['repetition']) for r in rows}
    if len(keys)!=450 or len(rows)!=450 or Counter(r['mode'] for r in rows)!=dict(zip(MODES,(135,135,180))):
        raise ValueError('unexpected frozen matrix')
    return rows


def make_plan(snapshot, *, shards=9, limits=None, source='mock', budget_mode='estimated',
              output=512, inputs=10000, factor=1.5, excluded=(), identity=None):
    if source not in ('mock','deepseek'):
        raise ValueError('source')
    limits = limits or Limits()
    items = matrix(shards)
    skipped = sorted(set(excluded))
    if any(type(i) is not int or not 0<=i<len(items) for i in skipped):
        raise ValueError('invalid prior work')
    snap = snapshot.model_dump(mode='json')
    base = json.loads(EXAMPLE.read_bytes())
    base.update(case_ids=list(dict.fromkeys(x['case_id'] for x in items)),evaluation_modes=list(MODES),
                repetitions=3, pricing_verified_at=snapshot.verified_at, pricing_version=digest(snap),
                snapshot=snap, max_requests=limits.requests,max_cost=limits.target,
                stop_threshold=limits.threshold,budget_mode=budget_mode,max_output_tokens=output,
                max_estimated_input_tokens=inputs,input_safety_factor=factor)
    c = BatchConfig.model_validate_json(encode(base))
    if not 1 <= c.input_safety_factor <= 10:
        raise ValueError('factor')
    p = dict(schema='batch.1', project=PROJECT_ID, campaign=CAMPAIGN, source=source,
             budget_id=source+'-'+PROJECT_ID, history=dict(HISTORY), limits=limits.model_dump(),
             config=c.model_dump(mode='json'), provenance=identity or provenance(),
             items=items, excluded=skipped, shards=shards, price_hash=c.pricing_version)
    p['plan_hash'] = digest(p)
    return p


def validate(p, identity=None):
    c = BatchConfig.model_validate_json(encode(p['config']))
    expected = make_plan(c.snapshot,shards=p['shards'],limits=Limits.model_validate(p['limits']),
                         source=p['source'],budget_mode=c.budget_mode,output=c.max_output_tokens,
                         inputs=c.max_estimated_input_tokens,factor=c.input_safety_factor,
                         excluded=p['excluded'],identity=identity)
    if encode(p)!=encode(expected):
        raise ValueError('plan or provenance mismatch')
    return c


def shard_hash(p, shard):
    return digest([p['plan_hash'],shard,[i for i,r in enumerate(p['items'])
                   if r['shard']==shard and i not in p['excluded']]])


def authorize(p, shard, approval, today):
    c = validate(p)
    c.snapshot.check(today)
    if type(shard) is not int or not 0<=shard<p['shards']:
        raise ValueError('shard')
    if c.budget_mode!='estimated':
        raise ValueError('no verified input bound')
    if p['source']=='deepseek':
        if approval != (p['plan_hash'],shard_hash(p,shard),p['price_hash'],'deepseek',True) or approval[-1] is not True:
            raise ValueError('plan, shard, reviewed price and risk approval required')
    elif approval is not None:
        raise ValueError('mock cannot consume paid approval')
    return c


def dry(p,*,current=None,today=None):
    c = validate(p)
    limits = p['limits']
    rows = [x for i,x in enumerate(p['items']) if i not in p['excluded']]
    today = today or datetime.now(ZONE).date().isoformat()
    date_state = ('当日有效' if today==c.pricing_verified_at else
                  '已失效' if today>c.pricing_verified_at else '尚未生效')
    initial = Decimal(limits['project'])-Decimal(HISTORY['known'])-Decimal(HISTORY['held'])
    live = '未读取共享账本。当前项目余额、活动已知费用、未结算预留、已用及剩余请求、待执行组合和停止原因均未知。'
    if current is not None:
        funds = current['budget']
        live = (f"共享账本（{p['source']}）当前项目余额 {funds['project_left']} 元，"
                f"活动累计已知费用 {funds['known']} 元，未结算预留 {funds['held']} 元，"
                f"已用请求 {funds['requests']}，剩余名额 {current.get('request_limit',limits['requests'])-funds['slots']}，"
                f"待执行组合 {current['unstarted']}，停止原因 {current['stop'] or '无'}。"
                "名额和未启动数不表示可以继续发送。")
    lines = [
        '# R09-B3-B1 离线候选计划',
        f"项目 {p['project']}，活动 {p['campaign']}，预算标识 {p['budget_id']}，来源 {p['source']}。",
        f"计划 `{p['plan_hash']}`", f"价格 `{p['price_hash']}`",
        f"冻结数据 `{digest(p['provenance']['dataset'])}`",
        f"源码 `{digest(p['provenance']['sources'])}`",
        f"DeepSeek {c.model} / {c.expected_version}，上海核价日期 {c.pricing_verified_at}，日期检查{date_state}。真实执行授权：否。",
        f"共 {len(p['items'])} 个支持组合（315 个模型组合），候选范围 {len(rows)}，{p['shards']} 片。"
        "45 个共同案例按轮次配对，15 个 HTTP 扩展案例单列。另 90 个不支持的组合不执行。",
        f"初始项目预算 {limits['project']} 元，首次历史未结算预留 {HISTORY['held']} 元，"
        f"第二次历史估算费用 {HISTORY['known']} 元。导入 48 次历史请求后初始可用余额 {initial} 元。",
        live,
        f"预算模式 {c.budget_mode}，"
        f"活动目标 {c.max_cost} 元，停止阈值 {c.stop_threshold} 元，最多 {c.max_requests} 次，"
        f"每片最多 {limits['shard_cost']} 元和 {limits['shard_requests']} 次。",
        f"输出上限 {c.max_output_tokens}，输入估算上限 {c.max_estimated_input_tokens}，"
        f"完整 JSON UTF-8 字节数除二上取整，乘 {c.input_safety_factor} 再上取整。"
        f"单次最大预留 {reserve_limit(c,c.max_estimated_input_tokens)} 元。",
        "B3-A 空闲历史价和命中率外推全量约 917 次、0.43215975 元，峰价零缓存 2.15556750 元。"
        "样本只有 8 例一轮，非当前报价或硬上界。",
        "真实执行条件未满足。历史示例未经当日独立核价，无真实计划、分片批准和风险接受。"
        "strict 缺计费输入硬上界，estimated 可能超支。Dry Run 不创建真实预算库。",
        '|片号|固定|Legacy|HTTP|分片摘要|','|---|---:|---:|---:|---|']
    for i in range(p['shards']):
        counts = Counter(r['mode'] for r in rows if r['shard']==i)
        lines.append('|'+ '|'.join(map(str,[i,*(counts[m] for m in MODES),shard_hash(p,i)]))+'|')
    return '\n\n'.join(lines[:-p['shards']-2])+'\n\n'+'\n'.join(lines[-p['shards']-2:])+'\n'
