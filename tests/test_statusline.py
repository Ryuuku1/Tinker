"""In-memory checks for the optional Antigravity CLI status line; no host is launched."""
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import tinker_statusline  # noqa: E402


class StatusLineTests(unittest.TestCase):
    def output(self, raw):
        stdout = io.StringIO()
        self.assertEqual(tinker_statusline.main(io.BytesIO(raw), stdout), 0)
        return stdout.getvalue()

    def test_documented_states(self):
        for state, expected in {
            "idle": "Tinker: Workshop idle",
            "working": "Tinker: Workshop active",
            "tool_use": "Tinker: Tools active",
            "reviewing": "Tinker: Host reviewing",
            "authenticating": "Tinker: Authenticating",
            "initializing": "Tinker: Opening workshop",
            "error": "Tinker: Error - check host",
        }.items():
            for pending in (None, False, True):
                with self.subTest(state=state, pending=pending):
                    payload = {"agent_state": state}
                    if pending is not None:
                        payload["tool_confirmation_pending"] = pending
                    label = ("Tinker: Awaiting tool confirmation" if pending and state != "error" else expected)
                    self.assertEqual(self.output(json.dumps(payload).encode()), label + "\n")

    def test_unused_metadata_is_not_echoed_or_interpreted(self):
        marker = "SYNTHETIC_IGNORED_FIELD\n\x1b[31m"
        payload = {"agent_state": "working", "email": marker, "transcript_path": marker,
                   "conversation_title": marker, "workspace": {"project_dir": marker}, "model": {"id": marker},
                   "anything_else": {"agent_state": "error", "tool_confirmation_pending": True, "value": marker}}
        output = self.output(json.dumps(payload).encode())
        self.assertEqual(output, "Tinker: Workshop active\n")
        self.assertTrue(output.isascii())
        self.assertEqual(output.count("\n"), 1)

    def test_invalid_or_unknown_snapshot_is_silent(self):
        examples = (b"", b"{", b'{"agent_state":"idle"} true', b"[]", b"null", b"{}",
                    b'{"agent_state":"future_state"}', b'{"agent_state":"IDLE"}',
                    b'{"agent_state":[]}', b'{"agent_state":true}', b'{"agent_state":"idle\\nextra"}',
                    b'{"agent_state":"working","tool_confirmation_pending":"true"}',
                    b'{"agent_state":"working","tool_confirmation_pending":1}',
                    b'{"agent_state":"working","tool_confirmation_pending":null}',
                    b'{"agent_state":"idle","agent_state":"error"}',
                    b'{"agent_state":"idle","agent_\\u0073tate":"error"}',
                    b'{"agent_state":"working","unused":{"x":1,"x":2}}',
                    b'{"agent_state":"idle","other":NaN}',
                    b'{"agent_state":"idle","other":"\xff"}',
                    b'{"agent_state":"idle","other":' + b"[" * 2048 + b"]" * 2047 + b"}")
        for raw in examples:
            with self.subTest(raw_prefix=raw[:64]):
                self.assertEqual(self.output(raw), "")
        # The JSON parser's depth limit varies by Python version. A parser
        # recursion failure still falls back to the host's built-in status.
        with mock.patch.object(tinker_statusline.json, "loads", side_effect=RecursionError):
            self.assertEqual(self.output(b'{"agent_state":"idle"}'), "")

    def test_bounded_input_and_io_failure(self):
        maximum = tinker_statusline.MAX_INPUT_BYTES
        self.assertEqual(maximum, 64 * 1024)
        snapshot = b'{"agent_state":"idle"}'
        exact = snapshot.ljust(maximum)
        self.assertEqual(self.output(exact), "Tinker: Workshop idle\n")
        for raw in (exact + b" ", snapshot + b" " * (maximum * 2)):
            with self.subTest(size=len(raw)):
                stream = mock.Mock(wraps=io.BytesIO(raw))
                stdout = io.StringIO()
                self.assertEqual(tinker_statusline.main(stream, stdout), 0)
                stream.read.assert_called_once_with(maximum + 1)
                self.assertEqual(stdout.getvalue(), "")
        stdin = mock.Mock()
        stdin.read.side_effect = OSError("synthetic read failure")
        stdout = io.StringIO()
        self.assertEqual(tinker_statusline.main(stdin, stdout), 0)
        self.assertEqual(stdout.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
