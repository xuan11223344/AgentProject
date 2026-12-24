"""文档导入、LangChain 分块、向量/BM25 检索和会话记录。"""

from __future__ import annotations

import json
import math
import os
import re
import urllib.request
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from . import db, llm, redis_cache

# 简单词项用于离线兜底；不需要模型也能找到同词和中文相邻词片段。
STOP = set("的 了 和 是 在 有 与 及 或 而 也 对 将 把 被 这 那 一个 我 你 他 它 请 如何 什么 怎么 进行 关于 the a an and or to of in is for on with how what this that".split())
SUPPORTED_EXTENSIONS = {".txt", ".md", ".markdown", ".pdf", ".docx", ".csv", ".json", ".py", ".html"}


def tokenize(text: str) -> list[str]:
    """提取中英文词项和中文双字词，供没有 Embedding 时的 BM25 使用。"""
    words = re.findall(r"[a-zA-Z0-9_]{2,}|[\u3400-\u9fff]", text.lower())
    chinese = "".join(re.findall(r"[\u3400-\u9fff]", text))
    words.extend(chinese[i:i + 2] for i in range(len(chinese) - 1))
    return [word for word in words if word not in STOP]


def _word_blocks(element, parent) -> list[str]:
    """按文档顺序读取段落和表格，保留表格行与单元格的关系。"""
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    blocks = []
    for child in element.iterchildren():
        if child.tag == qn("w:p"):
            text = Paragraph(child, parent).text.strip()
            if text:
                blocks.append(text)
        elif child.tag == qn("w:tbl"):
            table = Table(child, parent)
            seen_cells = set()
            for row in table.rows:
                cells = []
                for cell in row.cells:
                    # 合并单元格可能重复出现，只提取一次。
                    if cell._tc in seen_cells:
                        continue
                    seen_cells.add(cell._tc)
                    cells.append("\n".join(_word_blocks(cell._tc, cell)))
                if any(cells):
                    blocks.append(" | ".join(cells))
    return blocks


def extract_text(path: Path) -> str:
    """按文件类型读取文本，支持 Word 正文表格和 PDF 页码。"""
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md", ".markdown", ".csv", ".json", ".py", ".html"}:
        return path.read_text(encoding="utf-8", errors="replace")
    if suffix == ".docx":
        from docx import Document as WordDocument

        try:
            document = WordDocument(str(path))
            return "\n".join(_word_blocks(document.element.body, document))
        except Exception as exc:
            raise ValueError("无法读取 DOCX，请确认文件未损坏且未加密") from exc
    if suffix != ".pdf":
        raise ValueError("仅支持 DOCX、PDF、Markdown、TXT、CSV、JSON、Python 和 HTML 文件")

    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return "\n".join(f"[第 {i + 1} 页]\n{page.extract_text() or ''}" for i, page in enumerate(reader.pages))


def split_text(text: str) -> list[Document]:
    """使用 LangChain 递归切分器按段落/句子优先分块并保留重叠内容。"""
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=700,
        chunk_overlap=100,
        add_start_index=True,
        separators=["\n\n", "\n", "。", ". ", " ", ""],
    )
    return splitter.create_documents([text])


def _embedding_model_is_installed() -> bool:
    """先查 Ollama 已安装模型，避免每次导入文档都等待不存在的模型超时。"""
    base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
    model_name = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")
    try:
        request = urllib.request.Request(base_url + "/api/tags", method="GET")
        with urllib.request.urlopen(request, timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8"))
        names = {item.get("name", "") for item in payload.get("models", [])}
        return model_name in names or model_name + ":latest" in names
    except Exception:
        return False


def _make_embeddings(texts: list[str]) -> list[list[float] | None]:
    """有本地向量模型时生成 Embedding；没有时返回空向量并沿用 BM25。"""
    if not texts or not _embedding_model_is_installed():
        return [None] * len(texts)
    try:
        vectors = llm.embed_texts(texts)
        return [list(vector) for vector in vectors]
    except Exception:
        # 模型启动、下载或调用失败时仍可完成文档入库。
        return [None] * len(texts)


def add_document(name: str, data: bytes) -> dict[str, Any]:
    """把上传文件写到本地、分块后将索引和可用向量写入 MySQL。"""
    clean = Path(name).name
    if len(clean) > 180 or not clean:
        raise ValueError("文件名无效")
    suffix = Path(clean).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise ValueError("暂不支持此文件类型，请上传 DOCX、PDF 或文本文件")
    if len(data) > 15 * 1024 * 1024:
        raise ValueError("单个文件不能超过 15 MB")

    # 文件正文保留在 data/uploads；MySQL 记录路径、分块正文及向量。
    # 使用独立文件名，避免同名上传覆盖已有文档。
    target = db.UPLOAD_DIR / f"{uuid.uuid4().hex}{suffix}"
    target.write_bytes(data)
    try:
        text = extract_text(target)
        chunks = split_text(text)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    if not chunks:
        target.unlink(missing_ok=True)
        raise ValueError("文档没有可索引的文本")

    vectors = _make_embeddings([chunk.page_content for chunk in chunks])
    with db.connect() as conn:
        result = conn.execute(
            "INSERT INTO documents(name,path,size,created_at,chunks) VALUES(?,?,?,?,?)",
            (clean, str(target), len(data), db.now(), len(chunks)),
        )
        document_id = result.lastrowid
        chunk_rows = [
            (document_id, index, chunk.page_content, json.dumps(vectors[index]) if vectors[index] else None)
            for index, chunk in enumerate(chunks)
        ]
        conn.executemany(
            "INSERT INTO chunks(document_id,ordinal,content,embedding) VALUES(?,?,?,?)",
            chunk_rows,
        )
        row = conn.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()

    # 更新 Redis 版本号后，旧的检索缓存就不会再被使用。
    redis_cache.bump_document_version()
    return {"id": row["id"], "name": row["name"], "size": row["size"],
            "created_at": row["created_at"], "chunks": row["chunks"]}


def reindex_document(document_id: int) -> bool:
    """按当前切分和 Embedding 配置重建指定文档的分块索引。"""
    with db.connect() as conn:
        row = conn.execute("SELECT path FROM documents WHERE id=?", (document_id,)).fetchone()
    if not row:
        return False

    chunks = split_text(extract_text(Path(row["path"])))
    vectors = _make_embeddings([chunk.page_content for chunk in chunks])
    with db.connect() as conn:
        conn.execute("DELETE FROM chunks WHERE document_id=?", (document_id,))
        conn.executemany(
            "INSERT INTO chunks(document_id,ordinal,content,embedding) VALUES(?,?,?,?)",
            [
                (document_id, index, chunk.page_content,
                 json.dumps(vectors[index]) if vectors[index] else None)
                for index, chunk in enumerate(chunks)
            ],
        )
        conn.execute("UPDATE documents SET chunks=? WHERE id=?", (len(chunks), document_id))

    redis_cache.bump_document_version()
    return True


def list_documents() -> list[dict[str, Any]]:
    """返回文档列表，不向前端暴露本地文件的绝对路径。"""
    with db.connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id,name,size,created_at,chunks FROM documents ORDER BY id DESC"
        )]


def delete_document(document_id: int) -> bool:
    """删除 MySQL 中的索引记录和本机上传文件。"""
    with db.connect() as conn:
        row = conn.execute("SELECT path FROM documents WHERE id=?", (document_id,)).fetchone()
        if not row:
            return False
        conn.execute("DELETE FROM documents WHERE id=?", (document_id,))
    Path(row["path"]).unlink(missing_ok=True)
    redis_cache.bump_document_version()
    return True


def _bm25_scores(query: str, rows: list[dict[str, Any]]) -> list[float]:
    """计算轻量 BM25 词项分数，作为无 Embedding 时的本地检索方式。"""
    query_terms = Counter(tokenize(query))
    token_rows = [Counter(tokenize(row["content"])) for row in rows]
    count = len(rows)
    average_length = sum(sum(tokens.values()) for tokens in token_rows) / max(count, 1)
    document_frequency = Counter(term for tokens in token_rows for term in tokens)
    scores = []
    for tokens in token_rows:
        length = max(1, sum(tokens.values()))
        score = 0.0
        for term, query_count in query_terms.items():
            frequency = tokens.get(term, 0)
            if not frequency:
                continue
            inverse_frequency = math.log(1 + (count - document_frequency[term] + 0.5) / (document_frequency[term] + 0.5))
            score += query_count * inverse_frequency * frequency * 2.2 / (
                frequency + 1.2 * (0.25 + 0.75 * length / max(average_length, 1))
            )
        scores.append(score)
    return scores


def _cosine_similarity(left: list[float], right: list[float]) -> float:
    """计算两个向量的余弦相似度；输入向量维度需一致。"""
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_length = math.sqrt(sum(a * a for a in left))
    right_length = math.sqrt(sum(b * b for b in right))
    if left_length == 0 or right_length == 0:
        return 0.0
    return dot / (left_length * right_length)


def search(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """先查 Redis 缓存，再按 Embedding 相似度与 BM25 组合排序。"""
    if not query.strip():
        return []

    # Redis 版本号随文档增删变化，避免缓存结果引用已经删除的片段。
    version = redis_cache.document_version()
    key = redis_cache.cache_key(version, query, limit)
    cached = redis_cache.get_json(key)
    if cached is not None:
        return cached

    with db.connect() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT c.id,c.content,c.ordinal,c.embedding,d.id document_id,d.name "
            "FROM chunks c JOIN documents d ON d.id=c.document_id"
        ).fetchall()]
    if not rows:
        return []

    lexical_scores = _bm25_scores(query, rows)
    maximum_lexical = max(lexical_scores, default=0.0)
    stored_vectors = [json.loads(row["embedding"]) if row.get("embedding") else None for row in rows]
    query_vector = None

    # 只有库里已有向量时才访问 Ollama 的 embedding 模型。
    if any(stored_vectors):
        try:
            query_vector = llm.embed_query(query)
        except Exception:
            query_vector = None

    ranked = []
    for index, row in enumerate(rows):
        lexical = lexical_scores[index] / maximum_lexical if maximum_lexical else 0.0
        vector = stored_vectors[index]
        semantic = max(0.0, _cosine_similarity(query_vector, vector)) if query_vector and vector else 0.0
        # 有向量时让语义相关度占主导；否则仅按 BM25 排序。
        score = 0.65 * semantic + 0.35 * lexical if query_vector and vector else lexical
        if score > 0:
            row["score"] = round(score, 4)
            row["citation"] = {
                "document_id": row["document_id"],
                "document": row["name"],
                "chunk": row["ordinal"] + 1,
            }
            row.pop("embedding", None)
            ranked.append(row)

    results = sorted(ranked, key=lambda item: item["score"], reverse=True)[:limit]
    redis_cache.set_json(key, results)
    return results


def save_message(session_id: str, role: str, content: str,
                 citations: list[dict[str, Any]] | None = None) -> None:
    """保存用户或助手消息，并更新会话标题和最近访问时间。"""
    with db.connect() as conn:
        conn.execute(
            "INSERT IGNORE INTO sessions(id,title,created_at,updated_at) VALUES(?,?,?,?)",
            (session_id, "新对话", db.now(), db.now()),
        )
        if role == "user":
            conn.execute(
                "UPDATE sessions SET title=?,updated_at=? WHERE id=? AND title='新对话'",
                (content[:36], db.now(), session_id),
            )
        else:
            conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (db.now(), session_id))
        conn.execute(
            "INSERT INTO messages(session_id,role,content,citations,created_at) VALUES(?,?,?,?,?)",
            (session_id, role, content, json.dumps(citations or [], ensure_ascii=False), db.now()),
        )


def get_history(session_id: str, limit: int = 10) -> list[dict[str, Any]]:
    """读取最近若干条消息并恢复其来源引用列表。"""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT role,content,citations,created_at FROM messages "
            "WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
    history = []
    for row in reversed(rows):
        item = dict(row)
        item["citations"] = json.loads(item["citations"])
        history.append(item)
    return history


def list_sessions() -> list[dict[str, Any]]:
    """返回最近对话及消息数量，供前端恢复历史会话。"""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT s.id,s.title,s.created_at,s.updated_at,"
            "(SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) message_count "
            "FROM sessions s ORDER BY updated_at DESC LIMIT 50"
        ).fetchall()
        return [dict(row) for row in rows]
