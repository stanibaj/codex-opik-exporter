import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from codex_opik_exporter import cli


def record(kind, payload, timestamp="2026-07-25T10:00:00Z"):
    return {"timestamp": timestamp, "type": kind, "payload": payload}


class ParseTurnTests(unittest.TestCase):
    def test_collects_visible_content_and_tools(self):
        records = [
            record("turn_context", {"turn_id": "turn-1"}),
            record("event_msg", {"type": "user_message", "message": "fix the test"}),
            record("response_item", {"type": "reasoning", "summary": [{"text": "I will inspect the test."}]}),
            record("response_item", {"type": "function_call", "id": "call-1", "call_id": "call-1", "name": "exec_command", "arguments": "pytest"}),
            record("response_item", {"type": "function_call_output", "call_id": "call-1", "output": "1 passed"}),
            record("event_msg", {"type": "agent_message", "message": "The test now passes."}, "2026-07-25T10:01:00Z"),
        ]
        turn = cli.parse_turn(records, "turn-1")
        self.assertEqual(turn["inputs"], ["fix the test"])
        self.assertEqual(turn["reasoning_summary"], "I will inspect the test.")
        self.assertEqual(turn["tool_spans"][0]["name"], "exec_command")
        self.assertEqual(turn["tool_spans"][0]["output"], "1 passed")

    def test_ignores_encrypted_reasoning_when_no_summary_exists(self):
        records = [
            record("turn_context", {"turn_id": "turn-1"}),
            record("event_msg", {"type": "user_message", "message": "hello"}),
            record("response_item", {"type": "reasoning", "encrypted_content": "not-exportable"}),
            record("event_msg", {"type": "agent_message", "message": "hi"}),
        ]
        self.assertEqual(cli.parse_turn(records, "turn-1")["reasoning_summary"], "")

    def test_collects_response_item_user_message(self):
        records = [
            record("turn_context", {"turn_id": "turn-1"}),
            record("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "use this message"}]}),
            record("event_msg", {"type": "agent_message", "message": "done"}),
        ]
        self.assertEqual(cli.parse_turn(records, "turn-1")["inputs"], ["use this message"])

    def test_prefers_direct_prompt_over_response_item_context_and_duplicate(self):
        records = [
            record("turn_context", {"turn_id": "turn-1"}),
            record("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>injected context</environment_context>"}]}),
            record("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hey, all good"}]}),
            record("event_msg", {"type": "user_message", "message": "hey, all good"}),
            record("event_msg", {"type": "agent_message", "message": "All good here."}),
        ]
        self.assertEqual(cli.parse_turn(records, "turn-1")["inputs"], ["hey, all good"])

    def test_selects_only_the_requested_turn(self):
        records = [
            record("turn_context", {"turn_id": "turn-1"}),
            record("event_msg", {"type": "user_message", "message": "first"}),
            record("event_msg", {"type": "agent_message", "message": "first response"}),
            record("turn_context", {"turn_id": "turn-2"}, "2026-07-25T10:01:00Z"),
            record("event_msg", {"type": "user_message", "message": "second"}, "2026-07-25T10:01:01Z"),
            record("event_msg", {"type": "agent_message", "message": "second response"}, "2026-07-25T10:01:02Z"),
        ]
        turn = cli.parse_turn(records, "turn-2")
        self.assertEqual(turn["inputs"], ["second"])
        self.assertEqual(turn["start_time"], "2026-07-25T10:01:00Z")


class ExportTests(unittest.TestCase):
    def test_stable_ids_are_uuidv7(self):
        value = cli.stable_id("2026-07-25T10:00:00Z", "trace", "thread", "turn")
        self.assertEqual(value, cli.stable_id("2026-07-25T10:00:00Z", "trace", "thread", "turn"))
        self.assertEqual(__import__("uuid").UUID(value).version, 7)

    def test_retries_are_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            session = root / "sessions" / "2026" / "07" / "25"
            session.mkdir(parents=True)
            thread = "thread-1"
            transcript = session / f"rollout-{thread}.jsonl"
            final = "done"
            transcript.write_text("\n".join(json.dumps(item) for item in [
                record("turn_context", {"turn_id": "turn-1"}),
                record("event_msg", {"type": "user_message", "message": "do work"}),
                record("event_msg", {"type": "agent_message", "message": final}),
            ]) + "\n")
            settings = cli.Settings("https://opik.example/api", "key", "workspace", "Codex Conversations", "test", root, root / "state.json")
            sent = []
            original = cli.post_json
            cli.post_json = lambda _settings, path, body: sent.append((path, body))
            try:
                hook = {"hook_event_name": "Stop", "session_id": thread, "turn_id": "turn-1", "last_assistant_message": final, "transcript_path": str(transcript)}
                self.assertTrue(cli.export_stop_hook(hook, settings).startswith("exported"))
                self.assertEqual(cli.export_stop_hook(hook, settings), "already exported")
            finally:
                cli.post_json = original
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "/v1/private/traces")
            self.assertEqual(sent[0][1]["output"]["response"], final)

    def test_stop_hook_reads_stdin_and_writes_only_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            transcript = root / "rollout-thread-1.jsonl"
            transcript.write_text("\n".join(json.dumps(item) for item in [
                record("turn_context", {"turn_id": "turn-1"}),
                record("event_msg", {"type": "user_message", "message": "hello"}),
                record("event_msg", {"type": "agent_message", "message": "world"}),
            ]) + "\n")
            config = root / "config.toml"
            config.write_text('endpoint = "https://opik.example/api"\napi_key = "key"\nworkspace = "workspace"\nproject_name = "project"\nstate_path = "' + str(root / "state.json") + '"\n')
            original_post, original_stdin = cli.post_json, sys.stdin
            output = io.StringIO()
            cli.post_json = lambda *_args: None
            sys.stdin = io.StringIO(json.dumps({"hook_event_name": "Stop", "session_id": "thread-1", "turn_id": "turn-1", "transcript_path": str(transcript), "last_assistant_message": "world"}))
            try:
                with contextlib.redirect_stdout(output):
                    self.assertEqual(cli.main(["--config", str(config), "handle-stop-hook"]), 0)
            finally:
                cli.post_json, sys.stdin = original_post, original_stdin
            self.assertEqual(output.getvalue(), "{}\n")

    def test_install_replaces_retired_notify_with_stop_hook(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config, codex_config, hooks = root / "exporter.toml", root / "config.toml", root / "hooks.json"
            codex_config.write_text('model = "test"\n\n# Export completed Codex turns to Opik.\nnotify = ["old", "handle-notification"]\n')
            executable = root / "bin" / "codex-opik-exporter"
            executable.parent.mkdir()
            executable.touch()
            self.assertEqual(cli.install(config, codex_config, hooks, executable), 0)
            self.assertNotIn("notify", codex_config.read_text())
            handler = json.loads(hooks.read_text())["hooks"]["Stop"][0]["hooks"][0]
            self.assertEqual(handler["command"], f'{json.dumps(str(executable.resolve()))} handle-stop-hook')

    def test_export_completed_session_uses_filename_thread_id(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            transcript = root / "sessions" / "2026" / "07" / "25" / "rollout-2026-07-25T10-00-00-019f9a63-e1cf-7f01-8ad9-78a0ec2d747c.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text("\n".join(json.dumps(item) for item in [
                record("turn_context", {"turn_id": "turn-1"}),
                record("event_msg", {"type": "user_message", "message": "hello"}),
                record("event_msg", {"type": "agent_message", "message": "world"}),
            ]) + "\n")
            settings = cli.Settings("https://opik.example/api", "key", "workspace", "Codex Conversations", "test", root, root / "state.json")
            original = cli.post_json
            cli.post_json = lambda *_args: None
            try:
                self.assertTrue(cli.export_completed_session(transcript, settings).startswith("exported"))
            finally:
                cli.post_json = original


if __name__ == "__main__":
    unittest.main()
