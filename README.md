妙想选股 · 盘中累计观察池
用东方财富「妙想」选股，在交易时段的 18 个固定时刻把符合条件的 A 股累计进同一个观察池，按代码去重；同一只股票多次命中会累计「入选次数」并记录每次命中的时刻。行情由腾讯公开接口补全，结果生成 4 个页面 + 6 份 CSV，每刻命中同步推送飞书。
在线看板：https://1248128477.github.io/1248128477-mx-stocks-monitor-v2/
一、四个页面（同一份主表的四种视角）
页面	定位	内容
观察池_累计.html	首页 / 数据总表	全字段，完整日期时间戳，按日期分组
盘中对比记录.html	入选池全景	基础 + 本刻行情 + 价格对比 + 次日表现 + 题材估值
15分钟入选.html	固定 18 刻快照	按「日期 → 固定刻」分组，每刻列出该刻命中的股票；飞书推送与本页面同源同口径
次日追踪.html	T+1 成绩单	次日开/午/收/高/低表现与策略收益
四个页面共用一套样式：统一命名（现价(元)/当日涨幅(%)/次日收盘(%)…）、涨红跌绿、粘性表头、搜索（代码/名称/板块/日期）、分页、按设备跳转东方财富（手机走 wap.eastmoney.com，PC 走 quote.eastmoney.com）。有日期分组的页面行内时间只写 HH:MM，首页与 CSV 保留完整时间戳。
固定的 18 个时刻：09:30 / 09:45 / 10:00 / 10:15 / 10:30 / 10:45 / 11:00 / 11:15 / 11:30 / 13:00 / 13:15 / 13:30 / 13:45 / 14:00 / 14:15 / 14:30 / 14:45 / 15:00。screener_monitor.py、notify_feishu.py、15分钟页面三处共用这份口径（FIXED_SLOTS）。
二、当前筛选条件（A 股）
- 剔除：北交所 / 科创板(688) / 创业板(300) / ST 股 / 退市股
- 剔除风险事件：新规戴帽风险、近三个月减持计划、未来三个月解禁、近三个月监管函或监管工作函
- 量价与技术面：涨跌幅 3%–5%、量比 > 1.5、换手率 5%–10%、总市值 50–200 亿、近 20 日有涨停
- 基本面：剔除最新报告期净利润为负的股票、剔除资产负债率超过 70% 的股票
除妙想 QUERY 里的条件外，脚本还会对候选做基本面二次硬校验（东财 F10 财务接口）：TTM 归母净利润 < 0 或资产负债率 > 70% 直接拦截，不依赖 AI 接口对 prompt 的执行自觉。
改条件：编辑 screener_monitor.py 顶部的 QUERY 一处即可。
三、数据来源与补全
- 选股（选谁）：东方财富「妙想」MCP 接口
- 行情补全（现价/今开/振幅/成交额/PE/PB/流通市值/涨速）：腾讯行情批量接口 qt.gtimg.cn
- 所属行业：东财 F10（RPT_F10_BASIC_ORGINFO 的 EM2016 字段）
- 日线 MACD：腾讯日 K 线自算 EMA12/26/DEA9 → MACD 柱
- T+1 次日表现：腾讯行情（qt.gtimg.cn 实时 + web.ifzq.gtimg.cn 分时）
主力净流入/净占比、15 分钟 MACD、概念题材暂无稳定公开源，页面显示 —，不用假数据填充。
全部 best-effort：任一补全失败都不阻断选股与写盘。
接口风控与请求频率（重要）
非官方网页接口（东财 F10 datacenter、腾讯行情）无 SLA，请求过快可能被限流/封 IP。本项目按社区安全实践做了加固：
- 串行 + 随机抖动：所有补全请求单线程串行，每次请求前随机等待 0.6~1.4 秒，不打突发连击。
- 完整请求头 + 会话复用：带正常 User-Agent 与 Referer（data.eastmoney.com / gu.qq.com），用全局 httpx.Client 复用 Keep-Alive 连接。
- 三级缓存降频（mx_stocks_screener/_meta_cache.json，随仓库提交，跨 GitHub Actions 冷启动复用）：
字段	失效周期	稳态请求量
所属行业	90 天（分类极少变动）	首拉后基本为 0
基本面（TTM净利/负债率）	按财报披露窗口，一年 3 次（5/1、9/1、11/1）	一年 3 次/股
日线 MACD	每个交易日 1 次	每日 1 次/股
涨速	不缓存（实时值），批量拉取	每刻 1 次批量请求
实测请求量：每刻候选 34 只 → 东财约 68 次、每天约 110~150 次，远低于封禁阈值（2000 次/日）。缓存命中后东财请求降为 0。若缓存文件需重建，删除 _meta_cache.json 即可（脚本会按需重新拉取，best-effort）。
历史数据补字段：python screener_monitor.py --backfill（给观察池所有行补涨速/行业/MACD 并重新生成页面，涨速已优化为一次批量请求）。
四、数据文件（mx_stocks_screener/）
文件	作用
观察池_累计.csv	主表（唯一真相源），43 列
盘中命中明细_流水.csv	命中流水
15分钟入选_流水.csv	固定刻快照流水
盘中对比记录_累计.csv	对比记录
次日追踪.csv	T+1 结果
数据统计_每日汇总.csv	每日统计
主表关键字段：
字段	含义
代码 / 名称 / 上市板块	基本信息
首次入选日期 / 首次入选时间	第一次被扫到的时刻
入选价(元) / 入选时涨跌幅(%)	首次入选时冻结的快照（策略口径买入基准），腾讯实时价锁定，不可达才回退妙想价
入选次数 / 入选扫描时间点	累计命中次数；所有命中时刻用 ; 分隔，且只落在 18 个固定刻
涨速(%) / 所属行业 / MACD	补齐的真实字段（腾讯行情 / 东财 F10 / 腾讯日 K 自算）
现价(元) / 基准价(元) / 高于基准(%)	行情补全；基准 = 当日开盘，高于基准 = (现价−开盘)/开盘
T+1 跟踪字段（次日表现，自动记录）
对每只股票，在其首次入选日的下一个交易日（T+1）收盘后，自动抓取当天开/高/低/收与 11:30 午间价，以昨收为基准换算涨跌幅，并给出形态分类。专门解决"上午涨、下午跌"只看收盘会漏掉日内路径的问题。
字段	含义
次日_跟踪状态	待跟踪 / 已跟踪 / 已补抓 / 已过期
次日_开盘涨跌幅 / 午间涨跌幅 / 收盘涨跌幅	相对昨收
次日_最高涨跌幅 / 最低涨跌幅	当日最高/最低相对昨收
次日_形态	冲高回落 / 上午涨下午跌 / 高开高走 / 低开高走 等
策略收益_次日收盘(%)	以「入选价」为买入基准的真实盈亏：(次日收盘 − 入选价) / 入选价
策略最高(%) / 策略最低(%)	用次日最高/最低价算，代表盘中卖出的最佳/最差情形
健壮性：收盘后独立兜底抓取、错过窗口可回溯最近 ~5 个交易日补抓、取数失败会打印 ::error:: 并置退出码 1、探针 workflow 验证连通性。
五、定时机制（cron-job.org 单源）
两个 workflow 的 GitHub 原生 schedule 都已停用——GitHub 定时在高峰会延迟甚至丢弃排队任务，不可靠。改由 cron-job.org 每 15 分钟准点 POST workflow_dispatch 触发，是唯一触发源（避免双推）。
workflow	触发时刻	职责
.github/workflows/monitor.yml	18 个固定刻整点	只抓取写盘 + 派生 CSV + 渲染页面，不推送飞书
.github/workflows/feishu.yml	18 个固定刻后 2 分钟	读 CSV，取该刻命中，推飞书两张卡片
.github/workflows/pages.yml	HTML/CSV push 时 + 5 分钟兜底	部署 GitHub Pages（观察池_累计.html → index.html）
飞书推送晚 2 分钟，是为了让抓取先写完 CSV，避免推空。
cron-job.org 配置
需先生成 GitHub Fine-grained Token（只给本仓库 Actions 读写权限，只显示一次）。两个任务都用：
- Method POST，Timezone Asia/Shanghai，Body {"ref":"main"}
- Headers：
  Accept: application/vnd.github+json
Authorization: Bearer github_pat_你的token
X-GitHub-Api-Version: 2022-11-28
Content-Type: application/json
monitor 任务：URL .../actions/workflows/monitor.yml/dispatches，Cron（北京时间）：
30,45 9 * * 1-5
0,15,30,45 10 * * 1-5
0,15,30 11 * * 1-5
0,15,30,45 13 * * 1-5
0,15,30,45 14 * * 1-5
0 15 * * 1-5
feishu 任务：URL .../actions/workflows/feishu.yml/dispatches，Cron：
32,47 9 * * 1-5
2,17,32,47 10 * * 1-5
2,17,32 11 * * 1-5
2,17,32,47 13 * * 1-5
2,17,32,47 14 * * 1-5
2 15 * * 1-5
URL 前缀：https://api.github.com/repos/1248128477/1248128477-mx-stocks-monitor-v2/actions/workflows/
若界面只支持单条 cron，可用合并版：monitor */15 9-11,13-15 * * 1-5、feishu 2,17,32,47 9-11,13-15 * * 1-5（多出的午休刻脚本会跳过 / 命中为空不推，无害）。
飞书卡片
每刻推两张，内容均为 名称 ~ 代码 ~ 涨幅 一行一个：
- 📊 本次命中汇总：该固定刻命中的股票（与 15分钟页面该刻分组完全一致）
- 🆕 当日新增：其中首次入选日=当天、首次入选时刻=该刻的股票
手动补推：Actions 页 Run feishu.yml，now 填如 2026-12-05 10:30。
六、仓库 Secrets
Secret	用途
EM_API_KEY	妙想选股 API（monitor 用）
FEISHU_WEBHOOK	飞书机器人 webhook（feishu 用）
FEISHU_SECRET	飞书签名密钥（feishu 用）
GITHUB_TOKEN	GitHub 自动提供，不用手动加
七、本地手动运行（可选，备用）
前置：Python 3.10+，pip install -r requirements.txt。
# 守交易时段直接跑（只落 18 个固定刻）
python screener_monitor.py

# 忽略时段守卫（测试用）
python screener_monitor.py --force

# 给历史数据补涨速/行业/MACD 并重生成页面
python screener_monitor.py --backfill

# 手动补推某个固定刻的飞书卡片
FEISHU_NOW="2026-12-05 10:30" python notify_feishu.py
脚本内置 git 自动同步：运行前 pull、运行后 commit + push，手动跑也不会和云端冲突。EM_API_KEY 仅存本机 ~/.mx-skills/em_api_key，不进仓库。
