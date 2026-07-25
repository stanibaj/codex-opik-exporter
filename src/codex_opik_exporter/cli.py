from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


NAMESPACE = uuid.UUID("8ab86cf0-c1b2-43f8-b809-993a0e4b8541")
EXPORTER_VERSION = "0.2.0"
DEFAULT_CONFIG = Path.home() / ".config" / "codex-opik-exporter" / "config.toml"
DEFAULT_STATE = Path.home() / ".local" / "state" / "codex-opik-exporter" / "exported.json"
CONFIG_TEMPLATE = '''# Owner-readable local configuration for codex-opik-exporter.
endpoint = "https://www.comet.com/opik/api"
api_key = "replace-with-your-rotated-Opik-api-key"
workspace = "your-comet-workspace"
project_name = "Codex Conversations"
environment = "local"

# Optional.
# codex_home = "~/.codex"
# state_path = "~/.local/state/codex-opik-exporter/exported.json"
'''


class ExportError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    endpoint: str
    api_key: str
    workspace: str
    project_name: str
    environment: str
    codex_home: Path
    state_path: Path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_settings(path: Path) -> Settings:
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError as exc:
        raise ExportError(f"configuration not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ExportError(f"invalid configuration: {exc}") from exc
    required = ("endpoint", "api_key", "workspace", "project_name")
    missing = [key for key in required if not isinstance(raw.get(key), str) or not raw[key].strip()]
    if missing:
        raise ExportError("configuration is missing: " + ", ".join(missing))
    codex_home = Path(os.path.expanduser(raw.get("codex_home", "~/.codex")))
    state_path = Path(os.path.expanduser(raw.get("state_path", str(DEFAULT_STATE))))
    return Settings(
        endpoint=raw["endpoint"].rstrip("/"),
        api_key=raw["api_key"],
        workspace=raw["workspace"],
        project_name=raw["project_name"],
        environment=raw.get("environment", "local"),
        codex_home=codex_home,
        state_path=state_path,
    )


def stable_id(timestamp: str, *parts: str) -> str:
    """Return a deterministic UUIDv7, as required by Opik's REST API.

    UUIDv7 reserves its first 48 bits for Unix milliseconds. The remaining
    random fields are deterministically derived from the Codex event identity,
    so a callback retry submits the same trace/span IDs.
    """
    try:
        milliseconds = int(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        milliseconds = int(datetime.now(timezone.utc).timestamp() * 1000)
    digest = int.from_bytes(hashlib.sha256("\x1f".join(parts).encode()).digest(), "big")
    rand_a = digest & ((1 << 12) - 1)
    rand_b = (digest >> 12) & ((1 << 62) - 1)
    value = (milliseconds << 80) | (0x7 << 76) | (rand_a << 64) | (0x2 << 62) | rand_b
    return str(uuid.UUID(int=value))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue  # Codex may still be appending the final line.
            if isinstance(item, dict):
                records.append(item)
    return records


def find_session_file(codex_home: Path, thread_id: str) -> Path:
    sessions = codex_home / "sessions"
    matches = sorted(sessions.glob(f"**/*{thread_id}*.jsonl"), key=lambda item: item.stat().st_mtime, reverse=True)
    if not matches:
        raise ExportError(f"no session transcript found for thread {thread_id}")
    return matches[0]


def payload(record: dict[str, Any]) -> dict[str, Any]:
    value = record.get("payload")
    return value if isinstance(value, dict) else {}


def text_from_summary(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(filter(None, (text_from_summary(item) for item in value)))
    if isinstance(value, dict):
        for key in ("text", "summary", "content"):
            if key in value:
                return text_from_summary(value[key])
    return ""


def text_from_message_content(value: Any) -> str:
    """Extract text from either Codex message representation."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(filter(None, (text_from_message_content(item) for item in value)))
    if isinstance(value, dict):
        for key in ("text", "content", "message"):
            if key in value:
                return text_from_message_content(value[key])
    return ""


def is_direct_user_message(record: dict[str, Any]) -> bool:
    data = payload(record)
    return record.get("type") == "event_msg" and data.get("type") == "user_message"


def is_user_response_item(record: dict[str, Any]) -> bool:
    data = payload(record)
    return record.get("type") == "response_item" and data.get("type") == "message" and data.get("role") == "user"


def record_turn_id(record: dict[str, Any]) -> str | None:
    data = payload(record)
    value = data.get("turn_id")
    if isinstance(value, str):
        return value
    metadata = data.get("internal_chat_message_metadata_passthrough")
    if isinstance(metadata, dict) and isinstance(metadata.get("turn_id"), str):
        return metadata["turn_id"]
    return None


def locate_turn(records: list[dict[str, Any]], turn_id: str) -> tuple[int, int]:
    """Locate one turn by its native hook ID, never by a similar message body."""
    start = next((index for index, record in enumerate(records) if record_turn_id(record) == turn_id), -1)
    if start < 0:
        raise ExportError(f"turn {turn_id} is not yet present in the session transcript")
    end = len(records)
    for index in range(start + 1, len(records)):
        candidate = record_turn_id(records[index])
        if candidate is not None and candidate != turn_id:
            end = index
            break
    return start, end


def iso_timestamp(record: dict[str, Any]) -> str:
    value = record.get("timestamp")
    return value if isinstance(value, str) else utc_now()


def parse_turn(records: list[dict[str, Any]], turn_id: str) -> dict[str, Any]:
    start, end = locate_turn(records, turn_id)
    segment = records[start:end]
    if not segment:
        raise ExportError(f"turn {turn_id} is empty")
    direct_inputs: list[str] = []
    fallback_inputs: list[str] = []
    summaries: list[str] = []
    calls: dict[str, dict[str, Any]] = {}
    spans: list[dict[str, Any]] = []
    for record in segment:
        data = payload(record)
        event_type = data.get("type")
        if is_direct_user_message(record) or is_user_response_item(record):
            message = text_from_message_content(data.get("message", data.get("content")))
            if message:
                (direct_inputs if is_direct_user_message(record) else fallback_inputs).append(message)
        elif record.get("type") == "response_item" and event_type == "reasoning":
            summary = text_from_summary(data.get("summary"))
            if summary:
                summaries.append(summary)
        elif record.get("type") == "response_item" and event_type in {"function_call", "custom_tool_call"}:
            call_id = str(data.get("call_id", data.get("id", "")))
            call = {
                "call_id": call_id,
                "name": data.get("name", event_type),
                "type": "tool",
                "input": data.get("arguments", data.get("input")),
                "output": None,
                "start_time": iso_timestamp(record),
                "end_time": None,
            }
            calls[call_id] = call
            spans.append(call)
        elif record.get("type") == "response_item" and event_type in {"function_call_output", "custom_tool_call_output"}:
            call_id = str(data.get("call_id", ""))
            call = calls.get(call_id)
            if call is None:
                call = {
                    "call_id": call_id,
                    "name": "tool_output",
                    "type": "tool",
                    "input": None,
                    "output": None,
                    "start_time": iso_timestamp(record),
                    "end_time": None,
                }
                spans.append(call)
            call["output"] = data.get("output")
            call["end_time"] = iso_timestamp(record)
    return {
        # Codex stores the actual prompt twice: as a direct event and as a
        # response item. The latter also contains injected environment context,
        # so use it only when a transcript has no direct user-message events.
        "inputs": direct_inputs or fallback_inputs,
        "reasoning_summary": "\n\n".join(summaries),
        "tool_spans": spans,
        "start_time": iso_timestamp(segment[0]),
        "end_time": iso_timestamp(segment[-1]),
    }


def post_json(settings: Settings, path: str, body: dict[str, Any]) -> None:
    request = urllib.request.Request(
        settings.endpoint + path,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": settings.api_key,
            "Comet-Workspace": settings.workspace,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            if response.status not in (200, 201, 202):
                raise ExportError(f"Opik returned HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        if exc.code == 409:
            return
        raise ExportError(f"Opik returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise ExportError(f"cannot reach Opik: {exc.reason}") from exc


def load_exported(path: Path) -> set[str]:
    try:
        return set(json.loads(path.read_text()))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def save_exported(path: Path, exported: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(sorted(exported)) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def export_stop_hook(hook: dict[str, Any], settings: Settings) -> str:
    """Export exactly the completed turn represented by a Codex Stop hook."""
    if hook.get("hook_event_name") != "Stop":
        return "ignored non-Stop hook"
    thread_id = hook.get("session_id")
    turn_id = hook.get("turn_id")
    final_message = hook.get("last_assistant_message")
    transcript_path = hook.get("transcript_path")
    if not all(isinstance(value, str) and value for value in (thread_id, turn_id, final_message, transcript_path)):
        raise ExportError("Stop hook is missing session_id, turn_id, transcript_path, or last_assistant_message")
    export_key = f"{thread_id}:{turn_id}"
    exported = load_exported(settings.state_path)
    if export_key in exported:
        return "already exported"
    transcript = Path(transcript_path)
    if not transcript.is_file():
        raise ExportError(f"transcript not found: {transcript}")
    turn = parse_turn(read_jsonl(transcript), turn_id)
    trace_id = stable_id(turn["start_time"], "trace", thread_id, turn_id)
    trace = {
        "id": trace_id,
        "name": "Codex turn",
        "project_name": settings.project_name,
        "thread_id": thread_id,
        "start_time": turn["start_time"],
        "end_time": turn["end_time"],
        "input": {"messages": turn["inputs"]},
        "output": {"response": final_message, "reasoning_summary": turn["reasoning_summary"]},
        "metadata": {"codex_thread_id": thread_id, "codex_turn_id": turn_id, "cwd": hook.get("cwd"), "model": hook.get("model"), "exporter_version": EXPORTER_VERSION},
        "tags": ["codex", "conversation"],
        "environment": settings.environment,
    }
    post_json(settings, "/v1/private/traces", trace)
    for number, tool in enumerate(turn["tool_spans"]):
        post_json(settings, "/v1/private/spans", {
            "id": stable_id(tool["start_time"], "span", thread_id, turn_id, str(number), str(tool["call_id"])),
            "trace_id": trace_id,
            "name": str(tool["name"]),
            "type": tool["type"],
            "project_name": settings.project_name,
            "start_time": tool["start_time"],
            "end_time": tool["end_time"] or turn["end_time"],
            "input": {"arguments": tool["input"]},
            "output": {"result": tool["output"]},
            "metadata": {"codex_call_id": tool["call_id"]},
            "environment": settings.environment,
        })
    exported.add(export_key)
    save_exported(settings.state_path, exported)
    return f"exported {trace_id}"


def export_notification(notification: dict[str, Any], settings: Settings) -> str:
    """Compatibility adapter for installations that still call the retired notifier."""
    if notification.get("type") != "agent-turn-complete":
        return "ignored unsupported notification"
    thread_id = notification.get("thread-id")
    if not isinstance(thread_id, str):
        raise ExportError("notification is missing thread-id")
    return export_stop_hook({
        "hook_event_name": "Stop",
        "session_id": thread_id,
        "turn_id": notification.get("turn-id"),
        "last_assistant_message": notification.get("last-assistant-message"),
        "transcript_path": str(find_session_file(settings.codex_home, thread_id)),
        "cwd": notification.get("cwd"),
    }, settings)


def session_files(codex_home: Path) -> set[Path]:
    return set((codex_home / "sessions").glob("**/*.jsonl"))


def export_completed_session(path: Path, settings: Settings) -> str:
    """Export the latest completed turn from a transcript after `codex exec`."""
    records = read_jsonl(path)
    agent_messages = [payload(record).get("message") for record in records if record.get("type") == "event_msg" and payload(record).get("type") == "agent_message"]
    turn_ids = [payload(record).get("turn_id") for record in records if record.get("type") == "turn_context"]
    if not agent_messages or not isinstance(agent_messages[-1], str) or not turn_ids or not isinstance(turn_ids[-1], str):
        raise ExportError(f"session has no completed turn: {path}")
    match = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27,})\.jsonl$", path.name)
    if not match:
        raise ExportError(f"cannot determine Codex thread ID from {path.name}")
    return export_stop_hook({
        "hook_event_name": "Stop",
        "session_id": match.group(1),
        "turn_id": turn_ids[-1],
        "last_assistant_message": agent_messages[-1],
        "transcript_path": str(path),
    }, settings)


def run_codex_exec(arguments: list[str], settings: Settings) -> int:
    if not arguments:
        raise ExportError("exec expects arguments to pass to `codex exec`")
    before = session_files(settings.codex_home)
    result = subprocess.run(["codex", "exec", *arguments])
    if result.returncode:
        return result.returncode
    candidates = session_files(settings.codex_home) - before
    if not candidates:
        raise ExportError("Codex completed but did not create a new session transcript")
    newest = max(candidates, key=lambda path: path.stat().st_mtime)
    print(export_completed_session(newest, settings), file=sys.stderr)
    return 0


def install(config_path: Path, codex_config: Path, hooks_path: Path, executable: Path) -> int:
    if not config_path.exists():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(CONFIG_TEMPLATE)
        config_path.chmod(0o600)
        print(f"created {config_path}; set api_key and workspace before using it")
    content = codex_config.read_text() if codex_config.exists() else ""
    updated = re.sub(r"(?m)^\s*# Export completed Codex turns to Opik\.\n?\s*notify\s*=\s*[^\n]*\n?", "", content)
    if updated != content:
        codex_config.write_text(updated)
        print(f"removed retired Codex notify callback from {codex_config}")
    hooks = json.loads(hooks_path.read_text()) if hooks_path.exists() else {}
    if not isinstance(hooks, dict):
        raise ExportError(f"invalid hooks file: {hooks_path}")
    hook_groups = hooks.setdefault("hooks", {}).setdefault("Stop", [])
    if not isinstance(hook_groups, list):
        raise ExportError(f"invalid Stop hook list: {hooks_path}")
    command = f"{json.dumps(str(executable.resolve()))} handle-stop-hook"
    configured = any(
        isinstance(group, dict) and any(isinstance(handler, dict) and handler.get("command") == command for handler in group.get("hooks", []))
        for group in hook_groups
    )
    if not configured:
        hook_groups.append({"hooks": [{"type": "command", "command": command, "timeout": 30, "statusMessage": "Exporting Codex turn to Opik"}]})
    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    hooks_path.write_text(json.dumps(hooks, indent=2) + "\n")
    print(f"configured global Stop hook in {hooks_path}")
    return 0


def doctor(settings: Settings) -> int:
    warnings: list[str] = []
    try:
        mode = stat.S_IMODE(settings.state_path.parent.stat().st_mode) if settings.state_path.parent.exists() else None
        if mode is not None and mode & 0o077:
            warnings.append(f"state directory is group/world accessible: {settings.state_path.parent}")
    except OSError:
        pass
    if not (settings.codex_home / "sessions").exists():
        warnings.append(f"Codex sessions directory not found: {settings.codex_home / 'sessions'}")
    print("configuration: ok")
    print(f"Opik endpoint: {settings.endpoint}")
    print(f"Opik project: {settings.project_name}")
    for warning in warnings:
        print("warning: " + warning)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export completed Codex turns to Opik")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("handle-notification", help=argparse.SUPPRESS)
    subcommands.add_parser("handle-stop-hook")
    subcommands.add_parser("doctor")
    subcommands.add_parser("exec", help="run codex exec and export the completed turn")
    install_parser = subcommands.add_parser("install")
    install_parser.add_argument("--codex-config", type=Path, default=Path.home() / ".codex" / "config.toml")
    install_parser.add_argument("--hooks-path", type=Path, default=Path.home() / ".codex" / "hooks.json")
    args, remainder = parser.parse_known_args(argv)
    try:
        if args.command == "install":
            return install(args.config, args.codex_config, args.hooks_path, Path(sys.argv[0]))
        settings = load_settings(args.config)
        if args.command == "doctor":
            return doctor(settings)
        if args.command == "exec":
            return run_codex_exec(remainder, settings)
        if args.command == "handle-stop-hook":
            if remainder:
                raise ExportError("handle-stop-hook reads one JSON object from standard input")
            hook = json.load(sys.stdin)
            export_stop_hook(hook, settings)
            print("{}")
            return 0
        if len(remainder) != 1:
            raise ExportError("handle-notification expects one JSON notification argument")
        return_code = export_notification(json.loads(remainder[0]), settings)
        print(return_code)
        return 0
    except (ExportError, json.JSONDecodeError) as exc:
        print(f"codex-opik-exporter: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
