# yuancang-sources

定时抓取 [源仓 yuancang.cc](https://yuancang.cc) 上的**书源**（category 1）和**订阅源**（category 3），
自动去重、校验后用 GitHub Actions 每日更新，产出可直接导入「阅读 / Legado」的 JSON 列表。

## 产出

| 文件 | 内容 |
| --- | --- |
| `output/booksource.json` | 全部有效书源（Legado 书源导入格式） |
| `output/subscribe.json` | 全部有效订阅源（Legado 订阅导入格式） |
| `output/report.json` | 本次运行的统计、可疑/无效条目及原因 |

在 Legado 里：书源 → 右上角 → 从网络导入，填
`https://raw.githubusercontent.com/<user>/<repo>/main/output/booksource.json`（订阅源同理）。

## 处理流程

1. **抓取列表**：`GET /api/v1/sources?category_id=1|3`（每页 100，翻到 `total` 为止）
2. **增量抓取内容**：`GET /api/v1/sources/{id}/content`，每条内容是一个 Legado 源 JSON 数组，一个文件可能含多条源
   - `state/catalog.json`（提交进仓库）记录每个条目的 `updated_at`，`state/pool.json`（放 Actions 缓存）保存解析结果
   - 只重新拉取新出现的、`updated_at` 变化或上次失败的条目；从源仓下架的条目继续保留，不再请求
   - 缓存缺失时自动全量抓取；`--refresh` 或 Actions 手动触发的 refresh 选项可强制全量
3. **去重**：
   - 跨条目的相同源（`类型|url|名称` 相同）只保留下载量最高的那一个
   - 完全相同（规范化 JSON 哈希一致）的条目再去一遍
4. **校验**：
   - 无效（丢弃）：缺少 url/名称、url 不是 http(s)、状态为失效、书源没有 search/explore 规则
   - 可疑（不输出，只记录到 report）：有 url 和名称但缺少搜索或发现地址等
   - 判定无效的条目会同时从条目池里清掉，这是唯一会删除条目的情况
5. 写出合并列表，并在 Actions 里提交 `output/` 和 `state/catalog.json` 回仓库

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

## 前端页面（CF Pages）

`web/` 是一个纯静态页面（无构建步骤），用于浏览和批量导入：

- 顶部一键导入全部（书源 / 订阅源），导入协议为 `yuedu://booksource/importonline?src=…` / `yuedu://rsssource/importonline?src=…`
- 两个 tab：书源、订阅源，带条数
- 搜索过滤（名称 / 地址 / 分组）
- 勾选单个或「全选当前」，可复制选中地址或把选中条目下载成 Legado JSON
- 数据直接读本仓库 `output/*.json` 的 raw 地址，页面本身不存数据

部署到 Cloudflare Pages：Workers & Pages → Create → Pages → Connect to Git，
选本仓库，**Build output directory 填 `web`**（不需要 build command），之后每次 push 自动发布。

访问密码由 [`functions/_middleware.js`](functions/_middleware.js) 做 HTTP Basic Auth 校验：
在 Pages 项目 Settings → Environment variables 里配置 `SITE_PASS`（必填，不配则站点返回 503），
`SITE_USER` 可选（默认 `admin`）。注意这只保护页面本身，`output/*.json` 的 GitHub raw 地址仍是公开的。
也可以本地预览：

```bash
python -m http.server 8087
# open http://127.0.0.1:8087/web/
```

## GitHub Actions

[`update.yml`](.github/workflows/update.yml) 每天 02:30（北京时间）运行，也可以手动 `workflow_dispatch`。

如需登录抓取，在仓库 **Settings → Secrets and variables → Actions** 添加：

- `YUANCANG_ACCOUNT`
- `YUANCANG_PASSWORD`

不添加也能跑（匿名访问），只是可能更容易被限流。

## 注意

- 源仓上的源由用户上传，质量参差；本仓库只做结构和字段校验，不实际联网请求每个源指向的站点。
- `access_token` 有效期 2 小时、`refresh_token` 7 天，因此 Actions 每次运行都重新登录，而不是复用 token。
