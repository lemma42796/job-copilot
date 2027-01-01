"""项目所有权由路由依赖统一检查，子资源查询再限定 project_id。"""
import asyncio
import json
from datetime import date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse
from starlette.concurrency import run_in_threadpool

from jobcopilot_api.infra import telemetry
from jobcopilot_api.infra.auth import CurrentUserId
from jobcopilot_api.infra.db import get_session, get_sessionmaker
from jobcopilot_api.llm.tiers import ChatModel
from jobcopilot_api.project_memory import GUIDE_NAME, PROJECT_GUIDE
from jobcopilot_api.services import project_sessions, project_vectors
from jobcopilot_api.services.project_jobs import MAX_TARGETS, JobDescription, attach_jobs
from jobcopilot_api.services.project_search import SemanticSearch
from jobcopilot_api.services.project_sessions import (
    MessageInput, RunStatus, SessionEvent, SessionItem, SessionView, TurnInput, rows,
)
from jobcopilot_api.services.resume_files import MAX_RESUME_CHARS, MAX_RESUME_FILE_BYTES, read_resume_file

router = APIRouter(prefix="/projects", tags=["projects"])
Session = Annotated[AsyncSession, Depends(get_session)]


class ProjectInput(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class ProjectItem(BaseModel):
    id: int
    name: str
    sessions: list[SessionItem]


class ProjectNoteName(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=255, pattern=r"(?i)^[^/\\\x00]+\.md$")]


class DocumentInput(ProjectNoteName):
    content: str


class EditInput(BaseModel):
    content: str
    version: int = Field(ge=1)


async def owned_project(project_id: int, user_id: CurrentUserId, session: Session) -> int:
    found = await session.scalar(text(
        "SELECT id FROM projects WHERE id=:id AND user_id=:owner"
    ), {"id": project_id, "owner": user_id})
    if found is None:
        raise HTTPException(404, "找不到项目")
    return project_id


Project = Annotated[int, Depends(owned_project)]


@router.get("/chat-models")
async def chat_models(user_id: CurrentUserId) -> list[ChatModel]:
    return project_sessions.available_models()


@router.get("", response_model=list[ProjectItem])
async def list_projects(session: Session, user_id: CurrentUserId):
    return await rows(session, f"""SELECT p.id,p.name,coalesce((
        SELECT jsonb_agg(jsonb_build_object('id',s.id,'title',s.title) ORDER BY activity.id DESC)
        FROM project_sessions s {project_sessions.SESSION_ACTIVITY} WHERE s.project_id=p.id
    ), '[]'::jsonb) AS sessions
    FROM projects p WHERE p.user_id=:owner ORDER BY p.id DESC""", owner=user_id)


@router.post("", status_code=201, response_model=ProjectItem)
async def create_project(payload: ProjectInput, session: Session, user_id: CurrentUserId):
    project_id = await session.scalar(text(
        "INSERT INTO projects(user_id, name) VALUES (:owner, :name) RETURNING id"
    ), {"owner": user_id, "name": payload.name})
    await session.execute(text("""
        INSERT INTO project_documents(project_id, name, content, agent_writable)
        VALUES (:project, :name, :content, true)
    """), {"project": project_id, "name": GUIDE_NAME, "content": PROJECT_GUIDE})
    await project_sessions.create_session(session, project_id, default=True)
    await session.commit()
    return {"id": project_id, "name": payload.name, "sessions": []}


@router.get("/{project_id}/documents")
async def documents(project: Project, session: Session):
    rows = await session.execute(text(
        "SELECT id, name FROM project_documents WHERE project_id=:project ORDER BY id"
    ), {"project": project})
    return rows.mappings().all()


async def document_data(doc_id: int, project: int, session: AsyncSession, *, include_content=True):
    columns = "d.id,d.name,d.content,d.version" if include_content else "d.version"
    row = (await session.execute(text(f"""
        SELECT {columns},
            CASE WHEN t.state IS NULL THEN 'unindexed'
                 WHEN t.state='ready' AND NOT t.whole_document THEN 'partial'
                 ELSE t.state END AS index_state
        FROM project_documents d LEFT JOIN project_index_tasks t
            ON t.document_id=d.id AND t.version=d.version
        WHERE d.project_id=:project AND d.id=:id
    """), {"project": project, "id": doc_id})).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "找不到文件")
    return dict(row)


@router.get("/{project_id}/documents/{doc_id}")
async def read_document(doc_id: int, project: Project, session: Session):
    return await document_data(doc_id, project, session)


@router.post("/{project_id}/documents", status_code=201)
async def create_document(payload: DocumentInput, project: Project, session: Session):
    await session.execute(text("UPDATE projects SET revision=revision+1 WHERE id=:p"), {"p": project})
    row = (await session.execute(text("""
        INSERT INTO project_documents(project_id, name, content) VALUES (:project, :name, :content)
        ON CONFLICT (project_id, name) DO NOTHING RETURNING id, name
    """), {"project": project, **payload.model_dump()})).mappings().one_or_none()
    if row is None:
        raise HTTPException(409, "项目已有同名文件，请打开原文编辑")
    await session.commit()
    return dict(row)


@router.post("/{project_id}/documents/upload", status_code=201)
async def upload_document(file: UploadFile, project: Project, session: Session):
    data = await file.read(MAX_RESUME_FILE_BYTES + 1)
    if len(data) > MAX_RESUME_FILE_BYTES:
        raise HTTPException(413, "资料文件不能超过 10 MB")
    title, content, _ = await run_in_threadpool(read_resume_file, file.filename or "", data)
    name = title[:252] + ".md"
    return await create_document(DocumentInput(name=name, content=content), project, session)


@router.get("/{project_id}/legacy-notes")
async def available_notes(project: Project, session: Session, user_id: CurrentUserId):
    return await rows(session, """SELECT id,folder_path,title FROM notes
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
    await session.execute(text("UPDATE projects SET revision=revision+1 WHERE id=:p"), {"p": project})
    version = await session.scalar(text("""
        UPDATE project_documents SET content=:content, version=version+1
        WHERE project_id=:project AND id=:id AND version=:version RETURNING version
    """), {"project": project, "id": doc_id, **payload.model_dump()})
    if version is None:
        await read_document(doc_id, project, session)
        raise HTTPException(409, "原文已在其他窗口更新，请复制草稿后重新打开文件")
    await session.commit()
    return {"version": version}


@router.get("/{project_id}/documents/{doc_id}/index")
async def document_index(doc_id: int, project: Project, session: Session):
    row = await document_data(doc_id, project, session, include_content=False)
    return {"version": row["version"], "index_state": row["index_state"]}


@router.post("/{project_id}/search")
async def search_documents(payload: SemanticSearch, project: Project, session: Session, user_id: CurrentUserId):
    return await project_vectors.semantic_search(session, project, user_id, payload)


@router.get("/{project_id}/messages")
async def messages(project: Project, session: Session):
    session_id = await project_sessions.get_default(session, project)
    return await project_sessions.messages(session, session_id)


@router.post("/{project_id}/messages", status_code=201)
async def add_message(payload: MessageInput, project: Project, session: Session):
    session_id = await project_sessions.get_default(session, project)
    await project_sessions.require_session(session, project, session_id, lock=True)
    if await project_sessions.latest_run(session, session_id, open_only=True):
        raise HTTPException(409, "当前会话还有未完成的回复")
    message_id = await session.scalar(text(
        "INSERT INTO project_messages(project_id,session_id,content) VALUES (:project,:session,:content) RETURNING id"
    ), {"project": project, "session": session_id, "content": payload.content})
    await project_sessions.add_event(session, session_id, "user_message", {"content": payload.content})
    await session.commit()
    return {"id": message_id, "content": payload.content}


@router.get("/{project_id}/sessions", response_model=list[SessionItem])
async def list_sessions(project: Project, session: Session):
    return await rows(session, f"""SELECT s.id,s.title FROM project_sessions s
        {project_sessions.SESSION_ACTIVITY} WHERE s.project_id=:p ORDER BY activity.id DESC""", p=project)


@router.post("/{project_id}/sessions", status_code=201, response_model=SessionItem)
async def create_session(project: Project, session: Session, response: Response, payload: TurnInput | None = None):
    with telemetry.stage("chat.submit"):
        telemetry.set_trace_header(response.headers)
        saved = await project_sessions.start_session(session, project, payload)
        await session.commit()
    return saved


@router.get("/{project_id}/sessions/{session_id}", response_model=SessionView)
async def get_session_view(project: Project, session_id: int, session: Session):
    await project_sessions.require_session(session, project, session_id)
    return await project_sessions.session_view(session, session_id)


@router.get("/{project_id}/sessions/{session_id}/turns/latest", response_model=RunStatus | None)
async def get_latest_turn(project: Project, session_id: int, session: Session):
    await project_sessions.require_session(session, project, session_id)
    return await project_sessions.latest_run(session, session_id)


@router.post("/{project_id}/sessions/{session_id}/turns", status_code=202, response_model=RunStatus)
async def submit_turn(response: Response, payload: TurnInput, project: Project, session_id: int, session: Session):
    with telemetry.stage("chat.submit"):
        telemetry.set_trace_header(response.headers)
        run = await project_sessions.queue_turn(session, project, session_id, payload)
        await session.commit()
    return run


@router.get("/{project_id}/sessions/{session_id}/turns/{run_id}/stream", summary="订阅项目对话输出",
            response_class=EventSourceResponse,
            responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}})
async def stream_turn(
    project_id: int, session_id: int, run_id: int, user_id: CurrentUserId, delta: bool = False,
    cursor: Annotated[str, Query(pattern=r"^(?:[0-9a-f-]{36}:[1-9][0-9]{0,15}-0)?$")] = "",
) -> EventSourceResponse:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as db:
        found = await db.scalar(text("""SELECT r.id FROM project_turn_runs r
            JOIN project_sessions s ON s.id=r.session_id JOIN projects p ON p.id=s.project_id
            WHERE r.id=:run AND s.id=:session AND p.id=:project AND p.user_id=:owner"""),
            dict(run=run_id, session=session_id, project=project_id, owner=user_id))
    if found is None:
        raise HTTPException(404, "找不到对话")
    return EventSourceResponse(project_sessions.observe_turn(sessionmaker, run_id, delta=delta, cursor=cursor), ping=10)


@router.get("/{project_id}/sessions/{session_id}/turns/{run_id}/images/{image_index}")
async def get_turn_image(project: Project, session_id: int, run_id: int,
                         image_index: int, session: Session) -> str:
    await project_sessions.require_session(session, project, session_id)
    image = await session.scalar(text("""SELECT payload->'images'->>CAST(:image_index AS integer)
        FROM project_turn_runs WHERE id=:run AND session_id=:session"""),
        {"image_index": image_index, "run": run_id, "session": session_id}) if 0 <= image_index < 3 else None
    if image is None:
        raise HTTPException(404, "找不到图片")
    return image


@router.post("/{project_id}/sessions/{session_id}/turns/{run_id}/{action}", response_model=RunStatus)
async def control_turn(response: Response, project: Project, session_id: int, run_id: int,
                       action: Literal["pause", "resume"], session: Session):
    await project_sessions.require_session(session, project, session_id, lock=True)
    with telemetry.stage("chat.control"):
        telemetry.set_trace_header(response.headers)
        run = await project_sessions.control_turn(session, session_id, run_id, action)
        await session.commit()
    return run


@router.get("/{project_id}/sessions/{session_id}/log", response_model=list[SessionEvent])
async def session_log(project: Project, session_id: int, session: Session,
                      before: int | None = Query(default=None, ge=1), limit: int = Query(default=25, ge=1, le=50)):
    await project_sessions.require_session(session, project, session_id)
    return await rows(session, """SELECT id,run_id,kind,
            data #- '{result,continuation}' #- '{result,assistant_text}' #- '{result,assistant,reasoning_content}' AS data,created_at
        FROM project_session_events
        WHERE session_id=:id AND kind<>'model_transcript' AND (CAST(:before AS bigint) IS NULL OR id<:before)
        ORDER BY id DESC LIMIT :limit""", id=session_id, before=before, limit=limit)


class Target(BaseModel):
    jd_id: int
    interview_date: date | None = None
    priority: bool = False


class SourcesInput(BaseModel):
    resume_id: int | None = None
    targets: list[Target] = Field(max_length=MAX_TARGETS)
    revision: int | None = None


class ResumeInput(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_RESUME_CHARS)]
    updated_at: datetime | None = None


class JobDescriptionEdit(JobDescription):
    updated_at: datetime


@router.post("/{project_id}/jobs", status_code=201)
async def create_job_description(payload: JobDescription, project: Project, session: Session, user_id: CurrentUserId):
    jobs = await attach_jobs(session, project, user_id, [payload])
    await session.commit()
    return jobs[0]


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
    await session.execute(text("""UPDATE projects SET revision=revision+1
        WHERE user_id=:u AND targets @> CAST(:target AS jsonb)"""),
        {"u": user_id, "target": json.dumps([{"jd_id": job_id}])})
    await session.commit()
    return {"id": saved, "title": payload.title}


@router.get("/{project_id}/sources")
async def project_sources(project: Project, session: Session, user_id: CurrentUserId):
    state = (await rows(session, """
        SELECT resume_id,targets,revision,EXISTS (
            SELECT 1 FROM project_documents WHERE project_id=:p AND NOT agent_writable
                AND content ~ '[^[:space:]]'
        ) AS has_notes FROM projects WHERE id=:p
    """, p=project))[0]
    for key, table in [("jobs", "jds"), ("resumes", "resumes")]:
        state[key] = await rows(session,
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
    visible = await rows(session, """SELECT id FROM jds WHERE user_id=:u
        AND deleted_at IS NULL AND id=ANY(CAST(:ids AS bigint[]))""", u=user_id, ids=ids)
    if len(visible) != len(ids) or sum(t.priority for t in payload.targets) > 1:
        raise HTTPException(422, "岗位选择无效")
    if payload.resume_id is not None and not await session.scalar(text(
        "SELECT id FROM resumes WHERE id=:id AND user_id=:u AND deleted_at IS NULL"
    ), {"id": payload.resume_id, "u": user_id}):
        raise HTTPException(404, "找不到简历")
    revision = await session.scalar(text("SELECT revision FROM projects WHERE id=:p FOR NO KEY UPDATE"),
                                    {"p": project})
    if payload.revision is not None and payload.revision != revision:
        raise HTTPException(409, "项目资料已更新，请确认当前选择再保存")
    changed = await session.scalar(text("""UPDATE projects SET resume_id=:resume,
        targets=CAST(:targets AS jsonb), revision=revision+1 WHERE id=:p
        AND (resume_id IS DISTINCT FROM :resume OR targets IS DISTINCT FROM CAST(:targets AS jsonb))
        RETURNING revision"""), {"p": project, "resume": payload.resume_id,
        "targets": json.dumps([t.model_dump(mode="json") for t in payload.targets])})
    await session.commit()
    return {"targets": payload.targets, "resume_id": payload.resume_id, "revision": changed or revision}


@router.post("/{project_id}/resumes", status_code=201)
async def new_resume(payload: ResumeInput, project: Project, session: Session, user_id: CurrentUserId):
    return await insert_resume(session, user_id, payload.title, payload.content, "markdown_paste")


@router.post("/{project_id}/resumes/upload", status_code=201)
async def upload_resume_file(file: UploadFile, project: Project, session: Session, user_id: CurrentUserId):
    data = await file.read(MAX_RESUME_FILE_BYTES + 1)
    if len(data) > MAX_RESUME_FILE_BYTES:
        raise HTTPException(413, "简历文件不能超过 10 MB")
    title, content, source = await run_in_threadpool(read_resume_file, file.filename or "", data)
    return await insert_resume(session, user_id, title, content, source)


async def insert_resume(session, user_id, title, content, source):
    resume_id = await session.scalar(text("""INSERT INTO resumes(user_id,source,title,content_md)
        VALUES (:u,:source,:title,:content) RETURNING id"""),
        {"u": user_id, "source": source, "title": title, "content": content})
    await session.commit()
    return {"id": resume_id, "title": title}


@router.get("/{project_id}/resumes/{resume_id}")
async def get_resume(resume_id: int, project: Project, session: Session, user_id: CurrentUserId):
    data = await rows(session, """SELECT id, title, content_md AS content, updated_at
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
    await session.execute(text("""
        UPDATE projects SET revision=revision+1 WHERE user_id=:u AND resume_id=:id
    """), {"u": user_id, "id": resume_id})
    await session.commit()
    return {"id": saved, "title": payload.title}


@router.post("/{project_id}/turns")
async def legacy_project_turn(
    response: Response, payload: TurnInput, project: Project, session: Session,
):
    """兼容原项目对话接口，新界面通过会话接口提交并查询进度。"""
    session_id = await project_sessions.get_default(session, project)
    prior = await project_sessions.saved_turn(session, session_id, payload.turn_id)
    if prior:
        return prior
    with telemetry.stage("chat.submit"):
        telemetry.set_trace_header(response.headers)
        run = await project_sessions.queue_turn(session, project, session_id, payload)
        token = run["turn_id"]
        await session.commit()
    while run["state"] in ("queued", "running", "pausing"):
        await asyncio.sleep(0.5)
        run = (await rows(session, """SELECT id,state,error FROM project_turn_runs
            WHERE id=:id AND session_id=:session""", id=run["id"], session=session_id))[0]
        await session.commit()
    if run["state"] == "succeeded":
        return await project_sessions.saved_turn(session, session_id, token)
    raise HTTPException(503 if run["state"] in ("paused", "interrupted") else 502,
                        run["error"] or "此轮已暂停，请打开项目会话继续")
