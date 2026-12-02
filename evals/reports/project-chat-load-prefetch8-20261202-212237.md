---
title: 2026-12-02 项目会话压测（Prefetch 8）
owner: lemma42796
last_updated: 2026-12-02
purpose: 记录 Prefetch 8 时的接口延迟、任务完成和排队情况。
---

# 2026-12-02 项目会话压测（Prefetch 8）

- 生成时间 `2026-12-02T21:22:37+08:00`。代码 `583bd03`。
- 数据集为 1,000 个合成用户，每人一个项目和一个已开始模拟面试的会话。每次提交使用独立会话，显式设置 `mode=answer`。
- 本机运行 4 个 Uvicorn 进程和 4 个独立 Worker，PostgreSQL 和 RabbitMQ 使用隔离容器。`JOBCOPILOT_JOB_WORKER_CONCURRENCY=8`，RabbitMQ 实测每个项目会话消费者的 Prefetch 为 8。每个任务调用一次固定延迟 2 秒的 stub，关闭模型缓存和语义缓存。

## 负载与结果

`GET /api/projects/{project}/sessions/{session}/turns/latest` 先单独以 200 RPS 跑 30 秒，再保持速率，同时向对应 `/turns` 提交 11 个任务/秒，持续 30 秒。停止提交后继续查询直到排空。

| 阶段 | 请求数 | P95 | P99 | 错误数 |
|---|---:|---:|---:|---:|
| 只读查询 | 6,000 | 4.79 ms | 55.83 ms | 0 |
| 混压查询 | 6,000 | 9.64 ms | 241.97 ms | 0 |
| 混压提交 | 330 | 20.06 ms | 102.74 ms | 0 |
| 排空阶段查询 | 939 | 4.34 ms | 6.75 ms | 0 |

- 330 个任务全部发布到 RabbitMQ 并成功完成，各产生一次未命中缓存的模型调用。
- 从入队到 Worker 开始执行，平均 0.513 秒，P95 0.963 秒。任务从入队到终态的 P95 为 3.040 秒。
- 每 0.5 秒采样，RabbitMQ 待消费峰值 0 条，数据库待执行峰值 12 条，执行中峰值 24 条。从最后一条任务入队到最后一条完成用时 2.107 秒。

## 证据边界

本轮采集了接口和后端任务事件。浏览器显示「正在生成回复…」的实测见 [Prefetch 16 报告](project-chat-load-prefetch16-20261202-213518.md)。保留校准 k6 阶段边界计数后的运行结果。压测完成后已清理专用进程和容器。

本机原始产物位于 `/private/tmp/jobcopilot-prefetch8.gvz0jpb9/`，包括 `k6-summary.json`、`results.json`、`queue.jsonl` 和 `rabbitmq-consumers.json`。
