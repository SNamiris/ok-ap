"""在 ok-script 3.0.23 的应用设置之后插入按键映射，沿用原页面的导航和延迟加载。"""

from collections.abc import Callable
from functools import wraps
from typing import Protocol, cast

_PATCH_INSTALLED = False


class _PatchableSettings(Protocol):
    _add_global_configs: Callable[..., None]


def install_key_mapping_settings_patch():
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    from ok.ui.qt.settings.settings_page import SettingsPage

    original = SettingsPage._add_global_configs

    @wraps(original)
    def add_global_configs(self):
        from src.gui.key_mapping_settings import KeyMappingSettings

        section = KeyMappingSettings()
        self._add_section(section.title, section)
        original(self)

    cast(_PatchableSettings, SettingsPage)._add_global_configs = add_global_configs
    _PATCH_INSTALLED = True
