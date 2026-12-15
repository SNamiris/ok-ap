import logging
import os

from ok import og
from PySide6.QtCore import QObject

from src.patches.startup_patches import install_startup_patches


class Globals(QObject):
    def __init__(self, exit_event):
        super().__init__()
        # ok-script creates my_app for the desktop launchers and the CLI.
        app = og.app
        if app is not None:
            app.start_controller.STARTED_WINDOW_MIN_SIZE = app.config["supported_resolution"]["min_size"]
        install_startup_patches()
        if os.environ.get("OK_AP_REMOTE_BRIDGE") == "1":
            try:
                from src.remote.local_bridge import start_bridge

                self.remote_bridge = start_bridge(og, exit_event)
            except Exception:
                logging.getLogger(__name__).error("Could not start the local OK-AP bridge")
