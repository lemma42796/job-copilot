---
title: Agent职责与模型调用约束
owner: lemma42796
last_updated: 2026-11-30
purpose: 记录Agent职责与模型调用约束。
---

# Agent职责与模型调用约束

| 组件 | 职责 | 关键边界 |
|------|------|----------|
| QueryRewriter | 生成可检索改写和权重 | 保留原始实体与否定条件 |
| QuizGenerator | 基于 final context 出题和采分点 | 只能引用本次 context |
| AnswerJudge | 输出三层 label / evidence / coach message | Python 算分;必要时受控查笔记 |
| InterviewCoach | 状态机分支、纠偏、恢复和总结 | 不是自由多 Agent 对话 |
| JdParser | 单 JD 结构化抽取 | 找不到的信息留空,不补全 |
| JdAggregator | 多 JD 技术栈合并、学习路径 | LLM 合并,Python 重算频次 |

Prompt 和模型规则:

- 当前文本 Agent 统一使用 `qwen3.8-flash`;temperature 由具体 Agent 显式配置。
- thinking 默认开启,力度为 `reasoning_effort=medium`(思维链预算 16384 token),三个 tier 一致。上游要求 `reasoning_effort` 与 `thinking_budget` 不可同设,故全仓只下发前者。例外:AnswerJudge 在强制指定工具的轮次单独关闭 thinking,因为上游不支持思考模式下强制调用某个工具。
- prompt 修改必须 bump version;启动时从仓库 prompt 资产同步到 `prompt_versions`。
- 应用层 response cache 缓完整请求 / 响应;query embedding eval 默认 cache-only。缓存键包含 `user_id`,**跨用户不共享** —— 缓存的 `request` 里是用户原始输入(笔记片段、query),跨用户复用等于内容泄露。语义近似缓存(`llm/semantic_cache.py`)同样按用户隔离,默认关闭。
- Context Cache 只优化 provider 计算和计费,不是会话记忆,当前显式模式默认关闭。
- Langfuse 环境变量必须在 import routers / agents / llm 前完成镜像。
- 文本 LLM Provider 调用必须通过共享 admission gate,避免各 Agent 各自设置互不相干的并发上限。
- embeddings 和 rerank 不在 OpenAI auto-instrument 覆盖范围,需要显式 generation trace。

## 调用观测

- `llm_calls` 记录 feature、model、thinking、tokens、cost、latency、success、trace 和关联实体。
- Langfuse public key 为空时进入 noop;CLI / eval 脚本仍需显式管理 SDK 生命周期。
- 缓存命中不占文本生成并发额度。实际 provider 调用及其重试共用额度。
