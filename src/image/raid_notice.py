"""家园孵化和种子小铺共用的左侧「危机讨伐」通知识别。"""

from ok import Box

from src.image.button_detector import ButtonDetector, ButtonThresholds

# 浅色倒计时条不随通知头像和语言变化。限制字带宽高比和密度，排除蛋和种子图标。
_NOTICE_TIMER = ButtonDetector(
    ButtonThresholds.for_light_button(
        text_upper=(180, 100, 180),
        backdrop_lower=(0, 0, 205),
        min_backdrop_ratio=0.78,
        center_x_range=(0.05, 0.95),
        min_band_aspect=3,
        max_band_density=0.65,
    )
)


def raid_notice_visible(frame) -> bool:
    height, width = frame.shape[:2]
    timer = Box(round(0.070 * width), round(0.540 * height), to_x=round(0.127 * width), to_y=round(0.570 * height))
    return _NOTICE_TIMER.find(frame, timer) is not None
