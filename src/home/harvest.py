"""Home harvest and level-up dialog handling."""

from ok import TaskDisabledException

from src.data.feature_list import FeatureList
from src.data.page import page_home
from src.home.buildings import BuildingNavigator
from src.image.frame_processes import local_contrast_map


def _find_levelup_popup(task, frame):
    """以经验条缎带的左折角识别升级弹窗，避开与收获页共用的变色徽章。"""
    if frame is None:
        return None
    name = task.get_feature_by_resolution(FeatureList.home_levelup_popup)
    templates = task.executor.feature_set
    feature = templates.get_feature_by_name(frame, name)
    if feature is None:
        return None
    return task.find_one(
        name,
        frame=frame,
        box=templates.get_box_by_name(frame, name).scale(1.5),
        template=local_contrast_map(feature.mat),
        frame_processor=local_contrast_map,
        threshold=0.70,
    )


_CLAIM_FEATURES = (
    FeatureList.home_building_claim,
    FeatureList.home_ranch_claim,
)
_CLAIM_RESULT_TIMEOUT = 5.0


def claim_home(task):
    """收获结果出现后才记为完成，徽标残留不能触发重复收获。"""
    frame = task.next_frame()
    if not _find_levelup_popup(task, frame):
        # 先核实建筑列表已退出，再按日常任务的节奏进入家园。
        if frame is not None and task.find_one(FeatureList.home_building_check, frame=frame):
            BuildingNavigator(task).leave_list()
        # Keep harvest navigation at the daily task's pace even for fast order scans.
        if not task.ui_goto(page_home, interval=1.5):
            raise TaskDisabledException()

    completed = set()
    pending = None
    retry_at = 0.0
    home_since = None
    for frame in task.loop(10 + len(_CLAIM_FEATURES) * _CLAIM_RESULT_TIMEOUT):
        if frame is None:
            home_since = None
            continue
        if _find_levelup_popup(task, frame):
            task.click(task.safe_box)
        elif close := task.find_one(FeatureList.home_claim_cross, frame=frame):
            if pending is not None:
                completed.add(pending)
                pending = None
            task.click(close)
        elif task.find_one(FeatureList.home_kibo_manage, frame=frame):
            now = task.active_time()
            if home_since is None:
                home_since = now
            elapsed = now - home_since
            if pending is not None:
                if elapsed >= _CLAIM_RESULT_TIMEOUT:
                    # 个别位置没有可领物品，但徽标仍然存在。保留另一个位置的领取机会。
                    completed.add(pending)
                    pending = None
                elif elapsed >= 0.5 and now >= retry_at and (target := task.find_one(pending, frame=frame)):
                    task.click(target)
                    retry_at = now + 1
                if pending is not None:
                    continue
            for feature in _CLAIM_FEATURES:
                if feature not in completed and (target := task.find_one(feature, frame=frame)):
                    task.click(target)
                    pending = feature
                    retry_at = now + 1
                    home_since = now
                    break
            else:
                if elapsed >= 1:
                    return
            continue
        home_since = None
        task.sleep(0.1)
