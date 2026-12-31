# Tinker appearance

A restrained workshop voice, with the host's own progress indicators. Labels are
presentation, not evidence that a tool, review or gate succeeded. There is no
game artwork, extra model call, progress estimate or background animation process.

## Host support

| Surface | Presentation |
| --- | --- |
| Claude Code CLI | Tinker's generated hooks include native status messages; optional rotating spinner words below. |
| Local Codex | Native status messages for Tinker's existing hooks; the host controls its animation. |
| Antigravity CLI | Native running-light animation; optional workshop status line below. |
| Graphical and remote clients | Host-native indicators where supported; no custom Tinker animation promised. |

The Claude Code and Codex messages are fixed `statusMessage` metadata in the
generated plugin hooks. They describe the hook currently running, not the
whole turn. Commands, arguments, matchers, timeouts and decisions do not change.
The Antigravity hook declarations are unchanged. No animation text is sent
through any hook's machine output.

The normal, user-run Tinker installation or refresh renders the new hook
metadata. Codex may need renewed hook review after the definition changes:
inspect `/hooks` and review the exact declarations before trusting them. Until
the hooks are trusted, do not assume they are running. Do not bypass hook
trust. For details see the [Claude hook reference](https://code.claude.com/docs/en/hooks)
and [Codex hook reference](https://developers.openai.com/codex/hooks).
Cloud orchestration does not run local plugin command hooks. Actual rendering
in a supported client is dependent on its installed version and interface.

## Claude Code: optional spinner words

If you want the workshop voice during the whole busy turn, merge this setting
into your own Claude Code settings (normally `~/.claude/settings.json`).
It adds words to the host's rotation; it does not report real task phases.

```json
{
  "spinnerVerbs": {
    "mode": "append",
    "verbs": ["Tinkering", "Calibrating", "Tuning", "Refining", "Assembling"]
  }
}
```

Preserve unrelated settings and any existing spinner choices; if
`spinnerVerbs` is already configured, merge the words into its existing list
with your chosen mode instead of replacing the setting. Use the host's
existing display and reduced-motion preferences. Restore the previous value
or remove only the added words to undo this option. Tinker does not write
or own this preference. See [Claude spinner settings](https://code.claude.com/docs/en/settings-reference#spinnerverbs).

## Codex: native animation

The local CLI has its own `tui.animations` setting. Leave reduced-motion
preferences untouched; Tinker does not change this setting or replace the
spinner with arbitrary terminal output. The [custom MCP footer](https://github.com/openai/codex/blob/main/codex-rs/skills/src/assets/samples/create-statusline/SKILL.md)
in recent CLIs is a separate, user-selected status line provider, not a
whole-turn command spinner. Tinker does not install or activate an MCP
server for appearance. See [Codex configuration](https://developers.openai.com/codex/config-reference).

## Antigravity CLI: optional status line

Use this only if you want an additional workshop label below Antigravity's own
status line. Review [the renderer](../scripts/tinker_statusline.py), keep it in
a trusted Tinker checkout and choose the correct absolute Python 3.11+ and script
paths. The host executes the command through a shell. The examples below use
literal paths without whitespace or shell-special characters, not paths to
copy unchanged. For paths requiring shell quoting, configure them according
to the actual host's shell before enabling, or leave this feature off.

Merge the following into your own `~/.gemini/antigravity-cli/settings.json`,
not the Antigravity plugin's settings:

```json
{
  "statusLine": {
    "type": "command",
    "command": "/opt/python/bin/python3 -I -S -B /opt/Tinker/scripts/tinker_statusline.py",
    "stack_with_default": true
  }
}
```

For Windows the command can instead use literal paths such as those in the
following JSON property (the backslashes are escaped for JSON):

```json
{
  "command": "C:\\Python311\\python.exe -I -S -B C:\\Tinker\\scripts\\tinker_statusline.py"
}
```

Verify those paths on your machine first. If you already have a custom
`statusLine`, keep it unless you explicitly choose to replace it with this
one. `stack_with_default` retains Antigravity's built-in status line; it
does not merge two custom scripts. Do not overwrite your preferences.

The renderer is separate from the plugin hooks and is never enabled by an
installation or refresh. It accepts at most 64 KiB of the CLI's JSON
snapshot, uses only its documented `agent_state` and optional
`tool_confirmation_pending` fields for presentation, and emits one fixed
plain-text line or no output for unknown, invalid or oversized input. It
does not print other metadata, read transcript files, log or store data,
execute other commands, or send network requests. There is no artificial
delay or animation loop. The host refreshes this label as it updates its
status line.

If you also want a slower native running light, manually choose `slow` for
`runningLightSpeed` in the CLI settings. Leave it `off` if you prefer no
motion. Tinker does not modify that preference.

To undo this option, restore your previous status line setting or turn off
only the added command by setting `"enabled": false` inside its `statusLine` block. Restore it
before moving or deleting the checkout; since this is your own optional
setting, Tinker's uninstall does not remove it. See [Antigravity CLI status
line](https://antigravity.google/docs/cli/statusline/) and [display settings](https://antigravity.google/docs/settings/).
The optional renderer is intended for the CLI's documented protocol, not the
Antigravity app's graphical progress panel or the hook protocol.
