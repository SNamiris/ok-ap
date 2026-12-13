from __future__ import annotations

_PATCH_INSTALLED = False


def install_startup_patches():
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    from src.patches.capture_timestamp_patch import install_capture_timestamp_patch
    from src.patches.cascade_dropdown_patch import install_cascade_dropdown_patch
    from src.patches.child_session_patch import install_child_session_patch
    from src.patches.key_mapping_settings_patch import install_key_mapping_settings_patch
    from src.patches.manual_screenshot_patch import install_manual_screenshot_patch
    from src.patches.native_background import install_native_background_patch
    from src.patches.no_frame_task_patch import install_no_frame_task_patch
    from src.patches.ocr_text_fix_patch import install_ocr_text_fix_patch
    from src.patches.overlay_blur_persist_patch import install_overlay_blur_persist_patch
    from src.patches.screenshot_sidecar_patch import install_screenshot_sidecar_patch
    from src.patches.start_login_page_patch import install_start_login_page_patch
    from src.patches.task_config_lock_patch import install_task_config_lock_patch
    from src.patches.task_login_patch import install_task_login_patch

    install_cascade_dropdown_patch()
    install_capture_timestamp_patch()
    install_child_session_patch()
    install_key_mapping_settings_patch()
    install_manual_screenshot_patch()
    install_native_background_patch()
    install_no_frame_task_patch()
    install_ocr_text_fix_patch()
    install_overlay_blur_persist_patch()
    install_screenshot_sidecar_patch()
    install_start_login_page_patch()
    install_task_config_lock_patch()
    install_task_login_patch()
    _PATCH_INSTALLED = True
