import logging
import os

from ok.util.GlobalConfig import (
    CREATE_DESKTOP_SHORTCUT,
    CREATE_START_MENU_SHORTCUT,
    create_basic_options,
    is_portable_install,
)

from cloud.launcher import CLOUD_CONFIG_FOLDER, WindowChoiceApp, cloud_options
from src.config import config
from src.core.i18n import ensure_mo_compiled


def main(*, debug=False, cloud_profile=None, cloud_browser=None):
    import pyappify

    ensure_mo_compiled()
    launch_config = config.copy()
    launch_config["onetime_tasks"] = [
        ["cloud.window_route", name] if name in ("RunRouteTask", "SuperQueueTask") else [module, name]
        for module, name in config["onetime_tasks"]
    ]
    launch_config["global_configs"] = [*launch_config.get("global_configs", ()), cloud_options]
    if cloud_profile is not None:
        launch_config["config_folder"] = CLOUD_CONFIG_FOLDER
        launch_config.pop("child_session", None)
    if debug:
        launch_config["debug"] = True

    if pyappify.is_package_install():
        # A CMD-only update can put the verified launcher inside data/apps/ok-ap.
        try:
            pyappify.install_portable_launcher()
        except (OSError, RuntimeError, ValueError) as error:
            logging.warning("Could not restore ok-ap.exe. The CMD entry point is still available. %s", error)
    elif not pyappify.pyappify_version:
        # Source checkouts and legacy snapshots have no updater.
        os.environ.setdefault("OK_DISABLE_PYAPPIFY", "1")

    # PyAppify 2 direct EXE and CMD launches use the archive marker instead of PYAPPIFY_VERSION.
    if pyappify.pyappify_version or is_portable_install(pyappify):
        WindowChoiceApp(launch_config, cloud_profile=cloud_profile, cloud_browser=cloud_browser).start()
        return

    # Headless CLI runs from source still consult Basic Options before creating shortcuts.
    shortcut_defaults = {CREATE_DESKTOP_SHORTCUT: False, CREATE_START_MENU_SHORTCUT: False}
    basic_options = create_basic_options(enable_blur=callable(launch_config.get("blur_area")))
    basic_options.default_config.update(shortcut_defaults)
    launch_config["global_configs"] = [*launch_config.get("global_configs", ()), basic_options]

    app = WindowChoiceApp(launch_config, cloud_profile=cloud_profile, cloud_browser=cloud_browser)
    # ok-script rewrites shortcut defaults during Basic Options registration.
    basic_options.default_config.update(shortcut_defaults)
    app.start()


if __name__ == "__main__":
    main()
