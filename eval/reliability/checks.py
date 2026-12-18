"""Judge persisted facts independently of HTTP success counts."""
from collections import Counter

ISSUES = ("duplicate_requests_created excessive_reservations duplicate_confirmations "
          "invalid_preview_bindings partial_transaction_writes incorrect_version_advances "
          "inconsistent_receipts foreign_key_violations incorrect_reservations "
          "wrong_outcomes").split()


def classify(case, call):
    status = call["status"]
    if status == 200:
        return "successful_responses"
    if status == 409:
        expected = {"B": "VERSION_CONFLICT", "C": "VERSION_CONFLICT", "D": "PLAN_CHANGED"}
        if case in expected and call["code"] == expected[case]:
            return "expected_conflicts"
        return "unexpected_conflicts"
    return "unexpected_errors"


def binding(p, c, r):
    return (c and r and c["status"] == "used" and c["request_id"] == r["request_id"]
            and r["status"] == "submitted" and c["user_id"] == p["owner_id"] == r["owner_id"]
            and c["expires_at"] == p["expires_at"] and c["plan_hash"] == p["plan_hash"]
            and all(c[k] == p[k] == r[k] for k in ("order_line_id", "quantity", "policy_version")))


def check(row, calls):
    issues = dict.fromkeys(ISSUES, 0)
    if "after" not in row:
        issues["wrong_outcomes"] = 1
        return issues
    case, n = row["case"], row["n"]
    old, db = row["before"], row["after"]
    success = [c for c in calls if c["status"] == 200]
    cancel = case == "C" and any(c["action"] == "cancel" for c in success)
    target = n if case == "E" else int(not cancel)
    expected = n if case in ("A", "E") else 1
    outcomes = Counter(classify(case, c) for c in calls)
    issues["wrong_outcomes"] = int(len(success) != expected or
                                  outcomes["expected_conflicts"] != n-expected or len(calls) != n)
    if (len({c["key"] for c in calls}) != (1 if case == "A" else n)
            or sum(c["action"] == "cancel" for c in calls) != (n//2 if case == "C" else 0)
            or len({c["session_id"] for c in calls}) != (n if case in ("D", "E") else 1)):
        issues["wrong_outcomes"] = 1
    issues["foreign_key_violations"] = len(db["fk"])
    requests, confirmations = db["requests"], db["confirmations"]
    issues["duplicate_requests_created"] = max(0, len(requests)-target)
    issues["duplicate_confirmations"] = max(0, len(confirmations)-target)
    for records, metric in ((requests, "duplicate_requests_created"),
                            (confirmations, "duplicate_confirmations")):
        per_line = Counter(r["order_line_id"] for r in records)
        issues[metric] = max(issues[metric], sum(count-1 for count in per_line.values()))
    by_id = {c["confirmation_id"]: c for c in confirmations}
    by_request = {r["confirmation_id"]: r for r in requests}
    winners = {c["session_id"]: c for c in success}
    previews = {p["session_id"]: p for p in old["previews"]}
    final = {p["session_id"]: p for p in db["previews"]}
    reached = {s["session_id"]: s for s in db["sessions"]}
    ops = {(o["session_id"], o["op_key"]): o for o in db["operations"] if o["op_key"] != "prepare"}
    turns = Counter((t["session_id"], t["turn_no"]) for t in db["turns"])
    expected_turns = Counter()
    need = Counter()
    issues["partial_transaction_writes"] = int(
        len(requests) != target or len(confirmations) != target or
        len(db["previews"]) != len(previews) or len(reached) != len(previews)
        or len(winners) != (n if case == "E" else 1))
    if (db.get("seed_requests") != old.get("seed_requests")
            or set(old["lines"]) != set(db["lines"])):
        issues["partial_transaction_writes"] = 1
    for sid, original in previews.items():
        p = final.get(sid, {})
        s = reached.get(sid, {})
        won = sid in winners
        version = 1 + int(won)
        expected_turns.update((sid, i) for i in range(1, version + 1))
        if s.get("version") != version:
            issues["incorrect_version_advances"] += 1
        status = ("cancelled" if cancel else "consumed") if won else "invalid"
        state = ("cancelled" if cancel else "submitted") if won else "idle"
        cid = p.get("confirmation_id")
        r = by_request.get(cid)
        valid = p.get("status") == status and all(
            p.get(k) == v for k, v in original.items()
            if k not in ("status", "confirmation_id", "updated_at")
        )
        if status == "consumed":
            need[str(original["order_line_id"])] += original["quantity"]
            valid = valid and binding(original, by_id.get(cid), r)
        else:
            valid = valid and cid is None
        if not valid:
            issues["invalid_preview_bindings"] += 1
        if s.get("state") != state or s.get("request_id") != winners.get(sid, {}).get("request_id"):
            issues["partial_transaction_writes"] = 1
        if r and winners.get(sid, {}).get("request_id") != r["request_id"]:
            issues["inconsistent_receipts"] += 1
    if turns != expected_turns:
        issues["incorrect_version_advances"] += 1
    for line, (reserved, purchased) in old["lines"].items():
        quantities = db["lines"].get(line)
        if (not isinstance(quantities, list) or len(quantities) != 2
                or any(type(q) is not int for q in quantities)):
            issues["incorrect_reservations"] += 1
            continue
        new, current_purchased = quantities
        expected_reserved = reserved + need[line]
        issues["excessive_reservations"] += int(
            new > purchased or new > current_purchased or new > expected_reserved)
        issues["incorrect_reservations"] += int(
            new != expected_reserved or current_purchased != purchased)
    if case == "A" and len({(c["trace_id"], c["request_id"], c["key"])
                            for c in success}) != 1:
        issues["inconsistent_receipts"] += 1
    prepared = [o for o in db["operations"] if o["op_key"] == "prepare"]
    issues["inconsistent_receipts"] += int(prepared != old["operations"])
    receipts = set()
    for c in calls:
        if c["status"] == 200 or (case == "D" and c["code"] == "PLAN_CHANGED"):
            key = c["session_id"], c["key"]
            receipts.add(key)
            op = ops.get(key, {})
            ok = c["status"] == 200
            if (not c["trace_id"] or op.get("trace_id") != c["trace_id"]
                    or op.get("action") != c["action"] or op.get("body") != c["body"]
                    or op.get("http") != c["status"]
                    or op.get("status") != ("succeeded" if ok else "rejected")
                    or ok and (c["version"] != 2 or c["returned_sid"] != c["session_id"]
                               or c["returned_pid"] != c["preview_id"]
                               or c["state"] != ("cancelled" if cancel else "submitted")
                               or c["request_id"] != reached.get(c["session_id"], {}).get("request_id"))):
                issues["inconsistent_receipts"] += 1
    issues["inconsistent_receipts"] += int(set(ops) != receipts)
    return issues
