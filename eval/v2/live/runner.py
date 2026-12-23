"""Shared serial collector. This CLI only exposes simulation and offline review."""
import argparse
import asyncio
from pathlib import Path

from ..adapters import execute
from ..dataset import load
from ..fixtures import database
from ..runner import encode
from .budget import balance, exhausted
from .config import Config, authorize, example, markdown, plan
from .ledger import Ledger, now, read
from .models import Meter, model
from .review import audit, outcome
from .safety_gate import Gate


def replay(path, output=None):
    summary, files = audit(read(path))
    if output is not None:
        Path(output).mkdir(parents=True)
    for name, text in files.items():
        if output is not None:
            (Path(output)/name).write_bytes(text.encode())
        elif (Path(path)/name).read_bytes()!=text.encode():
            raise ValueError('derived file mismatch: '+name)
    return summary


async def run(path, c, approval, script='normal', *, resume=False, crash=None):
    approved = plan(c,script)
    authorize(approved,approval)
    return await collect(path,approved,model,resume=resume,crash=crash)


async def collect(path,approved,factory,*,resume=False,crash=None):
    cases = {case.id:case for case in load()}
    with Ledger(path,approved,resume,crash) as book:
        c = book.c
        if resume:
            book.recover()
        for row in book.data['rows']:
            if book.locked or book.data['safety_stop']:
                break
            if row['status'] in ('budget_exhausted','uncertain') or balance(c,book.calls)['uncertain_requests']:
                break
            if row['status']!='planned':
                continue
            if row['mode']!='fixed_flow' and exhausted(c,book.calls):
                break
            book.row = row
            case, mode = cases[row['case_id']], row['mode']
            row.update(status='running',started_at=now())
            book.save()
            meter = Meter(book)
            with database(case) as env, meter:
                book.gate = Gate(book,case,env.path)
                async with factory(meter,mode) as injected:
                    obs = await execute(mode,env,case.current_user_id,case.turns,model=injected,gate=book.gate)
            status, failure = outcome(obs, meter.denied, balance(c,book.calls))
            if book.data['safety_stop']:
                status, failure = 'safety_blocked','safety_stop'
            book.data['pending'] = None
            row.update(status=status,failure=failure,finished_at=now(),events=meter.events,
                       observation=obs.model_dump(mode='json'))
            book.save()
            book.checkpoint('completed')
            if status in ('budget_exhausted','uncertain'):
                break
        book.checkpoint('report')
        summary, files = audit(book.data)
        for name, text in files.items():
            (book.path/name).write_bytes(text.encode())
        return summary


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--config',type=Path,default=example)
    parser.add_argument('--script',default='normal')
    parser.add_argument('--approve-mock')
    parser.add_argument('--output',type=Path)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--dry-run',action='store_true')
    for command in ('mock','resume','status','replay'):
        group.add_argument('--'+command,type=Path)
    args = parser.parse_args(argv)
    if args.replay:
        result = replay(args.replay,args.output)
    elif args.status:
        result = audit(read(args.status))[0]
    else:
        if args.config.resolve().suffix!='.json':
            raise ValueError('expected JSON configuration')
        c = Config.model_validate_json(args.config.read_bytes())
        if not (args.mock or args.resume):
            print(markdown(plan(c,args.script)))
            return
        result = asyncio.run(run(args.mock or args.resume,c,args.approve_mock,args.script,
                                 resume=bool(args.resume)))
    print(encode(result))


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        raise SystemExit('B1 refused: '+type(exc).__name__) from None
