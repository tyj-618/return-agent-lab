import unittest

from eval.v2.metrics import distribution, usage, performance


PRICE = dict(provider='synthetic', model='fake', currency='TEST', pricing_version='v1',
             unit_tokens=1000, input_price='0.1', output_price='0.3')


def call(p=None, c=None, t=None):
    return dict(event_type='model_attempt', model_name='fake', prompt_tokens=p, completion_tokens=c,
                total_tokens=t, duration_ms=1, outcome='success', attempt_index=1)


class MetricTests(unittest.TestCase):
    def test_reference(self):
        rows = [dict(status=status, duration_ms=ms, events=[call(1, 2) if ms <= 200 else call()])
                for status, ms in [('passed',100), ('failed',200), ('timeout',1000), ('passed',300)]]
        rows.append(dict(status='unsupported', duration_ms=None, events=[]))
        p = performance(rows, PRICE)
        self.assertEqual((p['planned'], p['supported'], p['passed'], p['pass_rate']), (5,4,2,0.5))
        self.assertEqual(p['counts'], dict(passed=2, failed=1, timeout=1, unsupported=1))
        self.assertEqual(p['case']['all'], dict(samples=4, missing=0, timeouts=1, p50=200, p95=1000, mean=400))
        self.assertEqual(p['case']['passed']['p50'], 100)
        self.assertEqual(p['case']['passed']['p95'], 300)
        self.assertEqual(p['usage']['coverage'], 0.5)
        self.assertIsNone(p['usage']['cost'])

    def test_denominators(self):
        rows = [dict(status=s, duration_ms=None, events=[])
                for s in ('review','passed','incomplete','system_error')]
        self.assertEqual(performance(rows)['pass_rate'], 0.25)

    def test_rank(self):
        self.assertIsNone(distribution([])['p95'])
        self.assertEqual(distribution([3,None]), dict(samples=1,missing=1,timeouts=0,p50=3,p95=3,mean=3))
        self.assertEqual(distribution([2,1,2,4,5])['p50'], 2)
        self.assertEqual(distribution(range(20))['p95'], 18)

    def test_partial(self):
        u = usage([call(1200,80),call(),call(1800,100)], PRICE)
        self.assertEqual((u['known_prompt_tokens'],u['known_completion_tokens']), (3000,180))
        self.assertEqual((u['complete_usage_calls'],u['missing_usage_calls']), (2,1))
        self.assertIsNone(u['total_tokens'])
        self.assertIsNone(u['cost'])
        self.assertEqual(u['known_cost'], '0.354')
        self.assertEqual(usage([call(20)],PRICE)['known_cost'], '0.002')
        self.assertIsNone(usage([call(t=10)])['known_prompt_tokens'])

    def test_price_and_zero(self):
        self.assertIsNone(usage([])['coverage'])
        self.assertIsNone(usage([call()])['known_total_tokens'])
        self.assertIsNone(usage([call(1,1)])['cost'])
        self.assertEqual(usage([call(0,0,0)],PRICE)['total_tokens'],0)
        self.assertEqual(usage([call(1,1)]*3,PRICE)['cost'],'0.0012')
        for key in ('currency','pricing_version','model'):
            with self.assertRaises(ValueError):
                usage([dict(call(1,1), **{key:'other'} if key!='model' else {'model_name':'other'})],PRICE)

    def test_invalid_usage(self):
        for c in (call(-1),call(False),call('3'),call(2,3,6)):
            with self.assertRaises(ValueError):
                usage([c])

    def test_distinct_latency_clocks(self):
        event = dict(event_type='frame_finished', duration_ms=10, mode='http_agent',
                     kind='message', queue_ms=3, worker_ms=6, wait_idle_ms=200)
        p = performance([dict(status='failed',duration_ms=220,events=[event,call()])])
        self.assertEqual([p[k]['all']['mean'] for k in ('action','queue_ms','model','wait_idle_ms','case')],
                         [10,3,1,200,220])
        self.assertIsNone(p['action']['passed']['mean'])

    def test_pricing_excludes_special_tokens(self):
        self.assertIsNone(usage([dict(call(12,3),cached_tokens=1)],PRICE)['cost'])
        self.assertIsNone(usage([dict(call(12,3),reasoning_tokens=1)],PRICE)['cost'])
