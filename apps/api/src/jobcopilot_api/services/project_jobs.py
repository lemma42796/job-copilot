"""Save job descriptions and attach them to an owned project in one transaction."""
import json
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, StringConstraints
from sqlalchemy import text

from jobcopilot_api.services.project_sessions import rows

MAX_TARGETS = 50


class JobDescription(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    raw_text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


async def matching_job(db, owner, job, attached, *, lock=False):
    matches = await rows(db, """SELECT id,title FROM jds WHERE user_id=:u AND deleted_at IS NULL
        AND title=:title AND raw_text=:raw_text
        ORDER BY (id=ANY(CAST(:attached AS bigint[]))) DESC,id LIMIT 1""" + (" FOR SHARE" if lock else ""),
        u=owner, attached=list(attached), **job.model_dump())
    return matches[0] if matches else None


async def plan_job(db, project, owner, jobs, job):
    targets = await db.scalar(text("SELECT targets FROM projects WHERE id=:p AND user_id=:u"),
                              {"p": project, "u": owner})
    if targets is None:
        raise HTTPException(404, "找不到项目")
    attached = {target["jd_id"] for target in targets}
    reserved = 0
    for pending in jobs:
        existing = await matching_job(db, owner, pending, attached)
        if not existing or existing["id"] not in attached:
            reserved += 1
    remaining = max(0, MAX_TARGETS - len(attached) - reserved)
    match = await matching_job(db, owner, job, attached)
    if match and match["id"] in attached:
        return {"already_attached": True, "jd_id": match["id"], "remaining": remaining}
    if job in jobs:
        return {"staged": True, "duplicate": True, "remaining": remaining}
    if not remaining or len(jobs) >= 5:
        return {"code": "job_limit", "remaining": remaining,
                "error": "项目已满，请用户先移除岗位" if not remaining else "本轮已暂存5个岗位，请停止保存"}
    return {"staged": True, "title": job.title, "remaining": remaining - 1,
            **({"reuse_id": match["id"]} if match else {})}


async def attach_jobs(db, project: int, owner: int, jobs: list[JobDescription], *,
                      source: Literal["text_paste", "image_upload"] = "text_paste", reuse: bool = False):
    targets = await db.scalar(text("""SELECT targets FROM projects
        WHERE id=:p AND user_id=:u FOR NO KEY UPDATE"""), {"p": project, "u": owner})
    if targets is None:
        raise HTTPException(404, "找不到项目")
    attached = {target["jd_id"] for target in targets}
    added = []
    saved = {}
    for job in jobs:
        params = {"u": owner, **job.model_dump()}
        match = await matching_job(db, owner, job, attached, lock=True) if reuse else None
        if len(attached) >= MAX_TARGETS and (not match or match["id"] not in attached):
            raise HTTPException(422, "项目最多选择 50 个目标岗位，请先移除不用的岗位")
        item = match or (await rows(db, """INSERT INTO jds(user_id,source,title,raw_text,parsed_payload)
            VALUES (:u,CAST(:source AS note_source),:title,:raw_text,'{}') RETURNING id,title""",
            source=source, **params))[0]
        saved[item["id"]] = item
        if item["id"] in attached:
            continue
        attached.add(item["id"])
        added.append({"jd_id": item["id"], "priority": False, "interview_date": None})
    if added:
        await db.execute(text("""UPDATE projects SET revision=revision+1,
            targets=targets || CAST(:targets AS jsonb) WHERE id=:p"""),
            {"p": project, "targets": json.dumps(added)})
    return list(saved.values())
