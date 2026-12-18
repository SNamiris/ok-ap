import argparse
import ctypes
import os
import sys
from contextlib import closing
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="ok-ap 官方云游戏窗口", add_help=False, allow_abbrev=False)
    parser.add_argument("--help", action="help")
    parser.add_argument("--backend", choices=("browser",), help=argparse.SUPPRESS)
    parser.add_argument("--profile", type=Path, help="云游戏专用浏览器配置目录")
    parser.add_argument(
        "--browser", type=Path, help="指定可信的 Chromium 内核浏览器，优先于云游戏设置，默认使用 Microsoft Edge"
    )
    parser.add_argument("--check", action="store_true", help="等待并验证一帧云游戏画面后退出")
    parser.add_argument("--enter", action="store_true", help="检查时自动点击官网大厅的「继续游戏」，恢复现有串流")
    parser.add_argument("--timeout", type=float, default=120, help="等待串流的秒数")
    args, framework_args = parser.parse_known_args()
    sys.argv[1:] = framework_args
    if args.enter and not args.check:
        parser.error("--enter 需要配合 --check 使用")
    profile = args.profile.resolve() if args.profile else None
    browser = args.browser.resolve() if args.browser else None
    os.chdir(Path(__file__).resolve().parent)
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    from cloud.browser import PROFILE, BrowserSession

    if not args.check:
        from main import main as launch_ok_ap

        return launch_ok_ap(cloud_profile=profile or PROFILE, cloud_browser=browser)

    from cloud.launcher import check, saved_cloud_browser

    with closing(BrowserSession(profile or PROFILE, browser or saved_cloud_browser())) as session:
        session.start_browser()
        check(session, args.timeout, args.enter)


if __name__ == "__main__":
    main()
