# AI 全栈项目合集

这个项目把简历中的三个项目放在一个本机工作台中：私有知识库问答、工具型 Agent、模型网关与对比调试。

## 快速启动

项目依赖和数据库连接配置保存在 `.env`；该文件已加入 `.gitignore`。如需重新配置，参考 `.env.example`。

Windows 上可直接双击 `setup.bat` 安装依赖，再双击 `start.bat` 启动并打开浏览器。窗口会保留错误信息。

也可以在 PowerShell 中运行：

```powershell
./setup.ps1 -NoPause
./start.ps1 -NoPause
```

打开 `http://127.0.0.1:8000`。`setup.ps1` 会创建 `.venv` 并安装 `requirements.txt`；启动时自动建 MySQL 数据库和表。

## 本机服务

- **MySQL**：`127.0.0.1:3306`，用户 `root`，无密码，数据库名 `ai_portfolio`。项目启动时创建数据库和业务表。
- **Redis**：`127.0.0.1:6379`，密码从 `.env` 的 `REDIS_URL` 读取，用于缓存检索结果。Redis 暂时不可用时，检索会直接读取 MySQL。
- **Ollama**：默认模型配置为 `mimo-v2.6:latest`。聊天使用 Ollama 的流式 HTTP 接口，LangChain 负责消息模板和 OpenAI 兼容模型调用。
- **Embedding**：默认模型名为 `nomic-embed-text`。本机目前未安装该模型时，导入和检索仍可用 BM25；安装后可点击文档行的 `↻` 重建索引生成语义向量。

要启用向量检索，可在本机运行：

```powershell
ollama pull nomic-embed-text
```

然后重启系统，并对已有文档使用重新索引接口：`POST /api/documents/{id}/reindex`。向量存放在 MySQL，Redis 普通版即可使用，无需 RediSearch。

## 三个模块

1. **知识库问答**：LangChain 递归分块；Ollama Embedding 可用时用余弦相似度与 BM25 混合排序；不可用时使用 BM25；通过 SSE 逐段显示回答并引用文档名和片段号。
2. **Agent 工具流**：包含知识检索、文档摘要、JSON 统计、HTTP GET。每个工具有明确的参数检查，页面显示工具选择、输入和结果。
3. **模型网关**：统一 Ollama 和 OpenAI 兼容模型；支持启用与停用、调用时选择模型、流式并发对比、Prompt 模板和 MySQL 调用记录。

知识库支持 TXT、Markdown、PDF、DOCX、CSV、JSON、Python 和 HTML 文件。DOCX 会提取正文段落和表格文字，图片中的文字暂不识别。调用记录页面可展开每条记录，查看输入、输出和错误信息。

模型网关中可点击每条连接的“编辑”修改名称、Provider、地址和模型名。编辑时 API Key 留空会保留原值，勾选清除选项后才会删除。

每个已启用模型都有默认开关，开启一个会自动关闭原来的默认开关。停用或删除默认模型时，系统会选择第一个仍启用的模型。没有启用模型时不设置默认值。问答和 Agent 未手动选择模型时使用默认模型。

本机 Ollama 返回 502 或 503 且尚未输出正文时，网关会使用 CPU 和 4096 上下文重试。CPU 推理可能较慢，上下文也会缩短。若仍失败，请检查 Ollama 日志、显存和模型是否可正常加载。

Agent 调用 Ollama 时会减少重复生成。模型达到单次生成上限时，系统会携带已输出内容续写，最多续写两次。达到续写上限或连接提前断开时，页面会保留已收到的内容并提示回答可能不完整。

## 代码目录

```text
app.py                 简单 HTTP API、SSE 和静态页面服务
core/db.py             MySQL 连接、表结构与调用记录
core/redis_cache.py    Redis 检索缓存
core/llm.py            LangChain 聊天模型、Embedding 与输出解析
core/rag.py            文档分块、向量/BM25 检索和会话
core/agent.py          Agent 工具选择与执行
web/                   原生 HTML、CSS、JavaScript 页面
data/uploads/          上传的原始文档
requirements.txt       项目依赖
setup.ps1              创建和准备 .venv
start.ps1              用 .venv 启动服务
```

Python 服务模块包含中文说明和关键流程注释。数据库和模型密码只从本机 `.env` 读取；不要把 `.env` 发到公开仓库。
