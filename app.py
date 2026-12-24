from __future__ import annotations

import base64
import json
import os
import queue
import re
import sys
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from core import agent, db, llm, rag, redis_cache

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"


def model_fields(data: dict) -> tuple[str, str, str, str]:
    """检查新增和编辑模型时共用的配置字段。"""
    fields = tuple(str(data.get(key) or "").strip() for key in ("name", "provider", "base_url", "model"))
    name, provider, base_url, model = fields
    if not all(fields):
        raise ValueError("名称、Provider、Base URL 和模型名不能为空")
    if provider not in {"ollama", "openai"}:
        raise ValueError("Provider 支持 ollama 或 openai")
    address = urlparse(base_url)
    if address.scheme not in {"http", "https"} or not address.hostname:
        raise ValueError("Base URL 必须是有效的 HTTP 或 HTTPS 地址")
    if len(name) > 255 or len(model) > 255 or len(base_url) > 1000:
        raise ValueError("模型配置字段过长")
    return name, provider, base_url.rstrip("/"), model


def load_env() -> None:
    """读取项目根目录的 .env；系统已有的环境变量优先保留。"""
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"\''))


class Handler(BaseHTTPRequestHandler):
    """处理静态页面和简单 JSON API。"""
    server_version = "AIPortfolio/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        """把访问日志写入当前终端，方便本机排查接口请求。"""
        print(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}")

    def send_json(self, data: object, status: int = 200) -> None:
        """统一序列化 JSON 响应并设置 UTF-8 编码。"""
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def start_events(self) -> None:
        """开始 SSE 响应，让浏览器能立即接收模型片段。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

    def send_event(self, event: dict) -> None:
        """发送一个 JSON 事件并立即刷新输出缓冲区。"""
        self.wfile.write(("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode())
        self.wfile.flush()

    def selected_model(self, data: dict) -> dict | None:
        """只允许调用已启用的模型，未选择时使用默认模型。"""
        model_id = data.get("model_id")
        if model_id is None or model_id == "":
            return llm.get_model()
        model = llm.get_model(int(model_id))
        if not model:
            raise ValueError("所选模型不存在或已停用")
        return model

    def body(self) -> dict:
        """读取并检查 JSON 请求体大小和顶层类型。"""
        size = int(self.headers.get("Content-Length", "0"))
        if size > 21 * 1024 * 1024:
            raise ValueError("请求不能超过 21 MB")
        raw = self.rfile.read(size) if size else b"{}"
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("请求必须为 JSON 对象")
        return value

    def do_GET(self) -> None:
        """读取健康状态、业务记录和静态页面。"""
        u = urlparse(self.path)
        path = u.path
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        # 健康接口实际查询 MySQL，避免只报告 HTTP 服务在线。
        if path == "/api/health":
            with db.connect() as conn:
                conn.execute("SELECT 1").fetchone()
            return self.send_json({"ok": True, "app": "AI 全栈项目合集", "database": "MySQL connected", "redis": redis_cache.status(), "models": len(llm.list_models())})
        # 文档、会话、模型、Prompt 和日志分别由对应服务读取。
        if path == "/api/documents":
            return self.send_json({"items": rag.list_documents()})
        if path == "/api/sessions":
            return self.send_json({"items": rag.list_sessions()})
        if path == "/api/models":
            items = llm.list_models(False)
            for item in items:
                item.pop("api_key", None)
            return self.send_json({"items": items})
        if path == "/api/prompts":
            with db.connect() as conn:
                return self.send_json({"items": [dict(r) for r in conn.execute("SELECT * FROM prompts ORDER BY id")]})
        if path == "/api/logs":
            query = parse_qs(u.query)
            limit = min(max(int(query.get("limit", ["100"])[0]), 1), 300)
            with db.connect() as conn:
                rows = conn.execute("SELECT id,model_name,purpose,input_preview,output_preview,duration_ms,status,error,created_at FROM call_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
                stats = conn.execute("SELECT COUNT(*) total,COALESCE(AVG(duration_ms),0) avg_ms,SUM(status='error') errors FROM call_logs").fetchone()
            # MySQL 的 AVG 和 SUM 返回 Decimal，转换后才能编码为 JSON。
            summary = {"total": int(stats["total"] or 0), "avg_ms": float(stats["avg_ms"] or 0),
                       "errors": int(stats["errors"] or 0)}
            return self.send_json({"items": [dict(r) for r in rows], "stats": summary})
        if path.startswith("/api/sessions/"):
            session_id = path.rsplit("/", 1)[-1]
            return self.send_json({"items": rag.get_history(session_id, 40)})
        # 静态路径先 resolve，再确认仍位于 web 目录下，阻止路径穿越。
        if path == "/" or path.startswith("/static/"):
            rel = "index.html" if path == "/" else path[len("/static/"):]
            target = (WEB / rel).resolve()
            if WEB.resolve() not in target.parents and target != WEB.resolve():
                return self.send_json({"error": "not found"}, 404)
            if not target.is_file():
                return self.send_json({"error": "not found"}, 404)
            body = target.read_bytes()
            content_type = "text/html; charset=utf-8" if target.suffix == ".html" else "text/css; charset=utf-8" if target.suffix == ".css" else "application/javascript; charset=utf-8" if target.suffix == ".js" else "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        """处理文档上传、RAG 对话、Agent、模型和 Prompt 写入。"""
        path = urlparse(self.path).path
        try:
            # 文件正文以 Base64 传输，RAG 模块负责保存文件和建立索引。
            if path == "/api/documents":
                data = self.body()
                raw = base64.b64decode(data.get("content_base64", ""), validate=True)
                doc = rag.add_document(str(data.get("name", "document.txt")), raw)
                return self.send_json({"item": doc}, 201)
            # 安装新的 Embedding 模型后，可重建旧文档的向量索引。
            reindex_match = re.fullmatch(r"/api/documents/(\d+)/reindex", path)
            if reindex_match:
                updated = rag.reindex_document(int(reindex_match.group(1)))
                return self.send_json({"ok": updated}, 200 if updated else 404)
            # 问答先检索来源，再逐段发送模型生成的正文。
            if path == "/api/chat/stream":
                data = self.body()
                question = str(data.get("question", "")).strip()
                if not question:
                    return self.send_json({"error": "请输入问题"}, 400)
                model = self.selected_model(data)
                sid = str(data.get("session_id") or uuid.uuid4())
                rag.save_message(sid, "user", question)
                hits = rag.search(question, 5)
                prompt = "\n\n".join(f"来源：{h['name']}（片段 {h['ordinal'] + 1}）\n{h['content']}" for h in hits)
                with db.connect() as conn:
                    saved = conn.execute("SELECT template FROM prompts ORDER BY id LIMIT 1").fetchone()
                template = saved["template"] if saved else "仅依据参考资料回答。\n{context}\n问题：{question}"
                try:
                    query_prompt = template.replace("{context}", prompt or "（无匹配文档）").replace("{question}", question)
                except Exception:
                    query_prompt = f"参考资料：\n{prompt}\n问题：{question}"
                history = rag.get_history(sid, 7)
                hist = "\n".join(f"{m['role']}: {m['content']}" for m in history[:-1])
                if hist:
                    query_prompt += "\n\n最近对话（仅用于理解上下文，文档事实仍以引用资料为准）：\n" + hist[-3000:]
                cites = [h["citation"] for h in hits]
                self.start_events()
                answer = ""
                error = ""
                started = time.perf_counter()
                try:
                    self.send_event({"session_id": sid, "citations": cites})
                    for piece in llm.stream(query_prompt, model):
                        answer += piece
                        self.send_event({"session_id": sid, "delta": piece})
                except llm.ModelError as exc:
                    error = str(exc)
                    self.send_event({"warning": error})
                    if not answer:
                        answer = ("模型暂不可用，以下是检索到的资料。\n\n" + prompt[:2600]) if hits else "未找到相关资料，请先上传文档或调整问题。"
                        self.send_event({"delta": answer})
                except (BrokenPipeError, ConnectionResetError):
                    return
                rag.save_message(sid, "assistant", answer, cites)
                elapsed = int((time.perf_counter() - started) * 1000)
                db.record_log(model, "RAG 问答", query_prompt, answer, elapsed, "error" if error else "success", error)
                self.send_event({"done": True, "session_id": sid, "citations": cites})
                return
            # Agent 依次发送工具选择、工具结果和模型正文。
            if path == "/api/agent/stream":
                data = self.body()
                task = str(data.get("task", "")).strip()
                if not task:
                    return self.send_json({"error": "请描述要完成的任务"}, 400)
                model = self.selected_model(data)
                self.start_events()
                try:
                    for event in agent.run_events(task, data, model):
                        self.send_event(event)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as exc:
                    self.send_event({"type": "error", "message": str(exc)})
                return
            # Agent 的工具和输入校验统一由 agent 模块处理。
            if path == "/api/agent/run":
                data = self.body()
                task = str(data.get("task", "")).strip()
                if not task:
                    return self.send_json({"error": "请描述要完成的任务"}, 400)
                return self.send_json(agent.run(task, data))
            if path == "/api/models":
                data = self.body()
                name, provider, base_url, model = model_fields(data)
                with db.connect() as conn:
                    db.lock_model_default(conn)
                    cur = conn.execute("INSERT INTO models(name,provider,base_url,model,api_key,enabled,created_at) VALUES(?,?,?,?,?,?,?)",
                                       (name, provider, base_url, model, str(data.get("api_key") or ""), int(data.get("enabled", True)), db.now()))
                    db.ensure_model_default(conn)
                    item = dict(conn.execute("SELECT * FROM models WHERE id=?", (cur.lastrowid,)).fetchone())
                item.pop("api_key", None)
                return self.send_json({"item": item}, 201)
            # 编辑时空密钥保留原值，只有明确要求清除时才删除。
            update_match = re.fullmatch(r"/api/models/(\d+)/update", path)
            if update_match:
                data = self.body()
                name, provider, base_url, model = model_fields(data)
                model_id = int(update_match.group(1))
                with db.connect() as conn:
                    existing = conn.execute("SELECT api_key FROM models WHERE id=?", (model_id,)).fetchone()
                    if not existing:
                        return self.send_json({"error": "模型不存在"}, 404)
                    key = "" if data.get("clear_key") is True else str(data.get("api_key") or existing["api_key"])
                    conn.execute("UPDATE models SET name=?,provider=?,base_url=?,model=?,api_key=? WHERE id=?",
                                 (name, provider, base_url, model, key, model_id))
                    item = dict(conn.execute("SELECT * FROM models WHERE id=?", (model_id,)).fetchone())
                item.pop("api_key", None)
                return self.send_json({"item": item})
            # 切换模型状态，停用后调用页面不会再提供该模型。
            status_match = re.fullmatch(r"/api/models/(\d+)/status", path)
            if status_match:
                data = self.body()
                if not isinstance(data.get("enabled"), bool):
                    return self.send_json({"error": "enabled 必须是布尔值"}, 400)
                if not db.set_model_enabled(int(status_match.group(1)), data["enabled"]):
                    return self.send_json({"error": "模型不存在"}, 404)
                return self.send_json({"ok": True})
            # 一个设置行保存默认模型 ID，切换时自动替换原默认值。
            default_match = re.fullmatch(r"/api/models/(\d+)/default", path)
            if default_match:
                self.body()
                if not db.set_model_default(int(default_match.group(1))):
                    return self.send_json({"error": "模型不存在"}, 404)
                return self.send_json({"ok": True})
            # 每个模型独立生成，队列把片段汇总到同一个 SSE 响应。
            if path == "/api/models/compare/stream":
                data = self.body()
                prompt = str(data.get("prompt", "")).strip()
                ids = data.get("model_ids")
                models = [model for model in llm.list_models() if ids is None or model["id"] in ids]
                if not prompt or not models:
                    return self.send_json({"error": "请输入问题并选择已启用的模型"}, 400)
                events: queue.Queue = queue.Queue()

                def compare_model(model: dict) -> None:
                    """在工作线程中读取一个模型的流并记录调用结果。"""
                    started = time.perf_counter()
                    answer = ""
                    error = ""
                    events.put({"type": "start", "id": model["id"], "name": model["name"]})
                    try:
                        for piece in llm.stream(prompt, model):
                            answer += piece
                            events.put({"type": "delta", "id": model["id"], "delta": piece})
                    except llm.ModelError as exc:
                        error = str(exc)
                        events.put({"type": "error", "id": model["id"], "message": error})
                    finally:
                        elapsed = int((time.perf_counter() - started) * 1000)
                        try:
                            db.record_log(model, "模型横向对比", prompt, answer, elapsed, "error" if error else "success", error)
                        finally:
                            events.put({"type": "finish", "id": model["id"], "duration_ms": elapsed})

                self.start_events()
                with ThreadPoolExecutor(max_workers=min(5, len(models))) as pool:
                    for model in models:
                        pool.submit(compare_model, model)
                    finished = 0
                    try:
                        while finished < len(models):
                            event = events.get()
                            self.send_event(event)
                            if event["type"] == "finish":
                                finished += 1
                        self.send_event({"type": "done"})
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return
            # 同一问题并发发送到多个已启用模型，并保留每个模型的耗时。
            if path == "/api/models/compare":
                data = self.body()
                prompt = str(data.get("prompt", "")).strip()
                models = [m for m in llm.list_models() if not data.get("model_ids") or m["id"] in data["model_ids"]]
                if not prompt or not models:
                    return self.send_json({"error": "请填写问题并启用至少一个模型"}, 400)
                results = []
                with ThreadPoolExecutor(max_workers=min(5, len(models))) as pool:
                    futures = {pool.submit(llm.logged_complete, prompt, m, "模型横向对比"): m for m in models}
                    for future in as_completed(futures):
                        m = futures[future]
                        try:
                            answer, duration = future.result()
                            results.append({"model_id": m["id"], "model_name": m["name"], "answer": answer, "duration_ms": duration, "status": "success"})
                        except llm.ModelError as exc:
                            results.append({"model_id": m["id"], "model_name": m["name"], "answer": "", "duration_ms": 0, "status": "error", "error": str(exc)})
                return self.send_json({"items": results})
            # 更新 Prompt 时递增版本号；没有 ID 时新增一条模板。
            if path == "/api/prompts":
                data = self.body()
                if not str(data.get("name", "")).strip() or not str(data.get("template", "")).strip():
                    return self.send_json({"error": "名称和模板不能为空"}, 400)
                with db.connect() as conn:
                    pid = data.get("id")
                    if pid:
                        conn.execute("UPDATE prompts SET name=?,template=?,version=version+1,updated_at=? WHERE id=?", (data["name"], data["template"], db.now(), pid))
                    else:
                        conn.execute("INSERT INTO prompts(name,template,updated_at) VALUES(?,?,?)", (data["name"], data["template"], db.now()))
                return self.send_json({"ok": True})
            return self.send_json({"error": "not found"}, 404)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            return self.send_json({"error": f"服务器处理失败：{exc}"}, 500)

    def do_DELETE(self) -> None:
        """删除指定文档或模型配置。"""
        match = re.fullmatch(r"/api/documents/(\d+)", urlparse(self.path).path)
        if match:
            return self.send_json({"ok": rag.delete_document(int(match.group(1)))})
        match = re.fullmatch(r"/api/models/(\d+)", urlparse(self.path).path)
        if match:
            deleted = db.delete_model(int(match.group(1)))
            return self.send_json({"ok": deleted, **({} if deleted else {"error": "模型不存在"})}, 200 if deleted else 404)
        self.send_json({"error": "not found"}, 404)


def main() -> None:
    """加载本机配置，初始化 MySQL/Redis 并启动 HTTP 服务。"""
    load_env()
    db.init_db()
    redis_cache.initialize()
    host, port = os.getenv("HOST", "127.0.0.1"), int(os.getenv("PORT", "8000"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"AI 全栈项目合集已启动：http://{host}:{port}")
    print(f"MySQL 数据库：{os.getenv('MYSQL_DATABASE', 'ai_portfolio')}")
    print(f"Redis 状态：{'已连接' if redis_cache.status()['connected'] else '不可用，检索将绕过缓存'}")
    # 双击启动脚本时，等端口绑定成功后再打开浏览器。
    if "--open-browser" in sys.argv:
        try:
            webbrowser.open(f"http://{host}:{port}")
        except webbrowser.Error as exc:
            print(f"无法自动打开浏览器，请手动访问上面的地址：{exc}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("正在停止服务…")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
