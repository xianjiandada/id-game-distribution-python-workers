# 本机 Windows 生产 Worker

## 部署拓扑

这台 Windows 电脑承接生产素材抓取和公开指标采样。生产进程在独立目录运行，由 WinSW 注册为 Windows 服务。IDEA、开发终端和 Docker Desktop 退出后，服务仍可工作。关机、休眠或断网会导致生产调度无法接入，保持电脑联网且不休眠。

```text
美国 Quartz 定时派发 / Manager 后台手动派发
    ↓ HTTPS，生产出口 47.251.95.250
api-worker-pc.mar2game.com
    ↓ Cloudflare WAF → Tunnel mar2game-worker-pc
本机 Mar2GameTunnel (cloudflared 主动建立出站隧道)
    ↓ HTTP 127.0.0.1:13372
本机 Mar2GameWorker (Python / Uvicorn 单进程)
    ├─ 本机网络访问公开数据源，SQLite 保存任务与待回调结果
    └─ HTTPS → api-manager.mar2game.com/admin/creative/runs/{runID}/callback
                       ↓
                  Manager → MySQL
```

- 入口策略仅放行指定的美国生产出口。无需在家用路由器开放端口。其他网络访问生产域名可能返回 403。本机自测直接访问回环地址。更换生产出口时同步核对 Cloudflare 规则。
- Java 从 `ug_game_config` 的 `appId=20046`、`adminConfig.creativeWorkerBaseUrl` 读取地址。使用本机时填 `https://api-worker-pc.mar2game.com`。美国 Worker 地址为 `https://api-worker.mar2game.com`，需要手动切换并核对缓存，不会自动切换。切换前检查旧实例的待回调任务。
- Quartz 先查 `GET /workers` 判断 Google 队列及冷却状态；素材提交用 `POST /jobs`，指标提交用 `POST /public-metrics/jobs`。Worker 异步执行，指标每 100 条及最后一个不足 100 条的批次向 Manager 回调。回调直接走本机出站 HTTPS，收到 ACCEPTED 或 DUPLICATE 才确认。
- 本机 Worker 也会使用本机网络抓取。Cloudflare Tunnel 只转发进入 Worker 的请求，Worker 不直接连接生产 MySQL。

## 运行目录和隔离

| 项目 | 开发 | 本机生产 |
| --- | --- | --- |
| 工作目录 | `D:\IDEAWorkSpace\learn\id-game-distribution-python-workers` | `D:\Mar2Game\worker-production\windows` |
| 启动方式 | 开发虚拟环境运行 `python -m app` | WinSW 服务 `Mar2GameWorker` |
| 监听 | `127.0.0.1:13371` | `127.0.0.1:13372` |
| 配置 | 仓库 `.env` | 生产目录 `production.env` |
| 默认回调 | `http://127.0.0.1:13367/admin/creative/runs` | `https://api-manager.mar2game.com/admin/creative/runs` |
| SQLite | 仓库下 `data/worker.db` | 生产目录下 `data/worker.db` |

两个服务均以 LocalService 身份自动启动。Worker 实际启动命令为 `venv\Scripts\python.exe -B -u -m app --env-file production.env`。隧道独立运行，普通代码发布无需重启隧道。生产虚拟环境、浏览器、日志分别在 `venv`、`browsers`、`logs`。保留服务配置、隧道凭据及加密飞书配置，禁止用仓库环境文件覆盖它们或将其提交。

## 先预检，确认后再发布

开发完成并通过测试后，Codex 先预检，在对话中说明当前生产版本、候选提交、待发变更、测试和重启影响，主动询问是否发布。只有用户明确同意本次版本，才执行发布。暂缓或未回复时维持生产现状。开发、提交、推送均不会自动上线。

```powershell
Set-Location 'D:\IDEAWorkSpace\learn\id-game-distribution-python-workers'
$python = 'D:\Mar2Game\worker-production\windows\venv\Scripts\python.exe'
# 比对当前提交和本机生产，查看健康状态
& $python -B scripts\deploy_windows.py
```

确认后由 Codex 使用预检时记录的完整提交号执行下列命令。用户只需在对话中确认，无需复制提交号。脚本校验版本，无法自行读取对话授权。预检后 HEAD 改变时重新预检、测试和确认。

```powershell
& $python -B scripts\deploy_windows.py --apply '<已确认的完整提交号>'
if ($LASTEXITCODE -ne 0) { throw 'Worker 发布未完成' }
Get-Content 'D:\Mar2Game\worker-production\windows\release-commit.txt'
```

1. 发布前确认当前 HEAD 正确，避开整点采样和素材调度。运行文件有未提交改动时脚本退出。若仅文档或测试变动，版本比对一致便跳过重启。
2. 依赖变更时先评估并在维护窗口更新生产虚拟环境。脚本只做离线依赖检查，不安装依赖。升级 Playwright 时同步核对生产浏览器版本。
3. 应用变更前、停服后各检查一次 SQLite 队列。若有未完成任务或待回调结果，等待清空后重试。更新仅替换运行代码和依赖清单，保留旧文件在生产目录 `rollback-*` 中。
4. 启动或健康检查失败时脚本尝试恢复旧代码并重新启动。依赖和数据库不在代码回滚范围内。需要回退已上线的业务变更时，先在仓库生成回退提交并测试，再按同一流程发布。不要删除 SQLite。
5. 成功后核对 `release-commit.txt` 与 `git rev-parse HEAD`，检查本机巡检结果。单独执行 `Restart-Service Mar2GameWorker` 只重启当前生产副本，无法同步开发代码。

## 巡检与排查

```powershell
& 'D:\Mar2Game\worker-production\Check-Worker.cmd' --quiet
Get-Service Mar2GameWorker,Mar2GameTunnel
Get-ScheduledTaskInfo -TaskName Mar2GameWorkerHealth
```

- 本机 `13372/health` 应为 UP，`13372/workers` 应包含 google_transparency 和 meta_library。隧道 `127.0.0.1:13378/ready` 应返回 200 且至少有一条连接。本地检查不能代替从美国生产出口访问域名或实际的回调验收。
- Quartz → Worker 失败时核对后台地址、实际出口、WAF、隧道和本机服务。Worker → Manager 失败时按 runID 查本机日志、Manager 日志及回调响应，保留待回调结果。不要通过重复创建同一任务来清队列。
- 本机计划任务 `Mar2GameWorkerHealth` 负责服务和隧道巡检。调用失败由实际发起方上报飞书。整机断电或断网期间本机无法发出通知，依赖生产调用侧预警。
