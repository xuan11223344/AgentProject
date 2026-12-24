"""模型配置、LangChain 提示词和流式模型调用。"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_ollama import OllamaEmbeddings
from langchain_openai import ChatOpenAI

from . import db


class ModelError(RuntimeError):
    """表示模型未配置、调用失败或返回空正文。"""


# 本机 Ollama 共用显存，串行发送可避免多个网关请求同时加载模型。
_local_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def list_models(enabled_only: bool = True) -> list[dict[str, Any]]:
    """从 MySQL 读取模型配置，默认只返回已启用模型。"""
    with db.connect() as conn:
        query = """SELECT m.*, COALESCE(m.id=s.default_model_id,0) AS is_default
                   FROM models m LEFT JOIN model_settings s ON s.id=1"""
        query += (" WHERE m.enabled=1" if enabled_only else "") + " ORDER BY m.id"
        return [dict(row) for row in conn.execute(query)]


def get_model(model_id: int | None = None) -> dict[str, Any] | None:
    """选择指定的已启用模型，未指定时使用默认模型。"""
    models = list_models()
    if model_id is not None:
        return next((model for model in models if model["id"] == model_id), None)
    return next((model for model in models if model["is_default"]), models[0] if models else None)


def _ollama_stream(model: dict[str, Any], messages: list[dict[str, str]],
                   finish_long: bool = False) -> Iterator[str]:
    """直接读取 Ollama 的逐行响应，兼容本机服务对 HTTP 客户端的限制。"""
    url = model["base_url"].rstrip("/")
    if not url.endswith("/api/chat"):
        url += "/api/chat"
    payload = {
        "model": model["model"],
        "messages": messages,
        "stream": True,
        "think": False,
        "options": {"temperature": 0.2, "num_predict": 1024},
    }
    if finish_long:
        # Agent 的叙述任务适当提高采样温度，减少重复，并留出更多生成空间。
        payload["options"].update(temperature=0.6, num_predict=2048,
                                  repeat_penalty=1.2, repeat_last_n=256)
    address = urlsplit(url)
    local = address.hostname in {"localhost", "127.0.0.1", "::1"}
    lock = None
    if local:
        with _locks_guard:
            lock = _local_locks.setdefault(str(address.port or 80), threading.Lock())
    # 生成器结束或关闭时释放锁，其他提供方仍可并发调用。
    if lock:
        lock.acquire()
    emitted = False
    try:
        for attempt in range(3):
            request = urllib.request.Request(
                url, json.dumps(payload).encode("utf-8"),
                {"Content-Type": "application/json", "Connection": "close"}, method="POST",
            )
            try:
                # 达到 token 上限时，Agent 最多续写两次。每次携带已生成的正文。
                for part in range(3):
                    segment = ""
                    completed = False
                    reason = ""
                    with urllib.request.urlopen(request, timeout=180) as response:
                        for line in response:
                            if not line.strip():
                                continue
                            item = json.loads(line.decode("utf-8"))
                            if item.get("error"):
                                raise ModelError(str(item["error"]))
                            # 只展示正文，思考字段不作为用户可见回答。
                            content = item.get("message", {}).get("content", "")
                            if content:
                                emitted = True
                                segment += content
                                yield content
                            if item.get("done"):
                                completed = True
                                reason = item.get("done_reason", "")
                                break
                    if not completed:
                        raise ModelError("Ollama 流提前断开，回答可能不完整，请重试。")
                    if reason != "length":
                        return
                    if not finish_long or part == 2 or not segment:
                        raise ModelError("模型达到生成长度上限，回答可能不完整。")
                    # 续写时保留原始任务和已输出内容，避免从头重复生成。
                    payload["messages"] = [*payload["messages"],
                                           {"role": "assistant", "content": segment},
                                           {"role": "user", "content": "请从上文中断处继续，完成回答。不要重复已经输出的内容，完成后结束。"}]
                    request = urllib.request.Request(
                        url, json.dumps(payload).encode("utf-8"),
                        {"Content-Type": "application/json", "Connection": "close"}, method="POST",
                    )
                return
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:500]
                # 部分旧版 Ollama 不识别 think 参数，去掉后重试一次。
                if not emitted and "think" in payload and exc.code == 400 and "think" in detail.lower():
                    payload.pop("think", None)
                    continue
                # 显存不足时本地 runner 可能返回空的 502。仅在尚未输出时重试，
                # 使用 CPU 和较小上下文，避免重复显示已经生成的内容。
                if local and not emitted and exc.code in {502, 503} and attempt < 2:
                    payload["options"] = {**payload["options"], "num_gpu": 0, "num_ctx": 4096}
                    time.sleep(1 + attempt)
                    continue
                hint = "。请检查 Ollama 日志、显存和模型配置" if exc.code in {502, 503, 504} else ""
                raise ModelError(f"Ollama 返回 HTTP {exc.code} {detail}{hint}") from exc
    except (OSError, ValueError) as exc:
        raise ModelError(f"Ollama 连接失败：{exc}") from exc
    finally:
        if lock:
            lock.release()


def stream(prompt: str, model: dict[str, Any] | None = None, system: str = "",
           finish_long: bool = False) -> Iterator[str]:
    """按模型生成顺序返回正文片段，供页面通过 SSE 展示。"""
    model = model or get_model()
    if not model:
        raise ModelError("没有启用的模型，请先在模型网关启用一个模型。")

    # LangChain 负责统一构造消息和 OpenAI 兼容模型的输出解析。
    template = ChatPromptTemplate.from_messages([("system", "{system}"), ("human", "{question}")])
    messages = template.format_messages(system=system or "你是准确、清楚的中文助手。", question=prompt)
    received = False
    try:
        if model["provider"] == "ollama":
            roles = {"system": "system", "human": "user", "ai": "assistant"}
            request_messages = [{"role": roles[msg.type], "content": str(msg.content)} for msg in messages]
            pieces = _ollama_stream(model, request_messages, finish_long)
        elif model["provider"] == "openai":
            chat = ChatOpenAI(model=model["model"], base_url=model["base_url"],
                              api_key=model.get("api_key") or "local-no-key", temperature=0.2, timeout=90)
            pieces = (StrOutputParser().invoke(chunk) for chunk in chat.stream(messages))
        else:
            raise ModelError("不支持的模型 Provider。")
        for piece in pieces:
            if piece:
                received = True
                yield piece
        if not received:
            raise ModelError("模型未返回正文，请检查模型配置或更换模型。")
    except ModelError:
        raise
    except Exception as exc:
        raise ModelError(f"模型调用失败：{exc}") from exc


def complete(prompt: str, model: dict[str, Any] | None = None, system: str = "") -> str:
    """为需要完整文本的调用拼接流式片段。"""
    return "".join(stream(prompt, model, system))


def _ollama_embed_http(texts: list[str]) -> list[list[float]]:
    """在本机 HTTP 客户端不兼容时，通过 Ollama HTTP 接口获取向量。"""
    url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/") + "/api/embed"
    payload = {"model": os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text"), "input": texts}
    request = urllib.request.Request(url, json.dumps(payload).encode("utf-8"),
                                     {"Content-Type": "application/json", "Connection": "close"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)["embeddings"]


def embed_texts(texts: list[str]) -> list[list[float]]:
    """调用 Ollama Embedding 为文档片段生成向量。"""
    embeddings = OllamaEmbeddings(model=os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text"),
                                  base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"))
    try:
        return embeddings.embed_documents(texts)
    except Exception:
        return _ollama_embed_http(texts)


def embed_query(text: str) -> list[float]:
    """生成查询向量，用于知识库相似度检索。"""
    embeddings = OllamaEmbeddings(model=os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text"),
                                  base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"))
    try:
        return embeddings.embed_query(text)
    except Exception:
        return _ollama_embed_http([text])[0]


def logged_complete(prompt: str, model: dict[str, Any] | None, purpose: str, system: str = "") -> tuple[str, int]:
    """调用模型并将耗时和结果写入 MySQL。"""
    started = time.perf_counter()
    try:
        output = complete(prompt, model, system)
        elapsed = int((time.perf_counter() - started) * 1000)
        db.record_log(model, purpose, prompt, output, elapsed, "success")
        return output, elapsed
    except ModelError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        db.record_log(model, purpose, prompt, "", elapsed, "error", str(exc))
        raise
