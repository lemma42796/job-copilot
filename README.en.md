# JobCopilot

[简体中文](README.md) · **English** · [AGPL-3.0-only](LICENSE)

A local-first AI workspace for technical interview prep. Build a study plan from job descriptions, your resume, and Markdown notes. Practice one question at a time and get scores and study suggestions backed by quotes from your answers.

## Architecture goals and benchmark results

Tests ran on a single host with multiple service replicas and a simulated model. The mixed workload used two API replicas and two workers. Failover and autoscaling were tested separately.

| Goal | Design | Measured result |
| --- | --- | --- |
| Concurrency | Nginx load balancing and asynchronous delivery via RabbitMQ | With 40 concurrent chats and 12 document-list clients, **40/40** chats completed and all **46,273** list requests succeeded over 50 seconds. |
| Performance | Separate API and worker services, batched writes for non-billable logs | Document listing reached **925.46 requests/s** at **23.79 ms** p95. PostgreSQL batch commits took **15.26 ms** at p95 with synchronous replication. |
| Availability | RabbitMQ quorum queues and automatic PostgreSQL failover | **120/120** tasks completed with one RabbitMQ node stopped. All **800** published cache and log events were recorded without gaps or duplicates during database failover. |
| Scalability | Kubernetes HPA tracks API CPU utilization and worker queue depth independently | Under separate loads, each service scaled from **2 to 4** replicas while the other stayed at 2. Both returned to 2 within 420 seconds of load reduction. |

Only the fixed-replica retest recorded zero failures. The mixed workload with autoscaling had 345 failed document-list requests and was not rerun. Cross-host failover and production performance remain untested.

## System overview

```mermaid
flowchart TD
    Web["Next.js"] <-->|REST / SSE| Nginx <--> API["FastAPI"]
    API <-->|Projects and tasks| DB[("PostgreSQL + pgvector")]
    DB <-->|Pending tasks and results| Worker
    Worker <-->|Publish and consume task IDs| RabbitMQ
    Worker <-->|Generation and embeddings| Model["DashScope / Qwen"]
    Worker <-->|Project chat| DeepSeek["DeepSeek V4.1 Flash"]
    Worker -->|Snapshots and deltas| Redis["Redis Streams"]
    Redis -->|Resume from cursor| API
```

## Quick start

For a fresh install, use Docker Compose v2 and a [DashScope API key](https://bailian.console.aliyun.com/). By default, JobCopilot sends relevant project content to DashScope for model inference. Set `JOBCOPILOT_DEEPSEEK_API_KEY` to enable DeepSeek V4.1 Flash in project chat. Selecting it sends the relevant project content, history and images to DeepSeek for generation. Embeddings and reranking still use DashScope.

> **Upgrading an existing installation**
When upgrading from `0041`, build the images and run migration `0042` before starting the new services. This allows new messages after a pause in the same session.

> Migration `0039` permanently drops `jobs` and `job_events`. Back up the database, retire clients of the legacy jobs API, stop legacy producers, drain the queues with the old workers, archive dead letters, then stop those workers before migrating.

```bash
git clone https://github.com/lemma42796/job-copilot.git
cd job-copilot
cp .env.example .env
```

Set `DASHSCOPE_API_KEY` in `.env`, then initialize the database and start the services.

```bash
docker compose build api worker web
docker compose up -d --wait postgres
docker compose run --rm --no-deps -w /app/apps/api api alembic upgrade head
docker compose up -d
```

For routine startup, run `./start.sh` from the project root. Use `./start.sh --build` to rebuild after code changes. On macOS it reads `JobCopilot.JOBCOPILOT_DASHSCOPE_API_KEY`, optional `JobCopilot.DEEPSEEK_API_KEY` and the optional pair `JobCopilot.JOBCOPILOT_LANGFUSE_PUBLIC_KEY` and `JobCopilot.JOBCOPILOT_LANGFUSE_SECRET_KEY` from the current user's login keychain. For an environment configured solely through `.env`, run `docker compose up -d` directly.

[Register](http://localhost:3000/login) and create a project. Start chatting immediately. Roles, resumes and notes are optional. **上传到项目** in chat saves text from PDF, DOCX, TXT or Markdown files to the project and inserts the file name in the draft.

## License

Copyright (c) 2026 lemma42796

JobCopilot is licensed under the [GNU Affero General Public License, version 3 only](LICENSE).
