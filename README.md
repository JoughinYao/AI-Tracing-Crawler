# AI Tracing Crawler Backend

AI Tracing 的独立爬虫后端。服务从官方站点、GitHub、RSS 和三方资讯站获取近期 AI 产品与工程资讯，抽取正文、图片和结构化事实，再通过 LLM 生成中文摘要与增强字段，以 HTTP JSON 返回给系统后端。

- 默认端口：`8101`
- 系统后端默认地址：`http://127.0.0.1:8100`
- API 文档：`http://127.0.0.1:8101/docs`
- 健康检查：`GET /health`

项目不保存业务资讯、去重记录或用户数据；入库、跨日去重、首页更新提示及三方内容的最终挂载由系统后端负责。爬虫端只会把动态信源配置保存到本地 `data/` 目录。

## 功能概览

### 信源抓取

支持四类信源，全部通过统一的 `POST /internal/crawl` 接口调用：

| 类型 | 当前信源 | 抓取方式 | 处理规则 |
| --- | --- | --- | --- |
| GitHub 仓库 | `github_codex`、`github_pi_agent`、`github_hermes`、`github_opencode`，以及动态 GitHub 仓库 | GitHub REST API | 读取最新 Release；若 24 小时内没有新 Release，仍返回当日仓库指标快照（star、fork、watcher、open issues）。分类固定为 `runtime`。 |
| GitHub 热榜 | `github_trending` | 无头浏览器解析 Trending 页面，GitHub API 获取 README | LLM 先筛出 AI 强相关项目，再并发获取 README、组装内容；分类固定为 `trending`。 |
| 官方源 | `deepseek_news`、`minimax_news`、`bytedance_seed_blog`、`glm_new_releases`、`kimi_blog`、`qwen_research`、`workbuddy_changelog` | 站点 API、HTTP 页面或必要时浏览器渲染 | 抓取官网更新、新闻、研究或 Changelog，并进入文章详情页抽取正文和重要图片。 |
| 三方资讯源 | `huggingface_blog`、`aihot`、`qbitai`，以及动态三方文章源 | RSS、公开 API 或通用网页解析 | `huggingface_blog` 不做相关性筛选；AIHOT 和通用源严格筛选 LLM、Agent、金融 AI 产品/工程内容，过滤股市、融资、人事、硬件、具身智能等非直接 AI 技术内容。 |

内置信源可通过 `GET /internal/sources` 查看。动态信源从 `data/github_repository_sources.json` 和 `data/third_party_sources.json` 运行时加载，新增、修改或删除后无需重启服务。

### 时间窗口与增量

除 `github_trending` 外，默认只返回最近 24 小时的内容。

- 源站提供精确时间：严格判断是否位于最近 24 小时窗口内。
- 源站只提供日期：保留北京时间今天和昨天的内容，由系统端使用 `external_id` 和 `content_hash` 去重。
- `since`：请求可传入 ISO 8601 时间。它只会将窗口收窄到“最近 24 小时”和 `since` 中较晚的时间，不会拉取更早历史。
- `max_items`：限制本次最多返回的 item 数量；第三方通用源通常会先抓取更大的候选集再筛选。

### 内容抽取与 LLM 增强

网页类信源以 `httpx + lxml + trafilatura` 为主：`lxml` 定位列表/详情元素，`trafilatura` 抽取可读正文，随后保留正文中的重要图片链接。需要 JavaScript 渲染的站点才使用 DrissionPage 无头 Chromium。

每个未预处理 item 会把完整已抓取正文（`raw_content`）、列表信息、图片候选和来源元数据发送给 LLM，而不是只发送 `content_excerpt`。LLM 返回中文标题、3-5 句中文摘要、事实点、技术细节、价值解读、风险限制、行动建议、证据摘录等结构化字段。

LLM 调用按 `CRAWLER_LLM_CONCURRENCY` 并发执行。单次调用失败会指数退避重试，重试次数由 `CRAWLER_LLM_MAX_RETRIES` 控制（默认 2，即最多 3 次尝试）。最终失败时不会丢弃已抓到的基础内容：item 会以 `llm_status=failed`、`processing_status=failed` 返回，批次状态可能为 `partial_success` 或 `llm_failed`。

分类值受枚举约束：`runtime`、`trending`、`llm`、`agent`、`finance`、`other`。 `finance` 仅代表金融业务场景中的 AI 产品或工程实践；模型成本、公司融资、股价、收购和人事变动不属于 `finance`。

### 三方内容关联

三方文章会生成 `company`（受允许值域约束）与 `domain`（`agent`、`llm`、`other`）。当配置了 `SYSTEM_BACKEND_URL` 和 LLM Key 时，爬虫会：

1. 按 `(company, domain)` 向系统端请求近 7 天的官方候选列表：`POST /internal/crawler/official-candidates`。
2. 用标题、时间和来源对候选进行 LLM 初筛。
3. 对命中的候选向系统端请求完整详情：`POST /internal/crawler/official-items/detail`。
4. 用 LLM 判断是否为评测、教程、补充、基准对比或照搬内容，并把匹配到的系统端官方内容 ID 写入 item 的 `relation.target_id`。

关联判断失败或系统端接口不可用时，三方内容仍会正常返回，`relation=null`。是否把三方内容挂载到官方内容、是否丢弃 `duplicate`，由系统端依据 `relation` 决定。

### 并发与日志

- `POST /internal/crawl/batch`：按 `CRAWLER_SOURCE_CONCURRENCY` 并发抓取多个信源。
- GitHub Trending：README 下载和 item 组装使用线程池并发。
- 通用三方文章源、Hugging Face RSS：文章详情使用线程池并发。
- LLM 增强：使用 `asyncio.to_thread` 加信号量控制并发；网络 I/O 和 LLM 调用不会被 Python GIL 串行化。
- 日志为中文，包含请求 ID、开始抓取、原始条目数、LLM 成功/失败数、三方关联请求、返回状态和耗时。可依据 `request_id` 串联一次完整爬取。

## 环境要求

- Python 3.11 或更高版本。
- 能访问目标信源、GitHub API 与 LLM 网关的网络出口。
- 仅对需渲染的信源：可执行的 Chrome 或 Chromium，以及服务账户对其的启动权限。
- GitHub 仓库和 GitHub Trending 建议配置 `GITHUB_TOKEN`，避免匿名 API 限流。

Chrome 解决的是 JavaScript 渲染能力，不解决机房 IP 被目标站拒绝、网络不可达、TLS 被重置或验证码挑战。若服务器网络需要经由合规代理访问外部站点，配置 `CRAWLER_PROXY_SERVER`；若仅个别站点受限，应在日志中按站点定位，不能把所有失败归因于浏览器缺失。

## 快速启动

### Windows 开发环境

```powershell
cd D:\AI-Tracing-Crawler
python -m venv .venv
.\.venv\Scripts\python -m pip install --upgrade pip
.\.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

编辑 `.env`，至少填写 LLM 配置；抓 GitHub 时再填写 `GITHUB_TOKEN`：

```env
OPENAI_BASE_URL=https://your-llm-gateway/v1
OPENAI_API_KEY=your-api-key
OPENAI_MODEL=your-enabled-model

GITHUB_TOKEN=github_pat_xxx
SYSTEM_BACKEND_URL=http://127.0.0.1:8100
```

开发模式会监听 `app/` 目录并自动重启：

```powershell
.\scripts\start-dev.ps1
```

或手动指定端口：

```powershell
.\.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8101 --log-level info --reload --reload-dir app
```

生产启动不使用 `--reload`：

```powershell
.\.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8101 --log-level info
```

### Linux 服务器

```bash
cd /path/to/AI-Tracing-Crawler
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8101 --log-level info
```

没有 `sudo` 时，无法用系统包管理器安装 Chromium。先向管理员确认系统中是否已有可执行浏览器；若没有，只能由管理员安装，或由运维提供并允许执行用户目录中的便携浏览器。即使浏览器就绪，仍需单独验证服务器出口对每个信源的连通性。

## 配置说明

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `OPENAI_BASE_URL` | `https://new-api.finstep.cn/v1` | Anthropic 兼容的三方 LLM 网关地址。 |
| `OPENAI_API_KEY` | 空 | LLM Key；未配置时无法完成增强和三方关联判断。 |
| `OPENAI_MODEL` | `your-enabled-model` | LLM 模型名。 |
| `GITHUB_TOKEN` | 空 | GitHub API Token，建议最小权限、仅用于公开仓库读取。 |
| `CRAWLER_PORT` | `8101` | 服务端口；实际监听端口由 Uvicorn 参数决定。 |
| `CRAWLER_TIMEOUT_MS` | `60000` | HTTP、浏览器及 LLM 的基础超时时间。 |
| `CRAWLER_RENDER_WAIT_MS` | `3000` | 浏览器页面渲染等待时间。 |
| `CRAWLER_SOURCE_CONCURRENCY` | `6` | 批量信源并发数。 |
| `CRAWLER_README_CONCURRENCY` | `5` | GitHub Trending README 抓取并发数。 |
| `CRAWLER_TRENDING_ITEM_CONCURRENCY` | `4` | GitHub Trending item 组装并发数。 |
| `CRAWLER_LLM_CONCURRENCY` | `4` | item 的 LLM 增强并发数。 |
| `CRAWLER_LLM_MAX_RETRIES` | `2` | 单个 LLM 调用的重试次数。 |
| `CRAWLER_ARTICLE_CONCURRENCY` | `5` | 三方文章详情抓取并发数。 |
| `CRAWLER_PROXY_SERVER` | 空 | HTTP/浏览器可用的代理地址，例如 `http://host:port`。 |
| `SYSTEM_BACKEND_URL` | 空 | 系统端内部地址；配置后启用三方内容关联请求。 |
| `SYSTEM_INTERNAL_TOKEN` | 空 | 调用系统端内部聚合接口时的 Bearer Token。 |

不要提交 `.env`、GitHub Token、LLM Key 或代理凭证。`.env.example` 只应保留空值或示例值。

## 接口使用

### 单信源抓取

```http
POST /internal/crawl
Content-Type: application/json; charset=utf-8
```

```json
{
  "source_name": "github_codex",
  "max_items": 10
}
```

PowerShell 示例：

```powershell
$body = @{ source_name = 'github_codex'; max_items = 10 } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8101/internal/crawl -ContentType 'application/json; charset=utf-8' -Body $body | ConvertTo-Json -Depth 12
```

三方源可使用 `since` 限制增量窗口：

```json
{
  "source_name": "qbitai",
  "since": "2026-08-27T00:00:00+08:00",
  "max_items": 10
}
```

### 批量抓取

```http
POST /internal/crawl/batch
```

```json
{
  "source_names": ["github_codex", "deepseek_news", "huggingface_blog"],
  "max_items": 10
}
```

省略 `source_names` 时，会抓取所有内置和已激活的动态信源。返回中 `responses[]` 为每个信源的单独结果，顶层 `stats` 是汇总值。

### 查看已注册信源

```http
GET /internal/sources
```

响应的 `config_origin` 为 `builtin` 或 `dynamic`，`editable=true` 表示可由系统端删除或更新的动态源。

### 新增动态 GitHub 仓库源

```http
POST /internal/sources/github-repository
```

```json
{
  "source_name": "github_my_agent",
  "repo_url": "https://github.com/owner/repository",
  "is_official": false
}
```

`repo_url` 也可为 `owner/repository`。接口先通过 GitHub API 自测；自测通过后才写入 `data/github_repository_sources.json` 并立即生效。删除接口：

```http
DELETE /internal/sources/github-repository/{source_name}
```

### 新增动态三方文章源

```http
POST /internal/sources/third-party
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

系统端需提供列表页 URL、限定文章列表范围的 XPath、文章 URL 正则和是否需要浏览器渲染。接口会执行一次列表解析与文章抓取自测；成功后保存到 `data/third_party_sources.json`，失败时返回原因且不激活配置。删除接口：

```http
DELETE /internal/sources/third-party/{source_name}
```

## 响应数据

所有抓取接口都返回 `status`、`source_name`、`source_url`、`items`、`stats`、`error`。关键 item 字段如下：

| 字段组 | 字段 |
| --- | --- |
| 标识与来源 | `external_id`、`source_name`、`source_type`、`source_url`、`original_url`、`content_hash` |
| 基础内容 | `title`、`summary`、`published_at`、`author`、`language`、`content_excerpt`、`entities`、`tags` |
| 分类 | `category`、`event_type`、`company`、`domain` |
| 内容增强 | `key_points`、`technical_details`、`value_interpretation`、`impact_scope`、`risk_or_limitations`、`recommended_action`、`evidence_excerpts`、`information_gaps`、`content_depth` |
| 图片 | `primary_image`、`image_candidates`；GitHub 类信源固定为空/空数组 |
| 处理状态 | `llm_status`、`processing_status`、`metadata`、`relation` |

`raw_content` 仅供爬虫内部传给 LLM，不会出现在 API 响应。`relation` 仅三方源可能有值，格式包含 `target_id`、`relation_type`、`confidence`、`reason`、`matched_title`、`matched_source_name`、`checked_at`。

| 状态 | 含义 |
| --- | --- |
| `success` | 已完成，可能是正常的 `items=[]`（最近窗口内没有内容）。 |
| `partial_success` | 有 item 返回，但部分 LLM 增强失败。 |
| `llm_failed` | 抓取完成，但本次需要 LLM 增强的 item 均失败；基础内容仍会保留在 `items` 中。 |
| `crawl_failed` | 网络、浏览器、源站 API 或页面解析失败。请查看 `error.code` 与服务日志。 |
| `unsupported_source` | `source_name` 未注册或拼写错误。 |

## 项目结构

```text
AI-Tracing-Crawler/
├── app/
│   ├── main.py                  # FastAPI 路由、抓取编排、批量并发、响应与中文日志
│   ├── config.py                # Pydantic 环境变量配置
│   ├── schemas.py               # 请求、响应、item 和动态信源配置模型
│   ├── log_context.py           # request_id 与请求参数的上下文传递
│   ├── services/
│   │   ├── llm.py               # LLM 重试、中文结构化增强、字段清洗
│   │   ├── github.py            # GitHub REST API 客户端与限流错误
│   │   └── relation.py          # 三方内容与系统端官方内容的关联判断
│   ├── sources/
│   │   ├── registry.py          # 内置/动态信源注册表
│   │   ├── github_repository.py # GitHub Release 与指标快照
│   │   ├── github_trending.py   # Trending、README 并发抓取与筛选
│   │   ├── third_party_articles.py # 通用三方列表、详情、筛选与图片抽取
│   │   └── *.py                 # 各官方源、RSS 和 API 源的适配器
│   └── utils/
│       ├── time_window.py       # 最近 24 小时与日期粒度窗口判断
│       ├── hashing.py           # SHA-256 内容哈希
│       ├── text.py              # 正文清理、摘要截断、slug 处理
│       └── aggregation.py       # company/domain 标准化与历史字段清理
├── data/
│   ├── github_repository_sources.json # 动态 GitHub 仓库配置
│   └── third_party_sources.json       # 动态三方文章源配置
├── scripts/
│   └── start-dev.ps1            # Windows 开发热重载启动脚本
├── requirements.txt             # 运行依赖
├── requirements-dev.txt         # 开发依赖
├── .env.example                 # 环境变量模板
└── README.md
```

## 运维排查

先区分失败类型，避免把不同问题混为“反爬”：

- `Browser not found` / `No such file or directory: chrome`：需要浏览器渲染的信源找不到 Chrome/Chromium。
- `Network is unreachable`：服务器没有到目标域名的网络路由、DNS 或出口权限；不是页面反爬结论。
- `Connection reset by peer`：对端、代理或中间网络主动断开，可能是风控，也可能是网络策略。
- HTTP `403` / `429` / 验证码 / Challenge 页面：才是更直接的访问限制或反自动化信号。
- `GITHUB_RATE_LIMIT`：GitHub API 限流，配置有效 Token 并检查配额。
- `LLM_ERROR`：检查网关 URL、Key、模型名、超时与服务端日志中的重试记录。

部署前建议分别测试 GitHub、RSS、目标官网和 LLM 网关的连通性。对有公开 RSS 或 API 的站点优先使用这些方式；对于明确要求验证码或禁止自动访问的站点，应改用授权 API、官方订阅或公司网页解析服务，而不是依赖浏览器绕过访问限制。
