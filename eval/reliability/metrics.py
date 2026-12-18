import math
from collections import Counter, defaultdict

from .checks import check, classify, ISSUES


def latency(values):
    data = sorted(values)
    if not data:
        return dict.fromkeys(("mean", "p50", "p95", "p99", "max"))
    def ms(value):
        return round(value / 1e6, 6)
    result = {"mean": ms(sum(data)/len(data)), "max": ms(data[-1])}
    for p in (50, 95, 99):
        result[f"p{p}"] = ms(data[math.ceil(len(data)*p/100)-1])
    return result


def peak(calls, start, end):
    events = [(c[k], delta) for c in calls if start in c and end in c
              for k, delta in ((start, 1), (end, -1))]
    count = highest = 0
    for _, delta in sorted(events):
        count += delta
        highest = max(highest, count)
    return highest


def summarize(rounds, requests):
    by_round = defaultdict(list)
    for c in requests:
        by_round[c["id"]].append(c)
    groups = defaultdict(list)
    for r in rounds:
        groups[(r["case"], r["n"])].append(r)
    results = []
    total = Counter()
    failures = []
    for (case, n), rows in groups.items():
        stats = Counter(dict.fromkeys(ISSUES, 0))
        stats.update(planned_rounds=len(rows), planned_requests=n*len(rows),
                     completed_rounds=0, completed_requests=0, correct_rounds=0,
                     successful_responses=0, expected_conflicts=0, unexpected_conflicts=0,
                     unexpected_errors=0, lock_timeouts=0, recovery_successes=0, recovery_failures=0)
        times = defaultdict(list)
        wall = 0
        peaks = []
        for r in rows:
            calls = by_round[r["id"]]
            issues = check(r, calls)
            stats.update(issues)
            complete = (len(calls) == n and "after" in r and not r.get("error")
                        and all(c["status"] for c in calls))
            stats["completed_rounds"] += complete
            if complete and not any(issues.values()):
                stats["correct_rounds"] += 1
            else:
                failures.append(dict(id=r["id"], error=r.get("error"), issues=issues))
            wall += r.get("wall_ns", 0)
            peaks.append(peak(calls, "entered", "left"))
            for c in calls:
                kind = classify(case, c)
                stats[kind] += 1
                stats["lock_timeouts"] += int(c.get("lock_timeout", False))
                if c["status"]:
                    stats["completed_requests"] += 1
                    times["all"].append(c["end"]-c["start"])
                    times[kind].append(c["end"]-c["start"])
                if "acquired" in c:
                    times["begin"].append(c["acquired"]-c["entered"])
        total.update(stats)
        results.append(dict(case=case, n=n, counts=dict(stats), wall_ns=wall,
                            peak_workers=max(peaks), mean_peak=round(sum(peaks)/len(peaks), 2),
                            rps=round(stats["completed_requests"]*1e9/wall, 2) if wall else None,
                            latency_ms={k: latency(times[k]) for k in
                                        ("all", "successful_responses", "expected_conflicts", "begin")}))
    return dict(totals=dict(total), groups=results, failures=failures)
