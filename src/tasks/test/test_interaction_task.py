from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.icons import Icons


class TestInteractionTask(BaseGameTask):
    """测试不同输入方式点击账号切换按钮。"""

    ensure_main_on_start = False  # 在登录切号页测试输入方式，不能先登录进主界面。

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "输入方式测试"
        self.icon = Icons.Test
        self.description = "测试不同输入方式点击 account_switch"
        # 纯调试任务：只在 debug 模式（main_debug.py）下出现在任务列表
        self.visible = self.debug
        self.default_config = {
            "点击方式": "post",
        }
        self.config_type = {
            "点击方式": {
                "type": "drop_down",
                "options": ["post", "foreground_post", "pynput", "pydirect", "alt_click"],
            },
        }

    def run(self):
        method = self.config.get("点击方式", "post")
        self.log_info(f"测试输入方式: {method}", notify=True)
        self.ensure_tool_window_capture()
        if method in ("foreground_post", "pynput", "pydirect"):
            self.ensure_in_front()
        use_alt = method in ("pynput", "pydirect", "alt_click")
        clicked = False
        missing = 0
        for frame in self.loop(10, raise_if_time_out=False):
            if frame is None:
                missing = 0
                continue
            button = self.find_one(FeatureList.account_switch, frame=frame)
            if button:
                missing = 0
                if use_alt:
                    self.click_with_alt(button, after_sleep=0.5)
                else:
                    self.click(button, after_sleep=0.5)
                clicked = True
            elif clicked:
                missing += 1
                if missing >= 2:
                    self.log_info(f"{method} 点击结果: True", notify=True)
                    return
        self.log_info(f"{method} 点击结果: False", notify=True)
