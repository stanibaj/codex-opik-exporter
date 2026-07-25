import json
import tempfile
import unittest
from pathlib import Path

from codex_opik_exporter import cli


def record(kind, payload, timestamp="2026-07-25T10:00:00Z"):
    return {"timestamp": timestamp, "type": kind, "payload": payload}


class ParseTurnTests(unittest.TestCase):
    def test_collects_visible_content_and_tools(self):
        records = [
            record("event_msg", {"type": "user_message", "message": "fix the test"}),
            record("response_item", {"type": "reasoning", "summary": [{"text": "I will inspect the test."}]}),
            record("response_item", {"type": "function_call", "id": "call-1", "call_id": "call-1", "name": "exec_command", "arguments": "pytest"}),
            record("response_item", {"type": "function_call_output", "call_id": "call-1", "output": "1 passed"}),
            record("event_msg", {"type": "agent_message", "message": "The test now passes."}, "2026-07-25T10:01:00Z"),
        ]
        turn = cli.parse_turn(records, "The test now passes.")
        self.assertEqual(turn["inputs"], ["fix the test"])
        self.assertEqual(turn["reasoning_summary"], "I will inspect the test.")
        self.assertEqual(turn["tool_spans"][0]["name"], "exec_command")
        self.assertEqual(turn["tool_spans"][0]["output"], "1 passed")

    def test_ignores_encrypted_reasoning_when_no_summary_exists(self):
        records = [
            record("event_msg", {"type": "user_message", "message": "hello"}),
            record("response_item", {"type": "reasoning", "encrypted_content": "not-exportable"}),
            record("event_msg", {"type": "agent_message", "message": "hi"}),
        ]
        self.assertEqual(cli.parse_turn(records, "hi")["reasoning_summary"], "")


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
                record("event_msg", {"type": "user_message", "message": "do work"}),
                record("event_msg", {"type": "agent_message", "message": final}),
            ]) + "\n")
            settings = cli.Settings("https://opik.example/api", "key", "workspace", "Codex Conversations", "test", root, root / "state.json")
            sent = []
            original = cli.post_json
            cli.post_json = lambda _settings, path, body: sent.append((path, body))
            try:
                notification = {"type": "agent-turn-complete", "thread-id": thread, "turn-id": "turn-1", "last-assistant-message": final, "input-messages": ["do work"]}
                self.assertTrue(cli.export_notification(notification, settings).startswith("exported"))
                self.assertEqual(cli.export_notification(notification, settings), "already exported")
            finally:
                cli.post_json = original
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "/v1/private/traces")
            self.assertEqual(sent[0][1]["output"]["response"], final)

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
