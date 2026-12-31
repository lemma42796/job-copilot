"""项目内的原文读取、关键词搜索、记忆编辑和学习对话。"""
import json
import re
from hashlib import sha256
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.infra.project_text_pool import ProjectTextPool
from jobcopilot_api.infra.prompts import LoadedPrompt
from jobcopilot_api.llm.tiers import ReasoningEffort, Tier
from jobcopilot_api.project_memory import PLAN_TEMPLATES, PROGRESS_NAME, PROGRESS_TEMPLATE
from jobcopilot_api.services import project_rag, project_search, project_vectors
from jobcopilot_api.services.project_context import fit_prompt, session_history
from jobcopilot_api.services.project_jobs import JobDescription, attach_jobs
from jobcopilot_api.services.project_search import ListFiles, ReadSection, SearchNotes, SemanticSearch, excerpt
from jobcopilot_api.services.project_sessions import rows, saved_turn
from jobcopilot_api.services.project_turn import TurnRun, VisibleOutput


ChatMode = Literal["chat", "plan", "resume"]
TOOL_ATTEMPT_LIMIT = 2


class Edit(BaseModel):
    name: str
    before: str
    after: str


class Decision(VisibleOutput):
    read_section: list[ReadSection] = Field(default_factory=list, max_length=12)
    list_files: ListFiles | None = None
    search_notes: SearchNotes | None = None
    semantic_search: SemanticSearch | None = None
    rag_search: SemanticSearch | None = None
    edits: list[Edit] = Field(default_factory=list, max_length=24)
    save_jobs: list[JobDescription] = Field(default_factory=list, max_length=5)
    reply: str = ""


def tool_key(name, req):
    arguments = json.dumps(req.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    return f"tool:{name}:" + sha256(arguments.encode()).hexdigest()


def apply_edits(edits, mode, versions, originals, writable, templates):
    updated = {}
    for edit in edits:
        name = edit.name
        if mode == "plan" and name == PROGRESS_NAME:
            raise ValueError("更新计划时请保留学习进度")
        if mode != "plan" and name in PLAN_TEMPLATES and name not in versions:
            raise ValueError("用户要求制定计划时才创建岗位要求和学习计划")
        if name not in versions and name not in templates and name not in updated:
            if edit.before or not re.fullmatch(r"[^/\\\x00\r\n]{1,250}\.md", name):
                raise ValueError("新专题名称或修改位置无效")
            updated[name] = edit.after
            continue
        if name not in updated and (name not in writable or name not in originals):
            raise ValueError("AI 只能修改已读取的项目记忆")
        old = updated.get(name, originals.get(name, ""))
        if not edit.before or old.count(edit.before) != 1:
            raise ValueError("AI 没有定位到唯一的原文，请重试")
        updated[name] = old.replace(edit.before, edit.after, 1)
    for name in updated.keys() - versions.keys() - templates.keys():
        if name not in updated.get("AGENTS.md", ""):
            raise ValueError("新专题缺少导航条目")
    return updated


async def respond(
    db: AsyncSession, run: TurnRun, message: str, mode: ChatMode, prompt: LoadedPrompt, *,
    reasoning_effort: ReasoningEffort | None = None, images: list[str] | None = None,
    text_pool: ProjectTextPool | None = None,
):
    project, owner = run.project_id, run.owner
    state = (await rows(db, """SELECT name, revision, targets, resume_id FROM projects
        WHERE id=:p AND user_id=:u""", p=project, u=owner))[0]
    await run.check_revision(db, state["revision"])
    if mode == "plan" and not state["targets"]:
        raise HTTPException(422, "请先选择目标岗位")
    documents = await rows(db, "SELECT d.name,d.version,d.agent_writable " + project_search.OWNED_DOCUMENTS
                           + " ORDER BY d.id", project=project, owner=owner)
    versions = {d["name"]: d["version"] for d in documents}
    writable = {d["name"] for d in documents if d["agent_writable"]}
    templates = {}
    if mode == "plan":
        if any(name in versions and name not in writable for name in PLAN_TEMPLATES):
            raise HTTPException(409, "项目已有与计划同名的个人文件，请保留原文并换名后再制定计划")
        templates.update({name: body for name, body in PLAN_TEMPLATES.items() if name not in versions})
    if PROGRESS_NAME not in versions:
        templates[PROGRESS_NAME] = PROGRESS_TEMPLATE
    writable.update(templates)
    originals = {}

    async def load_original(name):
        if name in templates:
            originals[name] = templates[name]
        elif name in versions and name not in originals:
            doc = await rows(db, "SELECT d.content,d.version " + project_search.OWNED_DOCUMENTS
                             + " AND d.name=:name", project=project, owner=owner, name=name)
            if not doc or doc[0]["version"] != versions[name]:
                raise HTTPException(409, "项目资料已更新，请重新发送")
            originals[name] = doc[0]["content"]

    async def read_section(req):
        if req.name in sources:
            return excerpt(sources[req.name], req)
        await load_original(req.name)
        return excerpt(originals[req.name], req) if req.name in originals else {"error": "找不到文件"}

    async def call_tool(name, req, perform):
        key = tool_key(name, req)
        details = {"tool": name, "arguments": req.model_dump(mode="json")}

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
    jds = await rows(db, """SELECT id, title, raw_text FROM jds WHERE user_id=:u
        AND deleted_at IS NULL AND id = ANY(CAST(:ids AS bigint[])) ORDER BY id""",
        u=owner, ids=list(targets))
    if mode == "plan" and len(jds) != len(targets):
        raise HTTPException(409, "所选岗位已移除，请重新选择")
    resume = await rows(db, """SELECT title, content_md FROM resumes WHERE user_id=:u
        AND deleted_at IS NULL AND id=:id""", u=owner, id=state["resume_id"])
    summary, history = await session_history(db, run)
    context = {"project_id": project, "project": state["name"], "mode": mode, "request": message,
               "history": history, "history_summary": summary,
               "jobs": [{**targets[j["id"]], "title": j["title"]} for j in jds],
               "tools": []}
    image_parts = [{"type": "image_url", "image_url": {"url": image}} for image in images or ()]
    # 将原始输入作为可分页读取的虚拟文件，避免每次练习都塞入全部 JD。
    sources = {f"JD/{j['id']}": j["raw_text"] for j in jds}
    if resume:
        sources["简历/当前"] = resume[0]["content_md"]
    elif mode == "resume":
        raise HTTPException(422, "请先选择简历")
    context["sources"] = list(sources)
    note_names = set(versions) - writable
    consulted = set()
    required = ["AGENTS.md", PROGRESS_NAME]
    if mode == "plan":
        required += PLAN_TEMPLATES.keys()
        context["source_text"] = {k: excerpt(v, ReadSection(name=k)) for k, v in sources.items()}
    for name in required:
        await load_original(name)
    context["memory"] = {name: await call_tool("read_section", ReadSection(name=name), read_section)
                         for name in required}
    seen_tools = {tool_key("read_section", ReadSection(name=name)) for name in required}
    read_for_edit = set(required)
    invalid_edits = set()
    # 旧回合的 decision 只读到了图片转写。改用原图后从第一步重新判断。
    step_name = "image_decision" if image_parts else "decision"
    step = 0
    while True:
        user = await fit_prompt(db, run, prompt, context)
        messages = None
        if image_parts:
            messages = [
                {"role": "system", "content": prompt.system},
                {"role": "user", "content": [*image_parts, {"type": "text", "text": user}]},
            ]
        decision = await run.model(db, f"{step_name}:{step}", Decision, tier=Tier.STANDARD,
            system=prompt.system, temperature=0.2, reasoning_effort=reasoning_effort,
            user=user, messages=messages, prompt_version_id=prompt.id, preview_field="reply")
        step += 1
        if image_parts and not message:
            decision.save_jobs = []
        requests = [("read_section", req, read_section) for req in decision.read_section]
        if decision.list_files:
            requests.append(("list_files", decision.list_files,
                lambda q: project_search.list_files(db, project, owner, q, revision=state["revision"])))
        if decision.search_notes:
            requests.append(("search_notes", decision.search_notes,
                lambda q: project_search.search_notes(db, project, owner, q, text_pool=text_pool)))
        if decision.semantic_search:
            requests.append(("semantic_search", decision.semantic_search,
                lambda q: project_vectors.semantic_search(db, project, owner, q, text_pool=text_pool)))
        if decision.rag_search:
            requests.append(("rag_search", decision.rag_search,
                lambda q: project_rag.rag_search(db, project, owner, q, revision=state["revision"], text_pool=text_pool)))

        if decision.reply.strip() and all(tool_key(name, req) in seen_tools for name, req, _ in requests):
            try:
                # 恢复时工具结果来自日志，编辑仍以当前版本的完整原文校验。
                for edit in decision.edits:
                    if edit.name in writable and edit.name in read_for_edit:
                        await load_original(edit.name)
                updated = apply_edits(decision.edits, mode, versions, originals, writable, templates)
                if mode == "plan":
                    if note_names and not consulted:
                        raise ValueError("请先搜索项目笔记或读取相关笔记，再判断资料缺口")
                    for name, template in PLAN_TEMPLATES.items():
                        if originals[name].strip() == template.strip() and (
                            not updated.get(name, "").strip() or updated[name].strip() == template.strip()
                        ):
                            raise ValueError(f"请将首次分析结果写入{name}")
            except ValueError as exc:
                invalid = (str(exc), tuple(edit.model_dump_json() for edit in decision.edits))
                if invalid in invalid_edits:
                    raise HTTPException(502, str(exc)) from exc
                invalid_edits.add(invalid)
                context["tools"].append({"edit_error": str(exc)})
                run.clear_reply_preview()
                continue
            break
        if not requests:
            raise HTTPException(502, "教练没有回复，也没有请求新的工具操作")

        run.clear_reply_preview()
        observations = []
        for name, req, perform in requests:
            key = tool_key(name, req)
            if key in seen_tools:
                continue
            seen_tools.add(key)
            found = await call_tool(name, req, perform)
            observations.append({"tool": name, "request": req.model_dump(), "result": found})
            if name == "read_section" and "text" in found:
                read_for_edit.add(req.name)
                if req.name in note_names:
                    consulted.add(req.name)
            elif name == "search_notes" and isinstance(found, list) and (req.name is None or req.name in note_names):
                consulted.add(name)
            elif name in ("semantic_search", "rag_search"):
                consulted.update(m["name"] for m in found["matches"] if m["name"] in note_names)
        if observations:
            context.pop("repeated_tools", None)
            context["tools"].append(observations)
        elif "repeated_tools" in context:
            raise HTTPException(502, "教练反复请求同一个工具和参数，请换一种提问方式")
        else:
            context["repeated_tools"] = "这些工具参数已经执行过。使用已有结果作答，或请求不同的工具参数。"

    await run.ready(db, hold=True)
    if decision.save_jobs:
        current_revision = await db.scalar(text("""SELECT revision FROM projects
            WHERE id=:p AND user_id=:u FOR NO KEY UPDATE"""), {"p": project, "u": owner})
        if current_revision != state["revision"]:
            raise HTTPException(409, "项目资料已更新，请重新发送")
    if updated:
        revision = await db.scalar(text("""UPDATE projects SET revision=revision+1
            WHERE id=:p AND user_id=:u AND revision=:rev RETURNING revision"""),
            {"p": project, "u": owner, "rev": state["revision"]})
        if revision is None:
            raise HTTPException(409, "项目已更新，请重新发送")
    for name, content in updated.items():
        args = {"p": project, "name": name, "content": content}
        if name in versions:
            sql = """UPDATE project_documents SET content=:content, version=version+1
                WHERE project_id=:p AND name=:name AND version=:version RETURNING id"""
            args["version"] = versions[name]
        else:
            sql = """INSERT INTO project_documents(project_id,name,content,agent_writable)
                VALUES (:p,:name,:content,true) ON CONFLICT DO NOTHING RETURNING id"""
        if await db.scalar(text(sql), args) is None:
            raise HTTPException(409, "项目记忆已更新，请重新发送")
    reply = decision.reply
    if decision.save_jobs:
        await attach_jobs(db, project, owner, decision.save_jobs,
                                 source="image_upload" if images else "text_paste", reuse=True)
    for role, content in [("user", message), ("assistant", reply)]:
        await db.execute(text("""INSERT INTO project_messages(project_id,session_id,turn_id,role,content)
            VALUES (:p,:session,:token,:role,:content)"""),
            {"p": project, "session": run.session_id, "token": run.token, "role": role, "content": content})
    return await saved_turn(db, run.session_id, run.token)
