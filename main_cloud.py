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
    parser.add_argument("--check", action="store_true", help="等待并验证一帧云游戏画面后退出")
    parser.add_argument("--enter", action="store_true", help="检查时自动点击官网大厅的「继续游戏」，恢复现有串流")
    parser.add_argument("--timeout", type=float, default=120, help="等待串流的秒数")
    args, framework_args = parser.parse_known_args()
    sys.argv[1:] = framework_args
    if args.enter and not args.check:
        parser.error("--enter 需要配合 --check 使用")
    profile = args.profile.resolve() if args.profile else None
    os.chdir(Path(__file__).resolve().parent)
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    from cloud.browser import PROFILE, BrowserSession
    from cloud.launcher import check, configure

    with closing(BrowserSession(profile or PROFILE)) as session:
        session.start_browser()
        if args.check:
            check(session, args.timeout, args.enter)
        else:
            configure(session)
            from main import main as launch_ok_ap

            launch_ok_ap()


if __name__ == "__main__":
    main()
