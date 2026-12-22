"""Named offline fixtures only. No live model backend is available."""
import argparse
import asyncio
import json
from decimal import Decimal
from pathlib import Path

from ..runner import encode
from .budget import BudgetStop, check_funds
from .config import Config, example, plan
from .ledger import read
from .runner import run, replay


def config(**changes):
    return Config.model_validate_json(encode({**json.loads(example.read_bytes()),**changes}))


def cases():
    legacy = dict(evaluation_modes=['legacy_agent'])
    yield 'normal', config(), 'normal'
    yield 'retry', config(**legacy), 'retry'
    yield 'requests', config(max_requests=1,**legacy), 'normal'
    yield 'money', config(max_cost='0.4',**legacy), 'normal'
    yield 'timeout', config(evaluation_modes=['http_agent']), 'timeout'
    yield 'resume', config(**legacy), 'normal'
    yield 'compare', config(evaluation_modes=['legacy_agent','http_agent']), 'normal'
    yield 'reference', config(max_cost='1',**legacy), 'reference'


def verify(root):
    rows = []
    for name,c,script in cases():
        path = root/name
        s = replay(path)
        raw = read(path)
        if s['plan_hash']!=plan(c,script)['plan_hash']:
            raise ValueError('unexpected fixture')
        if name=='reference':
            if ([x['known_cost'] for x in raw['calls']]!=['0.2','0.3',None]
                    or (s['known_cost'],s['reserved_cost'],s['available'])!=('0.5','0.4','0.1')):
                raise ValueError('reference mismatch')
            try:
                check_funds(s,Decimal('0.2'))
            except BudgetStop:
                pass
            else:
                raise ValueError('unsafe fourth request')
        if name=='resume':
            prior = json.loads((root/'checkpoint.json').read_bytes())
            if prior!=raw['calls'][:len(prior)] or not prior or s['completed']!=2:
                raise ValueError('resume mismatch')
        if name=='compare':
            for mode in c.evaluation_modes:
                items = [x for x in raw['rows'] if x['mode']==mode]
                tries = sum(raw['rows'][x['row']]['mode']==mode for x in raw['calls'])
                passed = sum(x['verdict']['passed'] for x in map(json.loads,
                    (path/'verdicts.jsonl').read_text().splitlines()) if x['mode']==mode)
                rows.append(f'{mode} {passed}/{len(items)}, {tries} requests')
        rows.append(' '.join([name,s['status'],str(s['requests']),s['known_cost'],s['reserved_cost'],
                              s['available'],f"{s['passed']}/{s['supported']}"]))
    if (root/'changed').exists():
        raise ValueError('stale approval accepted')
    return '# Mock · TEST\n\nRun, status, requests, known, held, available, passed/supported\n\n'+(
        '\n\n'.join(rows))+'\n\nChanged model approval refused. Reference fourth reserve 0.2 refused.\n'


async def collect(root):
    root.mkdir(parents=True)
    for name,c,script in cases():
        args = (root/name,c,plan(c,script)['plan_hash'],script)
        if name=='resume':
            try:
                await run(*args,crash='completed')
            except KeyboardInterrupt:
                (root/'checkpoint.json').write_text(encode(read(root/name)['calls']))
            await run(*args,resume=True)
        else:
            await run(*args)
        if name=='reference':
            await run(*args,resume=True)
    try:
        await run(root/'changed',config(model='mock-v2'),plan(config())['plan_hash'])
    except ValueError:
        return
    raise RuntimeError('expected refusal')


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    opts = parser.add_mutually_exclusive_group(required=True)
    opts.add_argument('--collect-mock',type=Path)
    opts.add_argument('--verify',type=Path)
    args = parser.parse_args()
    directory = args.collect_mock or args.verify
    report = directory/'experiments.md'
    if args.collect_mock:
        asyncio.run(collect(directory))
        report.write_text(verify(directory))
    if report.read_bytes()!=verify(directory).encode():
        raise SystemExit('report mismatch')
    print(report.read_text())
