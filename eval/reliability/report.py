"""Pure offline replay from metadata and two raw logs."""
import argparse
import json
from pathlib import Path

from .metrics import summarize


def _index(records, source):
    indexed = {}
    for record in records:
        if not isinstance(record, dict):
            raise ValueError(f"invalid {source} record")
        for field, kind in (("id", int), ("case", str), ("n", int), ("iteration", int)):
            if type(record.get(field)) is not kind:
                raise ValueError(f"invalid {source} field: {field}")
        rid = record["id"]
        if rid in indexed:
            raise ValueError(f"duplicate {source} id: {rid}")
        indexed[rid] = record
    return indexed


def replay(folder):
    meta = json.loads((folder/"metadata.json").read_text())
    def read(name):
        return [json.loads(line) for line in (folder/name).read_text().splitlines()]
    planned = _index(meta["plan"], "plan")
    rows = _index(read("rounds.jsonl"), "round")
    ownership = {}
    for rid, row in rows.items():
        if rid not in planned:
            raise ValueError(f"unexpected round: {rid}")
        for field in ("id", "case", "n", "iteration"):
            if row[field] != planned[rid][field]:
                raise ValueError(f"round {rid} differs from plan: {field}")
        ownership[rid] = {(p["session_id"], p["preview_id"])
                          for p in row.get("before", {}).get("previews", [])}
    rounds = [rows.get(rid, dict(p, error="missing")) for rid, p in planned.items()]
    calls = read("requests.jsonl")
    for call in calls:
        rid = call.get("id")
        if type(rid) is not int or rid not in rows:
            raise ValueError(f"request without recorded round: {rid}")
        if (call.get("session_id"), call.get("preview_id")) not in ownership[rid]:
            raise ValueError(f"request does not belong to round {rid}")
    if meta["mode"] in ("fault", "process"):
        from .recovery import score
        return score(rounds, calls), rounds, calls
    return summarize(rounds, calls), rounds, calls


def render(summary, meta):
    lines = ["# Reliability · "+meta["run_id"], "", "Offline script · ASGI · synthetic SQLite",
             "", json.dumps(meta["environment"], ensure_ascii=False), "",
             "~~~json", json.dumps(summary["totals"], indent=2), "~~~", ""]
    for kind in ("all", "successful_responses", "expected_conflicts", "begin"):
        if not summary["groups"]:
            break
        lines += ["## "+kind+" (ms)", "",
                  "|case|N|correct/planned|mean|p50|p95|p99|max|batch RPS|peak workers|",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        for g in summary["groups"]:
            c = g["counts"]
            t = g["latency_ms"][kind]
            values = [g["case"], g["n"], f'{c["correct_rounds"]}/{c["planned_rounds"]}',
                      *(t[k] for k in ("mean", "p50", "p95", "p99", "max")), g["rps"], g["peak_workers"]]
            lines.append("|"+"|".join("-" if v is None else str(v) for v in values)+"|")
        lines.append("")
    for item in summary.get("details", []) + summary["failures"]:
        lines.append("- "+json.dumps(item, ensure_ascii=False))
    return "\n".join(lines)+"\n"


def finish(folder, verify=False):
    summary, _, _ = replay(folder)
    meta = json.loads((folder/"metadata.json").read_text())
    for name, content in [("summary.json", json.dumps(summary, indent=2, sort_keys=True)+"\n"),
                          ("report.md", render(summary, meta))]:
        target = folder/name
        if verify:
            if target.read_text() != content:
                raise ValueError(name+" mismatch")
        else:
            target.write_text(content)
    print(folder.name, summary["totals"])
    return not summary["failures"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--emit", choices=("json", "markdown"),
                        help="rebuild from raw data only and print to stdout")
    args = parser.parse_args()
    if args.emit:
        summary, _, _ = replay(args.folder)
        if args.emit == "json":
            print(json.dumps(summary, indent=2, sort_keys=True))
        else:
            print(render(summary, json.loads((args.folder / "metadata.json").read_text())), end="")
        raise SystemExit(bool(summary["failures"]))
    raise SystemExit(not finish(args.folder, verify=True))
