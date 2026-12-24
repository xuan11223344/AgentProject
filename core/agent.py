"""执行知识库、文档、JSON 和 HTTP 工具，并逐步返回 Agent 结果。"""

from __future__ import annotations

import json
import re
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import db, llm, rag

TOOLS = [
    {"name": "kb_search", "description": "检索知识库", "input": {"query": "string"}},
    {"name": "document_summary", "description": "总结指定文档", "input": {"document_id": "integer"}},
    {"name": "json_query", "description": "统计 JSON 数组", "input": {"data": "array", "operation": "count|sum|average|keys", "field": "string"}},
    {"name": "http_get", "description": "读取 HTTP 接口", "input": {"url": "string"}},
]


def execute(name: str, args: dict[str, Any]) -> Any:
    """执行工具并返回结构化结果，模型总结在工具执行之后进行。"""
    if name == "kb_search":
        query = str(args.get("query", "")).strip()
        if not query:
            raise ValueError("请输入知识库检索问题")
        return [{"source": hit["citation"], "text": hit["content"][:1200]} for hit in rag.search(query, 4)]
    if name == "document_summary":
        document_id = int(args.get("document_id") or 0)
        with db.connect() as conn:
            row = conn.execute("SELECT name,path FROM documents WHERE id=?", (document_id,)).fetchone()
        if not row:
            raise ValueError("请选择存在的文档")
        text = rag.extract_text(Path(row["path"]))
        return {"name": row["name"], "text": text[:12000], "characters": len(text)}
    if name == "json_query":
        data = args.get("data", [])
        if not isinstance(data, list):
            raise ValueError("JSON 数据必须是数组")
        operation, field = args.get("operation", "count"), args.get("field", "")
        if operation == "count":
            return {"count": len(data)}
        if operation == "keys":
            return {"keys": sorted({str(key) for item in data if isinstance(item, dict) for key in item})}
        values = [item[field] for item in data if isinstance(item, dict) and isinstance(item.get(field), (int, float))]
        if not values:
            raise ValueError("没有找到指定的数值字段")
        if operation == "sum":
            return {"field": field, "sum": sum(values), "count": len(values)}
        if operation == "average":
            return {"field": field, "average": sum(values) / len(values), "count": len(values)}
        raise ValueError("不支持该统计操作")
    if name == "http_get":
        url = str(args.get("url", "")).strip()
        if not url.startswith(("https://", "http://")):
            raise ValueError("请输入 HTTP 或 HTTPS 地址")
        request = urllib.request.Request(url, headers={"User-Agent": "AI-Portfolio-Demo/1.0"})
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read(120000).decode("utf-8", "replace")
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return body[:12000]
    raise ValueError("未知工具")


def select_tool(task: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """优先使用用户指定的工具，自动模式按任务内容选择或直接回答。"""
    name = str(args.get("tool") or "")
    tool_args = dict(args.get("tool_args") or {})
    if not name:
        if any(word in task for word in ("知识库", "检索", "查文档", "搜索资料")):
            name = "kb_search"
        elif any(word in task for word in ("摘要", "总结文档")):
            name = "document_summary"
        elif re.search(r"https?://\S+", task) and any(word in task for word in ("接口", "请求", "获取")):
            name = "http_get"
            tool_args["url"] = re.search(r"https?://\S+", task).group(0).rstrip("，。,. ")
        else:
            name = "direct"
    if name == "kb_search":
        tool_args.setdefault("query", task)
    if name == "document_summary" and not tool_args.get("document_id"):
        documents = rag.list_documents()
        if documents:
            tool_args["document_id"] = documents[0]["id"]
    if name not in {"direct", *(tool["name"] for tool in TOOLS)}:
        raise ValueError("未知工具")
    return name, tool_args


def run_events(task: str, args: dict[str, Any], model: dict[str, Any] | None) -> Iterator[dict[str, Any]]:
    """依次返回工具选择、工具结果、模型正文片段和结束事件。"""
    started = time.perf_counter()
    name, tool_args = select_tool(task, args)
    yield {"type": "plan", "tool": name, "tool_args": tool_args}
    result = None
    if name != "direct":
        result = execute(name, tool_args)
        yield {"type": "result", "result": result}

    # 工具已经产生可用结果，模型负责整理；普通任务直接交给模型。
    if name == "direct":
        prompt = task
    else:
        prompt = (f"用户任务：{task}\n工具：{name}\n工具结果："
                  f"{json.dumps(result, ensure_ascii=False)[:12000]}\n"
                  "请根据工具结果用中文回答用户，文档摘要请保留关键信息。")
    answer = ""
    error = ""
    try:
        if model is None:
            raise llm.ModelError("没有启用的模型，请先在模型网关启用模型。")
        for piece in llm.stream(prompt, model,
                                system="你是准确、清楚的中文助手。按用户要求完整回答，避免重复，内容完成后结束。",
                                finish_long=True):
            answer += piece
            yield {"type": "delta", "delta": piece}
    except llm.ModelError as exc:
        error = str(exc)
        yield {"type": "warning", "message": error}
        # 模型不可用时仍展示已成功执行的工具结果。
        if not answer and result is not None:
            answer = json.dumps(result, ensure_ascii=False, indent=2)
            yield {"type": "delta", "delta": answer}
    elapsed = int((time.perf_counter() - started) * 1000)
    db.record_log(model, "Agent / " + name, task, answer, elapsed, "error" if error else "success", error)
    yield {"type": "done", "duration_ms": elapsed, "ok": not bool(error)}


def run(task: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """为需要一次性 JSON 响应的旧调用方收集流式事件。"""
    args = args or {}
    model_id = args.get("model_id")
    model = llm.get_model(int(model_id)) if model_id else llm.get_model()
    output: dict[str, Any] = {"answer": "", "result": None}
    for event in run_events(task, args, model):
        if event["type"] == "plan":
            output.update(tool=event["tool"], tool_args=event["tool_args"])
        elif event["type"] == "result":
            output["result"] = event["result"]
        elif event["type"] == "delta":
            output["answer"] += event["delta"]
        elif event["type"] == "warning":
            output["warning"] = event["message"]
        elif event["type"] == "done":
            output["duration_ms"] = event["duration_ms"]
    return output
