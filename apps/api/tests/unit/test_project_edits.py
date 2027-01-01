from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from jobcopilot_api.services import project_edits
from jobcopilot_api.services.project_tools import Edit


@pytest.mark.parametrize("source,before,after,expected", [
    ("A\nB\nC", "B", "X", "A\nX\nC"),
    ("A\nB \nB", "B", "X", "A\nB \nX"),
    ("A\r\nB  \r\nC", "B", "X", "A\r\nX\r\nC"),
    ("A\n  B\n C\nD", "B\nC\n", "X\n", "A\nX\nD"),
    ("“Redis”—复习", '"Redis"-复习', "完成", "完成"),
    ("A\nB\nC\nB", "C\nB", "C\nX", "A\nB\nC\nX"),
])
def test_match_lines(source, before, after, expected):
    assert project_edits.replace_local(source, before, after) == expected


@pytest.mark.parametrize("source", ["已完成 B", "B 已完成", "B\nB", " B\n  B", "C"])
def test_missing_or_ambiguous(source):
    with pytest.raises(ValueError):
        project_edits.replace_local(source, "B", "X")


@pytest.mark.parametrize("content,writable", [("用户修改", True), ("原文", False), ("原文", True)])
async def test_commit_rechecks_latest_text_and_permission(monkeypatch, content, writable):
    db = AsyncMock()
    current = [{"name": "a.md", "content": "用户新增\n" + content, "agent_writable": writable}]
    monkeypatch.setattr(project_edits, "rows", AsyncMock(return_value=current))
    edits = [Edit(name="a.md", before="原文", after="中间"), Edit(name="a.md", before="中间", after="最终")]
    if writable and content == "原文":
        await project_edits.commit_edits(db, 1, 2, edits)
        assert db.scalar.await_args.args[1]["content"] == "用户新增\n最终"
    else:
        with pytest.raises(HTTPException) as exc:
            await project_edits.commit_edits(db, 1, 2, edits)
        assert exc.value.status_code == 409
        assert db.scalar.await_count == 1  # 仅执行项目更新，外层事务回滚
