"""项目内的原文读取、关键词搜索、记忆编辑和学习对话。"""
import json
from hashlib import sha256

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.infra.project_text_pool import ProjectTextPool
from jobcopilot_api.infra.prompts import LoadedPrompt
from jobcopilot_api.llm.tiers import ReasoningEffort, Tier
from jobcopilot_api.project_memory import GUIDE_NAME, PROJECT_GUIDE
from jobcopilot_api.services import project_search
from jobcopilot_api.services.project_context import fit_prompt, session_history
from jobcopilot_api.services.project_edits import apply_edits, commit_edits
from jobcopilot_api.services.project_jobs import JobDescription, attach_jobs
from jobcopilot_api.services.project_search import excerpt
from jobcopilot_api.services.project_sessions import add_event, rows, saved_turn
from jobcopilot_api.services.project_tools import registry
from jobcopilot_api.services.project_turn import TurnRun
from jobcopilot_api.settings import settings


TOOL_ATTEMPT_LIMIT = 2


def legacy_message(output, step):
    calls = []
    for name in ("read_section", "list_files", "search_notes", "semantic_search", "rag_search", "edits", "save_jobs"):
        args = output.get(name)
        if args is None:
            continue
        for arg in (args if isinstance(args, list) else [args]):
            calls.append({"id": f"legacy_{step}_{len(calls)}", "type": "function",
                          "function": {"name": name, "arguments": json.dumps(arg, ensure_ascii=False)}})
    message = {"role": "assistant", "content": output.get("reply", "")}
    if calls:
        message["tool_calls"] = calls
    return message


def tool_key(name, req):
    arguments = json.dumps(req.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    return f"tool:{name}:" + sha256(arguments.encode()).hexdigest()


async def respond(
    db: AsyncSession, run: TurnRun, message: str, prompt: LoadedPrompt, *,
    hint: str | None = None,
    reasoning_effort: ReasoningEffort | None = None, images: list[str] | None = None,
    text_pool: ProjectTextPool | None = None,
):
    project, owner = run.project_id, run.owner
    state = (await rows(db, """SELECT name, targets, resume_id FROM projects
        WHERE id=:p AND user_id=:u""", p=project, u=owner))[0]
    documents = await rows(db, """SELECT d.name,d.agent_writable,
        CASE WHEN d.name=:guide AND d.agent_writable THEN left(d.content, 2000) END AS guide
        """ + project_search.OWNED_DOCUMENTS + " ORDER BY d.id",
        project=project, owner=owner, guide=GUIDE_NAME)
    guide = next((d["guide"] for d in documents if d["name"] == GUIDE_NAME), None)
    # 旧模板包含已取消的固定流程，保留原文件供查阅，不作为本轮默认规则。
    if not guide or guide.startswith("# 项目文档使用规则"):
        guide = PROJECT_GUIDE
    names = [d["name"] for d in documents]
    writable = {d["name"] for d in documents if d["agent_writable"]}
    originals = {}

    async def load_original(name):
        if name in names and name not in originals:
            doc = await rows(db, "SELECT d.content " + project_search.OWNED_DOCUMENTS
                             + " AND d.name=:name", project=project, owner=owner, name=name)
            if not doc:
                raise HTTPException(409, "项目资料已更新，请重新发送")
            originals[name] = doc[0]["content"]

    async def read_section(req):
        if req.name in sources:
            return excerpt(sources[req.name], req)
        await load_original(req.name)
        return excerpt(originals[req.name], req) if req.name in originals else {"error": "找不到文件"}

    async def call_tool(name, req, perform, call_id):
        key = tool_key(name, req)
        details = {"tool": name, "call_id": call_id, "arguments": req.model_dump(mode="json")}

        async def started():
            return True

        async def invoke():
            # 只有结果尚未落盘的中断允许再试一次。先记录开始，进程重启后仍能计数。
            for attempt in range(1, TOOL_ATTEMPT_LIMIT + 1):
                attempt_key = f"{key}:attempt:{attempt}"
                if attempt_key not in run.steps:
                    await run.step(db, attempt_key, "tool_started", started,
                                   details={**details, "attempt": attempt})
                    break
            else:
                return {"error": "同参数的工具请求连续中断，请改用其他参数", "matches": []}
            await project_search.check_owner(db, project, owner)
            # Only actual invocations reach here. Replayed steps skip invoke entirely.
            tool = name
            if name == "read_section" and req.name in sources:
                tool = "read_resume" if req.name == "简历/当前" else "read_jd"
            run.preview.set_tool(tool, "running")
            try:
                output = await perform(req)
            except Exception:
                run.preview.set_tool(tool, "failed")
                raise
            state = "completed"
            if isinstance(output, dict):
                if output.get("status") == "indexing":
                    state = "indexing"
                elif "error" in output or output.get("status", "ready") != "ready":
                    state = "failed"
            run.preview.set_tool(tool, state)
            return output

        result = await run.step(db, key, "tool_result", invoke, details=details)
        if name == "read_section" and "text" in result:
            return {**result, "editable": req.name in writable}
        return result

    targets = {t["jd_id"]: t for t in state["targets"]}
    jds = []
    if targets:
        jds = await rows(db, """SELECT id, title, raw_text FROM jds WHERE user_id=:u
            AND deleted_at IS NULL AND id = ANY(CAST(:ids AS bigint[])) ORDER BY id""",
            u=owner, ids=list(targets))
    resume = []
    if state["resume_id"] is not None:
        resume = await rows(db, """SELECT content_md FROM resumes WHERE user_id=:u
            AND deleted_at IS NULL AND id=:id""", u=owner, id=state["resume_id"])
    history = await session_history(db, run)
    context = {"project_id": project, "project": state["name"], "request": message,
               "tools": [], "memory_guide": guide}
    run.continuation = history.continuation
    if hint:
        context["request_hint"] = hint
    if jds:
        context["jobs"] = [{**targets[j["id"]], "title": j["title"]} for j in jds]
    if names:
        context["files"] = [{"name": name, "editable": name in writable} for name in names[:50]]
        context["file_count"] = len(names)
    previous = await rows(db, """SELECT r.state, r.payload->>'content' AS content,
            e.data#>'{result,context_usage}' AS usage
        FROM project_turn_runs r LEFT JOIN project_session_events e
            ON e.run_id=r.id AND e.step_key='agent_decision:0'
        WHERE r.session_id=:session AND r.id<:run ORDER BY r.id DESC LIMIT 1""", session=run.session_id, run=run.id)
    if previous and previous[0]["state"] in ("paused", "interrupted"):
        context["unfinished_request"] = previous[0]["content"]
    adjustment = history.adjustment(previous[0]["usage"], run.chat_model) if previous else 0
    image_parts = [{"type": "image_url", "image_url": {"url": image}} for image in images or ()]
    # 将原始输入作为可分页读取的虚拟文件，避免每次练习都塞入全部 JD。
    sources = {f"JD/{j['id']}": j["raw_text"] for j in jds}
    if resume:
        sources["简历/当前"] = resume[0]["content_md"]
    if sources:
        context["sources"] = list(sources)
    edits, jobs = [], []

    async def edit(req):
        if len(edits) >= 24:
            return {"error": "本轮最多暂存24次修改"}
        if req.name in writable:
            await load_original(req.name)
        try:
            apply_edits([*edits, req], names, originals, writable)
        except ValueError as exc:
            return {"error": str(exc)}
        return {"staged": True, "name": req.name}

    async def save_job(req):
        if images and not message.strip():
            return {"error": "请用户明确要求保存图片中的岗位"}
        if len(jobs) >= 5:
            return {"error": "本轮最多暂存5个岗位"}
        return {"staged": True, "title": req.title}

    async def web_search(req):
        await db.commit()  # 不持有归属检查的数据库连接等待公网检索。
        return await run.search_web(req.query)

    tools = registry(db, project, owner, text_pool, read_section, edit, save_job, web_search)
    definitions = [tool.definition(name) for name, tool in tools.items()]
    staged = set()
    count = 0
    previous_calls = set()

    async def execute_call(call):
        fn = call["function"]
        name = fn["name"]
        tool = tools.get(name)
        if not tool:
            return {"error": "未知工具，请使用已注册工具"}
        try:
            req = tool.args.model_validate_json(fn["arguments"])
            if r"\u0000" in req.model_dump_json():
                raise ValueError()
            job = JobDescription.model_validate(req.model_dump()) if name == "save_jobs" else None
        except ValueError as exc:
            return {"error": "参数无效，请按工具定义修正",
                    "fields": [list(e["loc"]) for e in exc.errors()] if isinstance(exc, ValidationError) else []}
        result = await call_tool(name, req, tool.execute, call["id"])
        # 中断恢复时 step 返回已持久化的结果。按原始顺序重建暂存区，不重复执行写操作。
        key = tool_key(name, req)
        if name in ("edits", "save_jobs") and result.get("staged") and key not in staged:
            if name == "edits":
                if req.name in writable:
                    await load_original(req.name)
                edits.append(req)
            else:
                jobs.append(job)
            staged.add(key)
        return result

    for step in range(settings.project_max_model_steps):
        key = f"agent_decision:{step}"
        saved = run.steps.get(key, {})
        (items, start), basis = await fit_prompt(db, run, prompt, context, history, definitions,
                                                len(image_parts), text_pool, adjustment)
        user = items[start]["content"]
        messages = [{"role": "system", "content": prompt.system}, *items]
        if image_parts:
            messages[start + 1] = {"role": "user", "content": [*image_parts, {"type": "text", "text": user}]}
        if "output" in saved and "assistant" not in saved:
            # 升级前已落盘的模型步骤只读回放，不再次请求模型。
            assistant = legacy_message(saved["output"], step)
            run.continuation = {}
        else:
            assistant = await run.generate(db, key, tier=Tier.STANDARD, input_basis=basis,
                system=prompt.system, reasoning_effort=reasoning_effort, user=user, messages=messages,
                tools=definitions, prompt_version_id=prompt.id)
        usage = run.steps.get(key, {}).get("context_usage")
        adjustment = 0
        if usage and all(usage.get(k) == v for k, v in basis.items()):
            adjustment = usage["actual"] - basis["estimated"]
        calls = assistant.get("tool_calls", [])
        if not calls:
            reply = assistant["content"]
            if not reply.strip():
                raise HTTPException(502, "教练未返回正文或工具调用")
            break
        ids = [call.get("id") for call in calls]
        if not all(ids) or len(set(ids)) != len(ids):
            raise HTTPException(502, "工具调用标识缺失或重复")
        count += len(calls)
        if count > settings.project_max_tool_calls:
            raise HTTPException(422, "本轮工具调用次数达到上限，未提交修改")
        signature = {(c["function"]["name"], c["function"]["arguments"]) for c in calls}
        if signature == previous_calls and "output" not in saved:
            raise HTTPException(502, "教练重复请求相同工具，未提交修改")
        previous_calls = signature
        group = [assistant]
        for call in calls:
            result = await execute_call(call)
            group.append({"role": "tool", "tool_call_id": call["id"],
                          "content": json.dumps(result, ensure_ascii=False)})
        context["tools"].append(group)
    else:
        raise HTTPException(422, "本轮模型决策次数达到上限，未提交修改")
    await run.ready(db, hold=True)
    if edits:
        await commit_edits(db, project, owner, edits)
    if jobs:
        await attach_jobs(db, project, owner, jobs,
                                 source="image_upload" if images else "text_paste", reuse=True)
    for role, content in [("user", message), ("assistant", reply)]:
        await db.execute(text("""INSERT INTO project_messages(project_id,session_id,turn_id,role,content)
            VALUES (:p,:session,:token,:role,:content)"""),
            {"p": project, "session": run.session_id, "token": run.token, "role": role, "content": content})
    # 同问答一起提交。原图不重复写入历史，下一轮前缀校验会自动回退。
    await add_event(db, run.session_id, "model_transcript",
                    {"messages": [*items[start:], assistant], "model": run.chat_model, "continuation": run.continuation},
                    run_id=run.id, key="transcript")
    return await saved_turn(db, run.session_id, run.token)
