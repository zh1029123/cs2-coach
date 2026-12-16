# 地图雷达图来源

完整安装使用「地图热点」卡片的官方雷达底图（webp，1024×1024，21 张，合计约 0.54 MB）。

- **来源**：CS2 游戏文件（Valve 素材）。雷达图在游戏包里的路径是
  `panorama/images/overheadmaps/<地图>_radar_psd.vtex_c`（分层地图另有 `<地图>_lower_radar_psd.vtex_c`），
  与 `resource/overviews/<地图>.txt` 里的 `pos_x` / `pos_y` / `scale` 配套。
- **提取方式**：`scripts/extract_map_radars.py`（用 ValveResourceFormat 的 `Source2Viewer-CLI`
  读 `pak01_dir.vpk` + 分块，只导出 overheadmaps 与 overviews 两类文件）；`_lower` 独立成图、不做合成，
  转 webp 时保留透明通道（页面动态背景透出来），下层图把不透明度提了一档（原始贴图是给叠加用的，单独看太淡）。
- **版权**：地图与美术素材版权归 Valve / Counter-Strike 2 所有，这里只作本项目内部战绩展示用，不再分发。
- **更新方式**：游戏更新后重跑 `uv run --locked python scripts/extract_map_radars.py --vpk-dir /path/to/game/csgo --apply`
  再按同样方式转 webp 即可；新增地图若不在本目录，页面会自动退回
  `static/maps/heat/` 里由本机走位生成的地形轮廓。公开源码包默认使用坐标网格。
- **坐标对齐**：`cs2_coach/heatmap.py` 的 `MAP_DATA` 使用同一份官方 `pos_x/pos_y/scale`，
  两边一致，换图不需要重算点位。
