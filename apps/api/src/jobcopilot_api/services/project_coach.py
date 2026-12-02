"""项目内的原文读取、关键词搜索、记忆编辑和学习对话。"""
import json
import re
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.infra.llm import get_llm_client
from jobcopilot_api.infra.prompts import LoadedPrompt, render_user
from jobcopilot_api.llm.tiers import ReasoningEffort, Tier
from jobcopilot_api.project_memory import PLAN_TEMPLATES, PROGRESS_NAME, PROGRESS_TEMPLATE
from jobcopilot_api.services import project_search, project_vectors
from jobcopilot_api.services.billing_service import assert_can_spend
from jobcopilot_api.services.project_search import ReadSection, SearchNotes, SemanticSearch, excerpt


CoachMode = Literal["chat", "plan", "resume"]


class Edit(BaseModel):
    name: str
    before: str
    after: str


class Decision(BaseModel):
    read_section: list[ReadSection] = Field(default_factory=list, max_length=12)
    search_notes: SearchNotes | None = None
    semantic_search: SemanticSearch | None = None
    edits: list[Edit] = Field(default_factory=list, max_length=24)
    reply: str = ""


async def rows(db, sql, **params):
    result = await db.execute(text(sql), params)
    return [dict(row) for row in result.mappings()]


async def saved_turn(db, project, token):
    return await rows(db, """SELECT id, role, content, interview_id, interview_action FROM coach_messages
        WHERE project_id=:project AND turn_id=:token ORDER BY id""", project=project, token=token)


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


async def coach(db: AsyncSession, project: int, owner: int, token: UUID, message: str,
                mode: CoachMode, prompt: LoadedPrompt, *,
                reasoning_effort: ReasoningEffort | None = None):
    prior = await saved_turn(db, project, token)
    if prior:
        return prior
    state = (await rows(db, """SELECT name, revision, targets, resume_id FROM coach_projects
        WHERE id=:p AND user_id=:u""", p=project, u=owner))[0]
    if mode == "plan" and not state["targets"]:
        raise HTTPException(422, "请先选择目标岗位")
    documents = await rows(db, "SELECT d.name,d.version,d.coach_memory " + project_search.OWNED_DOCUMENTS
                           + " ORDER BY d.id", project=project, owner=owner)
    versions = {d["name"]: d["version"] for d in documents}
    writable = {d["name"] for d in documents if d["coach_memory"]}
    templates = {}
    if mode == "plan":
        if any(name in versions and name not in writable for name in PLAN_TEMPLATES):
            raise HTTPException(409, "项目已有与计划同名的个人文件，请保留原文并换名后再制定计划")
        templates.update({name: body for name, body in PLAN_TEMPLATES.items() if name not in versions})
    if PROGRESS_NAME not in versions:
        templates[PROGRESS_NAME] = PROGRESS_TEMPLATE
    writable.update(templates)
    originals = {}
    tool_cache = {}

    async def read_section(req):
        if req.name in sources:
            return excerpt(sources[req.name], req)
        if req.name in templates:
            originals[req.name] = templates[req.name]
        elif req.name not in versions:
            return {"error": "找不到文件"}
        elif req.name not in originals:
            doc = await rows(db, "SELECT d.content,d.version " + project_search.OWNED_DOCUMENTS
                             + " AND d.name=:name", project=project, owner=owner, name=req.name)
            if not doc or doc[0]["version"] != versions[req.name]:
                raise HTTPException(409, "项目资料已更新，请重新发送")
            originals[req.name] = doc[0]["content"]
        return excerpt(originals[req.name], req)

    async def cached_tool(name, req, run):
        await project_search.check_owner(db, project, owner)
        key = (name, req.model_dump_json())
        if key not in tool_cache:
            tool_cache[key] = await run(req)
        return tool_cache[key]

    targets = {t["jd_id"]: t for t in state["targets"]}
    jds = await rows(db, """SELECT id, title, raw_text FROM jds WHERE user_id=:u
        AND deleted_at IS NULL AND id = ANY(CAST(:ids AS bigint[])) ORDER BY id""",
        u=owner, ids=list(targets))
    if mode == "plan" and len(jds) != len(targets):
        raise HTTPException(409, "所选岗位已移除，请重新选择")
    resume = await rows(db, """SELECT title, content_md FROM resumes WHERE user_id=:u
        AND deleted_at IS NULL AND id=:id""", u=owner, id=state["resume_id"])
    history = await rows(db, """SELECT role, content FROM coach_messages
        WHERE project_id=:p ORDER BY id DESC LIMIT 12""", p=project)
    context = {"project_id": project, "project": state["name"], "mode": mode, "request": message,
               "history": list(reversed(history)), "files": [*versions, *templates],
               "jobs": [{**targets[j["id"]], "title": j["title"]} for j in jds],
               "tools": []}
    # 将原始输入作为可分页读取的虚拟文件，避免每次练习都塞入全部 JD。
    sources = {f"JD/{j['id']}": j["raw_text"] for j in jds}
    if resume:
        sources["简历/当前"] = resume[0]["content_md"]
    elif mode == "resume":
        raise HTTPException(422, "请先选择简历")
    context["sources"] = list(sources)
    context["editable_memory"] = sorted(writable)
    note_names = set(versions) - writable
    consulted = set()
    required = ["AGENTS.md", PROGRESS_NAME]
    if mode == "plan":
        required += PLAN_TEMPLATES.keys()
        context["source_text"] = {k: excerpt(v, ReadSection(name=k)) for k, v in sources.items()}
    context["memory"] = {name: await cached_tool("read_section", ReadSection(name=name), read_section)
                         for name in required}
    for _ in range(7):
        await db.commit()  # 模型思考时释放数据库连接。
        await assert_can_spend(owner)
        result = await get_llm_client().complete(
            feature="project_coach", tier=Tier.STANDARD, user_id=owner, related_id=project,
            related_entity="coach_project", system=prompt.system, temperature=0.2,
            reasoning_effort=reasoning_effort,
            user=render_user(prompt.user_template, context=json.dumps(context, ensure_ascii=False)),
            response_schema=Decision, prompt_version_id=prompt.id)
        decision = result.parsed
        if not isinstance(decision, Decision):
            raise HTTPException(502, "AI 回复格式异常，请重试")
        if not (decision.read_section or decision.search_notes or decision.semantic_search) and decision.reply.strip():
            try:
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
                context["tools"].append({"edit_error": str(exc)})
                continue
            break
        observations = {}
        if decision.read_section:
            observations["read_section"] = []
        for req in decision.read_section:
            found = await cached_tool("read_section", req, read_section)
            if req.name in note_names and "text" in found:
                consulted.add(req.name)
            observations["read_section"].append({"request": req.model_dump(), "result": found})
        if decision.search_notes:
            req = decision.search_notes
            found = await cached_tool("search_notes", req,
                lambda q: project_search.search_notes(db, project, owner, q))
            if req.name is None or req.name in note_names:
                consulted.add("search_notes")
            observations["search_notes"] = {"request": req.model_dump(), "matches": found}
        if decision.semantic_search:
            req = decision.semantic_search
            found = await cached_tool("semantic_search", req,
                lambda q: project_vectors.semantic_search(db, project, owner, q))
            consulted.update(m["name"] for m in found["matches"] if m["name"] in note_names)
            observations["semantic_search"] = {"request": req.model_dump(), **found}
        context["tools"].append(observations)
    else:
        raise HTTPException(502, "AI 未能完成本轮整理，请缩小问题范围后重试")

    revision = await db.scalar(text("""UPDATE coach_projects SET revision=revision+1
        WHERE id=:p AND user_id=:u AND revision=:rev RETURNING revision"""),
        {"p": project, "u": owner, "rev": state["revision"]})
    if revision is None:
        duplicate = await saved_turn(db, project, token)
        if duplicate:
            return duplicate
        raise HTTPException(409, "项目已更新，请重新发送")
    for name, content in updated.items():
        args = {"p": project, "name": name, "content": content}
        if name in versions:
            sql = """UPDATE coach_documents SET content=:content, version=version+1
                WHERE project_id=:p AND name=:name AND version=:version RETURNING id"""
            args["version"] = versions[name]
        else:
            sql = """INSERT INTO coach_documents(project_id,name,content,coach_memory)
                VALUES (:p,:name,:content,true) ON CONFLICT DO NOTHING RETURNING id"""
        if await db.scalar(text(sql), args) is None:
            raise HTTPException(409, "项目记忆已更新，请重新发送")
    for role, content in [("user", message), ("assistant", decision.reply)]:
        await db.execute(text("""INSERT INTO coach_messages(project_id,turn_id,role,content)
            VALUES (:p,:token,:role,:content)"""),
            {"p": project, "token": token, "role": role, "content": content})
    turn = await saved_turn(db, project, token)
    await db.commit()
    return turn
