# API 接口

HTTP API 由 FastAPI 提供，支持普通异步任务提交/轮询和 AG-UI Server-Sent Events（SSE）。任务模式为通用问答 `chat` 或合同审查 `contract`；接口当前没有版本前缀。

## 基本信息

| 项目 | 说明 |
|---|---|
| 本地地址 | `http://127.0.0.1:8000` |
| 请求格式 | JSON（除静态资源和 SSE 响应外） |
| OpenAPI / Swagger UI | `/openapi.json` / `/docs` |
| 健康检查 | `GET /health` |
| 安全 | 当前无身份认证、授权或 TLS；仅建议本机访问。 |

## 服务目录

| 服务 | 端口 | 类型 | 用途 |
|---|---:|---|---|
| FastAPI API | 8000 | API 层 | 任务/会话 HTTP API、AG-UI SSE、Swagger 和静态工作台。 |
| Celery Worker | 无入站 HTTP 端口 | 业务执行 | 从 Redis 消费任务，执行 LangGraph Agent 工作流。 |
| Redis | 6379 | 基础设施 | Celery Broker 和 Result Backend（使用不同逻辑库）。 |
| PostgreSQL | 5432 | 基础设施 | 持久化会话、任务、工具事件和 LangGraph Checkpoint。 |
| OpenAI 兼容模型服务 | 由 `LLM_BASE_URL` 指定 | 外部服务 | 提供 Chat Completions 与工具调用能力。 |

## API 清单

| 方法 | 路径 | 用途 | 成功响应 |
|---|---|---|---|
| `GET` | `/` | 获取 Web 工作台 HTML（不列入 OpenAPI schema）。 | `200` HTML |
| `GET` | `/health` | API 存活检查。 | `200 {"status":"ok"}` |
| `GET` | `/sessions` | 按最近任务更新时间列出会话摘要。 | `200` 会话数组 |
| `GET` | `/sessions/{thread_id}` | 获取会话、该会话任务、工具事件及 LangGraph 记忆摘要。 | `200` 会话详情 |
| `POST` | `/tasks` | 创建异步任务；成功后使用 task ID 查询。 | `202` 任务标识 |
| `GET` | `/tasks/{task_id}` | 获取 PostgreSQL 中的业务任务状态、进度及结果。 | `200` 任务对象 |
| `GET` | `/tasks/{task_id}/celery` | 获取 Celery Result Backend 状态。 | `200` Celery 状态对象 |
| `POST` | `/ag-ui` | 接收 AG-UI RunAgentInput；登记后台任务并返回 SSE。 | `200 text/event-stream` |
| `GET` | `/assets/{path}` | 获取 Web 工作台静态资源。 | 静态文件响应 |

FastAPI 另提供 Swagger UI `/docs`、ReDoc `/redoc` 和 OpenAPI JSON `/openapi.json`。

## 管理与可观测性接口

| 服务 | 接口 | 自定义指标 |
|---|---|---|
| FastAPI API | `GET /health`、`GET /docs`、`GET /redoc`、`GET /openapi.json` | 未发现自定义指标或 Prometheus 导出端点。 |

## 创建任务：`POST /tasks`

请求体使用 `SubmitRequest`：

| 字段 | 类型 | 必需 | 约束 / 默认值 |
|---|---|---:|---|
| `mode` | `string` | 是 | `chat` 或 `contract` |
| `message` | `string` | 是 | 1–100,000 字符；`contract_text` 可作为兼容别名 |
| `thread_id` | `string \| null` | 否 | 不提供时创建新会话；提供时继续既有会话；长度 1–128 |
| `auto_split` | `boolean` | 否 | 默认 `false` |

## DTO 与数据契约

- `SubmitRequest`：普通异步任务请求模型；Pydantic 模型可变，`mode` 为必填，`message` 可用 `contract_text` 作为输入别名。
- `AGUIInput`：AG-UI 请求模型，拒绝未声明字段；`AGUIOptions` 包含可选的 `mode` 和 `auto_split`，同样拒绝额外字段。
- 普通任务创建响应包含 `task_id`、`thread_id`、`status` 和 `status_url`；任务结果以 JSON 返回。
- AG-UI 的事件内容为 JSON 编码的 SSE；这是事件流响应，不是 JSON 文档响应。
- `agent_sessions`、`agent_tasks` 和 `agent_tool_events` 是服务端持久化模型，不作为输入 DTO；具体字段以任务/会话查询响应为准。
- 未发现独立的 OpenAPI 文件、Protobuf 或 GraphQL schema；FastAPI 根据路由和 Pydantic 请求模型生成 OpenAPI 文档。接口 JSON 使用 FastAPI/Pydantic 默认序列化。

请求示例：

```json
{
  "mode": "chat",
  "message": "请简洁地回答。",
  "auto_split": false
}
```

成功响应（HTTP `202 Accepted`）：

```json
{
  "task_id": "单轮任务 ID",
  "thread_id": "会话 ID",
  "status": "QUEUED",
  "status_url": "/tasks/单轮任务 ID"
}
```

同一 `thread_id` 的 `mode` 创建后不可更改。提交到已有会话时可立即返回，Worker 按会话任务顺序执行。

## AG-UI：`POST /ag-ui`

请求使用 AG-UI `RunAgentInput` 的受限子集。接口只接受最后一条消息为非空纯文本用户消息；客户端提供的工具、上下文、非空状态、恢复请求及嵌套运行不受支持。

请求示例：

```json
{
  "threadId": "session-123",
  "runId": "run-456",
  "messages": [
    {"id": "message-1", "role": "user", "content": "你好"}
  ],
  "forwardedProps": {
    "mode": "chat",
    "auto_split": false
  }
}
```

| 字段 | 类型 | 必需 | 约束 / 默认值 |
|---|---|---:|---|
| `threadId` | `string` | 是 | 会话 ID，长度 1–128；同会话沿用此 ID |
| `runId` | `string` | 是 | 任务 ID，长度 1–128；重复使用返回 `409` |
| `messages` | `array` | 是 | 最后一项必须是 `role: "user"` 且 `content` 为非空文本，最多 100,000 字符 |
| `forwardedProps.mode` | `string` | 否 | `chat` 或 `contract`，默认 `chat`；会话模式不可变 |
| `forwardedProps.auto_split` | `boolean` | 否 | 默认 `false` |

流事件顺序：`RUN_STARTED`、零个或多个 `CUSTOM` 状态事件、回答消息事件以及 `RUN_FINISHED`；任务错误以 `RUN_ERROR` 结束。状态事件名称为 `loopharbor.task_status`；合同模式还会发出 `loopharbor.contract_result` 自定义事件，值为合同结果对象。

回答由 `TEXT_MESSAGE_START`、`TEXT_MESSAGE_CONTENT`、`TEXT_MESSAGE_END` 组成。模型不是逐 token 流式生成；回答在任务完成后一次性发送。服务端每 2 秒轮询任务状态，每 5 次轮询发送一次 SSE keepalive。断开 SSE 不会取消后台任务，也不能从流中恢复；可使用 `runId` 查询 `/tasks/{task_id}`。

AG-UI 历史上下文以服务端数据库和 LangGraph Checkpoint 为准；较早的 `messages` 不会导入服务端记忆。`protocolVersion` 等未明确支持的字段不构成额外功能保证。

## 查询任务与会话

### `GET /tasks/{task_id}`

返回业务任务记录，包含 `task_id`、`thread_id`、`status`、`progress`、`current_step`、`result_json`、`error`、`created_at` 和 `updated_at`。状态包括 `QUEUED`、`RUNNING`、`SUCCESS`、`FAILURE`、`ENQUEUE_FAILED` 和 `RETRYABLE`。未知 ID 返回 `404`。

成功时的 `result_json`：

```json
{
  "thread_id": "会话 ID",
  "mode": "chat",
  "answer": "回答文本",
  "risks": [],
  "report": "回答文本"
}
```

问答结果包含 `answer`，并为兼容性保留相同内容的 `report`；合同结果包含 `report` 和字符串数组 `risks`，`answer` 为空字符串。

### `GET /tasks/{task_id}/celery`

返回 `task_id`、`celery_state` 和 `celery_result`。只有 Celery 状态成功时 `celery_result` 才非空。该接口反映 Celery 后端，不替代 PostgreSQL 的业务状态。

### `GET /sessions` 与 `GET /sessions/{thread_id}`

会话列表项包含 `thread_id`、固定 `mode`、任务数、首条消息摘要、最近任务状态和更新时间。会话详情还包含有序任务记录、关联工具事件及 `memory`（摘要、活跃轮数和摘要阈值）；未知会话返回 `404`。详情中的任务输入、模型结果和工具参数/输出可能包含敏感内容。

## 错误响应

| HTTP 状态 | 场景 |
|---|---|
| `404` | 查询不存在的会话或任务；向不存在的 `thread_id` 提交任务。 |
| `409` | 对话模式与既有会话不符；任务 ID 重复。 |
| `422` | 请求体校验失败；AG-UI 请求包含不支持的输入。 |
| `503` | Celery 队列投递失败；业务任务会标记为 `ENQUEUE_FAILED`。 |

FastAPI 对请求校验错误返回标准 `422` 格式。AG-UI 任务执行期间的业务失败通过 SSE `RUN_ERROR` 事件报告；连接建立后的任务失败不等同于 SSE HTTP 状态码。

## 通信与执行约定

- API 到客户端使用同步 HTTP；`POST /tasks` 和 `POST /ag-ui` 在任务登记并投递后返回，模型执行由 Celery Worker 异步完成。
- Worker 到模型服务使用 OpenAI 兼容 Chat Completions HTTP API，Bearer Token 鉴权，单次请求超时 60 秒；未配置、请求失败或响应格式无效会使业务任务失败，不会降级到本地模型。
- Agent 可调用 Worker 本地 `calculate` 和 `current_time` 工具。启用自动拆分时，子任务数量不设上限，但最多并发执行 4 个；它们不是独立 Celery 任务，任一失败会导致整轮失败。
- 任务登记与 Celery 投递非原子操作；Worker 晚确认和进程丢失可能导致任务重投。模型调用没有配置熔断器；同会话顺序由数据库序号、会话锁和延迟重试实现。
- 没有服务发现或 API Gateway；模型服务地址通过配置指定。
- API 无登录鉴权、角色授权或 TLS；按本机服务运行，勿暴露到不可信网络。用户内容会发送至所配置的模型服务商。

## 服务技术矩阵

| 服务 | Web | 数据访问 | 服务发现 | Gateway | 健康/管理 | 缓存 | 指标导出 |
|---|---|---|---|---|---|---|---|
| FastAPI API | FastAPI（同步路由） | PostgreSQL / psycopg | 无 | 无 | `/health`、FastAPI 文档 | 无 | 未发现 |
| Celery Worker | 无 | PostgreSQL / psycopg、LangGraph Checkpointer | 无 | 无 | Celery 状态 | 无 | 未发现 |
| Redis | 无 | Celery 消息与结果存储 | 无 | 无 | Redis 容器健康检查 | 不承担应用缓存 | 未发现 |
| PostgreSQL | 无 | PostgreSQL | 无 | 无 | 数据库容器健康检查 | 无 | 未发现 |
| 模型服务 | OpenAI 兼容 Chat Completions | 外部服务 | 固定配置 URL | 无 | 由提供方负责 | 未知 | 未知 |

## 源码与相关文档

- [路由与请求模型](../app/main.py)
- [任务结果和 Worker 执行](../app/tasks.py)
- [Agent、模型调用和工具定义](../app/agent.py)
- [会话及任务数据结构](../app/db.py)
- [系统架构](system-architecture.md)
- [README 使用说明](../README.md)

## 服务通信时序

<!-- mermaid-checked: every participant uses `participant Id as "Label"`, no \n in aliases/messages/notes, every alt/opt/loop closed by end, no `:` inside any alias -->
```mermaid
sequenceDiagram
    participant Client as "客户端"
    participant API as "FastAPI"
    participant DB as "PostgreSQL"
    participant Queue as "Redis Broker"
    participant Worker as "Celery Worker"
    participant Graph as "LangGraph"
    participant Model as "模型服务"

    Client->>API: POST /tasks
    API->>DB: 登记任务和会话顺序
    API->>Queue: 投递后台任务
    alt 投递成功
        API-->>Client: 202 task_id 和 thread_id
        Queue->>Worker: 交付任务
        Worker->>DB: 锁定会话并检查前序任务
        Worker->>Graph: 以 thread_id 执行工作流
        Graph->>DB: 读取检查点和记忆
        Graph->>Model: Chat Completions 请求
        Model-->>Graph: 回答或工具调用
        Graph->>DB: 持久化状态和工具事件
        Graph-->>Worker: 返回 Agent 结果
        Worker->>DB: 更新任务结果和 SUCCESS 状态
        Client->>API: GET /tasks/{task_id}
        API->>DB: 查询任务状态和结果
        DB-->>API: 业务任务记录
        API-->>Client: 返回任务结果
    else 队列不可用
        API->>DB: 更新 ENQUEUE_FAILED
        API-->>Client: 503 队列暂不可用
    end
```
