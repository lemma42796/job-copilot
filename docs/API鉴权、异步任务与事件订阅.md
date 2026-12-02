---
title: API鉴权、异步任务与事件订阅
owner: lemma42796
last_updated: 2026-11-30
purpose: 记录API鉴权、异步任务与事件订阅。
---

# API鉴权、异步任务与事件订阅

服务入口包括健康检查、鉴权、任务、笔记、面试与 JD 分析。端点清单与字段以 router、Pydantic schema 和 OpenAPI 为准,本文不复制。统一约束:

- 普通端点使用 JSON;错误由全局 handler 转为 Problem+JSON。
- 慢链路使用 `text/event-stream`。
- SSE 失败也要发送 `error` 后再发送 `done {ok:false}`;正常链路以 `done {ok:true}` 收尾。
- `started` 必须在资源落库并获得稳定 id 后发送。
- 列表使用 cursor + limit;limit 上限由对应 schema / router 定义。
- 除 `/v1/health` 与 `/api/auth/register` / `/api/auth/login` 外,所有端点需要 `Authorization: Bearer <token>`;`X-User-Id` 兜底只在 `JOBCOPILOT_ENV=dev` 下接受。
- 会调用 LLM 的长任务返回 **202 + job_id**,进度经 `GET /api/jobs/{id}/stream` 订阅;订阅带 `after_seq` 支持断线续读。SSE 的 `error` / `done` 契约不变,只是事件源从进程内内存换成 `job_events` 表。
- 待执行任务超过水位返回 503 + `Retry-After`;上游连续 429 触发熔断,同样是 503 + `Retry-After`,两者用响应体 `code` 区分。

## 投递与恢复

任务先写入 jobs 表，再向 RabbitMQ 发布任务 ID。收到发布确认后记录 published_at，后台补发尚未确认的排队任务。worker 按消息 ID 领取 queued 任务。消息处理异常时有限退避；需要核查的消息先发往死信队列，再确认原消息。若进程在 running 期间中断，重投不会自动重跑已经开始的业务，避免再次调用模型或扣费。超期任务由回收器处理。
