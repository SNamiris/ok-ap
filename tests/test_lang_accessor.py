import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.data.lang import get_lang_accessor
from tools import gen_lang_stubs


class TestLangAccessor(unittest.TestCase):
    def test_regenerated_stubs_match_checked_in_file(self):
        expected = gen_lang_stubs.TYPED_OUT.read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "_lang_typed.py"
            init = root / "__init__.py"
            init.write_bytes(gen_lang_stubs.INIT_FILE.read_bytes())
            with patch.multiple(gen_lang_stubs, REPO_ROOT=root, TYPED_OUT=output, INIT_FILE=init):
                self.assertEqual(gen_lang_stubs.main(), 0)
            self.assertEqual(output.read_bytes(), expected, "请重新运行 uv run --locked python tools/gen_lang_stubs.py")

    def test_example_module_reads_zh_cn(self):
        accessor = get_lang_accessor("zh_CN")
        self.assertEqual(accessor.example.confirm_button, "确认")

    def test_example_module_reads_en_us(self):
        accessor = get_lang_accessor("en_US")
        self.assertEqual(accessor.example.confirm_button, "Confirm")

    def test_missing_module_returns_empty(self):
        accessor = get_lang_accessor("zh_CN")
        missing = getattr(accessor, "no_such_module", None)
        self.assertEqual(dict(getattr(missing, "_data", None) or {}), {})


if __name__ == "__main__":
    unittest.main()
