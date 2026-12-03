"""AG-UI HTTP and SSE contract tests without PostgreSQL, Redis, or an LLM."""

import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from psycopg.errors import UniqueViolation

from app.db import SessionModeMismatch
from app.main import api


class AGUITests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api)
        self.create = self.enterContext(patch("app.main.create_task"))
        self.enqueue = self.enterContext(patch("app.main.run_contract_agent.apply_async"))
        self.get_task = self.enterContext(patch("app.main.get_task"))
        self.sleep = self.enterContext(patch("app.main.asyncio.sleep"))
        self.payload = {
            "threadId": "thread-1",
            "runId": "run-1",
            "messages": [{"id": "m1", "role": "user", "content": "你好"}],
        }

    def post(self, **changes):
        return self.client.post("/ag-ui", json={**self.payload, **changes})

    def events(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        self.assertEqual(response.headers["cache-control"], "no-cache")
        self.assertEqual(response.headers["x-accel-buffering"], "no")
        frames = response.text.split("\n\n")
        self.assertEqual(frames[-1], "")
        events = []
        for frame in frames[:-1]:
            if frame.startswith(":"):
                continue
            self.assertTrue(frame.startswith("data: "), frame)
            events.append(json.loads(frame[6:]))
        return events

    def test_chat_event_lifecycle_and_identifiers(self):
        self.get_task.return_value = {
            "status": "SUCCESS", "progress": 100, "current_step": "完成",
            "result_json": {"mode": "chat", "answer": "你好，世界"},
        }
        events = self.events(self.post())
        self.assertEqual([event["type"] for event in events], [
            "RUN_STARTED", "CUSTOM", "TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END", "RUN_FINISHED",
        ])
        self.assertEqual(events[0], {"type": "RUN_STARTED", "threadId": "thread-1", "runId": "run-1"})
        self.assertEqual(events[1], {
            "type": "CUSTOM", "name": "loopharbor.task_status",
            "value": {"status": "SUCCESS", "progress": 100, "current_step": "完成"},
        })
        self.assertEqual(events[2]["role"], "assistant")
        self.assertTrue(events[2]["messageId"])
        self.assertEqual(events[3]["messageId"], events[2]["messageId"])
        self.assertEqual(events[4]["messageId"], events[2]["messageId"])
        self.assertEqual(events[3]["delta"], "你好，世界")
        self.assertEqual(events[-1], {"type": "RUN_FINISHED", "threadId": "thread-1", "runId": "run-1"})
        self.create.assert_called_once_with(
            "run-1", "thread-1", "你好", "chat", new_session=True, ensure_session=True
        )
        self.enqueue.assert_called_once_with(
            args=["run-1", "thread-1", "你好", "chat", False], task_id="run-1"
        )

    def test_contract_result_and_options(self):
        result = {"mode": "contract", "report": "付款报告", "risks": ["付款期限不明"]}
        self.get_task.return_value = {
            "status": "SUCCESS", "progress": 100, "current_step": "完成", "result_json": result,
        }
        events = self.events(self.post(forwardedProps={"mode": "contract", "auto_split": True}))
        self.assertEqual(events[2], {
            "type": "CUSTOM", "name": "loopharbor.contract_result", "value": result,
        })
        self.assertEqual(events[4]["delta"], result["report"])
        self.assertEqual(events[-1]["type"], "RUN_FINISHED")
        self.enqueue.assert_called_once_with(
            args=["run-1", "thread-1", "你好", "contract", True], task_id="run-1"
        )

    def test_status_changes_are_deduplicated_and_keepalive_is_sent(self):
        queued = {"status": "QUEUED", "progress": 0, "current_step": "排队"}
        running = {"status": "RUNNING", "progress": 20, "current_step": "执行"}
        success = {
            "status": "SUCCESS", "progress": 100, "current_step": "完成",
            "result_json": {"mode": "chat", "answer": "完成"},
        }
        self.get_task.side_effect = [queued, queued, running, running, running, success]
        response = self.post()
        events = self.events(response)
        self.assertEqual(response.text.count(": keepalive\n\n"), 1)
        self.assertEqual(
            [e["value"]["status"] for e in events if e["type"] == "CUSTOM"],
            ["QUEUED", "RUNNING", "SUCCESS"],
        )
        self.assertEqual(self.sleep.await_count, 5)
        self.assertEqual(events[-1]["type"], "RUN_FINISHED")

    def test_terminal_failure_statuses_end_with_error_not_finished(self):
        for status in ("FAILURE", "ENQUEUE_FAILED", "RETRYABLE"):
            with self.subTest(status=status):
                self.get_task.return_value = {
                    "status": status, "progress": 20, "current_step": "失败", "error": "执行失败",
                }
                events = self.events(self.post())
                self.assertEqual(events[-1], {"type": "RUN_ERROR", "message": "执行失败"})
                self.assertNotIn("RUN_FINISHED", [event["type"] for event in events])

    def test_missing_task_and_invalid_result_end_with_error(self):
        for task in (
            None,
            {"status": "SUCCESS", "progress": 100, "current_step": "完成",
             "result_json": {"mode": "chat", "answer": ""}},
        ):
            with self.subTest(task=task):
                self.get_task.return_value = task
                with self.assertLogs("app.main", level="ERROR"):
                    events = self.events(self.post())
                self.assertEqual(events[-1], {"type": "RUN_ERROR", "message": "读取任务状态失败"})
                self.assertNotIn("RUN_FINISHED", [event["type"] for event in events])

    def test_only_latest_user_message_is_submitted(self):
        self.get_task.return_value = {
            "status": "SUCCESS", "progress": 100, "current_step": "完成",
            "result_json": {"mode": "chat", "answer": "回答"},
        }
        response = self.post(messages=[
            {"id": "old", "role": "user", "content": "旧消息"},
            {"id": "answer", "role": "assistant", "content": "旧回答"},
            {"id": "new", "role": "user", "content": "新消息"},
        ], state={}, tools=[], context=[], resume=[], protocolVersion="1.0")
        self.events(response)
        self.create.assert_called_once_with(
            "run-1", "thread-1", "新消息", "chat", new_session=True, ensure_session=True
        )
        self.enqueue.assert_called_once_with(
            args=["run-1", "thread-1", "新消息", "chat", False], task_id="run-1"
        )

    def test_invalid_or_unsupported_requests_are_rejected_before_enqueue(self):
        invalid = [
            {"threadId": ""}, {"threadId": "x" * 129},
            {"runId": ""}, {"runId": "x" * 129},
            {"messages": []},
            {"messages": [{"role": "assistant", "content": "回答"}]},
            {"messages": [{"role": "user", "content": " \n"}]},
            {"messages": [{"role": "user", "content": [{"type": "text", "text": "你好"}]}]},
            {"messages": [{"role": "user", "content": "x" * 100001}]},
            {"tools": [{"name": "client-tool"}]},
            {"context": [{"description": "d", "value": "v"}]},
            {"state": {"key": "value"}},
            {"parentRunId": "parent"},
            {"resume": [{"id": "interrupt"}]},
            {"forwardedProps": {"mode": "unknown"}},
            {"forwardedProps": {"extra": True}},
            {"extra": True},
        ]
        for changes in invalid:
            with self.subTest(changes=str(changes)[:100]):
                response = self.post(**changes)
                self.assertEqual(response.status_code, 422, response.text)
        self.create.assert_not_called()
        self.enqueue.assert_not_called()

    def test_maximum_lengths_are_accepted(self):
        self.get_task.return_value = {
            "status": "SUCCESS", "progress": 100, "current_step": "完成",
            "result_json": {"mode": "chat", "answer": "好"},
        }
        events = self.events(self.post(
            threadId="t" * 128, runId="r" * 128,
            messages=[{"role": "user", "content": "x" * 100000}],
        ))
        self.assertEqual(events[-1]["type"], "RUN_FINISHED")
        self.assertEqual(self.create.call_args.args[2], "x" * 100000)

    def test_task_is_persisted_before_enqueue(self):
        order = []
        self.create.side_effect = lambda *args, **kwargs: order.append("persist")
        self.enqueue.side_effect = lambda *args, **kwargs: order.append("enqueue")
        self.get_task.return_value = {
            "status": "SUCCESS", "progress": 100, "current_step": "完成",
            "result_json": {"mode": "chat", "answer": "好"},
        }
        self.events(self.post())
        self.assertEqual(order, ["persist", "enqueue"])

    def test_duplicate_run_and_mode_conflict_do_not_enqueue(self):
        for error in (UniqueViolation(), SessionModeMismatch()):
            with self.subTest(error=type(error).__name__):
                self.create.side_effect = error
                response = self.post()
                self.assertEqual(response.status_code, 409)
        self.enqueue.assert_not_called()

    def test_enqueue_failure_marks_task_and_returns_503(self):
        self.enqueue.side_effect = RuntimeError("broker unavailable")
        with patch("app.db.update_task") as update:
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "任务队列暂不可用")
        update.assert_called_once_with(
            "run-1", status="ENQUEUE_FAILED", current_step="任务投递失败",
            error="broker unavailable",
        )
        self.get_task.assert_not_called()


if __name__ == "__main__":
    unittest.main()
