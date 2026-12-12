# monitor — Windows 电脑本地部署（推荐方案）

一台普通 Windows 电脑即可，无需服务器 / Docker / 飞牛 NAS / GitHub Actions。
数据抓到本地 CSV、页面在本地浏览器看、飞书照常推送；不依赖 git push 和 GitHub Pages。

## 目录结构

```text
deploy/windows/
  install.bat        一键安装（建 venv + 装依赖 + 生成 .env）
  test_scan.bat      手动跑一轮验证（DRY_RUN，不推飞书）
  test_feishu.bat    发一张测试卡片，验证飞书通道是否配置正确
  probe_eltdx.bat    探测 eltdx 批量源是否可用（可选加速）
  run_scan.bat       供计划任务调用的单刻扫描（带单实例锁）
  run_push.bat       供计划任务调用的 15 分钟飞书卡片
  run_close.bat      供计划任务调用的收盘收尾
  setup_task.bat     以管理员身份注册 3 个 Windows 计划任务
  check_task.bat     一键查看 3 个任务是否注册成功、下次运行时间
  remove_task.bat    卸载上述计划任务
```

## 第 1 步：安装

双击 `install.bat`。它会自动：

1. 用 `py -3.12` 建 `.venv`（与 GitHub Actions 同版本，依赖最稳；没有 3.12 时回退默认版本）；
2. 升级 pip;
3. 按 `requirements.txt` 精确安装 akshare / pandas / eltdx；
4. 建 `logs/`、`cache/`、`data/`、`web/`，并从 `.env.example` 复制出 `.env`。

> 前置：电脑已装 Python（勾了 `py` launcher）。没有的话先到 python.org 装 3.12，安装时勾选 “Add Python to PATH”。

## 第 2 步：填飞书密钥

用记事本打开项目根目录的 `.env`，填：

```env
LOCAL_MODE=1
FEISHU_WEBHOOK=你的飞书webhook
FEISHU_SECRET=你的飞书签名密钥
```

其它都有安全默认值，可不填。`LOCAL_MODE=1` 表示不 git push、不推 Pages，页面由本机提供。

## 第 3 步：手动验证

双击 `test_scan.bat`，它跑一轮 `DRY_RUN=1` 扫描：抓数、筛选、写本地 CSV、渲染页面，
但不推飞书、不 git push。看窗口或 `logs/scan.log` 是否出现 `[scan] new hits=...`、`dry run, skip ...` 即正常。

想验证加速源：双击 `probe_eltdx.bat`。打印 `PASS` 后在 `.env` 加 `ELTDX_ENABLED=1` 即可提速
（国内网络通常可用；连不上会自动回退原链路，不影响使用）。

## 第 4 步：看页面

双击 `start_web.bat`，浏览器打开 `http://127.0.0.1:8080` 即可看到 A/B/C 六个页面。
若 8080 被占用，可直接双击 `start_web_8081.bat` 用 8081 端口。关掉窗口即停止服务。

## 第 5 步：设置开机/定时自动运行

右键 `setup_task.bat` → **以管理员身份运行**，注册 3 个 Windows 计划任务：

| 任务名 | 频率 | 作用 |
| --- | --- | --- |
| `monitor_scan_2min` | 交易日每 2 分钟（09:00–15:05） | 扫描 + 写 CSV + 渲染 + 推当日新增卡片 |
| `monitor_feishu_15min` | 交易日每 15 分钟（09:02 起） | 推 15 分钟入选卡片 |
| `monitor_close` | 交易日 15:30 | 收盘收尾（补 15:00 时点 + 次日回填） |

> **注意**：Windows 的 `schtasks` 不允许「每 N 分钟」计划再指定星期几（`/D` 与 `/SC MINUTE` 冲突），
> 所以扫描/推送任务按每天 09:00–15:05、09:02–15:47 的时段每 N 分钟触发，**周末和非交易刻由脚本内部守卫秒退**，
> 不会写数据也不会推卡片。只有 15:30 的收盘任务是真正按工作日注册。

注册后双击 `check_task.bat` 验证：应列出 3 个任务及其「Next Run Time / Repeat: Every」；
若显示 `NOT REGISTERED` 说明没注册成功，重新右键 `setup_task.bat` → 以管理员身份运行。

脚本内置刻点白名单（2 分钟一刻，约 122 刻）和 18 刻守卫，非交易刻会立即退出。
单实例锁防止上一轮未结束时重复写入。日志在 `logs/scan.log`、`logs/push.log`、`logs/close.log`。

不想要定时任务时，右键 `remove_task.bat` → 以管理员身份运行即可卸载。

## 常见问题

- **`py` 不识别**：装 Python 时勾选了 Add to PATH / py launcher；或直接用 python.org 的 3.12 安装包重装。
- **计划任务没跑**：确认用管理员注册；在「任务计划程序」里查 `monitor_*` 任务的上次运行结果。
- **飞书没卡片**：先双击 `test_feishu.bat` 发一张测试卡片——收到即说明 webhook 配置正确、
  通道没问题（用「自定义关键词」建的机器人无需填 `FEISHU_SECRET`，留空即可）；
  若测试卡都收不到，检查 `.env` 的 `FEISHU_WEBHOOK` 是否正确。
  测试卡正常但仍无业务卡片，是因为当日新增/15分钟规则「有命中才推」，无命中不推属正常。
- **eltdx 连不上**：保持 `ELTDX_ENABLED=0`，自动走新浪/腾讯免费源，只是慢一些，不影响正确性。
- **页面打不开**：先跑过 `test_scan.bat` 或定时任务生成 `web/*.html`，再开 `start_web.bat`。

## 与 GitHub 方案的关系

本机与 GitHub 仓库是两套独立部署，互不干扰：本机用 `LOCAL_MODE=1` 完全本地运行；
GitHub Actions + cron-job.org 那套可保留作云端备份，也可停掉。代码改动后可手动同步到仓库。
