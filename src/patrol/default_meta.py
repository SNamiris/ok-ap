"""旧版巡游脚本示例。普通巡游从 patrol.json 读取参数，不再复制本文件。

需要自定义行为时，修改下方示例并保存为该巡游目录的 meta.py。仅使用可信代码。
可从同目录相对导入，例如 from .actions import MyPatrol。
覆盖 on_frame(frame) 可替换切人动作，覆盖 on_point(index, point) 可添加到点动作。
on_discovery(discovery) 接收发现，detect(frame) 可扩展识别，run() 可接管全程。
self.task 是游戏任务，self.plan.options 和 point.options 可携带自定义参数。
"""

from src.patrol import PatrolScheduler


class MyPatrol(PatrolScheduler):
    # 按当前坐骑校准，单位为米和米/秒。小地图只提供水平位置。
    launch_height = 12  # 编辑器的起点升降留空时使用。
    ascent_speed = 8
    descent_speed = 8
    cruise_speed = 12
    switch_interval = 1.5  # 秒。设为 0 关闭自动切人。


META = {"name": "巡游", "scheduler": MyPatrol}
