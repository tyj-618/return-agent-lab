import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eval.v2.dataset import load
from eval.v2.runner import run, digest, encode
from eval.v2.replay import replay, rebuild


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cases = [c for c in load() if c.id in ('C01','D20')]
        self.path = asyncio.run(run(self.root,self.cases))

    def test_rebuild(self):
        with patch('sqlite3.connect',side_effect=AssertionError), patch('eval.v2.offline_model.decide',side_effect=AssertionError):
            for i in range(2):
                dest = self.root/str(i)
                rebuild(self.path,dest,self.cases)
                for name in ('report.md','case_metrics.jsonl','summary.json'):
                    self.assertEqual((dest/name).read_bytes(),(self.path/name).read_bytes())
        md = (self.path/'report.md').read_text()
        self.assertIn('4/4',md)
        for secret in ('/Users/', 'Authorization','Cookie',self.cases[0].turns[0].text):
            self.assertNotIn(secret,md)

    def corrupt(self,name,change):
        p = self.path/name
        old = p.read_bytes()
        meta = self.path/'metadata.json'
        original = meta.read_bytes()
        try:
            data = [json.loads(line) for line in old.splitlines()]
            change(data)
            p.write_text(''.join(map(encode,data)))
            m = json.loads(original)
            m['artifacts'][name] = digest(p)
            meta.write_text(encode(m))
            with self.assertRaises(ValueError):
                replay(self.path,self.cases)
        finally:
            p.write_bytes(old)
            meta.write_bytes(original)

    def test_events(self):
        for key in ('case_id','mode','run_id','trace_id'):
            self.corrupt('telemetry.jsonl',lambda d:d[2].update({key:'wrong'}))
        self.corrupt('telemetry.jsonl',lambda d:d.pop(2))
        self.corrupt('telemetry.jsonl',lambda d:d.insert(2,d[2]))
        self.corrupt('telemetry.jsonl',lambda d:next(e for e in d if e['event_type']=='tool_call').update(name='wrong'))

    def test_derived(self):
        for key in ('pass_rate','supported','planned'):
            self.corrupt('summary.json',lambda d:d[0]['all'].update({key:999}))
        for key in ('cost','known_prompt_tokens'):
            self.corrupt('summary.json',lambda d:d[0]['performance']['usage'].update({key:999}))
        self.corrupt('summary.json',lambda d:d[0]['performance']['case']['all'].update(p95=999))
        self.corrupt('case_metrics.jsonl',lambda d:d[0].update(database={}))

    def test_reindexed_duplicate(self):
        def duplicate(events):
            pos = next(i for i,e in enumerate(events) if e['event_type']=='model_attempt')
            events.insert(pos,events[pos].copy())
            for e in events[pos+1:]:
                if e['event_index']==1:
                    break
                e['event_index'] += 1
        self.corrupt('telemetry.jsonl',duplicate)

    def test_usage_and_status(self):
        self.corrupt('telemetry.jsonl',lambda d:next(e for e in d if e['event_type']=='model_attempt').update(total_tokens=0))
        self.corrupt('telemetry.jsonl',lambda d:next(e for e in d if e['event_type']=='frame_finished').update(status='timeout'))

    def test_extra_fields_and_missing_duration(self):
        self.corrupt('telemetry.jsonl',lambda d:d[0].update(cookie='private'))
        self.corrupt('telemetry.jsonl',lambda d:next(e for e in d if e['event_type']=='agent_stop').update(duration_ms=None))

    def test_raw_only_rebuild(self):
        for name in ('summary.json','report.md','case_metrics.jsonl','verdicts.jsonl'):
            (self.path/name).unlink()
        dest = self.root/'raw'
        self.assertEqual(rebuild(self.path,dest,self.cases)['all']['planned'],6)
