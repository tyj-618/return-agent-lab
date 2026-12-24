"""Read-only production transcript verifier. No deployment lookup or SDK client.

Trust is an independently pinned controller export, never a key selected from
the evidence package. The caller must obtain its digest out of band.
"""
import argparse
import json
import re
from pathlib import Path

from paired.core import digest, require
from .authorization import PROJECT, SNAPSHOT, candidate
from .evidence import Project
from .provider import strict_json


def verify_archive(raw, trust, trusted_digest, *, drill=False):
    require(digest(trust)==trusted_digest, 'untrusted controller export')
    require(set(trust)=={'public','execution','ledger','start','checkpoint','plans',
                         'price','test_only'} and trust['test_only'] is drill, 'trust domain')
    identity = dict(project=PROJECT,mode='production',ledger=trust['ledger'],public=trust['public'])
    if drill:
        # Bound into the ledger genesis and thus into the signed starting head.
        identity['test_only'] = True
    require(set(raw)=={'identity','events'} and digest(raw['identity'])==digest(identity)
            and digest(identity)==trust['start'], 'initial ledger identity')
    execution = trust['execution']
    require(set(execution)=={'commit','tree'} and
            all(re.fullmatch('[0-9a-f]{40}',v) for v in execution.values()),'deployment')
    require(digest(trust['price'])==digest(SNAPSHOT), 'unsupported historical tariff')
    plans = trust['plans']
    require(plans and set(plans)<=set(('pilot','formal')), 'scope')
    used = set()

    def approved(scope):
        require(scope in plans and scope not in used, 'unapproved scope')
        used.add(scope)
        spec = plans[scope]
        require(set(spec)=={'plan_hash','provider_source'},'plan seal')
        # Rebuild the frozen experiment, using the historical provider sources
        # committed by the controller, never the verifier's own file hashes.
        p = candidate(scope)
        p['provider_source'] = spec['provider_source']
        del p['plan_hash']
        require(digest(p)==spec['plan_hash'], 'historical plan')
        return dict(p,plan_hash=spec['plan_hash']), execution

    state = Project(identity,archive=approved)
    for event in raw['events']:
        state.advance(event)
    require(used==set(plans) and not state.pending and state.head==trust['checkpoint'],
            'external checkpoint or incomplete journal')
    return dict(state.summary(),test_only=drill,read_only=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('export',type=Path)
    parser.add_argument('trust',type=Path)
    parser.add_argument('trusted_digest',help='SHA-256 of canonical independent controller JSON')
    parser.add_argument('--drill',action='store_true',help='explicitly marked synthetic format only')
    args = parser.parse_args()
    result = verify_archive(strict_json(args.export.read_bytes()),strict_json(args.trust.read_bytes()),
                            args.trusted_digest,drill=args.drill)
    print(json.dumps(result,indent=2))


if __name__=='__main__':
    main()
