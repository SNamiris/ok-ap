"""Check a route's requested difficulty while the arrival map is open."""

from ok import TaskDisabledException
from ok.task.exceptions import FinishedException

from src.core.base_mixin.map_mixin import MapUnavailableError
from src.data.feature_list import FeatureList as F
from src.route.navigation import RouteInputReleaseError
from src.route.store import DIFFICULTIES, MAP_DIFFICULTY_KEYS

_TITLES = [
    F.map_difficulty_1,
    F.map_difficulty_2,
    F.map_difficulty_3,
    F.map_difficulty_4,
    F.map_difficulty_5,
    F.map_difficulty_6,
    F.map_difficulty_7,
]


class DifficultyUnavailable(TaskDisabledException):
    """Unwind the route before attempting to leave a failed difficulty selector."""

    def __init__(self, reason, area_id, level):
        super().__init__(reason)
        self.area_id = area_id
        self.level = level


def _find(task, frame, feature, threshold=0.78):
    return task.find_one(feature, frame=frame, use_gray_scale=True, threshold=threshold)


def _panel(task, frame):
    # The central title is shared by both maps and stays visible even on locked levels.
    title = _find(task, frame, _TITLES, threshold=0.81)
    if title is None:
        return None
    level = _TITLES.index(title.name) + 1
    for state in (F.map_difficulty_current, F.map_difficulty_locked, F.map_difficulty_enable):
        if box := _find(task, frame, state):
            return level, state, box
    return None


def _confirmation(task, frame):
    # Some clients skip this dialog. Never accept a generic prompt on its own.
    if not task._map_text(frame, "difficulty_change", (0.18, 0.18, 0.82, 0.71)):
        return None
    matches = task.lang.example.matchers_for_all_locales("confirm_button")
    buttons = task.ocr(0.50, 0.48, 0.82, 0.89, frame=frame, match=matches)
    return buttons[0] if len(buttons) == 1 else None


def _stop(task, area, target, message):
    reason = task.tr(message).format(map=task.tr(MAP_DIFFICULTY_KEYS[area.id]), level=task.tr(DIFFICULTIES[target]))
    if vars(task).get("queue_context") is None:
        task.log_error(reason, notify=True, screenshot=True)
    # Bypass both the shiny scheduler's restart and the queue's unlimited recovery.
    raise DifficultyUnavailable(reason, area.id, target)


def leave_difficulty(task):
    """Only dismiss known difficulty pages. Hand off to the map flow once its entry returns."""
    for frame in task.loop(time_out=6, raise_if_time_out=False):
        if frame is None or task.is_loading_screen(frame):
            continue
        if _find(task, frame, F.map_difficulty_entry):
            return task._return_map_hud()
        if _panel(task, frame) or _confirmation(task, frame):
            task.send_key("esc", down_time=0.08, after_sleep=0.45)
        elif task._map_hud(frame):
            return
    raise MapUnavailableError("Could not return to the HUD after a failed difficulty check")


def _wait_screen(task, last, *, submitted, closing):
    """Wait for a different page. A still-moving title must not trigger a second click."""
    previous = None
    for frame in task.loop(time_out=4, raise_if_time_out=False):
        if frame is None:
            continue
        if entry := _find(task, frame, F.map_difficulty_entry):
            screen = (0, "map", entry)
        elif submitted and not closing and (confirm := _confirmation(task, frame)):
            # A dimmed selector can still match behind a modal.
            screen = (0, "confirm", confirm)
        elif panel := _panel(task, frame):
            screen = panel
        elif (submitted or closing or last == (0, "confirm")) and task._map_hud(frame):
            screen = (0, "hud", None)
        else:
            screen = None
        key = screen[:2] if screen else None
        if screen and key != last and key == previous:
            return *screen, frame
        previous = key
        task.sleep(0.12)
    raise MapUnavailableError(f"Difficulty screen did not change after {last}")


def ensure_difficulty(task, area, target, *, reopen=False):
    """Only a verified current level completes a check, even after an activation click."""
    task.info_set(task.tr(MAP_DIFFICULTY_KEYS[area.id]), task.tr(DIFFICULTIES[target]))
    submitted = closing = False
    retries = 0
    last = None
    # Include a return to the map and one more inspection after enabling the level.
    for _ in range(len(_TITLES) + 10):
        try:
            if reopen:
                task._open_player_map()
                task._region_view(area)
                reopen = False
            level, state, button, frame = _wait_screen(task, last, submitted=submitted, closing=closing)
            last = level, state
            if closing and state in ("map", "hud"):
                return
            if state == "hud":
                reopen = True
                continue
            if state in ("map", "confirm"):
                # The game can return to the map after switching. Read the active level again.
                submitted = False
                task.click(button, after_sleep=0.45)
                continue
            if level == target and state == F.map_difficulty_current:
                task.send_key("esc", after_sleep=0.4)
                closing = True
                continue
            if closing:
                raise MapUnavailableError("Difficulty changed while closing")
            if level != target:
                direction = F.map_difficulty_next if level < target else F.map_difficulty_previous
                button = _find(task, frame, direction)
                if button is None:
                    raise MapUnavailableError(f"Missing difficulty arrow at level {level}")
            elif state == F.map_difficulty_locked:
                _stop(task, area, target, "{map}「{level}」尚未解锁，已停止路线。")
            elif state == F.map_difficulty_enable:
                submitted = True
            task.click(button, after_sleep=0.45)
        except (TaskDisabledException, FinishedException, RouteInputReleaseError):
            raise
        except Exception as exc:
            # Capture and OCR failures must share the same budget as missed clicks.
            task.logger.warning(f"Map {area.id}, difficulty {target}: {exc!r}")
            if retries == 3:
                break
            retries += 1
            last = None
    _stop(task, area, target, "无法确认{map}「{level}」，已停止路线。")
