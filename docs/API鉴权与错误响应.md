---
title: API鉴权与错误响应
owner: lemma42796
last_updated: 2026-12-24
purpose: 说明接口访问条件及错误格式。
---

# API鉴权与错误响应

- 业务接口使用 `Authorization: Bearer <token>`。开发环境可用 `X-User-Id` 兜底。健康检查、注册和登录可匿名调用。
- JSON 请求与响应字段以开发环境 `/v1/docs` 和 `/v1/openapi.json` 为准。HTTP 错误由全局处理器转为 Problem+JSON。
