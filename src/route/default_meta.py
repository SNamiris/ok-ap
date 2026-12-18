"""旧版默认脚本示例。普通路线直接使用内置策略，不再复制本文件。

每次调用只走一遍。多条路线的顺序和循环由「超级队列」设置。
只需要导航时，请先添加 from src.route import DefaultScheduler，再把下面整个 META 换成这一行。
META = {"name": "单次导航", "scheduler": DefaultScheduler}

自定义时，继承 src.route.BaseScheduler 实现 run()，或继承 DefaultScheduler 改写
on_point(index, lap)，然后把 scheduler 换成自己的类。兼容参数 lap 固定为 1。
可以直接在本文件定义调度器，也可以从同目录导入，例如 from .my_scheduler import MyScheduler。
此文件会作为 Python 代码执行，只使用可信代码。
"""

from src.route.collect_scheduler import CollectScheduler
from src.route.shiny_scheduler import ShinyScheduler

META = {
    "shiny": {"name": "刷闪", "scheduler": ShinyScheduler},
    "collect": {"name": "收集", "scheduler": CollectScheduler},
    # 取消下一行的注释，重新打开路线管理，即可将本路线切换为单次导航。
    # "walk": {"name": "单次导航", "scheduler": DefaultScheduler},
}
