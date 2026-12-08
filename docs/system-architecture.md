# 系统架构

LoopHarbor 将 HTTP 接入与 Agent 执行解耦：API 接收请求、登记任务并投递到队列，Worker 异步执行 LangGraph 工作流。会话、任务和工作流检查点保存在 PostgreSQL；Redis 分别承担 Celery 消息代理和结果后端。

## 架构图

```mermaid
flowchart LR
    Browser["Web 工作台"] -->|HTTP / JSON / SSE| API["FastAPI API"]
    Client["API 客户端"] -->|HTTP / JSON| API
    API -->|读写会话和任务| PG[("PostgreSQL")]
    API -->|Celery 任务消息| Broker[("Redis Broker")]
    Broker --> Worker["Celery Worker"]
    Worker -->|Celery 执行结果| Result[("Redis Result Backend")]
    API -->|查询 Celery 状态| Result
    Worker --> Graph["LangGraph 工作流"]
    Graph -->|读取和保存检查点| PG
    Worker -->|更新业务状态和工具事件| PG
    Graph -->|Chat Completions 请求| LLM["OpenAI 兼容模型服务"]
    Graph --> Tools["Worker 本地工具<br/>计算 / 日期时间"]
    API -->|读取静态资源| Assets["app/static"]
```

图中 Redis 的 Broker 与 Result Backend 使用不同逻辑库；默认地址分别为 `REDIS_URL`（`/0`）和 `CELERY_RESULT_BACKEND`（`/1`）。PostgreSQL 同时保存应用业务数据和 LangGraph Checkpoint。

## 组件职责

| 组件 | 职责 |
|---|---|
| Web 工作台 | 提交聊天/合同审查消息，使用 AG-UI SSE 接收完成事件，并查询会话和任务详情。静态资源由 API 服务。 |
| FastAPI (`app/main.py`) | 提供任务提交、状态查询、会话查询、健康检查和 AG-UI 接口；启动时初始化业务表。 |
| PostgreSQL (`app/db.py`) | 保存 `agent_sessions`、`agent_tasks`、`agent_tool_events`；会话任务带顺序号。LangGraph Postgres Checkpointer 保存流程状态和记忆。 |
| Redis Broker | 保存 Celery 待执行消息。 |
| Celery Worker (`app/tasks.py`) | 执行后台任务，按会话加锁和顺序检查，调用 Agent 图并更新业务任务状态。 |
| Redis Result Backend | 保存 Celery 执行状态和返回值；独立于应用的 PostgreSQL 业务任务状态。 |
| LangGraph (`app/agent.py`) | 执行单节点 Agent 工作流，管理多轮历史、摘要、工具调用和两种任务模式。 |
| 模型服务 | 通过配置的 OpenAI 兼容 Chat Completions API 生成回答；请求包含用户输入及相关会话上下文。 |

## 主要处理流程

1. 客户端向 `POST /tasks` 或 `POST /ag-ui` 提交输入。首次请求创建会话；响应使用 `thread_id` 标识会话，并以 `task_id`/`runId` 标识本轮任务。
2. API 在 PostgreSQL 中登记任务和会话内的顺序号，然后向 Celery 投递任务。普通任务接口成功时返回 `202 QUEUED`；AG-UI 接口返回 SSE 流。
3. Worker 获取任务后锁定会话，并检查是否有更早的排队/运行中任务。若有则延迟重试，保证同一会话按登记顺序执行；不同会话可以并行。
4. Worker 以 `thread_id` 读取 LangGraph Checkpoint，执行 Agent 节点；模型可请求调用 Worker 本地的 `calculate` 或 `current_time` 工具。工具输入/输出事件记入 PostgreSQL。
5. LangGraph 保存本轮状态和记忆检查点。Worker 将任务结果写回 PostgreSQL，并由 Celery 更新其 Redis Result Backend 状态。
6. 客户端通过 `GET /tasks/{task_id}` 查询业务结果；AG-UI SSE 在任务结束时推送回答和完成/错误事件。

```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant API as "FastAPI"
    participant DB as "PostgreSQL"
    participant Redis as "Redis Broker"
    participant Worker as "Celery Worker"
    participant Graph as "LangGraph"
    participant LLM as "模型服务"

    Client->>API: POST /tasks
    API->>DB: 创建会话并登记 QUEUED 任务
    API->>Redis: 投递 Celery 任务
    alt 投递成功
        API-->>Client: 202 task_id 和 thread_id
        Redis->>Worker: 交付任务
        Worker->>DB: 锁定会话并检查前序任务
        Worker->>Graph: 使用 thread_id 执行工作流
        Graph->>DB: 读取 LangGraph Checkpoint
        Graph->>LLM: Chat Completions 请求
        LLM-->>Graph: 模型回答或工具调用
        Graph->>DB: 保存检查点和工具事件
        Graph-->>Worker: Agent 结果
        Worker->>DB: 更新任务结果和 SUCCESS 状态
        Client->>API: GET /tasks/{task_id}
        API->>DB: 查询业务任务
        DB-->>API: 状态和结果
        API-->>Client: 任务状态响应
    else 队列不可用
        API->>DB: 标记 ENQUEUE_FAILED
        API-->>Client: 503 队列暂不可用
    end
```

## 状态与持久化边界

- `task_id` 是单轮任务 ID；`thread_id` 是会话及 LangGraph 状态的关联键；LangGraph 的 `checkpoint_id` 标识具体检查点。三者不可互换。
- 业务任务状态保存在 PostgreSQL，Celery 状态保存在 Redis Result Backend；查询 `/tasks/{task_id}` 和 `/tasks/{task_id}/celery` 得到的是不同状态来源。
- 会话的 `sequence_no` 用于串行化同一会话的任务。任务记录先写入数据库，再投递 Celery；这两个操作当前不是原子事务，进程在其间退出可能留下排队任务。
- Celery 使用晚确认；Worker 丢失时消息可能重新投递。已完成任务会由业务状态和检查点识别，但执行到检查点之间的外部副作用仍可能重复，需由副作用实现方保证幂等。
- 多轮记忆由 LangGraph 状态维护；达到 `MEMORY_SUMMARIZE_EVERY_TURNS` 后，模型生成新摘要并替换活跃历史。历史任务和旧检查点不会因此物理删除。

## 部署与安全边界

- API 默认由 Uvicorn 运行在 `127.0.0.1:8000`；Worker 单独启动。Docker Compose 提供 Redis 和 PostgreSQL。
- 当前没有 API 身份认证、授权或 TLS。README 将此配置限定为本机使用，不应将服务端口暴露到网络。
- 提交内容和工具调用数据保存在 PostgreSQL；请求内容及会话上下文会发送至配置的模型服务商。部署前应确认隐私要求，并配置鉴权、租户隔离、传输加密、密钥管理和数据保留策略。

## 源码入口

- [API 与请求模型](../app/main.py)
- [Agent 图、模型请求与工具](../app/agent.py)
- [Celery 任务执行](../app/tasks.py)
- [业务数据与会话顺序](../app/db.py)
- [Celery Broker / Result Backend 配置](../app/celery_app.py)
- [运行配置](../app/config.py)
