# demoparser2 compatibility build

当前 PyPI 0.42.0 用 11 位掩码读取 Source 2 实体句柄。本项目的完美 Demo
包含编号大于 2047 的玩家实体，造成玩家消失、阵营/血量缺失以及实体冲突。
这里将实体编号掩码修正为 14 位（`0x3fff`），并修正无效编号哨兵。
例如 2109 不再截成 61，624 与 2672 不再冲突。

本目录保留 MIT 许可证、完整源码补丁、上游提交号和 wheel SHA-256。
wheel 由公开源码构建，不包含 Demo、用户数据或配置。它支持 Linux x86_64、
glibc 2.34+、CPython 3.12+；当前服务器满足这些条件。
将 wheel 随项目保留，保证 `uv sync --locked` 不需要现场安装 Rust 或编译。
其他操作系统/架构需要另行构建，不能静默回退到有缺陷的官方版本。

复现构建：先安装 Rust 1.98.1、uv 和 C 编译器，再运行
`python scripts/build_demoparser.py`。脚本在临时目录检出 provenance.json
指定的上游提交、应用补丁并构建 wheel，不覆盖本目录中的已验证产物。
不同系统/工具链的二进制不保证字节一致，更新产物时需重新记录校验和。

另外两项构建变更：禁用上游构建脚本在线重新生成已经提交的协议/映射源码；
启用 `abi3-py312`。上游 Python 接口及其数据查询语义保持兼容。
更新上游后应先通过高实体编号 Demo 与原始 CSV 的回归校验，再替换此依赖。

`0.42.0+coach.2` 保留匿名 BOT 的事件证据：原始 `userid`、`attacker`、
`assister` 及相应 `*_pawn` 字段不再删除；角色的 `entity_id`、`health`、
`team_num` 等查询可以解析原始 pawn 引用对应的 BOT。SteamID 仍为 `0`，不伪造账号。
默认 `parse_ticks` 仍只返回真人；显式 `players=[0]` 查询 BOT 快照，以 `entity_id`
区分多个 BOT，不能按 SteamID 聚合。BOT 的 `user_id` 保持缺失，避免按共有的 `0` 错配。

新增可查询的 `entity_serial`，取自实体创建消息，配合 `entity_id` 与控制器完整
`CCSPlayerController.m_hPlayerPawn` 核对生命连续性。事件原始 `*_pawn` 的高位编码
与控制器句柄不同，不直接比较整值。事件附带的血量可能早于同 tick 的实体更新；
伤害必须读取 tick-1/tick 快照核实，不把事件属性当作命中后的血量，也不假设满血。

匿名 BOT 私有回归使用 `CS2_COACH_BOT_COMPAT_DEMO` 环境变量，执行
`pytest tests/test_parser_compatibility.py`；高实体编号回归继续使用 `--compat-demo`。
构建脚本检查 provenance 中的 Rust 版本，产物仍先写临时目录供验收。

`0.42.0+coach.3` 在同一上游基础上合入 [上游 #375](https://github.com/LaihoE/demoparser/pull/375)
的 `fixed8` 解码。CS2 14197 起，发送表标记为 `fixed8` 的字段读取一个原始字节，保留原有整数类型；
向量长度继续按变长整数读取。已有 14 位实体与匿名 BOT 补丁均保留。补丁内包含 Rust 字节边界测试。
