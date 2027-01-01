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

OWNED_DOCUMENTS = """FROM project_documents d JOIN projects p ON p.id=d.project_id
    WHERE d.project_id=:project AND p.user_id=:owner"""
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*)")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)")


class ToolArgs(BaseModel, extra="forbid", strict=True):
    pass


class ReadSection(ToolArgs):
    name: FileName
    heading: Heading | None = None
    offset: int = Field(default=0, ge=0, description="所选范围内从零开始的字符偏移")


class ListFiles(ToolArgs):
    name_contains: FileName | None = None
    after: FileName | None = None
    limit: int = Field(default=20, ge=1, le=50)


class SearchNotes(ToolArgs):
    offset: int = Field(default=0, ge=0, description="结果分页偏移，续页传 next_offset")
    limit: int = Field(default=12, ge=1, le=50, description="每页命中数")
    groups: list[KeywordGroup] = Field(min_length=1, max_length=8, description="关键词组，组内或、组间且")
    name: FileName | None = None
    heading: Heading | None = None


class SemanticSearch(ToolArgs):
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
    found = await db.scalar(text("SELECT id FROM projects WHERE id=:project AND user_id=:owner"),
                            {"project": project, "owner": owner})
    if found is None:
        raise HTTPException(404, "找不到项目")


async def list_files(db: AsyncSession, project: int, owner: int, req: ListFiles) -> dict:
    result = await db.execute(text("""
        SELECT ARRAY(
            SELECT d.name FROM project_documents d WHERE d.project_id=p.id
                AND (CAST(:name_contains AS text) IS NULL
                     OR strpos(lower(d.name), lower(:name_contains)) > 0)
                AND (CAST(:after_name AS text) IS NULL OR d.name > :after_name)
            ORDER BY d.name LIMIT :limit
        ) AS names
        FROM projects p WHERE p.id=:project AND p.user_id=:owner
    """), {"project": project, "owner": owner, "name_contains": req.name_contains,
           "after_name": req.after, "limit": req.limit + 1})
    page = result.mappings().one_or_none()
    if page is None:
        raise HTTPException(404, "找不到项目")
    names = page["names"][:req.limit]
    return {"names": names, "next_after": names[-1] if len(page["names"]) > req.limit else None}


async def search_notes(
    db: AsyncSession, project: int, owner: int, req: SearchNotes, *, text_pool: ProjectTextPool | None = None,
) -> dict:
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
            return {"matches": [], "next_offset": None}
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
        ), eligible AS (
            SELECT s.*, lower(substr(s.content,s.lo,s.hi-s.lo)) AS body
            FROM scopes s
            WHERE NOT EXISTS (
                SELECT 1 FROM keyword_groups g WHERE NOT EXISTS (
                    SELECT 1 FROM jsonb_array_elements_text(g.terms) t(word)
                    WHERE strpos(lower(substr(s.content,s.lo,s.hi-s.lo)),lower(t.word))>0
                )
            )
        ), page AS (
            SELECT s.id, s.name, s.version, s.heading, s.lo, s.hi, g.group_no,
                   t.word, s.lo + h.pos - 1 AS absolute_pos
            FROM eligible s CROSS JOIN keyword_groups g
            CROSS JOIN LATERAL (SELECT DISTINCT word FROM jsonb_array_elements_text(g.terms) t(word)) t
            CROSS JOIN LATERAL (
                WITH RECURSIVE hits(pos,n) AS (
                    SELECT strpos(s.body,lower(t.word)), 1
                    UNION ALL
                    SELECT h.pos + f.delta, h.n+1 FROM hits h
                    CROSS JOIN LATERAL (
                        SELECT strpos(substr(s.body,h.pos+1),lower(t.word)) AS delta
                    ) f WHERE h.pos>0 AND f.delta>0 AND h.n<:take
                )
                SELECT pos FROM hits WHERE pos>0
            ) h
            ORDER BY s.name,s.id,s.lo,absolute_pos,g.group_no,t.word
            LIMIT :page_size OFFSET :skip
        )
        SELECT p.id AS document_id,p.name,p.version,p.heading,p.group_no AS "group",
               p.word AS keyword,p.absolute_pos-1 AS "offset",
               p.absolute_pos-length(replace(left(d.content,p.absolute_pos-1),chr(10),'')) AS line,
               substr(d.content,greatest(p.lo,p.absolute_pos-60),
                      least(220,p.hi-greatest(p.lo,p.absolute_pos-60))) AS excerpt
        FROM page p JOIN docs d ON d.id=p.id
        ORDER BY p.name,p.id,p.lo,p.absolute_pos,p.group_no,p.word
    """), {**args, "scopes": json.dumps(scopes), "section_only": req.heading is not None,
           "take": req.offset + req.limit + 1, "page_size": req.limit + 1, "skip": req.offset})
    matches = [dict(row) for row in result.mappings()]
    return {"matches": matches[:req.limit],
            "next_offset": req.offset + req.limit if len(matches) > req.limit else None}
