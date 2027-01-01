"""项目内的原文读取、关键词搜索、记忆编辑和学习对话。"""
import json

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.infra.project_text_pool import ProjectTextPool
from jobcopilot_api.infra.prompts import LoadedPrompt
from jobcopilot_api.llm.tiers import ReasoningEffort, Tier
from jobcopilot_api.project_memory import GUIDE_NAME, PROJECT_GUIDE
from jobcopilot_api.services import project_search
from jobcopilot_api.services.project_context import fit_prompt, session_history
from jobcopilot_api.services.project_edits import EditError, apply_edits, commit_edits
from jobcopilot_api.services.project_jobs import attach_jobs, plan_job
from jobcopilot_api.services.project_search import excerpt
from jobcopilot_api.services.project_sessions import add_event, rows, saved_turn
from jobcopilot_api.services.project_tool_calls import ToolCalls, digest
from jobcopilot_api.services.project_tools import argument_error, job_block, registry
from jobcopilot_api.services.project_turn import TurnRun
from jobcopilot_api.settings import settings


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


async def respond(
    db: AsyncSession, run: TurnRun, message: str, prompt: LoadedPrompt, *,
    hint: str | None = None,
    reasoning_effort: ReasoningEffort | None = None, images: list[str] | None = None,
    text_pool: ProjectTextPool | None = None,
):
    project, owner = run.project_id, run.owner
    state = (await rows(db, """SELECT name, targets, resume_id, revision FROM projects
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

    async def document(name):
        docs = await rows(db, "SELECT d.content,d.agent_writable " + project_search.OWNED_DOCUMENTS
                          + " AND d.name=:name", project=project, owner=owner, name=name)
        return docs[0] if docs else None

    async def read_section(req):
        if req.name in sources:
            if await project_search.check_owner(db, project, owner) != state["revision"]:
                return {"code": "version_conflict", "error": "项目已更新，当前岗位或简历可能过期，请重新发送"}
            return {**excerpt(sources[req.name], req), "editable": False}
        doc = await document(req.name)
        pending = [e for e in edits if e.name == req.name] if req.view == "staged" else []
        if pending:
            try:
                content = staged_content(req.name, doc, pending)
            except EditError:
                return {"code": "version_conflict", "error": "暂存修改无法应用于最新资料，请停止修改并提示重发"}
            return {**excerpt(content, req), "editable": True, "view": "staged"}
        if not doc:
            return {"code": "file_not_found", "error": "请核对 files、sources 或使用 list_files"}
        return {**excerpt(doc["content"], req), "editable": doc["agent_writable"]}

    def staged_content(name, doc, pending):
        originals = {name: doc["content"]} if doc else {}
        allowed = {name} if doc and doc["agent_writable"] else set()
        return apply_edits(pending, originals, originals, allowed)[name]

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

    current_jd = None if images else job_block(message)
    if current_jd:
        context["current_jd"] = current_jd.splitlines()[0]

    async def edit(req):
        pending = [e for e in edits if e.name == req.name]
        duplicate = bool(pending and pending[-1] == req)
        if not duplicate and len(edits) >= 24:
            return {"code": "edit_limit", "error": "本轮已暂存24次修改，请停止写入"}
        doc = await document(req.name)
        try:
            if duplicate:
                staged_content(req.name, doc, pending)
                return {"staged": True, "duplicate": True, "name": req.name}
            staged_content(req.name, doc, [*pending, req])
        except EditError as exc:
            if pending:
                try:
                    staged_content(req.name, doc, pending)
                except EditError:
                    return {"code": "version_conflict", "error": "暂存修改已冲突，请停止修改并提示重发"}
            return exc.feedback
        return {"staged": True, "name": req.name}

    async def save_job(req):
        if images and not message.strip():
            return {"code": "permission_required", "error": "停止保存，请用户明确要求保存图片中的岗位"}
        return await plan_job(db, project, owner, jobs, req.resolve(current_jd))

    async def web_search(req):
        await db.commit()  # 不持有归属检查的数据库连接等待公网检索。
        return await run.search_web(req.query)

    tools = registry(db, project, owner, text_pool, read_section, edit, save_job, web_search)
    definitions = [tool.definition(name) for name, tool in tools.items()]
    executor = ToolCalls(db, run)
    count = repeats = 0
    previous_calls = None

    async def execute_call(step, index, call):
        fn = call["function"]
        name = fn["name"]
        tool = tools.get(name)
        if not tool:
            return name, {"code": "unknown_tool", "error": "请使用已注册工具"}
        try:
            req = tool.args.model_validate_json(fn["arguments"])
            if r"\u0000" in req.model_dump_json():
                raise ValueError("删除参数中的空字符")
            job = req.resolve(current_jd) if name == "save_jobs" else None
        except ValueError as exc:
            try:
                invalid = json.loads(fn["arguments"])
            except ValueError:
                invalid = fn["arguments"]
            return (name, digest(invalid)), argument_error(exc, tool.args)
        view = None
        preview = name
        if name == "read_section":
            if req.name in sources:
                preview = "read_resume" if req.name == "简历/当前" else "read_jd"
                view = digest(sources[req.name])
            elif req.view == "staged":
                view = digest([e.model_dump() for e in edits if e.name == req.name])
        signature, result = await executor.execute(step, index, call, req, tool.execute, view, preview)
        if result.get("staged") and not result.get("duplicate"):
            if name == "edits":
                edits.append(req)
            elif name == "save_jobs":
                jobs.append(job)
        return (name, signature), result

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
        responses = [await execute_call(step, i, call) for i, call in enumerate(calls)]
        signature = digest([responses, len(edits), len(jobs)])
        repeats = repeats + 1 if signature == previous_calls else 0
        if repeats >= 2:
            raise HTTPException(502, "连续重复调用工具且无进展，未提交修改")
        previous_calls = signature
        group = [assistant]
        for call, (_, result) in zip(calls, responses, strict=True):
            if repeats:
                result = {**result, "loop_warning": "结果无变化，请修正参数、换范围或直接回答，勿重复调用"}
            group.append({"role": "tool", "tool_call_id": call["id"],
                          "content": json.dumps(result, ensure_ascii=False, separators=(",", ":"))})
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
