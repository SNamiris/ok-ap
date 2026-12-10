from ok import Logger, TriggerTask

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.icons import Icons
from src.image.button_detector import ButtonThresholds

logger = Logger.get_logger(__name__)

# 选项整行居中，文案长度会改变复选框的横坐标。两侧留出完整模板和缩放取整的余量。
REMEMBER_BOX = (0.36, 0.497, 0.48, 0.53)
CONFIRM_BOX = (0.5755, 0.5935, 0.5979, 0.6352)
SKIP_PROMPT_BOX = (0.27, 0.443, 0.73, 0.502)

# 通用「提示」弹窗的按钮栏。这类弹窗是同一个组件：白色面板固定 960x260 且以屏幕
# 中心居中（三张实拍弹窗的面板中心分别为 0.5000/0.5009、0.4987/0.5116），确认按钮
# 固定贴在面板底边、横向约 0.672 处。
# 因此以面板为基准取「面板横向整宽 + 底部 30%」再加 3% 余量，即下面这条带。
# 实测：三张弹窗得分 0.91~1.00 全部命中；59 张非弹窗截图（含 2560x1440 战斗画面）
# 无一误报，最高仅 0.71。模板尺寸由框架按实际分辨率自动缩放，1440p/4K 同样适用。
CONFIRM_BUTTON_BAND = (0.22, 0.518, 0.78, 0.65)
# 「本次登录不再提示」复选框比按钮栏高一行，距面板底边更远；同样以面板为基准放宽。
REMEMBER_CHECKBOX_BAND = (0.435, 0.482, 0.495, 0.545)
CONFIRM_BUTTON_TEMPLATES = (FeatureList.confirm_button_2, FeatureList.confirm_button_3)
CONFIRM_THRESHOLD = 0.8

TUTORIAL_CLOSE_BOX = (0.4120, 0.7741, 0.5854, 0.8231)
TUTORIAL_CLOSE_BUTTON = ButtonThresholds.for_button(
    text_hsv=((0, 0, 200), (180, 25, 255)),
    backdrop_hsv=((84, 40, 34), (96, 68, 52)),
    name="tutorial_close",
    min_backdrop_ratio=0.75,
)


class SkipDialogTask(BaseGameTask, TriggerTask):
    """跳过剧情触发式任务：自动点击跳过对话框和确认按钮。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "跳剧情"
        self.description = "跳过剧情触发式任务：自动点击跳过对话框和确认按钮。"
        self.icon = Icons.Trigger
        self.default_config.update({"确认提示弹窗": False})
        self.config_description["确认提示弹窗"] = (
            "识别到带「取消 / 确认」按钮的系统提示框时自动点击确认；弹窗上有「本次登录不再提示」时一并勾选。"
        )

    def _switch_on(self, key: str) -> bool:
        """读取布尔开关；config 尚未加载时回落到 default_config。"""
        value = self.config.get(key) if self.config is not None else None
        if value is None:
            value = self.default_config.get(key)
        return value is True

    def _confirm_popup_button(self, frame):
        """在按钮栏内匹配确认按钮模板，返回命中位置或 None。"""
        band = self.box_of_screen(*CONFIRM_BUTTON_BAND)
        for feature in CONFIRM_BUTTON_TEMPLATES:
            if hit := self.find_one(feature, box=band, frame=frame, threshold=CONFIRM_THRESHOLD):
                return hit
        return None

    def _remember_checkbox(self, frame):
        """只在「未勾选」时返回复选框位置；已勾选或找不到时返回 None。"""
        band = self.box_of_screen(*REMEMBER_CHECKBOX_BAND)
        if self.find_one(FeatureList.dialog_remember_check, box=band, frame=frame):
            return None
        return self.find_one(FeatureList.dialog_remember_uncheck, box=band, frame=frame)

    def handle_confirm_popup(self) -> bool:
        """处理系统提示弹窗：能勾就勾「本次登录不再提示」，然后点确认。

        只认按钮外观，不读弹窗文字，因此孵化消耗、微粒溢出、邮件已领完等
        各种提示框都由同一段逻辑处理。
        """
        frame = self.frame
        if frame is None:
            return False
        confirm = self._confirm_popup_button(frame)
        if confirm is None:
            return False
        if checkbox := self._remember_checkbox(frame):
            self.click(checkbox, after_sleep=0.2)
        logger.info("检测到提示弹窗，点击确认")
        self.click(confirm)
        return True

    def _find_tutorial_close(self, frame=None):
        if frame is None:
            frame = getattr(getattr(self, "executor", None), "frame", None)
        if frame is None:
            return None
        return self.find_button(
            self.box_of_screen(*TUTORIAL_CLOSE_BOX),
            frame=frame,
            name="tutorial_close",
            thresholds=TUTORIAL_CLOSE_BUTTON,
        )

    def _skip_popup_target(self, frame):
        """只在同一帧看见已勾选图标和确认按钮时才返回确认按钮。"""
        confirm = self.find_one(FeatureList.confirm_button_2, box=self.box_of_screen(*CONFIRM_BOX), frame=frame)
        if not confirm:
            return None
        checkbox = self.find_one(
            [FeatureList.dialog_remember_uncheck, FeatureList.dialog_remember_check],
            box=self.box_of_screen(*REMEMBER_BOX),
            frame=frame,
        )
        if checkbox and checkbox.name == FeatureList.dialog_remember_check:
            return confirm
        return checkbox

    def _is_open_skip_popup(self, frame):
        # 单独接手已打开的弹窗时，通用的确认按钮和复选框不足以区分其他操作。
        if not self._skip_popup_target(frame):
            return False
        prompts = self.lang.skip_dialog.matchers_for_all_locales("skip_story_prompt")
        return bool(prompts and self.ocr(box=self.box_of_screen(*SKIP_PROMPT_BOX), match=prompts, frame=frame))

    def handle_dialog(self):
        time = self.active_time()
        for frame in self.loop(5, raise_if_time_out=False):
            # 优先处理 Skip
            if skip_dialog := self.find_one(FeatureList.skip_dialog, frame=frame):
                self.click(skip_dialog)
                time = self.active_time()
                continue

            if target := self._skip_popup_target(frame):
                self.click(target)
                self.sleep(0.5)
                time = self.active_time()
                continue

            if confirm := self.find_skip_story_button(frame=frame):
                self.click(confirm)
                time = self.active_time()
                continue

            if self.active_time() - time >= 1:
                break

    def handle_tutorial(self):
        while True:
            clicked = False
            for frame in self.loop(5, raise_if_time_out=False):
                if close_btn := self._find_tutorial_close(frame=frame):
                    self.click(close_btn)
                    clicked = True
                    break

                if feat := self.find_one(FeatureList.tutorial_arrow_right):
                    self.click(feat)
                    clicked = True
                    break

                self.sleep(0.05)

            if not clicked:
                break

    def run(self):
        frame = self.frame
        if self.find_one(FeatureList.skip_dialog, frame=frame) or self._is_open_skip_popup(frame):
            logger.info("检测到跳过对话框，开始处理")
            self.handle_dialog()
            return

        if self.find_one(FeatureList.tutorial_arrow_right) or self._find_tutorial_close():
            logger.info("检测到教程，开始处理")
            self.handle_tutorial()
            return

        # 放在最后：剧情跳过和教程各有更强的特征，先让它们各自处理自己的画面。
        if self._switch_on("确认提示弹窗"):
            self.handle_confirm_popup()
