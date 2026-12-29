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
