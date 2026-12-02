"""项目所有权由路由依赖统一检查，子资源查询再限定 project_id。"""
import json
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.infra.auth import CurrentUserId
from jobcopilot_api.infra.db import get_session
from jobcopilot_api.llm.tiers import ReasoningEffort
from jobcopilot_api.project_memory import PROJECT_GUIDE_V1
from jobcopilot_api.services import project_coach, project_interview, project_search

router = APIRouter(prefix="/projects", tags=["projects"])
Session = Annotated[AsyncSession, Depends(get_session)]


class ProjectInput(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class ProjectNoteName(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=255, pattern=r"(?i)^[^/\\\x00]+\.md$")]


class DocumentInput(ProjectNoteName):
    content: str


class EditInput(BaseModel):
    content: str
    version: int = Field(ge=1)


class MessageInput(BaseModel):
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]


MEMORY = {
    "AGENTS.md": PROJECT_GUIDE_V1,
    "岗位要求.md": "# 岗位要求\n\n## 目标岗位\n\n## 岗位要求\n",
    "学习计划.md": "# 学习计划\n\n## 学习目标\n\n## 练习安排\n",
    "学习进度.md": "# 学习进度\n\n## 已完成\n\n## 下一题\n\n## 待复习\n",
}


async def owned_project(project_id: int, user_id: CurrentUserId, session: Session) -> int:
    found = await session.scalar(text(
        "SELECT id FROM coach_projects WHERE id=:id AND user_id=:owner"
    ), {"id": project_id, "owner": user_id})
    if found is None:
        raise HTTPException(404, "找不到项目")
    return project_id


Project = Annotated[int, Depends(owned_project)]


@router.get("")
async def list_projects(session: Session, user_id: CurrentUserId):
    rows = await session.execute(text(
        "SELECT id, name FROM coach_projects WHERE user_id=:owner ORDER BY id DESC"
    ), {"owner": user_id})
    return rows.mappings().all()


@router.post("", status_code=201)
async def create_project(payload: ProjectInput, session: Session, user_id: CurrentUserId):
    project_id = await session.scalar(text(
        "INSERT INTO coach_projects(user_id, name) VALUES (:owner, :name) RETURNING id"
    ), {"owner": user_id, "name": payload.name})
    await session.execute(text(
        "INSERT INTO coach_documents(project_id, name, content, coach_memory) VALUES (:project, :name, :content,true)"
    ), [{"project": project_id, "name": name, "content": content} for name, content in MEMORY.items()])
    await session.commit()
    return {"id": project_id, "name": payload.name}


@router.get("/{project_id}/documents")
async def documents(project: Project, session: Session):
    rows = await session.execute(text(
        "SELECT id, name FROM coach_documents WHERE project_id=:project ORDER BY id"
    ), {"project": project})
    return rows.mappings().all()


@router.get("/{project_id}/documents/{doc_id}")
async def read_document(doc_id: int, project: Project, session: Session):
    row = (await session.execute(text(
        """SELECT d.id,d.name,d.content,d.version,t.state AS index_state
        FROM coach_documents d JOIN coach_index_tasks t ON t.document_id=d.id AND t.version=d.version
        WHERE d.project_id=:project AND d.id=:id"""
    ), {"project": project, "id": doc_id})).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "找不到文件")
    return dict(row)


@router.post("/{project_id}/documents", status_code=201)
async def create_document(payload: DocumentInput, project: Project, session: Session):
    await session.execute(text("UPDATE coach_projects SET revision=revision+1 WHERE id=:p"), {"p": project})
    row = (await session.execute(text("""
        INSERT INTO coach_documents(project_id, name, content) VALUES (:project, :name, :content)
        ON CONFLICT (project_id, name) DO NOTHING RETURNING id, name
    """), {"project": project, **payload.model_dump()})).mappings().one_or_none()
    if row is None:
        raise HTTPException(409, "项目已有同名文件，请打开原文编辑")
    await session.commit()
    return dict(row)


@router.get("/{project_id}/legacy-notes")
async def available_notes(project: Project, session: Session, user_id: CurrentUserId):
    return await project_coach.rows(session, """SELECT id,folder_path,title FROM notes
        WHERE user_id=:u AND deleted_at IS NULL ORDER BY folder_path,title,id""", u=user_id)


@router.post("/{project_id}/legacy-notes/{note_id}", status_code=201)
async def import_note(note_id: int, payload: ProjectNoteName, project: Project,
                      session: Session, user_id: CurrentUserId):
    content = await session.scalar(text("""SELECT content_md FROM notes
        WHERE id=:id AND user_id=:u AND deleted_at IS NULL"""), {"id": note_id, "u": user_id})
    if content is None:
        raise HTTPException(404, "找不到笔记")
    return await create_document(DocumentInput(name=payload.name, content=content), project, session)


@router.put("/{project_id}/documents/{doc_id}")
async def edit_document(doc_id: int, payload: EditInput, project: Project, session: Session):
    await session.execute(text("UPDATE coach_projects SET revision=revision+1 WHERE id=:p"), {"p": project})
    version = await session.scalar(text("""
        UPDATE coach_documents SET content=:content, version=version+1
        WHERE project_id=:project AND id=:id AND version=:version RETURNING version
    """), {"project": project, "id": doc_id, **payload.model_dump()})
    if version is None:
        await read_document(doc_id, project, session)
        raise HTTPException(409, "原文已在其他窗口更新，请复制草稿后重新打开文件")
    await session.commit()
    return {"version": version}


@router.get("/{project_id}/documents/{doc_id}/index")
async def document_index(doc_id: int, project: Project, session: Session):
    row = (await session.execute(text("""SELECT d.version,t.state AS index_state
        FROM coach_documents d JOIN coach_index_tasks t ON t.document_id=d.id AND t.version=d.version
        WHERE d.id=:doc AND d.project_id=:p"""), {"doc": doc_id, "p": project})).mappings().first()
    if row is None:
        raise HTTPException(404, "找不到文件")
    return dict(row)


@router.post("/{project_id}/documents/{doc_id}/index")
async def retry_index(doc_id: int, project: Project, session: Session):
    await session.execute(text("""UPDATE coach_index_tasks t SET attempts=0,available_at=now(),
        published=false,state=CASE WHEN EXISTS (SELECT 1 FROM coach_index_chunks c
        WHERE c.task_id=t.id) THEN 'building' ELSE 'pending' END
        FROM coach_documents d WHERE d.id=:doc AND d.project_id=:p AND t.document_id=d.id
        AND t.version=d.version AND t.state='failed'"""), {"doc": doc_id, "p": project})
    status = await document_index(doc_id, project, session)
    await session.commit()
    return status


class SearchInput(BaseModel):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


@router.post("/{project_id}/search")
async def search_documents(payload: SearchInput, project: Project, session: Session, user_id: CurrentUserId):
    return await project_search.semantic_search(session, project, user_id, payload.query)


@router.get("/{project_id}/messages")
async def messages(project: Project, session: Session):
    rows = await session.execute(text(
        "SELECT id, role, content, interview_id, interview_action FROM coach_messages WHERE project_id=:project ORDER BY id"
    ), {"project": project})
    return rows.mappings().all()


@router.post("/{project_id}/messages", status_code=201)
async def add_message(payload: MessageInput, project: Project, session: Session):
    message_id = await session.scalar(text(
        "INSERT INTO coach_messages(project_id, content) VALUES (:project, :content) RETURNING id"
    ), {"project": project, "content": payload.content})
    await session.commit()
    return {"id": message_id, "content": payload.content}


class Target(BaseModel):
    jd_id: int
    interview_date: date | None = None
    priority: bool = False


class SourcesInput(BaseModel):
    resume_id: int | None = None
    targets: list[Target] = Field(max_length=50)


class ResumeInput(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100000)]
    updated_at: datetime | None = None


class TurnInput(MessageInput):
    turn_id: UUID
    mode: Literal["auto", "plan", "chat", "start", "answer", "finish"] = "chat"
    interview_id: UUID | None = None
    reply_to: int | None = None
    reasoning_effort: ReasoningEffort | None = None


class JobDescription(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    raw_text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class JobDescriptionEdit(JobDescription):
    updated_at: datetime


@router.post("/{project_id}/jobs", status_code=201)
async def create_job_description(payload: JobDescription, project: Project, session: Session, user_id: CurrentUserId):
    job = (await session.execute(text("""INSERT INTO jds(user_id,source,title,raw_text,parsed_payload)
        VALUES (:u,'text_paste',:title,:raw_text,'{}') RETURNING id,title"""),
        {"u": user_id, **payload.model_dump()})).mappings().one()
    await session.execute(text("""UPDATE coach_projects SET revision=revision+1,
        targets=targets || CAST(:target AS jsonb) WHERE id=:p"""),
        {"p": project, "target": json.dumps([{"jd_id": job["id"], "priority": False, "interview_date": None}])})
    await session.commit()
    return dict(job)


@router.get("/{project_id}/jobs/{job_id}")
async def read_job_description(job_id: int, project: Project, session: Session, user_id: CurrentUserId):
    job = (await session.execute(text("""SELECT id,title,raw_text,updated_at FROM jds
        WHERE id=:id AND user_id=:u AND deleted_at IS NULL"""), {"u": user_id, "id": job_id})).mappings().one_or_none()
    if job is None:
        raise HTTPException(404, "找不到岗位说明")
    return dict(job)


@router.put("/{project_id}/jobs/{job_id}")
async def edit_job_description(job_id: int, payload: JobDescriptionEdit, project: Project,
                               session: Session, user_id: CurrentUserId):
    saved = await session.scalar(text("""UPDATE jds SET title=:title,raw_text=:raw_text,
        parsed_payload='{}',parse_model=NULL,parse_prompt_version=NULL,updated_at=now()
        WHERE id=:id AND user_id=:u AND updated_at=:updated_at AND deleted_at IS NULL RETURNING id"""),
        {"u": user_id, "id": job_id, **payload.model_dump()})
    if saved is None:
        raise HTTPException(409, "岗位说明已更新或移除，请重新打开")
    await session.execute(text("""UPDATE coach_projects SET revision=revision+1
        WHERE user_id=:u AND targets @> CAST(:target AS jsonb)"""),
        {"u": user_id, "target": json.dumps([{"jd_id": job_id}])})
    await session.commit()
    return {"id": saved, "title": payload.title}


@router.get("/{project_id}/sources")
async def project_sources(project: Project, session: Session, user_id: CurrentUserId):
    state = (await project_coach.rows(session, """SELECT resume_id, targets FROM coach_projects
        WHERE id=:p""", p=project))[0]
    for key, table in [("jobs", "jds"), ("resumes", "resumes")]:
        state[key] = await project_coach.rows(session,
            f"SELECT id, title FROM {table} WHERE user_id=:u AND deleted_at IS NULL ORDER BY id DESC",
            u=user_id)
    available_jobs = {job["id"] for job in state["jobs"]}
    state["targets"] = [t for t in state["targets"] if t["jd_id"] in available_jobs]
    if state["resume_id"] not in {r["id"] for r in state["resumes"]}:
        state["resume_id"] = None
    return state


@router.put("/{project_id}/sources")
async def select_sources(payload: SourcesInput, project: Project, session: Session, user_id: CurrentUserId):
    ids = [t.jd_id for t in payload.targets]
    visible = await project_coach.rows(session, """SELECT id FROM jds WHERE user_id=:u
        AND deleted_at IS NULL AND id=ANY(CAST(:ids AS bigint[]))""", u=user_id, ids=ids)
    if len(visible) != len(ids) or sum(t.priority for t in payload.targets) > 1:
        raise HTTPException(422, "岗位选择无效")
    if payload.resume_id is not None and not await session.scalar(text(
        "SELECT id FROM resumes WHERE id=:id AND user_id=:u AND deleted_at IS NULL"
    ), {"id": payload.resume_id, "u": user_id}):
        raise HTTPException(404, "找不到简历")
    await session.execute(text("""UPDATE coach_projects SET resume_id=:resume,
        targets=CAST(:targets AS jsonb), revision=revision+1 WHERE id=:p"""),
        {"p": project, "resume": payload.resume_id,
         "targets": json.dumps([t.model_dump(mode="json") for t in payload.targets])})
    await session.commit()
    return payload


@router.post("/{project_id}/resumes", status_code=201)
async def new_resume(payload: ResumeInput, project: Project, session: Session, user_id: CurrentUserId):
    resume_id = await session.scalar(text("""INSERT INTO resumes(user_id,source,title,content_md)
        VALUES (:u,'markdown_paste',:title,:content) RETURNING id"""),
        {"u": user_id, "title": payload.title, "content": payload.content})
    await session.commit()
    return {"id": resume_id, "title": payload.title}


@router.get("/{project_id}/resumes/{resume_id}")
async def get_resume(resume_id: int, project: Project, session: Session, user_id: CurrentUserId):
    data = await project_coach.rows(session, """SELECT id, title, content_md AS content, updated_at
        FROM resumes WHERE id=:id AND user_id=:u AND deleted_at IS NULL""", id=resume_id, u=user_id)
    if not data:
        raise HTTPException(404, "找不到简历")
    return data[0]


@router.put("/{project_id}/resumes/{resume_id}")
async def update_resume(resume_id: int, payload: ResumeInput, project: Project,
                        session: Session, user_id: CurrentUserId):
    saved = await session.scalar(text("""UPDATE resumes SET title=:title, content_md=:content,
        parsed_chunks='[]', parse_model=NULL, updated_at=now()
        WHERE id=:id AND user_id=:u AND updated_at=:stamp AND deleted_at IS NULL RETURNING id"""),
        {"id": resume_id, "u": user_id, "title": payload.title, "content": payload.content,
         "stamp": payload.updated_at})
    if saved is None:
        raise HTTPException(409, "简历已更新，请重新打开")
    await session.commit()
    return {"id": saved, "title": payload.title}


@router.post("/{project_id}/turns")
async def coach_turn(payload: TurnInput, project: Project, session: Session, user_id: CurrentUserId,
                     request: Request):
    if payload.mode == "auto":
        prior = await project_coach.saved_turn(session, project, payload.turn_id)
        if prior:
            return prior
        prompt = request.app.state.prompt_versions[("project_coach", "v1.2.1")]
        payload = await project_interview.resolve_mode(session, project, user_id, payload, prompt)
    if payload.mode in ("start", "answer", "finish"):
        prompt = request.app.state.prompt_versions[("project_coach", "v1.2.0")]
        return await project_interview.run(session, project, user_id, payload, prompt)
    prompt = request.app.state.prompt_versions[("project_coach", "v1.1.1")]
    for attempt in range(2):
        try:
            return await project_coach.coach(session, project, user_id, payload.turn_id,
                                             payload.content, payload.mode, prompt,
                                             reasoning_effort=payload.reasoning_effort)
        except HTTPException as exc:
            if exc.status_code != 409 or attempt:
                raise
            await session.rollback()
