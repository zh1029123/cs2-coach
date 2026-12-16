# 原生工作目录与历史运维说明

以下内容保留既有 systemd 实例的命令与历史验收背景。新安装请使用[首页](../README.md)及[部署指南](../deploy/README.md)。旧实例继续使用原工作目录和独立的 worker，勿在同一数据目录重复启动。历史说明如与[项目规则](project-rules.md)不一致，以现行规则为准。

## Agent 接管

新接手先读 [AGENTS.md](../AGENTS.md)、[当前状态](PROJECT_STATE.md) 和 [接管指南](agent-handoff.md)。
当前状态集中记录未提交工作、已知问题、实际测试与部署核验；历史阶段方案不作为当前功能限制。

## 使用

在项目根目录运行，使用 Python 3.12+ 和 uv：

解析服务部署于 Linux x86_64（glibc 2.34+）。当前锁定了修复高实体编号问题的
demoparser2 兼容构建，源码补丁、许可证和复现方式见
[vendor/demoparser2](../vendor/demoparser2/README.md)。不要直接换回 PyPI 0.42.0。

```bash
uv sync --locked
uv run --locked cs2-coach parse data/demos/match.zip --steamid-csv data/reference/steamid.csv --reference-csv data/reference/stats.csv
```

以上为示例文件名。名单 CSV（`steamid` 列）可写 1~N 个账号：每场比赛以名单命中的那一方建立名单，**同队所有玩家都会提取**（包括名单外的队友），但 **AI 只分析名单内的账号**——名单外队友在比赛页显示数据并标注"队友 · 不做 AI 分析"。不建立对手个人统计；必要事件背景及道具影响的有限单帧位置例外见 [项目规则](project-rules.md)。本场没出现的名单玩家不进入本场名单。战绩 CSV 按去除首尾空白后的昵称匹配；改名或重复昵称时，可增加 `steamid` 列进行精确匹配。

成功后生成 `data/roster.json`。后续比赛可直接运行：

```bash
uv run --locked cs2-coach parse data/demos/another.dem
```

后续沿用同一份名单逐场提取；比赛中途离场的名单玩家仍标记 `absent`，不自动替换。`--reference-csv` 可选；不提供就只做 Demo 内部校验。`--data-dir` 可以指定独立数据根目录（也将使用该目录自己的名单）。

退出码：`0` 表示流程完成且没有未解释的数值差异，`1` 表示输入或解析校验无法完成，`2` 表示已保存结果但存在统计差异。ADR 的整数取整关系仍需更多样本确认，退出码 0 不代表官方评分公式已经复现。

默认 uv 缓存不可写时，在 uv 命令前加 `UV_CACHE_DIR=.uv-cache`，或使用 `uv --cache-dir .uv-cache ...`。缓存与虚拟环境均不提交 Git。

## 输出

每次运行按 **Demo SHA-256 / 独立运行编号** 保存结果，不覆盖历史版本。

| 路径 | 用途 |
| --- | --- |
| `src/cs2_coach/inputs.py` | CSV、SteamID 与 ZIP 输入检查，保留原件 |
| `src/cs2_coach/parser.py` | demoparser2 接口适配 |
| `src/cs2_coach/analysis.py` | 回合、名单、伤害与统计口径 |
| `src/cs2_coach/features.py` | 射击、移动代理、补枪、残局、KAST、道具与经济指标 |
| `src/cs2_coach/pipeline.py` | 流程编排、结构化数据与报告保存 |
| `src/cs2_coach/cli.py` | 本地命令入口 |
| `tests/` | 合成边界测试及可选私有 Demo 集成测试 |
| `docs/first-stage.md` | 第一阶段历史验收；当前范围见 `docs/PROJECT_STATE.md` |
| `data/demos/` | 原始 ZIP/Demo；ZIP 解压副本在 `extracted/` 下按 ZIP 哈希保存 |
| `data/reference/` | 用户提供的 SteamID、同场完美战绩 |
| `data/roster.json` | 旧版名单存档（仅兼容读取目标 SteamID） |
| `data/parsed/<hash>/<run>/` | 比赛、五人统计、事件、名单快照、校验及运行信息 |
| `data/reports/<hash>/<run>/validation.md` | 可直接阅读的统计对照报告 |
| `data/reports/<hash>/<run>/features.md` | 新增个人指标、样本数与口径说明 |
| `data/db/`、`data/logs/` | 数据库尚未接入；logs 保留历史日志，服务主要输出到 systemd journal |

结构化输出包括 `match.json`、`players.json`、`roster.json`、`reference.json`、`validation.json`、`examples.json`、`manifest.json`，以及 `player_rounds.parquet`、`player_snapshots.parquet` 和 `events/*.parquet`。为本场选中一方的全队保存个人统计，AI 仅分析名单内账号；对手仅保留必要事件背景。SteamID 在 JSON 和 Parquet 中均为字符串。

新增 `coaching_features.json` 保存分析指标和证据，`ai_input.json` 汇集比赛信息、基础数据和指标，供云端分析使用（单独运行 parse 不会发送，worker 或未加 `--no-worker` 的 serve 才会自动分析）。`shots.parquet` 保存逐次开火的命中与移动信息，`shooting_movement.parquet` 保存射击前局部窗口中的位置、视角、状态和推导速度，不是整场完整轨迹。

所有比例保留分子、分母。无样本或证据不足时为 null。急停用步枪首发时的移动状态估计，补枪分别报告补枪击杀占比和死亡被补枪率。页面的[本地 Rating](cs2-rating.md) 按 CS2 公开单图评分校准，在交战期数据和评分 KAST 之外，结合多杀回合及可核实的首杀净值、残局胜利和被补枪次数。结果随附公式、输入、构成与局限。独立 KAST 仍统计失利存活。个人爆头率与计分板击杀使用相同范围。详见[个人指标说明](coaching-features.md)和[公式核对记录](score-audit.md)。

玩家卡片与选手历史以该 Rating 为主指标：≥1 显示绿色、<1 显示红色。选手历史里，获胜比赛中本地经典 RWS 最高的目标玩家标记 `MVP`；平局或失利的比赛不评 MVP（并列最高时同记）。AI 输入同样以本地 Rating 为主要表现指标，配合 RWS、ADR、KDA、单场配合数据与阵营／手枪局分项等证据解释，提示词版本以 `coach.PROMPT_VERSION` 为准。指标加入前完成的解析结果可用 `uv run --locked python scripts/backfill_local_rating.py`（默认只预览，加 `--apply` 写入并把原文件备份到 `data/archive/`）补录，不重新解析、不影响已有 AI 报告。

选手历史里还会出现红色的「蛆」标志：纯本地代码判断该场相对**玩家自己**的历史表现是否明显失常（评级权重 0.5 + RWS 0.25 + ADR 0.25 的稳健 z 综合分 ≤ -0.7 且评级 z ≤ -0.6，历史 ≥ 6 场、正式回合 ≥ 10），每场最多一个、与输赢无关，不调用 AI。**每场在完成时按当时的生涯数据算一次并固定在比赛记录里**，之后新增比赛不会改写已有标志；历史比赛用 `uv run --locked python scripts/backfill_slump.py`（默认只预览，加 `--apply` 写入并备份）补算冻结：按导入时间逐把算，前六把用现在的全部数据，第七把起只用这把之前的数据。口径、阈值标定和限制见 [docs/coaching-features.md](coaching-features.md)，接口字段为 `slump`。

个人页面顶部还有一块跨场聚合：场数、胜率、场均 Rating、场均 RWS、ADR（总伤害/总回合）、K/D、爆头率、残局胜率、场均首杀、1v1～1v5 各自的残局赢下个数、2～5 杀的多杀回合数，以及**狙击数据**（场均狙击击杀、狙击击杀占比、狙击命中率、场均狙击首杀、用狙场次）与**道具数据**（场均投掷物、致盲敌人与致盲总时长、闪光助攻、道具伤害）。全部由已保存的解析数据算出，分子分母与聚合口径随接口返回，缺失时为 null。手枪局、CT 方、T 方、常规局、复赛的分项只在后台计算并作为 AI 输入（口径见 docs/coaching-features.md），页面上不单列这些数据。

个人页还有**个人趋势**（Rating／ADR／RWS 可切换的逐场曲线 + 最近十场有效均值，点数据点直达该场报告）与**跨场汇总**（每打满 10 局由后台自动生成一次，含反复出现的问题、已改善项与下一阶段观察点，页面只读、不提供手动生成，见 docs/crossmatch.md）。单场报告顶部有章节导航，手机横向滑动。

这块总数据的下面还有**十局战绩**：同一套口径按真实比赛时间每 10 场切成一块（1–10、11–20……），纯本地计算、不调用 AI；只有打满 10 场的块才展示，可以任选两块看差值方向，块内每场标出 Rating（≥1 绿、<1 红）与 MVP／蛆。块在补齐第 10 场时补写冻结记录到 `data/blocks/<身份>/`（已冻结的不重写），历史补写用 `uv run --locked python scripts/backfill_blocks.py`。口径见 [docs/coaching-features.md](coaching-features.md)。

每次解析还会写一份**单场队友配合**侧车 `coordination_v1.json`：目标玩家 × 每名同队队友的补枪机会与成功、闪光助攻与闪后跟进、双人残局、成对进场、同目标集火、同步推进、反打、道具后跟进与经济同步，全部来自已保存的逐秒位置与事件，纯本地计算。历史解析结果用 `uv run --locked python scripts/backfill_coordination.py --apply` 补算（不加 `--apply` 只预览；覆盖旧侧车须再加 `--force`，写入前自动备份）。页面**不列出这些原始数据**：它们作为 `evidence.coord_mate_*` 注入 AI 输入，由 AI 写成单场报告里的「配合分析」（提示词版本以 `coach.PROMPT_VERSION` 为准，报告正文只用中文说法和回合号，不出现证据编号或字段名，每项只引用 1~2 条最直接证据）。敌人位置没有保存，交叉火力夹角一律为 null，同目标集火不当作交叉火力；配合数据不评价固定分工、指挥或默契，口径与限制见 [docs/coaching-features.md](coaching-features.md)。

聚合数值统一按四档着色：低（红）／偏低（黄）／正常（绿）／高（紫），阈值集中在 `scores.py` 的 `TONE_RULES` 并随接口返回，参考社区与 HLTV 常见水平，仅用于展示分档，不是平台官方评级。

比赛记录页顶部的队伍战绩（`/api/summary`）展示的总场数、胜负平、胜率与各地图场数/胜率，**只统计名单内五名玩家同队的比赛（五排）**：每队最多五人，跟踪到 5 人即为五排，胜负按这一方的比分判定，平局单列并计入胜率分母。名单不足五人、无法判定比分的比赛不计入，被排除的场次数由接口的 `skipped_matches` 返回；口径文本随接口返回（`rule`）。

同一个人的多个 Steam 账号在 `data/reference/identities.json` 中合并（`{"aliases": {"别名SteamID": "本人SteamID"}}`）：选手页与统计按合并后的身份聚合，只显示本人账号的昵称、头像与素材；每场比赛仍用当时实际使用的账号读取报告，原始 Demo 数据、事件与 AI 报告都不改写，以后新增比赛命中映射时自动合并。文件缺失或条目非法时按未合并处理。

`manifest.json` 包含源文件哈希、依赖版本、实现文件哈希、统计口径、耗时和事件数量。失败运行保存 `failure.json`（进入解析输出阶段之后）；不能把没有成功 manifest 的目录当作完成结果。

## 验证

```bash
uv run --locked pytest
```

默认跳过私有 Demo 集成测试。使用本地材料进行完整测试：

```bash
uv run --locked pytest tests --demo data/demos/match.zip --seed-csv data/reference/steamid.csv --reference-csv data/reference/stats.csv
```

集成测试在临时数据目录运行，验证统计、计分板、Parquet 结果和重复运行不覆盖历史，不改项目的固定名单。真实 Demo、名单和战绩均不提交 Git。

原始材料和历史结果长期保留，当前未实现自动备份或清理。输入格式详见 [data/README.md](../data/README.md)。

## 手机查看与自动分析

在项目根目录的 `.env` 填入 `DEEPSEEK_API_KEY`，模型为 `DEEPSEEK_MODEL=deepseek-flash`。模板见 `.env.example`，真实密钥仅保存在本地。

```bash
uv run --cache-dir .uv-cache --locked --offline cs2-coach serve --host 127.0.0.1 --port 8001 --no-worker
```

上面命令在空闲端口启动本地查看实例，不启动 worker；现有生产服务不必重复启动。
手机连接同一局域网时，使用既有服务 `http://服务器局域网IP:8000`。
不带 `--no-worker` 的 `serve` 会扫描默认数据目录并可能调用收费分析，仅在明确需要后台处理时使用。页面包含比赛列表、五人数据、个人单局评价、优缺点、回合案例、训练建议和个人历史比赛。刷新页面只读取已保存结果，不触发收费请求。当前支持局域网与已配置的公网只读访问；上传、加入名单和既有重试操作使用管理口令。部署入口与限制见 [deploy/README.md](../deploy/operations.md)。

页面按省流量方式加载：接口与静态资源启用 gzip，列表接口只返回页面用到的字段，并带 ETag——数据没变化时轮询返回 304（几十字节）。轮询间隔自适应（有比赛在解析/分析时 8 秒，其余 45 秒），页面切到后台时暂停、切回来立即刷新。选手页先显示静态头像与头像框（几十 KB），动态素材在后台加载完成后再替换，动画效果保持不变。

比赛详情页里，名单外队友只显示昵称与数据（不抓 Steam 头像/头像框/背景），并带一个「添加玩家至常驻名单」按钮：点击后会先要求确认（提示会产生一次 API 费用），确认后输入管理口令（`.env` 的 `COACH_ADMIN_TOKEN`，只需输入一次，保存在本机浏览器），随后该 SteamID 写入 `data/reference/steamid.csv`，并为这一场补一份 AI 报告；口令为空或错误时接口返回 401，不会改动任何数据。管理口令只保存在服务器 `.env`，不写入代码、日志或页面。

Windows 可使用 WinSCP/SFTP 将 ZIP 或 DEM 放入 `data/demos/` 顶层，也可以直接用手机页面上的「上传」（见下一节）。建议先上传为 `.part`，完整上传后再改为 `.zip` 或 `.dem`。服务等待文件大小和修改时间稳定至少 20 秒再检查；稳定时间本身不能保证网络上传已完成。相同 Demo 的 ZIP 和解压文件按 Demo 内容哈希去重。

后台流程：检查文件 → 解析并保存 → 检查关键统计差异 → 并发分析本场名单内玩家（本机 Codex 同时3人，可用 `CS2_COACH_REPORT_CONCURRENCY` 在1到8之间调整，后台与批量共享上限）→ 每人独立保存报告。报告请求等待云端响应，并发不增加费用，也不改变每份报告最多三次请求的上限；同场并发时后台不再按玩家顺序，页面按玩家状态各自更新。新比赛如需参考 CSV 校验，将 CSV 放在 `data/reference/`，与上传文件同名（仅扩展名改成 `.csv`）。已有成功解析可复用。

## Demo 上传（公网中转）

队友和手机都可以用同一个 6 位口令上传，不需要 WinSCP：

- 入口：页面底部「上传」（`#/upload`）。可一次选多个 `.zip` / `.dem`，原文件上传、不压缩；默认最多 3 个文件同时上传，每个文件单独显示进度。
- 上传后不再问处理方式：一律自动解析 + 自动分析，为名单内玩家生成报告（产生 API 费用）。上传完成不需要二次确认，流程与放进 `data/demos/` 完全一致：等文件稳定 → 解析 → 统计校验 → 分析。
- 重复判定分三层：① 选中文件时按「文件名 + 字节数」比对本机已有 Demo，命中就先提示「疑似重复」，可选择「仍然上传」或「移除」；② 分片合并完成后云中转用本机上报的来源哈希再判一次，命中就直接丢弃字节、不再回传，页面显示「重复：已跳过同步与解析」并给出原比赛链接；③ 云中转列表过期时，本机拉取前再按来源哈希兜底。命中任何一层都不会重复解析、重复分析或重复收费。
- 两条链路，页面按访问地址自动选：**局域网访问时直传本机**（分片直接写进 `data/demos/`，实测 52.8 MB 用时 0.4 秒，不经过云主机、不占公网带宽、没有第二段等待）；**公网访问时经云主机中转**（浏览器分片直传云主机 → 本机 `pull` 服务校验 SHA-256 后拉回并删除云端副本）。云主机出网带宽是硬限制（实测约 0.45 MB/s，60 MB 约 2~3 分钟），公网客户端上传后要在页面里等第二段同步完。
- 口令来自 `.env` 的 `COACH_ADMIN_TOKEN`（留空即关闭上传，页面会提示需要口令）。上传与进度接口都要求同一口令；中转端限制单文件大小、总占用、排队数量，并对连续输错口令的来源限流，文件名只接受白名单字符与 `.zip`/`.dem` 后缀。
- 中转地址来自 `.env` 的 `COACH_INBOX_URL`；留空时页面提示「云端中转未配置」。页面 CSP 只额外放行这一个地址，其它跨站连接仍然禁止。

相关进程（systemd，均已设置开机自启）：`cs2-coach.service` 只读网站、`cs2-coach-worker.service` 解析与 AI、`cs2-coach-pull.service` 拉取云中转并清理、`cs2-coach-tunnel-keepalive.timer` 保活公网映射。部署细节见 [deploy/README.md](../deploy/operations.md)。

每名玩家每份报告首次失败后最多自动重试两次，总计最多三次 API 调用；一人失败不影响其余玩家。每次请求的输入、状态、响应和费用保存在报告目录的 `attempts/` 中，次数不会因重启重置。格式校验兼容额外字段、最多6条建议及每项1～2个直接证据，但未知证据与无回合依据的案例仍会失败；输入里会明确给出 `allowed_evidence_ids` / `allowed_case_evidence_ids`，重试时还会点名上一次引错的编号，减少模型自己拼字段名导致的重复失败。DeepSeek首次使用高思考模式、最多16000输出 Token，重试关闭思考、最多8000输出 Token；Codex始终使用high与对应报告Schema。重启遇到结果未知的已发请求会标记失败，避免重复收费。当前分析方式未就绪时等待配置；Codex需CLI和ChatGPT登录，DeepSeek需API密钥。失败报告可通过口令保护的「再次尝试」增加一次机会；整场解析重试仅解析，不调用单场或跨场 AI。网站只入队，worker 持锁执行。费用按实际 token 数估算后只写入本地报告，页面不展示；DeepSeek具体金额以账单为准，Codex消耗登录账户额度且不估算人民币费用。

- `src/cs2_coach/coach.py`：DeepSeek 调用、报告格式与证据引用校验。
- `src/cs2_coach/service.py`：文件扫描、持久化任务与单 worker 执行。
- `src/cs2_coach/web.py`、`static/`：只读 API 和响应式页面。
- `data/service/`：导入记录、比赛任务状态和 worker 锁。
- `data/reports/<hash>/ai/<analysis_id>/<steamid>/`：每人发送的 `input.json` 和报告 `result.json`，包括模型、提示词版本、token 用量和来源解析版本。

AI 输出通过格式、证据 ID 和回合引用检查；这不等于自动证明所有文字推断正确。急停、命中、补枪等指标仍按各自统计口径解释。历史文件长期保留，跨场汇总仅在完整十局窗口自动生成。网站、worker、拉取服务与保活计时器都由 systemd 管理并开机自启；前台 `serve` 只用于本地调试。

## 每场名单与评分

`data/reference/steamid.csv` 保存分析名单（可多个 SteamID）。每场实际提取到的名单单独保存在解析目录的 `roster.json`（`known_steamids` 记录完整名单，`analyzed_steamids` 记录本场需要分析的人，`players` 中 `tracked` 标记是否属于名单），顶层旧 `roster.json` 仅用于兼容旧配置，不能限制新比赛的参赛玩家。

用户已确认参考 CSV 的 `rating` 列为完美 **Rating Pro**。匹配后保存来源 `user_csv`，不在当前前端展示，也不作为本地评分公式校验。缺失时保留 null 与原因。可选完美接口适配已存在于 `perfectworld.py`，默认关闭；本项目没有可准确复现 Rating Pro / HLTV 3.0 的公开模型，不用旧版或近似算法冒充。

新解析的 RWS 使用 `classic_local_v4`。正式回合内胜方按有效敌伤分配 100 分，爆炸/拆包获胜时目标玩家获 30 分、其余 70 分按敌伤分配；败方 0 分，按全部参赛回合平均。不含队伤、过量伤害或判胜后伤害；零伤害胜局或缺失目标事件时标记不可用，保留逐回合原因。此口径不保证等于完美 RWS。

旧比赛重解析后保留原始解析和 AI 报告，旧报告明确标记过期；补入的新队友不自动触发历史补分析。新上传比赛仍自动解析和分析。相关任务旧状态存于 `data/service/history/`，未经明确安排不重发旧比赛请求。

## 完美平台 API 评分

启用 `PERFECTWORLD_ENABLED=1` 后，服务在 AI 调用之前读取完美战绩列表的 `pwRating`，与普通 `rating` 区分。`.env` 中填写自己账号的 `PERFECTWORLD_TOKEN`、与 Token 对应的 `PERFECTWORLD_STEAM_ID`；不要提交这些值。`PERFECTWORLD_APP_VERSION` 可按实际客户端请求头配置。

适配依据为非官方接口记录：https://github.com/Redamancy520/PerfectWorld-API-Collection/blob/master/docs/data/matchlist.md 。尚未完成带真实登录授权的端到端验证。原始平台文件名用于提取 `PVP@比赛ID`，随后必须匹配玩家 SteamID、K/D/A、比分；已有 CSV Rating Pro 也参与口径核对。单人最多查最近 500 场，不按昵称或相似战绩猜测比赛。

评分单独保存在 `data/platform/<hash>/<analysis_id>.json`，来源和字段随 AI 输入保存。缺少授权时显示“等待平台授权”，填写后自动继续；接口拒绝、找不到比赛或数据不匹配则停止，不自动重试或调用 AI。只保存筛选后的评分，不保存登录响应、Token、原始请求头。

前端展示本地 Rating 与经典 RWS。默认 `PERFECTWORLD_ENABLED=0`，无需完美 Token 即可自动分析。默认 AI 输入包含本地评分，已有平台 Rating Pro 只保留在归档中。

## 比赛时间和玩家头像

页面只在有真实/已确认比赛时间时展示日期（Asia/Shanghai 格式，不标“北京时间”），并按比赛日期从新到旧排序；真实时间缺失时比赛列表、个人比赛列表和比赛详情都不显示时间，只有排序按用户要求回退导入时间，原始比赛时间字段保持为空；不使用 ZIP 修改时间。当前完美 Demo 只验证出游戏内相对秒数，实际日期使用 `data/reference/match_times.json` 补充：以 Demo SHA-256 或原始文件名去掉扩展名为键，值为 `{"date":"2026-09-10"}` 或 `{"started_at":"2026-09-10T20:00:00+08:00"}`。只提供日期时仅展示日期，不补造时分；未提供真实日期时按导入时间参与倒序排列。

对于 `g<数字>-<23位编号>_…` 格式的 5E CS2 DEM/ZIP，项目还会按 Asia/Shanghai 将编号前 14 位识别为比赛时间。上传时请保留这个文件名前缀。有手工记录时以手工值为准。

Steam 头像通过公开资料 XML 获取并缓存在 `data/avatars/`，后台逐个更新；每个玩家每天最多抓一次（失败或被限流也等到第二天），不在页面里触发。无法获取时显示昵称首字。网页只读取本机图片；不会修改 Demo 昵称。仅允许访问经过 SteamID、来源域名和 JPEG 格式检查的头像。

同一后台任务还会为**名单内玩家**（只取已出现在比赛里的 SteamID）抓取公开资料上的头像框与迷你资料页背景，缓存在 `data/cosmetics/<steamid>/`：头像与头像框各存"动态原版 + 静态替代"两份，迷你资料页背景存 WebM（Steam 同时提供 MP4，取较小的 WebM）。页面用 `<picture>`/`<video>` 渲染，动态素材保持动态，并按系统"减少动态效果"自动回退静态版本；视频背景上盖一层浅色遮罩保证文字可读。素材全部本地读取（`/cosmetics/<steamid>/<name>.<ext>`，只允许固定文件名与类型），网页不会触发 Steam 请求。玩家之间强制间隔 20 秒，每个玩家每天只抓一次；迷你资料页背景取不到就只保存头像与头像框，不反复重试，缺失时页面回落现有样式。新增玩家在下一次后台任务运行时自动补抓。

Steam 社区页在国内直连会超时，需要在 `.env` 里配置本地加速器/代理（`COACH_STEAM_PROXY`，例如 `http://127.0.0.1:15732`），systemd 服务不会继承 `~/.bashrc` 里的代理变量。该代理只作用于 Steam 请求，AI、云中转等其它请求仍然直连。

## 手动试跑 Codex CLI 分析

正式新报告通过 OpenAI Responses API 使用 `gpt-6.2-sol / medium`，个人与十局请求共享 8 个槽位。历史报告保留其通道、运行记录与费用状态。详见 [正式后台分析](ai-analysis.md#正式后台分析)。可单独用 `cs2-coach analyze --provider codex`
试跑本机已登录的 Codex CLI（`gpt-6.1-sol` / `high`），保存独立报告与周额度前后快照；
加 `--publish` 只切换指定比赛的展示，原报告保留，可用 `restore-analysis` 恢复。
完整命令、固定比赛清单批量重跑、恢复方法和额度测量限制见 [分析方式试跑](analysis-experiments.md)。
提示词、证据组织及报告质量规则见 [AI复盘质量](ai-analysis.md)。重新生成报告请使用新 `run-id`。

## 修复与维护

2026-09-24 的审查修复、回归结果及历史数据备份见 [修复验收记录](repair-2026-09-24.md)。
日常约束以 [项目规则](project-rules.md) 为准；旧实施方案保留作历史记录，不作为新增入口的依据。
