"""Optional Antigravity CLI statusLine renderer; not a lifecycle hook.

Consume one bounded JSON payload and print a fixed host-state label, never
the session metadata itself. No polling, persistence, or provider calls.
"""
import json
import sys

MAX_INPUT_BYTES = 64 * 1024
STATE_LABELS = {
    "idle": "Tinker: Workshop idle",
    "working": "Tinker: Workshop active",
    "tool_use": "Tinker: Tools active",
    "reviewing": "Tinker: Host reviewing",
    "authenticating": "Tinker: Authenticating",
    "initializing": "Tinker: Opening workshop",
    "error": "Tinker: Error - check host",
}
CONFIRMATION_LABEL = "Tinker: Awaiting tool confirmation"


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def reject_constant(_value):
    raise ValueError("Invalid JSON constant")


def render_status(payload):
    if not isinstance(payload, dict):
        return ""
    state = payload.get("agent_state")
    pending = payload.get("tool_confirmation_pending", False)
    if type(state) is not str or state not in STATE_LABELS or type(pending) is not bool:
        return ""
    if state == "error":
        return STATE_LABELS[state]
    return CONFIRMATION_LABEL if pending else STATE_LABELS[state]


def main(stdin=None, stdout=None):
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        raw = stdin.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            return 0
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)
        message = render_status(payload)
        if message:
            stdout.write(message + "\n")
    except (OSError, ValueError, RecursionError):
        # A missing/invalid snapshot must not replace the host's own status.
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
