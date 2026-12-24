"""Export an unauthorized candidate or replay an externally pinned simulation."""
import argparse
import json
from pathlib import Path

from .authorization import candidate
from .evidence import replay
from .provider import strict_json

parser = argparse.ArgumentParser()
commands = parser.add_subparsers(required=True, dest='command')
plan = commands.add_parser('candidate')
plan.add_argument('scope', choices=['pilot','formal'])
verify = commands.add_parser('replay')
verify.add_argument('source', type=Path)
verify.add_argument('checkpoint')
args = parser.parse_args()
if args.command=='candidate':
    output = candidate(args.scope)
else:
    output = replay(strict_json(args.source.read_bytes()),args.checkpoint).summary()
print(json.dumps(output,ensure_ascii=False,indent=2))
