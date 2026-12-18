"""日常任务的多账户配置与逐账号执行流程。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.account.context import AccountScope
from src.account.login import login_account
from src.account.store import parse_account_list_text, resolve_account_id
from src.super_queue.shiny import shiny_guard
from src.tasks.account_session import prepare_account_switch

if TYPE_CHECKING:
    from src.core.base_game_task import BaseGameTask
else:
    BaseGameTask = object


class AccountMixin(BaseGameTask):
    """为任务提供多账户轮次执行能力与账号级配置覆盖。

    任务类声明 ``support_multi_account = True``，初始化时调用 ``_init_account_config()``。
    只有 ``login_flow()`` 核对成功后，才为本轮绑定账号配置。
    """

    def _init_account_config(self):
        """注册多账户相关配置。必须在 ``super().__init__`` 之后调用。"""
        self.current_user = ""
        self.current_account_id = ""
        self._logged_in = False

        self.default_config.update(
            {
                "多账户模式": False,
                "多账户独立配置": False,
                "账号列表": "\n",
            }
        )
        self.config_description.update(
            {
                "多账户模式": ("开启后按账号列表逐个切换账号执行"),
                "多账户独立配置": ("开启后同一任务可为不同账号使用不同参数\n在「账号配置」页为每个账号设置要覆盖的项"),
                "账号列表": ("每行一个账号，切换顺序即执行顺序"),
            }
        )
        if not hasattr(self, "config_type") or self.config_type is None:
            self.config_type = {}
        self.config_type["多账户模式"] = {
            "sub_configs": {True: ["多账户独立配置", "账号列表"]},
        }

    def resolve_account_id(self, username: str) -> str:
        """返回账号的稳定唯一标识（``acc_xxxxxxxxxxxx``）。

        通过账号注册表保持同名账号的 ID 跨会话不变。
        需要自定义 ID 规则时可重写本方法。
        """
        return resolve_account_id(username, create_if_missing=True) or username

    def get_account_list(self):
        """Parse the same list format as the account editor, once per distinct identity."""
        entries = parse_account_list_text(self.config_str("账号列表"))
        accounts = {}
        for entry in entries:
            username = entry["username"]
            uid = self.resolve_account_id(username)
            accounts.setdefault(uid, {"account_id": uid, "username": username})
        return list(accounts.values())

    def login_flow(self, username: str) -> bool:
        """允许宿主任务替换登录方式，成功后再开始本轮。"""
        return login_account(self, username)

    def iter_multi_account_context(
        self,
        repeat_times: int = 1,
        empty_accounts_message: str | None = None,
        account_log_suffix: str = "",
    ):
        if not self.config.get("多账户模式", False):
            for index in range(repeat_times):
                yield index, repeat_times
            return

        accounts = self.get_account_list()
        if not accounts:
            if empty_accounts_message:
                self.log_info(empty_accounts_message, notify=True)
            return

        ctx = vars(self).get("queue_context")
        options = ctx.member.options if ctx else {}
        independent = self.config.get("多账户独立配置", False)
        previous = self.current_account_id
        for index, account in enumerate(accounts):
            if shiny_guard.stopped(account["account_id"]):
                raise RuntimeError(self.tr("请先解除闪光保护。"))
            # The previous round may have created home work since the previous check.
            prepare_account_switch(self, ctx, previous=previous, target=account["account_id"])
            username = account["username"]
            self.log_info(
                self.tr("开始第 {idx}/{total} 个账号({suffix}){log_suffix}").format(
                    idx=index + 1, total=len(accounts), suffix=username[-4:], log_suffix=account_log_suffix
                )
            )
            self._logged_in = False
            if self.login_flow(username) is not True:
                raise RuntimeError(self.tr("未能确认切换账号，已停止日常任务。"))
            previous = account["account_id"]
            scope = AccountScope.load(account["account_id"], username=username, independent=independent)
            with self.use_account(scope, options=options):
                yield index, len(accounts)
