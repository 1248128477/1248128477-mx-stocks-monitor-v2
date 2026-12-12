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
  - **⚠️ GitHub Pages + Actions 用户必须先验证**：本项目跑在境外 runner 上，可能连不上国内通达信服务器。**先手动触发 `probe_eltdx.yml` workflow**，日志打印 `PASS` 再把 `monitor.yml` 里 `ELTDX_ENABLED` 改为 `'1'`；打印连接失败则说明此环境不可用，保持 `'0'`（自动走原逐只源）。
  - 连接超时 `ELTDX_CONNECT_TIMEOUT`（默认 15s）+ 失败熔断：连不上时 15 秒内失败并本次不再重试，不会拖垮 2 分钟扫描节奏。
  - **许可证**：eltdx 走通达信 7709 非公开协议，ELTDX Research-Only License **仅允许个人学习/研究/非商业用途**，禁止商业服务/数据转售/自动交易。个人自用 + 推飞书在允许范围内。
  - 可调参数：`ELTDX_SERVERS` / `ELTDX_CONNS` / `ELTDX_BATCH` / `ELTDX_DAY_COUNT` / `ELTDX_MIN_COUNT`。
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

## 飞牛 NAS 本地部署（小白版）

### 先准备什么

1. 飞牛系统已装好。
2. 在飞牛「应用中心」安装 **Docker**。
3. 准备好飞书机器人的 `webhook` 和 `secret`。
4. 下载我打包好的 `monitor-fnos.zip`。

### 第 1 步：上传项目

在飞牛「文件管理」里新建文件夹：

```text
/vol1/1000/monitor
```

如果你的存储池路径不同，就放到你自己的存储池下，记住这个路径。

把 `monitor-fnos.zip` 上传到这个文件夹，然后**解压到当前文件夹**。解压后，你应该能看到：

```text
docker-compose.yml
Dockerfile
.env.example
scripts/
web/
data/
```

### 第 2 步：填飞书密钥

在文件管理里把 `.env.example` 复制一份，重命名为：

```text
.env
```

用文本编辑器打开 `.env`，填入：

```env
LOCAL_MODE=1
FEISHU_WEBHOOK=你的飞书webhook
FEISHU_SECRET=你的飞书签名密钥
```

保存。不要填到 `.env.example` 里。

其余变量都有安全默认值，可不填：

- 时区/编码（`TZ=Asia/Shanghai`、`PYTHONIOENCODING=utf-8`）、BLAS 单线程防段错误变量已在
  `docker-compose.yml` 中兜底写死，旧版 `.env` 缺项也不会触发段错误。
- 抓取节奏默认 **2 分钟一刻**（`TICK_MINUTES=2`，约 122 刻/日），无需填写；要改间隔见第 5 步。
- eltdx 批量加速默认关闭（`ELTDX_ENABLED=0`），本地部署想开启见下方「本地开启 eltdx 加速」。

### 第 3 步：开启 SSH 并启动网页

飞牛「设置 → 终端/SSH」开启 SSH。

在 Windows 上打开 PowerShell，输入：

```bash
ssh admin@你的飞牛IP
```

输入飞牛密码登录后，执行：

```bash
cd /vol1/1000/monitor
docker compose up -d web
```

然后浏览器打开：

```text
http://你的飞牛IP:8080
```

能打开页面就说明网页服务好了。

### 第 4 步：手动测试一次

继续在 SSH 里执行：

```bash
cd /vol1/1000/monitor
docker compose run --rm -e DRY_RUN=1 -e FORCE=1 -e SCAN_NOW="2026-12-07 15:00" scanner python scripts/run_scan.py
```

这条只是测试，不推飞书。确认日志没报错后，再测试推送：

```bash
docker compose run --rm -e PUSH_NOW="2026-12-07 15:32" scanner python scripts/send_feishu.py
```

### 第 5 步：设置定时

在飞牛「设置 → 计划任务」里新建两个任务。

**任务 1：2 分钟扫描**

 cron：

```text
*/2 9-15 * * 1-5
```

命令：

```bash
cd /vol1/1000/monitor && docker compose run --rm scanner python scripts/run_scan.py >> logs/scan.log 2>&1
```

**任务 2：15 分钟推送**

 cron：

```text
2,17,32,47 9-15 * * 1-5
```

命令：

```bash
cd /vol1/1000/monitor && docker compose run --rm scanner python scripts/send_feishu.py >> logs/push.log 2>&1
```

时区选 `Asia/Shanghai`。脚本内部已有刻点白名单（默认 2 分钟一刻，共约 120 刻）和 18 刻守卫，所以不会误跑。

### 第 6 步：外网访问

局域网用：

```text
http://飞牛IP:8080
```

外网用飞牛自带的远程访问 / DDNS / 反向代理，并建议套 HTTPS。

### 本地开启 eltdx 加速（可选，推荐飞牛 NAS 用）

eltdx 把每只票逐只抓的**日线/5分/15分 K 线**改成一次批量请求拉全候选池，全市场十几秒完成
（原逐只源受腾讯 0.4s/只硬节流，要几十分钟）。**本地/飞牛 NAS 在国内网络，正是 eltdx 最适合的场景**——
GitHub Actions 的境外 runner 反而常连不上国内通达信服务器。

操作步骤：

1. 先验证连通性（在 SSH 里执行）：

   ```bash
   cd /vol1/1000/monitor
   docker compose run --rm scanner python scripts/probe_eltdx.py
   ```

   打印 `PASS` 才能开；打印 `FAIL ... 连接失败` 就保持关闭，自动走原逐只源，不影响使用。

2. 验证通过后，编辑 `.env`，加一行（默认已关闭）：

   ```env
   ELTDX_ENABLED=1
   ```

3. 下次扫描自动生效。筹码/资金流/财报仍走原逐只源，任何失败都会自动回退，业务无感。

> 许可证提醒：eltdx 走通达信 7709 非公开协议，ELTDX Research-Only 仅限个人学习/研究/非商业用途，
> 禁止商业服务/数据转售/自动交易。个人自用 + 推飞书在允许范围内。
> 默认参数（`ELTDX_SERVERS/CONNS/BATCH/...`）已内置，一般无需在 `.env` 里填；需要调参见 `.env.example`。

### 本地模式和 GitHub 的区别

`LOCAL_MODE=1` 时：

- 不再 `git push`
- 不再触发 GitHub Pages
- 仍然推飞书
- 页面由飞牛上的 Nginx 提供

GitHub 仓库仍可作为代码备份；cron-job.org 和 GitHub Actions 可以停掉。

