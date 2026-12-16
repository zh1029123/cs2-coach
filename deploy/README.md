# 部署与维护

面向一支队伍或一个人的单机实例。首次部署会下载依赖，初始化私有配置并启动网站和后台解析。服务默认使用 `127.0.0.1:8000`。请在项目根目录执行命令。

直接从同一个仓库的 `main` 部署。Docker 与原生安装都带齐游戏图片和字体。更新已有 Git 安装时，确认没有正在处理的任务、备份实例并按下表停止服务，执行 `git pull --ff-only` 后运行原启动命令。无需另行同步素材或维护第二份代码。

| | [Docker Compose](docker.md) | 原生运行 |
| --- | --- | --- |
| 系统 | Linux x86-64，Docker 与 Compose v2 | Linux x86-64，glibc 2.34+，uv |
| 首次启动 / 更新 | `bash deploy.sh` | `bash start.sh` |
| 配置 | `instance/.env` | `instance/native/.env` |
| 持久数据 | `instance/data/` | `instance/native/data/` |
| 停止 | `bash deploy.sh stop` | 前台按 Ctrl+C，等待退出 |
| 查看状态 | `bash deploy.sh status` | 终端日志及 `/api/status` |

两种安装的运行目录独立。Docker 容器内的数据路径固定为 `/app/data`。原生数据中含绝对路径，请保留原安装位置。已在运行旧服务的实例继续使用原有工作目录、配置和数据。若要并行试用新部署，请选择空闲端口和独立目录。

## 首次使用

在本机打开终端给出的链接，管理口令在上表对应配置中的 `COACH_ADMIN_TOKEN`。清空它会停用管理操作。用 17 位数字的 SteamID64 添加至少一名成员。可以批量粘贴、设置固定昵称和移除账号。名单中至少有一位成员参加的比赛才能识别本队。名单及展示名沿用 `reference/steamid.csv` 和 `reference/identities.json`，队名与队标保存在 `reference/team.json`。三个路径均相对实例数据目录。

设置完成后从网页上传，也可以将完整文件放入数据目录的 `demos/`。下载中的文件用 `.part` 等临时后缀，传完再改为 `.dem` 或 `.zip`。后台要等文件保持稳定约 20 秒。一个 ZIP 只放一份 Demo。支持单个上传文件不超过 4 GiB，解压后的 Demo 也不超过 4 GiB。

## 访问地址

Docker 的 `instance/compose.env` 保存 `COACH_BIND_HOST` 和 `COACH_PORT`。首次运行前也可以手动创建该文件。原生启动可用 `COACH_PORT=8010 bash start.sh` 更换端口。手机查看时，把绑定地址设为主机的局域网 IPv4 地址，连接同一局域网。已有实例修改后，重新执行对应启动命令。

网站浏览不要求登录。管理口令保护写操作和私有设置。请勿把服务端口直接映射到公网。默认安装不提供公网入口、TLS 或公网中转。局域网直传和战队设置按访问主机名判断，并要求管理口令。战队设置还检查连接来源。反向代理可能隐藏真实来源，公网入口应保留真实 Host 并禁止转发 `/api/team/`。原生方式由环境变量覆盖同名配置。

## 按需启用外部服务

首次安装将 AI 和 Steam 查询都关闭。修改实例 `.env` 后重启。完整选项见[配置示例](../.env.example)。

- 设为 `COACH_STEAM_ASSETS=1` 后，系统会向 Steam 请求已参赛名单成员的公开头像与装饰。网络不通仍能查看统计。
- 启用 AI 前，请确认队员同意发送相关比赛数据。填写 `OPENAI_API_KEY` 和可用的 `COACH_OPENAI_MODEL`，再设 `COACH_AUTO_ANALYSIS=1`。可以用 `CS2_COACH_REPORT_CONCURRENCY` 限制并发，范围 1 至 8。并发限制不等于消费上限。
- 自动分析开关在新比赛入库时记录。原有排队任务与人工重试仍按已有流程处理，关闭开关不会取消在途请求。之后启用也不会自动补跑先前的本地统计。十场复盘可能参考当期已有的比赛数据。
- 未设置两个新开关的旧部署继续沿用自动分析与 Steam 查询。管理口令为空仍关闭管理操作。

## Steam 资料同步

启用前先征得成员同意，告知缓存位置、展示范围和保存内容。新安装默认关闭。开启后，网站访客通过本站读取头像、头像框和背景。仅关闭同步会保留已有缓存。

- 动态头像、头像框与迷你资料背景由后台在 Steam 的 [Web API 主机](https://partner.steamgames.com/doc/webapi_overview)调用 `IPlayerService/GetProfileItemsEquipped/v1` 获取，再从 Steam CDN 下载原始图片和视频。该方法在本次验证中无需密钥，[Steamworks 的公开方法列表](https://partner.steamgames.com/doc/webapi/IPlayerService)未列出它，可参考[社区接口目录](https://steamapi.xpaw.me/IPlayerService)。接口变化或暂时失败时保留已有素材。
- 未装备动态头像时，普通头像默认通过 Steam 的[旧版 XML 接口](https://partner.steamgames.com/documentation/community_data)获取。Valve 已标注该接口弃用。可在实例的 `.env` 填写 `COACH_STEAM_WEB_API_KEY`，下次刷新自动切换到 [GetPlayerSummaries](https://partner.steamgames.com/doc/webapi/ISteamUser#GetPlayerSummaries)。普通用户密钥可在 [Steam 社区](https://steamcommunity.com/dev/apikey)申请，使用前请阅读 [Web API 使用条款](https://steamcommunity.com/dev/apiterms)。密钥只随该接口的请求头发送。密钥无效时请更正配置，留空可恢复 XML。
- 批量查询一次最多覆盖 100 个到期账号。仅在进程内暂存本批次的普通头像地址，使用后移除，最长保留两小时。动态头像自带静态备用图时会跳过普通头像请求。代理通过 `COACH_STEAM_PROXY` 配置。
- `cosmetics/<SteamID>/meta.json` 记录上次检查时间和本地文件。内容地址不变且文件大小匹配时复用。普通图片上限 4 MiB，动画 PNG 头像框和视频上限 12 MiB。每个主账号每 24 小时最多检查一次。若收到 429，整队至少等待 15 分钟，连续限流时等待时间加倍，上限 24 小时。上游 `Retry-After` 更长时按上游要求等待。冷却时间写入 `cosmetics/.refresh.json`，重启后继续生效，比赛解析和 AI 不受此冷却限制。

## 备份和恢复

等待正在处理的上传和报告完成，停止服务，备份实例的配置文件和完整数据目录。恢复时使用相同的运行方式、路径与目录权限。升级时保留 `instance/`，更新程序后运行原启动命令。请勿同时运行两个 worker 处理同一目录，也不要删除锁文件。

默认部署不安装定时清理任务。Demo、统计和报告会占用磁盘空间，请安排足够容量并定期备份。网页改名单之前会在数据目录 `archive/team/` 备份有变动的旧文件，不能代替整套实例备份。
