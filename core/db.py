"""MySQL 数据库连接和项目所需表结构。"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import mysql.connector

# 项目文件仍保存在本机目录；只有结构化数据和向量写入 MySQL。
ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
_lock = threading.RLock()


def now() -> str:
    """返回统一的 UTC 时间，字符串格式便于 MySQL 保存和排序。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CursorResult:
    """保留项目用到的少量游标功能，避免业务代码直接操作驱动细节。"""

    def __init__(self, cursor: Any):
        self.cursor = cursor
        self.lastrowid = cursor.lastrowid
        self.rowcount = cursor.rowcount

    def fetchone(self) -> dict[str, Any] | None:
        """读取一行；MySQL 字典游标直接返回字段名到值的映射。"""
        return self.cursor.fetchone()

    def fetchall(self) -> list[dict[str, Any]]:
        """读取当前查询的全部行。"""
        return self.cursor.fetchall()

    def __iter__(self):
        """允许用 for 循环直接遍历 SELECT 查询结果。"""
        return iter(self.fetchall())


class DatabaseConnection:
    """提供简单 execute 接口，并在事务结束时统一关闭游标。"""

    def __init__(self, connection: Any):
        self.connection = connection
        self.cursors: list[Any] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> CursorResult:
        """执行一条 SQL；项目中的问号占位符统一转换为 MySQL 占位符。"""
        sql = sql.replace("INSERT OR IGNORE INTO", "INSERT IGNORE INTO").replace("?", "%s")
        cursor = self.connection.cursor(dictionary=True, buffered=True)
        self.cursors.append(cursor)
        cursor.execute(sql, params)
        return CursorResult(cursor)

    def executemany(self, sql: str, params: list[tuple[Any, ...]]) -> CursorResult:
        """批量写入分块记录，减少逐条插入产生的数据库往返。"""
        sql = sql.replace("INSERT OR IGNORE INTO", "INSERT IGNORE INTO").replace("?", "%s")
        cursor = self.connection.cursor(dictionary=True, buffered=True)
        self.cursors.append(cursor)
        cursor.executemany(sql, params)
        return CursorResult(cursor)

    def close_cursors(self) -> None:
        """关闭本次连接创建的游标。"""
        for cursor in self.cursors:
            cursor.close()
        self.cursors.clear()


def _connection_options(include_database: bool) -> dict[str, Any]:
    """从本地环境变量读取 MySQL 连接参数。"""
    options = {
        "host": os.getenv("MYSQL_HOST", "127.0.0.1"),
        "port": int(os.getenv("MYSQL_PORT", "3306")),
        "user": os.getenv("MYSQL_USER", "root"),
        "password": os.getenv("MYSQL_PASSWORD", ""),
        "charset": "utf8mb4",
        "connection_timeout": 5,
    }
    if include_database:
        options["database"] = os.getenv("MYSQL_DATABASE", "ai_portfolio")
    return options


@contextmanager
def connect():
    """创建短连接并确保事务提交或回滚后释放数据库资源。"""
    DATA_DIR.mkdir(exist_ok=True)
    UPLOAD_DIR.mkdir(exist_ok=True)
    raw = mysql.connector.connect(**_connection_options(include_database=True))
    conn = DatabaseConnection(raw)
    try:
        yield conn
        raw.commit()
    except Exception:
        raw.rollback()
        raise
    finally:
        conn.close_cursors()
        raw.close()


def init_db() -> None:
    """创建项目数据库、业务表和第一次启动需要的默认模型/Prompt。"""
    with _lock:
        # 数据库单独创建，因此第一次运行时不要求用户先手工建库。
        server = mysql.connector.connect(**_connection_options(include_database=False))
        try:
            cursor = server.cursor()
            database = os.getenv("MYSQL_DATABASE", "ai_portfolio")
            cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            server.commit()
            cursor.close()
        finally:
            server.close()

        # MySQL 使用 InnoDB 外键；长文本列用于保留文档片段和对话。
        with connect() as conn:
            statements = [
                """CREATE TABLE IF NOT EXISTS documents (
                    id BIGINT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(255) NOT NULL,
                    path VARCHAR(1000) NOT NULL, size BIGINT NOT NULL,
                    created_at VARCHAR(40) NOT NULL, chunks INT NOT NULL DEFAULT 0
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
                """CREATE TABLE IF NOT EXISTS chunks (
                    id BIGINT PRIMARY KEY AUTO_INCREMENT, document_id BIGINT NOT NULL,
                    ordinal INT NOT NULL, content LONGTEXT NOT NULL, page INT NULL,
                    embedding LONGTEXT NULL, UNIQUE KEY uq_document_chunk(document_id, ordinal),
                    CONSTRAINT fk_chunks_document FOREIGN KEY(document_id) REFERENCES documents(id) ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
                """CREATE TABLE IF NOT EXISTS sessions (
                    id VARCHAR(64) PRIMARY KEY, title VARCHAR(255) NOT NULL,
                    created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
                """CREATE TABLE IF NOT EXISTS messages (
                    id BIGINT PRIMARY KEY AUTO_INCREMENT, session_id VARCHAR(64) NOT NULL,
                    role VARCHAR(20) NOT NULL, content LONGTEXT NOT NULL,
                    citations LONGTEXT NOT NULL, created_at VARCHAR(40) NOT NULL,
                    KEY ix_messages_session(session_id, id),
                    CONSTRAINT fk_messages_session FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
                """CREATE TABLE IF NOT EXISTS models (
                    id BIGINT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(255) NOT NULL,
                    provider VARCHAR(30) NOT NULL, base_url VARCHAR(1000) NOT NULL,
                    model VARCHAR(255) NOT NULL, api_key LONGTEXT NOT NULL,
                    enabled TINYINT NOT NULL DEFAULT 1, created_at VARCHAR(40) NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
                """CREATE TABLE IF NOT EXISTS model_settings (
                    id TINYINT PRIMARY KEY, default_model_id BIGINT NULL,
                    CONSTRAINT fk_settings_default_model FOREIGN KEY(default_model_id)
                    REFERENCES models(id) ON DELETE SET NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
                """CREATE TABLE IF NOT EXISTS prompts (
                    id BIGINT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(255) NOT NULL,
                    template LONGTEXT NOT NULL, version INT NOT NULL DEFAULT 1,
                    updated_at VARCHAR(40) NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
                """CREATE TABLE IF NOT EXISTS call_logs (
                    id BIGINT PRIMARY KEY AUTO_INCREMENT, model_id BIGINT NULL,
                    model_name VARCHAR(255) NOT NULL, purpose VARCHAR(255) NOT NULL,
                    input_preview TEXT NOT NULL, output_preview TEXT NOT NULL,
                    duration_ms INT NOT NULL, status VARCHAR(30) NOT NULL,
                    error TEXT NOT NULL, created_at VARCHAR(40) NOT NULL,
                    KEY ix_call_logs_created(created_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
            ]
            for statement in statements:
                conn.execute(statement)

            # 只在表为空时插入示例配置，不覆盖用户已经保存的内容。
            count = conn.execute("SELECT COUNT(*) AS total FROM models").fetchone()["total"]
            if count == 0:
                conn.execute("INSERT INTO models(name,provider,base_url,model,api_key,created_at) VALUES(?,?,?,?,?,?)",
                             ("本地 Ollama", "ollama", os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
                              os.getenv("OLLAMA_MODEL", "qwen2.5:7b"), "", now()))
                conn.execute("INSERT INTO models(name,provider,base_url,model,api_key,created_at) VALUES(?,?,?,?,?,?)",
                             ("OpenAI 兼容", "openai", os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                              os.getenv("OPENAI_MODEL", "gpt-4o-mini"), os.getenv("OPENAI_API_KEY", ""), now()))
            # 旧数据库首次升级时保留原来的选择习惯，使用第一个启用的模型。
            conn.execute("INSERT IGNORE INTO model_settings(id,default_model_id) VALUES(1,NULL)")
            lock_model_default(conn)
            ensure_model_default(conn)
            prompt_count = conn.execute("SELECT COUNT(*) AS total FROM prompts").fetchone()["total"]
            if prompt_count == 0:
                conn.execute("INSERT INTO prompts(name,template,updated_at) VALUES(?,?,?)",
                             ("知识库问答", "你是严谨的知识库助手。仅根据给出的参考资料回答；资料不足时明确说明。回答末尾不要伪造来源。\n\n参考资料：\n{context}\n\n问题：{question}", now()))


def rowdict(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """将数据库字典按原样返回，方便上层统一处理空结果。"""
    return row


def lock_model_default(conn: DatabaseConnection) -> None:
    """锁住唯一的设置行，串行处理默认模型、启停和删除操作。"""
    conn.execute("SELECT id FROM model_settings WHERE id=1 FOR UPDATE").fetchone()


def ensure_model_default(conn: DatabaseConnection) -> None:
    """保留有效默认值，失效时选择第一个启用的模型。调用前需持有设置行锁。"""
    current = conn.execute("""SELECT m.id FROM model_settings s JOIN models m
                              ON m.id=s.default_model_id WHERE s.id=1 AND m.enabled=1""").fetchone()
    if current:
        return
    first = conn.execute("SELECT id FROM models WHERE enabled=1 ORDER BY id LIMIT 1").fetchone()
    conn.execute("UPDATE model_settings SET default_model_id=? WHERE id=1", (first["id"] if first else None,))


def set_model_default(model_id: int) -> bool:
    """将一个已启用模型设为默认，原默认值由同一事务覆盖。"""
    with connect() as conn:
        lock_model_default(conn)
        model = conn.execute("SELECT enabled FROM models WHERE id=? FOR UPDATE", (model_id,)).fetchone()
        if not model:
            return False
        if not model["enabled"]:
            raise ValueError("请先启用该模型")
        conn.execute("UPDATE model_settings SET default_model_id=? WHERE id=1", (model_id,))
    return True


def set_model_enabled(model_id: int, enabled: bool) -> bool:
    """启停模型，必要时自动调整默认模型。"""
    with connect() as conn:
        lock_model_default(conn)
        if not conn.execute("SELECT id FROM models WHERE id=? FOR UPDATE", (model_id,)).fetchone():
            return False
        conn.execute("UPDATE models SET enabled=? WHERE id=?", (int(enabled), model_id))
        ensure_model_default(conn)
    return True


def delete_model(model_id: int) -> bool:
    """删除连接并在需要时选择新的默认模型。"""
    with connect() as conn:
        lock_model_default(conn)
        deleted = conn.execute("DELETE FROM models WHERE id=?", (model_id,)).rowcount
        ensure_model_default(conn)
    return bool(deleted)


def record_log(model: dict[str, Any] | None, purpose: str, prompt: str, output: str,
               duration_ms: int, status: str, error: str = "") -> None:
    """保存模型调用摘要；密钥不会写入调用记录。"""
    with _lock, connect() as conn:
        conn.execute("INSERT INTO call_logs(model_id,model_name,purpose,input_preview,output_preview,duration_ms,status,error,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                     (model.get("id") if model else None, model.get("name", "本地规则"), purpose,
                      prompt[:500], output[:700], duration_ms, status, error[:500], now()))
