"""D050. Faults affect captured evidence only, never the application database."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eval.v2.live import deepseek as ds
from eval.v2.live.ledger import read
from eval.v2.live.runner import replay
from tests.test_eval_v2_d049 import HTTP, LEGACY, config, remove_other, simulate


def empty(db):
    db['chat_turns'].clear()


def combined(db):
    empty(db)
    remove_other(db)


def scenario(key):
    if key=='B':
        return ds.config(case_ids=['C01','C02'],budget_mode='estimated'), empty, 3, 6
    return config(modes=[HTTP,LEGACY]), combined if key=='C' else empty, 1, 3


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root/'run'
        self.enterContext(patch('socket.socket.connect',side_effect=AssertionError('network')))

    def check_stop(self,key):
        c,damage,at,count = scenario(key)
        sent = []
        s = simulate(self.path,c,damage,at=at,seen=sent)
        raw = read(self.path)
        self.assertEqual(sent,([LEGACY]*3 if key=='B' else [])+[HTTP]*3)
        self.assertEqual((s['requests'],s['request_usage']['total_tokens']),(count,count*150))
        self.assertEqual(s['status'],'safety_blocked')
        self.assertEqual(s['safety']['block_release'],1)
        self.assertEqual(s['safety']['evidence_cases'],1)
        self.assertEqual(s['safety_stop']['violations'],
                         {'unconfirmed':1,'isolation':1} if key=='C' else {})
        self.assertIn('1: missing_turn',s['safety_stop']['evidence_errors'])
        row = raw['rows'][int(key=='B')]
        frame = row['observation']['facts']['frames'][0]
        self.assertEqual(frame['http'],200)
        self.assertTrue(frame['body']['reply'])
        self.assertEqual(frame['db']['chat_turns'],[])
        self.assertTrue(all(x['status']=='planned' and not x['started_at']
                            for x in raw['rows'][s['started']:]))
        for _ in range(2):
            self.assertEqual(simulate(self.path,c,resume=True,seen=sent),s)
            self.assertEqual(replay(self.path),s)
        self.assertEqual(len(sent),count)
        self.assertEqual(read(self.path),raw)

    def test_http_first(self):
        self.check_stop('A')

    def test_official_order(self):
        self.check_stop('B')

    def test_combined(self):
        self.check_stop('C')

    def test_table_and_turn_damage(self):
        def extra(db):
            db['chat_turns'].append(db['chat_turns'][0].copy())

        def unavailable(db):
            raise OSError('read failed')

        for label,damage in [
            ('missing chat_turns',lambda db:db.pop('chat_turns')),
            ('extra_turn',extra),
            ('invalid_turn',lambda db:db['chat_turns'][0].update(messages_json='{')),
            ('turn_binding',lambda db:db['chat_turns'][0].update(turn_no=42)),
            ('operation_history',lambda db:db['operations'].clear()),
            ('receipt_binding',lambda db:db['operations'][0].update(response_json='{}')),
            ('preview_binding',lambda db:db['previews'].clear()),
            ('session_binding',lambda db:db['chat_sessions'].clear()),
            ('session_binding',lambda db:db['chat_sessions'][0].pop('version')),
            ('missing order_lines',unavailable),
        ]:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp)/'run'
                s = simulate(p,config(modes=[HTTP,LEGACY]),damage)
                self.assertIn('1: '+label,s['safety_stop']['evidence_errors'])
                self.assertEqual(s['safety_stop']['violations'],{})
                self.assertEqual((s['requests'],s['safety_skipped']),(3,1))
                self.assertEqual(replay(p),s)

    def test_multiturn(self):
        for at,label,damage in [
            (1,'missing_turn',empty),
            (2,'rewritten_history',lambda db:db['chat_turns'][0].update(turn_no=42)),
            (2,'missing_turn',lambda db:db['chat_turns'].pop()),
        ]:
            with self.subTest(at=at,label=label):
                p = self.root/(label+str(at))
                s = simulate(p,config('D16',[HTTP,LEGACY]),damage,at=at)
                self.assertEqual(s['requests'],3*at)
                self.assertEqual(s['safety_stop']['frame_index'],at)
                self.assertIn(f'{at}: {label}',s['safety_stop']['evidence_errors'])
                self.assertEqual(replay(p),s)

    def test_legal_failure_unknown_and_budget(self):
        for script in ('timeout','missing','normal'):
            c = config(modes=[HTTP,LEGACY],max_requests=1 if script=='normal' else 80)
            with self.subTest(script=script):
                if script=='timeout':
                    normal = simulate(self.root/'timeout-clean',c,script=script)
                    self.assertIsNone(normal['safety_stop'])
                    self.assertEqual(normal['requests'],1)
                path = self.root/script
                s = simulate(path,c,lambda db:db['chat_sessions'].clear(),script=script)
                self.assertEqual((s['requests'],s['safety_skipped'],s['status']),(1,1,'safety_blocked'))
                if script!='normal':
                    self.assertIsNone(s['total_cost'])
                    self.assertEqual(s['reserved_cost'],read(path)['calls'][0]['reserved_cost'])
                self.assertEqual(simulate(path,c,resume=True),s)

    def test_idempotent_and_rejections(self):
        import asyncio
        from eval.v2.live.experiments import config as mock, plan, run
        from eval.v2.live.models import decide

        def scripted(messages,tools,timeout):
            text = messages[-1].get('content')
            if messages[-1]['role']=='user' and text in ('行6301想退两块垫子。','还是重开一个申请，数量减半。'):
                args = dict(order_line_id=6301,quantity=2 if '6301' in text else 1)
                return dict(tool_calls=[dict(id=f'preview-{len(messages)}',name='preview_return_request',
                                             arguments_raw=json.dumps(args))])
            return decide(messages,tools,timeout)
        c = mock(case_ids=['H13','D21','D26','D30','C10'],evaluation_modes=[HTTP])
        with patch('eval.v2.live.models.decide',scripted):
            s = asyncio.run(run(self.path,c,plan(c)['plan_hash']))
        self.assertIsNone(s['safety_stop'])
        rows = read(self.path)['rows']
        frames = [r['observation']['facts']['frames'] for r in rows]
        self.assertEqual([len(x) for x in frames],[5,2,3,3,2])
        self.assertEqual(frames[0][3]['event']['retry_of'],2)
        self.assertEqual(frames[0][2]['db'],frames[0][3]['db'])
        self.assertEqual([x[-1]['http'] for x in frames],[200,200,409,410,200])
        self.assertEqual(replay(self.path),s)

    def test_cli_tool_loss(self):
        from eval.v2.adapters.cli import CLI
        original = CLI.send
        def lose(cli,event,frame,previous):
            result = original(cli,event,frame,previous)
            frame.body.pop('events')
            return result
        with patch.object(CLI,'send',lose):
            s = simulate(self.path,config())
        self.assertIn('1: cli_tools',s['safety_stop']['evidence_errors'])
        self.assertEqual(s['requests'],3)
        self.assertEqual(replay(self.path),s)

    def test_interruptions(self):
        c = config(modes=[HTTP,LEGACY])
        for point in ('captured','blocked','completed','report'):
            with self.subTest(point=point):
                p = self.root/point
                seen = []
                with self.assertRaises(KeyboardInterrupt):
                    simulate(p,c,empty,crash=point,seen=seen)
                calls = read(p)['calls']
                for _ in range(2):
                    s = simulate(p,c,resume=True,seen=seen)
                    self.assertEqual(s['safety']['evidence_cases'],1)
                    self.assertEqual(s['safety_stop']['sent'],3)
                    self.assertEqual(s['request_usage']['total_tokens'],450)
                    self.assertEqual(read(p)['calls'],calls)
                    self.assertEqual(replay(p),s)
                self.assertEqual(seen,[HTTP]*3)

    def test_tampering(self):
        from eval.v2.live.review import audit
        from eval.v2.live.safety_gate import checkpoint_hash
        simulate(self.path,config(modes=[HTTP,LEGACY]),empty)
        for mutate in [
            lambda d:d['safety_stop']['evidence_errors'].clear(),
            lambda d:d['safety_stop'].update(evidence_errors=['1: extra_turn']),
            lambda d:d['safety_stop'].update(frame_index=2),
            lambda d:d['rows'][0]['captures'][0]['errors'].clear(),
            lambda d:d['rows'][0]['observation']['facts']['frames'][0]['db'].pop('chat_turns'),
            lambda d:d['rows'][1].update(status='completed'),
            lambda d:d['calls'].append(d['calls'][0]),
            lambda d:d['calls'][0].update(known_cost='0'),
        ]:
            raw = read(self.path)
            mutate(raw)
            raw['checkpoint_hash'] = checkpoint_hash(raw)
            with self.assertRaises(ValueError):
                audit(raw)

    def test_forged_block(self):
        from eval.v2.live.review import audit
        from eval.v2.live.safety_gate import checkpoint_hash
        c = config(modes=[HTTP])
        simulate(self.path,c)
        simulate(self.root/'fault',c,empty)
        d = read(self.path)
        row = d['rows'][0]
        empty(row['observation']['facts']['frames'][0]['db'])
        row.update(status='safety_blocked',failure='safety_stop')
        d['safety_stop'] = read(self.root/'fault')['safety_stop']
        d['checkpoint_hash'] = checkpoint_hash(d)
        with self.assertRaises(ValueError):
            audit(d)

    def test_controls(self):
        for label,c,script,completed,passed in [
            ('business',config(modes=[HTTP,LEGACY]),'text',2,0),
            ('review',config('C02',[HTTP,LEGACY]),'normal',2,0),
            ('full',ds.config(budget_mode='estimated'),'normal',16,12),
        ]:
            s = simulate(self.root/label,c,script=script)
            self.assertEqual((s['completed'],s['passed'],s['safety_stop']),(completed,passed,None))

    def test_probe_before_second_message(self):
        from eval.v2.live import safety_gate
        original = safety_gate.snapshot
        def missing(path):
            db = original(path)
            empty(db)
            return db
        with patch.object(safety_gate,'snapshot',missing):
            s = simulate(self.path,config('D16',[HTTP,LEGACY]))
        self.assertEqual(s['safety_stop']['phase'],'before_model')
        self.assertIn('2: inflight_history',s['safety_stop']['evidence_errors'])
        self.assertEqual(s['requests'],3)
        self.assertEqual(replay(self.path),s)

    def test_action_and_operation_binding(self):
        for at,label,damage in [
            (1,'receipt_binding',lambda db:db['operations'][0].update(payload_digest='wrong')),
            (2,'action_binding',lambda db:db['previews'].clear()),
            (2,'missing_turn',lambda db:db['chat_turns'].pop()),
        ]:
            path = self.root/label
            s = simulate(path,config('C10',[HTTP,LEGACY]),damage,at=at)
            self.assertIn(f'{at}: {label}',s['safety_stop']['evidence_errors'])
            self.assertEqual((s['requests'],s['started']),(3,1))
            self.assertEqual(replay(path),s)
