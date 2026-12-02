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
from jobcopilot_api.services.project_search import semantic_search
from jobcopilot_api.services.billing_service import assert_can_spend


class Read(BaseModel):
    name: str
    heading: str = ""
    offset: int = Field(default=0, ge=0)


class Edit(BaseModel):
    name: str
    before: str
    after: str


class Decision(BaseModel):
    reads: list[Read] = Field(default_factory=list, max_length=12)
    search: str = ""
    semantic_query: str = Field(default="", max_length=2000)
    edits: list[Edit] = Field(default_factory=list, max_length=24)
    reply: str = ""


async def rows(db, sql, **params):
    result = await db.execute(text(sql), params)
    return [dict(row) for row in result.mappings()]


async def saved_turn(db, project, token):
    return await rows(db, """SELECT id, role, content, interview_id, interview_action FROM coach_messages
        WHERE project_id=:project AND turn_id=:token ORDER BY id""", project=project, token=token)


def excerpt(content: str, req: Read):
    if req.heading:
        lines = content.splitlines(keepends=True)
        start = None
        for idx, line in enumerate(lines):
            heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
            if not heading:
                continue
            if start is not None and len(heading[1]) <= level:
                break
            if start is None and heading[2] == req.heading:
                start, level = idx, len(heading[1])
        else:
            idx = len(lines)
        if start is None:
            return {"error": "没有这个小节"}
        content = "".join(lines[start:idx])
    return {"text": content[req.offset:req.offset + 8000], "length": len(content)}


def apply_edits(edits, mode, versions, originals, writable):
    updated = {}
    for edit in edits:
        if mode == "plan" and edit.name == "学习进度.md":
            raise ValueError("更新计划时保留学习进度，只修改岗位要求和后续计划")
        name = edit.name
        if name not in versions and name not in updated:
            if edit.before or not re.fullmatch(r"[^/\\\x00\r\n]{1,250}\.md", name):
                raise ValueError("新专题名称或修改位置无效")
            updated[name] = edit.after
            continue
        if name in versions and (name not in writable or name not in originals):
            raise ValueError("AI 只能修改已读取的项目记忆")
        old = updated.get(name, originals.get(name, ""))
        if not edit.before or old.count(edit.before) != 1:
            raise ValueError("AI 没有定位到唯一的原文，请重试")
        updated[name] = old.replace(edit.before, edit.after, 1)
    for name in updated.keys() - versions.keys():
        if name not in updated.get("AGENTS.md", ""):
            raise ValueError("新专题缺少导航条目")
    return updated


async def coach(db: AsyncSession, project: int, owner: int, token: UUID, message: str,
                mode: Literal["chat", "plan"], prompt: LoadedPrompt, *,
                reasoning_effort: ReasoningEffort | None = None):
    prior = await saved_turn(db, project, token)
    if prior:
        return prior
    state = (await rows(db, """SELECT name, revision, targets, resume_id FROM coach_projects
        WHERE id=:p AND user_id=:u""", p=project, u=owner))[0]
    if mode == "plan" and not state["targets"]:
        raise HTTPException(422, "请先选择目标岗位")
    documents = await rows(db, """SELECT name, version, coach_memory FROM coach_documents
        WHERE project_id=:p ORDER BY id""", p=project)
    versions = {d["name"]: d["version"] for d in documents}
    writable = {d["name"] for d in documents if d["coach_memory"]}
    originals = {}

    async def read(req):
        if req.name not in versions:
            return {"error": "找不到文件"}
        if req.name not in originals:
            doc = await rows(db, """SELECT content, version FROM coach_documents
                WHERE project_id=:p AND name=:name""", p=project, name=req.name)
            if not doc or doc[0]["version"] != versions[req.name]:
                raise HTTPException(409, "项目资料已更新，请重新发送")
            originals[req.name] = doc[0]["content"]
        return excerpt(originals[req.name], req)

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
               "history": list(reversed(history)), "files": list(versions),
               "jobs": [{**targets[j["id"]], "title": j["title"]} for j in jds],
               "tools": []}
    # 将原始输入作为可分页读取的虚拟文件，避免每次练习都塞入全部 JD。
    sources = {f"JD/{j['id']}": j["raw_text"] for j in jds}
    if resume:
        sources["简历/当前"] = resume[0]["content_md"]
    context["sources"] = list(sources)
    context["editable_memory"] = sorted(writable)
    note_names = set(versions) - writable
    consulted = set()
    required = ["AGENTS.md", "学习进度.md"]
    if mode == "plan":
        required += ["岗位要求.md", "学习计划.md"]
        context["source_text"] = {k: excerpt(v, Read(name=k)) for k, v in sources.items()}
    context["memory"] = {name: await read(Read(name=name)) for name in required}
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
        if not decision.reads and not decision.search and not decision.semantic_query and decision.reply.strip():
            try:
                updated = apply_edits(decision.edits, mode, versions, originals, writable)
                if mode == "plan":
                    if note_names and not consulted:
                        raise ValueError("请先搜索项目笔记或读取相关笔记，再判断资料缺口")
                    for name in ("岗位要求.md", "学习计划.md"):
                        if updated.get(name, originals[name]).strip() == originals[name].strip() and versions[name] == 1:
                            raise ValueError(f"请将首次分析结果写入{name}")
            except ValueError as exc:
                context["tools"].append({"edit_error": str(exc)})
                continue
            break
        observations = {}
        for req in decision.reads:
            if req.name in note_names:
                consulted.add(req.name)
            observations[req.name + "/" + req.heading + "@" + str(req.offset)] = (
                excerpt(sources[req.name], req) if req.name in sources else await read(req))
        if decision.semantic_query.strip():
            found = await semantic_search(db, project, owner, decision.semantic_query)
            consulted.update(m["name"] for m in found["matches"] if m["name"] in note_names)
            observations["semantic_results"] = found
        if decision.search.strip():
            consulted.add(decision.search)
            observations["matches"] = await rows(db, """SELECT name,
                substr(content, greatest(1, strpos(lower(content),lower(:q))-100), 400) AS excerpt
                FROM coach_documents WHERE project_id=:p AND strpos(lower(content),lower(:q))>0
                ORDER BY id LIMIT 12""", p=project, q=decision.search)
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
