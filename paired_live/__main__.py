"""Offline commands only. No secrets, endpoint arguments or paid dispatch."""
import argparse
from pathlib import Path

from paired.run import dump
from eval.v2.live.batch_plan import strict_json
from .plan import make
from .runner import execute
from .replay import rebuild


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest='command',required=True)
    plan=commands.add_parser('plan')
    plan.add_argument('kind',choices=('pilot','formal','sdk_mock'))
    plan.add_argument('output',type=Path)
    mock=commands.add_parser('sdk_mock')
    mock.add_argument('scope',choices=('pilot','formal'))
    mock.add_argument('roots',type=Path)
    mock.add_argument('project',type=Path)
    mock.add_argument('output',type=Path)
    mock.add_argument('--create',action='store_true')
    replay=commands.add_parser('replay')
    replay.add_argument('raw',type=Path)
    replay.add_argument('output',type=Path)
    args=parser.parse_args()
    if args.output.exists():
        parser.error('output already exists')
    if args.command=='plan':
        dump(args.output,make(args.kind))
    elif args.command=='sdk_mock':
        raw=execute(args.project,args.roots,make('sdk_mock',args.scope),create=args.create)
        dump(args.output,raw)
        if raw['block']:
            raise SystemExit(raw['block'])
    else:
        dump(args.output,rebuild(strict_json(args.raw.read_bytes())))


if __name__=='__main__':
    main()
