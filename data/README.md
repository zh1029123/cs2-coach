# 本地数据目录

这是运行中的本地数据区，除本说明和已跟踪的占位文件外均不提交 Git。
worker 在名单就绪后扫描 `demos/` 顶层的 ZIP/DEM 并自动解析，按入库时的配置决定是否自动分析。不要把测试材料放进生产扫描目录。
站点设置与队标存放在 `reference/team.json`，成员昵称和账号合并映射存放在 `reference/identities.json`。名单和设置变动前的文件备份位于 `archive/team/`。
详细结构、修改边界、历史版本与脚本副作用见 [接管指南](../docs/agent-handoff.md)，
已核验的数据状态见 [PROJECT_STATE.md](../docs/PROJECT_STATE.md)。

将同场参考材料放入 `reference/`，建议使用与 Demo 相同的文件名前缀，内容包括：

- 分析名单 SteamID（建议 SteamID64，`steamid.csv` 的 `steamid` 列可写 1~N 行）。
- 完美战绩的 Rating、ADR。
- 如方便，补充地图、比分、击杀、死亡、助攻及战绩截图，帮助确认对应比赛和统计口径。

当前命令读取 CSV：名单文件需要 `steamid` 列（1~N 行，不能重复）。每场比赛以名单命中的那一方为准，同队所有玩家都会提取（含名单外队友，页面上标注"队友 · 不做 AI 分析"），但只有名单内的账号会进入 AI 分析队列；不建立对手个人统计；必要事件背景与道具影响单帧位置例外见项目规则。参考战绩需要 `name,rating,k,d,a,adr` 列，可选 `steamid` 列用于昵称歧义时精确匹配。支持 UTF-8（含 BOM）或 GB18030。SteamID 必须以文本保存，避免电子表格精度损失。

首次成功运行在顶层文件缺失时保存 `roster.json`，仅用于旧版兼容；后续优先读取 `reference/steamid.csv`，每场单独保存名单快照，不固定为首场五人。解析结果写入 `parsed/<Demo哈希>/<run>/`，本地校验报告写入 `reports/<Demo哈希>/<run>/`；单场 AI 在 `reports/<Demo哈希>/ai/<analysis_id>/<SteamID>/`，跨场 AI 在 `reports/<合并身份>/cross/<window>/`。当前选用版本由 `service/matches/*.json` 的路径/分析编号决定。

`db/` 当前无数据库实现。`logs/` 保存历史运行日志，服务主要写 systemd journal，任务心跳在 `service/`。全部 parsed/report 版本、请求日志、冻结块和 `archive/` 备份长期保留。本机的录像文件按 [Demo 保留规则](../docs/project-rules.md#本机-demo-保留规则) 清理。AI 分析发送提取后的每人输入，公网用户上传的原文件先经过云端暂存。

页面上的 Demo 上传相关状态也保存在这里：`service/incoming/<上传ID>.json` 记录“云端已就绪 → 同步到本地 x% → 已保存 / 重复”的进度（重复项带 `match_id`，不会下载），`.heartbeat` 是本机拉取服务的心跳；`service/intent/<文件SHA256>.json` 记录该文件上传时的处理方式（上传默认解析 + AI 分析），解析入队时读取。这些是流程与恢复状态，应长期保留，不能按普通临时日志删除；同目录的上传收据还承担去重作用。

`reference/match_times.json` 保存已确认的比赛日期/时间，以 Demo 哈希或原文件名去扩展名为键；缺失时不编造真实日期。名单、身份映射与参考 CSV 都是用户输入，不要重建为示例数据。

同一个人的多个 Steam 账号在 `reference/identities.json` 里合并：

```json
{"aliases": {"被合并的SteamID": "作为本人的SteamID"}}
```

页面按合并后的身份展示（场次与统计合并、只用一个昵称与头像），Demo 解析结果、事件数据和 AI 报告仍保留原本的 SteamID，不改写历史；以后新增的比赛命中映射时自动并入同一个人。文件缺失或写错时按未合并处理。
