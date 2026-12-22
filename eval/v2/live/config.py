"""An allow-listed, immutable, non-network simulation contract."""
import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..contracts import Mode
from ..dataset import load
from ..runner import encode, provenance

example = Path(__file__).with_name('example.json')
Money = Annotated[str, Field(pattern=r'^(0|[1-9][0-9]{0,7})(\.[0-9]{1,8})?$')]
Scripts = ('normal','retry','limited','timeout','missing','disconnect','error','cancel',
           'invalid','text','special','reference','partial')


def digest(data):
    return hashlib.sha256(encode(data).encode()).hexdigest()


class Config(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid', allow_inf_nan=False,
                              hide_input_in_errors=True, revalidate_instances='always')
    provider: Literal['fictional']
    model: Literal['mock-v1','mock-v2']
    base_url: Literal['https://provider.invalid/v1']
    api_key_env: Literal['FICTIONAL_MOCK_KEY']
    temperature: float = Field(ge=0,le=2)
    max_input_tokens: int | None = Field(ge=1,le=1000000)
    max_output_tokens: int = Field(ge=1,le=65536)
    request_timeout: float = Field(gt=0,le=60)
    provider_max_retries: int = Field(ge=0,le=0)
    agent_max_retries: int = Field(ge=0,le=2)
    evaluation_modes: tuple[Mode,...]
    case_ids: tuple[str,...]
    repetitions: int = Field(ge=1,le=10)
    max_requests: int = Field(ge=1,le=10000)
    max_cost: Money
    currency: Literal['TEST']
    pricing_version: Literal['synthetic-v1']
    pricing_source: Literal['mock-contract']
    pricing_verified_at: str | None
    unit_tokens: int = Field(ge=1,le=1000000)
    input_price: Money
    output_price: Money
    cache_read_price: Money | None
    cache_write_price: Money | None
    reasoning: Literal['included','unknown']

    @model_validator(mode='after')
    def valid(self):
        for seq in (self.case_ids,self.evaluation_modes):
            if not seq or len(seq)!=len(set(seq)):
                raise ValueError('empty or duplicate selection')
        if not set(self.case_ids) <= {c.id for c in load()}:
            raise ValueError('unknown case')
        if min(map(Decimal,(self.max_cost,self.input_price,self.output_price)))<=0:
            raise ValueError('nonpositive amount')
        if self.unit_tokens not in (1,1000,1000000):
            raise ValueError('unsupported price unit')
        if self.pricing_verified_at:
            date.fromisoformat(self.pricing_verified_at)
        return self


def plan(c, script='normal'):
    from .budget import reserve_limit
    c = Config.model_validate(c)
    if script not in Scripts:
        raise ValueError('unknown simulation')
    cases = {case.id:case for case in load()}
    items = [dict(case_id=k,mode=m,repetition=r,supported=m in cases[k].supported_modes)
             for r in range(1,c.repetitions+1) for k in c.case_ids for m in c.evaluation_modes]
    agents = [x for x in items if x['supported'] and x['mode']!='fixed_flow']
    calls = sum(len(cases[x['case_id']].user_actions)*3 for x in agents)
    limit = reserve_limit(c)
    reasons = []
    if limit is None:
        reasons.append('unverified mock pricing or token bounds')
    if agents and ((c.max_input_tokens or 0)<(200 if script=='reference' else 100)
                   or c.max_output_tokens<50):
        reasons.append('synthetic usage exceeds request bounds')
    data = dict(schema='b1.mock.1', source='mock', script=script, config=c.model_dump(mode='json'),
                provenance=provenance(), items=items, estimated_requests=calls,
                per_request=str(limit) if limit is not None else None,
                worst_cost=str(limit*c.max_requests) if limit is not None else None,
                estimated_cost=str(limit*calls) if limit is not None else None,
                online_allowed=False, reasons=reasons, online_reasons=[
                    'no production endpoint or verified supplier rates',
                    'no permission for live execution or credentials in B1'])
    return dict(data,plan_hash=digest(data))


def authorize(p, approval):
    if p['reasons'] or not isinstance(approval,str) or approval!=p['plan_hash']:
        raise ValueError('mock approval missing, stale or unsafe')


def markdown(p):
    c = p['config']
    return f"""# R09-B1 · Dry Run（仅模拟）

计划摘要 `{p['plan_hash']}`

- 模式 {', '.join(c['evaluation_modes'])}，案例 {', '.join(c['case_ids'])}（{len(c['case_ids'])} 个）
- 重复 {c['repetitions']} 次，共 {len(p['items'])} 个组合，脚本 {p['script']}
- {c['provider']} / {c['model']}，单次合成输入上限 {c['max_input_tokens']}，输出上限 {c['max_output_tokens']}
- 请求上限 {c['max_requests']} 次，费用上限 {c['max_cost']} {c['currency']}
- 价格 {c['pricing_source']} / {c['pricing_version']}，仅合成契约，核验标记 {c['pricing_verified_at']}
- 按每个 Agent 用户动作三次满额请求粗估 {p['estimated_requests']} 次，{p['estimated_cost']} TEST（未截断）
- 模拟单次预留 {p['per_request']} TEST，请求上限对应 {p['worst_cost']} TEST，另受总预算约束。None 表示未知。
- 模拟条件 {', '.join(p['reasons']) or '需另行显式批准此摘要'}
- 真实执行禁止。无已批准真实地址、模型、价格、授权及凭证。真实费用上界未知。

未读取密钥，未初始化供应商客户端，未访问供应商。此摘要无法授权真实执行。
"""
