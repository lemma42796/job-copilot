"""按持久化调用位置回放，按资料版本复用成功读取。"""
import json
from hashlib import sha256
from time import monotonic

from fastapi import HTTPException

from jobcopilot_api.services import project_search
from jobcopilot_api.services.project_tools import model_result

PAID = {"rag_search", "web_search"}
READS = {"list_files", "read_section", "search_notes", *PAID}


def digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class ToolCalls:
    def __init__(self, db, run):
        self.db = db
        self.run = run
        self.cache = {}
        self.cursors = {}
        self.blocked = {}
        self.failed_queries = {}

    async def execute(self, step, index, call, req, perform, view, preview):
        run, db = self.run, self.db
        name = call["function"]["name"]
        args = req.model_dump(mode="json")
        identity = {"tool": name, "call_id": call["id"], "digest": digest(args)}
        key = f"tool:{step}:{index}"
        first = run.steps.get(key + ":attempt:1")
        if (first is not None and first.get("identity") != identity) or (key in run.steps and first is None):
            raise HTTPException(409, "工具调用记录不匹配，请重新发送")
        revision = await project_search.check_owner(db, run.project_id, run.owner)
        version = None if name == "web_search" else [revision, view]
        if key in run.steps:
            version = first["version"]
        signature = (name, identity["digest"])
        cache_key = (*signature, digest(version))
        cursor = "after" if name == "list_files" else "offset"
        scope = digest([name, {k: v for k, v in args.items() if k not in (cursor, "limit")}])
        position = args.get(cursor)
        details = {"tool": name, "call_id": call["id"], "arguments": args}

        async def started():
            return {"identity": identity, "version": version}

        async def invoke():
            attempt = 2 if first is not None else 1
            if first is not None and name in PAID:
                return {"code": "settlement_unknown", "error": "上次请求结果未知，停止调用，待核对费用"}
            if first is not None and first["version"] != version:
                return {"code": "version_conflict", "error": "中断期间资料已变化，请重新定位"}
            attempt_key = f"{key}:attempt:{attempt}"
            if attempt_key in run.steps:
                return {"code": "interrupted", "error": "连续中断，请停止该操作"}
            await run.step(db, attempt_key, "tool_started", started, details={**details, "attempt": attempt})
            if position and self.cursors.get((scope, position), version) != version:
                return {"code": "version_conflict", "error": "资料已变化，请从第一页重新定位"}
            if cache_key in self.cache:
                if revision != await project_search.check_owner(db, run.project_id, run.owner):
                    return {"code": "version_conflict", "error": "资料已变化，请重新定位"}
                details["reused"] = True
                return self.cache[cache_key]
            if cache_key in self.failed_queries:
                return self.failed_queries[cache_key]
            if name in self.blocked:
                return self.blocked[name]
            run.preview.set_tool(preview, "running")
            start = monotonic()
            try:
                result = await perform(req)
                details["execution_ms"] = round((monotonic() - start) * 1000)
                if name in READS - {"web_search"}:
                    if revision != await project_search.check_owner(db, run.project_id, run.owner):
                        result = {"code": "version_conflict", "error": "资料已变化，请重新定位"}
            except HTTPException as exc:
                run.preview.set_tool(preview, "failed")
                if name == "rag_search" and exc.status_code == 409:
                    return {"code": "version_conflict", "error": "检索期间资料已变化，请重新定位"}
                raise
            except Exception:
                run.preview.set_tool(preview, "failed")
                raise
            status = result.get("vector_status", result.get("status", "ready"))
            state = "indexing" if status == "indexing" else (
                "failed" if "error" in result or status != "ready" else "completed")
            run.preview.set_tool(preview, state)
            return result

        raw = await run.step(db, key, "tool_result", invoke, details=details)
        status = raw.get("vector_status", raw.get("status", "ready"))
        if raw.get("code") in ("settlement_unknown", "service_unavailable") or status == "insufficient_balance":
            self.blocked[name] = {"code": "blocked", "error": "本轮停止该付费工具，请使用已有资料"}
        if name in READS and "error" not in raw and status == "ready":
            self.cache[cache_key] = raw
        elif raw.get("code") == "insufficient_sources" or status == "unavailable":
            self.failed_queries[cache_key] = {"code": "no_retry", "error": "本轮该请求未核实，请换用已有资料"}
        output = model_result(name, raw)
        if next_position := output.get("next_" + cursor):
            self.cursors[scope, next_position] = version
        return digest([identity["digest"], version]), output
