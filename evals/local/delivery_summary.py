"""Optional offline delivery accounting for predeclared synthetic studies.

No metering, provider calls, filesystem access or gate decisions. Inputs are
manually reconciled, disjoint token receipts and independent task verdicts.
"""
import math

TOKEN_FIELDS = ("input", "cache_read", "cache_write", "output")
OUTCOMES = ("accepted", "rejected", "timeout", "unresolved", "infrastructure_invalid")


def _fields(record, fields, label):
    if type(record) is not dict or set(record) != set(fields):
        raise ValueError(f"{label}: expected exactly {', '.join(fields)}")


def _identifier(value):
    if type(value) is not str or not value or value != value.strip():
        raise ValueError("identifier must be a nonempty string without surrounding whitespace")
    return value


def _list(value):
    if type(value) is not list:
        raise ValueError("expected a list")
    return value


def _count(value):
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("token count must be a nonnegative integer or None")
    return value


def _minutes(value):
    if value is None:
        return None
    if type(value) not in (int, float) or value < 0:
        raise ValueError("duration must be finite nonnegative minutes or None")
    try:
        if math.isfinite(value):
            return value
    except OverflowError:
        pass
    raise ValueError("duration must be finite nonnegative minutes or None")


def _measurement(values, inventory_complete, *, minutes=False):
    known = [value for value in values if value is not None]
    unknown = len(values) - len(known)
    complete = inventory_complete and not unknown
    subtotal = None
    if known or complete:
        try:
            subtotal = math.fsum(known) if minutes else sum(known)
        except OverflowError as exc:
            raise ValueError("unrepresentable aggregate duration") from exc
    if minutes and subtotal is not None and not math.isfinite(subtotal):
        raise ValueError("unrepresentable aggregate duration")
    return {"known_subtotal": subtotal, "known_records": len(known),
            "unknown_records": unknown, "total": subtotal if complete else None}


def _arm(arm, planned, seen_receipts):
    _fields(arm, ("identity", "tasks"), "arm")
    identity = arm["identity"]
    _fields(identity, ("provider", "model", "tokenizer"), "meter identity")
    for value in identity.values():
        _identifier(value)
    outcomes, usage, elapsed, active = {}, [], [], []
    complete_tasks = 0
    for task in _list(arm["tasks"]):
        _fields(task, ("task_id", "outcome", "elapsed_minutes", "active_minutes",
                       "inventory_complete", "receipts"), "task")
        task_id = _identifier(task["task_id"])
        if task_id not in planned or task_id in outcomes:
            raise ValueError("unexpected or repeated task identifier")
        outcome = task["outcome"]
        if type(outcome) is not str or outcome not in OUTCOMES:
            raise ValueError("unknown delivery outcome")
        outcomes[task_id] = outcome
        elapsed.append(_minutes(task["elapsed_minutes"]))
        active.append(_minutes(task["active_minutes"]))
        if elapsed[-1] is not None and active[-1] is not None and active[-1] > elapsed[-1]:
            raise ValueError("single-operator active minutes exceed observed elapsed minutes")
        if type(task["inventory_complete"]) is not bool:
            raise ValueError("inventory_complete must be explicitly true or false")
        complete_tasks += int(task["inventory_complete"])
        for receipt in _list(task["receipts"]):
            _fields(receipt, ("receipt_id", "scope", *TOKEN_FIELDS), "receipt")
            receipt_id = _identifier(receipt["receipt_id"])
            if receipt_id in seen_receipts:
                raise ValueError("repeated receipt identifier")
            if receipt["scope"] != "exclusive":
                raise ValueError("only exclusive, non-overlapping usage receipts are allowed")
            seen_receipts.add(receipt_id)
            usage.append({field: _count(receipt[field]) for field in TOKEN_FIELDS})
    if set(outcomes) != planned:
        raise ValueError("include every predeclared task in each arm")
    by_outcome = {outcome: list(outcomes.values()).count(outcome) for outcome in OUTCOMES}
    inventory_complete = complete_tasks == len(planned)
    components = {field: _measurement([receipt[field] for receipt in usage], inventory_complete)
                  for field in TOKEN_FIELDS}
    complete_tokens = all(component["total"] is not None for component in components.values())
    total_tokens = sum(component["total"] for component in components.values()) if complete_tokens else None
    accepted = by_outcome["accepted"]
    # Preserve the exact ratio (including very large integer totals) without
    # rounding, dividing by zero, or conflating an unknown total with zero.
    per_accepted = {"tokens": total_tokens, "accepted": accepted} if complete_tokens and accepted else None
    return dict(identity), outcomes, {
        "assigned": len(planned), "outcomes": by_outcome,
        "inventory_complete_tasks": complete_tasks, "listed_receipts": len(usage),
        "token_components": components, "total_tokens": total_tokens,
        "tokens_per_accepted": per_accepted,
        "elapsed_minutes": _measurement(elapsed, True, minutes=True),
        "active_minutes": _measurement(active, True, minutes=True),
    }


def summarize_pairs(planned_tasks, baseline, candidate):
    """Summarize exactly two arms over the same nonempty, frozen task cohort.

    Receipt IDs must identify disjoint exclusive usage across both arms (never
    inclusive parent totals plus their children). The identity describes every
    receipt's provider, model and tokenizer with identical token semantics;
    callers must establish those facts, and complete inventories, independently.
    Report elapsed time through acceptance or the end of observation; active
    time is the single operator's work in that interval.
    """
    planned = {_identifier(task) for task in _list(planned_tasks)}
    if not planned or len(planned) != len(planned_tasks):
        raise ValueError("predeclare nonempty unique task identifiers")
    seen_receipts = set()
    left_id, left, left_summary = _arm(baseline, planned, seen_receipts)
    right_id, right, right_summary = _arm(candidate, planned, seen_receipts)
    if left_id != right_id:
        raise ValueError("provider, model and tokenizer must match between arms")
    pairs = {"both": 0, "baseline_only": 0, "candidate_only": 0, "neither": 0}
    for task_id in planned:
        a, b = left[task_id] == "accepted", right[task_id] == "accepted"
        key = "both" if a and b else "baseline_only" if a else "candidate_only" if b else "neither"
        pairs[key] += 1
    return {"identity": left_id, "baseline": left_summary, "candidate": right_summary,
            "acceptance_pairs": pairs}
