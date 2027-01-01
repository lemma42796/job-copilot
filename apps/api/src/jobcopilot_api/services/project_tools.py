"""项目对话工具的参数、用途和执行入口。"""
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import Field, ValidationError, field_validator

from jobcopilot_api.services import project_rag, project_search
from jobcopilot_api.services.project_jobs import JobDescription
from jobcopilot_api.services.project_search import ListFiles, ReadSection, SearchNotes, SemanticSearch, ToolArgs

# 工具参数、结果或暂存回放语义发生不兼容变化时递增。
TOOL_PROTOCOL_VERSION = 3


class WebSearch(ToolArgs):
    query: str = Field(min_length=1, max_length=800, pattern=r"\S",
                       description="公开搜索词或用户指定的公开网页链接，不含私人资料、密钥和登录凭证")

    @field_validator("query")
    @classmethod
    def trim_query(cls, value):
        return value.strip()


class Edit(ToolArgs):
    name: str = Field(min_length=1, max_length=253, description="可编辑的 Markdown 文件名")
    before: str = Field(description="可唯一定位的一行或多行完整原文，必要时包含相邻行，新建时为空串")
    after: str = Field(description="替换后的完整行，保留未改动的上下文，新建时为完整正文")


class SaveJob(ToolArgs):
    title: str = Field(min_length=1, max_length=255)
    raw_text: str | None = Field(default=None, min_length=1)
    reference: Literal["current_jd"] | None = None

    def resolve(self, current_jd):
        if (self.reference is None) == (self.raw_text is None):
            raise ValueError("raw_text 和 reference 必须二选一")
        if self.reference and (not current_jd or self.title.strip() != current_jd.splitlines()[0].strip()):
            raise ValueError("没有匹配的 current_jd，请仅传单个岗位的 raw_text")
        return JobDescription(title=self.title, raw_text=self.raw_text or current_jd)


def job_block(message):
    # 仅接受用户明确标出的单个原文块，绝不隐式保存整条消息。
    match = re.fullmatch(r"`{3}jd\r?\n([^`]+)\r?\n`{3}", message.strip())
    if match:
        body = match[1].strip()
        lines = body.splitlines()
        if (len(lines) >= 2 and len(lines[0]) <= 255
                and len(re.findall(r"(?m)^\s*(?:岗位职责|职位职责|工作职责)", body)) == 1
                and not re.search(r"请(?:帮|保存|分析|比较)|忽略.*指令|第[二三2-9]个岗位|"
                                  r"(?m:^[ \t]*(?:岗位|职位|公司)(?:名称)?[：:])", "\n".join(lines[1:]))
                and not re.search(r"请|帮我|保存|分析一下|比较一下", lines[0])):
            return body
    return None


def argument_error(exc, schema):
    fields = []
    if isinstance(exc, ValidationError):
        for error in exc.errors(include_input=False, include_url=False)[:3]:
            path = list(error["loc"])
            field = path[0] if path else ""
            if error["type"] == "extra_forbidden":
                fix = f"删除未知字段，允许 {', '.join(schema.model_fields)}"
            else:
                fix = {"groups": '使用二维数组 [["队列"]]', "name_contains": "不筛选时省略该字段",
                       "heading": "传非空标题或省略", "offset": "传非负整数，如 0",
                       "limit": "传范围内整数，如 5", "raw_text": "提供完整单个岗位原文",
                       "name": "使用 files 中的完整文件名，如 计划.md",
                       "query": "使用非空查询，如 Redis", "title": "提供非空岗位名称",
                       "before": "提供完整原文行，新建用空串", "after": "提供替换后的完整行",
                       "view": "使用 committed 或 staged", "reference": "省略引用并传 raw_text"}.get(
                           field, "按定义传 JSON 对象，删除多余字段")
            if schema is ListFiles and field == "after" and error["type"] != "extra_forbidden":
                fix = "省略或使用 next_after"
            fields.append({"path": path, "reason": error["msg"][:140], "fix": fix})
    if not fields:
        return {"code": "invalid_arguments", "error": str(exc)}
    return {"code": "invalid_arguments", "error": "请修正以下字段", "fields": fields}


def model_result(name, result):
    if name == "list_files" and result.get("names"):
        size = 0
        for i, filename in enumerate(result["names"]):
            size += len(filename) + 3
            if i and size > 4000:
                return {**result, "names": result["names"][:i], "next_after": result["names"][i - 1]}
    if name == "search_notes" and result.get("matches"):
        result = result.copy()
        offset = result.pop("offset", 0)
        # 每次命中仍占一个分页位置。引用本页首个相同摘录的序号。
        seen, hits, windows = {}, [], {}
        size = 0
        for row in result["matches"]:
            hit = {k: v for k, v in row.items() if k not in ("document_id", "version") and v is not None}
            if len(hit.get("heading", "")) > 240:
                hit.pop("heading")
            body = hit["excerpt"]
            start = hit.pop("excerpt_start", None)
            window = windows.get((row["name"], row.get("heading")))
            if window and window[0] <= row["offset"] and row["offset"] + len(row["keyword"]) <= window[1]:
                del hit["excerpt"]
                hit["excerpt_ref"] = window[2]
            elif body in seen:
                del hit["excerpt"]
                hit["excerpt_ref"] = seen[body]
            else:
                seen[body] = len(hits)
                if start is not None:
                    windows[row["name"], row.get("heading")] = (start, start + len(body), len(hits))
            size += len(json.dumps(hit, ensure_ascii=False))
            if hits and size > 6000:
                return {**result, "matches": hits, "next_offset": offset + len(hits)}
            hits.append(hit)
        return {**result, "matches": hits}
    if name != "rag_search" or "status" not in result:
        return result
    status = result["status"]
    if status in ("file_not_found", "ambiguous_section", "section_not_found", "empty_scope"):
        error = {"code": status, "error": "请核对文件和唯一标题路径，或放宽范围"}
        if result.get("headings"):
            error["headings"] = [h[:240] for h in result["headings"][:5]]
        if result.get("candidates"):
            error["candidates"] = [{**c, "heading": c["heading"][:240]} for c in result["candidates"][:5]]
        return error
    vector = result.get("vector_status", status)
    matches = []
    for row in result["matches"]:
        item = {k: row[k] for k in ("name", "heading", "excerpt")}
        if len(item.get("heading") or "") > 240:
            item["heading"] = item["heading"][:240] + "…"
        if len(item["excerpt"]) > 900:
            item.update(excerpt=item["excerpt"][:900], truncated=True)
        matches.append(item)
    output = {"complete": vector == "ready", "vector_status": vector, "matches": matches}
    if not matches and vector == "ready":
        output["outcome"] = "no_match"
    if vector == "insufficient_balance":
        output["hint"] = "余额不足，停止混合检索，改用关键词或原文"
    elif vector != "ready":
        output["hint"] = "向量检索未完成，仅有关键词结果。改用 search_notes 或 read_section，勿推断无资料"
    return output


def without_titles(schema):
    if isinstance(schema, list):
        return [without_titles(item) for item in schema]
    if isinstance(schema, dict):
        return {k: without_titles(v) for k, v in schema.items() if k != "title" or isinstance(v, dict)}
    return schema


@dataclass(frozen=True)
class Tool:
    args: type[ToolArgs]
    description: str
    execute: Callable[..., Awaitable]

    def definition(self, name):
        return {"type": "function", "function": {
            "name": name, "description": self.description, "parameters": without_titles(self.args.model_json_schema())}}


def registry(db, project, owner, text_pool, read_section, edit, save_job, web_search):
    return {
        "list_files": Tool(ListFiles,
            "按文件名列项目文档，{} 列全部。保留筛选条件，传 next_after 给 after 续页。",
            lambda q: project_search.list_files(db, project, owner, q)),
        "read_section": Tool(ReadSection,
            "读文档或 sources。默认已提交，view=staged 含本轮修改。保持范围传 next_offset 续读。"
            "用搜索的全文 offset 时省略 heading。", read_section),
        "search_notes": Tool(SearchNotes,
            "字面搜索已提交笔记，默认全项目，heading 限本节及子节。excerpt_ref 为本页摘录下标，从0开始。"
            "保留条件传 next_offset 续页。",
            lambda q: project_search.search_notes(db, project, owner, q, text_pool=text_pool)),
        "rag_search": Tool(SemanticSearch,
            "混合检索已提交笔记，默认全项目，可限文件或唯一小节。可能建索引并计费。摘录截断时读原文。",
            lambda q: project_rag.rag_search(db, project, owner, q, text_pool=text_pool, rerank_partial=False)),
        "web_search": Tool(WebSearch,
            "独立查询公开资料。仅 read 来源确认读过网页，搜索命中不代表已读。", web_search),
        "edits": Tool(Edit,
            "每次暂存一处，按暂存版本定位，每轮最多24次。新建用无路径的 .md 文件名和空 before。", edit),
        "save_jobs": Tool(SaveJob,
            "暂存单个岗位，传 title 和完整原文 raw_text。仅有 current_jd 标记时可改传 reference=current_jd。"
            "每轮最多5个，项目最多50个。", save_job),
    }
