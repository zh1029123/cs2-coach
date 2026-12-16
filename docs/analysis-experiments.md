# 独立分析试跑

正式后台使用 OpenAI Responses API 的 GPT-6.2 Sol，已开始的各通道批次保留原配置。配置与纪律见
[正式后台分析](ai-analysis.md#正式后台分析)。本章的 `analyze` 仍是显式历史重跑入口，
新上传按正式配置自动分析，刷新不分析；没有新增公网写接口。

## GPT API 试跑

指定 `--provider openai` 可用 `gpt-6.2-sol / medium` 独立试跑，密钥从本地 `OPENAI_API_KEY` 读取。
例如`uv run --locked cs2-coach analyze --provider openai --match <完整比赛ID> --run-id api-review-001`；
不加`--publish`时仅保存独立试跑。模型/强度/端点/提示词/有效输入哈希在清单固定，变更须用新编号。
不检查Codex登录或ChatGPT额度；请求前journal、最多三次内容修正，未知不自动重发。
USD费用不混入旧CNY或额度百分比；缺用量为未知。以下Codex说明保留作为历史操作文档，不是新报告默认方式。

## 使用

本机需安装 Codex CLI 并通过 `codex login` 登录 ChatGPT。Codex 分析固定使用
`gpt-6.1-sol`、推理强度 `high`，不使用 Fast 模式；消耗该登录账户的 Codex 额度。
`--ignore-user-config` 隔离用户模型/代理商配置，但保留 CLI 登录。命令内的 `coach-openai`
连接项仍使用标准 OpenAI 身份验证与默认端点，仅用于关闭内部重试，不修改用户的 Codex 配置文件。
正式试跑前会以空输入验证 CLI 配置、检查 ChatGPT 登录，此检查不发模型请求。
模型在云端执行，本机 CLI 负责提交结构化证据，并非本地模型推理。

先用 `/api/matches` 查到完整比赛 ID。在项目根目录运行：

```bash
uv run --locked cs2-coach analyze \
  --provider codex \
  --run-id sol-high-test-01 \
  --match <完整比赛ID> \
  --match <另一场比赛ID>
```

运行结束只保存试跑结果。加 `--publish` 后，所有比赛的所有目标报告校验通过才会
切换这些比赛的展示。可在首次运行时加，也可在完成后用相同命令补加；成功报告不会重发。
`--provider deepseek` 则使用原有 DeepSeek 调用方式，在另一个独立 run-id 下保存结果。
不提供自动“最新 N 场”选择，避免后来新增比赛使同一试跑意外换了对象。

## 2026-10-02 新版复盘与批量重跑

新版单场提示词 `1.13.0`、个人输入 `coach_input_v2`，详细写作、选题与校验见
[AI复盘质量](ai-analysis.md)。重新分析必须使用**新的 run-id**，旧编号的成功报告仍复用，
不会因为提示词升级自动重发。质量升级本身未重跑历史；后续正式接入只做合成数据验收并重启后台。

大量比赛可用 `--match-file <文件>` 替代多个 `--match`，文件每行一个完整比赛 ID，
空行忽略、保留顺序，空列表/重复/不合法 ID 在请求前拒绝；两种选择方式互斥。
清单只在本地生成，不提交 Git。以下仅选择已经结束、解析与来源校验通过、有名单玩家的比赛，
写入新文件时拒绝覆盖；此步骤不调用模型：

```bash
uv run --locked python - <<'PY'
from pathlib import Path
from cs2_coach.experiments import eligible_players
from cs2_coach.service import Service, read
s = Service(Path.cwd())
selected, reports, skipped = [], 0, 0
for path in sorted((s.root / 'matches').glob('*.json')):
    job = read(path)
    if not job.get('parsed') or job['status'] not in ('complete', 'partial_failure', 'failed', 'parsed_only'):
        skipped += 1
        continue
    try:
        players = eligible_players(job)
    except (ValueError, OSError):
        skipped += 1
        continue
    selected.append(job['id'])
    reports += len(players)
if not selected:
    raise SystemExit('没有可分析的比赛')
destination = s.data / 'analysis-plans' / 'quality-20261002.txt'
destination.parent.mkdir(parents=True, exist_ok=True)
with destination.open('x', encoding='utf-8') as output:
    output.write('\n'.join(selected) + '\n')
print(f'{len(selected)} 场 / {reports} 份个人报告；跳过 {skipped} 场；清单：{destination}')
PY
```

固定清单后执行（会实际消耗 Codex 额度）：

```bash
uv run --locked cs2-coach analyze --provider codex \
  --run-id quality-20261002 --match-file data/analysis-plans/quality-20261002.txt
```

先验读少量新版报告的自然度、主题选择和建议，再用固定清单跑全量。上述命令仅保存结果；
全部目标成功后，用同一命令加 `--publish` 切换展示，不再次请求已成功报告。
这个入口只重跑**单场个人报告**，新跨场仍由 worker 按正式 provider 自动生成，历史维护脚本须显式核对配置，
不会因为单场发布而重新计算冻结标记或十局数据。

新批次在 `data/experiments/<run-id>/inputs/<match>/<sid>.json` 保存每人完整有效输入，
`experiment.json` 保存提示词/输入版本与文件哈希。断点续跑读取冻结副本，不受后来侧车变化影响；
源解析输入或冻结文件变化会拒绝继续。未完成旧版本试跑需使用原版代码续跑或另建新版 run-id，
不会悄悄混用规则。历史已完成/已发布试跑仍可读取、复用、恢复，不删除历史文件。
续跑跳过未知报告、继续未开始玩家；单份明确连接/响应流中断仅隔离该报告，继续其他玩家；不自动重发未知报告。

## 已授权批次的自动重试

2026-10-02用户明确要求本轮失败自动重试、避免整批反复停下。沿用原批次与清单，命令加
`--retry-unknown`，仅用于明确获得授权的Codex批次，可能重复消耗未知请求的额度。
授权先保存在 `experiment.json` 的 `unknown_retry_authorized_at`，同编号续跑继承；
每次请求journal附 `unknown_retry_authorized=true`，仍先落输入与状态。

含全部历史尝试每份最多3次；已手动追加的机会不把自动上限扩到4次。断流/执行结果未知/超时
在约30、60秒加0–10秒抖动后重试，重启按既有记录计算剩余次数与等待，不删除未知journal。
等待退避不占共享槽位，停止信号可中断。次数耗尽继续其他报告；认证、额度、模型不可用或异常工具调用仍停批。
默认生产和未授权批次保持未知不重发。全部成功才发布；任何耗尽报告仍会让最终状态为incomplete。
本轮私有十局计划单独保存同范围授权，使用同一持久请求函数和上限。

## 单人、并发与恢复

2026-10-02 已按用户明确指令启动全量批次 `quality-all-20261002T044603Z`：71场、250份个人报告，
使用该批次的固定清单；首次3路，用户要求提速后续跑为 `--concurrency 8 --publish`。独立systemd单元运行，聊天结束不会中止。
冻结输入、旧任务选择备份与21份完整十局后续计划在私有 `data/archive/full-reanalysis-*/`；
个人阶段全部成功发布后，独立后续单元才开始十局维护，使用新窗口版本且保留旧报告与冻结统计。
具体阶段、单元名和核验快照见 [当前状态](PROJECT_STATE.md)，启动不等于全部完成。
仅分类为 `transport` 的 Codex 未知结果保留并跳过，继续其他玩家；按新请求报告的完成顺序，
连续3份连接失败时熔断，新的成功报告清零连接失败计数，复用旧结果不影响计数。
认证、额度/限流、模型不可用、超时或无法分类的未知结果立即停批，包括等待共享槽位的任务；
已发出的请求正常收尾。未知报告不得自动重发；用户明确授权只为该报告追加一次机会。
明确续跑使用同一run-id，成功报告复用、未知报告跳过；个人全量未成功前不会切换展示。

只想量一次单人消耗（比如估额度）时，用 `--player <17 位 SteamID>` 限定玩家，可重复指定：

```bash
uv run --locked cs2-coach analyze \
  --provider codex \
  --run-id sol-high-quota-01 \
  --match <完整比赛ID> \
  --player 76561198000000001
```

默认仍是本场全部名单玩家；`--player` 只收窄到指定的人（不在本场可分析名单内会直接拒绝，
不花额度），同一 run-id 不能换玩家名单，换人必须换编号。

默认一次只跑一份报告。要让同一场的多个人同时分析，显式加 `--concurrency N`（1~8）：

```bash
uv run --locked cs2-coach analyze \
  --provider codex \
  --run-id sol-high-parallel-01 \
  --match <完整比赛ID> \
  --concurrency 3
```

并发不会额外获得额度，只是把同样的额度花得更快：官方只按额度窗口（每个 5 小时窗口的本地消息数，
周上限可能叠加）计量，没有承诺同一个账号能开几个并发会话。遇到超时或需要停批的未知故障时不再发出新请求（单份明确断流按上文隔离规则处理），
已经在飞的那几份会跑完并按人保存；没开始的玩家用同一编号再跑一次即可续上，成功报告不会重发。
CLI 默认1保持串行行为，`--concurrency` 只调整本次批次的调度；后台与CLI共享
`.env` 的 `CS2_COACH_REPORT_CONCURRENCY` 请求总上限（本机8）。例如CLI设8时，后台与CLI合计仍最多8。
并发上限修改前须结束所有分析进程并重启worker；产品provider由 `COACH_ANALYSIS_PROVIDER` 决定。

恢复展示：

```bash
uv run --locked cs2-coach restore-analysis --run-id sol-high-test-01
```

恢复的是试跑前比赛记录引用的报告版本，不删除 Codex 报告。恢复后同一 run-id 不再重新执行；
如果确实需要另一次收费分析，必须使用新编号。
如果比赛在发布后被其他操作更新，会拒绝覆盖，要求先检查记录。

## 保存与校验

- `data/experiments/<run-id>/experiment.json`：模型、强度、比赛/玩家名单、状态、每段试跑的额度快照与总 token 用量。
- `data/experiments/<run-id>/originals/`：原比赛记录完整快照。
- `data/experiments/<run-id>/published/`：发布后的比赛记录快照，用于安全恢复。
- `data/reports/<match>/ai/experiment-<run-id>/<steamid>/`：新报告、每次输入和请求状态。
- `attempts/<n>-codex/`：实际 prompt、JSON Schema、CLI 参数与执行摘要。不保存登录凭据、stderr 原文或推理正文。

复用现有成功解析，不重跑 Demo；只分析本场名单内且参赛的玩家，队友/缺席不算进度。
默认输入与 DeepSeek worker 一致，不带完美平台 Rating Pro。原始 Demo、结构化数据、
旧报告与冻结的「蛆」判定保持原样。

试跑与现有 worker、补分析接口共用比赛锁，并有 run-id 锁。请求前持久化输入、次数和状态。
每份报告最多三次调用，重试带上上一次失败原因；Codex 重试仍使用 high。
CLI 的连接自动重试关闭。超时、中断、进程异常或结果未知时停止自动重发；只有已完整收到、
但未通过格式/证据校验的回答才允许使用剩余重试次数。
Codex 在临时目录、只读模式运行，关闭 shell、联网搜索、插件及多代理等能力，
输入要求只基于提供的数据直接生成报告。输出继续经过相同的报告 Schema、证据 ID 与回合引用校验。
CLI JSONL 没有返回实际服务模型时，`returned_model` 保留 null，记录明确请求的型号与强度。

## 周额度测量

通过 Codex App Server 的只读 `account/rateLimits/read` 在试跑前后取样，
按 `windowDurationMins=10080` 识别周窗口，**不假设周额度一定叫 secondary**。
记录 `usedPercent` 的差值（百分点）与重置时间；跨重置、读数倒退或快照不可用时不计算差值。

额度是整个账户的整数百分比读数，不是精确计费明细：同期其他会话、取整和服务端统计延迟
都会影响结果。0 个百分点不代表没有消耗；不能从 token 数精确换算周额度，也不折算成 DeepSeek 费用。
每份报告另存 CLI 返回的 input/cached input/output/reasoning token（仅保存 CLI 实际提供的字段）。
缓存 token 属于输入 token 的子集，不应再次加到总输入里。

参考：[Codex 非交互模式](https://developers.openai.com/codex/noninteractive/)、
[App Server 额度接口](https://developers.openai.com/codex/app-server/#6-rate-limits-chatgpt)。

运行前确认 `CODEX_HOME` 指向已登录 ChatGPT 的那个 home；指向未登录目录时，
`analyze --provider codex` 会在预检阶段停下，`quota_snapshot()` 返回 unavailable。
长批量试跑要在独立会话里启动（例如 `setsid`），否则启动它的父进程被回收时，
已发出的请求会留下 unknown 记录、不会再自动重发。


## Bot专用只读问答入口

`python -m cs2_coach.codex_qa`接受stdin的`question/sources` JSON，返回`answer/evidence_refs/limitations`及用量状态；复用受限Codex配置，但不是`analyze`的报告实验，不落正式reports、不publish。只供已完成应用层授权的本机调用。输入256KiB上限；退出或超时结果不确定不自动重发。原实验接口与历史报告保留规则不变；正式worker的provider按本地配置选择。
