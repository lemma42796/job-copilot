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


async def attach_jobs(db, project: int, owner: int, jobs: list[JobDescription], *,
                      source: Literal["text_paste", "image_upload"] = "text_paste", reuse: bool = False):
    targets = await db.scalar(text("""SELECT targets FROM coach_projects
        WHERE id=:p AND user_id=:u FOR NO KEY UPDATE"""), {"p": project, "u": owner})
    if targets is None:
        raise HTTPException(404, "找不到项目")
    attached = {target["jd_id"] for target in targets}
    added = []
    saved = {}
    for job in jobs:
        params = {"u": owner, **job.model_dump()}
        matches = await rows(db, """SELECT id,title FROM jds WHERE user_id=:u AND deleted_at IS NULL
            AND title=:title AND raw_text=:raw_text ORDER BY id LIMIT 1""", **params) if reuse else []
        item = matches[0] if matches else (await rows(db, """INSERT INTO jds(user_id,source,title,raw_text,parsed_payload)
            VALUES (:u,CAST(:source AS note_source),:title,:raw_text,'{}') RETURNING id,title""",
            source=source, **params))[0]
        saved[item["id"]] = item
        if item["id"] in attached:
            continue
        if len(attached) >= MAX_TARGETS:
            raise HTTPException(422, "项目最多选择 50 个目标岗位，请先移除不用的岗位")
        attached.add(item["id"])
        added.append({"jd_id": item["id"], "priority": False, "interview_date": None})
    if added:
        await db.execute(text("""UPDATE coach_projects SET revision=revision+1,
            targets=targets || CAST(:targets AS jsonb) WHERE id=:p"""),
            {"p": project, "targets": json.dumps(added)})
    return list(saved.values())
