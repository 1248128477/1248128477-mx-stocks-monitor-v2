# monitor

基于 akshare 的免费行情源（可选 eltdx 批量加速），按 2 分钟固定刻扫描 A/B/C 三套选股条件，生成 6 个统一风格的静态页面，并通过飞书推送当日新增和 15 分钟入选卡片。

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
config/      常量、字段、条件时刻（含分钟线回溯天数、推送等待参数）
core/        akshare 兼容层、指标、筛选、CSV、渲染、飞书、按日归档 archiver
data/        6 份 CSV（3 主表 + 3 个 18 刻长表）—— 滚动主表，可随时清空重建
archive/     按日归档快照（archive/YYYY-MM-DD/ 下 6 CSV + _manifest.json）—— 永久留存，清空 data 不影响
backup/      empty_csv/ 空表备份 + snapshots/ 带时间戳快照
web/         6 个静态页面
scripts/     run_scan 单刻扫描 / batch_scan 一键补全天 / send_feishu 补推 /
             backfill 次日回填 / reset_csv 清空归档 / gen_samples / build_pages
.github/     workflow_dispatch 工作流（monitor 扫描 / batch 补全天 / feishu 15分卡 / pages 兜底）
```

## 关键口径与修复说明

- **MACD 口径（对齐东方财富 APP）**：APP 的"MACD值"= **柱 = 2×(DIF−DEA)**，不是 DIF；
  "MACD>0"只看柱>0。三只实测票（兴森科技/若羽臣/东百集团）的 APP 值均与柱精确吻合，
  与 DIF 完全不符。代码里 `MACD`/`15分钟MACD`/`5分钟MACD` 字段均填柱值，`macd_ok` 判定
  也只看柱>0。"动能转强"为 APP 专有判定，本地按柱>0 放行以免误杀。
- **15 分钟 MACD**：A 股单日只有 16 根 15 分钟 K 线，达不到 `MACD(12,26,9)` 所需的
  30 根历史。分钟线主源为 **腾讯 mkline（裸域 `ifzq.gtimg.cn`，一次返回 320 根跨日 K 线）**，
  新浪 `getKLineData` 作兜底，按当前刻 `end` 截断后计算，因此 **每一刻都有真实的
  5/15 分钟 MACD 值**。腾讯字段顺序是 `[时间,开,收,高,低,量]`（与新新浪的"开高低收"不同），
  兼容层已按 `close=idx2` 正确映射并与新浪同刻收盘价逐根交叉验证一致。分钟线缓存 key 含
  结束时刻，避免各刻之间复用同一份陈旧快照。
- **稳定性加固（防段错误）**：分钟线切腾讯后单只更快、且腾讯裸域稳定（web 子域会 301 到
  坏掉的 web3）。并发线程默认由 10 降到 6（`SCAN_WORKERS` 可覆盖，上限 12）；三个 workflow
  注入 `OPENBLAS_NUM_THREADS/OMP_NUM_THREADS/MKL_NUM_THREADS/NUMEXPR_NUM_THREADS=1`，
  避免 numpy BLAS 内部多线程与业务线程池叠加触发 `Segmentation fault（exit 139）`。
  所有直连请求统一走带浏览器 UA 的全局 Session（Keep-Alive 复用连接）。
- **当日新增卡片**：按 (代码+条件+首次入选日期) 去重，只有当天首次入选才推送，同一只票
  不会在后续每个刻被重复推送。
- **15 分钟卡片**：本地 CSV 无目标刻数据时，改为轮询从远端 main 拉取最新 CSV 复核
  （`PUSH_WAIT_ATTEMPTS × PUSH_WAIT_SECONDS`），解决抓取与推送 workflow 各自 checkout
  导致的竞态；复核仍无数据则不推空卡片。
- **行情主源（免费）**：实时快照默认走**新浪全量**（`_spot_sina_full` 并发翻 70 页，实测
  ~2~4 秒拿到 5582 只，字段最全），量比由**腾讯** `qt.gtimg.cn` 批量补齐（~0.1 秒）；全程
  0 积分、无需任何 Key。妙想 API 需显式 `MX_ENABLED=1` 才启用（会扣积分）。若限流降级到
  缺字段快照（缺量比/换手/市值/振幅）时，本刻直接跳过并告警，不把"数据缺失"误判为"今日无信号"。
  注意这与分钟线不同——分钟线主源走腾讯 mkline、兜底新浪，因为 MACD 只需收盘价，不受快照缺
  量比/换手字段影响。
- **eltdx 批量加速（可选，默认关闭）**：每只票的**日线/5分/15分 K 线**原本逐只走腾讯/新浪
  （腾讯 0.4s/只硬节流，全市场要几十分钟）。开启 eltdx 后，三类 K 线改为**一次批量请求拉全候选池**
  （本地实测全市场十几秒），筹码/资金流/财报仍走原逐只源。
  - **开启**：环境变量 `ELTDX_ENABLED=1`（`requirements.txt` 已含 `eltdx==3.3.8`）。未开启或任何失败都自动回退原链路，业务无感。
  - **Windows 电脑本地部署（推荐）**：电脑在国内网络，直接双击 `deploy/windows/probe_eltdx.bat`，打印 `PASS` 后在 `.env` 设 `ELTDX_ENABLED=1` 即可，通常都可用。
  - **⚠️ GitHub Pages + Actions 用户必须先验证**：境外 runner 可能连不上国内通达信服务器。**先手动触发 `probe_eltdx.yml` workflow**，日志打印 `PASS` 再把 `monitor.yml` 里 `ELTDX_ENABLED` 改为 `'1'`；打印连接失败则保持 `'0'`（自动走原逐只源）。
  - 连接超时 `ELTDX_CONNECT_TIMEOUT`（默认 15s）+ 失败熔断：连不上时 15 秒内失败并本次不再重试，不会拖垮 2 分钟扫描节奏。
  - **许可证**：eltdx 走通达信 7709 非公开协议，ELTDX Research-Only License **仅允许个人学习/研究/非商业用途**，禁止商业服务/数据转售/自动交易。个人自用 + 推飞书在允许范围内。
  - 可调参数：`ELTDX_SERVERS` / `ELTDX_CONNS` / `ELTDX_BATCH` / `ELTDX_DAY_COUNT` / `ELTDX_MIN_COUNT`。
- **B / C 条件修复（实测 2026-12-13）**：此前 **B、C 条件恒 0 命中**，根因是接口层两处缺陷——
  1. `fetch_fund_flow` 给东财 `stock_fund_flow_individual_hist_em` 传了 `symbol=`，而该函数形参是
     `stock=` → `TypeError` 被吞 → 「主力净流入」恒为「—」→ B 条件第 6 项永远 False；
  2. 「获利比例」唯一来源东财 `stock_cyq_em` 走 push2 限流 → 恒为「—」→ C 条件永远 False。
  修复后同一时刻实测：**A=8、B=34、C=8**（修复前 A=8、B=0、C=0）。
  - **资金流**：改用同花顺 `stock_fund_flow_individual_ths(symbol='即时')`——**一次请求拿全市场
    5220 只**的流入/流出/净额（8.7 秒），替代逐只东财，且不走 push2（`core/fund_flow_batch.py`）。
  - **筹码获利比例**：东财不可用时，用日线成交量加权成本分布本地估算（`core/chip_estimate.py`），
    中位误差约 5.5%，页面标注为「估算」；东财恢复后仍优先用东财真值。
  - **东财并非全盘弃用**：实测东财 **datacenter-web（财报）正常**，只有 **push2 系**（快照/日线/
    分钟线/筹码/资金流）被限流。push2 系内部 `py_mini_racer` 在并发 enrich 线程中会触发
    `Segmentation fault (exit 139)`，故默认关闭（`EM_PER_STOCK=1` 可开启）。
  - 完整实测数据与表头规范见 **[docs/数据源选型.md](docs/数据源选型.md)**，
    复现命令 `python scripts/bench_sources.py`。
- **板块与热点（2026-12-13）**：按需求把「所属行业」升级为**「所属板块 + 板块热度」**两层——
  - **所属板块**：东财直连快照的 `f100`（新浪快照没有该字段）给出该股所属行业；
    再按行业名匹配同花顺行业资金流（90 个细分行业，0.25 秒），填出该板块今日的
    **涨跌幅 + 资金净额 + 领涨股** → 写在「板块热度」列。
  - **今日热点板块**（首页顶部新增区块）：**题材概念 TOP15**（同花顺概念资金流 387 个概念）
    与 **细分行业 TOP15**（同花顺行业资金流 90 个行业），均按资金净额排序，
    直接回答「今天哪个板块有人炒起来」。
  - 原表头 6 个恒空字段已补齐：涨速（eltdx 1 分钟线批量算 3 分钟变化率）、
    主力净占比（资金净额÷成交额）、龙虎榜 / 大宗交易（按日期区间批量）、
    近3日涨停次数（改用涨停池精确统计，能识别 ST 的 5% 涨停）。
- **东财按通道分治（不是全盘弃用）**：
  - ✅ **保留** datacenter-web 财报（`stock_financial_abstract`，1.0s/只）
  - ✅ **保留并升级** `82.push2` 子域直连（原 `_spot_em_direct`）：一次 4.1 秒拿全市场 5567 只，
    补齐 `涨速(f22)` / `主力净流入(f62)` / `主力净占比(f184)` / `所属行业(f100)` 四个字段；
    直连失败静默跳过，新浪快照仍是主干
  - ❌ **移除** akshare 封装的 push2 系接口（主域限流 + `py_mini_racer` 并发段错误）：
    `stock_zh_a_spot_em` / `hist_em` / `hist_min_em` / `cyq_em` / `fund_flow_individual_hist_em`
- **妙想 API 默认关闭**：环境变量 `MX_ENABLED` 默认 `0`，**不配置 `EM_API_KEY` 也能正常跑，
  0 积分**。主源是新浪免费全量快照 + 腾讯补量比。
- **交易日守卫（防"昨天写成今天"）**：非交易日（周末/节假日）大盘不成交，行情快照停在
  上一交易日收盘价。若此时扫描/补录/收盘，会把昨天的股票盖上今天的时间戳写进 CSV，
  再当成"当日新增"推飞书（2026-12-12 周六补 15:00 就出现过，现价与 12-11 收盘完全相同）。
  现在 `run_scan.py`（含 close_day）与 `batch_scan.py` 入口统一用 `is_trading_day()` 拦截：
  非交易日直接跳过，不写库、不推送。节假日可用 `TRADING_HOLIDAYS` 补充、调休工作日用
  `TRADING_MAKEUP_DAYS` 放行；确需强制跑设 `FORCE=1`（跳过守卫，慎用）。
- **次日回填**：每日 15:00 扫描后自动回填"待跟踪"历史行的次日收盘/最高/策略收益与跟踪
  状态；也可手动 `python scripts/backfill.py`。
- **部署**：`pages.yml` 监听 `data/**`、`web/**` 的 push 自动部署，扫描脚本不再显式 dispatch，
  避免 push + dispatch 双重触发互相取消。
- **依赖**：akshare / pandas 精确锁版本，防止 akshare 接口改名导致线上崩溃。

## GitHub Secrets

- `EM_API_KEY`（**可选，默认不用**）：东方财富妙想选股 API Key，从 `https://ai.eastmoney.com/skills`
  登录后复制。**注意：妙想按调用扣积分，不是免费额度**。默认主源已改为**新浪免费全量快照 +
  腾讯补量比**（并发翻页约 2~4 秒，0 积分），所以不配、留空、甚至删除这个 Secret 都能正常跑且不扣积分。
  只有想临时用妙想候选源时才需同时满足：配好 `EM_API_KEY` **且**在 workflow 的环境变量里加
  `MX_ENABLED: '1'`（默认 `0`=关闭）。两者缺一不可，缺其一就自动走免费源。保留此 Secret 注入
  不影响运行，仅为将来开启妙想留个入口。
- `FEISHU_WEBHOOK`：飞书自定义机器人 webhook
- `FEISHU_SECRET`：飞书签名密钥
- `GITHUB_TOKEN`：由 GitHub Actions 自动提供，用于 push 和触发 Pages

## cron-job.org 配置（唯一外部定时源）

时区必须选择 **Asia/Shanghai**。GitHub 原生 `schedule` 已全部停用，唯一触发源是 cron-job.org 的 POST。注意：**GITHUB_TOKEN 的 push 不会触发其他 workflow**（GitHub 防循环机制），所以页面部署已合并进 `monitor.yml` 的 deploy job，扫描后直接部署，不再依赖 push 触发 `pages.yml`。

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
| **2 分钟扫描** | `monitor.yml` | `*/2 9-15 * * 1-5`        | 每 2 分钟触发；脚本按刻表守卫（默认 122 刻），非交易刻立即退出 |
| 15 分钟推送 | `feishu.yml`  | `2,17,32,47 9-15 * * 1-5` | 刻后 2 分钟，脚本用 18 刻守卫     |
| 收盘收尾    | `close.yml`   | `30 7 * * 1-5`（UTC=北京15:30） | 保险丝：补 15:00 最终时点 + 次日回填，独立 group |

> **抓取频率（2026-12-10 定版 2 分钟）**：默认从 5 分钟一刻加密，最终定在 **2 分钟一刻**
> （122 刻/日）——比 1 分钟稳定（间隔 120s、缓存 TTL 110s，单轮实测 3~5 秒抓数，
> 余量充足不易堆积失败），比 5 分钟更贴近手机实时刷新。cron-job.org 的扫描任务分钟字段填 `*/2`。
> 想改成别的间隔：在 `monitor.yml` / `batch.yml` 的环境变量改 `TICK_MINUTES`（1~30 任意），
> 并把 cron 分钟字段改为 `*/N`（如 `TICK_MINUTES: '5'` 配 `*/5`）。
> 缓存 TTL 与页面刷新会自动跟随该间隔，不会出现"每刻价格不变"的假加密。
> `concurrency.cancel-in-progress=false` 会让偶发慢轮排队而不取消，属正常保护。

`PAT` 需要仓库 Actions 写权限。推送顺序为：**当日新增卡片**（抓取后即时）→ **15 分钟卡片**（刻后 2 分钟）。两者都是 A/B/C 合并、一行一个、空分组不写；无内容都不推。卡片正文的分组标题带时刻（`A 09:35` / `B 09:35` / `C 09:35`，15 分钟卡片用整刻如 `09:30`）；5 分钟卡片行是「名称~涨幅」，15 分钟卡片行是「名称 ~ 代码 ~ 涨幅」，15 分钟卡片无标题。

**CSV 相关功能位置**：读写/合并/派生都在 `core/data_store.py`（`read_csv`/`write_csv`/`merge_rows` 累积入选时点/`derive_15min` 生成 18 刻表）；字段清单在 `config/settings.py`（`MAIN_FIELDS`/`DERIVED_FIELDS`）；写库入口是 `scripts/run_scan.py` 的 `scan_tick()`，批量补录是 `scripts/batch_scan.py`，次日回填是 `scripts/backfill.py`；页面从 CSV 渲染在 `core/renderer.py` 的 `render_all()`（手动可用 `python scripts/build_pages.py` 重建）。四个部署 workflow 的 Prepare site 都会先 `build_pages.py` 从 CSV 重建页面，确保页面与 CSV 一致——若补数据后页面没更新，多半是 Pages 部署延迟或浏览器缓存，可手动触发 `pages.yml` 重建部署并强刷。

**收盘收尾保险丝**：15:00 是当天最关键一刻（写最终收盘快照 + 触发次日回填），此前若单轮超时，下一刻的触发会把它 cancel 掉导致当天收盘数据缺失。现在两层保护：① `monitor.yml` 的 `concurrency.cancel-in-progress` 改为 `false`，15:00 轮一旦开始绝不被取消（配 `timeout-minutes: 10` 防卡死占位）；② 新增 `close.yml` 在 15:30 用独立 group 再补一次收尾（缺 15:00 时点则补扫、次日回填幂等），即使 15:00 那轮意外挂了也能补上。`close.yml` 同时支持 GitHub 原生 `schedule` 和 cron-job.org `workflow_dispatch`（可传 `close_date` 补指定日期）。

## 按日归档（历史永久留存）

每次扫描写完 CSV 后，自动把当天结果固化到 `archive/YYYY-MM-DD/`，含 6 个 CSV（csvA/B/C + 15分钟_csvA/B/C）和一个 `_manifest.json`（归档时刻、各文件行数）。同一天多刻扫描覆盖写同一目录，收盘后即为当天完整快照；跨天自动新建目录。

- **与 `data/` 完全分离**：清空 `data/*.csv` 不影响归档，历史永久可查，适合长期回测。
- 归档 CSV 会随站点一起部署到 Pages 的 `archive/` 路径，可在网页下载。
- `archive/README.md` 是归档索引，每次扫描自动更新。

## 一键补全天（batch.yml）

错过盘中若干刻后，手动触发「一键补全天数据」workflow，在一个 run 内串行扫描全天所有刻（默认约 120 刻），重建当天主表 + 18 刻派生表 + 归档，最后统一提交、部署、推送一次汇总卡片。输入参数：

| 输入 | 说明 |
| --- | --- |
| `batch_date` | 补哪天（`2026-12-08`），留空=今天 |
| `batch_start` / `batch_end` | 时刻范围，留空=全天 09:30–15:00（可只补某段，如 `10:00`–`11:30`） |
| `batch_no_push` | 勾选则只补数据、不发飞书汇总卡片 |

- 脚本：`scripts/batch_scan.py`；复用 `run_scan.scan_tick()` 与 `finish()`，逻辑与单刻扫描一致。
- 补全天每刻走**新浪免费全量快照 + 腾讯补量比**（0 积分、无 API 配额顾虑），逐只票 enrich
  有缓存；默认不调用妙想，因此补全天不扣积分。建议非高峰手动运行以减轻行情源压力。
- 分钟线用跨多日历史 + 截止该刻计算，批量补的是"该刻时点"；盘中真实 MACD 仍以对应刻实时扫描最准。

## 清空与回滚

`scripts/reset_csv.py` 一键清空 `data/`（默认先存带时间戳快照到 `backup/snapshots/`），支持 `--restore <目录>` 回滚。`backup/empty_csv/` 是 6 份仅表头的空表，可直接覆盖。详见「修复说明.md」。

## 本地验证

```bash
python -m pip install -r requirements.txt
DRY_RUN=1 SCAN_NOW="2026-12-07 15:00" FORCE=1 python scripts/run_scan.py
python scripts/backfill.py            # 手动回填次日表现
python scripts/gen_samples.py         # 重新生成自洽样例数据（离线演示用）
python scripts/build_pages.py
```

`DRY_RUN=1` 只写本地 CSV/页面，不 push、不触发部署、不推飞书。

## Windows 电脑本地部署（推荐方案）

一台普通 Windows 电脑即可，无需服务器 / Docker / NAS / GitHub Actions。
完整步骤见 **[deploy/windows/README.md](deploy/windows/README.md)**，脚本都在 `deploy/windows/`。

快速开始：

```bat
install.bat        :: 1) 建 venv(Python 3.12) + 装依赖 + 生成 .env
:: 编辑 .env，填 FEISHU_WEBHOOK / FEISHU_SECRET
test_scan.bat      :: 2) DRY_RUN 跑一轮，验证抓数/写 CSV/生成页面
start_web.bat      :: 3) 本地浏览器打开 http://127.0.0.1:8080 看页面
:: 右键 setup_task.bat → 以管理员身份运行，注册每 2 分钟定时任务
probe_eltdx.bat    :: 可选：探测 eltdx，PASS 后在 .env 设 ELTDX_ENABLED=1 开启加速
```

要点：

- `LOCAL_MODE=1`（代码已真正支持）时：照常抓数、写 CSV、归档、渲染页面、推飞书，
  但**不 git push、不依赖 GitHub Pages**，页面由本机静态服务器提供。
- 抓取节奏默认 2 分钟一刻（`TICK_MINUTES=2`，约 122 刻/日）。
- 定时任务内置刻点白名单 + 单实例锁，非交易刻秒退、不重叠写库；日志在 `logs/`。
- 卸载定时任务：右键 `remove_task.bat` → 以管理员身份运行。

> 云端（GitHub Actions + cron-job.org）与本地电脑是两套独立部署，互不干扰；
> 云端可保留作备份，也可停掉。
