# AI Tracing Crawler Backend

独立爬虫后端服务，默认监听 `8001`，系统后端通过 HTTP 调用：

```text
POST /internal/crawl
```

当前只保留一个信源：

```text
openai_codex_changelog
```

## Setup

```powershell
cd D:\AI-Tracing-Crawler
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
Copy-Item .env.example .env
```

编辑 `.env`，填入三方 LLM 的 `OPENAI_BASE_URL`、`OPENAI_API_KEY`、`OPENAI_MODEL`。

## Run

```powershell
.\.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8001
```

## Test

Swagger:

```text
http://localhost:8001/docs
```

请求体：

```json
{
  "source_name": "openai_codex_changelog"
}
```
