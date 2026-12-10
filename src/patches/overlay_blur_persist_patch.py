"""Persist UID patches on the consumer only; keep ok's foreground visibility gate.

Adapted for ok-script 3.0.23:
- ``_OverlayController`` routes window/source updates through
  ``Win32GdiOverlay.sync_source_window`` -> ``_set_overlay_geometry`` instead of
  ``update_overlay``, so we wrap ``_set_overlay_geometry`` to cover both paths.
- ``Win32GdiOverlay._input_loop`` sleeps while debug boxes are off, so we also
  observe ``Basic Options["Enable Blur"]`` writes on ``Config`` to clear cached
  patches immediately when disabled while idle.
"""

from collections.abc import Callable
from functools import wraps
from typing import Protocol, cast

import numpy as np
from ok import og
from ok.ui.overlay import Win32GdiOverlay, win32_gdi
from ok.util.blur import get_blur_rects
from ok.util.config import Config

_PATCH_INSTALLED = False
_OMITTED = object()


def _processor():
    return getattr(getattr(og, "executor", None), "blur_overlay_processor", None)


def _active_overlay():
    app = getattr(og, "app", None)
    return getattr(app, "overlay_window", None)


class _PatchableOverlay(Protocol):
    _set_overlay_geometry: Callable[..., object]
    update_blur_patches: Callable[..., object]
    clear_blur_patches: Callable[..., object]
    _poll_input: Callable[..., object]


class _PatchableConfig(Protocol):
    __setitem__: Callable[..., object]
    reset_to_default: Callable[..., object]


def install_overlay_blur_persist_patch():
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return
    cls = Win32GdiOverlay
    set_geometry = cls._set_overlay_geometry
    receive = cls.update_blur_patches
    clear = cls.clear_blur_patches
    poll = cls._poll_input
    config_setitem = Config.__setitem__
    config_reset = Config.reset_to_default

    def _clear_if_disabled(overlay):
        if overlay is None:
            return
        with overlay._lock:
            if getattr(overlay, "_ap_uid_cache", None):
                proc = _processor()
                if proc is None or not proc.enabled():
                    overlay._ap_uid_cache = None
                    clear(overlay)
                    # If no frame arrived while switched off, ok's worker still
                    # considers its last patch published. Invalidate that comparison
                    # so the same scene can be published again when re-enabled.
                    if proc is not None:
                        proc.last_patches = None

    @wraps(set_geometry)
    def set_overlay_geometry(self, visible, x, y, width, height, *, source_key=_OMITTED):
        with self._lock:
            source_switched = (
                source_key is not _OMITTED and source_key is not win32_gdi._UNSET and source_key != self._source_key
            )
            if source_switched and (self._source_key is not None or source_key is None):
                # Do not carry blurred UID pixels across a different target window or disconnect.
                self._ap_uid_cache = None
            saved = getattr(self, "_ap_uid_cache", None)
            proc = _processor()
            if saved and (proc is None or not proc.enabled()):
                self._ap_uid_cache = saved = None
                if proc is not None:
                    proc.last_patches = None
                clear(self)
            if saved and visible and width > 0 and height > 0 and proc is not None:
                dimensions, patches = saved
                if dimensions != (width, height):
                    # Cover the resized UID until a frame at the new size arrives.
                    patches = [
                        (a, b, w, h, np.zeros((h, w, 3), dtype=np.uint8))
                        for a, b, w, h in get_blur_rects(proc.blur_area, width, height)
                    ]
                    self._ap_uid_cache = ((width, height), patches)
                self.blur_images = patches
            # Upstream hides the window and clears active drawing, not our cache.
            if source_key is _OMITTED:
                return set_geometry(self, visible, x, y, width, height)
            return set_geometry(self, visible, x, y, width, height, source_key=source_key)

    @wraps(receive)
    def update_blur_patches(self, patches):
        with self._lock:
            proc = _processor()
            if self._closed or proc is None or not proc.enabled():
                self._ap_uid_cache = None
                return clear(self)
            width, height = self._width, self._height
            # A queued worker result can trail a resize/hide.
            if not self._source_visible or not patches:
                return None
            if [p[:4] for p in patches] != get_blur_rects(proc.blur_area, width, height):
                return None
            self._ap_uid_cache = ((width, height), list(patches))
            return receive(self, patches)

    @wraps(clear)
    def clear_blur_patches(self):
        with self._lock:
            proc = _processor()
            if proc is not None and proc.enabled() and getattr(self, "_ap_uid_cache", None):
                # A queued clear from focus loss may arrive after reactivation.
                return None
            self._ap_uid_cache = None
            return clear(self)

    @wraps(poll)
    def poll_input(self):
        _clear_if_disabled(self)
        return poll(self)

    @wraps(config_setitem)
    def tracked_setitem(self, key, value):
        result = config_setitem(self, key, value)
        if key == "Enable Blur" and not value:
            _clear_if_disabled(_active_overlay())
        return result

    @wraps(config_reset)
    def tracked_reset(self):
        result = config_reset(self)
        if "Enable Blur" in self and not self.get("Enable Blur"):
            _clear_if_disabled(_active_overlay())
        return result

    target = cast(_PatchableOverlay, cls)
    target._set_overlay_geometry = set_overlay_geometry
    target.update_blur_patches = update_blur_patches
    target.clear_blur_patches = clear_blur_patches
    target._poll_input = poll_input

    config_target = cast(_PatchableConfig, Config)
    config_target.__setitem__ = tracked_setitem
    config_target.reset_to_default = tracked_reset
    _PATCH_INSTALLED = True
