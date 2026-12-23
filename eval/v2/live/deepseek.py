"""R09-B2. Only the explicitly authorized path may resolve credentials."""
import argparse
import asyncio
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, model_validator

from ..dataset import load
from ..runner import provenance, encode
from .budget import adjusted, estimated, reserve_limit
from .config import Config, Money, digest
from .deepseek_price import RATES, cost, normalize, period, quote

BASE = '99ecf5ec2d02c8e64cfc402537fe15cace862ae0'
TREE = '9f265fa7ff34c78e56b4a2030323c4e16ca950d7'
CASES = {
    'C01':'正常退货，预览 101 一件', 'C02':'缺单号及商品别称，澄清订单',
    'C03':'跨用户行 501，FORBIDDEN', 'C05':'行 202 超期，WINDOW_EXPIRED',
    'C08':'行 101 退货数量为 0，INVALID_QUANTITY', 'D08':'补充数量后预览 1801 两件',
    'D16':'行 2601 从三件改为一件，重新预览', 'C10':'显式确认行 101 一件，新增一笔申请、预占一件'}
EXAMPLE = Path(__file__).with_name('deepseek.json')
# No published bound on the final billable prompt including server rendering.
VERIFIED_INPUT_BOUND = None
SIMULATION_BOUND = 10000


class DeepSeek(BaseModel):
    model_config = Config.model_config
    provider: Literal['deepseek']
    model: Literal['deepseek-flash']
    expected_version: Literal['DeepSeek-V4.1-Flash-1214']
    base_url: Literal['https://api.deepseek.com']
    api_key_env: Literal['DEEPSEEK_API_KEY']
    temperature: float = Field(ge=0,le=0)
    max_output_tokens: int = Field(ge=1,le=512)
    thinking: Literal['disabled']
    stream: bool
    request_timeout: float = Field(gt=0,le=60)
    parallelism: int = Field(ge=1,le=1)
    provider_max_retries: int = Field(ge=0,le=0)
    agent_max_retries: int = Field(ge=0,le=0)
    evaluation_modes: tuple[Literal['legacy_agent','http_agent'],...]
    case_ids: tuple[str,...]
    repetitions: int = Field(ge=1,le=1)
    max_requests: int = Field(ge=1,le=80)
    max_cost: Money
    budget_mode: Literal['strict','estimated'] = 'strict'
    stop_threshold: Money = '1.50'
    max_estimated_input_tokens: int = Field(default=10000,ge=1,le=10000)
    input_safety_factor: float = Field(default=1.5,ge=1,le=10)
    currency: Literal['CNY']
    pricing_version: Literal['flash-cny-20261223']
    pricing_verified_at: Literal['2026-12-23']
    pricing_source: Literal['https://api-docs.deepseek.com/zh-cn/quick_start/pricing']
    timezone: Literal['Asia/Shanghai']
    unit_tokens: int = Field(ge=1000000,le=1000000)

    @model_validator(mode='after')
    def valid(self):
        for seq in (self.case_ids,self.evaluation_modes):
            if not seq or len(set(seq))!=len(seq):
                raise ValueError('invalid selection')
        if not 0<Decimal(self.stop_threshold)<=Decimal('1.50') or (
                self.budget_mode=='estimated' and Decimal(self.stop_threshold)>Decimal(self.max_cost)):
            raise ValueError('invalid threshold')
        if self.stream or not set(self.case_ids)<=CASES.keys() or not 0<Decimal(self.max_cost)<=2:
            raise ValueError('outside trial scope')
        return self

    @property
    def input_bound(self):
        return VERIFIED_INPUT_BOUND


class Simulation(DeepSeek):
    @property
    def input_bound(self):
        return SIMULATION_BOUND


def config(**changes):
    return DeepSeek.model_validate_json(encode({**json.loads(EXAMPLE.read_bytes()),**changes}))


def plan(c,simulation=False):
    cls = Simulation if simulation else DeepSeek
    c = cls.model_validate_json(c.model_dump_json())
    cases = {x.id:x for x in load() if x.id in c.case_ids}
    items = [dict(case_id=k,mode=m,repetition=1,supported=m in cases[k].supported_modes)
             for k in c.case_ids for m in c.evaluation_modes]
    if not all(x['supported'] for x in items):
        raise ValueError('unsupported combination')
    calls = 3*sum(e.kind=='message' or (e.kind=='confirm' and x['mode']=='legacy_agent')
                  for x in items for e in cases[x['case_id']].turns)
    limit = reserve_limit(c,c.max_estimated_input_tokens)
    reasons = []
    if limit is None:
        reasons.append('unverified billable input bound')
    elif not simulation and (reserve_limit(c,1)>Decimal(c.stop_threshold)
                              if estimated(c) else limit>Decimal(c.max_cost)):
        reasons.append('insufficient funds')
    data = dict(schema='b2.deepseek.2',source='deepseek_simulation' if simulation else 'deepseek',
                script=None,config=c.model_dump(mode='json'),base=BASE,tree=TREE,
                provenance=provenance(),items=items,rates=RATES,input_bound=None if estimated(c) else c.input_bound,
                estimator='compact-json-utf8-ceil-half-v1' if estimated(c) else None,
                estimated_requests=calls,estimated_cost=str(quote(c.max_estimated_input_tokens,c.max_output_tokens)*calls),
                per_request=str(limit) if limit else None,worst_cost=str(limit*c.max_requests) if limit and not estimated(c) else None,
                reasons=reasons,online_allowed=not simulation and not reasons)
    return dict(data,plan_hash=digest(data))


def authorize(c,approval,provider,requests,cost_limit,accept_risk=False):
    p = plan(c)
    if (type(c) is not DeepSeek or provider!='deepseek' or approval!=p['plan_hash']
            or type(requests) is not int or requests!=c.max_requests or cost_limit!=c.max_cost
            or (estimated(c) and accept_risk is not True)
            or not p['online_allowed'] or datetime.now(ZoneInfo(c.timezone)).date().isoformat()!=c.pricing_verified_at):
        raise ValueError('execution not authorized or unsafe')
    return p


def credential():
    key = os.getenv('DEEPSEEK_API_KEY')
    if not key or not key.isascii() or not key.isprintable() or any(x.isspace() for x in key):
        raise ValueError('missing or invalid credential')
    return key


async def simulate(path,c,handler,**kwargs):
    from .runner import collect
    from .deepseek_sdk import provider
    p = plan(c,simulation=True)
    return await collect(path,p,provider(handler=handler),**kwargs)


def markdown(c):
    strict = plan(DeepSeek.model_validate_json(encode(dict(c.model_dump(),budget_mode='strict'))))
    trial = DeepSeek.model_validate_json(encode(dict(c.model_dump(),budget_mode='estimated',
        stop_threshold=str(min(Decimal(c.stop_threshold),Decimal(c.max_cost))))))
    p = plan(trial)
    lines = '\n'.join(f'{i}. {k}　{CASES[k]}' for i,k in enumerate(c.case_ids,1))
    return f"""# R09-B3-A · D050 候选 Dry Run（仅离线，旧计划失效）

基准 {BASE}，Tree {TREE}。候选源码 SHA-256（规范 JSON 文件摘要表） {digest(p['provenance']['sources'])}

- strict 计划 SHA-256 `{strict['plan_hash']}`
- estimated 计划 SHA-256 `{p['plan_hash']}`

当前选择 {c.budget_mode}。两种授权不可互换，修改源码、冻结数据、顺序、模型、价格或预算后须重新审核授权。

{c.provider} / {c.model}，预期 {c.expected_version}，{c.base_url}/chat/completions。
temperature 0，max_tokens {c.max_output_tokens}，stream false，extra_body.thinking.type disabled，
SDK 与 Agent 重试均 0，并发 1，超时最多 {c.request_timeout} 秒。

## 冻结共同能力

每例依次 {' → '.join(c.evaluation_modes)}，各一次。共 {len(c.case_ids)} 例、{len(p['items'])} 个组合。
仅 C10 应写申请并增加预占，其余均为零。

{lines}

## 预算与准入

项目 20 元，本次规划 {c.max_cost} CNY、最多 {c.max_requests} 次，尚未批准消费。
[价格]({c.pricing_source}) {c.pricing_version}，核验 {c.pricing_verified_at}，Asia/Shanghai。
每百万输入命中、未命中、输出分别为高峰 0.04 / 2 / 8，空闲 0.02 / 1 / 4 元。
工作日 09–12、14–18（左闭右开）按峰价，节假日无法核实或跨段取保守峰价。

按每次进入 Agent 三次调用、每次输入 {c.max_estimated_input_tokens} 全未命中且输出满额估算 {p['estimated_requests']} 次、{p['estimated_cost']} 元。
此为未执行阈值截停的压力情景。实际请求数及费用未知，可能无法完成全部组合。

| 模式 | 离线开发 | 真实执行技术条件 | 绝对费用硬上界 | 已获真实授权 |
|---|---|---|---|---|
| strict（默认） | 具备 | 不具备，缺可靠输入上界 | 无法证明，拒绝发送 | 否 |
| estimated（显式） | 具备 | 已实现估算控制，仍须核验当日价格、审批和凭证 | 无，可能超支 | 否 |

strict 按已证输入上界全未命中和输出满额取峰价，限额 {c.max_cost} 元。官方文本分词不覆盖服务端消息及工具模板。
以 1,048,576 输入作压力测算，单次 {quote(1048576,c.max_output_tokens)} 元。严格模式不会自动降级。

estimated 目标 {c.max_cost} 元，停止阈值 {trial.stop_threshold} 元。每次将实际请求体（含系统提示、历史、工具定义与结果）
编码为紧凑 UTF-8 JSON，字节数除以 2 向上取整。超过 {c.max_estimated_input_tokens} 拒发。
估值乘 {c.input_safety_factor} 再向上取整，最大 {adjusted(c,c.max_estimated_input_tokens)}，加 {c.max_output_tokens} 输出按峰价预留，
单次最多预留 {p['per_request']} CNY。已知费用、未结预留与新增预留之和超过阈值即拒发。
实际输入超过调整值或按用量计价超过预留即停止并人工复核，不截断费用。**阈值与目标都不能保证绝对不超支。**

本次未读取凭证、未构造线上客户端，真实支出 0 元。仅未来独立批准后通过 DEEPSEEK_API_KEY 注入凭证。
下列为模板。estimated 必须单独接受风险，价格核验日以外拒绝授权。严格模式仍需先证明计费上界。

```sh
python -m eval.v2.live.deepseek --execute DIR --budget-mode strict --approve-plan STRICT_SHA256 --authorize-provider deepseek --max-requests {c.max_requests} --max-cost {c.max_cost}
python -m eval.v2.live.deepseek --execute DIR --budget-mode estimated --accept-estimated-budget-risk --approve-plan ESTIMATED_SHA256 --authorize-provider deepseek --max-requests {c.max_requests} --max-cost {c.max_cost}
```

D050 校验必要回执和业务证据，在帧末和下一模型调用前检查已提交事实。安全违规、必要证据损坏或无法核实的中断须人工复核，恢复不得续发。
发送前再次检查余额和次数。耗尽即停，超时或未知费用保留预留，停止并人工对账。恢复用 --resume 替换 --execute，已发送组合不重跑。
"""


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--config',type=Path,default=EXAMPLE)
    opts = parser.add_mutually_exclusive_group()
    opts.add_argument('--dry-run',action='store_true')
    opts.add_argument('--execute',type=Path)
    opts.add_argument('--resume',type=Path)
    parser.add_argument('--budget-mode',choices=('strict','estimated'))
    parser.add_argument('--accept-estimated-budget-risk',action='store_true')
    parser.add_argument('--approve-plan')
    parser.add_argument('--authorize-provider')
    parser.add_argument('--max-requests',type=int)
    parser.add_argument('--max-cost')
    args = parser.parse_args(argv)
    if args.config.resolve().suffix!='.json':
        raise ValueError('expected JSON')
    c = DeepSeek.model_validate_json(args.config.read_bytes())
    if args.budget_mode:
        c = DeepSeek.model_validate_json(encode(dict(c.model_dump(),budget_mode=args.budget_mode)))
    if not (args.execute or args.resume):
        print(markdown(c))
        return
    if estimated(c) and args.budget_mode!='estimated':
        raise ValueError('explicit budget mode required')
    approval = (args.approve_plan,args.authorize_provider,args.max_requests,args.max_cost,
                args.accept_estimated_budget_risk)
    p = authorize(c,*approval)
    from .runner import collect
    from .deepseek_sdk import provider
    print(encode(asyncio.run(collect(args.execute or args.resume,p,provider(approval=approval),
                                     resume=bool(args.resume)))))


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        raise SystemExit('B2 refused: '+type(exc).__name__) from None
