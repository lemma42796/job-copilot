# JobCopilot

> 本地优先的 AI 求职准备工作台。把目标岗位、简历和 Markdown 笔记放进同一个项目，制定复习计划并练习面试。

[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Stack](https://img.shields.io/badge/stack-FastAPI%20%2B%20Next.js%20%2B%20Postgres-2f6fef)](#架构)
[![LLM](https://img.shields.io/badge/LLM-Qwen%20%40%20DashScope-1f7ae0)](docs/开发环境启动与配置.md#配置)

---

## 概览

JobCopilot 面向正在准备软件工程岗位的计算机学习者和开发者。

一个项目可以关联多份目标岗位和一份当前简历，并保存自己的 Markdown 笔记和会话。模型结合这些资料做简历分析、备考咨询和复习规划。模拟面试逐题进行，结束后结合本场作答给出评分和复习建议。

## 功能特性

### 备考与模拟面试

| 功能 | 说明 |
|------|------|
| 目标岗位与简历 | 粘贴 JD 或在对话中发岗位截图并要求保存。选定目标岗位后，可以设置面试日期和优先岗位，并关联简历 |
| 按需查找笔记 | 模型可以在当前项目里按文件名筛选、分页查找，也可以直接搜正文关键词。找到笔记后按需读取正文或小节，还可以在指定文件或小节内做语义搜索 |
| 项目记忆 | 将岗位要求、复习计划和学习进度保存在项目的 Markdown 文件中，后续对话可以接着使用 |
| 模拟面试 | 在对话中开始面试，逐题作答。结束后查看带作答引用的评分和复习建议 |
| 多会话与恢复 | 同一个项目可以有多个会话。回复可暂停和恢复，工具调用和结果可在会话日志中查看 |

### 工程能力

| 功能 | 说明 |
|------|------|
| 本地优先 | Docker Compose 启动 Postgres、RabbitMQ、API、worker、Web、Caddy 和可选 Langfuse |
| 账号隔离与计费 | 按账号限制资料访问。调用模型前检查余额，调用后按实际成本扣费 |
| 异步执行 | 项目对话和笔记索引由独立 worker 执行 |
| 可观测 | 记录 `trace_id`、模型调用、token 用量和成本，可选接入 Langfuse |

完整请求与响应契约见开发环境的 `/v1/docs` 和 `/v1/openapi.json`。跨接口约束见 [API鉴权与错误响应](docs/API鉴权与错误响应.md)、[项目对话任务与流式恢复](docs/项目对话任务与流式恢复.md)、[项目任务投递与RabbitMQ高可用](docs/项目任务投递与RabbitMQ高可用.md)。

## 快速开始

[启动与配置](docs/开发环境启动与配置.md)包含 Compose、本机开发、环境变量和手动验证命令。

## 使用方式

1. 打开 `http://localhost:3000`，登录后新建项目。
2. 打开「项目资料」，添加并选中目标岗位，上传简历和 Markdown 笔记。
3. 回到会话，选择「备考咨询」「简历分析」或「制定复习计划」。也可以直接问「我的笔记里哪篇讲 MySQL 的 MVCC？」
4. 在会话里说「开始模拟面试」，逐题作答。准备结束时说「结束面试」，查看评分和复习建议。

## 架构

Web 通过 REST API 访问 FastAPI。PostgreSQL 保存项目资料、会话和工具日志，RabbitMQ 将对话回合投递给独立 worker。详见 [系统架构与模块边界](docs/系统架构与模块边界.md)。

### 项目结构

```text
apps/
  api/              FastAPI backend, agents, services, models, migrations
  web/              Next.js frontend
packages/
  schemas/          shared TypeScript schemas
docs/               状态、任务、技术架构文档
loadtest/           k6 压测脚本(手动跑,不进 CI)
evals/              评测规范、dataset 与运行报告
docker/             Dockerfiles and service config
test-notes/         local dogfood notes and recall output
```

## 限制与非目标

- 项目面向单机部署。
- 项目明确不做简历生成、简历定制、投递追踪。
- 测试、lint、typecheck、build 和评测由维护者手动运行。

## 文档导航

| 文档 | 用途 |
|------|------|
| [`docs/项目进度与验证边界.md`](docs/项目进度与验证边界.md) | 项目已经实现、已经验证的最新状态 |
| [`docs/开发待办与验收条件.md`](docs/开发待办与验收条件.md) | 当前任务和仍计划执行的未完成任务 |
| [`docs/TECH_DESIGN.md`](docs/TECH_DESIGN.md) | 技术架构、模块边界、数据流和稳定约束 |
| [`evals/评测规范与组件索引.md`](evals/评测规范与组件索引.md) | 评测通用规范及各组件评测入口 |

## 贡献

欢迎 issue 和聚焦的 pull request。比较适合的贡献类型:

- README、文档、onboarding 改进。
- 有清晰复现路径的 bug fix。
- 备考和模拟面试相关改进。
- 让手动验证路径更清楚的开发体验改进。

请保持改动聚焦,并说明你做过哪些手动验证。

## 许可证与致谢

[MIT](LICENSE)

- 阿里云百炼 / DashScope / Qwen
- LangGraph、FastAPI、Next.js、pgvector、SQLAlchemy、Tailwind CSS、Langfuse 和开源社区

---

## English Summary

JobCopilot is a local-first AI job-preparation workspace for CS learners and developers.

Each project brings together target job descriptions, a resume, Markdown notes, and conversations. The AI model can find notes by filename or keyword, read relevant sections, and help you plan your preparation or run a mock interview.

The project is intentionally local-first, with per-user accounts and billing, manual validation gates, and a clear non-goal list around resume generation, application tracking, and SaaS expansion.
