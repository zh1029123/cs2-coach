# 地图热点底图来源

如缺少游戏雷达图，可用本机比赛数据在此目录生成 `de_*.webp` 作为「地图热点」的备用底图。该目录的图片包含私人走位信息，只保存在本机，仓库和安装包只保留说明。

- 生成脚本：`scripts/build_map_backgrounds.py`（`uv run --locked --with pillow python scripts/build_map_backgrounds.py --apply`）。
- 数据来源：本机 `data/parsed/` 里已解析比赛的真实位置（正式回合内本队玩家，0.5 秒一个采样点），只包含我们这一侧的走位，不含对手位置，也不含任何游戏文件。
- 坐标：用官方 overview 的 `pos_x` / `pos_y` / `scale`（见 `cs2_coach/heatmap.py` 的 `MAP_DATA`，来源 SteamDatabase/GameTracking-CS2 的 `resource/overviews/de_*.txt`）换算到 1024×1024 画布。
- 画法：按像素累积采样点 → 形态学闭运算补洞 → 丢掉小于 400 像素的碎块 → 浅蓝灰填充 + 深一档描边；`CORE_COUNT` 以上的主干区域用更深的填充。
- 更新方式：新地图补上解析数据后重新运行脚本即可；地图名必须同时出现在 `heatmap.MAP_DATA` 里，否则点位会被丢弃。
- 已知局限：采样稀疏的角落会有缺口，轮廓比官方雷达图粗糙，只作点位参考底图；它反映的是「我们打过的位置」，不是整张地图的完整地形。
