import json
import unittest
from copy import deepcopy
from pathlib import Path

from eval.async_eval import evaluate, peak, replay, verify


class ReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_recompute(self):
        data = await evaluate(sizes=(2,), repeat=1)
        self.assertEqual(replay(data), data["summary"])
        for change in ("operation", "context", "threads", "plan", "timing"):
            with self.subTest(change=change):
                bad = deepcopy(data)
                run = bad["runs"][0]
                if change == "operation":
                    run["after"]["operations"][0]["trace_id"] = "other"
                elif change == "context":
                    run["requests"][0]["inputs"].pop()
                elif change == "threads":
                    run["db"][0][0] = run["loop"]
                elif change == "plan":
                    bad["runs"].pop()
                else:
                    run["requests"][0]["end"] = -1
                with self.assertRaises(ValueError):
                    replay(bad)


class ThreadIntervalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[1] / "docs/v2/async-experiment.json"
        cls.data = json.loads(path.read_text())

    def test_one_corrupted_batch_cannot_hide_behind_group_peak(self):
        data = deepcopy(self.data)
        run = next(r for r in data["runs"] if r["case"] == "B" and r["mode"] == "sync_threaded")
        self.assertGreater(peak(run["model"]), 1)
        for interval in run["model"] + run["db"]:
            interval[0] = run["model"][0][0]
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            replay(data)

    def test_sync_model_overlap(self):
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            peak([[7, 4, 8, 1], [7, 1, 6, 0]], threads=True)

    def test_sync_model_and_db_cross_overlap(self):
        # Two individually sequential request timelines. Only the second
        # request's first DB unit overlaps the first request's last model call.
        run = deepcopy(next(r for r in self.data["runs"] if r["case"] == "A"
                            and r["n"] == 4 and r["mode"] == "sync_threaded"))
        run["model"], run["db"] = [], []
        starts = [(0, 1, 2, 3, 4, 5), (4, 6, 7, 8, 9, 10), range(11, 17), range(17, 23)]
        for i, times in enumerate(starts):
            run["requests"][i].update(start=times[0], end=times[-1]+1)
            for j, start in enumerate(times):
                target = run["model"] if j in (2, 4) else run["db"]
                target.append([1, start, start+1, i])
        self.assertEqual(peak(run["db"]), 1)
        self.assertEqual(peak(run["model"]), 1)
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            self.check_batch(run)

    def check_batch(self, run):
        key = tuple(run[k] for k in ("case", "n", "iteration", "mode"))
        verify(run, key, self.data["runs"][0]["requests"][0]["inputs"])

    def test_native_db_overlap(self):
        run = deepcopy(next(r for r in self.data["runs"] if r["mode"] == "native_async"
                            and peak(r["db"]) > 1))
        for interval in run["db"]:
            interval[0] = run["db"][0][0]
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            self.check_batch(run)

    def test_native_model_overlap_is_allowed(self):
        run = next(r for r in self.data["runs"] if r["mode"] == "native_async" and r["case"] == "D")
        self.assertEqual(peak(run["model"]), 4)
        self.assertEqual({x[0] for x in run["model"]}, {run["loop"]})
        self.check_batch(run)

    def test_touching_intervals(self):
        self.assertEqual(peak([[7, 4, 8, 1], [7, 1, 4, 0]], threads=True), 1)

    def test_thread_reuse_across_batches(self):
        data = deepcopy(self.data)
        for run in data["runs"]:
            if run["case"] == "A" and run["n"] == 1 and run["mode"] == "sync_threaded":
                for interval in run["model"] + run["db"]:
                    interval[0] = 7
        self.assertEqual(replay(data), data["summary"])
