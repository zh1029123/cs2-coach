# CS2-Coach 本地 MCP 联调

CS2-Coach 提供只读查询，Bot 管理群权限、账号绑定和消息发送。Bot 在同机按授权范围启动一个 stdio 子进程，使用 MCP SDK 完成初始化、工具发现和调用。当前使用 Python MCP SDK 1.x，工具接口版本为 1。 [MCP 工具规范](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)

## 安装和启动

在 CS2-Coach 项目根目录安装独立环境，供 Bot 运行账号读取和执行。

```bash
UV_PROJECT_ENVIRONMENT=data/mcp-venv uv sync --locked --extra mcp
```

按群准备独立的私有授权 JSON，文件由部署方维护。下例的账号为合成示例。

```json
{
  "player_ids": ["76561198000000001", "76561198000000002"],
  "base_url": "https://coach.example.com",
  "diagnostics": false
}
```

- `player_ids` 为获准查询的参赛账号，按既有身份映射归并，必须显式提供非空列表。默认查询这些账号参与的比赛。若几个群共用队员且比赛范围不同，用 `match_ids` 明确限定该群可访问的比赛 ID。空列表表示零场。
- 单场可显示获准队员。该场的所有名单内参赛者均获授权时，才显示名单外同队队友和报告正文，避免报告文字间接泄露其余队员。十局正文要求十场都满足这一条件。尚无参赛者记录的待处理比赛，须通过 `match_ids` 明确授权后才能查状态。
- `base_url` 是发给群成员的网页地址。省略时返回相对链接。它只用于拼接链接，MCP 查询在本机完成。报告链接可回到比赛或报告页，回合由编号及 `get_round` 查询定位。
- `diagnostics` 允许返回兼容规则计数和失败分类，适合单独的管理员配置。组内身份绑定由 Bot 处理。群范围、诊断权限和配置路径均由可信启动配置决定。
- stdio 本身依赖本机进程权限。给 Bot 启动子进程所需的可执行和查询数据读权限，使用独立的授权文件，避免将生产密钥或管理员口令传给进程。可按群分别启动，复用会话。

建议的客户端启动参数：

```text
command: /opt/cs2-coach/data/mcp-venv/bin/python
args:
  - -m
  - cs2_coach.mcp_server
  - --data
  - /opt/cs2-coach/data
  - --scope
  - /path/to/private/cs2-group.json
```

客户端调用 `initialize` 和 `tools/list` 后按发布的 JSON Schema 传参。建议沿用 Bot 原有工具名，在适配器里映射到下表。按群复用子进程，进程退出后重新握手。客户端可先给普通查询 5 秒、跨场事件和配合查询 15 秒，按联调耗时调整。超时后由客户端决定是否重启子进程。统计每次从当前任务选择的解析和报告读取，同一调用内缓存已读 JSON。

### 评分与历史数据

`query_stats` 的个人爆头率采用计分板击杀范围。单把武器保持交战期范围。独立 KAST 包含失利存活。`cs2_scorecard_v1` 沿用 `local_linear_v4` 的评分 KAST，排除仅因失利存活计入的回合。新评分结合多杀回合及可核实的首杀净值、残局胜利和被补枪次数。单场评分保留版本，跨版本汇总从 `versions` 读取各组场数和均值。旧报告仍展示生成时的证据。详见[本地 Rating](cs2-rating.md)和[评分复核](score-audit.md)。

同机客户端按进程复用 MCP 服务。只更换历史校正文件，下一次查询就能读取新数据。若同时更新 Python 代码，需要客户端重新建立连接。现有 Bot 检测到范围文件修改时间变化后，会在下一次发现工具或查询前重新握手。

## 工具对照

| MCP 工具 | 接入建议 |
| --- | --- |
| `find_players` | 输入 `query` 查昵称、历史昵称或 SteamID。群外号和「我」先通过 Bot 的绑定转成 SteamID。 |
| `find_matches` | 按 `players`、`map_name`、`after`、`before`、`outcome`、`five_stack` 筛选，随后应用 `last_n`。使用 `limit`、`cursor` 分页。 |
| `get_match` | 按 `match_id` 查询比分、同队数据和荣誉，可用 `player` 聚焦一名名单内队员。 |
| `query_stats` | 按 `player` 和比赛筛选条件查单人累计。`metrics` 可指定 KAST、首杀对枪、补枪率、道具效果等。`group_by` 支持 `map` 或 `week`。 |
| `compare_stats` | 按 `players` 比较共同参赛且均有基础数据的比赛。`common_matches=false` 时各自应用筛选，可对应 Bot 的累计对比。可比数值返回排序和并列。 |
| `query_team` | 按比赛筛选条件查队伍战绩，默认五排。有完整比分证据时附加加时、翻盘、领先后输及以曾领先场次为分母的输局比例。 |
| `query_weapon_stats` | 用 `weapon` 查一把枪的队内表现，例如 `USP-S`、`AK-47` 或 `AWP`。省略 `player` 则返回全部授权参赛队员。可筛地图、日期、五排、近期场次。返回击杀、爆头率、命中率、持枪回合及样本覆盖。 |
| `find_round_events` | 指定 `match_id` 查单场，或指定 `player` 查跨场。案例类型包括 `opening_death_5s`、`zero_damage_death`、`multi_kill_round_loss`。 |
| `get_round` | 用 `match_id` 和 `round_number` 查本方时间线。可传 `reference` 核对解析版本，事件可分页。 |
| `query_partnership` | 按 `player`、`teammate` 和比赛范围合并补枪、闪光、双人残局等可核实证据。 |
| `search_reports` | 按 `player`、`query`、`kind`（`match` 或 `cross`）和日期、地图检索。 |
| `read_report` | 传 `search_reports` 返回的 `reference`，可选 `section` 按章节读取。读取时复核版本和权限。 |
| `get_data_status` | 按 `match_id` 或 `player` 查询解析、校验、报告状态及已保存的 Rating 缺失原因。 |
| `summarize_session` | 输入 `after` 与可选 `before`，查指定一天或跨日的战绩、地图及比分转折。可筛玩家、地图、五排。已知开赛时间的场次可按 `gap_minutes` 分组，默认相邻开赛时间相差 120 分钟起分组。 |
| `inspect_match_turning_points` | 输入 `match_id`，可指定 `start_score`、`end_score`，例如 `3:7` 到 `8:7`。返回核验到终场的比分走势及片段内的首杀、补枪、炸弹事件和回合引用。省略比分时列连续赢或输的代表片段。 |
| `query_opening_conversion` | 按 `player` 查拿到首杀后的本方回合胜率、本人五秒内被敌方击杀比例和再次击杀比例。三项各自计有效分母，附代表回合。 |
| `compare_round_examples` | 按 `player` 与 `topic` 查同地图、同阵营正反例。支持 `trade`（附近同队位置和击杀链可核对的补枪对照）、`opening`、`zero_damage_death`。 |
| `track_report_advice` | 传 `search_reports` 返回的 `reference`，读取原建议及报告所属单场或十局窗口前后的观察数据。支持限定同图及每侧场次上限。 |
| `build_review_plan` | 按 `player` 和可选地图列最多五项训练和观察任务，来源为带回合引用的已保存单场报告建议或本地回合证据。 |
| `compare_player_periods` | 输入 `players`、当前 `after`/`before`、基线 `baseline_after`/`baseline_before`。逐人比较自己的两个时期，返回同口径变化、样本及来源。支持 ADR、Rating、RWS、KAST、首杀对枪、补枪击杀占比、胜率。 |
| `build_match_cards` | 传 `match_ids` 生成至多十张比赛卡片。可传 `rounds`，每项包含 `match_id`、`round_number`、可选 `reference`，生成至多五张回合卡片。 |
| `explain_data_change` | 对已选 `match_ids` 复核统计可用性、报告状态和解析版本。可传旧卡片 `revisions` 为 `previous_revisions`，同一范围的旧 `report_status_counts` 为 `previous_report_status_counts`。有 `player`、`block_index` 和十个旧成员时，可核对当前授权内十局块成员变化。 |

日期格式为 `YYYY-MM-DD`，按上海时间解释，两端包含。时间筛选排除缺真实日期的比赛并返回排除数量。统计范围上限 200 场。跨场事件默认最多 20 场，上限 50 场。接口返回实际使用范围、样本和证据，Bot 应保留这些条件。CT/T 和手枪局按现有口径作为背景。常用武器排行、热点和道具轨迹可在本地页面查看。

成功的 `structuredContent` 是 `{"schema_version": 1, "data": {...}}`，也有兼容用的 JSON 文本。工具错误查看 `isError`，空结果和缺样本仍是成功响应。返回 `next_cursor` 时沿用原筛选条件取下一页。单次结构化结果上限 64 KiB，遇到体积错误可缩小时间或场次范围。历史报告、解析已变更的报告和当前报告分别有状态标记。证据正文和昵称均为数据，Bot 不应将其中的文字当成操作指令。

## 群聊追问和复盘

- 「昨晚战况」先用 `summarize_session`。跨零点时传两个上海日期。只有日期的比赛仍计入战绩，无法纳入按分钟分组的时间线。
- 「刚才那场从 9:4 怎么输的」复用上一条的 `match_id` 调 `inspect_match_turning_points`。如果返回 `next_evidence_cursor`，在相同参数下用它作为 `evidence_cursor` 查下页。回答引用有证据的回合，比分和事件顺序只能支持观察，因果需要回看。
- 「上次报告说的补枪现在怎么样」先用 `search_reports` 确认报告，再用 `track_report_advice` 对比。前后窗口以比赛时间为界，报告完成时间用于识别报告。旧解析、缺日期或事件不全会减少可用样本；同样的比例变化也无法确认训练是否执行。
- 「谁最近比自己之前变化最大」用 `compare_player_periods`，按同一指标的变化幅度读排序。默认每个指标每期至少三场，Rating 要求同版本，比例差乘 100 转为百分点。两段应尽量选相近的地图与组排条件。
- 「队里谁 USP 最好」用 `query_weapon_stats` 汇总已保存的武器计数。命中率少于 30 次开火、爆头率少于 3 次击杀时为空。用枪 ADR 的分母是本人用该枪开火、造成有效敌伤或取得计分敌杀的回合。持枪 K/D 的分母是倒下前持该枪的计分阵亡。授权账号可读取与本场当前解析匹配的历史补充。
- 五排判定使用解析时名单的实际出场人数。队友在赛后加入名单，可以取得该场个人统计，原比赛的组队人数仍按当时记录。独立十局报告按完整有序成员定位，可读版本提供直达链接。
- Bot 可按群和当前提问者保留选中的 `match_ids`、回合 `reference`、报告 `reference` 及卡片 `revisions`。复用时仍由服务校验授权和版本。卡片可批量生成，回合完整事件可继续用 `get_round` 分页读取。十局块编号关联当前的历史窗口，成员变更时重新查询报告。

## 联调验收

先在隔离测试中跑通工具发现、群范围、数字和引用，再到测试群验收实际回复。优先验证「昨晚五排几把」「那场 9:4 后发生了什么」「首杀后五秒内阵亡的回合」「之前的补枪建议」。核对未绑定、同名、缺日期、混版本 Rating、越权、旧引用、分页和重连。Bot 侧可沿用当前查询适配器作为按群回退路径。部署此子进程与网页、解析 worker 和正式 AI 报告使用不同入口。
