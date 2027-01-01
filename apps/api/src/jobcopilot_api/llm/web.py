"""Normalize official web results without forwarding reasoning or signed page content."""
import re
from ipaddress import ip_address
from urllib.parse import urlsplit

FEATURE = "project_web"


PRIVATE = re.compile(
    r"(?i)(?:[\w.+-]+@[\w.-]+\.\w+|(?<!\d)1[3-9]\d{9}(?!\d)|sk-[\w-]{12,}|bearer\s+\S+|"
    r"(?:password|api[_-]?key|access[_-]?token|signature|token|secret|sessionid|cookie)\s*[:=])"
)
LINKS = re.compile(r"(?i)\b[a-z][\w+.-]*://[^\s<>]+", re.ASCII)


def public_url(url):
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() for c in url):
        return False
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".")
        if parsed.scheme not in ("http", "https") or parsed.username is not None or "\\" in url:
            return False
    except ValueError:
        return False
    try:
        return ip_address(host).is_global
    except ValueError:
        return ("." in host and not host.endswith((".internal", ".local", ".localhost"))
                and not host.rsplit(".", 1)[1].isdigit())


def field(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def public_sources(items, pages):
    sources = {}
    read = {field(page, "url") for page in pages if isinstance(field(page, "url"), str)}
    for item in [*pages, *items]:
        url = field(item, "url")
        if not public_url(url) or PRIVATE.search(url):
            continue
        sources.setdefault(url, {"url": url, "title": str(field(item, "title") or "")[:180],
                                 "kind": "read" if url in read else "search"})
        if len(sources) >= 10:
            break
    return list(sources.values())


def deepseek_result(message, completed):
    items = [field(a, "url_citation") for a in field(message, "annotations", []) or []]
    pages = []
    counts = {"search": 0, "read": 0}
    for step in field(message, "server_tool_calls", []) or []:
        for call in field(step, "calls", []) or []:
            if field(call, "status") != "completed":
                continue
            page = field(call, "page")
            counts["read" if page else "search"] += 1
            items.extend(field(call, "sources", []) or [])
            if page:
                pages.append(page)
    return {"sources": public_sources(items, pages), "incomplete": not completed}, counts


def qwen_result(response):
    items = []
    pages = []
    searches = 0
    reads = 0
    for obj in response.output:
        if field(obj, "type") == "message":
            for part in field(obj, "content", []) or []:
                items.extend(field(part, "annotations", []) or [])
        elif field(obj, "type") == "web_search_call":
            searches += 1
            if field(obj, "status") == "completed":
                items.extend(field(field(obj, "action"), "sources", []) or [])
        elif field(obj, "type") == "web_extractor_call" and field(obj, "status") == "completed":
            reads += 1
            pages.append(obj)
            pages.extend({"url": u} if isinstance(u, str) else u for u in field(obj, "urls", []) or [])
    usage = field(response, "tool_usage")
    count = field(field(usage, "web_search"), "num_requests")
    if count is None and not searches and (reads or not items):
        count = 0
    if type(count) is not int or count < 0 or (searches and not count):
        count = None
    return {"sources": public_sources(items, pages), "incomplete": response.status != "completed"}, {
        "search": count, "read": reads,
    }


def safe_query(query: str) -> bool:
    """Block common secrets and non-public link targets before contacting a provider."""
    if PRIVATE.search(query):
        return False
    for url in LINKS.findall(query):
        if not public_url(url):
            return False
    return True
