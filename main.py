import os

from ok.util.GlobalConfig import CREATE_DESKTOP_SHORTCUT, CREATE_START_MENU_SHORTCUT, create_basic_options

from cloud.launcher import WindowChoiceApp
from src.config import config


def main(*, debug=False, cloud_profile=None):
    import pyappify

    launch_config = config.copy()
    launch_config["onetime_tasks"] = [
        ["cloud.window_route", name] if name == "RunRouteTask" else [module, name]
        for module, name in config["onetime_tasks"]
    ]
    if cloud_profile is not None:
        launch_config["config_folder"] = "configs/cloud"
        launch_config.pop("child_session", None)
    if debug:
        launch_config["debug"] = True

    if pyappify.pyappify_version:
        WindowChoiceApp(launch_config, cloud_profile=cloud_profile).start()
        return

    # Use ok-script 3.0.23+'s official switch to disable PyAppify update/launcher/shortcut hooks in dev checkouts.
    os.environ.setdefault("OK_DISABLE_PYAPPIFY", "1")
    # Headless CLI runs still consult Basic Options before creating shortcuts, so default both off.
    shortcut_defaults = {CREATE_DESKTOP_SHORTCUT: False, CREATE_START_MENU_SHORTCUT: False}
    basic_options = create_basic_options(enable_blur=callable(launch_config.get("blur_area")))
    basic_options.default_config.update(shortcut_defaults)
    launch_config["global_configs"] = [*launch_config.get("global_configs", ()), basic_options]

    app = WindowChoiceApp(launch_config, cloud_profile=cloud_profile)
    # ok-script rewrites shortcut defaults during Basic Options registration.
    basic_options.default_config.update(shortcut_defaults)
    app.start()


if __name__ == "__main__":
    main()
