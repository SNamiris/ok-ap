"""Keep ok-script's language selector and the project's gettext and OCR locales in sync."""

from collections.abc import Callable
from enum import Enum
from typing import Protocol, cast

from PySide6.QtCore import QLocale

from src.core import i18n

_PATCH_INSTALLED = False


def _system_locale(system: QLocale) -> QLocale:
    # Keep the same language and script when matching a regional variant.
    for code in i18n.SUPPORTED_LOCALES:
        locale = QLocale(code)
        if locale.language() == system.language() and locale.script() == system.script():
            return locale
    return QLocale(i18n.DEFAULT_LOCALE)


class _TranslationActions(Protocol):
    gen_tr: Callable[[], None]
    convert_tr: Callable[[], None]


def _compile_translations(*, reveal: bool = False) -> None:
    from ok.ui.qt.debug.diagnosis_page import reveal_in_explorer
    from ok.ui.qt.util.Alert import alert_error

    try:
        i18n.compile_all(i18n.I18N_SRC_DIR, i18n.I18N_OUT_DIR)
        if reveal:
            reveal_in_explorer(i18n.I18N_OUT_DIR)
    except (OSError, ValueError) as exc:
        alert_error(str(exc))


def install_language_patch():
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    from ok.ui.qt.common import config
    from ok.ui.qt.debug.diagnosis_page import DiagnosisPage
    from ok.ui.qt.settings import settings_page

    # ok-script 3.0.27 pairs native names with enum members by index. AUTO may alias a member.
    choices = [
        (lang, label)
        for lang, label in zip(config.Language, settings_page.LANGUAGE_NAMES, strict=False)
        if lang.value.name() in i18n.SUPPORTED_LOCALES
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

    # 3.0.27 binds both actions when the debug menu is created. Its PO converter
    # would otherwise overwrite newer catalogs with any old PO left on disk.
    page = cast(_TranslationActions, DiagnosisPage)
    page.gen_tr = staticmethod(lambda: _compile_translations(reveal=True))
    page.convert_tr = staticmethod(_compile_translations)
    _PATCH_INSTALLED = True
