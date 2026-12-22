"""Keep ok-script's language selector and the project's gettext and OCR locales in sync."""

from enum import Enum
from typing import cast

from PySide6.QtCore import QLocale

from src.data.lang import SUPPORTED_LOCALES

_PATCH_INSTALLED = False


def _system_locale(system: QLocale) -> QLocale:
    # AUTO is also visited by ok-script's PO generator. Always point it to a project
    # catalog, preserving the language and script for regional variants.
    for code in SUPPORTED_LOCALES:
        locale = QLocale(code)
        if locale.language() == system.language() and locale.script() == system.script():
            return locale
    return QLocale("zh_CN")


def install_language_patch():
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    from ok.ui.qt.common import config
    from ok.ui.qt.settings import settings_page

    # ok-script 3.0.27 pairs native names with enum members by index. AUTO may alias a member.
    choices = [
        (lang, label)
        for lang, label in zip(config.Language, settings_page.LANGUAGE_NAMES, strict=False)
        if lang.value.name() in SUPPORTED_LOCALES
    ]
    members = {lang.name: lang.value for lang, _ in choices}
    system = _system_locale(config.Language.AUTO.value)

    # Keep AUTO distinct even when it resolves to an explicit locale. The framework
    # serializes by member identity but reads the effective QLocale through .value.
    class _Language(Enum):
        @property
        def value(self) -> QLocale:
            return system if self.name == "AUTO" else self._value_

    languages = cast("type[config.Language]", _Language("Language", {**members, "AUTO": None}))
    config.Language = languages
    settings_page.Language = languages
    settings_page.LANGUAGE_NAMES = [label for _, label in choices]
    # The original enum may already have aliased AUTO. Decode the saved preference
    # again without writing the file or replacing the shared configuration object.
    config.cfg.language = config.UiConfig(config.cfg.path).language
    _PATCH_INSTALLED = True
