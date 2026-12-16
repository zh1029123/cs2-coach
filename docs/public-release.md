# 仓库与部署

项目只维护 [zh1029123/cs2-coach](https://github.com/zh1029123/cs2-coach) 的 `main`。网站、后台解析、Docker 和原生安装使用相同的代码与通用素材。每次验证后向 `origin/main` 推送一次即可。各实例在自己的目录保存队标、成员名单、Steam 缓存、口令、Demo 和报告。

## 更新

从仓库安装的服务按[部署说明](../deploy/README.md)备份、停止、拉取更新并重新启动。无需另建仓库、同步分支或定期生成 ZIP。

## 按需生成本地安装包

给另一台没有 Git 工作目录的机器安装时，可在仓库根目录执行以下命令。

```bash
python3 scripts/export_public.py ../cs2-coach.zip
unzip -t ../cs2-coach.zip
```

脚本保留了原命令名。它只读取当前提交，输出本地文件，不联网、不推送、不修改仓库可见性。安装包带有应用源码、通用游戏图片、字体、依赖锁、兼容解析器及相关来源说明。它排除 Git 历史、内部运维记录、未提交文件、实例配置和私人数据。遇到已存在的输出路径、可疑凭据或白名单中的符号链接会停止。

## 更新项目截图

[首页](../README.md)的七张 PNG 保存在 `docs/screenshots/`，其中比赛总览和趋势各有一张窄屏版。界面变化后，可在仓库根目录用 Playwright 和 Chromium 重新取图。请先安装中文字体，例如 Noto Sans CJK SC。部署和查看网站都无需安装 Playwright。

```bash
uv run --locked --with playwright playwright install chromium
uv run --locked --with playwright python scripts/capture_readme.py
```

已有 Chromium 时可跳过第一条命令，用环境变量 `CHROMIUM` 指定可执行文件路径。[取图脚本](../scripts/capture_readme.py)在临时目录中使用关闭 worker 的测试应用，读取现有网页和通用素材。浏览器请求只由本地测试客户端和模拟接口响应。示例赛季、点位及报告均为合成内容，汇总、趋势和分段使用项目自己的计算函数。

脚本成功后会替换上述七张图。提交前逐张核对中文字体、数字、选中场次和隐私信息，并检查 README 正文与截图一致。安装包只收录导出清单列出的图片。更换文件名时同步更新 `scripts/export_public.py` 和 `tests/test_public_export.py`。

## 公开仓库的提交检查

公开历史从战队自定义与独立部署版本开始。持有此前工作副本的维护者请保留本地数据和改动，从当前 `main` 重新拉取干净副本。需要保留的代码改动可逐项移植，避免合并旧历史、批量推送分支或发布旧标签。

在仓库根目录运行 `git config core.hooksPath .githooks` 可启用推送前检查。手动检查用 `python3 scripts/check_git_privacy.py --history`。脚本扫描本地 Git 引用中的常见凭据、账号标识和提交邮箱，并检查当前历史中的队标与私人地图底图路径。推送钩子还会检查实际发送的分支和标签，包括历史中出现过、后来已删除的图片。

提交前请人工核对图片、昵称、账号关系和部署示例。截图使用合成数据，实例资料保存在本机。游戏图片、字体和解析器的来源及许可见[素材说明](../src/cs2_coach/static/ASSETS.md)与[解析器说明](../vendor/demoparser2/README.md)。
