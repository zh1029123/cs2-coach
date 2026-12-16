# Agent 接管指南

本指南说明如何从仓库恢复上下文，不需要上一位 Agent 的聊天记录。
长期约束在 [AGENTS.md](../AGENTS.md) 与 [项目规则](project-rules.md)，有日期的进度、风险和验证结果在
[PROJECT_STATE.md](PROJECT_STATE.md)。这里的路径和命令应在对应实现变动时维护。

## 1. 第一次进入仓库

1. 确认工作目录，检查 `git status --short`、`git diff --stat`、`git log -10 --oneline`。
   已有修改和未跟踪文件也是当前上下文，不能因未提交而忽略或清理。
2. 检查祖先目录及将修改目录里的 `AGENTS.md` / `AGENTS.override.md`；不要仅依赖工具自动加载。
   再读当前状态，区分已实现、待处理、历史方案和未核验部署。
3. 沿下表找到代码、对应规则、测试和数据消费者；以实现验证文档，不以旧注释替代实现。
4. 先做只读检查和隔离测试。接管本身不需要启动 worker、回填、重新分析、迁移或重启服务。

## 2. 架构与入口

新安装按[部署说明](../deploy/README.md)操作。Docker 实例使用 `instance/.env`、`instance/data/`，原生启动使用 `instance/native/` 下同名文件和目录。旧实例沿用项目根目录的 `.env` 和 `data/`，参见[原生运维](operations.md)及[服务部署](../deploy/operations.md)。所有安装使用[同一公开仓库](public-release.md)的代码和通用游戏素材，日常只推送一次，按需导出的本地 ZIP 不需要同步。

| 职责 | 主要文件 | 修改时关注 |
| --- | --- | --- |
| CLI / 包入口 | `pyproject.toml` → `cs2_coach.cli:main` | parse、serve、worker、pull、analyze、restore-analysis 的副作用不同 |
| 首次配置与名单 | `team.py`、`inputs.py`、`identities.py`、`web.py`、`static/settings.js` | 站点展示、名单及昵称分开保存，版本校验、锁、备份与旧名单兼容 |
| 输入与解析 | `inputs.py`、`parser.py`、`analysis.py`、`parser_diagnostics.py`、`pipeline.py` | ZIP/CSV 校验、实体编号、终场校验、独立运行目录 |
| 指标与评分 | `features.py`、`scores.py`、`cs2_rating.py`、`splits.py`、`weapons.py` | 核对基础 ADR 与交战期的范围、分母、空值和版本。[本地 Rating 校准及离线复算](cs2-rating.md) |
| 位置与配合 | `spatial_roles.py`、`engagement_roles.py`、`coordination.py`、`roles.py` | 同队证据；不推断指挥、沟通或地图战术 |
| 地图与道具 | `heatmap.py`、`utility_traces.py`、`static/map-view.js` | 本地点位、道具轨迹及有限敌人单帧例外，不进 AI |
| 单场 AI | `ai_features.py`、`coach.py`、`playstyle_input.py`、`analysis_prompts.py`、`analysis_review.py` | 白名单 → 每人证据导航/回合概览 → 共享提示词 → Schema/引用/新版质量校验；见 [AI复盘质量](ai-analysis.md) |
| GPT API与请求持久化 | `openai_api.py`、`report_schema.py`、`ai_runtime.py`、`reporting.py` | 请求前存盘、恢复成功尝试、未知请求不重发、费用与重试次数 |
| 任务与存储 | `service.py`、`storage.py`、`inbox.py` | 文件状态机、跨进程锁、原子替换、上传去重；没有数据库队列 |
| 跨场与身份 | `identities.py`、`blocks.py`、`crossmatch.py` | 实际账号与合并身份分离、十局冻结、窗口成员一致 |
| Web 与展示 | `web.py`、`read_cache.py`、`presentation.py`、`steam_profiles.py`、`cosmetics.py` | API 白名单、文件变更监听、列表与队伍汇总共享读取、素材抓取边界 |
| 前端 | `static/index.html`、`app.js`、`navigation.js`、`player-stats.js`、`cross-report.js`、`boot.js`、`app.css` | 原生脚本，无 npm 构建步骤；导航状态与按需加载 |
| 可选分析与平台 | `experiments.py`、`codex_cli.py`、`perfectworld.py` | 试跑单独版本；平台评分默认关闭，不是默认流程前置条件 |
| 同机 Bot 查询 | `mcp_server.py`、`mcp_store.py`、`mcp_stats.py`、`mcp_evidence.py`、`mcp_*_insights.py` | stdio、启动授权范围、统计、复盘、报告与卡片，见 [MCP 联调](mcp-integration.md) |
| 运维与验证 | `deploy/`、`scripts/`、`tests/`、`vendor/demoparser2/` | 部署模板不等于已部署；维护脚本参数和锁不完全一致 |

上表中的 Python 和静态路径均相对 `src/cs2_coach/`。`data/` 为运行数据，`docs/` 为可提交知识。
源码发行包按 `pyproject.toml` 的目录清单打包，包含 vendored 解析器和部署模板。本机运行数据、缓存和配置目录保留在源码包之外。
完整流程为：上传/放入 Demo → `Service.scan/ingest` → 持锁解析与校验 → 每人 AI 报告 → 冻结结论/十局块与跨场报告。
Web GET 读取已有结果；允许的写接口只入队或执行上传/名单操作，不能因查看页面发送 AI。
网页选手列表使用 `/api/players/index`，个人页读取 `/api/players/{sid}`。原 `/api/players` 兼容批量客户端。Linux 优先用 inotify 监视相关文件。监听不可用时按依赖文件指纹复验。首页同时请求比赛列表和队伍汇总，两者共享同一次归档读取。

## 3. 数据契约与历史读取

### 标识和玩家

- 比赛 ID 是解包后 Demo 内容 SHA-256；上传收据使用来源文件 SHA-256，ZIP 哈希与 Demo 哈希不可混用。
- `parsed/<比赛ID>/<run_id>/` 每次解析新建；任务的 `parsed` 字段才是当前选用路径，不能简单取最新目录。
- SteamID64 在 CSV、JSON、Parquet 中均为字符串。`analysis.discover_roster` 用首个正式回合的名单命中选择一方，
  提取该方全队；命中两边时选人数更多的一边，平票按当前实现选择队号较小的一边。
- `roster.json`（当前 schema 3）含 `known_steamids`、`analyzed_steamids`、`team_num`、`players[].tracked`。
  `players.json` 是列表，含 `steamid/name/demo_names/status/tracked`、K/D/A、回合数、伤害、ADR、`rws/local_rating/rating_pro`。
  解析玩家状态与任务报告状态不同：`tracked=false` 的队友可在解析中为 `present`，但任务中为 `teammate`。
- `reference/identities.json` 的 `aliases` 是“实际别名账号 → 代表本人账号”。读时合并；每场取报告仍用实际账号。
  变更映射会影响聚合身份和十局成员，不能只改前端标签，也不能改写旧解析与报告的账号。

### 解析结果

| 文件 | 契约/用途 |
| --- | --- |
| `match.json` | 地图、双方比分、正式回合边界；顶层 schema 1 |
| `players.json`、`roster.json` | 本场队伍统计与名单快照；不存在全项目固定五人假设 |
| `player_rounds.parquet`、`player_snapshots.parquet` | 目标队逐回合统计与快照 |
| `events/*.parquet` | 与目标队有关的事件和必要背景；BOT 生命/计分证据为可空追加字段，旧表可缺列；可能含对手身份作为事件参与者，不是对手个人统计 |
| `shots.parquet`、`shooting_movement.parquet` | 射击与局部移动窗口，不是完整全场移动轨迹 |
| `coaching_features.json` | `players`、`policy`、`coverage`；指标值、分子分母与证据，含本地武器数据 |
| `ai_input.json` | 解析阶段准备的分析源数据，经过特征白名单；不是最终实际发送的每人请求 |
| `spatial_roles_v2.json`、`role_positions_v2.parquet`、`engagement_roles_v1.json`、`coordination_v1.json` | 同队位置与配合证据 |
| `heatmap_v1.json`、`utility_v1.json` | 本地地图侧车；道具只处理名单内投掷者，允许的敌人单帧位置例外见项目规则第 5 节 |
| `reference.json`、`validation.json`、`examples.json` | 参考材料、校验与事件样例 |
| `manifest.json` | 成功完成标记、来源哈希、依赖与实现哈希、口径、耗时、校验状态；完成不等于无统计差异 |
| `parser_compatibility.json` | `demo_compat_v2`自动兼容规则/次数/版本；manifest兼容字段不替代终场校验 |
| `failure.json`、`*_failure.json` | 主流程/可选侧车失败；主流程新增diagnostics分类与阶段，服务任务含parse_failure；侧车失败不一定阻断基础解析 |

没有完整 manifest 的目录不能当成成功结果；空事件表可能不生成 Parquet 文件，不能假定所有侧车都存在。
`Service.cached` 当前检查名单策略、parser 版本、基础口径与 AI 输入文件，**不以全部实现哈希判定缓存失效**。
当前主特征与单场模型输入均保存 Demo 摘要和解析运行名。维护、恢复和读模型复核显式来源；历史文件缺少新字段时沿用已有校验。已保存的报告、独立地图侧车和冻结块按各自来源读取。

改特征算法时需明确处理旧格式与回填范围，不能认为重启就会刷新历史数据。

### AI、报告和跨场追踪

- `reports/<比赛ID>/<解析run>/validation.md` 和 `features.md` 是本地校验报告，不是 AI 报告。
- 单场 AI 在 `reports/<比赛ID>/ai/<analysis_id>/<实际SteamID>/`：`input.json`、`result.json`、
  `attempts/<n>-input.json`、`attempts/<n>.json` 及可选 `manual_retry.json`。
  `coach.evidence_input` 使用当前规则装配个人证据，旧 `ai_input.json` 的提示文本不等于当前请求内容。
- 新试跑在 `experiments/<run-id>/inputs/<比赛ID>/<SteamID>.json` 冻结有效个人输入及哈希；
  未完成试跑不能在提示词版本变化后继续混跑，需新 run-id。已完成历史结果继续复用/发布。
  CLI `analyze --match-file <本地清单>` 支持固定批量对象；旧 `--match` 用法保持兼容。
- 新生产使用 OpenAI Responses API 的 `gpt-6.2-sol / medium`。请求用精简副本，本地输入保留追溯信息；
  费用按USD与旧CNY分开，缺usage为未知。配置与版本见 [AI复盘质量](ai-analysis.md)。
- 输出结构由 `coach.CoachReport` 定义：总结、优点、改进、回合案例、行动、限制和可选配合分析；新版区分事实与解释并通过发现ID关联行动。
  `result.json` 外层保存状态、模型、提示词版本、来源、证据、用量与费用；通过格式校验不证明文字推断正确。
- 当前展示报告由任务及玩家的 `analysis_id` 选择，玩家级覆盖优先；新试跑不能覆盖旧版本。
  发布/恢复入口与实验文件见 [analysis-experiments.md](analysis-experiments.md)。
- 长期追踪由 `scores.py` 聚合、前端趋势和 `blocks.py` 十局块组成；`blocks/<合并身份>/block-NNN.json`
  冻结统计、成员、版本、指纹。指纹包含统计版本、块号和比赛 ID；新快照为 v7，指纹及成员匹配的 v3 至 v6 快照继续使用原值和原版本。
- `reports/<合并身份>/cross/<window_id>/` 保存跨场输入、请求日志和结果。窗口固定十局，
  比赛完成时写入待处理标记。不同场次的个人报告和多个玩家的十局报告共用请求池，单场优先使用空闲槽位，十局在窗口边界让位。默认窗口版本与提示词版本分离，提示词升级后继续使用原窗口的报告和尝试记录。
  `/api/players` 的 `crossmatch` 先匹配当前完整十局块的有序成员，选有成功报告的最新块，再取该块最近完成的版本。
  成员已变化的旧窗口不再作为当前汇总展示，但文件保留；旧输入仍带提示。目录文件数不是当前有效窗口数。

## 4. data 目录哪些可以改

所有本地数据默认保留。下表描述授权维护时的边界，不授权接管时主动改写数据。

| 路径 | 处理边界 |
| --- | --- |
| `demos/`、`demos/extracted/` | 校验通过的已完成比赛保留一份可回放 DEM，满 30 天清理。范围和校验见 [保留规则](project-rules.md#本机-demo-保留规则) |
| `parsed/`、`reports/` | 保留全部版本、失败记录、请求输入与响应；修复派生文件须先备份并记录版本和范围，不批量覆盖历史报告 |
| `blocks/`、任务中的 `slump` | 冻结历史；仅通过明确的迁移/回填处理，不在页面请求里重新算结论 |
| `reference/` | 名单、身份、真实比赛日期及参考 CSV 是用户输入；可按需求维护，不重建为样例；名单写入用已有锁和原子替换 |
| `roster.json` | 旧版兼容文件；CSV 存在时优先 CSV，不是永久固定五人名单 |
| `service/matches/`、`uploads/`、`intent/`、`incoming/`、`history/`、`recovery/` | 任务、去重收据、进度和恢复依据；不是可随手删除的日志，删除可能导致重复解析或收费 |
| `service/worker.lock`、`service/locks/`、`incoming/cloud-pull.lock`、名单锁 | 文件存在不表示锁被占用；以 flock 为准，不能删除后重建来“解锁” |
| `archive/`、`experiments/` | 备份、旧版本、试跑输入/输出和发布恢复记录；与正式报告同样保留 |
| `avatars/`、`cosmetics/` | worker 维护本地素材。`cosmetics/.refresh.json` 记录跨账号的下次请求时间和连续限流次数。失败保留旧素材，页面不访问 Steam |
| `deploy/` | 本机部署配置，可能含凭据，不输出全文、不提交 |
| `platform/`（启用时） | 可选平台评分的筛选结果；保留来源与版本，默认关闭，不为接管主动启用 |
| `logs/` | 保留历史排障日志；服务主要输出到 systemd journal，心跳在 `service/` |
| `db/` | 当前预留，无已接入数据库和迁移体系；发现未知 DB 先保留，不初始化/重建 |
| `exchange/`、其他未知目录 | 本地交换材料和工具等；先核实用途，不能当临时垃圾清理 |

云中转副本只在本机校验落地或有去重收据并成功确认后清除；未完成上传受 TTL 管理，ready/duplicate 等待确认、merging 保留分片恢复。这是云端暂存机制，
不适用于本机原件。`data/archive/` 备份仍在同一机器，不能替代离机备份；当前没有自动备份体系。
参考文件格式见 [data/README.md](../data/README.md)，秘密配置仅参考 `.env.example` 的变量名。

本机正式分析使用 OpenAI Responses API、`gpt-6.2-sol / medium`、共享 8 路。配置见 [AI分析](ai-analysis.md#正式后台分析)。
`ai_runtime.py`负责provider与共享请求槽位。后台与批量命令遵守原比赛锁，切换不重跑成功历史；
已有请求按日志保留模型与端点，配置缺省兼容 DeepSeek。
Codex变量与660秒停止超时仅为历史兼容；维护前核对在途请求，不能删除锁或强行中断未知收费请求。
当前解析器为 `demoparser2 0.42.0+coach.3`，基础统计口径 1.3.0，特征口径 1.6.0。评分口径与历史数据复核见[评分核对记录](score-audit.md)。更换 wheel 前正常停止 worker，完成高实体编号、BOT 及终场校验后恢复。历史运行保留各自的清单与版本。见 [解析兼容](parser-compatibility.md)。

## 5. 环境、运行和验证

运行平台为 Linux x86_64 / glibc 2.34+，Python 3.12+；`.python-version`、`pyproject.toml`、`uv.lock`
及 vendor wheel 共同限定环境。安装命令 `uv sync --locked` 会改变虚拟环境，在正在运行的服务环境执行前应考虑影响。
环境已具备时无需为了接管重新同步。没有独立 requirements.txt、前端包管理或已配置 CI 流水线。

在项目根目录：

```bash
# 现有环境的帮助与测试（不启动服务）
.venv/bin/cs2-coach --help
.venv/bin/python -m pytest -q -rs
# 标准测试入口
uv run --locked pytest
# 查看正在运行的本机服务；只读
systemctl is-active cs2-coach.service cs2-coach-worker.service cs2-coach-pull.service cs2-coach-tunnel-keepalive.timer
curl --fail --max-time 10 http://127.0.0.1:8000/api/status
```

需要另起本地查看实例时，使用空闲端口和 `--no-worker`：

```bash
.venv/bin/cs2-coach serve --host 127.0.0.1 --port 8001 --no-worker
```

这仅关闭后台处理，**不会移除口令保护的写路由**；不要在核验时操作上传、加入名单或重试。
普通 `serve` 默认启动 worker，会扫描默认 `data/demos/` 并可能收费；`worker`、`pull`、`analyze`
也都不是只读命令。真实服务命令及部署证据见当前状态与[服务部署](../deploy/operations.md)。

解析排障用独立、未被 worker 扫描的输出目录：

```bash
uv run --locked cs2-coach parse <真实Demo路径> --steamid-csv <真实名单CSV> --data-dir <独立输出目录>
```

`parse` 只解析但会落盘；参考 CSV 可用 `--reference-csv`。返回码 0=无未解释差异，1=失败，2=已保存但有差异。
私有集成测试用 pytest 的临时目录，不写生产 `data/`：

```bash
uv run --locked pytest tests/test_integration.py --demo <Demo或ZIP> --seed-csv <名单CSV> --reference-csv <参考CSV>
uv run --locked pytest tests/test_parser_compatibility.py --compat-demo <高实体编号Demo或ZIP>
```

普通全量测试会跳过这两个私有测试。前者含五人及参考数值断言，需提供匹配的样本，不能随便选文件宣称验证通过。
后者要求首回合真实含 >2047 的玩家实体编号。Python 测试使用临时目录及模拟 AI/HTTP，不能替代真实付费链路验收。

浏览器回归在 `tests/browser/navigation.cjs`，需外部 Node、Puppeteer、Chromium 和已有数据服务：

```bash
COACH_TEST_URL=http://127.0.0.1:8000 NODE_PATH=<包含puppeteer的node_modules目录> node tests/browser/navigation.cjs
```

脚本要求至少一名玩家有两个完整十局块及道具点位；它不由 pytest 运行，相关 Node 依赖未在仓库锁定。
前端变动时按 [navigation.md](navigation.md) 检查导航、手机宽度及返回状态。

## 6. 维护脚本不是统一的预览接口

运行前读脚本源码确认参数、锁、备份和是否发请求，不要以 `backfill` 名称推断安全性。

| 脚本 | 当前副作用 |
| --- | --- |
| `backfill_blocks.py` | 无参数即补写冻结块，持 worker 和成员比赛锁。`--force` 覆盖前备份冻结目录 |
| `backfill_coordination.py` | 默认只预览；`--apply` 写入，`--apply --force` 备份到 archive 后重算；持 worker 与比赛锁，锁内重读当前解析路径 |
| `backfill_spatial_roles.py`、`backfill_engagement_roles.py` | 默认只预览，支持 `--help`、`--data-dir`、`--apply`；仅显式 apply 才持 worker/比赛锁补写。空间回填替换残留位置表前先备份 |
| `backfill_local_rating.py`、`backfill_slump.py`、`backfill_sniper.py`、`backfill_splits.py`、`backfill_weapons.py`、`backfill_heatmap.py`、`backfill_utility.py` | 默认预览。写入时在 worker 与比赛锁内核对任务所选运行，替换已有内容前备份。缺少所需的回合、双方事件或原录像时返回跳过原因 |
| `backfill_crossmatch.py`、`repair_crossmatch_reports.py` | 默认列出候选。`--apply` 按确切十场成员沿用现有通道、窗口锁和请求日志，可能实际收费 |
| `backfill_suspicious.py` | 已关闭实验的维护脚本，不代表产品功能已启用，不主动运行 |

雷达导出采用 overview 指定的材质与楼层；本地底图只使用任务所选且 Demo 摘要一致的解析。两个地图工具默认预览；转换 WebP 的隔离环境需要 Pillow，可用 `uv run --locked --with pillow python scripts/extract_map_radars.py --help` 查看参数。

生产回填前协调 worker 停止、核对锁与备份，完成后记录恢复步骤和测试；已有脚本保护不完整时不要绕过全局规则。
迁移涉及选择新解析/报告时，保留旧指针与版本，不凭“最新目录”替代显式选择。

## 7. 每次结束时留下什么

只更新发生变化的信息：`PROJECT_STATE.md` 写清日期、基线、完成/未完成、已知问题、实际测试、部署是否变更及下一步；
长期规则回到项目规则，指标定义回到模块文档，复杂决策/修复证据使用带日期的记录并链接。
中断中的工作说明已改文件、复现步骤、剩余动作和是否存在未完成请求；没有进行中的任务就明确写“无”。
不得把测试计划写成测试通过，或把仓库修改写成已经部署。未提交工作应提醒下一位 Agent 先读 diff。
修改完成并验证通过后，按 [AGENTS.md](../AGENTS.md) 自动提交本次改动，执行历史隐私扫描和人工复核，再推送并核对远端提交号。
