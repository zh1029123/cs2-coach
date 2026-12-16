# 公网部署

本文的公网 IP、比赛标识已脱敏为示例；`203.0.113.10` 不能用于实际部署。真实运行配置保留在被忽略的本地配置和已安装服务中。
部署模板中的地址需按环境填写，未改变当前运行服务。

本文含部署方法和历史验收；本机最近实际核验见 [PROJECT_STATE.md](../docs/PROJECT_STATE.md)。
新 Agent 先按 [接管指南](../docs/agent-handoff.md) 做只读检查，不把下列安装、重启、回填命令当作接管必做步骤。

## 发布时核对实际运行副本

网站、worker 和 pull 是三个独立进程。发布前核对待解析比赛、正在请求的个人及十局报告和两侧上传队列。保存当前提交、比赛任务和冻结元数据。空闲时平滑重启，核对三个进程、两端心跳、真实比赛报告和公网入口。

若云端中转文件带有同机其他服务的路由注册，先核对运行文件与仓库旧版的差异并备份原件。将 Coach 的改动应用到该副本，保留其余注册，检查语法和原件摘要后同目录原子替换。启动后读取 `/healthz` 和授权队列。中转未核验通过时，已接收的文件留在队列。

用户选择：无域名、任何人可查看，暂用 HTTP。

路径：`http://203.0.113.10:48237` → 腾讯云 frps → 本机独立 Docker 容器 `cs2-coach-frpc` → `127.0.0.1:8000`。

实际配置在被 Git 忽略的 `data/deploy/frpc.toml`。容器使用现有本地 `snowdreamtech/frpc` 镜像、host 网络和 `unless-stopped` 重启策略。客户端必须与 frps 一致设置 `transport.tcpMux = false`；frp 0.61 默认开启 tcp_mux，不一致时 frps 会在握手脚无法解析直接断开，客户端只看到 `connect to server error: EOF`。

2026-09-13：用户放行云端 TCP 18080 后，公网验收通过。首页、静态脚本和比赛 API 返回 200，两场比赛可读取；`.env` 与 `data/roster.json` 返回 404，POST `/api/matches` 返回 405。

2026-09-18：映射改用云端已放行的 TCP 48237，原 `frpc` 容器中占用 48237 的 ssh 映射已移除（备份 `frpc.toml.bak-20260918`）；本机 SSH 仍可通过 Tailscale/LAN 访问。补齐 `transport.tcpMux = false` 后 `cs2-coach-frpc` 立即 `login to server success`。公网验收：首页与 `/api/matches` 返回 200，`.env` 返回 404，POST `/api/matches` 返回 405。

口令保护的既有写接口包括名单、失败重试与上传，口令都来自服务器 `.env` 的 `COACH_ADMIN_TOKEN`：`POST /api/roster/players`（把本场队友加入常驻名单并为该场补一次分析）和上传相关接口（`GET /api/upload/config`、`GET /api/uploads`）。口令留空即关闭这些功能，错误或缺失口令返回 401。既有 `POST /api/matches/{id}/retry` 只重新解析，`POST /api/matches/{id}/players/{sid}/retry` 为指定失败报告增加一次请求机会；不开放其它任务管理接口。

网站的浏览/GET 操作不触发解析或收费请求；`--no-worker` 只关闭内置 worker，既有写接口仍需口令。原始 Demo、环境配置和数据文件未挂载为静态目录。HTTP 不加密，当前无登录功能。后续增加域名后可使用保留的 `Caddyfile` HTTPS + 密码模板；该模板当前未启用。

转发容器可自动重启。Python 网站由系统级 `cs2-coach.service` 管理，已启用开机启动；进程退出后等待 5 秒自动重启，不依赖 SSH 或编辑器会话。网站以 `dev` 用户、`--no-worker` 模式运行，仅查看已有结果，不自动解析或调用 AI。手动执行 `systemctl stop` 时不会自动重启。

服务源文件为 `deploy/cs2-coach.service`，安装位置为 `/etc/systemd/system/cs2-coach.service`。使用项目现有 `.venv`，启动时不下载或更新依赖。

## 当前正式分析

2026-12-10 起单场与十局恢复使用 OpenAI Responses API 的 `gpt-6.2-sol / medium`、共享 8 路。
私有配置、请求用量和历史通道见 [正式后台分析](../docs/ai-analysis.md#正式后台分析)。
切换前检查 API 的模型访问权限和可用性，确认请求槽位空闲并正常停止 worker，备份后原子更新 `.env`。
恢复 worker 后核对心跳和 `/api/status`。历史部署记录见下文。

## 正式 Codex 分析（2026-10-02）

本机 worker 已使用 Codex CLI `gpt-6.1-sol` / `high`，单场及新完整十局汇总均走该方式。
本地 `.env` 配置 `COACH_ANALYSIS_PROVIDER=codex`、`CS2_COACH_REPORT_CONCURRENCY=3`；
CLI 批量重跑与 worker 共享总上限。更改上限前须结束所有分析进程并重启 worker，
不删除 `worker.lock`、比赛锁或新增的 `analysis-slots/<n>.lock`。
旧未完成报告固定原 provider/model，成功报告/十局窗口不因切换自动重跑。

服务用户须安装 Codex CLI，并用 ChatGPT 登录。配置 `COACH_CODEX_BIN` 的绝对路径，
其目录会加入子进程 PATH（npm 安装常需同目录 Node）；`COACH_CODEX_HOME` 指向既有登录目录。
服务不继承登录 shell 的代理，用本地 `COACH_CODEX_PROXY` 配置需要的代理，只作用于 CLI，
不改变上传、DeepSeek 或 Steam 请求。登录数据、代理及 `.env` 不进 Git，不输出凭据。
CLI 特性兼容预检使用空 stdin，登录预检用 `codex login status`，都不发模型请求。

worker 单元停止超时改为660秒，长于CLI单次600秒请求超时；收到停止信号后
已发请求正常落盘，等空位及未发任务不计次数，不继续启动十局请求；
未完成十局工作以 `cross_analysis_pending` 保存，重启后继续。
本机通过 `cs2-coach-worker.service.d/90-coach-codex-timeout.conf` 设置660秒；仓库模板同步。
维护前核对任务及子进程，让worker正常停止后再更新，不能杀进程后重发未知请求。

本次先备份本地配置与单元、记录历史文件哈希，再停止空闲worker、设置配置、预检并恢复worker/网站。
两个服务active、worker心跳正常，`/api/status` 返回codex/high/3及 `api_configured=true`、无错误；
该字段只表示配置与登录文件存在，GET不验证令牌或调用CLI。2942个历史报告/冻结文件校验未改变。
合成真实验证：十局50.739秒、另一合成玩家单场66.869秒，均通过结构/证据/质量校验；
最初同时发出的单场2.621秒提前退出、结果未知，未自动重发、未覆盖记录。
共发3次合成请求，2次完整结束；并发限额由跨线程/跨进程回归验证，不能据此保证远端无失败。
记录与配置备份在私有 `data/archive/codex-production-check-*`、`codex-production-deploy-*`。
未重跑71场历史、未改展示指针或冻结结论，真实比赛语言质量仍待少量验读。

## Demo 上传：云主机中转

公网访问要经过 frps 转发，上行带宽和稳定性都不适合传 60 MB 的 Demo，所以上传改走云主机：

```
浏览器 ──分片 PUT(4 MiB)──> 云主机 coach-inbox:80 ──pull 服务索要──> 本机 data/demos/ ──> worker 解析/分析
                                                            └─ 校验 SHA-256 后立刻删除云端副本
```

浏览器只跟云主机打交道，`http://203.0.113.10` 已在安全组放行且不需要额外端口；本机到云主机是出站连接，不受家宽 NAT 影响。手机页面（含公网映射）只提供进度查询，上传本身不经过 frps。

重复判定：本机 `pull` 服务每轮把已入库的来源哈希（`data/service/uploads/*.json` 中 `status=registered` 的记录）通过 `POST /api/inbox/known` 上报，云主机存到 `/srv/coach-inbox/.known.json`。分片合并后如果哈希已在表里，中转直接删掉字节、把该任务标成 `duplicate` 并带上原比赛 ID；本机拉取时只登记判定结果，不下载、不解析、不分析。上传页通过 `/api/upload/config` 读取这些成功入库收据的文件名和字节数，命中时提示用户确认。

局域网直传：页面从内网地址打开时（`/api/upload/config` 返回 `local: true`），浏览器改为分片直传本机 `POST /api/upload/init`、`PUT /api/upload/<id>/chunk/<n>`、`POST /api/upload/<id>/complete`，文件校验后以不可覆盖的原子发布方式进入 `data/demos/`，完全不走云主机——内网实测 52.8 MB / 0.4 秒，而经云中转要「上传 + 0.45 MB/s 回传」两次。这三个接口只对私有网段、CGNAT、`*.local` 和单标签主机名开放，公网 Host 一律 403 并提示走云中转；两条链路共用同一套口令校验、重复判定、`data/service/intent` 与进度日志，所以页面和解析流程不需要区分来源。

云主机侧（203.0.113.10）：

- `/opt/coach-inbox/app.py`：中转服务（源文件 `deploy/cloud-inbox/app.py`），FastAPI + uvicorn，独立 venv 在 `/opt/coach-inbox/venv`。
- `/srv/coach-inbox`：暂存目录，归 `coach-inbox` 用户所有；文件被本机拉走、校验并登记后删除；TTL（默认 6 小时）只清理未完成上传，已接收文件等待本机确认。
- `/etc/coach-inbox.env`（0600，root）：`INBOX_ROOT`、`COACH_ADMIN_TOKEN`、`INBOX_MAX_FILE`、`INBOX_MAX_TOTAL`、`INBOX_TTL_SECONDS`。密钥不进 Git。
- systemd：`coach-inbox.service`（源文件 `deploy/cloud-inbox/coach-inbox.service`），以 `coach-inbox` 用户运行，用 `CAP_NET_BIND_SERVICE` 直接监听 80 端口。

安装与更新：

```bash
scp deploy/cloud-inbox/app.py coach-cloud:/tmp/app.py
ssh coach-cloud 'install -m 644 /tmp/app.py /opt/coach-inbox/app.py && systemctl restart coach-inbox.service'
```

本机侧：

- `.env` 增加 `COACH_INBOX_URL=http://203.0.113.10`（留空表示公网中转未配置；配置管理口令后局域网仍可直传）。
- `cs2-coach-pull.service`：`cs2-coach pull --interval 20`，按创建时间最多三路并行拉取云端已就绪文件，校验 SHA-256 后原子改名进 `data/demos/`，再删除云端副本；进度写入 `data/service/incoming/<id>.json`，心跳写入 `data/service/incoming/.heartbeat`。
- `cs2-coach-demo-retention.timer` 在服务器本地时间每天 05:00 清理符合保留规则的录像。将同名 `.service` 和 `.timer` 放入 `/etc/systemd/system/`，执行 `systemctl daemon-reload` 和 `systemctl enable --now cs2-coach-demo-retention.timer`。在项目根目录运行 `.venv/bin/python -m cs2_coach.demo_retention` 可预览数量和字节数，添加 `--apply` 执行。 [保留规则](../docs/project-rules.md#本机-demo-保留规则)
- `cs2-coach-worker.service`：`cs2-coach worker`，只做解析与 AI，不监听端口；与网站共用 `data/service/worker.lock`，并对每场比赛单独加锁（`data/service/locks/`），网站只持比赛锁更新队列，worker 取得同一比赛锁后重新读取记录执行。
- `cs2-coach-tunnel-keepalive.timer`：每 30 秒对 `http://203.0.113.10:48237/api/status` 发一个极小请求。frp 映射闲置后第一跳经常要 25 秒甚至直接断开，保活后实测稳定在 20 ms 左右。

验证：

```bash
curl -s http://203.0.113.10/healthz            # 云端中转
curl -s -H "X-Coach-Token: <口令>" http://127.0.0.1:8000/api/uploads
systemctl status cs2-coach-worker cs2-coach-pull
```

常用运维命令：

```bash
sudo systemctl status cs2-coach.service
sudo systemctl restart cs2-coach.service
sudo journalctl -u cs2-coach.service -n 100 --no-pager
```

更新服务配置后执行：

```bash
sudo install -m 644 deploy/cs2-coach.service /etc/systemd/system/cs2-coach.service
sudo systemctl daemon-reload
sudo systemctl enable cs2-coach.service
sudo systemctl restart cs2-coach.service
```


### 暂存空间与历史回填

云端配额现在计入分片，并在初始化时为分片与合并输出各预留一份空间。默认 5 GiB 总配额下，
空暂存目录可接收的单文件实际最大为 2.5 GiB；同时还受 `INBOX_MAX_FILE` 限制。
完成的文件只占一份预留，删除后释放；并发写入、合并与清理共用跨进程锁。Range 下载按块发送。

生产回填前先协调停止 worker；使用 `worker.lock` 的脚本遇到占用会退出，不能绕锁运行。
旧脚本中也有只持比赛锁或直接写入的实现，不能假定所有脚本均提供完整保护；先读接管指南中的脚本副作用表并核对源码。
`scripts/repair_review_data.py --apply` 只重建当前选用解析的武器与道具本地统计，逐文件备份到
`data/archive/review-repair-*/`，`manifest.json` 记录修改路径。恢复时同样先停 worker，
按备份相对路径恢复文件，再重启 worker。原始 Demo、AI 输入、原报告与冻结结论不在此回填范围。


### 2026-09-30：上传队列与续传

云端暂存任务默认上限由 10 提升为 32（`INBOX_MAX_UPLOADS` 可配置），总空间、单文件、TTL
和口令保护保持原限制。本机回传最多三路并行，优先旧任务；整批先写入 pending 记录，
下载中持续更新进度和心跳，避免排队与长下载被页面误判为卡住。`cloud-pull.lock` 保证同一批
只有一个拉取进程，锁文件不删除；中断按落盘的实际字节数续传，60 秒无响应后进入下一轮。
这只优化文件传输，不增加 AI 请求或任务管理 API，也不改变既有自动分析与重试次数。

浏览器一般请求 30 秒、分片 90 秒、合并 120 秒超时；超时后重选同一文件/使用已有重试即可
复用服务端收到的分片。恢复进度按所有已收到分片求和，不假设收到的分片连续。
已完成或重复的 init 不再发送分片；轮询不重叠，近期上传展示同步字节与进度条，
可自动续传的 pending 错误保留等待状态；任务数据校验失败显示中文原因，不下发内部异常堆栈。公网 HTTP 与局域网直传都适用。

已核对云端运行文件与更新前仓库源文件 SHA-256 一致后备份并部署；云端旧文件保留为
`/opt/coach-inbox/app.py.bak-20260930-queue32`。本机网站、worker、pull 已重启加载。
上传上限增加未扩容磁盘；回传速度仍受实际网络带宽限制。测试与实际恢复见当前状态。

### 2026-09-30：下一版上传方案（设计记录）

目标是浏览器把 Demo 可靠交给云端后即可离开页面，本机独立续传、校验并自动处理；
上传完成与本机收到必须分别显示。本节保留当时的设计，2026-10-01 已实施第一阶段，验收见下节；付费带宽阶段未执行。

**瓶颈证据。** 本轮通过 `ssh -o Compression=no coach-cloud` 读取云端随机字节，
单连接 8 MiB 用时 17.54 秒（0.456 MiB/s），三个连接各 4 MiB 合计用时 28.33 秒
（0.424 MiB/s）。这是一次云端到本机的 SSH 路径抽样，不是浏览器上传或 HTTP 回传验收，
也未核对云厂商账户中的购买带宽；约 4 Mbps 的路径总吞吐与既有回传记录相符。
三连接没有提高总吞吐，不能用增加连接数承诺倍数提速。
云端 2 CPU / 1.9 GiB 内存，内存可用约 1.4 GiB，磁盘空闲约 40 GiB，服务 active；
未见 CPU/磁盘容量不足的证据，未执行套餐变更或系统网络参数调整。

**第一阶段：现有服务器上把交付做可靠。**

1. 浏览器分片上传显示实时字节、速度和剩余时间；网络超时/短暂服务故障自动有限重试，
   口令、格式、空间不足等确定性错误停止并显示原因。重试先查询已收分片，继续缺失部分；
   不要求用户因为短暂断网重传整份文件。页面关闭后已完整提交的云端任务继续同步；
   未传完的文件须重新选择原文件才能续传，不能承诺浏览器关闭后继续读取该文件。
2. 云端分离每个上传的文件锁和短时全局配额锁；合并、校验大文件不占用全局锁，
   避免一个 complete 阻塞其他文件的 chunk/init 和清理。增加独立 merging 状态，
   重复 complete 幂等，重启恢复中断的合并；完成响应以字节和元数据安全落盘为前提。
   锁顺序、配额预留、清理与下载竞争须一起验证，不能只去掉现有锁。
3. 本机持续调度：列举/登记队列独立于大文件下载，每个轮询周期发现新增 ready，
   避免当前 `pool.map` 等整批结束后才重新查询；保留持久 pull 锁和每个任务的唯一下载者。
   按当前测量默认优先完成一份文件，让解析与后续回传重叠；并发参数可配置，
   只有新路径的总吞吐确实增加才提高下载并发。失败任务独立退避，避免饿死其他任务。
4. 接收成功的 ready 文件只在本机校验并确认落地后清理，不能因本机离线超过 6 小时消失；
   TTL 仅清理未完成上传，已接收文件达到配额时拒绝新增上传并说明空间/队列原因。
   继续使用当前 5 GiB 配额，合并双份预留纳入真实可接收大小，不先扩大空间掩盖积压。
   SHA-256 去重和本机不可覆盖发布保持；旧 ready/duplicate 元数据兼容。
5. 进度区分「正在上传」「云端已接收，等待同步」「同步到本机」「校验」「解析/分析」。
   展示本机最近同步时间、排队字节和估算等待；本机离线时明确提示文件已在云端保留。
   队列信息沿用现有上传查询接口，不新增任务管理/AI 重试接口，刷新不触发收费请求。

**第二阶段：按预算解决等待时间。** 先核对云产品类型、购买带宽、区域及计费方式；
若实测出口受套餐限制，再比较 10–20 Mbps 升级与现套餐的费用。仅有服务器 SSH
不能证明拥有云账户计费权限，未报价或操作购买。60 MiB 文件在有效带宽为 4 / 10 / 20 Mbps
时，纯回传理论耗时约 126 / 50 / 25 秒；不含排队、协议开销、浏览器上传和解析/AI。
升级后仍须重测实际 HTTP 总吞吐与多文件完成时间，不能把理论值作为承诺。
腾讯云官方规则区分[轻量服务器套餐升级](https://cloud.tencent.com/document/product/1207/51730)
与 [CVM 公网计费调整](https://cloud.tencent.com/document/product/213/10580)：前者按整套配置升级，
后者能否调整带宽及如何收费取决于既有计费模式；不能在未识别实例产品前报价。

**实施与验收。** 先完成持续调度和页面恢复，再改云端锁/持久交付，最后按预算处理带宽。
保留旧文件与元数据兼容，备份部署后逐项验证：单文件、十文件批量、分片确认丢失、
合并中重启、下载断线、重复文件、本机离线超过 TTL、配额满及新任务持续可见。
网络演练在独立暂存目录且关闭 worker 的实例执行，避免测试文件进入生产解析/收费流程；
真实公网验收记录分阶段时间、平均总吞吐和每份文件完成时间，再决定并发值。


### 2026-10-01：上传改造部署与验收

- 云端使用持久 `.locks/<id>.lock` 与短时配额锁，统一顺序为文件锁 → 配额锁。
  分片写盘在线程池执行，合并在单文件锁内流式读取，不占全局锁；文件与元数据 fsync 后才确认。
  merging 保留分片，启动/清理周期自动恢复；ready/duplicate 等待本机确认，只有 uploading 按 TTL 清理。
  init 续传刷新有效期，崩溃留下的未确认临时分片在重试时替换。
- 本机持续持有 `cloud-pull.lock`，20 秒发现新任务不等待整批下载；持续心跳。
  `COACH_INBOX_CONCURRENCY=1` 默认优先完成单份，可配置 1–3；失败任务退避 20–300 秒，
  保存实际落盘字节并 Range 续传。本机发布目录 fsync 并先登记 stored，再确认删除云端副本。
- 浏览器使用实时字节进度，显示速度/剩余时间；瞬时网络/超时/服务端故障最多重试两次，
  丢失分片确认先 init 查询已收分片，缺片才重传。401/400/429/507 等确定性错误停止提示。
  页面显示同步服务状态、最近心跳、待同步字节及有速度样本时的估算等待；刷新只查询。
  全文件云端确认后可关闭页面，未完成上传刷新后需要重新选择原文件。
- 验证：工作树 Python 全量 416 passed / 2 skipped，Node 客户端 7 passed；
  另将仅暂存的提交内容导出独立目录验证，382 passed / 2 skipped，Node 7 passed，
  确认本次上传提交不依赖其他未提交模块。新回归包括锁互不阻塞、掉电/重启合并恢复、
  确认失败保留分片、TTL/配额、持续发现及失败退避。
  Playwright 在独立无 worker 实例真实上传 10 MiB，模拟确认丢失后首分片仅发送一次，
  刷新历史记录仍存在；1440/390/320px 无水平溢出。
- 云端独立 loopback 测试实例（通过 SSH 转发，非生产入口）4 MiB HTTP 上传 0.68 秒、
  两段 Range 回传 7.96 秒，SHA-256 和重复 complete 均通过；十份 64 KiB 随机测试文件
  上传/回传/校验/确认清理共 4.57 秒。测试未进入生产 data 或触发 worker/收费。
  测试实例与转发已停止，HTTP 速度不是直接公网全链路 SLA。
- 正式部署：先校验云端运行文件与改前源文件摘要一致，备份
  `/opt/coach-inbox/app.py.bak-20261001-reliable-v1` 后部署；补充续传有效期和临时分片恢复时，
  另留 `app.py.bak-20261001-reliable-v2`；最终云端运行文件与本机源码 SHA-256 一致。
  本机网站和 pull 已重启，worker 未重启。
  02:10 CST 本机/公网上传 API 200、puller_online=true、待同步 0，云中转健康 uploads=0；
  公网脚本已含新上传逻辑。未改变套餐或开放新任务管理 API。

### 2026-10-02 全量续跑与并发调整

用户要求提速后，本机 `CS2_COACH_REPORT_CONCURRENCY=8`，个人批次 `--concurrency 8`，
私有十局维护计划并发同为8，共享槽位不绕锁。调整前正常停止空闲worker，备份配置后恢复worker并重启网站。
个人单元的本次参数覆盖在 `/run/systemd/system/<个人批次单元>.d/80-concurrency.conf`，随主机重启失效；
`.env` 的共享上限持久保留。重启后续跑应沿用原run-id及固定清单、8路参数，先确认无活动请求，
不得自动重发未知结果。具体阶段、批次名及私人归档位置见 [当前状态](../docs/PROJECT_STATE.md)。

### 2026-10-02 生产恢复DeepSeek

按用户要求，生产 `.env` 恢复 `COACH_ANALYSIS_PROVIDER=deepseek`，沿用已有 `deepseek-flash` 配置；
共享上限8不变，正常停止worker后备份并修改配置、恢复worker及重启网站，状态接口确认生效。
正在运行的历史个人批次显式指定Codex，未重启；私人十局后续脚本也按冻结清单显式指定Codex，
已重建等待单元，避免它读取生产默认provider导致配置不匹配退出。没有新增模型验收请求。

### 2026-10-02 本轮自动重试授权

用户明确要求失败自动重试后，现有个人批次的8路参数后增加 `--retry-unknown`，
授权持久化在该run清单；私有十局计划与调用配置使用同一授权，仍固定Codex。生产DeepSeek不变。
含历史最多3次，退避后自动重试未知连接结果，用完跳过报告继续其他人；认证/额度等全局故障仍停批。
授权、次数与未知journal在重启后保留，不通过创建新run或清理记录重复发请求。规则与测试见当前状态。

### 2026-10-27 Command Code切换与失败补跑

用户指定从Codex切为既有DeepSeek HTTP通道的Command Code。生产本地.env设置
`COACH_ANALYSIS_PROVIDER=deepseek`、`DEEPSEEK_BASE_URL=https://api.commandcode.ai/provider/v1`、
`DEEPSEEK_MODEL=deepseek/deepseek-v4.1-flash`、`DEEPSEEK_REASONING_EFFORT=high`；新密钥仅本地，
旧官方密钥保留在私有legacy字段以兼容旧请求。依次正常停worker、备份、模型列表及实际报告校验、原子替换配置、恢复worker/网站。
共享并发仍8。模型列表200及真实报告完整成功，状态接口确认新模型/high。网关不套用官方费率。

`cs2-coach-commandcode-repair-20261027` 为14场64份失败玩家创建独立修复run并发布，成功的11份不重跑。
个人完成后只为7个当前失败十局生成新窗口，维护时正常停worker并持全套锁，结束恢复。
备份/固定计划在私有 `data/archive/commandcode-migration-*`；`data/service/commandcode-migration-path.txt` 指向本轮目录。
进程正常完成前不宣称补跑完成；遇限流按共享冷却等待，不通过清理历史或更换编号重复收费。
验证与运行快照见 [当前状态](../docs/PROJECT_STATE.md)，本次不push。
