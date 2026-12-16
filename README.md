<h1 align="center">CS2 Coach</h1>

<p align="center"><strong>给自己和固定队搭一个 CS2 战绩站</strong></p>
<p align="center">上传 Demo，查看五排战绩和个人趋势，找到值得回看的关键回合。</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#复盘示例">复盘示例</a> ·
  <a href="deploy/README.md">部署指南</a>
</p>

<p align="center">
  <picture>
    <source media="(max-width: 600px)" srcset="docs/screenshots/matches-mobile.png">
    <img src="docs/screenshots/overview.png" alt="CS2 Coach 比赛记录，30 场五排的胜率、各地图表现和最近的比分">
  </picture>
</p>

填一名参赛队员的 SteamID64 就能开始。**默认在本机解析和统计，无需模型密钥、Steam 登录或云服务器。** 开放局域网访问后，队友也能用手机查看。

## 复盘示例

以虚构队员「小满」的 30 场五排为例。以下截图来自实际网页，比赛数据、地图点位和报告文字均为演示内容。

### 哪场比赛值得回看？

在玩家的「个人趋势」里，可以切换 Rating、ADR 或 RWS。实线是逐场表现，虚线是近十场均值。小满的 Rating 在第 28 场达到 **1.43**，高于当时的近十场均值 **1.12**。选中这个点，再点图下方的 Mirage 比赛记录，就能查看那场 **13 比 10** 的胜局。

<p align="center">
  <picture>
    <source media="(max-width: 600px)" srcset="docs/screenshots/trend-mobile.png">
    <img src="docs/screenshots/trend.png" alt="个人趋势选中第 28 场，Rating 为 1.43，当时的近十场均值为 1.12">
  </picture>
</p>

### 这场打得好，最近十场也有变化吗？

小满全场拿了 23 杀，**单场复盘**却挑出了他没拿击杀的第 18 回合。展开「关键回合」能看到，他打了 84 点伤害，拿到两次助攻，队伍从 8 比 9 追到了 9 比 9。

**分段战绩**可以对比任意两个完整的十场分段。对比最初十场和最近十场，小满的场均首杀从 1.50 增至 2.50，爆头率却下降了 4 个百分点。分段表在本机计算，单场点评和十场总结需要[启用 AI 复盘](#可选功能)。

<p align="center">
  <a href="docs/screenshots/review.png"><img src="docs/screenshots/review.png" width="345" alt="手机端单场报告展开第 18 回合，列出开局比分、结果和个人数据"></a>
  <a href="docs/screenshots/comparison.png"><img src="docs/screenshots/comparison.png" width="345" alt="手机端对比第 1–10 场和第 21–30 场，场均 Rating 从 1.03 变为 1.14"></a>
</p>

<details>
<summary><strong>查看小满在 Mirage 上的 8 场比赛热点图</strong></summary>

在个人页选择地图，按阵营筛选击杀与死亡点位。点「高频点位明细」中的一行，地图上会标出对应位置。下图选中了第 1 行，8 场里小满在 A 点标记处共拿到 12 次击杀。

![Mirage 雷达图展示击杀和死亡分布，第一条高频点位与图上编号 1 对应](docs/screenshots/mirage.png)

切换到「道具」可以看自己或名单内队员的投掷记录，点选一条查看飞行轨迹。地图热点和常用武器统计都在本地计算，不发送给模型。

</details>

## 快速开始

在 Linux x86-64 主机上准备 Docker Engine、Docker Compose v2、Bash、OpenSSL 和 flock。克隆仓库或解压安装包后，在项目根目录执行以下命令。

```bash
bash deploy.sh
```

1. **打开站点。** 等待终端提示就绪，在本机打开[战队设置](http://127.0.0.1:8000/#/settings)。管理口令是 `instance/.env` 里的 `COACH_ADMIN_TOKEN`。
2. **添加队员。** 输入至少一名参赛队员的 SteamID64，保存后点「去上传 Demo」。
3. **上传比赛。** 选择 `.dem` 或仅含一份 Demo 的 `.zip`。文件稳定后后台自动解析。在「上传」查看进度，完成后打开「比赛」或「玩家」。

也可以用 uv 在 Linux x86-64、glibc 2.34+ 上运行 `bash start.sh`。原生方式在前台运行，使用独立的 `instance/native/.env` 和 `instance/native/data/`。两种方式选一种即可。改端口、[手机访问](deploy/README.md#访问地址)、更新和备份见[部署指南](deploy/README.md)。

## 战队和名单

在「上传 → 战队设置」可以修改队名、页头说明、队标、主题色和常驻名单。设置只在本机或局域网入口开放。

- **自己用**时填自己的账号。系统靠名单识别本方，名单外队友也有本场数据。个人档案和 AI 复盘只覆盖名单内成员。
- **固定队**可以批量粘贴账号。五名名单成员同队出场时，这场比赛会计入首页的五排胜率和分地图统计。
- **换昵称或换号**时，可以设置优先显示的昵称，或在个人页合并账号。原比赛和报告保留。修改名单只影响后续导入，不会补发历史分析请求。

<details>
<summary>如何找到 SteamID64 和批量填写名单？</summary>

Steam 个人资料网址中 `/profiles/` 后的 17 位数字就是 SteamID64。自定义的 `/id/昵称` 链接不能直接识别。每行可填一个账号或含数字的资料页链接，后面可跟昵称。以下为合成示例。

```text
76561198000000001 小满
76561198000000002 夏至
76561198000000003 谷雨
```

</details>

## 可选功能

- **AI 复盘**给名单成员生成单场报告，每打满十场再汇总这一段的表现。启用后，新导入比赛的相关数据会发送到模型服务，可能产生费用。请先征得成员同意，按[外部服务配置](deploy/README.md#按需启用外部服务)填写密钥和模型，开启自动分析。
- **Steam 资料**可以同步已参赛成员的动态头像、头像框和迷你资料背景。[普通头像可选用批量接口](deploy/README.md#steam-资料同步)。
- **同机 Bot** 可以通过只读 MCP 服务，在授权范围内查比赛、个人统计和已有报告。账号绑定、群权限和消息发送由 Bot 负责。
- **公网中转**适合异地上传，需要单独部署收件服务和拉取进程。局域网默认直传。

## 统计口径与隐私

- **评分**采用本地估算的 CS2 Rating 和经典 RWS。Rating 以公开单图评分为参考，未覆盖完整经济校正和回合胜率变化。获胜时本方 RWS 最高者获 MVP，蛆标记只和本人历史比较。
- **浏览权限**默认限本机地址。能连到网站的人可以查看比赛、昵称、账号信息和报告。管理口令保护设置和上传等写操作。开放访问前请先确定可见范围。
- **实例数据**保存在 `instance/`，包括密钥、私人名单和比赛记录。请妥善备份，勿提交到 Git 或附在问题反馈中。参见[配置示例](.env.example)和[仓库与安装包](docs/public-release.md)。

## 开发和验证

解析器使用随项目提供的 Linux x86-64 兼容构建，来源、补丁和许可证见 [demoparser2](vendor/demoparser2/README.md)。前端使用原生 HTML、CSS 和 JavaScript，无需 npm 构建。

```bash
uv sync --locked --extra mcp
uv run --locked --extra mcp python -m pytest -q
node --test tests/*.test.cjs
```

真实 Demo 对照、高实体编号和匿名 BOT 回归需要另行提供样本。[重新生成介绍截图](docs/public-release.md#更新项目截图)使用合成数据，无需私人 Demo。

游戏标识、地图图标、雷达底图、武器图标和数字字体随项目安装。CS2 Coach 是独立社区工具，与 Valve 无隶属关系。游戏素材权利归各自权利人所有，详见[素材来源](src/cs2_coach/static/ASSETS.md)。

## 第三方组件与素材许可范围

项目原创应用代码按根目录 [MIT 许可证](LICENSE)授权。第三方代码和素材不包含在此授权内，各自权利及许可见下表。

| 内容 | 来源与适用说明 |
| --- | --- |
| `vendor/demoparser2/` | [LaihoE/demoparser](https://github.com/LaihoE/demoparser) 的兼容构建，保留 [上游 MIT 许可文本](vendor/demoparser2/LICENSE)、[版本和补丁说明](vendor/demoparser2/README.md)及[构建来源](vendor/demoparser2/provenance.json)。 |
| Barlow Condensed 字体 | [SIL Open Font License 1.1](src/cs2_coach/static/fonts/OFL.txt)。字体不适用项目代码许可。 |
| CS2 标志、地图图标/雷达底图、武器图及含这些素材的截图部分 | Valve 或相应权利人的素材，不属于项目代码许可范围。本说明不授权再使用或再分发这些素材；列出来源也不等于取得授权。见[素材说明](src/cs2_coach/static/ASSETS.md)。 |
| 依赖与实例数据 | 安装使用的其他依赖按各自许可。玩家数据、队标、Demo、配置和私有报告不纳入本项目授权。 |

如需对外分发一个不依赖游戏素材再分发许可的版本，应移除这些文件及截图中的相应素材，改用自制占位图或由用户在本地导入。此说明不改变现有部署或安装内容。
