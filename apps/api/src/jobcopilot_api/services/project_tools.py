"""项目对话工具的参数、用途和执行入口。"""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic import Field

from jobcopilot_api.services import project_rag, project_search
from jobcopilot_api.services.project_search import ListFiles, ReadSection, SearchNotes, SemanticSearch, ToolArgs

# 工具参数、结果或暂存回放语义发生不兼容变化时递增。
TOOL_PROTOCOL_VERSION = 2


class WebSearch(ToolArgs):
    query: str = Field(min_length=1, max_length=800, pattern=r"\S",
                       description="公开搜索词或用户指定的公开网页链接，不含私人资料、密钥和登录凭证")


class Edit(ToolArgs):
    name: str = Field(min_length=1, max_length=253, description="可编辑的 Markdown 文件名")
    before: str = Field(description="可唯一定位的一行或多行完整原文，必要时包含相邻行，新建时为空串")
    after: str = Field(description="替换后的完整行，保留未改动的上下文，新建时为完整正文")


class SaveJob(ToolArgs):
    title: str = Field(min_length=1, max_length=255, description="岗位名称，可包含公司")
    raw_text: str = Field(min_length=1, description="用户提供的完整岗位原文")


@dataclass(frozen=True)
class Tool:
    args: type[ToolArgs]
    description: str
    execute: Callable[..., Awaitable]

    def definition(self, name):
        return {"type": "function", "function": {
            "name": name, "description": self.description, "parameters": self.args.model_json_schema()}}


def registry(db, project, owner, text_pool, read_section, edit, save_job, web_search):
    return {
        "list_files": Tool(ListFiles,
            "查看目录或按文件名找文档，不搜正文。按文件名片段 name_contains 筛选，忽略大小写。返回排序的 names 和 next_after，续页传 after。",
            lambda q: project_search.list_files(db, project, owner, q)),
        "read_section": Tool(ReadSection,
            "已知位置或检索摘录不足时，按 name 读项目文档或 sources 原文。heading 可用完整标题路径。offset 为范围内字符偏移。用全文命中偏移时省略 heading。"
            "返回 text（至多8000字符）、范围长度 length、起始行和文件偏移。只读已提交版本。",
            read_section),
        "search_notes": Tool(SearchNotes,
            "未知资料位置时优先用此工具按字面搜全项目笔记，无需文件名。groups 同组可放同义词或缩写，组内任选，组间须在同一范围全部命中。name 限文件，"
            "heading 仅搜该节及子节。查其他位置或补充说明时去掉 heading。返回 matches，含文件、"
            "行号、全文字符偏移和摘录。需要更多结果时将 next_offset 传入 offset，核对全部命中时翻到 next_offset 为空。",
            lambda q: project_search.search_notes(db, project, owner, q, text_pool=text_pool)),
        "rag_search": Tool(SemanticSearch,
            "仅在关键词难以表达需求或调整检索后证据仍不足时，按 query 混合检索和精排，默认全项目，可用 name 或唯一 heading 限定范围。最多8条。"
            "可能补建索引并计费。vector_status 非 ready 仅有关键词结果，ranking=rrf 未精排。",
            lambda q: project_rag.rag_search(db, project, owner, q, text_pool=text_pool)),
        "web_search": Tool(WebSearch,
            "查最新事实、公开资料或阅读公开链接，使用当前厂商的联网工具。只传必要的公开信息。"
            "返回 answer 和 sources，引用实际来源。查项目笔记用 search_notes。", web_search),
        "edits": Tool(Edit, "暂存一次新建或唯一替换。修改时提供足够的原文上下文，提交时在最新内容中定位。仅改 editable 文档或新建 .md。返回暂存状态，与最终回答一起提交。", edit),
        "save_jobs": Tool(SaveJob, "暂存一个用户提供的岗位，返回暂存状态，与最终回答一起提交。", save_job),
    }
