# 武器图标来源

- 文件：34 张基础武器渲染图（webp，每张约 15–20 KB），文件名即 `weapons.py` 里的归一化武器键（`ak47.webp`、`m4a1_silencer.webp`…）。
- 来源：CS2 官方物品图，取自开源项目 [ianlucas/cs2-lib](https://github.com/ianlucas/cs2-lib) 的素材仓库
  [ianlucas/cs2-lib-assets](https://github.com/ianlucas/cs2-lib-assets)，经其默认 CDN `https://cdn.cstrike.app` 下载；
  武器与图片版权归 Valve / Counter-Strike 2 所有，这里只作本项目的战绩展示用途。
- 更新方式：`src/cs2_coach/weapons.py` 的 `CATALOG` 里新增武器键后，从同一来源下载 `<键>.webp` 放进本目录；
  页面按 `/static/weapons/<键>.webp` 取图，个别文件缺失时保留文字标签。
- 裁切：原图是 512×384 的方形画布，枪身四周有大片透明留白（画面里枪只占中间一条），直接显示会让枪显得很小。
  这里已按每张图的 alpha 边界裁到枪身外扩 3% 的内边距，再以 webp 质量 92 重存（34 张合计约 517 KB，比裁切前更小）。
- 私有仓库、Docker 安装和本地 ZIP 使用同一组图片。
