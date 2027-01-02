import contextlib
import io
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import usage_report  # noqa: E402


def assistant(message_id, request_id, model="claude-sonnet-4", content=None, timestamp=None, **usage):
    usage.setdefault("input_tokens", 10)
    usage.setdefault("output_tokens", 5)
    message = {"id": message_id, "model": model, "usage": usage, "content": content or [{"type": "text", "text": "ok"}]}
    entry = {"type": "assistant", "requestId": request_id, "message": message}
    if timestamp:
        entry["timestamp"] = timestamp
    return entry


BASE = datetime.now(timezone.utc) - timedelta(days=1)


def at(minutes=0, days_ago=0):
    """An ISO request time, minutes after a base one day ago (or days_ago days before it)."""
    return (BASE + timedelta(minutes=minutes) - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


def calls(count):
    return [{"type": "tool_use", "name": "Read", "input": {}} for _ in range(count)] or None


def opus(message_id, minutes, read=0, written=0, tools=0, output=1_000):
    return assistant(message_id, message_id, model="claude-opus-5-5", content=calls(tools), timestamp=at(minutes),
                     input_tokens=0, output_tokens=output, cache_read_input_tokens=read,
                     cache_creation_input_tokens=written, cache_creation={"ephemeral_1h_input_tokens": written,
                                                                          "ephemeral_5m_input_tokens": 0})


def with_advisor(entry, model="claude-fable-5-2", input_tokens=100_000, output_tokens=10_000):
    """The entry with one advisor call, recorded as Claude Code does: an advisor_message iteration with its own model,
    left out of the top-level usage."""
    entry["message"]["usage"]["iterations"] = [
        {"type": "message", "input_tokens": 2, "output_tokens": 100},
        {"type": "advisor_message", "model": model, "input_tokens": input_tokens, "output_tokens": output_tokens,
         "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        {"type": "message", "input_tokens": 2, "output_tokens": 200}]
    return entry


def skill_call(name):
    return [{"type": "tool_use", "name": "Skill", "input": {"skill": name}}]


def user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


class UsageReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.claude = Path(self.tmp.name, "projects")
        self.codex = Path(self.tmp.name, "sessions")
        self.project = self.claude / "proj"
        self.project.mkdir(parents=True)

    def write(self, path, entries, raw=()):
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(entry) for entry in entries] + list(raw)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def rows(self, days=7):
        report = usage_report.build_report(days, self.claude, self.codex)
        return {row["workflow"]: row for row in report["hosts"][0]["workflows"]}

    def test_a_response_repeated_on_every_content_block_counts_once(self):
        self.write(self.project / "s1.jsonl", [assistant("m1", "r1"), assistant("m1", "r1"), assistant("m2", "r2")],
                   raw=["not json", "{broken"])
        row = self.rows()["other"]
        self.assertEqual((row["sessions"], row["requests"], row["input"], row["output"]), (1, 2, 20, 10))

    def test_subagent_transcripts_roll_into_their_parent_session(self):
        self.write(self.project / "s1.jsonl", [assistant("m1", "r1")])
        self.write(self.project / "s1" / "subagents" / "agent-a.jsonl", [assistant("m2", "r2"), assistant("m3", "r3")])
        row = self.rows()["other"]
        self.assertEqual((row["sessions"], row["requests"]), (1, 3))

    def test_sessions_are_attributed_to_the_first_tinker_workflow(self):
        self.write(self.project / "a.jsonl", [assistant("m1", "r1", content=skill_call("tinker:tinker-implement")),
                                              assistant("m2", "r2", content=skill_call("tinker:review"))])
        self.write(self.project / "b.jsonl", [user("<command-name>/tinker:investigate</command-name>"), assistant("m3", "r3")])
        self.write(self.project / "c.jsonl", [assistant("m4", "r4", content=skill_call("tinker"))])
        self.write(self.project / "d.jsonl", [assistant("m5", "r5", content=skill_call("other:thing"))])
        self.write(self.project / "e.jsonl", [assistant("m6", "r6")])
        self.write(self.project / "f.jsonl", [assistant("m7", "r7")])
        self.write(self.project / "f" / "subagents" / "agent-x.jsonl", [user("<command-name>/tinker-shape</command-name>")])
        rows = self.rows()
        self.assertEqual(rows["implement"]["sessions"], 1)
        self.assertEqual(rows["investigate"]["sessions"], 1)
        self.assertEqual(rows["front-door"]["sessions"], 1)
        self.assertEqual(rows["shape"]["sessions"], 1)
        self.assertEqual(rows["other"]["sessions"], 2)
        self.assertNotIn("review", rows)

    def test_workflow_names(self):
        for name, expected in [("tinker", "front-door"), ("tinker:tinker", "front-door"), ("tinker-implement", "implement"),
                               ("tinker:tinker-bug-fix", "bug-fix"), ("other", None), ("tinkerbell", None)]:
            self.assertEqual(usage_report.workflow_from_name(name), expected, name)

    def test_cost_arithmetic_with_five_minute_and_one_hour_cache_writes(self):
        usage = {"input": 1_000_000, "output": 1_000_000, "cache_read": 1_000_000, "cache_write": 1_000_000,
                 "cache_write_1h": 400_000}
        # sonnet: 2 in + 10 out + 0.10 read + 600k 5m writes at 2.5 + 400k 1h writes at 4
        self.assertAlmostEqual(usage_report.request_cost("claude-sonnet-4", usage), 2 + 10 + 0.10 + 1.5 + 1.6)
        unsplit = dict(usage, cache_write_1h=0)
        self.assertAlmostEqual(usage_report.request_cost("claude-opus-4", unsplit), 4 + 20 + 0.20 + 5.0)
        self.assertIsNone(usage_report.request_cost("gpt-9", usage))

    def test_cost_flows_through_the_report_with_the_cache_split(self):
        self.write(self.project / "s1.jsonl", [assistant(
            "m1", "r1", model="claude-haiku-4", input_tokens=1_000_000, output_tokens=0,
            cache_creation_input_tokens=1_000_000, cache_creation={"ephemeral_1h_input_tokens": 1_000_000,
                                                                   "ephemeral_5m_input_tokens": 0})])
        row = self.rows()["other"]
        self.assertAlmostEqual(row["est_usd"], 0.10 + 0.20)
        self.assertEqual(row["avg_context"], 2_000_000)

    def test_unknown_model_counts_tokens_but_no_cost_and_is_listed(self):
        self.write(self.project / "s1.jsonl", [assistant("m1", "r1", model="mystery-1")])
        report = usage_report.build_report(7, self.claude, self.codex)
        row = report["hosts"][0]["workflows"][0]
        self.assertEqual((row["input"], row["est_usd"]), (10, 0.0))
        self.assertEqual(report["hosts"][0]["unpriced_models"], ["mystery-1"])

    def test_the_workflow_table_counts_old_rows_of_a_recent_file_and_the_cache_lines_do_not(self):
        # The table picks transcripts by file time and counts every row in them: a chat that ran before the window
        # and continued inside it counts in full. The cache lines count requests by their own time.
        self.write(self.project / "s1.jsonl", [assistant("m1", "r1", timestamp=at(days_ago=20)),
                                               assistant("m2", "r2", timestamp=at())])
        claude = usage_report.build_report(7, self.claude, self.codex)["hosts"][0]
        self.assertEqual(claude["workflows"][0]["requests"], 2)
        self.assertEqual(claude["cache"]["main"]["requests"], 1)

    def main_chat_and_helper(self):
        self.write(self.project / "s1.jsonl", [
            opus("m1", 0, written=100_000, tools=1),             # first request, all of it written
            opus("m2", 1, read=100_000, written=10_000, tools=2),
            opus("m3", 180, written=110_000, tools=1),           # 3 h later: the cache expired, rebuilt
            opus("m4", 181, read=20_000, written=30_000),        # context fell to 50k and stayed: a compaction
            opus("m5", 183, read=50_000, written=1_000, tools=1)])
        self.write(self.project / "s1" / "subagents" / "agent-a.jsonl", [
            assistant("h1", "h1", model="claude-sonnet-5-5", timestamp=at(2), input_tokens=0, output_tokens=1_000,
                      cache_creation_input_tokens=10_000, cache_creation={"ephemeral_5m_input_tokens": 10_000}),
            assistant("h2", "h2", model="claude-haiku-5-5", timestamp=at(3), input_tokens=0, output_tokens=1_000)])

    def test_cache_lines_for_main_chats_and_helpers(self):
        self.main_chat_and_helper()
        cache = usage_report.build_report(7, self.claude, self.codex)["hosts"][0]["cache"]
        main, helpers = cache["main"], cache["helpers"]
        self.assertEqual((main["chats"], main["requests"]), (1, 5))
        self.assertAlmostEqual(main["est_usd"], 0.82 + 0.12 + 0.90 + 0.264 + 0.038)
        self.assertAlmostEqual(main["hit_rate"], 170_000 / 421_000, places=4)
        self.assertAlmostEqual(main["usd_split"]["read"], 0.034)
        self.assertAlmostEqual(main["usd_split"]["write"], 2.008)
        self.assertAlmostEqual(main["usd_split"]["output"], 0.1)
        self.assertAlmostEqual(main["usd_per_request"], 2.142 / 5, places=4)
        self.assertEqual(main["tool_calls_per_request"], 1.0)
        self.assertEqual(main["tool_call_shares"], {"none": 0.2, "one": 0.6, "more": 0.2})
        self.assertEqual(main["expired_rebuilds"]["count"], 1)
        self.assertAlmostEqual(main["expired_rebuilds"]["est_usd"], 0.88)
        self.assertEqual((main["compactions"]["count"], main["compactions"]["median_context_after"]), (1, 50_000))
        self.assertAlmostEqual(main["compactions"]["est_usd"], 0.24)
        self.assertEqual(main["first_request_by_folder"], [{"folder": "proj", "chats": 1, "median": 100_000,
                                                           "p25": 100_000, "max": 100_000}])
        self.assertEqual((helpers["threads"], helpers["requests"]), (1, 2))
        self.assertAlmostEqual(helpers["est_usd"], 0.035 + 0.0005)
        self.assertAlmostEqual(helpers["share_of_usd"], 0.0355 / (2.142 + 0.0355), places=4)
        self.assertEqual(helpers["requests_by_family"], {"haiku": 1, "sonnet": 1})

    def test_a_response_copied_into_a_resumed_chat_counts_once_and_is_no_first_request(self):
        first = self.write(self.project / "a.jsonl", [opus("m1", 0, written=50_000), opus("m2", 1, read=50_000)])
        past = time.time() - 60
        os.utime(first, (past, past))
        self.write(self.project / "b.jsonl", [opus("m1", 0, written=50_000), opus("m2", 1, read=50_000),
                                              opus("m3", 2, read=50_000, written=5_000)])
        main = usage_report.build_report(7, self.claude, self.codex)["hosts"][0]["cache"]["main"]
        self.assertEqual((main["chats"], main["requests"]), (2, 3))
        self.assertEqual(main["first_request_by_folder"][0]["chats"], 1)

    def test_cache_lines_name_their_window_and_stay_short_unless_asked(self):
        self.main_chat_and_helper()
        def run(*extra):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                usage_report.main(["--claude-dir", str(self.claude), "--codex-dir", str(self.codex), *extra])
            text = out.getvalue()
            block = "Cache, main chats" + text.split("Cache, main chats")[1].split("\n\n")[0]
            return text, block.strip("\n").splitlines()
        text, block = run()
        self.assertIn("by request time", block[0])
        self.assertIn("transcripts changed in the last 7 days", text)
        self.assertLessEqual(len(block), 6)
        _, detail = run("--cache-detail")
        self.assertGreater(len(detail), len(block))

    def test_advisor_calls_count_once_per_response_at_their_own_model_split_by_side(self):
        advised = with_advisor(opus("m1", 0, written=50_000, tools=1))
        # the response repeats on every content block, each row carrying the same iterations
        self.write(self.project / "s1.jsonl", [advised, advised, opus("m2", 1, read=50_000)])
        self.write(self.project / "s1" / "subagents" / "agent-a.jsonl", [with_advisor(
            assistant("h1", "h1", model="claude-opus-5-5", timestamp=at(2)), model="claude-fable-5-1",
            input_tokens=50_000, output_tokens=0)])
        report = usage_report.build_report(7, self.claude, self.codex)
        cache = report["hosts"][0]["cache"]
        advisor = cache["advisor"]
        self.assertEqual((advisor["calls"], advisor["main"], advisor["helpers"]), (2, 1, 1))
        self.assertEqual((advisor["input"], advisor["output"]), (150_000, 10_000))
        # fable: 100k in at $8 + 10k out at $40, then 50k in
        self.assertAlmostEqual(advisor["est_usd"], 0.80 + 0.40 + 0.40)
        self.assertEqual(advisor["calls_by_model"], {"claude-fable-5-1": 1, "claude-fable-5-2": 1})
        self.assertAlmostEqual(cache["main"]["est_usd"], 0.42 + 0.03)  # the chat's own cost, without the advisor
        row = report["hosts"][0]["workflows"][0]
        self.assertEqual(row["requests"], 3)  # an advisor call is part of its response, not a request of its own
        self.assertAlmostEqual(row["est_usd"], 0.42 + 0.03 + 0.00014 + 1.60, places=4)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            usage_report.main(["--claude-dir", str(self.claude), "--codex-dir", str(self.codex)])
        self.assertIn("advisor: 2 calls (main 1, helpers 1)", out.getvalue())

    def test_days_window_uses_file_modification_time(self):
        old = self.write(self.project / "old.jsonl", [assistant("m1", "r1")])
        self.write(self.project / "new.jsonl", [assistant("m2", "r2")])
        past = time.time() - 10 * 86400
        os.utime(old, (past, past))
        self.assertEqual(self.rows(days=7)["other"]["sessions"], 1)
        self.assertEqual(self.rows(days=30)["other"]["sessions"], 2)

    def codex_file(self, name, totals, user_text=None, session_id="s-1"):
        entries = [{"type": "session_meta", "payload": {"session_id": session_id, "id": name}},
                   {"type": "turn_context", "payload": {"model": "gpt-6"}}]
        if user_text:
            entries.append({"type": "response_item", "payload": {"type": "message", "role": "user",
                                                                 "content": [{"type": "input_text", "text": user_text}]}})
        for index, (input_tokens, cached, output) in enumerate(totals):
            total = {"input_tokens": input_tokens, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
                     "output_tokens": output, "total_tokens": input_tokens + output}
            entries.append({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": total}}})
        return self.write(self.codex / "2026" / "11" / "12" / f"rollout-{name}.jsonl", entries)

    def test_codex_uses_the_last_cumulative_total_and_attributes_the_skill(self):
        self.codex_file("a", [(100, 50, 10), (300, 200, 40), (700, 600, 90)],
                        user_text="<skill>\n<name>tinker:tinker-investigate</name>\n</skill>")
        report = usage_report.build_report(7, self.claude, self.codex)
        row = report["hosts"][1]["workflows"][0]
        self.assertEqual(row["workflow"], "investigate")
        self.assertEqual((row["requests"], row["input"], row["cache_read"], row["output"]), (3, 100, 600, 90))
        self.assertEqual(row["avg_context"], round(700 / 3))
        self.assertIsNone(row["est_usd"])

    def test_codex_subagent_files_join_their_session(self):
        self.codex_file("a", [(100, 0, 10)], user_text="[$tinker:tinker](skills/tinker/SKILL.md)")
        self.codex_file("b", [(50, 0, 5)], session_id="s-1")
        row = usage_report.build_report(7, self.claude, self.codex)["hosts"][1]["workflows"][0]
        self.assertEqual((row["workflow"], row["sessions"], row["input"]), ("front-door", 1, 150))

    def codex_host(self):
        return usage_report.build_report(7, self.claude, self.codex)["hosts"][1]

    def codex_snapshot(self, file, thread, rows, session="root", **meta):
        entries = [{"type": "session_meta", "payload": {"id": thread, "session_id": session, **meta}}]
        entries += [{"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": row}}}
                    for row in rows]
        return self.write(self.codex / f"rollout-{file}.jsonl", entries)

    @staticmethod
    def counters(gross, cached=0, written=0, output=0):
        return {"input_tokens": gross, "cached_input_tokens": cached, "cache_write_input_tokens": written,
                "output_tokens": output, "total_tokens": gross + output}

    @staticmethod
    def codex_count_event(total):
        return {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": total}}}

    @staticmethod
    def codex_window_end_event(previous_total, window=200_000):
        # Actual native shape in Codex TokenUsageInfo.fill_to_context_window.
        full = dict(input_tokens=0, cached_input_tokens=0, cache_write_input_tokens=0,
                    output_tokens=0, reasoning_output_tokens=0, total_tokens=window)
        return {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": full, "last_token_usage": dict(full, total_tokens=max(0, window - previous_total)),
            "model_context_window": window}}}

    def codex_event_snapshot(self, file, thread, events, **meta):
        return self.write(self.codex / f"rollout-{file}.jsonl",
                          [{"type": "session_meta", "payload": {"id": thread, "session_id": "root", **meta}},
                           *events])

    def test_codex_malformed_known_event_preserves_only_prior_compatible_prefix(self):
        a = self.codex_count_event(self.counters(100, 20, 10, 5))
        b = self.codex_count_event(self.counters(300, 30, 20, 10))
        bad_events = [{"type": "event_msg"}] + [
            {"type": "event_msg", "payload": value}
            for value in (None, [], False, "bad", {}, {"type": None}, {"type": False}, {"type": " "})]
        for gap in bad_events:
            with self.subTest(gap=gap):
                path = self.codex_event_snapshot("gap", "root", [a, gap, b])
                with path.open("ab") as stream:
                    stream.write(b"{ malformed tail\n")
                host = self.codex_host()
                (row,) = host["workflows"]
                self.assertEqual((row["requests"], row["input"], row["cache_read"], row["cache_write"], row["output"]),
                                 (1, 70, 20, 10, 5))
                quality = host["usage_quality"]
                self.assertEqual(quality["incomplete_event_threads"], 1)
                self.assertEqual(quality["invalid_snapshots"], 0)
                self.assertEqual(quality["context_window_limited_threads"], 0)
                self.assertTrue(quality["partial"])
                self.assertIn("only observed compatible pre-event prefixes", usage_report.render(
                    usage_report.build_report(7, self.claude, self.codex)))

    def test_codex_known_event_gap_caps_compatible_copies_and_preserves_distinct_child(self):
        a, b, c = (self.codex_count_event(self.counters(n, n // 10, n // 10, n // 10))
                   for n in (100, 200, 300))
        gap = {"type": "event_msg", "payload": None}
        self.codex_event_snapshot("a-full-copy", "root", [a, b, c])
        self.codex_event_snapshot("z-early-gap", "root", [a, gap, c])
        self.codex_event_snapshot("child", "child", [self.codex_count_event(self.counters(30, 5, output=5))])
        host = self.codex_host()
        (row,) = host["workflows"]
        self.assertEqual((row["requests"], row["input"], row["cache_read"], row["cache_write"], row["output"]),
                         (2, 105, 15, 10, 15))
        self.assertEqual(host["usage_quality"]["incomplete_event_threads"], 1)
        self.assertEqual(host["usage_quality"]["deduplicated_snapshots"], 1)
        self.assertTrue(host["usage_quality"]["partial"])

    def test_codex_known_event_gap_empty_prefix_and_conflicting_copy_remain_unverified(self):
        gap = {"type": "event_msg", "payload": None}
        a = self.codex_count_event(self.counters(100))
        self.codex_event_snapshot("first", "root", [gap, a])
        self.codex_event_snapshot("second", "root", [a])
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["incomplete_event_threads"], 1)
        self.assertTrue(host["usage_quality"]["partial"])
        self.codex_event_snapshot("first", "root", [a, gap])
        self.codex_event_snapshot("second", "root", [self.codex_count_event(self.counters(100, 10))])
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["conflicting_threads"], 1)

    def test_codex_known_event_gap_does_not_salvage_invalid_prefix_or_override_sentinel(self):
        a = self.codex_count_event(self.counters(100, 20, 10, 10))
        gap = {"type": "event_msg", "payload": None}
        invalid = {"type": "event_msg", "payload": {"type": "token_count", "info": []}}
        self.codex_event_snapshot("case", "root", [a, invalid, gap])
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["invalid_snapshots"], 1)
        self.assertEqual(host["usage_quality"]["incomplete_event_threads"], 0)
        limit = self.codex_window_end_event(110)
        for events, marker_count, gap_count in (([a, limit, gap], 1, 0), ([a, gap, limit], 0, 1)):
            with self.subTest(events=events):
                self.codex_event_snapshot("case", "root", events)
                host = self.codex_host()
                (row,) = host["workflows"]
                self.assertEqual((row["requests"], row["input"], row["cache_read"], row["cache_write"], row["output"]),
                                 (1, 70, 20, 10, 10))
                self.assertEqual(host["usage_quality"]["incomplete_event_threads"], gap_count)
                self.assertEqual(host["usage_quality"]["context_window_limited_threads"], marker_count)
                self.assertTrue(host["usage_quality"]["partial"])

    def test_codex_unknown_events_and_null_or_absent_token_count_info_still_ignored(self):
        a = self.codex_count_event(self.counters(100, 20, 10, 5))
        b = self.codex_count_event(self.counters(300, 30, 20, 10))
        controls = ({"type": "future_extension", "payload": None},
                    {"type": "event_msg", "payload": {"type": "future_event"}},
                    {"type": "event_msg", "payload": {"type": "token_count", "info": None}},
                    {"type": "event_msg", "payload": {"type": "token_count"}})
        self.codex_event_snapshot("controls", "root", [a, *controls, b])
        host = self.codex_host()
        (row,) = host["workflows"]
        self.assertEqual((row["requests"], row["input"], row["cache_read"], row["cache_write"], row["output"]),
                         (2, 250, 30, 20, 10))
        self.assertFalse(host["usage_quality"]["partial"])

    def test_codex_context_window_end_preserves_prefix_without_fake_totals(self):
        a = self.codex_count_event(self.counters(100, 20, 10, 10))
        b = self.codex_count_event(self.counters(220, 40, 30, 30))
        limit = self.codex_window_end_event(250)
        artificial = self.codex_count_event(dict(self.counters(10, output=2), total_tokens=200012))
        valid_looking = self.codex_count_event(self.counters(900, 100, 30, 90))
        path = self.codex_event_snapshot("limit", "root", [a, a, b, limit, artificial, valid_looking])
        # Do not parse beyond the known boundary, even if a later record is unreadable JSON.
        with path.open("ab") as stream:
            stream.write(b"{ malformed tail\n")
        host = self.codex_host()
        (row,) = host["workflows"]
        self.assertEqual((row["requests"], row["input"], row["cache_read"], row["cache_write"], row["output"]),
                         (2, 150, 40, 30, 30))
        self.assertEqual(host["usage_quality"]["context_window_limited_threads"], 1)
        self.assertEqual(host["usage_quality"]["invalid_snapshots"], 0)
        self.assertTrue(host["usage_quality"]["partial"])
        self.assertIn("only observed compatible pre-limit prefixes", usage_report.render(
            usage_report.build_report(7, self.claude, self.codex)))

    def test_codex_context_window_end_zero_delta_and_empty_prefix(self):
        a = self.codex_count_event(self.counters(210_000, 20_000, 100, 5_000))
        for events, count in (([a, self.codex_window_end_event(215_000)], 1),
                              ([self.codex_window_end_event(0), a], 0)):
            with self.subTest(count=count):
                self.codex_event_snapshot("limit", "root", events)
                host = self.codex_host()
                quality = host["usage_quality"]
                self.assertEqual(quality["context_window_limited_threads"], 1)
                self.assertEqual(quality["invalid_snapshots"], 0)
                self.assertTrue(quality["partial"])
                if count:
                    (row,) = host["workflows"]
                    self.assertEqual((row["requests"], row["input"], row["cache_read"], row["cache_write"], row["output"]),
                                     (1, 189900, 20000, 100, 5000))
                else:
                    self.assertEqual(host["workflows"], [])

    def test_codex_context_window_end_caps_compatible_copies_and_preserves_distinct_child(self):
        a, b, c = (self.codex_count_event(self.counters(n, n // 10, n // 10, n // 10))
                   for n in (100, 200, 300))
        self.codex_event_snapshot("a-full-copy", "root", [a, b, c])
        self.codex_event_snapshot("z-early-limit", "root", [a, self.codex_window_end_event(110), c])
        self.codex_event_snapshot("m-later-limit", "root", [a, b, self.codex_window_end_event(220)])
        self.codex_event_snapshot("child", "child", [self.codex_count_event(self.counters(30, 5, output=5))])
        host = self.codex_host()
        (row,) = host["workflows"]
        self.assertEqual((row["requests"], row["input"], row["cache_read"], row["cache_write"], row["output"]),
                         (2, 105, 15, 10, 15))
        self.assertEqual(host["usage_quality"]["context_window_limited_threads"], 1)
        self.assertEqual(host["usage_quality"]["deduplicated_snapshots"], 2)

    def test_codex_context_window_end_empty_prefix_caps_compatible_copy(self):
        self.codex_event_snapshot("a-empty-limit", "root", [self.codex_window_end_event(0)])
        self.codex_event_snapshot("z-long-copy", "root", [self.codex_count_event(self.counters(100))])
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["context_window_limited_threads"], 1)
        self.assertTrue(host["usage_quality"]["partial"])

    def test_codex_context_window_end_conflicting_copy_remains_excluded(self):
        self.codex_event_snapshot("limit", "root", [self.codex_count_event(self.counters(100)),
                                                   self.codex_window_end_event(100)])
        self.codex_event_snapshot("conflict", "root", [self.codex_count_event(self.counters(100, 10))])
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["conflicting_threads"], 1)
        self.assertEqual(host["usage_quality"]["context_window_limited_threads"], 1)
        self.assertTrue(host["usage_quality"]["partial"])

    def test_codex_context_window_end_fork_remains_excluded(self):
        self.codex_event_snapshot("fork-limit", "root", [self.codex_count_event(self.counters(100)),
                                                        self.codex_window_end_event(100)], forked_from_id="other")
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["unverified_fork_threads"], 1)
        self.assertEqual(host["usage_quality"]["context_window_limited_threads"], 1)

    def test_codex_context_window_end_rejects_near_misses(self):
        prefix = self.codex_count_event(self.counters(100, output=10))
        changes = (
            lambda info: info.pop("last_token_usage"),
            lambda info: info.pop("model_context_window"),
            lambda info: info["last_token_usage"].update(total_tokens=199999),
            lambda info: info["total_token_usage"].update(reasoning_output_tokens=1),
            lambda info: info["total_token_usage"].update(input_tokens=1),
            lambda info: info["last_token_usage"].update(input_tokens=False),
            lambda info: info["last_token_usage"].pop("reasoning_output_tokens"),
            lambda info: info.update(last_usage_includes_reasoning=False),
            lambda info: info.update(model_context_window=True),
            lambda info: info["total_token_usage"].update(input_tokens=0.0),
            lambda info: info["total_token_usage"].update(cache_write_input_tokens=1),
            lambda info: info["total_token_usage"].update(total_tokens=200001),
            lambda info: info.update(model_context_window=(1 << 63)),
        )
        for index, change in enumerate(changes):
            with self.subTest(index=index):
                limit = self.codex_window_end_event(110)
                change(limit["payload"]["info"])
                self.codex_event_snapshot("limit", "root", [prefix, limit])
                host = self.codex_host()
                self.assertEqual(host["workflows"], [])
                self.assertEqual(host["usage_quality"]["invalid_snapshots"], 1)
                self.assertEqual(host["usage_quality"].get("context_window_limited_threads", 0), 0)

    def test_codex_context_window_end_does_not_salvage_an_invalid_prefix(self):
        prefix = self.codex_count_event(self.counters(100, output=10))
        reset = self.codex_count_event(self.counters(50, output=5))
        limit = self.codex_window_end_event(110)
        self.codex_event_snapshot("limit", "root", [prefix, reset, limit])
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["invalid_snapshots"], 1)
        self.assertEqual(host["usage_quality"].get("context_window_limited_threads", 0), 0)

    def test_codex_context_window_end_handles_native_older_shape(self):
        limit = self.codex_window_end_event(110)
        info = limit["payload"]["info"]
        for key in ("total_token_usage", "last_token_usage"):
            info[key].pop("cache_write_input_tokens")
        self.codex_event_snapshot("limit", "root", [self.codex_count_event(self.counters(100, output=10)), limit])
        host = self.codex_host()
        (row,) = host["workflows"]
        self.assertEqual((row["requests"], row["input"], row["output"]), (1, 100, 10))
        self.assertEqual(host["usage_quality"]["context_window_limited_threads"], 1)

    def test_codex_deduplicates_same_thread_prefixes_and_sums_distinct_child(self):
        a, b = self.counters(100, 10, output=20), self.counters(200, 20, output=40)
        self.codex_snapshot("z-prefix", "root", [a])
        self.codex_snapshot("a-full", "root", [a, b])
        self.codex_snapshot("duplicate", "root", [a, b])
        self.codex_snapshot("child", "child", [self.counters(50, 5, output=10)])
        host = self.codex_host()
        (row,) = host["workflows"]
        self.assertEqual((row["sessions"], row["requests"], row["input"], row["cache_read"], row["output"]),
                         (1, 3, 225, 25, 50))
        self.assertEqual(host["usage_quality"]["deduplicated_snapshots"], 2)
        self.assertFalse(host["usage_quality"]["partial"])

    def test_codex_cache_write_is_part_of_gross_input(self):
        self.codex_snapshot("one", "root", [self.counters(12000, 4000, 7000, 100)])
        (row,) = self.codex_host()["workflows"]
        self.assertEqual((row["input"], row["cache_read"], row["cache_write"], row["avg_context"]),
                         (1000, 4000, 7000, 12000))

    def test_codex_distinct_threads_with_equal_counters_remain_distinct(self):
        row = self.counters(100, output=20)
        self.codex_snapshot("one", "root", [row])
        self.codex_snapshot("two", "child", [row])
        (total,) = self.codex_host()["workflows"]
        self.assertEqual((total["requests"], total["input"]), (2, 200))

    def test_codex_conflicts_invalid_and_forks_are_flagged_without_false_totals(self):
        self.codex_snapshot("one", "root", [self.counters(100, 5, output=20)])
        self.codex_snapshot("conflict", "root", [self.counters(100, 10, output=20)])
        self.codex_snapshot("bad", "bad", [self.counters(100, 60, 60)])
        self.codex_snapshot("fork", "fork", [self.counters(200)], forked_from_id="root")
        self.codex_snapshot("unknown", None, [self.counters(100)])
        self.codex_snapshot("child", "child", [self.counters(50, output=10)])
        host = self.codex_host()
        (row,) = host["workflows"]
        self.assertEqual((row["requests"], row["input"], row["output"]), (1, 50, 10))
        quality = host["usage_quality"]
        self.assertTrue(quality["partial"])
        for field in ("invalid_snapshots", "unidentified_snapshots", "unverified_fork_threads", "conflicting_threads"):
            self.assertEqual(quality[field], 1, field)

    def test_codex_cross_session_thread_identity_is_ambiguous(self):
        row = self.counters(100, output=20)
        self.codex_snapshot("first", "same", [row], session="a")
        self.codex_snapshot("second", "same", [row], session="b")
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["conflicting_threads"], 1)

    def test_codex_counter_reset_is_not_a_valid_complete_trajectory(self):
        self.codex_snapshot("reset", "root", [self.counters(200, output=40), self.counters(100, output=20)])
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["invalid_snapshots"], 1)

    def test_codex_invalid_sum_or_overflow_is_omitted(self):
        contradictory = self.counters(100, output=20)
        contradictory["total_tokens"] = 100
        self.codex_snapshot("sum", "root", [contradictory])
        self.codex_snapshot("overflow", "other", [self.counters(10 ** 400)])
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["invalid_snapshots"], 2)
        self.assertTrue(host["usage_quality"]["partial"])

    def test_codex_disjoint_uncached_total_cannot_decrease(self):
        self.codex_snapshot("decrease", "root", [self.counters(100, output=10), self.counters(120, 50, output=20)])
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["invalid_snapshots"], 1)

    def test_codex_metadata_only_copy_can_establish_ambiguous_fork(self):
        self.codex_snapshot("metadata", "fork", [], forked_from_id="root")
        self.codex_snapshot("counter", "fork", [self.counters(100)])
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["unverified_fork_threads"], 1)

    def claude_host(self, days=7):
        return usage_report.build_report(days, self.claude, self.codex)["hosts"][0]

    def assert_response_usage(self, host, requests, output, cost, cache_requests=None, cache_cost=None):
        rows = host["workflows"]
        self.assertEqual(sum(row["requests"] for row in rows), requests)
        self.assertEqual(sum(row["output"] for row in rows), output)
        self.assertAlmostEqual(sum(row["est_usd"] for row in rows), cost)
        cache = host["cache"]["main"]
        self.assertEqual(cache["requests"], requests if cache_requests is None else cache_requests)
        self.assertAlmostEqual(cache["est_usd"], cost if cache_cost is None else cache_cost)

    def test_claude_streaming_snapshots_select_one_observed_receipt_independent_of_order(self):
        for outputs in ((1, 1000), (1000, 1), (0, 1000)):
            with self.subTest(outputs=outputs):
                entries = [assistant("m1", "r1", timestamp=at(), output_tokens=n,
                                     input_tokens=100 if n else 0) for n in outputs]
                self.write(self.project / "s.jsonl", entries)
                self.assert_response_usage(self.claude_host(), 1, 1000, 0.0102)

    def test_claude_later_advisor_iterations_included_once_in_both_views(self):
        early = assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1)
        late = with_advisor(assistant("m", "r", timestamp=at(1), input_tokens=100, output_tokens=1000),
                            input_tokens=1000, output_tokens=100, model="claude-opus-5")
        self.write(self.project / "s.jsonl", [early, late, late])
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1000, 0.0162, cache_cost=0.0102)
        advisor = host["cache"]["advisor"]
        self.assertEqual((advisor["calls"], advisor["main"], advisor["input"], advisor["output"]),
                         (1, 1, 1000, 100))
        self.assertAlmostEqual(advisor["est_usd"], 0.006)

    def test_claude_resumed_files_use_shared_receipt_and_distinct_responses(self):
        first = self.write(self.project / "z.jsonl", [
            user("<command-name>/tinker-investigate</command-name>"),
            assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1)])
        os.utime(first, (time.time() - 60,) * 2)
        self.write(self.project / "a.jsonl", [user("<command-name>/tinker-review</command-name>"),
                                             assistant("m", "r", timestamp=at(1), input_tokens=100, output_tokens=1000),
                                             assistant("n", "s", timestamp=at(2), input_tokens=100, output_tokens=1000)])
        host = self.claude_host()
        self.assert_response_usage(host, 2, 2000, 0.0204)
        self.assertEqual({row["workflow"]: row["requests"] for row in host["workflows"]},
                         {"investigate": 1, "review": 1})

    def test_claude_resumed_request_time_is_earliest_observed_across_files(self):
        first = self.write(self.project / "z.jsonl", [
            assistant("m", "r", timestamp=at(days_ago=20), input_tokens=100, output_tokens=1)])
        os.utime(first, (time.time() - 60,) * 2)
        self.write(self.project / "a.jsonl", [
            assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1000)])
        self.assert_response_usage(self.claude_host(), 1, 1000, 0.0102, 0, 0.0)

    def test_claude_incompatible_snapshots_omit_whole_response_not_column_maxima(self):
        early = assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=10)
        variants = [
            assistant("m", "r", timestamp=at(1), input_tokens=50, output_tokens=1000),
            assistant("m", "r", timestamp=at(1), model="claude-opus-5", input_tokens=100, output_tokens=1000),
            assistant("m", "conflicting-rid", timestamp=at(1), input_tokens=100, output_tokens=1000),
        ]
        for later in variants:
            with self.subTest(later=later["requestId"], model=later["message"]["model"]):
                self.write(self.project / "s.jsonl", [early, later])
                host = self.claude_host()
                self.assert_response_usage(host, 0, 0, 0.0)
                self.assertEqual(host["usage_quality"]["ambiguous_responses"], 1)
                self.assertTrue(host["usage_quality"]["partial"])

    def test_claude_later_dominant_receipt_can_reconcile_incomparable_earlier_observations(self):
        entries = [assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1),
                   assistant("m", "r", timestamp=at(1), input_tokens=50, output_tokens=1000),
                   assistant("m", "r", timestamp=at(2), input_tokens=100, output_tokens=1000)]
        self.write(self.project / "s.jsonl", entries)
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1000, 0.0102)
        self.assertFalse(host["usage_quality"]["partial"])

    def test_claude_invalid_snapshot_does_not_inflate_valid_observation(self):
        early = assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1)
        variants = [{"input_tokens": False}, {"input_tokens": -1}, {"output_tokens": float("nan")},
                    {"input_tokens": 1 << 63}, {"cache_read_input_tokens": "7"},
                    {"cache_creation_input_tokens": 5, "cache_creation": {"ephemeral_1h_input_tokens": 6}},
                    {"iterations": [{"type": "advisor_message", "input_tokens": 100}]},
                    {"cache_creation": []}]
        for invalid in variants:
            with self.subTest(invalid=invalid):
                self.write(self.project / "s.jsonl", [early, assistant("m", "r", timestamp=at(1),
                           **({"input_tokens": 100, "output_tokens": 1000} | invalid))])
                host = self.claude_host()
                self.assert_response_usage(host, 1, 1, 0.0002)
                self.assertEqual(host["usage_quality"]["invalid_snapshots"]
                                 + host["usage_quality"]["malformed_records"], 1)
                self.assertTrue(host["usage_quality"]["partial"])
                self.assertIn("Partial observed coverage", usage_report.render({"days": 7,
                              "prices_as_of": usage_report.PRICES_AS_OF, "hosts": [host]}))

    def test_claude_advisor_omission_in_later_large_snapshot_is_ambiguous(self):
        advised = with_advisor(assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1000))
        later = assistant("m", "r", timestamp=at(1), input_tokens=100, output_tokens=2000)
        self.write(self.project / "s.jsonl", [advised, later])
        host = self.claude_host()
        self.assert_response_usage(host, 0, 0, 0.0)
        self.assertEqual(host["cache"]["advisor"]["calls"], 0)
        self.assertEqual(host["usage_quality"]["ambiguous_responses"], 1)

    def test_claude_request_aliases_do_not_merge_distinct_explicit_message_ids(self):
        first = assistant(None, "r", timestamp=at(), input_tokens=100, output_tokens=1)
        second = assistant("m", "r", timestamp=at(1), input_tokens=100, output_tokens=1000)
        third = assistant("n", "r", timestamp=at(2), input_tokens=100, output_tokens=1000)
        path = self.project / "s.jsonl"
        self.write(path, [first, second])
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1000, 0.0102)
        self.assertFalse(host["usage_quality"]["partial"])
        self.write(path, [first, second, third])
        host = self.claude_host()
        self.assert_response_usage(host, 2, 2000, 0.0204)
        self.assertEqual(host["usage_quality"]["unidentified_snapshots"], 1)

    def test_claude_unidentified_and_missing_request_times_diagnosed_without_ids_or_content(self):
        self.write(self.project / "s.jsonl", [
            assistant(None, None, timestamp=at(), input_tokens=100, output_tokens=1000),
            assistant("SECRET-MESSAGE-ID", "SECRET-REQUEST-ID", input_tokens=100, output_tokens=1000,
                      content=[{"type": "text", "text": "PRIVATE-TRANSCRIPT-TEXT"}])])
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1000, 0.0102, 0, 0.0)
        self.assertEqual(host["usage_quality"]["unidentified_snapshots"], 1)
        self.assertEqual(host["usage_quality"]["unverified_request_times"], 1)
        self.assertTrue(host["usage_quality"]["partial"])
        serialized = json.dumps(host)
        for private in ("SECRET-MESSAGE-ID", "SECRET-REQUEST-ID", "PRIVATE-TRANSCRIPT-TEXT"):
            self.assertNotIn(private, serialized)

    def test_claude_cache_expiry_uses_previous_ttl_not_new_write(self):
        for first_ttl, second_ttl, count in ((60, 5, 0), (5, 60, 1), (None, 5, 0)):
            def entry(mid, when, ttl):
                split = ({"ephemeral_1h_input_tokens": 10000} if ttl == 60 else
                         {"ephemeral_5m_input_tokens": 10000} if ttl == 5 else
                         {"ephemeral_1h_input_tokens": 5000, "ephemeral_5m_input_tokens": 5000})
                return assistant(mid, mid, timestamp=at(when), input_tokens=0, output_tokens=10,
                                 cache_creation_input_tokens=10000, cache_creation=split)
            with self.subTest(previous=first_ttl, current=second_ttl):
                self.write(self.project / "s.jsonl", [entry("a", 0, first_ttl), entry("b", 10, second_ttl)])
                self.assertEqual(self.claude_host()["cache"]["main"]["expired_rebuilds"]["count"], count)

    def test_claude_known_cache_split_must_not_regress_or_be_replaced_by_unknown(self):
        first = assistant("m", "r", timestamp=at(), input_tokens=10, output_tokens=1,
                          cache_creation_input_tokens=100, cache_creation={"ephemeral_1h_input_tokens": 100})
        for usage in ({"cache_creation_input_tokens": 200},
                      {"cache_creation_input_tokens": 200, "cache_creation": {
                          "ephemeral_1h_input_tokens": 99, "ephemeral_5m_input_tokens": 101}}):
            with self.subTest(usage=usage):
                self.write(self.project / "s.jsonl", [first, assistant("m", "r", timestamp=at(1),
                           input_tokens=10, output_tokens=1000, **usage)])
                host = self.claude_host()
                self.assert_response_usage(host, 0, 0, 0.0)
                self.assertEqual(host["usage_quality"]["ambiguous_responses"], 1)

    def test_claude_shared_resolution_reads_each_eligible_file_once(self):
        path = self.write(self.project / "s.jsonl", [assistant("m", "r", timestamp=at())])
        from unittest.mock import patch
        with patch.object(usage_report, "read_jsonl", wraps=usage_report.read_jsonl) as read:
            self.claude_host()
        self.assertEqual([call.args[0] for call in read.call_args_list], [path])

    def test_claude_tool_identifiers_across_copied_observations_count_once(self):
        def tool(name):
            return {"type": "tool_use", "name": "Read", "id": name, "input": {}}
        first = self.write(self.project / "z.jsonl", [
            assistant("m", "r", timestamp=at(), output_tokens=1, content=[tool("one")])])
        os.utime(first, (time.time() - 60,) * 2)
        self.write(self.project / "a.jsonl", [
            assistant("m", "r", timestamp=at(1), output_tokens=1000, content=[tool("one"), tool("two")])])
        host = self.claude_host()
        self.assertEqual(host["cache"]["main"]["tool_calls_per_request"], 2.0)
        self.assertEqual(host["cache"]["main"]["tool_call_shares"]["more"], 1.0)

    def test_claude_untimed_naive_or_invalid_dates_are_not_guessed(self):
        for timestamp in ("2026-01-01", "2026-01-01T10:00:00", "not-a-date"):
            with self.subTest(timestamp=timestamp):
                self.write(self.project / "s.jsonl", [
                    assistant("m", "r", timestamp=timestamp, input_tokens=100, output_tokens=1000)])
                host = self.claude_host()
                self.assert_response_usage(host, 1, 1000, 0.0102, 0, 0.0)
                self.assertEqual(host["usage_quality"]["unverified_request_times"], 1)

    def test_claude_expired_cache_without_a_new_write_is_not_a_rebuild(self):
        first = assistant("m", "r", timestamp=at(), cache_creation_input_tokens=10000,
                          cache_creation={"ephemeral_5m_input_tokens": 10000})
        next_request = assistant("n", "s", timestamp=at(10), input_tokens=10000)
        self.write(self.project / "s.jsonl", [first, next_request])
        self.assertEqual(self.claude_host()["cache"]["main"]["expired_rebuilds"]["count"], 0)

    def test_claude_cache_gap_uses_global_latest_observed_end_across_copies(self):
        def written(mid, minute, output):
            return assistant(mid, mid, timestamp=at(minute), input_tokens=100, output_tokens=output,
                             cache_creation_input_tokens=10000,
                             cache_creation={"ephemeral_5m_input_tokens": 10000})
        first = self.write(self.project / "a.jsonl", [written("m", 0, 1), written("n", 10, 100)])
        os.utime(first, (time.time() - 60,) * 2)
        self.write(self.project / "b.jsonl", [written("m", 9, 100)])
        cache = self.claude_host()["cache"]["main"]
        self.assertEqual(cache["requests"], 2)
        self.assertEqual(cache["expired_rebuilds"]["count"], 0)

    def test_claude_any_unverifiable_timestamp_omits_response_only_from_cache_view(self):
        early = assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1)
        for value in (None, "not-a-date", "2026-01-01T10:00:00",
                      (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()):
            with self.subTest(timestamp=value):
                late = assistant("m", "r", timestamp=value, input_tokens=100, output_tokens=1000)
                self.write(self.project / "s.jsonl", [early, late])
                host = self.claude_host()
                self.assert_response_usage(host, 1, 1000, 0.0102, 0, 0.0)
                self.assertEqual(host["usage_quality"]["unverified_request_times"], 1)
                self.assertTrue(host["usage_quality"]["partial"])

    def test_claude_future_only_request_is_not_in_last_days_cache_view(self):
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.write(self.project / "s.jsonl", [assistant("m", "r", timestamp=future,
                                                       input_tokens=100, output_tokens=1000)])
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1000, 0.0102, 0, 0.0)
        self.assertEqual(host["usage_quality"]["unverified_request_times"], 1)

    def test_claude_conflicting_main_helper_attribution_omits_cache_only(self):
        for timestamp in (None, at()):
            with self.subTest(timestamp=timestamp):
                first = self.write(self.project / "a.jsonl", [
                    assistant("m", "r", timestamp=timestamp, input_tokens=100, output_tokens=1)])
                os.utime(first, (time.time() - 60,) * 2)
                copied = assistant("m", "r", timestamp=at(9), input_tokens=100, output_tokens=1000)
                copied["isSidechain"] = True
                self.write(self.project / "b.jsonl", [copied])
                host = self.claude_host()
                self.assert_response_usage(host, 1, 1000, 0.0102, 0, 0.0)
                self.assertEqual(host["cache"]["helpers"]["requests"], 0)
                self.assertEqual(host["usage_quality"]["ambiguous_cache_attribution"], 1)
                self.assertTrue(host["usage_quality"]["partial"])

    def test_claude_conflicting_helper_agent_ids_omit_cache_attribution(self):
        a = assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1)
        b = assistant("m", "r", timestamp=at(1), input_tokens=100, output_tokens=1000)
        a.update(isSidechain=True, agentId="agent-a")
        b.update(isSidechain=True, agentId="agent-b")
        self.write(self.project / "s.jsonl", [a, b])
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1000, 0.0102, 0, 0.0)
        self.assertEqual(host["cache"]["helpers"]["requests"], 0)
        self.assertEqual(host["usage_quality"]["ambiguous_cache_attribution"], 1)

    def test_claude_anonymous_tool_blocks_are_observed_lower_bound_across_snapshots(self):
        # The same anonymous block may acquire an ID in a later snapshot.
        def entry(n, content):
            return assistant("m", "r", timestamp=at(n), output_tokens=n, content=content)
        anon = {"type": "tool_use", "name": "Read", "input": {}}
        named = {**anon, "id": "tool-1"}
        self.write(self.project / "s.jsonl", [entry(1, [anon]), entry(2, [anon]), entry(2, [anon]),
                                            entry(3, [named]), entry(4, [named, anon])])
        host = self.claude_host()
        self.assertEqual(host["cache"]["main"]["tool_calls_per_request"], 2.0)
        self.assertEqual(host["usage_quality"]["unidentified_tool_responses"], 1)
        self.assertTrue(host["usage_quality"]["partial"])

    def test_claude_incomplete_history_does_not_infer_expiry_across_gap(self):
        def written(mid, minute):
            return assistant(mid, mid, timestamp=at(minute), cache_creation_input_tokens=10000,
                             cache_creation={"ephemeral_5m_input_tokens": 10000})
        self.write(self.project / "s.jsonl", [written("m", 0),
                                            assistant("unverified-gap", "r-gap", timestamp="bad-date"),
                                            written("n", 15)])
        host = self.claude_host()
        self.assertEqual(host["cache"]["main"]["requests"], 2)
        self.assertEqual(host["cache"]["main"]["expired_rebuilds"]["count"], 0)
        self.assertEqual(host["cache"]["main"]["first_request_by_folder"], [])
        self.assertTrue(host["usage_quality"]["partial"])

    def test_claude_damaged_known_request_preserves_spend_but_not_history_estimates(self):
        def written(mid, minute):
            return assistant(mid, mid, timestamp=at(minute), cache_creation_input_tokens=10000,
                             cache_creation={"ephemeral_5m_input_tokens": 10000})
        malformed = [{"type": "assistant", "requestId": "r-gap", "timestamp": at(6)}] + [
            {"type": "assistant", "requestId": "r-gap", "timestamp": at(6), "message": value}
            for value in (None, [], ["bad"], False, "bad")]
        malformed += [{"type": "assistant", "requestId": value, "message": None}
                      for value in (0, False, "", ["bad"])]
        for gap in malformed:
            with self.subTest(gap=gap):
                self.write(self.project / "s.jsonl", [written("a", 0), gap, written("b", 15)])
                host = self.claude_host()
                (row,) = host["workflows"]
                self.assertEqual((row["requests"], row["input"], row["cache_write"], row["output"]),
                                 (2, 20, 20000, 10))
                self.assertEqual(host["usage_quality"]["invalid_snapshots"], 1)
                self.assertTrue(host["usage_quality"]["partial"])
                cache = host["cache"]["main"]
                self.assertEqual(cache["requests"], 2)
                self.assertEqual(cache["expired_rebuilds"]["count"], 0)
                self.assertEqual(cache["first_request_by_folder"], [])

    def test_claude_no_request_assistant_placeholder_and_control_types_remain_ignored(self):
        def written(mid, minute):
            return assistant(mid, mid, timestamp=at(minute), cache_creation_input_tokens=10000,
                             cache_creation={"ephemeral_5m_input_tokens": 10000})
        controls = ({"type": "assistant"}, {"type": "assistant", "requestId": None, "message": None},
                    {"type": "future_extension", "requestId": "not-a-request", "message": None},
                    {"type": "system", "payload": None})
        self.write(self.project / "s.jsonl", [written("a", 0), *controls, written("b", 15)])
        host = self.claude_host()
        self.assertFalse(host["usage_quality"]["partial"])
        self.assertEqual(host["cache"]["main"]["requests"], 2)
        self.assertEqual(host["cache"]["main"]["expired_rebuilds"]["count"], 1)

    def test_claude_damaged_request_only_observation_reconciles_local_alias_once(self):
        for timed in (True, False):
            with self.subTest(timed=timed):
                gap = {"type": "assistant", "requestId": "r", "message": ["bad"]}
                if timed:
                    gap["timestamp"] = at()
                first = assistant("m", "r", timestamp=at(1), input_tokens=100, output_tokens=1000)
                later = assistant("m", "r", timestamp=at(2), input_tokens=100, output_tokens=1000)
                self.write(self.project / "s.jsonl", [gap, first, later])
                host = self.claude_host()
                self.assert_response_usage(host, 1, 1000, 0.0102, int(timed), 0.0102 if timed else 0.0)
                self.assertEqual(host["usage_quality"]["invalid_snapshots"], 1)
                self.assertEqual(host["usage_quality"]["unidentified_snapshots"], 0)
                self.assertEqual(host["usage_quality"]["unverified_request_times"], int(not timed))
                self.assertTrue(host["usage_quality"]["partial"])
                self.assertEqual(host["cache"]["main"]["first_request_by_folder"], [])

    def test_claude_damaged_request_only_observation_does_not_merge_independent_files(self):
        first = self.write(self.project / "a.jsonl", [
            {"type": "assistant", "requestId": "shared", "timestamp": at(), "message": None}])
        os.utime(first, (time.time() - 60,) * 2)
        self.write(self.project / "b.jsonl", [
            assistant("m", "shared", timestamp=at(1), input_tokens=100, output_tokens=1000)])
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1000, 0.0102)
        self.assertEqual(host["usage_quality"]["unidentified_snapshots"], 1)
        self.assertEqual(host["usage_quality"]["invalid_snapshots"], 1)
        self.assertTrue(host["usage_quality"]["partial"])

    def test_claude_raw_json_duplicate_keys_nonfinite_invalid_utf8_and_nonobjects_are_omitted(self):
        path = self.write(self.project / "s.jsonl", [
            assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1)])
        late = json.dumps(assistant("m", "r", timestamp=at(1), input_tokens=100, output_tokens=1000))
        duplicate = late.replace('"output_tokens": 1000', '"output_tokens": 5, "output_tokens": 1000000000')
        overflow = late.replace('"output_tokens": 1000', '"output_tokens": 1e9999')
        not_a_number = late.replace('"output_tokens": 1000', '"output_tokens": NaN')
        broken_utf8 = late.replace('"output_tokens": 1000', '"output_tokens": 1000000000').encode().replace(
            b'"claude-sonnet-4"', b'"claude-sonnet-4\xff"')
        with path.open("ab") as handle:
            for row in (duplicate.encode(), overflow.encode(), not_a_number.encode(), broken_utf8, b"[]"):
                handle.write(row + b"\n")
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1, 0.0002)
        self.assertEqual(host["usage_quality"]["malformed_records"], 5)
        self.assertTrue(host["usage_quality"]["partial"])

    def test_codex_malformed_json_never_becomes_valid_cumulative_observation(self):
        path = self.codex_snapshot("bad-json", "root", [self.counters(100)])
        original = path.read_text()
        # The valid initial observation does not establish a complete copied trajectory
        # when this file also contains a malformed counter record.
        counter = original.splitlines()[-1].replace('"output_tokens": 0', '"output_tokens": 1, "output_tokens": 0')
        self.assertIn('"output_tokens": 1, "output_tokens": 0', counter)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(counter + "\n")
        host = self.codex_host()
        self.assertEqual(host["workflows"], [])
        self.assertEqual(host["usage_quality"]["invalid_snapshots"], 1)

    def test_claude_model_change_prevents_cross_model_expiry_inference(self):
        def written(mid, minute, model):
            return assistant(mid, mid, timestamp=at(minute), model=model, cache_creation_input_tokens=10000,
                             cache_creation={"ephemeral_5m_input_tokens": 10000})
        self.write(self.project / "s.jsonl", [
            written("m", 0, "claude-sonnet-4"), written("n", 10, "claude-opus-5")])
        self.assertEqual(self.claude_host()["cache"]["main"]["expired_rebuilds"]["count"], 0)

    def test_claude_nonboolean_sidechain_is_not_coerced_to_helper(self):
        for value in ("false", "true", 1, None):
            with self.subTest(value=value):
                row = assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1000)
                row["isSidechain"] = value
                self.write(self.project / "s.jsonl", [row])
                host = self.claude_host()
                self.assert_response_usage(host, 1, 1000, 0.0102, 0, 0.0)
                self.assertEqual(host["cache"]["helpers"]["requests"], 0)
                self.assertEqual(host["usage_quality"]["ambiguous_cache_attribution"], 1)

    def test_claude_response_metadata_without_usage_still_reveals_unverifiable_time(self):
        first = assistant("m", "r", timestamp=at(), input_tokens=100, output_tokens=1000)
        later = assistant("m", "r", timestamp="bad-date")
        del later["message"]["usage"]
        self.write(self.project / "s.jsonl", [first, later])
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1000, 0.0102, 0, 0.0)
        self.assertEqual(host["usage_quality"]["unverified_request_times"], 1)
        self.assertEqual(host["usage_quality"]["invalid_snapshots"], 1)

    def test_claude_cache_cutoff_uses_frozen_ledger_clock(self):
        from unittest.mock import patch
        now = BASE.timestamp() + 86400
        path = self.write(self.project / "s.jsonl", [assistant("m", "r", timestamp=at())])
        with patch.object(usage_report.time, "time", return_value=now):
            ledger = usage_report.claude_ledger([path], self.claude)
        with patch.object(usage_report.time, "time", return_value=now + 1):
            cache = usage_report.cache_lines(self.claude, 1, ledger)
        self.assertEqual(cache["main"]["requests"], 1)

    def test_claude_standalone_cache_fallback_preserves_helper_directory_classification(self):
        self.write(self.project / "s" / "subagents" / "nested" / "agent.jsonl", [
            assistant("m", "r", timestamp=at())])
        cache = usage_report.cache_lines(self.claude, 7)
        self.assertEqual(cache["main"]["requests"], 0)
        self.assertEqual(cache["helpers"]["requests"], 1)
        self.assertEqual(cache, self.claude_host()["cache"])

    def test_claude_nested_helpers_use_outer_session_and_parent_workflow(self):
        for i, relative in enumerate(("s/subagents/nested/agent.jsonl", "s/subagents/nested/subagents/worker.jsonl",
                                      "s.jsonl", "s/subagents/direct.jsonl")):
            content = [{"type": "tool_use", "id": "skill-" + str(i), "name": "Skill",
                        "input": {"skill": "tinker:" + ("implement" if i == 2 else "review")}}]
            self.write(self.project / relative, [assistant("m" + str(i), "r" + str(i), timestamp=at(), content=content)])
        host = self.claude_host()
        self.assertEqual({row["workflow"]: (row["sessions"], row["requests"]) for row in host["workflows"]},
                         {"implement": (1, 4)})
        self.assertEqual(host["cache"]["main"]["requests"], 1)
        self.assertEqual(host["cache"]["helpers"]["requests"], 3)
        self.assertFalse(host["usage_quality"]["partial"])

    def test_claude_orphan_workers_group_by_outer_session_without_reading_old_parent(self):
        from unittest import mock
        old = self.write(self.project / "s.jsonl", [assistant("old", "old", content=skill_call("tinker:implement"))])
        past = time.time() - 30 * 86400
        os.utime(old, (past, past))
        for i, path in enumerate((self.project / "s/subagents/nested/a.jsonl",
                                  self.project / "s/subagents/direct.jsonl",
                                  self.claude / "other-project/s/subagents/nested/b.jsonl")):
            self.write(path, [assistant("m" + str(i), "r" + str(i), timestamp=at())])
        with mock.patch.object(usage_report, "read_jsonl", wraps=usage_report.read_jsonl) as read:
            host = self.claude_host()
        self.assertNotIn(old, [call.args[0] for call in read.call_args_list])
        self.assertEqual({row["workflow"]: (row["sessions"], row["requests"]) for row in host["workflows"]},
                         {"other": (2, 3)})
        self.assertEqual(host["cache"]["main"]["requests"], 0)
        self.assertEqual(host["cache"]["helpers"]["requests"], 3)
        self.assertFalse(host["usage_quality"]["partial"])

    def test_claude_nested_orphan_uses_outer_root_not_inner_worker_sibling(self):
        skill = [{"type": "tool_use", "id": "skill-a", "name": "Skill", "input": {"skill": "tinker:review"}}]
        self.write(self.project / "s/subagents/agentA.jsonl", [assistant("a", "ra", timestamp=at(), content=skill)])
        self.write(self.project / "s/subagents/agentA/subagents/agentB.jsonl", [assistant("b", "rb", timestamp=at())])
        host = self.claude_host()
        self.assertEqual({row["workflow"]: (row["sessions"], row["requests"]) for row in host["workflows"]},
                         {"review": (1, 2)})
        self.assertEqual(host["cache"]["main"]["requests"], 0)
        self.assertEqual(host["cache"]["helpers"]["requests"], 2)
        self.assertFalse(host["usage_quality"]["partial"])

    def test_claude_selected_project_root_groups_first_requests_by_project(self):
        for name, tokens in (("chat-one", 1000), ("chat-two", 2000)):
            self.write(self.project / (name + ".jsonl"), [
                assistant(name, name, timestamp=at(), input_tokens=tokens)])
        expected = [{"folder": self.project.name, "chats": 2, "median": 1500, "p25": 1000, "max": 2000}]
        for root in (self.claude, self.project):
            with self.subTest(root=root):
                main = usage_report.build_report(7, root, self.codex)["hosts"][0]["cache"]["main"]
                self.assertEqual(main["first_request_by_folder"], expected)
                self.assertEqual(main["requests"], 2)

    def test_claude_explicit_dot_project_root_uses_one_folder_label(self):
        root = Path(".")
        paths = [root / "chat-one.jsonl", root / "chat-two.jsonl"]
        entries = {path: [assistant(path.stem, path.stem, timestamp=at())] for path in paths}
        with mock.patch.object(usage_report, "read_jsonl", side_effect=lambda path, invalid=None: iter(entries[path])), \
                mock.patch.object(usage_report, "mtime", return_value=0):
            ledger = usage_report.claude_ledger(paths, root)
            main = usage_report.cache_lines(root, 7, ledger)["main"]
        self.assertEqual(main["first_request_by_folder"],
                         [{"folder": ".", "chats": 2, "median": 10, "p25": 10, "max": 10}])

    def test_claude_project_specific_root_supports_direct_nested_and_reserved_workers(self):
        for i, relative in enumerate(("s.jsonl", "s/subagents/direct.jsonl",
                                      "s/subagents/nested/subagents/worker.jsonl", "s/subagents/subagents/worker.jsonl")):
            content = [{"type": "tool_use", "id": "skill-root", "name": "Skill",
                        "input": {"skill": "tinker:implement"}}] if i == 0 else None
            self.write(self.project / relative, [assistant("m" + str(i), "r" + str(i), timestamp=at(), content=content)])
        host = usage_report.build_report(7, self.project, self.codex)["hosts"][0]
        self.assertEqual({row["workflow"]: (row["sessions"], row["requests"]) for row in host["workflows"]},
                         {"implement": (1, 4)})
        self.assertEqual(host["cache"]["main"]["requests"], 1)
        self.assertEqual(host["cache"]["helpers"]["requests"], 3)
        self.assertEqual(host["usage_quality"]["ambiguous_helper_parent_paths"], 0)
        self.assertFalse(host["usage_quality"]["partial"])

    def test_claude_reserved_project_and_session_names_do_not_change_scope(self):
        shape = [{"type": "tool_use", "id": "skill-p", "name": "Skill", "input": {"skill": "tinker:shape"}}]
        implement = [{"type": "tool_use", "id": "skill-s", "name": "Skill",
                      "input": {"skill": "tinker:implement"}}]
        self.write(self.claude / "subagents/s.jsonl", [assistant("p", "rp", content=shape, timestamp=at())])
        self.write(self.project / "subagents.jsonl", [assistant("s", "rs", content=implement, timestamp=at())])
        self.write(self.project / "subagents/subagents/nested/worker.jsonl", [assistant("w", "rw", timestamp=at())])
        host = self.claude_host()
        self.assertEqual({row["workflow"]: (row["sessions"], row["requests"]) for row in host["workflows"]},
                         {"shape": (1, 1), "implement": (1, 2)})
        self.assertEqual(host["cache"]["main"]["requests"], 2)
        self.assertEqual(host["cache"]["helpers"]["requests"], 1)
        self.assertFalse(host["usage_quality"]["partial"])

    def test_claude_ambiguous_reserved_helper_not_assigned_to_guessed_parent(self):
        for i, (relative, workflow) in enumerate((("proj.jsonl", "shape"), ("proj/subagents.jsonl", "implement"),
                                                   ("proj/subagents/subagents/worker.jsonl", "review"))):
            content = [{"type": "tool_use", "id": "skill-" + str(i), "name": "Skill",
                        "input": {"skill": "tinker:" + workflow}}]
            self.write(self.claude / relative, [assistant("m" + str(i), "r" + str(i), timestamp=at(), content=content)])
        for expected, main_requests in (({"shape": (1, 1), "implement": (1, 1), "review": (1, 1)}, 2),
                                        ({"review": (1, 1)}, 0)):
            report = usage_report.build_report(7, self.claude, self.codex)
            host = report["hosts"][0]
            self.assertEqual({row["workflow"]: (row["sessions"], row["requests"]) for row in host["workflows"]}, expected)
            self.assertEqual(host["cache"]["main"]["requests"], main_requests)
            self.assertEqual(host["cache"]["helpers"]["requests"], 1)
            self.assertEqual(host["usage_quality"]["ambiguous_helper_parent_paths"], 1)
            self.assertTrue(host["usage_quality"]["partial"])
            self.assertIn("observed usage is not assigned to a guessed parent session.", usage_report.render(report))
            if main_requests:
                (self.claude / "proj.jsonl").unlink()
                (self.project / "subagents.jsonl").unlink()

    def test_claude_helper_only_cache_render_does_not_claim_no_requests(self):
        self.write(self.project / "s" / "subagents" / "agent.jsonl", [
            with_advisor(assistant("m", "r", timestamp=at()))])
        cache = self.claude_host()["cache"]
        for detail in (False, True):
            rendered = "\n".join(usage_report.render_cache(cache, detail))
            self.assertNotIn("no requests in the window", rendered)
            self.assertIn("1 helper requests", rendered)
            self.assertIn("advisor: 1 calls", rendered)

    def test_claude_request_only_local_observations_can_reconcile(self):
        self.write(self.project / "s.jsonl", [
            assistant(None, "r", timestamp=at(), input_tokens=100, output_tokens=1),
            assistant(None, "r", timestamp=at(1), input_tokens=100, output_tokens=1000)])
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1000, 0.0102)
        self.assertFalse(host["usage_quality"]["partial"])

    def test_claude_request_only_id_across_independent_files_is_ambiguous(self):
        first = self.write(self.project / "a.jsonl", [
            assistant(None, "shared", timestamp=at(), input_tokens=100, output_tokens=1)])
        os.utime(first, (time.time() - 60,) * 2)
        self.write(self.project / "b.jsonl", [
            assistant(None, "shared", timestamp=at(1), input_tokens=100, output_tokens=1000)])
        host = self.claude_host()
        self.assert_response_usage(host, 0, 0, 0.0)
        self.assertEqual(host["usage_quality"]["ambiguous_responses"], 1)
        self.assertTrue(host["usage_quality"]["partial"])

    def test_claude_request_only_alias_across_independent_file_is_not_proven(self):
        first = self.write(self.project / "a.jsonl", [
            assistant(None, "shared", timestamp=at(), input_tokens=100, output_tokens=1000)])
        os.utime(first, (time.time() - 60,) * 2)
        self.write(self.project / "b.jsonl", [
            assistant("m", "shared", timestamp=at(1), input_tokens=100, output_tokens=1)])
        host = self.claude_host()
        self.assert_response_usage(host, 1, 1, 0.0002)
        self.assertEqual(host["usage_quality"]["unidentified_snapshots"], 1)
        self.assertTrue(host["usage_quality"]["partial"])

    def make_scope_link(self, path, destination):
        try:
            path.symlink_to(destination, target_is_directory=destination.is_dir())
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symlink unavailable on this test host: {error}")

    def test_linked_descendants_are_not_read_and_do_not_change_attribution(self):
        local_claude = self.write(self.project / "parent.jsonl",
                                  [assistant("local", "local", timestamp=at(), input_tokens=31)])
        local_codex = self.codex_snapshot("ordinary", "ordinary", [self.counters(47)], session="ordinary")
        outside = Path(self.tmp.name) / "outside-selected-roots"
        external_claude = self.write(outside / "foreign.jsonl",
                                     [assistant("external", "external", timestamp=at(), input_tokens=700)])
        external_codex = self.write(outside / "rollout-foreign.jsonl", [
            {"type": "session_meta", "payload": {"id": "external", "session_id": "external"}},
            self.codex_count_event(self.counters(900)),
        ])
        helper = self.project / "parent" / "subagents"
        helper.mkdir(parents=True)
        self.make_scope_link(helper / "agent-linked.jsonl", external_claude)
        self.make_scope_link(self.claude / "linked-project", outside)
        self.make_scope_link(self.codex / "rollout-linked.jsonl", external_codex)
        self.make_scope_link(self.codex / "linked-date", outside)
        with mock.patch.object(usage_report, "read_jsonl", wraps=usage_report.read_jsonl) as read:
            report = usage_report.build_report(7, self.claude, self.codex)
        self.assertCountEqual([call.args[0] for call in read.call_args_list], [local_claude, local_codex])
        claude, codex = report["hosts"][:2]
        self.assertEqual((claude["workflows"][0]["input"], codex["workflows"][0]["input"]), (31, 47))
        self.assertEqual(claude["cache"]["helpers"]["requests"], 0)
        for host in (claude, codex):
            self.assertEqual(host["usage_quality"]["skipped_redirected_entries"], 2)
            self.assertFalse(host["usage_quality"]["partial"])
        text = usage_report.render(report)
        self.assertEqual(text.count("Skipped 2 linked/reparse descendant entries without following them."), 2)
        self.assertNotIn(str(outside), text)
        self.assertNotIn(str(outside), json.dumps(report))

    def test_reparse_directory_and_leaf_are_skipped_before_descent_or_read(self):
        local_claude = self.write(self.project / "ordinary.jsonl",
                                  [assistant("local", "local", timestamp=at(), input_tokens=31)])
        local_codex = self.codex_snapshot("ordinary", "ordinary", [self.counters(47)], session="ordinary")
        blocked_project = self.claude / "redirected-project"
        blocked_date = self.codex / "redirected-date"
        blocked_claude_leaf = self.write(self.project / "redirected.jsonl",
                                         [assistant("ignored", "ignored", timestamp=at(), input_tokens=700)])
        blocked_codex_leaf = self.write(self.codex / "rollout-redirected.jsonl", [
            {"type": "session_meta", "payload": {"id": "ignored", "session_id": "ignored"}},
            self.codex_count_event(self.counters(900)),
        ])
        self.write(blocked_project / "hidden.jsonl", [assistant("hidden", "hidden", timestamp=at(), input_tokens=800)])
        self.write(blocked_date / "rollout-hidden.jsonl", [
            {"type": "session_meta", "payload": {"id": "hidden", "session_id": "hidden"}},
            self.codex_count_event(self.counters(1100)),
        ])
        blocked = {blocked_project, blocked_date, blocked_claude_leaf, blocked_codex_leaf}
        lstat, iterdir = Path.lstat, Path.iterdir

        def inspect_path(path):
            result = lstat(path)
            if path in blocked:
                return mock.Mock(st_mode=result.st_mode, st_mtime=result.st_mtime, st_file_attributes=0x400)
            return result

        def children(path):
            self.assertNotIn(path, blocked)
            return iterdir(path)

        with mock.patch.object(Path, "lstat", new=inspect_path), \
                mock.patch.object(Path, "iterdir", new=children), \
                mock.patch.object(usage_report, "read_jsonl", wraps=usage_report.read_jsonl) as read:
            report = usage_report.build_report(7, self.claude, self.codex)
        self.assertCountEqual([call.args[0] for call in read.call_args_list], [local_claude, local_codex])
        for host, expected in zip(report["hosts"][:2], (31, 47)):
            self.assertEqual(host["workflows"][0]["input"], expected)
            self.assertEqual(host["usage_quality"]["skipped_redirected_entries"], 2)
            self.assertFalse(host["usage_quality"]["partial"])

    def test_deliberately_selected_root_aliases_remain_supported(self):
        self.write(self.project / "ordinary.jsonl", [assistant("local", "local", timestamp=at(), input_tokens=31)])
        self.codex_snapshot("ordinary", "ordinary", [self.counters(47)], session="ordinary")
        claude_alias, codex_alias = Path(self.tmp.name) / "claude-alias", Path(self.tmp.name) / "codex-alias"
        self.make_scope_link(claude_alias, self.claude)
        self.make_scope_link(codex_alias, self.codex)
        report = usage_report.build_report(7, claude_alias, codex_alias)
        for host, expected in zip(report["hosts"][:2], (31, 47)):
            self.assertEqual(host["workflows"][0]["input"], expected)
            self.assertNotIn("skipped_redirected_entries", host["usage_quality"])

    def test_discovery_preserves_platform_matching_and_file_cutoff(self):
        now = time.time()
        files = [self.write(self.project / filename, []) for filename in
                 ("ordinary.jsonl", "upper.JSONL", "rollout-ordinary.jsonl", "Rollout-upper.JSONL", "other.txt")]
        old = self.write(self.project / "rollout-old.jsonl", [])
        for path in files:
            os.utime(path, (now - 60, now - 60))
        os.utime(old, (now - 8 * 86400, now - 8 * 86400))
        for pattern in ("*.jsonl", "rollout-*.jsonl"):
            with self.subTest(pattern=pattern), mock.patch.object(usage_report.time, "time", return_value=now):
                expected = sorted(path for path in self.claude.rglob(pattern)
                                  if path.is_file() and path.stat().st_mtime >= now - 7 * 86400)
                self.assertEqual(usage_report.recent(self.claude, pattern, 7), expected)

    def test_discovery_errors_report_partial_coverage_and_keep_observed_usage(self):
        self.write(self.project / "ordinary.jsonl", [assistant("local", "local", timestamp=at(), input_tokens=31)])
        self.codex_snapshot("ordinary", "ordinary", [self.counters(47)], session="ordinary")
        blocked = self.claude / "fixture-blocked-directory"
        blocked.mkdir()
        vanished = self.write(self.codex / "rollout-fixture-vanished.jsonl", [])
        iterdir, lstat = Path.iterdir, Path.lstat

        def children(path):
            if path == blocked:
                raise PermissionError("fixture-blocked-directory")
            return iterdir(path)

        def inspect_path(path):
            if path == vanished:
                raise FileNotFoundError("rollout-fixture-vanished.jsonl")
            return lstat(path)

        with mock.patch.object(Path, "iterdir", new=children), mock.patch.object(Path, "lstat", new=inspect_path):
            report = usage_report.build_report(7, self.claude, self.codex)

        for host, tokens in zip(report["hosts"][:2], (31, 47)):
            self.assertEqual(host["workflows"][0]["input"], tokens)
            self.assertTrue(host["usage_quality"]["partial"])
            self.assertEqual(host["usage_quality"]["discovery_errors"], 1)
        rendered = usage_report.render(report)
        self.assertEqual(rendered.count("Could not inspect 1 transcript location(s)"), 2)
        for label in (blocked.name, vanished.name):
            self.assertNotIn(label, rendered)
            self.assertNotIn(label, json.dumps(report))

    def test_inaccessible_roots_are_not_reported_as_empty_windows(self):
        stat = Path.stat

        def inspect_path(path, *args, **kwargs):
            if path in (self.claude, self.codex):
                raise PermissionError("fixture-inaccessible-root")
            return stat(path, *args, **kwargs)

        args = ["--claude-dir", str(self.claude), "--codex-dir", str(self.codex)]
        with mock.patch.object(Path, "stat", new=inspect_path):
            with contextlib.redirect_stdout(io.StringIO()) as json_output:
                self.assertEqual(usage_report.main(["--json", *args]), 0)
            with contextlib.redirect_stdout(io.StringIO()) as text_output:
                self.assertEqual(usage_report.main(args), 0)

        report = json.loads(json_output.getvalue())
        for host in report["hosts"][:2]:
            self.assertEqual(host["workflows"], [])
            self.assertTrue(host["usage_quality"]["partial"])
            self.assertEqual(host["usage_quality"]["discovery_errors"], 1)
        self.assertIsNone(report["hosts"][0]["cache"])
        rendered = text_output.getvalue()
        self.assertEqual(rendered.count("no sessions observed in accessible transcripts"), 2)
        self.assertNotIn("no sessions in the window", rendered)
        self.assertNotIn("fixture-inaccessible-root", rendered)

    def test_absent_or_non_directory_roots_still_report_no_sessions(self):
        leaf = self.write(self.project / "ordinary.jsonl", [])
        report = usage_report.build_report(7, self.claude / "fixture-missing-root", leaf)
        for host in report["hosts"][:2]:
            self.assertEqual(host["workflows"], [])
            self.assertFalse(host["usage_quality"]["partial"])
            self.assertNotIn("discovery_errors", host["usage_quality"])
        self.assertIsNone(report["hosts"][0]["cache"])
        self.assertEqual(usage_report.render(report).count("no sessions in the window"), 2)

    def test_partial_empty_cache_describes_observed_usage(self):
        blocked = self.project / "fixture-blocked-directory"
        blocked.mkdir()
        iterdir = Path.iterdir

        def children(path):
            if path == blocked:
                raise PermissionError("fixture-blocked-directory")
            return iterdir(path)

        with mock.patch.object(Path, "iterdir", new=children):
            report = usage_report.build_report(7, self.claude, self.codex)
        rendered = usage_report.render(report)
        self.assertIn("no requests observed in accessible transcripts", rendered)
        self.assertNotIn("no requests in the window", rendered)

    def test_interrupted_listing_retains_entries_already_seen(self):
        seen = self.write(self.project / "ordinary.jsonl", [
            assistant("local", "local", timestamp=at(), input_tokens=31)])
        iterdir = Path.iterdir

        def children(path):
            if path == self.project:
                yield seen
                raise OSError("fixture-interrupted-listing")
            yield from iterdir(path)

        with mock.patch.object(Path, "iterdir", new=children):
            report = usage_report.build_report(7, self.claude, self.codex)
        host = report["hosts"][0]
        self.assertEqual(host["workflows"][0]["input"], 31)
        self.assertTrue(host["usage_quality"]["partial"])
        self.assertEqual(host["usage_quality"]["discovery_errors"], 1)

    def test_empty_explicit_host_directory_is_rejected_before_report(self):
        for flag in ("--claude-dir", "--codex-dir"):
            for options in ((flag, ""), (flag + "=",)):
                with self.subTest(options=options), mock.patch.object(usage_report, "build_report") as report, \
                        contextlib.redirect_stderr(io.StringIO()) as error:
                    with self.assertRaises(SystemExit) as exc:
                        usage_report.main(list(options))
                    self.assertEqual(exc.exception.code, 2)
                    self.assertIn("non-empty directory path", error.getvalue())
                    report.assert_not_called()

    def test_directory_options_preserve_default_dot_whitespace_and_missing_paths(self):
        home = Path(self.tmp.name)
        with mock.patch.object(Path, "home", return_value=home), \
                mock.patch.object(usage_report, "build_report", return_value={}) as report, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(usage_report.main(["--json"]), 0)
            report.assert_called_once_with(7, str(home / ".claude" / "projects"), str(home / ".codex" / "sessions"))
            report.reset_mock()
            self.assertEqual(usage_report.main(["--json", "--claude-dir", ".", "--codex-dir", " "]), 0)
            report.assert_called_once_with(7, ".", " ")
            report.reset_mock()
            missing = str(home / "missing")
            self.assertEqual(usage_report.main(["--json", "--claude-dir", missing, "--codex-dir", missing]), 0)
            report.assert_called_once_with(7, missing, missing)

    def test_text_cache_shares_use_unrounded_costs_without_changing_json(self):
        path = self.project / "tiny.jsonl"
        for read, expected in ((6000, "read 50%, write 0%, output 50%"),
                               (4000, "read 40%, write 0%, output 60%")):
            with self.subTest(read=read):
                self.write(path, [assistant("tiny", "tiny", model="claude-haiku-4", timestamp=at(),
                                            input_tokens=0, cache_read_input_tokens=read, output_tokens=120)])
                plain = usage_report.build_report(7, self.claude, self.codex)
                main = plain["hosts"][0]["cache"]["main"]
                self.assertEqual(main["est_usd"], 0.0001)
                self.assertEqual(main["usd_split"]["output"], 0.0001)
                self.assertEqual(main["usd_split"]["read"], 0.0001 if read == 6000 else 0.0)
                # Assert the existing CLI first: the original implementation misreports these shares.
                args = ["--claude-dir", str(self.claude), "--codex-dir", str(self.codex)]
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(usage_report.main(args), 0)
                self.assertIn("cost: " + expected, out.getvalue())
                display_costs = {}
                display = usage_report.build_report(7, self.claude, self.codex, display_costs=display_costs)
                self.assertEqual(display, plain)
                self.assertIn("cost: " + expected, usage_report.render(display, display_costs=display_costs))
                self.assertIn("cost (from rounded totals)", usage_report.render(plain))
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(usage_report.main(["--json", *args]), 0)
                self.assertEqual(json.loads(out.getvalue()), plain)

    def test_text_cache_with_only_unpriced_cost_does_not_claim_percentages(self):
        self.write(self.project / "unpriced.jsonl", [
            assistant("unknown", "unknown", model="fixture-unpriced", timestamp=at())])
        report = usage_report.build_report(7, self.claude, self.codex)
        self.assertEqual(report["hosts"][0]["cache"]["main"]["est_usd"], 0)
        self.assertIn("cost split unavailable (no priced cost)", usage_report.render(report))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(usage_report.main(["--claude-dir", str(self.claude),
                                                "--codex-dir", str(self.codex)]), 0)
        self.assertIn("cost split unavailable (no priced cost)", out.getvalue())

    def test_json_output_shape(self):
        self.write(self.project / "s1.jsonl", [assistant("m1", "r1")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = usage_report.main(["--json", "--claude-dir", str(self.claude), "--codex-dir", str(self.codex), "--days", "3"])
        data = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual((data["days"], data["prices_as_of"]), (3, usage_report.PRICES_AS_OF))
        self.assertEqual([host["host"] for host in data["hosts"]], ["claude", "codex", "antigravity"])
        self.assertFalse(data["hosts"][2]["supported"])
        row = data["hosts"][0]["workflows"][0]
        for key in ("workflow", "sessions", "requests", "avg_context", "output", "est_usd", "usd_per_session"):
            self.assertIn(key, row)

    def test_table_output_never_prints_message_content_and_notes_antigravity(self):
        self.write(self.project / "s1.jsonl", [assistant("m1", "r1", content=[{"type": "text", "text": "SECRET-TEXT"}])])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            usage_report.main(["--claude-dir", str(self.claude), "--codex-dir", str(self.codex)])
        self.assertNotIn("SECRET-TEXT", out.getvalue())
        self.assertIn("antigravity: not supported", out.getvalue())
        self.assertIn("| other | 1 | 1 |", out.getvalue())


if __name__ == "__main__":
    unittest.main()
