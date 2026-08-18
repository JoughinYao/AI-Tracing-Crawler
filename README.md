# AI Tracing Crawler Backend

独立爬虫后端服务，默认监听 `8001`。系统后端通过 HTTP 调用：

```http
POST /internal/crawl
Content-Type: application/json
```

## 支持的信源

- `github_trending`
- `github_codex`
- `github_pi_agent`
- `github_hermes`
- `github_opencode`
- `deepseek_news`
- `minimax_news`
- `bytedance_seed_blog`
- `glm_new_releases`
- `kimi_blog`
- `qwen_research`
- `workbuddy_changelog`
- `huggingface_blog`
- `aihot`
- `qbitai`

GitHub 类信源使用 GitHub 官方 API，不做网页爬取。
除 `github_trending` 外，所有信源默认按时间窗口返回内容：如果源站提供完整时间，严格保留最近 24 小时；如果源站日期只精确到日，则保留北京时间今天和昨天，交给系统端按 `external_id`/`content_hash` 去重。如果该窗口内无内容，会正常返回 `success` + `items=[]`。
`minimax_news` 是 MiniMax 官方新闻源，列表页可能一天多篇，爬虫会用无头浏览器解析新闻列表并逐篇抓详情。
`bytedance_seed_blog` 是 ByteDance Seed 官方 Blog 源，当前按指定列表页 `https://seed.bytedance.com/zh/blog?order_desc=true&offset=36` 只抓第一条消息，并进入详情页抽取全文和封面图。
`glm_new_releases` 是 GLM/智谱 AI 官方新品发布源，读取 `https://docs.bigmodel.cn/cn/update/new-releases.md`，源站日期只精确到日，按北京时间今天和昨天过滤。
`kimi_blog` 是 Kimi 官方 Blog 源，抓取列表页文章；源站日期只精确到日，按北京时间今天和昨天过滤。
`qwen_research` 是 Qwen 官方 Research 源，调用 Qwen 文章 API 并按最近 24 小时过滤。
`workbuddy_changelog` 是 WorkBuddy 官方更新日志源，单页解析版本条目；源站日期只精确到日，按北京时间今天和昨天过滤，`original_url` 固定为更新日志页面。
`huggingface_blog` 是 Hugging Face Blog RSS 三方源，直接读取 `https://huggingface.co/blog/feed.xml`，只保留最近 24 小时文章，不做 LLM/Agent/金融 AI 相关性筛选。
`aihot` 是 AIHOT 三方 API 源，调用 `https://aihot.virxact.com/api/v1/items?mode=selected&window=24h&by=timeline`，保留 AIHOT 最近 24 小时精选条目，不再做额外相关性筛选。
`qbitai` 走通用三方文章源：先从列表容器解析多篇文章，再并发抓详情、抽正文/图片，并用 LLM 筛选 LLM、Agent、金融 AI 强相关内容。

## 配置

```powershell
cd D:\AI-Tracing-Crawler
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
Copy-Item .env.example .env
```

编辑 `.env`，填入三方 LLM 和 GitHub 配置：

```env
OPENAI_BASE_URL=https://new-api.finstep.cn/v1
OPENAI_API_KEY=your-key
OPENAI_MODEL=your-enabled-model

GITHUB_TOKEN=github_pat_xxx
```

## 启动

```powershell
.\.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8001 --log-level info
```

开发时推荐使用自动重启模式，修改 `app` 目录下代码后会自动重启后端：

```powershell
.\scripts\start-dev.ps1
```

等价手动命令：

```powershell
.\venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8001 --log-level info --reload --reload-dir app
```

## 调试

Swagger:

```text
http://localhost:8001/docs
```

请求体示例：

```json
{
  "source_name": "github_codex"
}
```

三方文章源支持可选增量参数：

```json
{
  "source_name": "qbitai",
  "since": "2026-08-14T00:00:00+08:00",
  "max_items": 10
}
```

## 动态三方信源配置

系统端可以保存用户填写的信源配置，然后同步给爬虫端。GitHub 仓库源和自定义三方文章源必须分开实现：

- GitHub 仓库源：只需要 GitHub 仓库地址，走 GitHub API。
- 自定义三方文章源：需要列表页 URL、XPath、文章 URL 正则，走网页解析。

同步接口会先做一次自测。自测成功才保存并激活配置；失败会返回失败原因，不会激活坏配置。

### 动态 GitHub 仓库源

爬虫端会把动态配置保存到 `data/github_repository_sources.json`，并在运行时实时加载。

```http
POST /internal/sources/github-repository
Content-Type: application/json
```

```json
{
  "source_name": "github_my_agent",
  "repo_url": "https://github.com/openai/codex",
  "is_official": false
}
```

字段说明：

| 字段名 | 说明 |
|---|---|
| `source_name` | 爬虫端信源名，只允许小写字母、数字、下划线，长度 2-64。 |
| `repo_url` | GitHub 仓库地址，也可传 `owner/repo`。 |
| `is_official` | 是否官方源，默认 `false`。 |

成功响应会包含：

```json
{
  "status": "success",
  "source_name": "github_my_agent",
  "source_type": "github_repository",
  "source_url": "https://github.com/openai/codex",
  "self_test": {
    "status": "completed",
    "message": "GitHub 仓库自测通过",
    "repo_full_name": "openai/codex"
  }
}
```

删除动态 GitHub 仓库源：

```http
DELETE /internal/sources/github-repository/{source_name}
```

### 动态自定义三方文章源

系统端可以保存用户填写的三方文章源配置，然后同步给爬虫端。爬虫端会把动态配置保存到
`data/third_party_sources.json`，并在运行时实时加载；同步成功后无需重启即可通过
`/internal/crawl` 抓取该 `source_name`。

### 列出全部信源

```http
GET /internal/sources
```

### 新增或更新三方文章源

```http
POST /internal/sources/third-party
Content-Type: application/json
```

```json
{
  "source_name": "machine_heart",
  "source_url": "https://www.jiqizhixin.com",
  "platform": "机器之心",
  "list_container_xpath": "/html/body",
  "article_url_regex": "https?://www\\.jiqizhixin\\.com/articles/.*",
  "default_max_candidates": 30,
  "default_max_items": 10,
  "default_max_pages": 1,
  "render_list_page": false,
  "render_article_page": false,
  "source_tags": ["机器之心"],
  "blocked_url_keywords": ["tag/", "author=", "#", "javascript:"]
}
```

字段说明：

| 字段名 | 说明 |
|---|---|
| `source_name` | 爬虫端信源名，只允许小写字母、数字、下划线，长度 2-64。 |
| `source_url` | 列表页或站点首页 URL。 |
| `platform` | 平台展示名，例如 `机器之心`、`Hugging Face`。 |
| `list_container_xpath` | 只在该 XPath 容器内解析文章链接。 |
| `article_url_regex` | 文章链接正则，匹配到的链接才会进入候选。 |
| `default_max_candidates` | 列表页最多取多少候选文章进入详情抓取。 |
| `default_max_items` | 筛选后最多返回多少条 item。 |
| `default_max_pages` | 预留字段，当前通用源主要使用单列表页。 |
| `render_list_page` | 列表页是否用 DrissionPage 无头浏览器渲染。 |
| `render_article_page` | 文章页是否用 DrissionPage 无头浏览器渲染。 |
| `source_tags` | 追加到 item 的来源标签。 |
| `blocked_url_keywords` | 链接过滤关键词。 |

同步成功后测试：

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8001/internal/crawl -ContentType 'application/json; charset=utf-8' -Body '{"source_name":"machine_heart","max_items":10}'
```

### 删除动态三方源

```http
DELETE /internal/sources/third-party/{source_name}
```

只删除动态配置，不删除内置信源。
