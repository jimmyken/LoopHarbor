import uuid
import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Literal
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.postgres import PostgresSaver
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from celery.result import AsyncResult
from psycopg.errors import UniqueViolation

from app.celery_app import celery_app
from app.db import (
    SessionModeMismatch, SessionNotFound, create_task, get_session, get_task, init_db,
    list_sessions,
)
from app.agent import build_graph
from app.config import DATABASE_URL, MEMORY_SUMMARIZE_EVERY_TURNS
from app.tasks import run_contract_agent

api = FastAPI(
    title="Celery + Redis Async Agent",
    description="FastAPI + Celery + Redis + LangGraph + PostgreSQL",
    version="1.0.0",
)
STATIC_DIR = Path(__file__).parent / "static"
api.mount("/assets", StaticFiles(directory=STATIC_DIR), name="assets")
logger = logging.getLogger(__name__)

class SubmitRequest(BaseModel):
    mode: Literal["chat", "contract"]
    auto_split: bool = False
    thread_id: str | None = Field(default=None, min_length=1, max_length=128)
    message: str = Field(
        min_length=1,
        max_length=100000,
        validation_alias=AliasChoices("message", "contract_text"),
    )


class AGUIOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["chat", "contract"] = "chat"
    auto_split: bool = False


class AGUIInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    threadId: str = Field(min_length=1, max_length=128)
    runId: str = Field(min_length=1, max_length=128)
    messages: list[dict[str, Any]]
    state: Any = None
    tools: list[Any] = Field(default_factory=list)
    context: list[Any] = Field(default_factory=list)
    forwardedProps: AGUIOptions | None = None
    protocolVersion: str | None = None
    parentRunId: str | None = None
    resume: list[Any] | None = None

@api.on_event("startup")
def startup():
    init_db()

@api.get("/health")
def health():
    return {"status": "ok"}


@api.get("/", include_in_schema=False)
def workspace():
    return FileResponse(STATIC_DIR / "index.html")


@api.get("/sessions")
def sessions():
    return list_sessions()


@api.get("/sessions/{thread_id}")
def session_detail(thread_id: str):
    session = get_session(thread_id)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    memory = {"summary": "", "active_turns": 0, "summarize_every_turns": MEMORY_SUMMARIZE_EVERY_TURNS}
    if any(task["status"] == "SUCCESS" for task in session["tasks"]):
        with PostgresSaver.from_conn_string(DATABASE_URL) as checkpointer:
            snapshot = build_graph(checkpointer).get_state({"configurable": {"thread_id": thread_id}})
            memory["summary"] = snapshot.values.get("summary", "")
            memory["active_turns"] = len(snapshot.values.get("history", [])) // 2
    session["memory"] = memory
    return session


@api.post("/tasks", status_code=202)
def submit_task(req: SubmitRequest):
    task_id = str(uuid.uuid4())
    thread_id = req.thread_id or f"{req.mode}-{task_id}"
    enqueue_task(task_id, thread_id, req, new_session=req.thread_id is None)
    return {
        "task_id": task_id,
        "thread_id": thread_id,
        "status": "QUEUED",
        "status_url": f"/tasks/{task_id}",
    }


def enqueue_task(task_id: str, thread_id: str, req: SubmitRequest, *, new_session: bool,
                 ensure_session: bool = False):
    try:
        kwargs = {"new_session": new_session}
        if ensure_session:
            kwargs["ensure_session"] = True
        create_task(task_id, thread_id, req.message, req.mode, **kwargs)
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    except SessionModeMismatch:
        raise HTTPException(status_code=409, detail="会话模式不可更改") from None
    except UniqueViolation:
        raise HTTPException(status_code=409, detail="任务 ID 已存在") from None
    try:
        run_contract_agent.apply_async(
            args=[task_id, thread_id, req.message, req.mode, req.auto_split],
            task_id=task_id,
        )
    except Exception as exc:
        from app.db import update_task
        update_task(
            task_id, status="ENQUEUE_FAILED",
            current_step="任务投递失败",
            error=str(exc)[:2000],
        )
        raise HTTPException(status_code=503, detail="任务队列暂不可用") from None


def agui_event(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


async def agui_events(thread_id: str, run_id: str):
    yield agui_event({"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id})
    last_status = None
    polls = 0
    try:
        while True:
            task = await asyncio.to_thread(get_task, run_id)
            if task is None:
                raise RuntimeError("任务不存在")
            status = (task["status"], task["progress"], task["current_step"])
            if status != last_status:
                yield agui_event({
                    "type": "CUSTOM", "name": "loopharbor.task_status",
                    "value": {"status": status[0], "progress": status[1], "current_step": status[2]},
                })
                last_status = status
            if task["status"] == "SUCCESS":
                result = task["result_json"]
                text = result.get("answer") if result.get("mode") == "chat" else result.get("report")
                if not isinstance(text, str) or not text:
                    raise RuntimeError("任务结果格式无效")
                if result.get("mode") == "contract":
                    yield agui_event({"type": "CUSTOM", "name": "loopharbor.contract_result", "value": result})
                message_id = str(uuid.uuid4())
                yield agui_event({"type": "TEXT_MESSAGE_START", "messageId": message_id, "role": "assistant"})
                yield agui_event({"type": "TEXT_MESSAGE_CONTENT", "messageId": message_id, "delta": text})
                yield agui_event({"type": "TEXT_MESSAGE_END", "messageId": message_id})
                yield agui_event({"type": "RUN_FINISHED", "threadId": thread_id, "runId": run_id})
                return
            if task["status"] in ("FAILURE", "ENQUEUE_FAILED", "RETRYABLE"):
                yield agui_event({"type": "RUN_ERROR", "message": task["error"] or "任务执行失败"})
                return
            polls += 1
            if polls % 5 == 0:
                yield ": keepalive\n\n"
            await asyncio.sleep(2)
    except Exception:
        logger.exception("AG-UI 事件流失败，任务 %s", run_id)
        yield agui_event({"type": "RUN_ERROR", "message": "读取任务状态失败"})


@api.post("/ag-ui")
def agui_run(input_data: AGUIInput):
    if input_data.tools or input_data.context or input_data.resume or input_data.state not in (None, {}):
        raise HTTPException(status_code=422, detail="暂不支持客户端工具、上下文、状态或恢复请求")
    if input_data.parentRunId:
        raise HTTPException(status_code=422, detail="暂不支持嵌套运行")
    if not input_data.messages or input_data.messages[-1].get("role") != "user":
        raise HTTPException(status_code=422, detail="最后一条消息必须是用户消息")
    content = input_data.messages[-1].get("content")
    if not isinstance(content, str) or not content.strip() or len(content) > 100000:
        raise HTTPException(status_code=422, detail="用户消息必须是非空文本且不超过 100000 字符")
    options = input_data.forwardedProps or AGUIOptions()
    req = SubmitRequest(mode=options.mode, message=content, auto_split=options.auto_split)
    enqueue_task(input_data.runId, input_data.threadId, req, new_session=True, ensure_session=True)
    return StreamingResponse(
        agui_events(input_data.threadId, input_data.runId),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

@api.get("/tasks/{task_id}")
def task_status(task_id: str):
    row = get_task(task_id)
    if row is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    data = dict(row)
    for key in ("created_at", "updated_at"):
        if data.get(key):
            data[key] = data[key].isoformat()
    return data

@api.get("/tasks/{task_id}/celery")
def celery_status(task_id: str):
    result = AsyncResult(task_id, app=celery_app)
    return {
        "task_id": task_id,
        "celery_state": result.state,
        "celery_result": result.result if result.successful() else None,
    }
