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

Edit `~/.config/codex-opik-exporter/config.toml`, adding a rotated Opik API key and your Comet workspace. The installer creates it with mode `0600` and adds this callback to `~/.codex/config.toml` if no callback is already configured:

```toml
notify = ["codex-opik-exporter", "handle-notification"]
```

Restart Codex, then complete a new turn. The exporter writes to the configured `Codex Conversations` project.

If another `notify` command is already configured, the installer leaves it untouched. Invoke `codex-opik-exporter handle-notification "$1"` from that existing notifier wrapper.

For headless runs, use the wrapper because this Codex CLI version does not emit `notify` callbacks from `codex exec`:

```bash
codex-opik-exporter exec -C /path/to/project -s read-only "Explain this repository"
```

It runs `codex exec`, discovers the newly written session transcript, and exports its completed turn before returning.

## Check the setup

```bash
codex-opik-exporter doctor
python3 -m unittest discover -s tests -v
```

`doctor` validates local paths and configuration without exporting conversation content.

## How it works

Codex calls `notify` on `agent-turn-complete` with a thread ID, turn ID, input messages, and final assistant message. The exporter locates the local session JSONL, reads the matching turn, then sends a trace and tool spans through Opik’s REST API. IDs are deterministic, so retrying a callback does not create duplicate traces.

No historical sessions are imported. This limits accidental upload of pre-existing conversation data.
