# jobcopilot-api

FastAPI backend. See [系统架构与模块边界](../../docs/系统架构与模块边界.md) for architecture.

## Local dev

```bash
uv sync
uv run uvicorn jobcopilot_api.main:app --reload --port 8000
curl http://localhost:8000/v1/health
```
