"""当前项目的 Markdown 原文检索。"""
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.infra.project_text_pool import PROJECT_TEXT_POOL_MIN_CHARS, ProjectTextPool

FileName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Heading = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
KeywordGroup = Annotated[list[Keyword], Field(min_length=1, max_length=8)]

OWNED_DOCUMENTS = """FROM coach_documents d JOIN coach_projects p ON p.id=d.project_id
    WHERE d.project_id=:project AND p.user_id=:owner"""
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*)")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)")


class ReadSection(BaseModel):
    name: FileName
    heading: Heading | None = None
    offset: int = Field(default=0, ge=0)


class ListFiles(BaseModel):
    name_contains: FileName | None = None
    after: FileName | None = None
    limit: int = Field(default=20, ge=1, le=50)


class SearchNotes(BaseModel):
    groups: list[KeywordGroup] = Field(min_length=1, max_length=8)
    name: FileName | None = None
    heading: Heading | None = None


class SemanticSearch(BaseModel):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    name: FileName | None = None
    heading: Heading | None = None


@dataclass
class Section:
    path: tuple[str, ...]
    start: int
    end: int


def find_sections(content: str, heading: str) -> list[Section]:
    """按标题或完整路径定位，父章节包括其子章节。"""
    sections: list[Section] = []
    stack: list[tuple[int, Section]] = []
    fence = ""
    offset = 0
    for line in content.splitlines(keepends=True):
        start = offset
        offset += len(line)
        marker = _FENCE.match(line)
        if fence:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not marker[2].strip()):
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        match = _HEADING.match(line)
        if not match:
            continue
        level = len(match[1])
        title = re.sub(r"[ \t]+#+[ \t]*$", "", match[2]).strip()
        while stack and stack[-1][0] >= level:
            _, section = stack.pop()
            section.end = start
        path = (*stack[-1][1].path, title) if stack else (title,)
        section = Section(path, start, len(content))
        stack.append((level, section))
        if title == heading or " / ".join(path) == heading:
            sections.append(section)
    return sections


def _find_sections_in_documents(contents: list[str], heading: str) -> list[list[Section]]:
    return [find_sections(content, heading) for content in contents]


async def find_document_sections(
    db: AsyncSession, documents: Sequence[RowMapping], heading: str, *, text_pool: ProjectTextPool | None,
) -> list[list[Section]]:
    contents = [doc["content"] for doc in documents]
    if text_pool is not None and sum(map(len, contents)) >= PROJECT_TEXT_POOL_MIN_CHARS:
        # 等待子进程时释放只读事务占用的连接。
        await db.commit()
        return await text_pool.run(_find_sections_in_documents, contents, heading)
    return _find_sections_in_documents(contents, heading)


def excerpt(content: str, req: ReadSection) -> dict:
    start, end = 0, len(content)
    if req.heading:
        matches = find_sections(content, req.heading)
        if len(matches) != 1:
            return {"error": "找不到小节" if not matches else "小节重名，请使用完整标题路径或原文偏移",
                    "headings": [" / ".join(s.path) for s in matches]}
        start, end = matches[0].start, matches[0].end
    offset = min(start + req.offset, end)
    return {"text": content[offset:min(offset + 8000, end)], "length": end - start,
            "line": content.count("\n", 0, offset) + 1, "file_offset": offset}


async def check_owner(db: AsyncSession, project: int, owner: int) -> None:
    found = await db.scalar(text("SELECT id FROM coach_projects WHERE id=:project AND user_id=:owner"),
                            {"project": project, "owner": owner})
    if found is None:
        raise HTTPException(404, "找不到项目")


async def list_files(db: AsyncSession, project: int, owner: int, req: ListFiles, *,
                     revision: int) -> dict:
    # 在同一个查询中检查版本，避免列出本轮版本快照之外的文件。
    result = await db.execute(text("""
        SELECT p.revision, ARRAY(
            SELECT d.name FROM coach_documents d WHERE d.project_id=p.id
                AND (CAST(:name_contains AS text) IS NULL
                     OR strpos(lower(d.name), lower(:name_contains)) > 0)
                AND (CAST(:after_name AS text) IS NULL OR d.name > :after_name)
            ORDER BY d.name LIMIT :limit
        ) AS names
        FROM coach_projects p WHERE p.id=:project AND p.user_id=:owner
    """), {"project": project, "owner": owner, "name_contains": req.name_contains,
           "after_name": req.after, "limit": req.limit + 1})
    page = result.mappings().one_or_none()
    if page is None:
        raise HTTPException(404, "找不到项目")
    if page["revision"] != revision:
        raise HTTPException(409, "项目资料已更新，请重新发送")
    names = page["names"][:req.limit]
    return {"names": names, "next_after": names[-1] if len(page["names"]) > req.limit else None}


async def search_notes(
    db: AsyncSession, project: int, owner: int, req: SearchNotes, *, text_pool: ProjectTextPool | None = None,
) -> list[dict]:
    args = {"project": project, "owner": owner, "name": req.name, "groups": json.dumps(req.groups)}
    # SQL 在原文上做整词串匹配。Python 只为 Markdown 标题提供字符范围。
    documents = OWNED_DOCUMENTS + " AND (CAST(:name AS text) IS NULL OR d.name=:name)"
    scopes = []
    if req.heading:
        result = await db.execute(text("SELECT d.id, d.version, d.content " + documents), args)
        matches = result.mappings().all()
        sections_by_doc = await find_document_sections(db, matches, req.heading, text_pool=text_pool)
        for doc, sections in zip(matches, sections_by_doc, strict=True):
            scopes.extend({"id": doc["id"], "version": doc["version"], "lo": s.start + 1,
                           "hi": s.end + 1, "heading": " / ".join(s.path)}
                          for s in sections)
        if not scopes:
            return []
    result = await db.execute(text("""
        WITH docs AS (
            SELECT d.id, d.name, d.version, d.content
    """ + documents + """
        ), scopes AS (
            SELECT d.*, 1 AS lo, length(d.content)+1 AS hi, NULL::text AS heading
            FROM docs d WHERE NOT :section_only
            UNION ALL
            SELECT d.*, s.lo, s.hi, s.heading
            FROM docs d JOIN jsonb_to_recordset(CAST(:scopes AS jsonb))
                AS s(id bigint, version int, lo int, hi int, heading text)
                ON s.id=d.id AND s.version=d.version
        ), keyword_groups AS (
            SELECT terms, group_no
            FROM jsonb_array_elements(CAST(:groups AS jsonb)) WITH ORDINALITY AS g(terms, group_no)
        )
        SELECT s.id AS document_id, s.name, s.version, s.heading, found.hits
        FROM scopes s
        CROSS JOIN LATERAL (
            SELECT count(*) AS matched_groups, jsonb_agg(jsonb_build_object(
                'group', g.group_no, 'keyword', hit.keyword, 'offset', s.lo+hit.pos-2,
                'line', 1+length(prefix.body)-length(replace(prefix.body, chr(10), '')),
                'excerpt', substr(s.content, greatest(s.lo,s.lo+hit.pos-61),
                    least(s.hi,greatest(s.lo,s.lo+hit.pos-61)+220)-greatest(s.lo,s.lo+hit.pos-61))
            ) ORDER BY g.group_no) AS hits
            FROM keyword_groups g
            CROSS JOIN LATERAL (
                SELECT term.keyword, strpos(lower(substr(s.content,s.lo,s.hi-s.lo)), lower(term.keyword)) AS pos
                FROM jsonb_array_elements_text(g.terms) AS term(keyword)
                WHERE strpos(lower(substr(s.content,s.lo,s.hi-s.lo)), lower(term.keyword)) > 0
                ORDER BY pos, term.keyword LIMIT 1
            ) hit
            CROSS JOIN LATERAL (SELECT left(s.content,s.lo+hit.pos-2) AS body) prefix
        ) found
        WHERE found.matched_groups = (SELECT count(*) FROM keyword_groups)
        ORDER BY s.name,s.lo LIMIT 12
    """), {**args, "scopes": json.dumps(scopes), "section_only": req.heading is not None})
    return [dict(row) for row in result.mappings()]
