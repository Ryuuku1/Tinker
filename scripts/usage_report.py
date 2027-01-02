"""Tokens and estimated cost per workflow, from the local transcripts of coding-agent hosts.

    python scripts/usage_report.py [--days 7] [--json] [--cache-detail] [--claude-dir DIR] [--codex-dir DIR]

Both hosts scan ordinary descendants of their selected roots (the roots themselves may be aliases); linked/reparse
entries below those roots are skipped without following them; the optional diagnostic counts observed skipped entries,
not missing transcripts. Pathname checks are not atomic with concurrent filesystem changes.
Claude Code: *.jsonl under the projects folder (subagent transcripts count toward their parent session) changed in
the last N days; one compatible observed usage receipt per response across eligible files. A session is attributed
to the first Tinker workflow it used (a Skill tool call or slash command naming tinker); a plain tinker is the front door; anything else is "other". The workflow
table counts resolved responses in those files, so a chat that began before the window counts in full. The cache lines count
only requests made inside the window, by request time, each response once across all files: the share read from the
prompt cache, the cost split, likely expired-cache rebuilds, compactions, the first request of a new chat per project
folder, the helpers' share and the advisor's calls (main and helper, each response once, priced at the advisor's own
model; the workflow table's cost includes them, its token columns do not). Costs are estimates at API list prices (PRICES_AS_OF) and are comparable between weeks
and workflows, not with an invoice. Incompatible, invalid or unidentified observations are flagged; missing or unreadable
records cannot be inventoried. Copied responses are attributed to the oldest eligible file by modification time.
Request-only identities cannot reconcile across independent files without an explicit local message alias.
Cache heuristics exclude unverifiable timestamps/side attribution and incomplete histories. Expiry is a heuristic
based on the prior observed pure TTL and model, not proven eviction. Tool counts are observed lower bounds.
Codex: last observed valid cumulative token trajectory per distinct thread, grouped by root session, tokens only.
Compatible copied snapshots count once; ambiguous or invalid observed counters are omitted and flagged.
A native context-window limit marker or malformed known event envelope ends the usable trajectory; only a compatible,
observed prior prefix is counted and flagged as partial. This is not a
complete transcript inventory or verified provider billing. Antigravity is not supported. Message content is never
printed. Standard library only.
"""
import argparse
import json
import math
import re
import stat
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

PRICES_AS_OF = "2026-11"
# USD per million tokens: input, output, cache read. Cache writes cost 1.25x input (5 minutes) or 2x input (1 hour).
PRICES = {"fable": (8.0, 40.0, 0.20), "opus": (4.0, 20.0, 0.20), "sonnet": (2.0, 10.0, 0.10), "haiku": (0.10, 0.50, 0.01)}
COMMAND = re.compile(r"<command-name>/(tinker[^<\s]*)")
CODEX_SKILL = re.compile(r"<skill>\s*<name>([^<\s]*tinker[^<\s]*)</name>|\$(tinker[\w:-]*)")
FRONT_DOOR = "front-door"
FIELDS = ("input", "cache_read", "cache_write", "output")


def family(model):
    model = (model or "").lower()
    return next((name for name in PRICES if name in model), None)


def workflow_from_name(name):
    """tinker:implement, tinker-implement, tinker:tinker-implement -> implement; plain tinker -> front-door."""
    tokens = [token for token in re.split(r"[:\-_/ .]+", (name or "").lower()) if token]
    if "tinker" not in tokens:
        return None
    rest = [token for token in tokens if token != "tinker"]
    return "-".join(rest) or FRONT_DOOR


def cost_parts(model, usage):
    """Estimated USD for one request split into input, read, write and output, or None for a model without prices."""
    name = family(model)
    if not name:
        return None
    price_in, price_out, price_read = PRICES[name]
    write_1h = min(usage["cache_write_1h"], usage["cache_write"])
    write_5m = usage["cache_write"] - write_1h  # a write with no split counts as 5-minute
    return {"input": usage["input"] * price_in / 1e6, "read": usage["cache_read"] * price_read / 1e6,
            "write": (write_5m * 1.25 + write_1h * 2) * price_in / 1e6, "output": usage["output"] * price_out / 1e6}


def request_cost(model, usage):
    """Estimated USD for one request, or None for a model without prices."""
    parts = cost_parts(model, usage)
    return None if parts is None else sum(parts.values())


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def finite_json_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("nonfinite JSON number")
    return parsed


def reject_json_constant(value):
    raise ValueError("nonfinite JSON constant")


def read_jsonl(path, on_invalid=None):
    """Observe complete JSON objects only; do not silently repair malformed input."""
    def invalid(reason):
        if on_invalid is not None:
            on_invalid(reason)

    try:
        with open(path, "rb") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line.decode("utf-8"), object_pairs_hook=unique_json_object,
                                       parse_constant=reject_json_constant, parse_float=finite_json_float)
                except (ValueError, RecursionError, OverflowError):
                    invalid("malformed_records")
                    continue
                if isinstance(entry, dict):
                    yield entry
                else:
                    invalid("malformed_records")
    except OSError:
        invalid("unreadable_files")


def message_texts(message):
    content = message.get("content")
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                yield block["text"]


def claude_workflow(entry):
    message = entry.get("message")
    if not isinstance(message, dict):
        return None
    if entry.get("type") == "assistant" and isinstance(message.get("content"), list):
        for block in message["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Skill":
                skill = (block.get("input") or {}).get("skill") if isinstance(block.get("input"), dict) else None
                if isinstance(skill, str) and workflow_from_name(skill):
                    return workflow_from_name(skill)
    elif entry.get("type") == "user":
        for text in message_texts(message):
            found = COMMAND.search(text)
            if found and workflow_from_name(found.group(1)):
                return workflow_from_name(found.group(1))
    return None


def new_session():
    return {"workflow": None, "requests": 0, "input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "cost": 0.0,
            "unpriced": set(), "seen": set()}


def claude_key(entry):
    """Only explicit response/request identities; no transcript content used as identity."""
    message = entry.get("message") or {}
    return codex_id(message.get("id")), codex_id(entry.get("requestId"))


def checked_claude_usage(raw):
    """One observed complete usage tuple; never synthesize independent per-column maxima."""
    if not isinstance(raw, dict):
        return None

    def valid(n):
        return type(n) is int and 0 <= n <= (1 << 63) - 1

    required = ("input_tokens", "output_tokens")
    if any(not valid(raw.get(k)) for k in required):
        return None
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        if key in raw and not valid(raw[key]):
            return None
    split = raw.get("cache_creation")
    if split is not None and not isinstance(split, dict):
        return None
    split = split or {}
    keys = ("ephemeral_1h_input_tokens", "ephemeral_5m_input_tokens")
    if any(k in split and not valid(split[k]) for k in keys):
        return None
    split_known = any(k in split for k in keys)
    one_hour, five_minutes = (split.get(k, 0) for k in keys)
    write = raw.get("cache_creation_input_tokens", one_hour + five_minutes)
    if not valid(write) or (split_known and one_hour + five_minutes != write):
        return None
    return {"input": raw["input_tokens"], "output": raw["output_tokens"],
            "cache_read": raw.get("cache_read_input_tokens", 0), "cache_write": write,
            "cache_write_1h": one_hour, "split_known": split_known,
            "ttl": (60 if one_hour == write else 5 if one_hour == 0 else None)
                   if write and split_known else None}


def checked_claude_receipt(message):
    raw = message.get("usage")
    usage = checked_claude_usage(raw)
    model = message.get("model")
    if usage is None or (model is not None and not isinstance(model, str)):
        return None
    iterations = raw.get("iterations")
    if iterations is not None and (not isinstance(iterations, list)
                                    or any(not isinstance(item, dict) for item in iterations)):
        return None
    advisor = []
    for item in iterations or []:
        if item.get("type") != "advisor_message":
            continue
        part, name = checked_claude_usage(item), item.get("model")
        if part is None or (name is not None and not isinstance(name, str)):
            return None
        advisor.append((name, part))
    return {"model": model, "usage": usage, "advisor": advisor}


def usage_dominates(new, old):
    if any(new[field] < old[field] for field in FIELDS):
        return False
    if old["cache_write"] and old["split_known"] and not new["split_known"]:
        return False
    if old["split_known"] and new["split_known"]:
        if new["cache_write_1h"] < old["cache_write_1h"]:
            return False
        if new["cache_write"] - new["cache_write_1h"] < old["cache_write"] - old["cache_write_1h"]:
            return False
    return True


def model_usage_dominates(new_model, new_usage, old_model, old_usage):
    return (not old_model or new_model == old_model) and usage_dominates(new_usage, old_usage)


def receipt_dominates(new, old):
    return (model_usage_dominates(new["model"], new["usage"], old["model"], old["usage"])
            and len(new["advisor"]) >= len(old["advisor"])
            and all(model_usage_dominates(nm, nu, om, ou)
                    for (nm, nu), (om, ou) in zip(new["advisor"], old["advisor"])))


def dominant_receipt(observations):
    # A dominating receipt, if one exists, dominates every provisional candidate. Find it
    # in a linear scan, then verify it against every observation; never merge their fields.
    best = observations[0]
    for observation in observations[1:]:
        if receipt_dominates(observation, best):
            best = observation
    return best if all(receipt_dominates(best, old) for old in observations) else None


def claude_subagent_scope(path, directory=None, eligible=()):
    """Return (root-session directory, ambiguous root) for a helper transcript.

    The reserved directory belongs to the outer root, including nested workers.
    The usual projects root (project/session/subagents) and a caller-selected
    project root (session/subagents) use the same path rules.
    """
    if directory is None:
        return (path.parent.parent if path.parent.name == "subagents" else None), False
    parts = path.relative_to(directory).parts
    markers = [index for index, part in enumerate(parts[:-1]) if index >= 1 and part == "subagents"]
    if not markers:
        return None, False
    index = markers[0]
    if index == 1 and len(markers) > 1 and markers[1] == 2:
        # Consecutive reserved names are ambiguous between the two root
        # layouts. Use only a unique already-eligible sibling transcript;
        # never inspect an old or missing parent or guess between both roots.
        shallow = Path(directory) / parts[0]
        canonical = shallow / parts[1]
        shallow_seen = shallow.with_name(shallow.name + ".jsonl") in eligible
        canonical_seen = canonical.with_name(canonical.name + ".jsonl") in eligible
        if shallow_seen == canonical_seen:
            return None, True
        index = 1 if shallow_seen else 2
    return Path(directory).joinpath(*parts[:index]), False


def claude_ledger(paths, directory=None):
    """Read eligible transcript files once; keep only measurements and attribution metadata."""
    files, aliases, local_aliases, candidates, request_ids = {}, {}, {}, {}, {}
    quality = dict.fromkeys(("invalid_snapshots", "unidentified_snapshots", "ambiguous_responses",
                            "unverified_request_times", "ambiguous_cache_attribution", "unidentified_tool_responses",
                            "malformed_records", "unreadable_files", "ambiguous_helper_parent_paths"), 0)
    # Freeze deterministic ownership once: modification time is a heuristic, not origin proof.
    now = time.time()
    ordered = sorted(paths, key=lambda p: (mtime(p), str(p)))
    eligible = set(ordered)
    for path in ordered:
        record = files.setdefault(path, {"workflow": None, "rows": [], "incomplete": False})
        parent, ambiguous = claude_subagent_scope(path, directory, eligible)
        helper = parent is not None or ambiguous
        quality["ambiguous_helper_parent_paths"] += ambiguous

        def invalid(reason):
            quality[reason] += 1
            record["incomplete"] = True

        for entry in read_jsonl(path, invalid):
            if not record["workflow"]:
                record["workflow"] = claude_workflow(entry)
            if entry.get("type") != "assistant":
                continue
            message = entry.get("message")
            if not isinstance(message, dict):
                # An explicit requestId is evidence of an observation even if
                # its message/usage is damaged. No-request control entries still
                # do not establish an API response.
                mid, rid = None, codex_id(entry.get("requestId"))
                if not rid:
                    if entry.get("requestId") is not None:
                        invalid("invalid_snapshots")
                    continue
                message = {}
            else:
                mid, rid = claude_key(entry)
            if "usage" not in message and not (mid or rid):
                continue
            if mid and rid:
                aliases.setdefault(rid, set()).add(mid)
                local_aliases.setdefault((path, rid), set()).add(mid)
            receipt = checked_claude_receipt(message)
            if receipt is None:
                quality["invalid_snapshots"] += 1
                record["incomplete"] = True
            blocks = message.get("content")
            tool_ids, anonymous = set(), 0
            for block in blocks if isinstance(blocks, list) else ():
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                tool_id = codex_id(block.get("id"))
                if tool_id:
                    tool_ids.add(tool_id)
                else:
                    anonymous += 1
            sidechain = entry.get("isSidechain", False)
            side = (helper or sidechain) if type(sidechain) is bool else None
            record["rows"].append({"mid": mid, "rid": rid, "receipt": receipt, "when": stamp(entry.get("timestamp")),
                                   "side": side, "agent": codex_id(entry.get("agentId")),
                                   "tool_ids": tool_ids, "anonymous_tools": anonymous})
    metadata = {}
    for path, record in files.items():
        for row in record["rows"]:
            mid, rid, receipt = row["mid"], row["rid"], row.pop("receipt")
            known = aliases.get(rid, set()) if rid else set()
            if mid:
                key = ("message", mid)
            elif rid and len(known) == 1 and local_aliases.get((path, rid)) == known:
                key = ("message", next(iter(known)))
            elif rid and not known:
                key = ("request", rid)
            else:
                quality["unidentified_snapshots"] += 1
                record["incomplete"] = True
                continue
            row["key"] = key
            meta = metadata.setdefault(key, {"owner": path, "start": None, "end": None, "time_verified": True,
                                              "sides": set(), "agents": set(), "tool_ids": set(), "paths": set(),
                                              "anonymous": False, "max_row_tools": 0})
            meta["paths"].add(path)
            when = row["when"]
            if when is None or when > now:
                meta["time_verified"] = False
            else:
                meta["start"] = when if meta["start"] is None else min(meta["start"], when)
                meta["end"] = when if meta["end"] is None else max(meta["end"], when)
            meta["sides"].add(row["side"])
            if row["side"] and row["agent"]:
                meta["agents"].add(row["agent"])
            meta["tool_ids"].update(row["tool_ids"])
            meta["anonymous"] |= bool(row["anonymous_tools"])
            meta["max_row_tools"] = max(meta["max_row_tools"], len(row["tool_ids"]) + row["anonymous_tools"])
            if rid:
                request_ids.setdefault(key, set()).add(rid)
            if receipt is not None:
                candidates.setdefault(key, []).append(receipt)
    resolved = {}
    zero_usage = set()
    for key, observations in candidates.items():
        best = dominant_receipt(observations)
        if (best is None or len(request_ids.get(key, ())) > 1
                or (key[0] == "request" and len(metadata[key]["paths"]) > 1)):
            quality["ambiguous_responses"] += 1
            continue
        counts = [best["usage"], *(part for _, part in best["advisor"])]
        if not any(usage[field] for usage in counts for field in FIELDS):
            zero_usage.add(key)
            continue
        meta = metadata[key]
        side_verified = len(meta["sides"]) == 1 and None not in meta["sides"] and len(meta["agents"]) <= 1
        quality["unverified_request_times"] += not meta["time_verified"]
        quality["ambiguous_cache_attribution"] += not side_verified
        quality["unidentified_tool_responses"] += meta["anonymous"]
        # Anonymous tool blocks can repeat and/or acquire IDs in later rows. The larger
        # of distinct observed IDs and any one row's tool count is a conservative lower bound.
        tools = max(len(meta["tool_ids"]), meta["max_row_tools"])
        resolved[key] = {**best, "owner": meta["owner"], "start": meta["start"], "end": meta["end"],
                         "cache_eligible": meta["time_verified"] and side_verified,
                         "side": next(iter(meta["sides"])) if side_verified else None,
                         "agent": next(iter(meta["agents"]), None) if side_verified else None, "tools": tools}
    for record in files.values():
        for row in record["rows"]:
            key = row.get("key")
            if key not in zero_usage and (key not in resolved or not resolved[key]["cache_eligible"]):
                record["incomplete"] = True
    quality["partial"] = any(quality.values())
    return files, resolved, now, quality


def read_claude_session(files, session, ledger=None, seen=None):
    records, resolved, _, _ = claude_ledger(files) if ledger is None else ledger
    seen = session["seen"] if seen is None else seen
    for path in files:
        record = records[path]
        if not session["workflow"]:
            session["workflow"] = record["workflow"]
        for row in record["rows"]:
            key = row.get("key")
            if key not in resolved or key in seen or resolved[key]["owner"] != path:
                continue
            seen.add(key)
            receipt = resolved[key]
            usage = receipt["usage"]
            session["requests"] += 1
            for field in FIELDS:
                session[field] += usage[field]
            for model, part in [(receipt["model"], usage), *receipt["advisor"]]:
                cost = request_cost(model, part)
                if cost is None:
                    session["unpriced"].add(str(model or "unknown"))
                else:
                    session["cost"] += cost


def scan_recent(directory, pattern, days, scope):
    """Eligible files and whether the selected root was identified as a directory."""
    def discovery_error():
        if scope is not None:
            scope["discovery_errors"] = scope.get("discovery_errors", 0) + 1

    cutoff = time.time() - days * 86400
    found = []
    root = Path(directory)
    # Only the selected root may be an alias. Unlike is_dir(), stat() lets
    # a failed observation be distinguished from an absent optional root.
    try:
        if not stat.S_ISDIR(root.stat().st_mode):
            return [], False
    except (FileNotFoundError, NotADirectoryError):
        return [], False
    except (OSError, ValueError):
        discovery_error()
        return [], False
    pending = [root]
    while pending:
        folder = pending.pop()
        try:
            for path in folder.iterdir():
                try:
                    info = path.lstat()
                except OSError:
                    discovery_error()
                    continue
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    if scope is not None:
                        scope["skipped_redirected_entries"] = scope.get("skipped_redirected_entries", 0) + 1
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode) and path.match(pattern) and info.st_mtime >= cutoff:
                    found.append(path)
        except OSError:
            discovery_error()
    return sorted(found), True


def recent(directory, pattern, days, scope=None):
    return scan_recent(directory, pattern, days, scope)[0]


def claude_sessions(directory, days, ledger=None):
    ledger = claude_ledger(recent(directory, "*.jsonl", days), directory) if ledger is None else ledger
    groups = {}
    # The ledger shares the same deterministic ownership with the cache view.
    helpers = set()
    for path in ledger[0]:
        parent, ambiguous = claude_subagent_scope(path, directory, ledger[0])
        if parent is not None or ambiguous:
            helpers.add(path)
        key = (str(parent.parent), parent.name) if parent is not None else (str(path.parent), path.stem)
        groups.setdefault(key, []).append(path)
    sessions, seen = [], set()
    for files in groups.values():
        files.sort(key=lambda path: (path in helpers, str(path)))
        session = new_session()
        read_claude_session(files, session, ledger, seen)
        if session["requests"]:
            sessions.append(session)
    return sessions


def stamp(value):
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return when.timestamp() if when.utcoffset() is not None else None
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None


def cache_threads(path, ledger):
    """[(is_helper, resolved observed requests)] for each chat/helper thread."""
    records, resolved, _, _ = ledger
    threads = {}
    for row in records[path]["rows"]:
        key = row.get("key")
        receipt = resolved.get(key)
        if receipt is None or not receipt["cache_eligible"]:
            continue
        side = receipt["side"]
        requests = threads.setdefault((side, receipt["agent"] if side else None), {})
        requests.setdefault(key, receipt)
    return [(side, sorted(reqs.values(), key=lambda r: r["start"])) for (side, _), reqs in threads.items()]


def context(request):
    usage = request["usage"]
    return usage["input"] + usage["cache_read"] + usage["cache_write"]


def mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0


def spread(values):
    values = sorted(values)
    return {"median": int(statistics.median(values)), "p25": values[len(values) // 4], "max": values[-1]}


def cache_lines(directory, days, ledger=None, display_costs=None):
    """Prompt-cache measures by request time; optional unrounded costs for the text display."""
    directory = Path(directory)
    ledger = claude_ledger(recent(directory, "*.jsonl", days), directory) if ledger is None else ledger
    since = ledger[2] - days * 86400
    folders, after = {}, []
    main = {"chats": 0, "requests": 0, "input": 0, "cache_read": 0, "cache_write": 0, "tools": [0, 0, 0, 0],
            "usd": dict.fromkeys(("input", "read", "write", "output"), 0.0)}
    rebuilds, compactions = [0, 0.0], [0, 0.0]
    helpers = {"threads": 0, "requests": 0, "usd": 0.0, "families": {}}
    advisor = {"main": 0, "helpers": 0, "input": 0, "output": 0, "usd": 0.0, "models": {}}
    # the oldest file owns a response, so history copied into a resumed chat counts once
    for path, record in ledger[0].items():
        parts = path.relative_to(directory).parts
        # A missing/unverifiable row can break adjacency and first-request assertions.
        # Keep valid request-level usage, but omit history heuristics for that file.
        history_known = not record["incomplete"]
        for side, reqs in cache_threads(path, ledger):
            new = [r["owner"] == path for r in reqs]
            if not any(fresh and r["start"] >= since for r, fresh in zip(reqs, new)):
                continue
            (helpers if side else main)["threads" if side else "chats"] += 1
            prev, ttl, first = None, None, True
            for index, (r, fresh) in enumerate(zip(reqs, new)):
                usage, size = r["usage"], context(r)
                counted = fresh and r["start"] >= since
                if prev and (not prev["model"] or not r["model"] or prev["model"] != r["model"]):
                    prev, ttl = None, None
                cost = cost_parts(r["model"], usage) or dict.fromkeys(main["usd"], 0.0)
                for model, part in r["advisor"] if counted else ():
                    advisor["helpers" if side else "main"] += 1
                    advisor["input"] += part["input"] + part["cache_read"] + part["cache_write"]
                    advisor["output"] += part["output"]
                    advisor["usd"] += request_cost(model, part) or 0.0
                    name = str(model or "unknown")
                    advisor["models"][name] = advisor["models"].get(name, 0) + 1
                if counted and side:
                    helpers["requests"] += 1
                    helpers["usd"] += sum(cost.values())
                    name = family(r["model"]) or "unpriced"
                    helpers["families"][name] = helpers["families"].get(name, 0) + 1
                elif counted:
                    main["requests"] += 1
                    for field in ("input", "cache_read", "cache_write"):
                        main[field] += usage[field]
                    for field, value in cost.items():
                        main["usd"][field] += value
                    main["tools"][min(r["tools"], 2)] += 1
                    main["tools"][3] += r["tools"]
                    if history_known and first and index == 0:
                        folder = parts[0] if len(parts) > 1 else (directory.name or ".")
                        folders.setdefault(folder, []).append(size)
                    if history_known and prev and prev["size"] >= 5_000 and usage["cache_read"] < prev["size"] / 2:
                        if ttl and usage["cache_write"] and r["start"] - prev["end"] > ttl * 60:
                            rebuilds[0] += 1
                            rebuilds[1] += cost["write"]
                        elif size < prev["size"] * 0.7:
                            following = reqs[index + 1] if index + 1 < len(reqs) else None
                            if not (following and following["model"] == r["model"]
                                    and context(following) >= prev["size"] * 0.9):  # else a side request
                                compactions[0] += 1
                                compactions[1] += cost["write"]
                                after.append(size)
                first = first and not counted
                if usage["cache_write"]:
                    written_ttl = usage["ttl"]
                    ttl = None if usage["cache_read"] and written_ttl != ttl else written_ttl
                elif not usage["cache_read"]:
                    ttl = None
                prev = {"end": r["end"], "size": size, "model": r["model"]}
    requests = main["requests"] or 1
    main_usd = sum(main["usd"].values())
    if display_costs is not None:
        display_costs.update(main["usd"])  # presentation only; keep report fields rounded as before
    return {
        "window": f"requests made in the last {days} days, by request time",
        "main": {
            "chats": main["chats"], "requests": main["requests"], "est_usd": round(main_usd, 4),
            "hit_rate": round(main["cache_read"] / ((main["cache_read"] + main["cache_write"] + main["input"]) or 1), 4),
            "usd_split": {field: round(value, 4) for field, value in main["usd"].items()},
            "usd_per_request": round(main_usd / requests, 4),
            "tool_calls_per_request": round(main["tools"][3] / requests, 2),
            "tool_call_shares": dict(zip(("none", "one", "more"), (round(n / requests, 4) for n in main["tools"][:3]))),
            "expired_rebuilds": {"count": rebuilds[0], "est_usd": round(rebuilds[1], 4)},
            "compactions": {"count": compactions[0], "est_usd": round(compactions[1], 4),
                            "median_context_after": int(statistics.median(after)) if after else None},
            "first_request_by_folder": [dict(folder=name, chats=len(sizes), **spread(sizes)) for name, sizes in
                                        sorted(folders.items(), key=lambda item: (-len(item[1]), item[0]))]},
        "helpers": {"threads": helpers["threads"], "requests": helpers["requests"], "est_usd": round(helpers["usd"], 4),
                    "share_of_usd": round(helpers["usd"] / ((main_usd + helpers["usd"]) or 1), 4),
                    "requests_by_family": dict(sorted(helpers["families"].items()))},
        "advisor": {"calls": advisor["main"] + advisor["helpers"], "main": advisor["main"], "helpers": advisor["helpers"],
                    "input": advisor["input"], "output": advisor["output"], "est_usd": round(advisor["usd"], 4),
                    "calls_by_model": dict(sorted(advisor["models"].items()))}}


def codex_text(payload):
    content = payload.get("content")
    if isinstance(content, list):
        return "\n".join(block["text"] for block in content if isinstance(block, dict) and isinstance(block.get("text"), str))
    return content if isinstance(content, str) else ""


CODEX_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "total_tokens")


def codex_counters(usage):
    row = tuple(usage.get(key, 0) if i in (1, 2) else usage.get(key) for i, key in enumerate(CODEX_KEYS))
    if any(type(n) is not int or not 0 <= n <= (1 << 63) - 1 for n in row):
        return None
    gross, read, write, output, total = row
    if read + write > gross or total != gross + output:
        return None
    return row


def codex_context_window_end(info, previous_total):
    """Recognize the native synthetic full-window marker, not a provider usage tuple.

    Codex's TokenUsageInfo.fill_to_context_window zeros every component except total_tokens,
    sets model_context_window, and puts max(0, window - prior total) into last_token_usage.
    The preceding observed total must corroborate the marker; otherwise keep failing closed.
    """
    if not isinstance(info, dict) or info.get("last_usage_includes_reasoning") is not None:
        return False
    window = info.get("model_context_window")
    if type(window) is not int or not 0 < window <= (1 << 63) - 1:
        return False

    def artificial(row, total):
        if not isinstance(row, dict):
            return False
        for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
            if type(row.get(key)) is not int or row[key] != 0:
                return False
        written, reported_total = row.get("cache_write_input_tokens", 0), row.get("total_tokens")
        return (type(written) is int and written == 0
                and type(reported_total) is int and reported_total == total)

    return (artificial(info.get("total_token_usage"), window)
            and artificial(info.get("last_token_usage"), max(0, window - previous_total)))


def codex_id(value):
    return value if isinstance(value, str) and value.strip() else None


def read_codex_file(path):
    """Canonical first thread metadata and distinct valid cumulative counter trajectory, not billing receipts."""
    meta, workflow, history, invalid, limited, incomplete_event = None, None, [], False, False, False

    def malformed(_reason):
        nonlocal invalid
        invalid = True

    for entry in read_jsonl(path, malformed):
        kind, payload = entry.get("type"), entry.get("payload")
        if kind == "event_msg" and (not isinstance(payload, dict) or not codex_id(payload.get("type"))):
            # A damaged event envelope could conceal a counter reset. Retain
            # only the observed compatible prefix, without identifying it as a
            # context-window marker or interpreting the unknown suffix.
            incomplete_event = not invalid
            break
        if not isinstance(payload, dict):
            continue
        if kind == "session_meta" and meta is None:
            meta = payload
        elif kind == "response_item" and payload.get("type") == "message" and payload.get("role") == "user" and not workflow:
            match = CODEX_SKILL.search(codex_text(payload))
            workflow = workflow_from_name(match.group(1) or match.group(2)) if match else None
        elif kind == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            if info is None:
                continue
            usage = info.get("total_token_usage") if isinstance(info, dict) else None
            counters = codex_counters(usage) if isinstance(usage, dict) else None
            if counters is None:
                if not invalid and codex_context_window_end(info, history[-1][-1] if history else 0):
                    # From here cumulative counters have a synthetic base. Do not recover
                    # later numbers by adding deltas or accepting a seemingly monotonic reset.
                    limited = True
                    break
                invalid = True
                continue
            if not any(counters):
                invalid |= bool(history)
                continue
            if history:
                previous = history[-1]
                ordinary_before = previous[0] - previous[1] - previous[2]
                ordinary_now = counters[0] - counters[1] - counters[2]
                if any(a > b for a, b in zip(previous, counters)) or ordinary_before > ordinary_now:
                    invalid = True
            if not history or counters != history[-1]:
                history.append(counters)
    meta = meta or {}
    thread_id = codex_id(meta.get("id"))
    return (thread_id, codex_id(meta.get("session_id")) or thread_id, workflow, tuple(history),
            invalid, bool(meta.get("forked_from_id")), limited, incomplete_event)


def codex_sessions(directory, days, quality=None):
    """Sum distinct thread counters once per root session; exclude unverifiable fork/overlap trajectories."""
    observed = dict.fromkeys(("invalid_snapshots", "unidentified_snapshots", "unverified_fork_threads",
                             "conflicting_threads", "deduplicated_snapshots", "context_window_limited_threads",
                             "incomplete_event_threads"), 0)
    by_thread, forked, observed_threads = {}, set(), set()
    scope = {}
    for path in recent(directory, "rollout-*.jsonl", days, scope):
        thread, root, workflow, history, invalid, fork, limited, incomplete_event = read_codex_file(path)
        if thread and fork:
            forked.add(thread)
        if not history and not invalid and not limited and not incomplete_event:
            continue
        if not thread:
            observed["unidentified_snapshots"] += 1
            continue
        observed_threads.add(thread)
        if invalid:
            observed["invalid_snapshots"] += 1
            continue
        by_thread.setdefault(thread, []).append((root, workflow, history, limited, incomplete_event))
    groups = {}
    observed["unverified_fork_threads"] = len(forked & observed_threads)
    for thread, snapshots in sorted(by_thread.items()):
        limits = [len(history) for _, _, history, limited, incomplete_event in snapshots
                  if limited or incomplete_event]
        observed["context_window_limited_threads"] += any(limited for _, _, _, limited, _ in snapshots)
        observed["incomplete_event_threads"] += any(incomplete_event for _, _, _, _, incomplete_event in snapshots)
        if thread in forked:
            continue
        root, workflow, latest, _, _ = max(snapshots, key=lambda row: len(row[2]))
        labels = {label for _, label, _, _, _ in snapshots if label}
        if len(labels) > 1 or any(group != root or history != latest[:len(history)]
                                  for group, _, history, _, _ in snapshots):
            observed["conflicting_threads"] += 1
            continue
        if limits:
            # Even a compatible copy may omit a marker or damaged event. Never use
            # a later point than the earliest verified prefix boundary across copies.
            latest = latest[:min(limits)]
        if not latest:
            continue
        observed["deduplicated_snapshots"] += len(snapshots) - 1
        session = groups.setdefault(root, new_session())
        label = next(iter(labels), workflow)
        if label and (thread == root or not session["workflow"]):
            session["workflow"] = label
        session["requests"] += len(latest)
        gross, read, write, output, _ = latest[-1]
        session["input"] += gross - read - write  # gross includes both cache reads and writes
        session["cache_read"] += read
        session["cache_write"] += write
        session["output"] += output
    if quality is not None:
        quality.update(observed, partial=bool(scope.get("discovery_errors")) or
                       any(value for key, value in observed.items() if key != "deduplicated_snapshots"))
        quality.pop("skipped_redirected_entries", None)
        quality.pop("discovery_errors", None)
        quality.update(scope)
    return list(groups.values())


def aggregate(sessions, priced):
    rows, unpriced = {}, set()
    for session in sessions:
        name = session["workflow"] or "other"
        row = rows.setdefault(name, {"workflow": name, "sessions": 0, "requests": 0, "input": 0, "cache_read": 0,
                                     "cache_write": 0, "output": 0, "est_usd": 0.0 if priced else None})
        row["sessions"] += 1
        row["requests"] += session["requests"]
        for field in FIELDS:
            row[field] += session[field]
        if priced:
            row["est_usd"] += session["cost"]
            unpriced |= session["unpriced"]
    result = []
    for row in rows.values():
        context = row["input"] + row["cache_read"] + row["cache_write"]
        row["avg_context"] = round(context / max(1, row["requests"]))
        row["usd_per_session"] = round(row["est_usd"] / row["sessions"], 4) if priced else None
        row["est_usd"] = round(row["est_usd"], 4) if priced else None
        result.append(row)
    result.sort(key=lambda row: (-(row["est_usd"] or 0), -(row["input"] + row["cache_read"] + row["cache_write"] + row["output"]), row["workflow"]))
    return result, sorted(unpriced)


def build_report(days, claude_dir, codex_dir, display_costs=None):
    scope = {}
    paths, claude_root_is_dir = scan_recent(claude_dir, "*.jsonl", days, scope)
    ledger = claude_ledger(paths, Path(claude_dir))
    ledger[3].update(scope)
    ledger[3]["partial"] |= bool(scope.get("discovery_errors"))
    claude_rows, unpriced = aggregate(claude_sessions(claude_dir, days, ledger), True)
    codex_quality = {}
    codex_rows, _ = aggregate(codex_sessions(codex_dir, days, codex_quality), False)
    return {"days": days, "prices_as_of": PRICES_AS_OF,
            "hosts": [{"host": "claude", "workflows": claude_rows, "unpriced_models": unpriced,
                       "cache": cache_lines(Path(claude_dir), days, ledger, display_costs)
                       if claude_root_is_dir else None,
                       "usage_quality": ledger[3]},
                      {"host": "codex", "workflows": codex_rows, "unpriced_models": [], "usage_quality": codex_quality},
                      {"host": "antigravity", "supported": False, "workflows": [], "unpriced_models": []}]}


def render_cache(cache, detail, display_costs=None, *, discovery_incomplete=False):
    main, helpers = cache["main"], cache["helpers"]
    out = [f"Cache, main chats ({cache['window']}):"]
    if not main["requests"] and not helpers["requests"]:
        return out + ["  no requests observed in accessible transcripts" if discovery_incomplete
                      else "  no requests in the window"]
    if not main["requests"]:
        main_empty = "no main-chat requests observed" if discovery_incomplete else "no main-chat requests"
        out.append(f"  {main_empty}; {helpers['requests']} helper requests in {helpers['threads']} threads, "
                   f"${helpers['est_usd']:,.2f}")
    else:
        split = main["usd_split"] if display_costs is None else display_costs
        total = sum(split.values())
        # A deserialized report has only rounded amounts; normalize those and label the approximation.
        heading = "cost (from rounded totals)" if display_costs is None else "cost"
        shares = (f"{heading}: read {split['read'] / total:.0%}, write {split['write'] / total:.0%}, "
                  f"output {split['output'] / total:.0%}") if total else "cost split unavailable (no priced cost)"
        rebuilds, compactions, folders = main["expired_rebuilds"], main["compactions"], main["first_request_by_folder"]
        after = compactions["median_context_after"]
        families = sorted(helpers["requests_by_family"].items(), key=lambda item: -item[1])
        out += [f"  {main['chats']} chats, {main['requests']:,} requests, ${main['est_usd']:,.2f}; per request "
                f"${main['usd_per_request']:.3f} and at least {main['tool_calls_per_request']:.2f} observed tool calls",
                f"  {main['hit_rate']:.1%} of input read from the cache; {shares}",
                f"  likely expired-cache rebuilds {rebuilds['count']} (${rebuilds['est_usd']:,.2f}); compactions "
                f"{compactions['count']} (${compactions['est_usd']:,.2f})"
                + (f", median {after / 1000:.0f}k left after" if after else ""),
                "  first request of a new chat, median by folder: "
                + (", ".join(f"{f['folder']} {f['median'] / 1000:.0f}k ({f['chats']})" for f in folders[:3]) or "none"),
                f"  helpers: {helpers['share_of_usd']:.0%} of the cost; requests by family: "
                + (", ".join(f"{name} {count / (helpers['requests'] or 1):.0%}" for name, count in families) or "none")]
    advisor = cache["advisor"]
    if advisor["calls"]:
        out.append(f"  advisor: {advisor['calls']} calls (main {advisor['main']}, helpers {advisor['helpers']}), "
                   f"${advisor['est_usd']:,.2f}, {advisor['input'] / advisor['calls'] / 1000:.0f}k input per call; "
                   + ", ".join(f"{model} {count}" for model, count in advisor["calls_by_model"].items()))
    if detail and main["requests"]:
        shares = main["tool_call_shares"]
        out.append(f"  observed tool-call lower bounds: none {shares['none']:.0%}, one {shares['one']:.0%}, two or more "
                   f"{shares['more']:.0%}; helpers ${helpers['est_usd']:,.2f} in {helpers['threads']} threads")
        out += [f"  first request in {f['folder']}: {f['chats']} chats, p25 {f['p25']:,}, median {f['median']:,}, "
                f"max {f['max']:,}" for f in folders]
    return out


def render(report, cache_detail=False, display_costs=None):
    out = [f"Usage, last {report['days']} days (estimates at API list prices as of {report['prices_as_of']})"]
    for host in report["hosts"]:
        out.append("")
        if host.get("supported") is False:
            out.append(f"{host['host']}: not supported (no local transcript format verified)")
            continue
        out.append(f"{host['host']}" + (" (tokens only, no prices)" if host["host"] == "codex" else ""))
        quality = host.get("usage_quality", {})
        discovery_errors = quality.get("discovery_errors", 0)
        if host["host"] == "claude":
            out.append(f"Workflows: resolved responses in transcripts changed in the last {report['days']} days.")
            if quality.get("partial"):
                out.append("Partial observed coverage: ambiguous, invalid, unidentified or untimed observations; not complete spend. Tool and history metrics may be lower bounds.")
            if quality.get("ambiguous_helper_parent_paths"):
                out.append(f"Ambiguous parent for {quality['ambiguous_helper_parent_paths']} helper transcript(s); "
                           "observed usage is not assigned to a guessed parent session.")
        elif host["host"] == "codex":
            out.append(f"Workflows: observed cumulative counters from transcripts changed in the last {report['days']} days; "
                       "requests are distinct counter changes, not verified provider requests.")
            if quality.get("partial"):
                out.append("Partial observed coverage: unverifiable snapshots or threads omitted; not complete spend.")
            if quality.get("context_window_limited_threads"):
                out.append(f"Context-window limit in {quality['context_window_limited_threads']} thread(s): "
                           "only observed compatible pre-limit prefixes are counted.")
            if quality.get("incomplete_event_threads"):
                out.append(f"Malformed event envelope in {quality['incomplete_event_threads']} thread(s): "
                           "only observed compatible pre-event prefixes are counted.")
            if quality.get("deduplicated_snapshots"):
                out.append(f"Deduplicated {quality['deduplicated_snapshots']} compatible thread snapshot(s).")
        if discovery_errors:
            out.append(f"Could not inspect {discovery_errors} transcript location(s); counts cover observed usage only.")
        skipped = quality.get("skipped_redirected_entries", 0)
        if skipped:
            out.append(f"Skipped {skipped} linked/reparse descendant entries without following them.")
        out.append("| Workflow | Sessions | Requests | Avg context | Output | Est. USD | USD/session |")
        out.append("| --- | --- | --- | --- | --- | --- | --- |")
        for row in host["workflows"]:
            usd = "-" if row["est_usd"] is None else f"{row['est_usd']:.2f}"
            per = "-" if row["usd_per_session"] is None else f"{row['usd_per_session']:.2f}"
            out.append(f"| {row['workflow']} | {row['sessions']} | {row['requests']} | {row['avg_context'] / 1000:.0f}k "
                       f"| {row['output'] / 1e6:.2f}M | {usd} | {per} |")
        if not host["workflows"]:
            out.append("(no sessions observed in accessible transcripts)" if discovery_errors
                       else "(no sessions in the window)")
        if host["unpriced_models"]:
            out.append("Unpriced models (tokens counted, no cost): " + ", ".join(host["unpriced_models"]))
        if host.get("cache"):
            out += [""] + render_cache(host["cache"], cache_detail, display_costs,
                                       discovery_incomplete=bool(discovery_errors))
    return "\n".join(out)


def selected_directory(value):
    if not value:
        raise argparse.ArgumentTypeError("must be a non-empty directory path (use '.' explicitly for the current directory)")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=7,
                        help="workflows: transcripts changed in the last N days; cache lines: requests made in them")
    parser.add_argument("--cache-detail", action="store_true", help="add tool-call shares and every folder's first request")
    parser.add_argument("--json", action="store_true", help="print JSON instead of tables")
    parser.add_argument("--claude-dir", type=selected_directory, default=str(Path.home() / ".claude" / "projects"))
    parser.add_argument("--codex-dir", type=selected_directory, default=str(Path.home() / ".codex" / "sessions"))
    args = parser.parse_args(argv)
    if args.json:
        report = build_report(args.days, args.claude_dir, args.codex_dir)
        print(json.dumps(report, indent=2))
    else:
        display_costs = {}
        report = build_report(args.days, args.claude_dir, args.codex_dir, display_costs=display_costs)
        print(render(report, args.cache_detail, display_costs=display_costs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
