# JobCopilot

**简体中文** · [English](README.en.md) · [AGPL-3.0-only](LICENSE)

本地优先的 AI 求职准备工作台。结合目标岗位、简历和 Markdown 笔记制定复习计划，逐题模拟面试，引用实际回答给出评分和复习建议。

## 四高架构与实测结果

单机多实例测试，对话使用模拟模型。混合负载固定为 2 个 API 和 2 个 Worker，故障演练与自动扩缩容分开测试。

| 目标 | 设计 | 实测结果 |
| --- | --- | --- |
| 高并发 | Nginx 分流，RabbitMQ 异步投递 | 40 路对话叠加 12 路文档列表查询，**40/40** 个对话完成，50 秒内 **46,273** 次查询零失败。 |
| 高性能 | API 与 Worker 分离，非计费日志批量写入 | 文档列表 **925.46 请求/秒**，P95 **23.79 ms**。PostgreSQL 同步集群批量提交 P95 **15.26 ms**。 |
| 高可用 | RabbitMQ 仲裁队列，PostgreSQL 自动切主 | 停掉一个 RabbitMQ 节点后，**120/120** 个任务完成。数据库切主期间，**800** 个已发布的缓存统计和日志事件无遗漏、无重复。 |
| 高扩展性 | Kubernetes HPA 按 API CPU 利用率、Worker 队列深度独立扩缩容 | 分别施压时，受压服务从 **2 扩至 4** 个副本，另一服务保持 2 个。降载 420 秒后均回到 2 个。 |

零失败结果仅适用于固定副本复测。HPA 混合负载曾有 345 次文档列表请求失败，未复测。未验证跨主机容灾和生产环境性能。

## 核心架构

```mermaid
flowchart TD
    Web["Next.js"] <-->|REST / SSE| Nginx <--> API["FastAPI"]
    API <-->|项目与任务| DB[("PostgreSQL + pgvector")]
    DB <-->|待投递任务与结果| Worker
    Worker <-->|发布与消费任务 ID| RabbitMQ
    Worker <-->|文本生成与向量化| Model["百炼 / Qwen"]
    Worker <-->|项目对话| DeepSeek["DeepSeek V4.1 Flash"]
    Worker -->|快照与增量| Redis["Redis Streams"]
    Redis -->|断线续读| API
```

## 快速开始

首次安装需 Docker Compose v2 和[百炼 API Key](https://bailian.console.aliyun.com/)。默认模型调用会将相关资料发送至百炼。配置可选的 `JOBCOPILOT_DEEPSEEK_API_KEY` 后可在项目对话中选择 DeepSeek V4.1 Flash。选择后，本轮生成所需的项目资料、历史和图片会发送至 DeepSeek，向量化和精排仍使用百炼。

从 `0041` 升级时，先按下方步骤构建镜像并执行迁移 `0042`，再启动新版服务。迁移允许暂停后在同一会话另发新消息。

> **旧版本升级**：迁移 `0039` 会永久删除 `jobs` 和 `job_events` 表。升级前先备份数据库，确认客户端已停用旧任务接口，停止旧生产者，用旧版 Worker 排空任务并归档死信，再停止旧 Worker。

```bash
git clone https://github.com/lemma42796/job-copilot.git
cd job-copilot
cp .env.example .env
```

在 `.env` 中填入 `DASHSCOPE_API_KEY`，再初始化数据库并启动服务。

```bash
docker compose build api worker web
docker compose up -d --wait postgres
docker compose run --rm --no-deps -w /app/apps/api api alembic upgrade head
docker compose up -d
```

日常启动可在项目根目录执行 `./start.sh`，更新代码后用 `./start.sh --build` 重建镜像。macOS 下脚本按当前用户名读取登录钥匙串中的 `JobCopilot.JOBCOPILOT_DASHSCOPE_API_KEY` 和可选的 `JobCopilot.DEEPSEEK_API_KEY`、`JobCopilot.JOBCOPILOT_LANGFUSE_PUBLIC_KEY`、`JobCopilot.JOBCOPILOT_LANGFUSE_SECRET_KEY`。只使用 `.env` 时直接运行 `docker compose up -d`。

打开[工作台](http://localhost:3000/login)注册并新建项目，直接发送「帮我制定一个七天 Redis 复习计划」或「开始模拟面试」。岗位、简历和笔记按需添加。聊天框的「上传到项目」会把 PDF、DOCX、TXT 或 Markdown 的文字保存为项目资料，并把文件名加入输入框。

## 许可证

Copyright (c) 2026 lemma42796

JobCopilot 采用 [GNU Affero 通用公共许可证第 3 版](LICENSE)（仅限第 3 版）。
