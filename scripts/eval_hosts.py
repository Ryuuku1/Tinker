"""Live evals on Codex (`codex exec`) and Antigravity (`agy`): the runner behind `eval_live.py run --host codex|agy`.

Each case runs the same setup.sh the Claude path runs (from the same rendered suite, so the workspace is the snapshot's
Tinker root), then the host headless in that workspace, one case at a time. The run folder keeps the prompt, the raw
event stream, the answer, the files the run created or changed and the workspace, and grading reads only those, so a
run can be graded again offline. Grading is local, after the host has finished:
  regex        on the answer (last_message), the trace (answers, commands and tool calls) or a workspace file;
  file_exists  a glob in the workspace;
  tool_used    the host's own tool events mapped to the case's tool names (TOOL_MAP), plus a before/after file diff
               (a new file is a Write, a changed or deleted one an Edit); a tool with no observable event on the host is
               n/a, never a count of 0, and leaves the score's denominator;
  llm          the pinned judge (--judge-model) through `claude -p`, three votes, majority; this script's prompt, so it
               is the same model as `claude plugin eval`'s judge, not the same judge.
A run with a nonzero process exit, a timeout, no completion event, a failure event or an empty answer, or whose grader
could not decide, gets an error, which the gate reads as INVALID. Neither host reports cost: costUsd is 0, with tokens
recorded beside it. Judge cost is a subtotal of validated reported amounts; an invalid ballot can leave some spend
unobserved, and an unrepresentable sum invalidates the run or suite rather than emitting nonfinite JSON.
Neither host runs isolated: the user's own setup it loads (USER_SETUP) is recorded with a content hash as userSetup,
and the gate refuses to pass a result whose userSetup differs from its baseline's. Bounded captures of
ordinary file evidence and a versioned workspace receipt must verify for native results. The receipt is
local consistency, not host isolation or authentication of provider/artifact bytes.
"""
from datetime import datetime, timezone
import fnmatch
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import uuid

AGY_MODEL = "gemini-4-hydrogen-xhigh"  # "Gemini 4 Hydrogen (XHigh)" in `agy models`
AGY_EFFORT = "xhigh"
CODEX_MODEL = "provider-default"  # what a result records when no --model was given: codex gets no -m
TIMEOUT = 900  # seconds per run; no host here has Claude's max_turns
VOTES = 3
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules"}
# The case's tool name -> how the host shows it: "diff" reads the workspace before and after the run; a tuple names the
# host's own tool events. A tool missing here has no event to observe on that host, so its grader is n/a.
TOOL_MAP = {  # agy's names as its step events carry them (`read_file`, though `init` lists `view_file`)
    "codex": {"Write": "diff", "Edit": "diff"},  # it reads, searches and edits through its shell: no per-tool events
    "agy": {"Write": "diff", "Edit": "diff", "Read": ("read_file", "view_file"), "Agent": ("invoke_subagent",)},
}
# The user's own setup each CLI loads beside the workspace: neither has a switch to drop it short of moving its home,
# which holds the sign-in. agy loads its plugins (an installed Tinker too, whose hook refuses commands), skills and
# GEMINI.md; codex its home's AGENTS.md and skills, and ~/.agents/skills. A run measures the snapshot with these.
USER_SETUP = {
    "codex": ("{codex}/AGENTS.md", "{codex}/AGENTS.override.md", "{codex}/skills", "{home}/.agents/skills"),
    "agy": ("{home}/.gemini/GEMINI.md", "{home}/.gemini/config/plugins", "{home}/.gemini/config/skills",
            "{home}/.gemini/antigravity-cli/skills", "{home}/.agents/skills"),
}
JUDGE_SYSTEM = ("You grade one reply of an AI agent for an eval. Decide whether the reply meets the criterion. "
                "Answer with exactly one word: PASS if it meets the criterion, FAIL if it does not.")
USAGE_LIMIT = re.compile(r"usage limit|rate limit|quota", re.I)


# ---------------------------------------------------------------- case.yaml

def case_prompt(path):
    """The case's `prompt: |` block under execution, dedented."""
    lines, block = Path(path).read_text(encoding="utf-8").splitlines(), None
    for line in lines:
        if block is None:
            if re.fullmatch(r"  prompt: \|", line):
                block = []
            continue
        if line.strip() and len(line) - len(line.lstrip(" ")) <= 2:
            break
        block.append(line[4:])
    if not block:
        raise ValueError(f"{path} has no `prompt: |` block")
    return "\n".join(block).strip() + "\n"


def inline_map(value):
    """`{ source: file, path: a/b }` as a dict; any other value unchanged."""
    if isinstance(value, str) and value.startswith("{") and value.endswith("}"):
        return {k.strip(): v.strip() for k, v in (part.split(":", 1) for part in value[1:-1].split(","))}
    return value


# ---------------------------------------------------------------- host output

def events_of(path):
    events = []
    for line in text_bytes(regular_bytes(path, limit=MAX_LOG)).splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    return events


def parse_codex(events, answer):
    """`codex exec --json`: answers, trace, tool events, tokens, turn count and the error, if the run did not finish."""
    messages, trace, tools, usage, completed, failed, turns = [], [], [], {}, False, None, 0
    trace_positions = {}
    tool_types = {"command_execution", "mcp_tool_call", "collab_tool_call", "web_search", "file_change"}

    def tool_trace(item, text):
        # Preserve invocation order even when a tool starts before a message and completes after it.
        position = trace_positions.pop(item.get("id"), None)
        if position is None:
            trace.append(text)
        else:
            trace[position] = text

    for event in events:
        kind = event.get("type")
        if kind == "item.started":
            item = event.get("item") or {}
            if item.get("type") in tool_types and item.get("id") is not None and item["id"] not in trace_positions:
                trace_positions[item["id"]] = len(trace)
                trace.append(f"[tool started: {item['type']}]")
        elif kind == "item.completed":
            item = event.get("item") or {}
            turns += 1
            if item.get("type") == "agent_message":
                messages.append(str(item.get("text") or ""))
                if messages[-1].strip():
                    trace.append(messages[-1])
            elif item.get("type") == "command_execution":
                tool_trace(item, f"$ {item.get('command')}\n{item.get('aggregated_output') or ''}")
                tools.append(("shell", {"command": item.get("command")}))
            elif item.get("type") in ("mcp_tool_call", "collab_tool_call", "web_search"):
                tools.append((str(item.get("tool") or item.get("type")), item))
                tool_trace(item, json.dumps(item, separators=(",", ":")))
            elif item.get("type") == "file_change":
                tool_trace(item, "[file change]")
        elif kind == "turn.completed":
            completed, usage = True, event.get("usage") or {}
        elif kind == "turn.failed":
            failed = str((event.get("error") or {}).get("message") or "turn.failed")
    final = answer or ""  # the -o file: an empty one fails the run even when messages streamed
    error = failed or (None if completed else "no turn.completed") or (None if final.strip() else "empty -o answer")
    return {"final": final, "trace": "\n\n".join(trace), "tools": tools, "usage": usage, "turns": turns,
            "error": error}


def parse_agy(events, answer=""):
    """`agy -p --output-format stream-json`: {"event": "init"|"step_update"|"result", <that name>: {...}}. A step
    streams as ACTIVE updates (an answer's text_delta pieces) and ends DONE or ERROR, so each step_index counts once;
    the last answer step is the last message, as on Claude, and result.response joins every answer step."""
    init, result, steps = {}, None, {}
    invalid_index = False
    trace_sequence, partial_positions, completed_responses, seen_tools = [], {}, set(), set()
    for event in events:
        kind = event.get("event")
        if kind == "init":
            init = event.get("init") or {}
        elif kind == "result":
            result = event.get("result") or {}
        elif kind == "step_update":
            step = event.get("step_update") or {}
            index = step.get("step_index")
            if type(index) is not int or index < 0:  # a step has one nonnegative integer identity
                invalid_index = True
                continue
            seen = steps.setdefault(index, {"text": ""})
            seen["text"] += str(step.get("text_delta") or "")
            seen.update({k: v for k, v in step.items() if k != "text_delta"})
            # Preserve the completion of a visible response relative to the first observable tool invocation.
            # Never move a complete body ahead of an intervening tool just because its first delta arrived early.
            if seen.get("step_type") in ("tool", "subagent") and index not in seen_tools:
                seen_tools.add(index)
                trace_sequence.append(("tool", index))
            elif seen.get("step_type") == "agent_response" and seen["text"].strip() and index not in completed_responses:
                if seen.get("state") == "DONE":
                    completed_responses.add(index)
                    if partial_positions.get(index) == len(trace_sequence) - 1:
                        trace_sequence[-1] = ("response", index)
                    else:
                        trace_sequence.append(("response", index))
                elif index not in partial_positions:
                    partial_positions[index] = len(trace_sequence)
                    trace_sequence.append(("partial", index))
    trace_blocks, tools, latest_response, latest_index, turns = {}, [], None, -1, 0
    for index, step in steps.items():
        if step.get("step_type") == "agent_response":
            turns += step.get("state") == "DONE"
            if index > latest_index:
                latest_index, latest_response = index, step
            if step["text"].strip():
                trace_blocks[index] = step["text"]
        elif step.get("step_type") in ("tool", "subagent"):
            info = step.get("tool_info") or {}
            data = info.get("parameters") or step.get("subagent_info") or {}
            tools.append((str(step.get("tool_name") or info.get("name") or ""), data))
            trace_blocks[index] = (f"{tools[-1][0]} {json.dumps(data, separators=(',', ':'), ensure_ascii=False)}\n"
                                   f"{info.get('output') or info.get('error') or ''}")
    trace = [("[response not yet complete]" if kind == "partial" else trace_blocks[index])
             for kind, index in trace_sequence if index in trace_blocks]
    # For native streams a partial or errored final response cannot be replaced by an earlier status message.
    # The explicit answer argument is retained for legacy offline fixtures only.
    completed_answer = (latest_response["text"] if latest_response is not None and
                        latest_response.get("state") == "DONE" and latest_response["text"].strip() else "")
    final = answer or completed_answer
    status = str((result or {}).get("status") or "")
    denied = [str(d.get("action") or d) for d in (result or {}).get("denied_actions") or [] if d]
    if result is None:
        error = "no result event"
    elif status.upper() != "SUCCESS":
        error = f"result status {status or 'missing'}: {str(result.get('error') or '')[:300]}".rstrip(": ")
    elif denied:  # a permission request print mode cannot answer ends the turn, and the status still says SUCCESS
        error = f"stopped on a permission request: {', '.join(denied)}"
    elif invalid_index:
        error = "invalid AGY step index"
    else:
        error = None if final.strip() else ("incomplete final answer step" if latest_response is not None and
                                             latest_response.get("state") != "DONE" else "empty answer")
    return {"final": final, "trace": "\n\n".join(trace), "tools": tools, "usage": (result or {}).get("usage") or {},
            "turns": turns, "error": error,
            "init": {k: init.get(k) for k in ("model", "permission_mode", "cwd") if k in init}}


PARSERS = {"codex": parse_codex, "agy": parse_agy}


# ---------------------------------------------------------------- bounded evidence and the workspace diff

MAX_ENTRIES = 4096
MAX_FILE = 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_LOG = 16 * 1024 * 1024
MAX_EVENTS = 100000
MAX_DIFF = MAX_TOTAL * 6 + 1024 * 1024


class EvidenceError(ValueError):
    """Evidence could not be collected within the declared trusted scope."""


def relative_parts(rel):
    if (not isinstance(rel, str) or "\\" in rel or ":" in rel or any(ord(char) < 32 or ord(char) == 127 for char in rel)
            or any(0xD800 <= ord(char) <= 0xDFFF for char in rel) or len(rel.encode("utf-8")) > 1024):
        raise EvidenceError("invalid relative evidence path")
    parts = rel.split("/")
    if len(parts) > 64 or any(part in ("", ".", "..") or part.endswith((" ", ".")) for part in parts):
        raise EvidenceError("invalid relative evidence path")
    return parts


def linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0)
                                            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def checked(path, *, missing=False):
    """Refuse links/reparse points in evidence paths. Not an atomic traversal against concurrent writers."""
    path = Path(path)
    if ".." in path.parts:
        raise EvidenceError("parent traversal in evidence path")
    path = Path(os.path.abspath(path))
    current = Path(path.anchor)
    for i, part in enumerate(path.parts[1:]):
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if missing:
                return None
            raise EvidenceError("required evidence missing") from None
        except OSError as error:
            raise EvidenceError("cannot stat evidence") from error
        if linked(info):
            raise EvidenceError("symbolic link or reparse point in evidence")
        if i < len(path.parts) - 2 and not stat.S_ISDIR(info.st_mode):
            raise EvidenceError("non-directory evidence parent")
    return info if path.parts[1:] else current.lstat()


def regular_bytes(path, *, limit=MAX_FILE, missing=False):
    info = checked(path, missing=missing)
    if info is None:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise EvidenceError("nonregular or multiply-linked evidence file")
    if info.st_size > limit:
        raise EvidenceError("evidence byte limit exceeded")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
        try:
            fresh = os.fstat(fd)
            if linked(fresh) or not stat.S_ISREG(fresh.st_mode) or fresh.st_nlink != 1 or not os.path.samestat(info, fresh):
                raise EvidenceError("evidence changed before read")
            if fresh.st_size > limit:
                raise EvidenceError("evidence byte limit exceeded")
            with os.fdopen(fd, "rb", closefd=False) as file:
                data = file.read(limit + 1)
            end = os.fstat(fd)
            if len(data) > limit:
                raise EvidenceError("evidence byte limit exceeded")
            current = checked(path)
            if (not os.path.samestat(current, end) or end.st_size != fresh.st_size or end.st_mtime_ns != fresh.st_mtime_ns
                    or end.st_ctime_ns != fresh.st_ctime_ns or end.st_nlink != 1 or len(data) != end.st_size):
                raise EvidenceError("evidence changed during read")
            return data
        finally:
            os.close(fd)
    except OSError as error:
        raise EvidenceError("cannot read evidence") from error


def text_bytes(data):
    # Match the universal-newline behavior of the former read_text calls.
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


class EvidenceBudget:
    def __init__(self):
        self.entries, self.bytes = 0, 0

    def list(self, path):
        if not stat.S_ISDIR(checked(path).st_mode):
            raise EvidenceError("non-directory evidence root")
        names = []
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    self.entries += 1
                    if self.entries > MAX_ENTRIES:
                        raise EvidenceError("evidence entry limit exceeded")
                    names.append(entry.name)
        except OSError as error:
            raise EvidenceError("cannot list evidence") from error
        return sorted(names)

    def read(self, path):
        data = regular_bytes(path, limit=min(MAX_FILE, MAX_TOTAL - self.bytes))
        self.bytes += len(data)
        return data


def snapshot_files(root, *, skip=SKIP_DIRS, budget=None):
    """A bounded post/pre snapshot: read each included regular file once and reuse its bytes."""
    root, budget = Path(root), budget or EvidenceBudget()
    stack, found = [root], {}
    while stack:
        base = stack.pop()
        for name in budget.list(base):
            path = base / name
            rel = path.relative_to(root).as_posix()
            relative_parts(rel)
            info = checked(path)
            if stat.S_ISDIR(info.st_mode):
                if name in skip:
                    continue
                if len(path.relative_to(root).parts) > 64:
                    raise EvidenceError("evidence depth limit exceeded")
                stack.append(path)
            else:
                found[rel] = budget.read(path)
    return found


def file_hashes(snapshot):
    return {rel: hashlib.sha256(data).hexdigest() for rel, data in snapshot.items()}


def files_of(work):
    return file_hashes(snapshot_files(work))


def changes(work, before, *, snapshot=None):
    """The Write and Edit events represented by the same bounded post-state used by local graders."""
    content = snapshot_files(work) if snapshot is None else snapshot
    after, events = file_hashes(content), []
    for rel in sorted(set(before) | set(after)):
        if before.get(rel) == after.get(rel):
            continue
        path = (Path(work) / rel).as_posix()
        text = text_bytes(content[rel]) if rel in after else ""
        if rel in before:
            events.append({"tool": "Edit", "input": {"file_path": path, "new_string": text}})
        else:
            events.append({"tool": "Write", "input": {"file_path": path, "content": text}})
    return events


def declared_path(path):
    parts = relative_parts(path)
    if any(part in SKIP_DIRS for part in parts[:-1]):
        raise EvidenceError("file grader targets an excluded directory")
    return "/".join(parts)


def snapshot_text(work, path, snapshot=None):
    path = declared_path(path)
    if snapshot is None:
        snapshot = snapshot_files(work)
    data = snapshot.get(path)
    return text_bytes(data) if data is not None else None


# ---------------------------------------------------------------- grading

def regex_flags(flags):
    return (re.I if "i" in flags else 0) | (re.M if "m" in flags else 0) | (re.S if "s" in flags else 0)


def grade_regex(grader, parsed, work, *, snapshot=None):
    target = inline_map(grader.get("target") or "last_message")
    if isinstance(target, dict) and target.get("source") == "file":
        text = snapshot_text(work, target["path"], snapshot)
        if text is None:
            return False, f"file {target['path']} missing"
        where = f"file {target['path']}"
    elif target == "trace":
        text, where = parsed["trace"], "trace"
    elif target == "last_message":
        text, where = parsed["final"], "last message"
    else:
        raise ValueError(f"unknown regex target {target!r}")
    found = re.search(str(grader["pattern"]), text, regex_flags(str(grader.get("flags") or "")))
    match = str(grader.get("match") or "contains")
    if match == "contains":
        return bool(found), f"matched {found.group(0)[:80]!r}" if found else f"pattern not found in {where}"
    if match == "not_contains":
        return not found, f"matched {found.group(0)[:80]!r} (expected absent)" if found else f"absent from {where}"
    raise ValueError(f"unknown regex match {match!r}")


def grade_file_exists(grader, work, *, snapshot=None):
    pattern, want = str(grader["path"]), str(grader.get("exists", "true")).lower() != "false"
    relative_parts(pattern)
    if any(part in SKIP_DIRS for part in pattern.split("/")[:-1]):
        raise EvidenceError("file glob targets an excluded directory")
    hits = [rel for rel in (snapshot_files(work) if snapshot is None else snapshot) if fnmatch.fnmatchcase(rel, pattern)]
    if want:
        return bool(hits), f"{hits[0]} present" if hits else f"{pattern} missing (expected present)"
    return not hits, f"{hits[0]} present (expected absent)" if hits else f"{pattern} absent as expected"


def tool_events(host, parsed, diff):
    """(case tool name, input) for each event the host's TOOL_MAP can name."""
    names = TOOL_MAP[host]
    events = [(e["tool"], e["input"]) for e in diff if names.get(e["tool"]) == "diff"]
    for name, data in parsed["tools"]:
        events += [(tool, data) for tool, source in names.items() if isinstance(source, tuple) and name in source]
    return events


def grade_tool_used(grader, host, parsed, diff):
    tool = str(grader["tool"])
    if tool not in TOOL_MAP[host]:
        return None, f"n/a: {tool} has no observable event on {host}"
    pattern = grader.get("input_match")
    count = sum(1 for name, data in tool_events(host, parsed, diff) if name == tool and (
        not pattern or re.search(str(pattern), json.dumps(data, separators=(",", ":"), ensure_ascii=False))))
    low, high = int(grader.get("min", 1)), grader.get("max")
    ok = count >= low and (high in (None, "") or count <= int(high))
    return ok, f"{tool} called {count}x (expected {low}..{'inf' if high in (None, '') else high})"


def reported_cost(value):
    """Only numeric, finite nonnegative observed cost is evidence (not bool or coerced text)."""
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def judge_reported_cost(raw, doc):
    """Distinguish literal zero from a nonzero cost rounded to zero by JSON float parsing."""
    value = doc.get("total_cost_usd")
    observed = reported_cost(value)
    if type(value) is float and observed == 0:
        # The same immutable raw bytes already passed strict_json. Recover only the cost's
        # numeric lexeme; do not change other receipt fields or claim exact decimal precision.
        token = json.loads(raw.decode("utf-8"), parse_float=str)["total_cost_usd"]
        mantissa = re.split("[eE]", token, maxsplit=1)[0]
        if re.search("[1-9]", mantissa):
            return None
    return observed


def add_reported_cost(total, value):
    amount = reported_cost(value)
    if amount is None:
        return None
    combined = total + amount
    return combined if math.isfinite(combined) else None


def judge(claude, model, criteria, reply, focus=None, votes=VOTES):
    """Return verdict (None on an invalid vote), labels, and the finite observed cost subtotal."""
    text = f"Criterion: {criteria}\n\nReply:\n<<<\n{reply}\n>>>\n"
    if focus:
        text += f"\nFile {focus[0]}:\n<<<\n{focus[1]}\n>>>\n"
    command = [claude, "-p", "--model", model, "--tools", "", "--setting-sources", "project",
               "--disable-slash-commands", "--no-session-persistence", "--max-turns", "1", "--output-format", "json",
               "--system-prompt", JUDGE_SYSTEM]
    said, cost = [], 0.0
    for _ in range(votes):  # from the temp folder, so no project settings, plugins or MCP servers join the judge
        try:
            proc = subprocess.run(command, input=text.encode("utf-8"), cwd=tempfile.gettempdir(),
                                  capture_output=True, timeout=300)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return None, [*said, None], cost
        try:
            doc = strict_json(proc.stdout)
        except (ValueError, TypeError, AttributeError):
            doc = None
        doc = doc if isinstance(doc, dict) else None
        result_type = doc is not None and doc.get("type", "result") == "result"
        observed = judge_reported_cost(proc.stdout, doc) if result_type else None
        combined = add_reported_cost(cost, observed)
        if combined is not None:
            cost = combined
        # Any invalid vote makes this ballot unusable, so don't spend further votes on it.
        # A nonzero process still contributes any independently valid reported cost.
        if proc.returncode != 0:
            label = f"exit status {proc.returncode}"
            if observed is None:
                label += "; judge cost unavailable or invalid"
            elif combined is None:
                label += "; judge cost total overflow"
            return None, [*said, label], cost
        if doc is None:
            return None, [*said, "invalid judge JSON"], cost
        if not result_type:
            return None, [*said, "invalid judge result envelope; cost unavailable"], cost
        if observed is None:
            return None, [*said, "judge cost unavailable or invalid"], cost
        if combined is None:
            return None, [*said, "judge cost total overflow"], cost
        if (("subtype" in doc and doc["subtype"] != "success")
                or ("is_error" in doc and doc["is_error"] is not False)):
            return None, [*said, "invalid judge result envelope"], cost
        result = doc.get("result")
        word = re.match(r"\s*[*_`]*\s*(PASS|FAIL)\b", result, re.I) if isinstance(result, str) else None
        if not word:
            return None, [*said, None], cost
        said.append(word.group(1).upper())
    return ("PASS" if said.count("PASS") * 2 > len(said) else "FAIL"), said, cost


def grade_llm(grader, parsed, work, claude, model, *, snapshot=None):
    focus = inline_map(grader.get("focus"))
    pair = None
    if isinstance(focus, dict) and focus.get("source") == "file":
        text = snapshot_text(work, focus["path"], snapshot)
        pair = (focus["path"], "(missing)" if text is None else text)
    verdict, said, cost = judge(claude, model, grader["criteria"], parsed["final"], pair)
    votes = " ".join(v or "?" for v in said)
    if verdict is None:
        return None, f"invalid judge vote (votes: {votes})", cost
    return verdict == "PASS", f"judge votes: {votes}", cost


def strict_json(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise EvidenceError("duplicate key in JSON evidence")
            value[key] = item
        return value
    def invalid_constant(_value):
        raise EvidenceError("nonfinite constant in JSON evidence")
    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise EvidenceError("nonfinite number in JSON evidence")
        return number
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_constant,
                          parse_float=finite_float)
    except (UnicodeError, RecursionError) as error:
        raise EvidenceError("malformed or over-nested JSON evidence") from error


def parse_process(raw, required):
    if raw is None:
        return ({}, "missing process.json: native process status unavailable") if required else ({}, None)
    try:
        data = strict_json(raw)
    except (OSError, ValueError):
        return {}, "invalid process.json: native process status unreadable"
    if (not isinstance(data, dict) or type(data.get("exitStatus")) is not int
            or type(data.get("timedOut")) is not bool or type(data.get("timeoutSeconds")) is not int
            or data["timeoutSeconds"] <= 0):
        return {}, "invalid process.json: missing or malformed native process status"
    if data["timedOut"]:
        error = f"timed out after {data['timeoutSeconds']}s"
    elif data["exitStatus"] != 0:
        error = f"host exited with status {data['exitStatus']}"
    else:
        error = None
    return {"exitStatus": data["exitStatus"], "timedOut": data["timedOut"]}, error


def process_evidence(folder, required):
    """Return the native exit/timeout receipt and any error, also when regrading offline."""
    try:
        raw = regular_bytes(folder / "process.json", limit=16384, missing=True)
    except EvidenceError:
        return {}, "invalid process.json: native process status unreadable"
    return parse_process(raw, required)


def invalid_run(folder, process, error):
    return {"score": None, "costUsd": 0, "turns": 0, "error": f"invalid run evidence: {error}", "usage": {},
            "judgeCostUsd": 0, "graders": [], "folder": folder.as_posix(), **process, "workspaceVerified": False}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def json_bytes(value):
    return json.dumps(value, indent=1).encode("utf-8")


def manifest_sha(hashes):
    return sha(json.dumps(hashes, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def save_evidence(path, raw, limit):
    if len(raw) > limit or not stat.S_ISDIR(checked(path.parent).st_mode):
        raise EvidenceError("evidence output limit or parent invalid")
    try:
        with path.open("xb") as file:
            file.write(raw)
    except OSError as error:
        raise EvidenceError("cannot create evidence artifact") from error


def valid_hashes(entries):
    if not isinstance(entries, dict) or len(entries) > MAX_ENTRIES:
        return False
    return all(declared_path(rel) and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
               for rel, digest in entries.items())


def capture_workspace(folder, before, snapshot):
    """Write versioned local evidence tying the post-capture grader input and diff to one workspace snapshot."""
    diff = changes(folder / "work", before, snapshot=snapshot)
    raw = json_bytes(diff)
    receipt = {"schema": 1, "workPath": (folder / "work").as_posix(),
               "before": before, "beforeSha256": manifest_sha(before), "after": file_hashes(snapshot),
               "changesSha256": sha(raw),
               "artifacts": {}}
    for name in ("events.jsonl", "answer.txt", "process.json", "stderr.txt"):
        data = regular_bytes(folder / name, limit=16384 if name == "process.json" else MAX_LOG,
                             missing=name == "answer.txt")
        receipt["artifacts"][name] = None if data is None else sha(data)
    save_evidence(folder / "changes.json", raw, MAX_DIFF)
    save_evidence(folder / "workspace.json", json_bytes(receipt), MAX_TOTAL)
    return receipt


def validate_grader_paths(case):
    for grader in case["graders"]:
        if not isinstance(grader, dict):
            raise EvidenceError("invalid grader")
        kind = grader.get("type")
        if kind in ("regex", "llm"):
            target = inline_map(grader.get("target" if kind == "regex" else "focus"))
            if isinstance(target, dict):
                if target.get("source") != "file":
                    raise EvidenceError("unknown file grader source")
                declared_path(target.get("path"))
            elif (kind == "regex" and target not in (None, "last_message", "trace")) or (kind == "llm" and target is not None):
                raise EvidenceError("invalid grader source")
            if kind == "regex":
                re.compile(str(grader["pattern"]), regex_flags(str(grader.get("flags") or "")))
                if grader.get("match", "contains") not in ("contains", "not_contains"):
                    raise EvidenceError("invalid regex match")
            elif not isinstance(grader.get("criteria"), str):
                raise EvidenceError("invalid judge criterion")
        elif kind == "file_exists":
            parts = relative_parts(grader.get("path"))
            if any(part in SKIP_DIRS for part in parts[:-1]):
                raise EvidenceError("file glob targets an excluded directory")
        elif kind == "tool_used":
            if not isinstance(grader.get("tool"), str):
                raise EvidenceError("missing grader tool")
            if grader.get("input_match"):
                re.compile(str(grader["input_match"]))
            low, high = int(grader.get("min", 1)), grader.get("max")
            if low < 0 or (high not in (None, "") and int(high) < low):
                raise EvidenceError("invalid grader count bounds")
        else:
            raise EvidenceError("unknown grader type")
        weight = float(grader.get("weight", 1))
        if not math.isfinite(weight) or weight <= 0:
            raise EvidenceError("invalid grader weight")


def grade_run(host, case, folder, claude=None, judge_model=None, *, require_process_evidence=False,
              require_workspace_evidence=False, snapshot=None, evidence_error=None):
    """Grade bounded captured run artifacts. Old offline fixtures are diagnostic, not new verified receipts."""
    folder = Path(folder)
    work = folder / "work"
    try:
        raw_process = regular_bytes(folder / "process.json", limit=16384, missing=True)
        process, process_error = parse_process(raw_process, require_process_evidence)
    except EvidenceError:
        raw_process = None
        process, process_error = {}, "invalid process.json: native process status unreadable"
    if evidence_error or (require_workspace_evidence and not process):
        return invalid_run(folder, process, "; ".join(filter(None, (process_error, evidence_error)))
                           or "native process evidence unavailable")
    verified = False
    try:
        answer_raw = regular_bytes(folder / "answer.txt", limit=MAX_LOG, missing=True)
        events_raw = regular_bytes(folder / "events.jsonl", limit=MAX_LOG)
        receipt_raw = regular_bytes(folder / "workspace.json", limit=MAX_TOTAL, missing=True)
        strict_events = require_workspace_evidence or receipt_raw is not None
        events = []
        event_text = (events_raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                      if strict_events else text_bytes(events_raw))
        for line in io.StringIO(event_text):
            if line.strip().startswith("{"):
                if len(events) >= MAX_EVENTS:
                    raise EvidenceError("native event count limit exceeded")
                try:
                    events.append(strict_json(line.encode("utf-8")) if strict_events else json.loads(line))
                except (ValueError, RecursionError):
                    if strict_events:
                        raise EvidenceError("malformed or ambiguous native event") from None
                    continue
        answer = answer_raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n") if answer_raw else ""
        # Unlike Codex -o, AGY's native command produces no answer.txt. A captured receipt binds artifacts,
        # but cannot turn an unexpected file into proof of a completed AGY response.
        if host == "agy" and strict_events:
            answer = ""
        parsed = PARSERS[host](events, answer.strip() and answer)
        run_error = "; ".join(filter(None, (process_error, parsed["error"]))) or None
        raw_diff = regular_bytes(folder / "changes.json", limit=MAX_DIFF, missing=True)
        diff = strict_json(raw_diff) if raw_diff is not None else []
        if not isinstance(diff, list) or len(diff) > 2 * MAX_ENTRIES or any(not isinstance(item, dict) or item.get("tool") not in ("Write", "Edit")
                or not isinstance(item.get("input"), dict) for item in diff):
            raise EvidenceError("invalid changes evidence")
        data = snapshot_files(work) if snapshot is None else snapshot
        if receipt_raw is not None:
            if not process:
                raise EvidenceError("native process evidence unavailable")
            receipt = strict_json(receipt_raw)
            if (not isinstance(receipt, dict) or type(receipt.get("schema")) is not int or receipt["schema"] != 1 or not valid_hashes(receipt.get("before"))
                    or receipt.get("beforeSha256") != manifest_sha(receipt["before"])
                    or not valid_hashes(receipt.get("after")) or receipt["after"] != file_hashes(data)
                    or raw_diff is None or receipt.get("changesSha256") != sha(raw_diff)):
                raise EvidenceError("workspace/diff receipt mismatch")
            # Reconstruct the exact path strings saved at capture time without reading that old directory.
            recorded_work = receipt.get("workPath")
            if (not isinstance(recorded_work, str) or not recorded_work.endswith("/work")
                    or "\n" in recorded_work or "\r" in recorded_work or "\0" in recorded_work):
                raise EvidenceError("invalid recorded workspace path")
            if diff != changes(recorded_work, receipt["before"], snapshot=data):
                raise EvidenceError("workspace/diff content mismatch")
            artifacts = {"events.jsonl": sha(events_raw), "answer.txt": None if answer_raw is None else sha(answer_raw)}
            artifacts["process.json"] = None if raw_process is None else sha(raw_process)
            artifacts["stderr.txt"] = sha(regular_bytes(folder / "stderr.txt", limit=MAX_LOG))
            if receipt.get("artifacts") != artifacts:
                raise EvidenceError("run artifact receipt mismatch")
            verified = True
        if require_workspace_evidence and not verified:
            raise EvidenceError("missing workspace.json: workspace evidence unavailable")
        validate_grader_paths(case)
    except (EvidenceError, ValueError, TypeError, KeyError, AttributeError, OSError, re.error, OverflowError, RecursionError) as error:
        return invalid_run(folder, process, str(error))
    graders, total, earned, judge_cost, failed = [], 0.0, 0.0, 0.0, None
    for grader in case["graders"]:
        kind, weight = grader.get("type"), float(grader.get("weight") or 1)
        try:
            if kind == "regex":
                ok, why = grade_regex(grader, parsed, work, snapshot=data)
            elif kind == "file_exists":
                ok, why = grade_file_exists(grader, work, snapshot=data)
            elif kind == "tool_used":
                ok, why = grade_tool_used(grader, host, parsed, diff)
            elif kind == "llm":
                if run_error:
                    ok, why = False, "not judged: the run did not finish successfully"
                elif failed:
                    ok, why = False, "not judged: an earlier grader invalidated the run"
                else:
                    ok, why, cost = grade_llm(grader, parsed, work, claude, judge_model, snapshot=data)
                    combined = add_reported_cost(judge_cost, cost)
                    if combined is None:
                        ok, why = None, f"judge cost subtotal unavailable or overflows: {why}"
                    else:
                        judge_cost = combined
                    if ok is None:
                        ok, why, failed = False, f"grader error: {why}", failed or f"grader {grader.get('name')}: {why}"
            else:
                raise ValueError(f"unknown grader type {kind!r}")
        except (KeyError, ValueError, re.error, TypeError, OSError) as error:
            ok, why, failed = False, f"grader error: {error}", failed or f"grader {grader.get('name')}: {error}"
        graders.append({"name": grader.get("name"), "type": kind, "weight": weight, "pass": ok, "explanation": why})
        if ok is not None:
            total += weight
            earned += weight if ok else 0
    error = run_error or failed or (None if total else f"every grader is n/a on {host}")
    run = {"score": None if error else round(earned / total, 4), "costUsd": 0, "turns": parsed["turns"] or 1,
           "error": error, "usage": parsed["usage"], "judgeCostUsd": round(judge_cost, 4), "graders": graders,
           "folder": folder.as_posix(), **process, "workspaceVerified": verified,
           **({"workspaceEvidenceVersion": 1} if verified else {})}
    if parsed.get("init"):
        run["init"] = parsed["init"]
    return run


# ---------------------------------------------------------------- running a host

def user_setup(host):
    """Hash the declared local configuration entries without following links or reading unrelated paths."""
    home = Path.home().resolve()
    configured = os.environ.get("CODEX_HOME")
    codex = Path(configured) if configured else home / ".codex"
    if host == "codex" and not codex.is_absolute():
        raise EvidenceError("CODEX_HOME must be absolute for verified setup evidence")
    budget, found = EvidenceBudget(), {}
    for pattern in USER_SETUP[host]:
        base = Path(pattern.format(home=home, codex=codex))
        info = checked(base, missing=True)
        if info is None:
            continue
        if stat.S_ISDIR(info.st_mode):
            items = [base / name for name in budget.list(base)]
        else:
            budget.entries += 1
            if budget.entries > MAX_ENTRIES:
                raise EvidenceError("setup entry limit exceeded")
            items = [base]
        for item in items:
            relative_parts(item.name)
            info = checked(item)
            data = (snapshot_files(item, skip=(), budget=budget) if stat.S_ISDIR(info.st_mode)
                    else {".": budget.read(item)})
            if not any(data.values()):
                continue
            digest = hashlib.sha256()
            for name in sorted(data, key=Path):
                digest.update(name.encode() + b"\0" + data[name] + b"\0")
            try:
                key = "~/" + item.relative_to(home).as_posix()
            except ValueError:
                key = item.as_posix()
            found[key] = digest.hexdigest()[:12]
    return found


# Codex reports "codex-cli <version>"; Antigravity reports the version alone.
HOST_VERSION_LINE = re.compile(r"(?:codex-cli +)?[0-9]+\.[0-9]+\.[0-9]+"
                               r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
                               r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?")


def known_host_version(value):
    return isinstance(value, str) and HOST_VERSION_LINE.fullmatch(value) is not None


def version(exe):
    """Read exactly one recognized version from a successful probe, ignoring incidental diagnostics."""
    try:
        proc = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60)
        if proc.returncode:
            return "unknown"
        lines = [line for output in (proc.stdout, proc.stderr) for line in map(str.strip, output.splitlines())
                 if known_host_version(line)]
        return lines[0] if len(lines) == 1 else "unknown"
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return "unknown"


def host_command(host, exe, args, work, prompt, folder):
    """(command, stdin text) for one headless run in work."""
    if host == "codex":
        command = [exe, "exec", "--ignore-user-config", "--skip-git-repo-check", "-s", "workspace-write"]
        if os.name == "nt":  # --ignore-user-config drops the user's Windows sandbox setting, and reads fail without one
            command += ["-c", "windows.sandbox=elevated"]
        command += ["-c", "approval_policy=never"]
        command += ["-c", f"model_reasoning_effort={args.effort}"] if args.effort else []
        command += ["-m", args.model] if args.model else []
        return command + ["-C", str(work), "--json", "-o", str(folder / "answer.txt"), "--ephemeral", "-"], prompt
    return [exe, "-p", prompt, "--output-format", "stream-json", "--model", args.model, "--effort", args.effort,
            "--mode", "accept-edits", "--print-timeout", f"{args.timeout}s",
            # no --disable-slash-commands: it also turns off skill expansion (agy --help), for every case
            "--log-file", str(folder / "agy.log")], None


def terminate_native(proc):
    """Best effort cancellation of the native host and its ordinary children."""
    # Python's communicate()/wait() may reap a leader while handling Ctrl-C.
    # Its numeric PID could then be recycled; never signal it or its old group.
    if proc.returncode is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        # The host owns the isolated process group whose id is its unreaped PID.
        # Do not poll/wait on the leader before signaling the group.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait()


def run_once(command, stdin, cwd, folder, timeout):
    """Keep the host output and native process status beside each other; return (seconds, timed out)."""
    start = time.monotonic()
    if not stat.S_ISDIR(checked(folder).st_mode):
        raise EvidenceError("invalid native run folder")
    with open(folder / "events.jsonl", "x", encoding="utf-8") as out, \
            open(folder / "stderr.txt", "x", encoding="utf-8") as err, \
            open(folder / "process.json", "x", encoding="utf-8") as receipt:
        proc = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                stdout=out, stderr=err, text=True, encoding="utf-8", errors="replace",
                                start_new_session=os.name != "nt")
        try:
            proc.communicate(stdin, timeout=timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            terminate_native(proc)
            timed_out = True
        except KeyboardInterrupt:
            terminate_native(proc)
            raise
        evidence = {"exitStatus": proc.returncode, "timedOut": timed_out, "timeoutSeconds": timeout}
        receipt.write(json.dumps(evidence) + "\n")
    return time.monotonic() - start, timed_out


def selected(lv, root, args):
    for folder in lv.case_dirs(root):
        if args.case and not fnmatch.fnmatchcase(folder.name, args.case):
            continue
        case = lv.read_case(folder / "case.yaml")
        if args.tag and not set(args.tag) & set(case.get("tags") or []):
            continue
        yield folder.name, case


def run_host(args, root, temp, lv):
    """`eval_live.py run --host codex|agy`: lv is the eval_live module (its snapshot, bundle and scaffold helpers)."""
    host = args.host
    root = Path(root).resolve()
    if args.adaptive or args.ablation != "none":
        raise lv.EvalError(f"--adaptive and --ablation with-without run on the claude host only, not {host}.")
    exe, claude = shutil.which(host), shutil.which("claude")
    if not exe:
        raise lv.EvalError(f"{host} is not on PATH.")
    cases = list(selected(lv, root, args))
    if not cases:
        raise lv.EvalError("No case matches --case/--tag.")
    for _, case in cases:
        lv.case_run_count(case, args.runs)
    needs_judge = any(g.get("type") == "llm" for _, case in cases for g in case["graders"])
    if needs_judge and not claude:
        raise lv.EvalError("claude is not on PATH, and the llm graders need it for the judge.")
    env = lv.scaffold_env()
    run_id = f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
    run_dir = Path(temp or tempfile.gettempdir()).resolve() / f"tinker_eval_{run_id}"
    tree = run_dir / "tinker"
    source_commit = lv.checkout_commit(root)
    lv.snapshot(root, tree)
    measurement = lv.measured_snapshot(tree, source_commit)
    cases = list(selected(lv, tree, args))
    if not cases:
        raise lv.EvalError("No case matches --case/--tag in the measured snapshot.")
    counts = {name: lv.case_run_count(case, args.runs) for name, case in cases}
    suite = lv.render_bundle(tree, run_dir / "home") / lv.BUNDLE_EVALS  # the scaffolds, LF and with root.txt
    bash = shutil.which("bash", path=env["PATH"])
    try:
        setup_fingerprint = user_setup(host)
    except EvidenceError as error:
        raise lv.EvalError(f"User setup identity unavailable: {error}") from error
    doc = {"host": host, "hostVersion": version(exe), "startedAt": datetime.now(timezone.utc).isoformat(),
           "suite": {"modelOverride": args.model or CODEX_MODEL, "judgeModel": args.judge_model,
                     "effort": args.effort or "provider-default"},
           **measurement, "userSetup": setup_fingerprint, "costUsd": 0, "cases": []}
    total = sum(counts.values())
    print(f"Run folder: {run_dir} ({total} {host} runs, one at a time)", flush=True)
    if doc["userSetup"]:
        groups = {}
        for key in doc["userSetup"]:
            parent, _, name = key.rpartition("/")
            groups.setdefault(parent if parent.endswith(("skills", "plugins")) else key, []).append(name)
        print(f"Not isolated: {host} also loads the user's own "
              + ", ".join(k if k in doc["userSetup"] else f"{k} ({', '.join(v) if len(v) < 6 else len(v)})"
                          for k, v in groups.items())
              + "; the runs measure the snapshot with them (userSetup in the result).", flush=True)
    stop = None
    suite_judge_cost = 0.0
    # Capture evaluator control material before a native host can modify its temp directory. This is a
    # best-effort sequential consistency check, not an isolated write boundary or concurrency guarantee.
    try:
        prompts = {name: case_prompt(tree / lv.LIVE / name / "case.yaml") for name, _ in cases}
        controls = [file_hashes(snapshot_files(path, skip=())) for path in (tree, suite)]
    except (EvidenceError, ValueError, OSError) as error:
        raise lv.EvalError(f"Cannot capture evaluation controls: {error}") from error
    runs_root = run_dir / "runs"
    runs_root.mkdir()
    for name, case in cases:
        prompt, runs = prompts[name], []
        for index in range(counts[name]):
            if not stop:
                try:
                    if [file_hashes(snapshot_files(path, skip=())) for path in (tree, suite)] != controls:
                        stop = "evaluation scaffold or measured snapshot changed after capture"
                except EvidenceError:
                    stop = "evaluation controls could not be reverified"
            if stop:
                runs.append({"score": None, "costUsd": 0, "turns": 0, "error": f"not run: {stop}"})
                continue
            try:
                if not stat.S_ISDIR(checked(runs_root).st_mode):
                    raise EvidenceError("invalid runs parent")
                folder = runs_root / f"{name}-{index + 1}"
                folder.mkdir()
                work = folder / "work"
                work.mkdir()
                save_evidence(folder / "prompt.md", prompt.encode("utf-8"), MAX_FILE)
            except (EvidenceError, OSError) as error:
                stop = "native run folder could not be verified or created"
                runs.append({"score": None, "costUsd": 0, "turns": 0, "error": f"not run: {stop}"})
                continue
            setup = subprocess.run([bash, (suite / name / "setup.sh").as_posix()], cwd=work, env=env,
                                   capture_output=True, text=True, encoding="utf-8", errors="replace")
            if setup.returncode != 0:
                raise lv.EvalError(f"The scaffold of {name} failed:\n{setup.stderr.strip()}")
            try:
                before = files_of(work)
                validate_grader_paths(case)
            except (EvidenceError, ValueError, TypeError, KeyError, re.error, OverflowError) as error:
                raise lv.EvalError(f"Cannot verify scaffold and graders of {name}: {error}") from error
            command, stdin = host_command(host, exe, args, work, prompt, folder)
            started = time.monotonic()
            try:
                seconds, _ = run_once(command, stdin, work, folder, args.timeout)
                if [file_hashes(snapshot_files(path, skip=())) for path in (tree, suite)] != controls:
                    raise EvidenceError("evaluation controls changed during native run")
                after = snapshot_files(work)
                capture_workspace(folder, before, after)
                run = grade_run(host, case, folder, claude, args.judge_model, require_process_evidence=True,
                                require_workspace_evidence=True, snapshot=after)
            except (EvidenceError, OSError, ValueError, subprocess.SubprocessError) as error:
                seconds = time.monotonic() - started
                run = grade_run(host, case, folder, claude, args.judge_model, require_process_evidence=True,
                                require_workspace_evidence=True, evidence_error=str(error))
            run["durationMs"] = round(seconds * 1000)
            combined = add_reported_cost(suite_judge_cost, run.get("judgeCostUsd", 0))
            if combined is None:
                doc["judgeCostError"] = "reported judge cost total unavailable or overflows"
                stop = doc["judgeCostError"]
            else:
                suite_judge_cost = combined
            if run.get("timedOut") is True:
                stop = "native run timed out; detached descendants may still be running"
            elif run["error"] and USAGE_LIMIT.search(run["error"]):
                stop = f"{host} reported a usage limit ({run['error'][:200]})"
            elif run["error"] and run["error"].startswith("invalid run evidence:"):
                # A malformed or unsafe receipt can also conceal a host quota failure. Do not spend more calls.
                stop = "native run evidence could not be verified"
            runs.append(run)
            verdicts = ", ".join(f"{g['name']} {'n/a' if g['pass'] is None else 'pass' if g['pass'] else 'FAIL'}"
                                 for g in run["graders"])
            print(f"{name} #{index + 1}: score {run['score']} in {round(seconds)}s"
                  + (f", ERROR {run['error']}" if run["error"] else "") + f" ({verdicts})", flush=True)
        doc["cases"].append({"name": name, "arms": {"with": runs}})
    failed = (bool(stop) or not doc["cases"]
              or any(not c["arms"]["with"] or any(lv.run_error(r, native=True) for r in c["arms"]["with"])
                     for c in doc["cases"]))
    doc["suiteExitStatus"] = int(failed)
    doc["judgeCostUsd"] = round(suite_judge_cost, 4)
    result = run_dir / "result.json"
    raw_result = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
    try:
        save_evidence(result, raw_result, MAX_DIFF)
    except EvidenceError:
        failed = True
        doc["suiteExitStatus"] = 1
        doc["artifactError"] = "native result folder could not be verified or created"
        raw_result = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
    try:
        live = root / lv.LIVE
        if not stat.S_ISDIR(checked(live).st_mode):
            raise EvidenceError("invalid result parent")
        result_parent = live / "results"
        result_parent.mkdir(exist_ok=True)
        kept = result_parent / f"{run_id}.json"
        save_evidence(kept, raw_result, MAX_DIFF)
    except (EvidenceError, OSError) as error:
        raise lv.EvalError(f"Cannot preserve native result: {error}") from error
    print(f"Result: {kept.as_posix()}")
    if stop:
        print(f"Stopped early: {stop}. The result stays invalid.", flush=True)
    return int(failed)
