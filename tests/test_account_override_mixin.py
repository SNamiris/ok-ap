import unittest

from src.account.context import AccountScope, coerce_value
from src.account.override_mixin import AccountOverrideMixin


class TestAccountOverrideMixin(unittest.TestCase):
    def test_nested_failure_restores_the_outer_view_then_the_framework_config(self):
        class Task(AccountOverrideMixin):
            default_config = {"count": 1, "items": []}

        task = Task()
        original = task.config = {"count": 2, "items": ["original"]}
        outer = AccountScope("acc_00000000000a", "first", lambda name: {"count": "3"})
        inner = AccountScope("acc_00000000000b", "second", lambda name: {"count": "4"})
        with task.use_account(outer):
            settings = task.config
            self.assertEqual(task._sub_task_cfg("count"), 3)
            with task.use_account(AccountScope(inner.account_id, inner.username)):
                self.assertEqual(task._sub_task_cfg("count"), 2)
                self.assertIsNot(task.config, original)
            with self.assertRaisesRegex(RuntimeError, "cancelled"), task.use_account(inner, options={"count": 5}):
                self.assertEqual((task.current_account_id, task.current_user), (inner.account_id, "second"))
                self.assertEqual(task._sub_task_cfg("count"), 5)
                task.config["items"].append("inner")
                raise RuntimeError("cancelled")
            self.assertIs(task.account_scope, outer)
            self.assertIs(task.config, settings)
            self.assertEqual(task.config, {"count": 3, "items": ["original"]})
        self.assertIs(task.config, original)
        self.assertEqual((task.current_account_id, task.current_user), ("", ""))

    def test_unbound_display_name_never_selects_an_account(self):
        with self.assertRaises(ValueError):
            AccountScope("first")
        with self.assertRaises(ValueError):
            AccountScope(username="first")
        task = AccountOverrideMixin()
        task.config = {"count": 2}
        task.current_user = "first"
        self.assertEqual(task.account_scope, AccountScope())
        self.assertEqual(task._sub_task_cfg("count"), 2)

    def test_coerce_bool_from_string_true(self):
        result = coerce_value(True, "true")
        self.assertTrue(result)

    def test_coerce_bool_from_string_false(self):
        result = coerce_value(False, "false")
        self.assertFalse(result)

    def test_coerce_bool_from_bool(self):
        self.assertFalse(coerce_value(True, False))
        self.assertTrue(coerce_value(False, True))

    def test_coerce_int_from_string(self):
        result = coerce_value(42, "100")
        self.assertEqual(result, 100)
        self.assertIsInstance(result, int)

    def test_coerce_int_invalid_string(self):
        result = coerce_value(42, "abc")
        self.assertEqual(result, 42)

    def test_coerce_float(self):
        result = coerce_value(1.5, "2.5")
        self.assertEqual(result, 2.5)
        self.assertIsInstance(result, float)

    def test_coerce_list_passthrough(self):
        base = [1, 2, 3]
        override = [4, 5]
        result = coerce_value(base, override)
        self.assertEqual(result, [4, 5])

    def test_coerce_list_mismatch_returns_base(self):
        result = coerce_value([1, 2], "not a list")
        self.assertEqual(result, [1, 2])

    def test_coerce_str(self):
        result = coerce_value("hello", 123)
        self.assertEqual(result, "123")

    def test_coerce_none_passthrough(self):
        self.assertIsNone(coerce_value(None, None))
        self.assertEqual(coerce_value("a", None), None)
        self.assertEqual(coerce_value(None, "b"), "b")


if __name__ == "__main__":
    unittest.main()
