# 项目接管与 Agent 交接体系审阅：2026-09-25

范围：核对代码、配置、测试、运行数据与现有文档，仅修改 Agent 接管相关文档。
未改业务代码、测试、依赖或部署配置；未执行回填、删除数据、付费 AI、服务重启、commit 或 push。
这是本次审阅记录；后续动态状态只维护 [PROJECT_STATE.md](PROJECT_STATE.md)。

## 指令发现与分层决定

- 检查了 `/`、`/data`、`/data/projects` 的 AGENTS/override，以及仓库内所有目录（含隐藏目录、data、vendor）。
  只发现根 [AGENTS.md](../AGENTS.md)，没有嵌套 `AGENTS.md` 或 `AGENTS.override.md`。
- 仓库 `.agents/`、`.codex/` 均为空，没有额外项目指令；未推断仓库外个人 Agent 配置。
- 不新增目录级 AGENTS：当前 src、tests、scripts 的规则均可由根规则与按模块读取覆盖；data 的特殊性
  通过已跟踪 `data/README.md` 和根链接说明（data 默认被 Git 忽略）。没有为了分层形式制造重复指令。

## 原 AGENTS 的问题与处理

| 信息类别 | 审阅结论 | 本次处理 |
| --- | --- | --- |
| 数据保留、秘密、Git 授权、锁、parser 兼容 | 长期必要，不是过度约束 | 保留并补足请求日志、冻结记录、身份/Schema/API 兼容边界 |
| 名单、上传、AI、评分、地图等产品约束 | 必须保留，但与项目规则大段重复 | 根保留边界；详细接口、口径、回填、阈值继续在项目规则中 |
| “当前阶段与授权边界”混合段 | 混入当前能力、provider 和会话式背景 | 阶段/provider 移到当前状态；根保留提取/分析与公开素材授权边界 |
| “不要自行开放重试”与后文既有重试白名单 | 可被误读为禁止维护已实现入口 | 改为不得新增，链接具体名单/整场/个人重试与上传白名单 |
| “对手一律不提取” | 与事件背景和道具单帧位置例外表面矛盾 | 明确不建立对手个人统计/轨迹，并指向已有有限例外；未扩大范围 |
| “只读网站” | 容易被理解为无写路由 | 明确 GET 不分析、`--no-worker` 不启用后台，但仍保留口令写接口 |
| systemd 单元与部署状态 | 实际拓扑值得保留，但不是根规则应承载的运行快照 | 命令/核验放当前状态，运行边界保留根规则；部署步骤仍在 deploy |
| 通用“保持清晰、不要复杂框架” | 没有项目特定可执行信息 | 从根删去，未引入新流程仪式 |
| 模型特定指令、教模型思考的提示 | 原文件没有按模型分派工作的指令，也没有需要删除的旧模型补丁 | 不虚构这类问题；根不再列具体分析 provider，应用集成文档保留真实名称 |
| 模块文档长索引 | 占用每次加载上下文 | 改为少量入口，完整按任务索引移到当前状态 |
| 当前测试、未提交状态与交接习惯 | 原文件缺少恢复上下文入口 | 新增有日期状态和轻量收尾更新约定，不要求 Agent 记忆 |

从根删除的是重复细则、动态描述和通用口号，没有删除原件/历史保留、收费限制或产品授权红线。
详细模块规则没有被废弃；`project-rules.md` 仍是修改对应模块前必须阅读的文档。

## 文档与代码冲突

| 原说明 | 实际证据 | 处理 |
| --- | --- | --- |
| data README 首次运行固定五人 | `pipeline.run` 优先 CSV；`analysis.discover_roster` 每场重新选队，包含名单外队友 | 更正 data README；第一阶段全文标为历史 |
| README 展示 CSV Rating Pro、未实现平台接口 | `scores.py`、`web.py/static` 展示本地评分；`perfectworld.py` 已有可选适配 | 更正，区分“接口实现存在”和“真实平台端到端未验证” |
| README 提示词 1.9.0、跨场文档 1.3.1 | 当前 `coach.PROMPT_VERSION=1.12.3`、跨场为 1.3.2 | 通用文档引用常量，具体当前值只在状态快照记录 |
| 跨场文档称 Codex CLI 可选 | `Service.generate_cross_report` 直接用跨场 DeepSeek caller；CLI provider 为单场试跑 | 更正入口能力，不虚构跨场 provider 切换 |
| 指标说明要求引用手枪分项、仅一份 Demo 验证 | 当前输入排除独立 `splits` 引用；已有后续多场审计 | 更正引用边界，样本/测试范围链接当前状态 |
| db/logs 都预留 | db 仅占位；logs 已有日志；systemd 输出 journal | 更正并记录实际路径 |
| data “不会自动上传到云端” | 本机不把 Demo 发给 AI，但会发送结构化 AI 输入；公网上传有云端原件暂存 | 区分原件、结构化请求与暂存链路 |
| 部署文档中云地址留空关闭上传页 | `web.upload_config` 内网可直传；公网中转配置单独判断 | 更正为只影响公网中转，管理口令仍必需 |
| roadmap 待补高实体测试、待修跨场报告 | 测试已实现但需私有 fixture；当前窗口已有独立修复版记录 | 更新候选说明，避免重复开发或收费重跑 |
| `pipeline.render_report` 生成“未实现本地 Rating”“只为固定名单玩家” | 当前代码已有本地评分和逐场同队统计 | 记录为待修业务文字，不越过本次文档范围修改模板或历史报告 |

历史设计文档没有全部重写：`improvement-plan.md` 已标历史归档；第一阶段追加醒目过时声明；
旧审查、修复记录及更新日志保持历史证据身份，不能当当前运行状态。

## 接管前工作树（完整保留）

HEAD 为 `c9735bb`。以下 26 个已跟踪文件在接管前已有修改：

```text
docs/coaching-features.md
docs/crossmatch.md
docs/project-rules.md
docs/repair-2026-09-24.md
docs/stat-colors.md
docs/updates.md
scripts/backfill_weapons.py
src/cs2_coach/coach.py
src/cs2_coach/crossmatch.py
src/cs2_coach/features.py
src/cs2_coach/pipeline.py
src/cs2_coach/scores.py
src/cs2_coach/service.py
src/cs2_coach/static/app.css
src/cs2_coach/static/app.js
src/cs2_coach/static/index.html
src/cs2_coach/static/player-stats.js
src/cs2_coach/weapons.py
src/cs2_coach/web.py
tests/browser/navigation.cjs
tests/test_coach_web.py
tests/test_crossmatch.py
tests/test_features.py
tests/test_review_regressions.py
tests/test_scores.py
tests/test_weapons.py
```

接管前还有 6 个未跟踪文件：

```text
docs/metric-audit-2026-09-24.md
scripts/backfill_suspicious.py
scripts/repair_crossmatch_reports.py
src/cs2_coach/suspicious.py
tests/test_crossmatch_repair.py
tests/test_suspicious.py
```

本次对既有修改的 `docs/project-rules.md`、`docs/crossmatch.md`、`docs/coaching-features.md` 仅更正接管中确认的说明冲突及链接，保留原有新增内容和实验记录。
文件内容指纹以接管期间、首次编辑之前的工作树为基线核对，不以 HEAD 把用户修改归为本次改动。

## 实际改动文件

| 文件 | 本次用途 |
| --- | --- |
| `AGENTS.md` | 模型无关的长期规则与接管/收尾入口，精简重复内容 |
| `docs/PROJECT_STATE.md`（新） | 当前状态、未提交基线、版本、部署、测试、风险与下一步 |
| `docs/agent-handoff.md`（新） | 模块地图、数据契约、保存边界、命令、脚本副作用和交接方法 |
| `docs/handoff-review-2026-09-25.md`（新） | 审阅依据、逐类处理、冲突与改动记录 |
| `README.md` | 接管入口及已核实的过时说明；查看示例改为不启动 worker |
| `data/README.md` | 纠正固定名单/云端/日志说明，链接数据边界 |
| `docs/project-rules.md` | 当前状态入口、规则非冻结副本、写接口/对手边界澄清 |
| `docs/crossmatch.md` | 更正跨场 provider 能力和硬编码提示词版本 |
| `docs/coaching-features.md` | 更正分项证据引用边界与早期单样本说法 |
| `docs/first-stage.md` | 标记为历史，不让旧阶段限制当前开发 |
| `docs/roadmap.md` | 连接当前状态，修正已实现/已修复的候选项 |
| `deploy/README.md` | 历史部署与当前核验区分、只读查看边界和脚本差异 |

## 验证与无聊天历史自检

- Python：351 通过、2 私有集成测试跳过、2 依赖弃用警告；具体命令/限制在当前状态。
- 本机只读核验：三个服务和 timer active/enabled，三个 GET 接口 200；未据此宣称公网或真实 AI 端到端通过。
- 文档：相对文件链接和 `git diff --check` 检查通过；与首次编辑前文件内容指纹比较，确认只有上表文档变化。
- 自检场景：新 Agent 从根规则到当前状态，可知道项目已越过第一阶段、工作树含未提交改动、哪些实验关闭；
  从接管指南可找到代码/测试，分辨实际账号与合并身份、选用解析/报告与历史版本，避免误跑 worker/维护脚本。
  下一次任务结束如何留下决定、未完成事项、测试和部署状态也已明确。
- 结论：**可以仅凭仓库恢复开发上下文**。换机器运行真实集成/浏览器/云端仍需未入库的私有数据、凭据和环境，
  这些外部依赖与未验证部分已明确；无需依赖某个 Agent 的会话记忆，也没有把本地秘密复制进文档。
