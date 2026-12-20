# yuancang-sources

定时抓取书源站点的**书源**和**订阅源**，自动去重、校验后用 GitHub Actions 每日更新，
产出可直接导入「阅读 / Legado」的 JSON 列表：

- [源仓 yuancang.cc](https://yuancang.cc)：`yuancang.py`，接口抓取（category 1 书源 / 3 订阅源）
- [源仓库 yck2027.vip](https://www.yck2027.vip/yuedu/index/index.html)：`yck.py`，网页抓取（书源 / 书源合集 / 订阅源 / 订阅源合集）
- [Yiove 书源仓库 shuyuan.yiove.com](https://shuyuan.yiove.com)：`yiove.py`，接口抓取（全量书源接口 + 书源合集）

各站点的结果分别去重、分别输出；同一个源在多个站都出现时会保留多份。

## 产出

| 文件 | 内容 |
| --- | --- |
| `web/data/` | 前端和导入接口用的分块数据（每块 ≤20MiB，**JSON Lines 格式**：每行一条源，行间以 `,` 分隔，便于 `/all/` 直接字节拼接） |
| `web/data/index.json` | 分块索引（kind → [{site, file}]） |
| `output/report.json` | 本次运行的统计、可疑/无效条目及原因 |

`output/booksource-<site>.json`、`output/subscribe-<site>.json` 仍会在运行时生成（本地调试用），
但**不提交进仓库**：全量数据可达数百 MB，超过 GitHub 单文件 100 MB 限制。

`<site>` 为 `yuancang`、`yck` 或 `yiove`。在 Legado 里：书源 → 右上角 → 从网络导入，填

- 全部书源：`https://myyd.pages.dev/all/booksource.json`（订阅源为 `/all/subscribe.json`）
- 单站点：`https://myyd.pages.dev/all/booksource.json?site=yck`（或 `?site=yuancang`）

也可以直接用前端页面的「一键导入」按钮。

## 处理流程

每个站点一个独立进程（`yck.py`、`yuancang.py`、`yiove.py`），各用自己的池子和目录，互不占内存：

1. **抓取列表**：翻页到最后一页为止
   - 源仓：`GET /api/v1/sources?category_id=1|3`（每页 100）
   - 源仓库：四类列表页 `/yuedu/<section>/index.html?page=N`，从中收集 `/yuedu/<section>/content/id/<id>.html`
2. **增量抓取内容**（每条是一个 Legado 源 JSON 数组，一个文件可能含多条源）
   - 源仓：`GET /api/v1/sources/{id}/content`
   - 源仓库：`GET /yuedu/<section>/json/id/<id>.json`
   - Yiove：`GET /import/book-sources/{page}-100`（全量条目一次 100 条，约 321 页；逐条接口 `/shuyuan/book-source/{id}` 内容相同但 3 万多次请求会被限流）；合集走 `/import/book-source-collection/{id}`
   - `state/catalog-<site>.json`（提交进仓库）记录已抓条目，`state/pool-<site>.jsonl`（放 Actions 缓存，JSONL 逐行存取）保存解析结果
   - 只重新拉取新出现的、有变化的或上次失败的条目；从站点下架的条目继续保留，不再请求
   - 缓存缺失时自动全量抓取；`--refresh` 或 Actions 手动触发的 refresh 选项可强制全量
   - 每 100 条落盘一次，运行中途失败也能从断点续抓
3. **去重**（按站点分别进行）：
   - 跨条目的相同源（`类型|url|名称` 相同）只保留下载量最高的那一个
   - 完全相同（规范化 JSON 哈希一致）的条目再去一遍
4. **校验**：
   - 无效（丢弃）：缺少 url/名称、url 不是 http(s)、状态为失效、书源没有 search/explore 规则
   - 可疑（不输出，只记录到 report）：有 url 和名称但缺少搜索或发现地址等
   - 判定无效的条目会同时从条目池里清掉，这是唯一会删除条目的情况
5. 写出该站点的分块数据（JSON Lines）；Actions 在每个站点抓完后立即提交一次（`web/data/`、`state/catalog-<site>.json`、`output/report.json`），后面的步骤失败也不会丢已完成的成果

## 本地运行

只依赖 Python 3.10+ 标准库：

```bash
# 匿名（列表和内容接口匿名可读）
python yuancang.py

# 登录（推荐，避免匿名限流）
export YUANCANG_ACCOUNT=your@email.com
export YUANCANG_PASSWORD=your-password
python yuancang.py

# 只抓每个分类前 50 条做测试
python yuancang.py --limit 50 --dry-run
```

环境变量：

| 变量 | 说明 |
| --- | --- |
| `YUANCANG_ACCOUNT` / `YUANCANG_PASSWORD` | 账号密码，脚本会先登录再抓 |
| `YUANCANG_TOKEN` | 已有的 access_token（优先于账号密码） |
| `YUANCANG_BASE_URL` | 覆盖站点地址（默认 `https://yuancang.cc`） |
| `YUANCANG_RATE_LIMIT` | 源仓每分钟请求上限（默认 90，站点限 100） |
| `YCK_BASE_URL` | 覆盖源仓库地址（默认 `https://www.yck2027.vip`） |
| `YCK_RATE_LIMIT` | 源仓库每分钟请求上限（默认 150） |
| `YIOVE_BASE_URL` | 覆盖 Yiove 接口地址（默认 `https://shuyuan-api.yiove.com`） |
| `YIOVE_RATE_LIMIT` | Yiove 每分钟请求上限（默认 60） |

## 前端页面（CF Pages）

`web/` 是一个纯静态页面（无构建步骤），用于浏览和批量导入：

- 顶部一键导入（书源 / 订阅源），导入协议为 `yuedu://booksource/importonline?src=…` / `yuedu://rsssource/importonline?src=…`，
  地址是本站的合并接口 `/all/booksource.json`（可加 `?site=yck` 只导入某站）
- 两个 tab：书源、订阅源，带条数；多站点时可按站点筛选
- 搜索过滤（名称 / 地址 / 分组）
- 勾选单个或「全选当前」，可复制选中地址或把选中条目下载成 Legado JSON
- 单条「导入」走 `/entry/<分块>/<位置>`，返回只含该条源的 JSON 数组
- 列表数据从本站同源的分块文件 `web/data/*.json` 读取（CDN 压缩 + 缓存），页面本身不存数据

部署到 Cloudflare Pages：Workers & Pages → Create → Pages → Connect to Git，
选本仓库，**Build output directory 填 `web`**（不需要 build command），之后每次 push 自动发布。

访问密码由 [`functions/_middleware.js`](functions/_middleware.js) 做 HTTP Basic Auth 校验：
在 Pages 项目 Settings → Environment variables 里配置 `SITE_PASS`（必填，不配则站点返回 503），
`SITE_USER` 可选（默认 `admin`）。`/all/`、`/entry/` 不设密码（阅读 App 无法带密码请求）；`/data/` 分块仍要密码，
查看器页面与其同源，登录后浏览器请求会自动带上凭据，无需额外处理。
也可以本地预览：

```bash
python -m http.server 8087
# open http://127.0.0.1:8087/web/
```

## GitHub Actions

[`update.yml`](.github/workflows/update.yml) 每天 02:30（北京时间）运行，也可以手动 `workflow_dispatch`（可勾选 refresh 强制全量）。
两个站点依次抓取，每个站点抓完由 [`save.sh`](.github/save.sh) 单独提交；条目池最后存入 Actions 缓存。

如需登录抓取，在仓库 **Settings → Secrets and variables → Actions** 添加：

- `YUANCANG_ACCOUNT`
- `YUANCANG_PASSWORD`

不添加也能跑（匿名访问），只是可能更容易被限流。

## 注意

- 两个站点上的源都由用户上传，质量参差；本仓库只做结构和字段校验，不实际联网请求每个源指向的站点。
- `access_token` 有效期 2 小时、`refresh_token` 7 天，因此 Actions 每次运行都重新登录，而不是复用 token。
