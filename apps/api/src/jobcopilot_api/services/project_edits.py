"""Match a memory edit against the latest document, preserving unrelated text."""
import re

from fastapi import HTTPException
from sqlalchemy import text

from jobcopilot_api.services.project_sessions import rows
from jobcopilot_api.services.project_tools import Edit

_PUNCTUATION = str.maketrans({
    char: replacement
    for chars, replacement in (
        ("‐‑‒–—―−", "-"), ("‘’‚‛", "'"), ("“”„‟", '"'),
        ("\u00a0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000", " "),
    )
    for char in chars
})


class EditError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.feedback = {"code": code, "error": message, **details}


def _normalize(line: str) -> str:
    return line.strip().translate(_PUNCTUATION)


def _unique_offset(source: str, pattern: str) -> int:
    start = source.find(pattern)
    second = source.find(pattern, start + 1) if start >= 0 else -1
    if second >= 0:
        raise EditError("multiple_matches", "多处匹配，请在 before 和 after 加入相邻完整行",
                        lines=[source.count("\n", 0, i) + 1 for i in (start, second)])
    return start


def replace_local(source: str, before: str, after: str) -> str:
    if not before.strip():
        raise EditError("already_exists", "文件已存在，请读取暂存版本并提供非空原文")
    # 在行边界定位，避免将“第 1 题”匹配到“第 1 题已完成”。
    lines = source.split("\n")
    expected = before.removesuffix("\n").split("\n")
    for normalize in (lambda line: line.removesuffix("\r"), str.rstrip, str.strip, _normalize):
        body = "\n" + "\n".join(map(normalize, lines)) + "\n"
        pattern = "\n" + "\n".join(map(normalize, expected)) + "\n"
        pos = _unique_offset(body, pattern)
        if pos < 0:
            continue
        first = body.count("\n", 0, pos)
        last = first + len(expected) - 1
        if before.endswith("\n") and last == len(lines) - 1:
            continue
        start = sum(len(line) + 1 for line in lines[:first])
        end = start + sum(len(line) + 1 for line in lines[first:last + 1])
        if not before.endswith("\n"):
            end -= 1 + int(lines[last].endswith("\r"))
        return source[:start] + after + source[end:]
    raise EditError("no_match", "原文未命中，请用 read_section 的 staged 视图核对完整行",
                    expected=before[:100])


def apply_edits(edits: list[Edit], existing, originals, writable):
    updated = {}
    for edit in edits:
        name = edit.name
        if name not in existing and name not in updated:
            if edit.before or not re.fullmatch(r"[^/\\\x00\r\n]{1,250}\.md", name):
                raise EditError("invalid_create", "文件不存在，新建请用无路径的 .md 文件名和空 before")
            updated[name] = edit.after
            continue
        if name not in updated and (name not in writable or name not in originals):
            raise EditError("read_only", "该文件只读，停止修改，在对话中回复")
        old = updated.get(name, originals.get(name, ""))
        updated[name] = replace_local(old, edit.before, edit.after)
    return updated


async def commit_edits(db, project: int, owner: int, edits: list[Edit]):
    # 与手动编辑保持相同锁顺序。版本号仍供编辑器和索引使用。
    found = await db.scalar(text("""UPDATE projects SET revision=revision+1
        WHERE id=:p AND user_id=:u RETURNING id"""), {"p": project, "u": owner})
    if found is None:
        raise HTTPException(404, "找不到项目")
    names = sorted({edit.name for edit in edits})
    locked = await rows(db, """SELECT name,content,agent_writable FROM project_documents
        WHERE project_id=:p AND name=ANY(CAST(:names AS text[])) ORDER BY id FOR UPDATE""",
        p=project, names=names)
    originals = {doc["name"]: doc["content"] for doc in locked}
    writable = {doc["name"] for doc in locked if doc["agent_writable"]}
    try:
        updated = apply_edits(edits, originals.keys(), originals, writable)
    except ValueError as exc:
        raise HTTPException(409, "目标原文或写入权限已变化，未提交修改，请重新发送") from exc
    for name, content in updated.items():
        if name in originals:
            sql = """UPDATE project_documents SET content=:content, version=version+1
                WHERE project_id=:p AND name=:name AND agent_writable RETURNING id"""
        else:
            sql = """INSERT INTO project_documents(project_id,name,content,agent_writable)
                VALUES (:p,:name,:content,true) ON CONFLICT DO NOTHING RETURNING id"""
        if await db.scalar(text(sql), {"p": project, "name": name, "content": content}) is None:
            raise HTTPException(409, "项目记忆已更新，请重新发送")
