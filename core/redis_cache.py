"""Redis 检索缓存；Redis 暂时不可用时，业务仍可从 MySQL 正常查询。"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any

import redis

# Redis 客户端采用延迟初始化，保证 .env 加载后再读取连接地址。
_client: redis.Redis | None = None
_connected = False
_last_error = ""


def initialize() -> bool:
    """检查 Redis 认证和连接；返回值用于状态栏显示。"""
    global _client, _connected, _last_error
    try:
        _client = redis.Redis.from_url(
            os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
            decode_responses=True,
            socket_connect_timeout=3,
            socket_timeout=3,
        )
        _client.ping()
        _connected = True
        _last_error = ""
    except redis.RedisError as exc:
        _connected = False
        _last_error = str(exc)
    return _connected


def status() -> dict[str, Any]:
    """返回不含密码的 Redis 连接状态。"""
    return {"connected": _connected, "error": _last_error}


def _get_client() -> redis.Redis | None:
    """按需连接，避免应用启动顺序影响缓存模块。"""
    if _client is None or not _connected:
        initialize()
    return _client if _connected else None


def cache_key(version: int, query: str, limit: int) -> str:
    """将检索条件压成固定长度 Key，并用版本号区分文档变更前后。"""
    raw = f"{version}:{limit}:{query.strip().lower()}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    return f"ai-portfolio:rag-search:{digest}"


def get_json(key: str) -> Any | None:
    """读取缓存值；Redis 错误时当作未命中处理。"""
    client = _get_client()
    if not client:
        return None
    try:
        value = client.get(key)
        return json.loads(value) if value else None
    except (redis.RedisError, json.JSONDecodeError):
        return None


def set_json(key: str, value: Any, seconds: int = 300) -> None:
    """缓存 JSON 检索结果，默认保留五分钟。"""
    client = _get_client()
    if not client:
        return
    try:
        client.set(key, json.dumps(value, ensure_ascii=False), ex=seconds)
    except redis.RedisError:
        # 缓存写入失败不影响本次检索结果返回。
        return


def bump_document_version() -> int:
    """文档增删后推进版本号，让旧检索缓存自然失效。"""
    client = _get_client()
    if not client:
        return 0
    try:
        return int(client.incr("ai-portfolio:documents:version"))
    except redis.RedisError:
        return 0


def document_version() -> int:
    """读取当前知识库版本；未连接 Redis 时返回 0。"""
    client = _get_client()
    if not client:
        return 0
    try:
        return int(client.get("ai-portfolio:documents:version") or 0)
    except redis.RedisError:
        return 0
