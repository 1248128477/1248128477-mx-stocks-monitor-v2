# monitor

基于 akshare 的免费行情源，按 5 分钟固定刻扫描 A/B/C 三套选股条件，生成 6 个统一风格的静态页面，并通过飞书推送当日新增和 15 分钟入选卡片。

## 页面

| 页面                                | 数据源             |
| --------------------------------- | --------------- |
| `indexA.html`（同时部署为 `index.html`） | `csvA.csv`      |
| `indexA15.html`                   | `15分钟_csvA.csv` |
| `indexB.html`                     | `csvB.csv`      |
| `indexB15.html`                   | `15分钟_csvB.csv` |
| `indexC.html`                     | `csvC.csv`      |
| `indexC15.html`                   | `15分钟_csvC.csv` |

页面统一具备 CSS 变量、响应式、粘性表头、涨红跌绿、即时搜索、分页（每页 100 条）和按设备跳转东方财富。

## 选股条件

- **A**：涨幅 2.5–5%、量比 >1.2、换手 5–10%、总市值 50–20000 亿、日线 MACD>0 且动能转强、15 分钟 MACD>0 且动能转强、现价高于开盘价；排除 ST/退市/科创/创业/北交。
- **B**：涨幅 2–5%、量比 >1.2、换手 3–12%、振幅 <8%、流通市值 50–20000 亿、主力净流入 >0、扣非净利润 >0、股价高于 MA5、近 3 日无涨停（不含当日）、资产负债率 <70%、日线与 15 分钟 MACD 均为折中版、现价高于开盘价；排除同上。
- **C**：筹码获利 20–99%、涨幅 2.5–5%、量比 >1.2、换手 5–10%、总市值 50–2000 亿、日线 MACD>0、15 分钟 MACD>0 且动能转强；排除同上。

MACD 折中版口径：`DIF>0` 且 `MACD 柱>0`；「且动能转强」额外要求本根柱 > 上一根柱。15 分钟指标来自 15 分钟 K 线，`MACD(12,26,9)`。

详情中额外显示 `MACD柱`、`上一根MACD柱`、`15分钟MACD柱`、`15分钟上一根MACD柱`，以及 `MACD口径` 标记（A：日线/15分钟均为折中版+动能转强；B：日线/15分钟均为折中版；C：日线折中版、15分钟折中版+动能转强），便于核对筛选原因。

## 目录

```text
config/      常量、字段、条件时刻
core/        akshare 兼容层、指标、筛选、CSV、渲染、飞书
data/        6 份 CSV（3 主表 + 3 个 18 刻长表）
web/         6 个静态页面
scripts/     扫描、补推、重建页面
.github/     workflow_dispatch 工作流
```

## GitHub Secrets

- `FEISHU_WEBHOOK`：飞书自定义机器人 webhook
- `FEISHU_SECRET`：飞书签名密钥
- `GITHUB_TOKEN`：由 GitHub Actions 自动提供，用于 push 和触发 Pages

旧项目中的 `EM_API_KEY` / MCP 相关 secret 不再使用，可以删除。

## cron-job.org 配置（唯一外部定时源）

时区必须选择 **Asia/Shanghai**。GitHub 原生 `schedule` 已全部停用；`web/`、`data/` 或 Pages 工作流推送到 `main` 时会自动重新部署站点。

两个任务都向 GitHub REST API 发 POST：

```text
POST https://api.github.com/repos/1248128477/monitor/actions/workflows/<workflow>/dispatches
Headers:
  Authorization: Bearer <PAT>
  Accept: application/vnd.github+json
  X-GitHub-Api-Version: 2022-11-28
  Content-Type: application/json
Body:
  {"ref":"main"}
```

| 任务      | workflow      | cron 表达式                  | 说明                     |
| ------- | ------------- | ------------------------- | ---------------------- |
| 5 分钟扫描  | `monitor.yml` | `*/5 9-15 * * 1-5`        | 脚本用 50 刻白名单守卫，非交易刻立即退出 |
| 15 分钟推送 | `feishu.yml`  | `2,17,32,47 9-15 * * 1-5` | 刻后 2 分钟，脚本用 18 刻守卫     |

`PAT` 需要仓库 Actions 写权限。推送顺序为：**当日新增卡片**（抓取后即时）→ **15 分钟卡片**（刻后 2 分钟）。两者都是 A/B/C 合并、一行一个、空分组不写；无内容都不推。

## 本地验证

```bash
python -m pip install -r requirements.txt
DRY_RUN=1 SCAN_NOW="2026-12-07 15:00" FORCE=1 python scripts/run_scan.py
python scripts/build_pages.py
```

`DRY_RUN=1` 只写本地 CSV/页面，不 push、不触发部署、不推飞书。

