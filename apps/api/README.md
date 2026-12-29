# jobcopilot-api

FastAPI backend. See [the project overview](../../README.md) for architecture.

## Local dev

```bash
uv sync
uv run uvicorn jobcopilot_api.main:app --reload --port 8000
curl http://localhost:8000/v1/health
```
