# codex-opik-exporter

Export the user-visible parts of completed [Codex CLI](https://developers.openai.com/codex) turns to [Comet Opik](https://www.comet.com/docs/opik). Each turn becomes one Opik trace with the user messages and final response, plus child spans for Codex tool calls.

It deliberately exports only **visible reasoning summaries**. Codex does not expose raw chain-of-thought; its raw reasoning records are encrypted in local session files.

## What is captured

- User messages and final assistant response
- Visible Codex reasoning summaries, when present
- Function and custom-tool calls, inputs, outputs, timestamps, and errors
- Thread, turn, workspace, model, and working-directory metadata

Tool arguments and results can contain source code, commands, and secrets. Use a private Opik project and follow your organization’s data policy.

## Install

Python 3.11 or later is required. The runtime has no third-party dependencies.

```bash
git clone <your-fork-or-repository-url> codex-opik-exporter
cd codex-opik-exporter
python3 -m pip install --user .
codex-opik-exporter install
```

Edit `~/.config/codex-opik-exporter/config.toml`, adding a rotated Opik API key and your Comet workspace. The installer creates it with mode `0600`, removes its retired `notify` callback, and adds this global Stop hook to `~/.codex/hooks.json`:

```json
{
  "hooks": {
    "Stop": [{
      "hooks": [{
        "type": "command",
        "command": "\"/absolute/path/to/codex-opik-exporter\" handle-stop-hook",
        "timeout": 30
      }]
    }]
  }
}
```

Restart Codex, run `/hooks`, and review/trust the new global command hook. Then complete a new interactive turn. The exporter writes to the configured `Codex Conversations` project automatically.

The Stop hook receives Codex’s native `session_id`, `turn_id`, `transcript_path`, and final assistant message via standard input. It exports only that turn, so another completed turn in the same transcript cannot be selected accidentally. The hook writes `{}` on standard output as required by the Stop-hook protocol.

## Check the setup

```bash
codex-opik-exporter doctor
python3 -m unittest discover -s tests -v
```

`doctor` validates local paths and configuration without exporting conversation content.

## How it works

Codex runs the Stop command hook after a turn completes. The exporter reads the hook JSON from standard input, parses the exact turn from the provided session JSONL, then sends a trace and tool spans through Opik’s REST API. IDs are deterministic, so retrying a hook does not create duplicate traces.

No historical sessions are imported. This limits accidental upload of pre-existing conversation data.
