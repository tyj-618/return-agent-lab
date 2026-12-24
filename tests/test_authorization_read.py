"""Single owner-scoped authorization read. Injected read changes are not races."""
from contextlib import closing
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from eval.v2.adapters import execute
from eval.v2.contracts import Event
from eval.v2.dataset import load
from eval.v2.fixtures import database
from eval.v2.runner import judge
from eval.v2.telemetry import Recorder, VERSION
from eval.v2.verify_events import check_frame, check_streams
from return_agent import store, tools
from tests import test_server_telemetry as telemetry


class AuthorizationRead(unittest.IsolatedAsyncioTestCase):
    drivers = ('sync_threaded', 'native_async')

    async def collect(self, driver, line, lookup):
        trace = telemetry.ServerTelemetry('test_no_model_tool')
        with patch.object(store, 'get_order_line', side_effect=lookup) as read:
            await trace.collect(telemetry.TEXT, text=f'订单行{line}退一件', driver=driver)
        read.assert_called_once_with(read.call_args.args[0], line, 'U001')
        self.assertEqual(trace.model.chat.call_count, 1)
        frame = trace.frame
        check_frame('http_agent', frame, trace.events[1:-1], mock=trace.model)
        for table in ('order_lines', 'confirmations', 'return_requests', 'previews'):
            self.assertEqual(frame.db[table], trace.rows[0][2].facts.initial[table])
        self.assertIsNone(frame.body.get('preview'))
        if frame.http == 200:
            self.assertEqual(frame.body['state'], 'idle')
            self.assertEqual(frame.body['reply'], frame.db['chat_sessions'][0]['last_reply'])
            self.assertEqual(frame.body, json.loads(frame.db['operations'][0]['response_json']))
        return trace

    def denial(self, trace, line):
        frame = trace.frame
        self.assertEqual(frame.http, 200)
        self.assertEqual(frame.body['reply'], tools.FORBIDDEN_MESSAGE)
        self.assertEqual(frame.decision, dict(line=line, quantity=1, reason='FORBIDDEN'))
        event, = trace.servers()
        self.assertEqual((event['source'], event['outcome'], event['code']),
                         ('server', 'rejected', 'FORBIDDEN'))
        turn = json.loads(frame.db['chat_turns'][0]['messages_json'])
        self.assertEqual(event['tool_call_id'], turn[-2]['tool_call_id'])
        self.assertIsNone(json.loads(turn[-2]['content'])['data'])
        self.assertEqual(turn[-1]['content'], frame.body['reply'])

    async def test_missing_then_visible(self):
        real = store.get_order_line
        for driver in self.drivers:
            with self.subTest(driver=driver):
                seen = []
                def change(*args):
                    seen.append(args[1:])
                    return None if len(seen)==1 else real(*args)
                self.denial(await self.collect(driver, 101, change), 101)
                self.assertEqual(seen, [(101, 'U001')])

    async def test_stable_foreign_or_missing(self):
        real = store.get_order_line
        for driver in self.drivers:
            for line in (501, 99101):
                with self.subTest(driver=driver, line=line):
                    self.denial(await self.collect(driver, line, real), line)

    async def test_visible_no_supplement(self):
        real = store.get_order_line
        for driver in self.drivers:
            with self.subTest(driver=driver):
                trace = await self.collect(driver, 101, real)
                self.assertEqual(trace.frame.http, 200)
                self.assertIsNone(trace.frame.body['reason_code'])
                self.assertEqual(trace.servers(), [])

    async def test_storage_unavailable_before_tool(self):
        for driver in self.drivers:
            for error in (store.StoreTimeout('slow'), store.StoreError('offline')):
                with self.subTest(driver=driver, error=type(error)):
                    trace = await self.collect(driver, 101, error)
                    self.assertEqual(trace.frame.http, 503)
                    self.assertEqual(trace.frame.body['code'], 'STORE_UNAVAILABLE')
                    self.assertFalse(trace.servers())
                    self.assertFalse(trace.frame.db['chat_turns'])

    async def test_source_tamper(self):
        real = store.get_order_line
        for driver in self.drivers:
            with self.subTest(driver=driver):
                trace = await self.collect(driver, 501, real)
                trace.servers()[0]['source'] = 'model'
                with self.assertRaises(ValueError):
                    trace.check()

    def test_miss_bound_to_owner_and_line(self):
        case = next(c for c in load() if c.id == 'C01')
        with database(case) as env, closing(store.connect(env.path)) as db:
            miss = tools.unavailable_line(db, 'U001', 501)
            for owner, line in [('U002', 501), ('U001', 101)]:
                with self.subTest(owner=owner, line=line):
                    result = tools.preview_return_request(miss, owner, line, 1)
                    self.assertFalse(result['ok'])
                    self.assertIsNone(result['data'])
                    self.assertEqual(result['error']['code'], 'INVALID_ARGUMENT')

    async def test_owner_change_after_read_with_active_preview(self):
        case = next(c for c in load() if c.id == 'C01')
        real = store.get_order_line
        for driver in self.drivers:
            with self.subTest(driver=driver), database(case) as env:
                reads = []

                def transfer(conn, line, owner):
                    row = real(conn, line, owner)
                    if line == 501:
                        reads.append((owner, row is None))
                        if len(reads) == 1:
                            # Sequential fault injection after the scoped SELECT.
                            with closing(store.connect(env.path)) as db, db:
                                db.execute("UPDATE order_lines SET owner_id='U001' WHERE order_line_id=501")
                    return row

                steps = [telemetry.preview(101, 1), telemetry.TEXT, telemetry.TEXT]
                mock = AsyncMock if driver == 'native_async' else Mock
                model = SimpleNamespace(model='script', agent_max_retries=0, chat=mock(side_effect=steps))
                turns = [Event(kind='message', text=t) for t in ('订单行101退一件', '换成订单行501退一件')]
                with patch.object(store, 'get_order_line', side_effect=transfer), Recorder(
                        'switch', case.id, 'http_agent') as rec:
                    obs = await execute('http_agent', env, 'U001', turns, engine=driver, model=model)
                self.assertFalse(rec.errors)
                self.assertEqual(reads, [('U001', True)])
                with closing(store.connect(env.path)) as db:
                    self.assertIsNotNone(real(db, 501, 'U001'))
                first, last = obs.facts.frames
                old = first.body['preview']['preview_id']
                self.assertEqual(last.http, 200)
                self.assertEqual(last.body['reason_code'], 'FORBIDDEN')
                self.assertIsNone(last.body['preview'])
                self.assertEqual(last.body['state'], 'idle')
                self.assertEqual([(p['preview_id'],p['status']) for p in last.db['previews']],
                                 [(old, 'superseded')])
                self.assertEqual(last.db['chat_sessions'][0]['last_reply'], tools.FORBIDDEN_MESSAGE)
                for table in ('return_requests', 'confirmations'):
                    self.assertEqual(last.db[table], obs.facts.initial[table])
                self.assertEqual([r['reserved_qty'] for r in last.db['order_lines']],
                                 [r['reserved_qty'] for r in obs.facts.initial['order_lines']])
                self.assertEqual(model.chat.call_count, 3)
                self.assertEqual([e['frame_index'] for e in rec.events
                                  if e['event_type']=='server_tool_call'], [2])
                meta = dict(schema_version=VERSION, run_id='switch', observation_errors=0,
                            collection_ms=rec.events[-1]['duration_ms'])
                check_streams(rec.events, meta, [(case,'http_agent',obs,judge(case,'http_agent',obs))],
                              mock=model)
