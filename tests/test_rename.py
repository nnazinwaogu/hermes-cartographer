"""Rename planning, refusals, warnings, byte-offset splicing and apply."""

from __future__ import annotations

import ast
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _util import FIXTURES, load_plugin, load_submodule

errors = load_submodule("carto.errors")
indexer = load_submodule("carto.indexer")
query = load_submodule("carto.query")
rename = load_submodule("carto.rename")
settings_module = load_submodule("carto.settings")
store_module = load_submodule("carto.store")

tools = load_plugin().tools
Settings = settings_module.Settings


class RenameTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        shutil.copytree(FIXTURES / "project_a", self.root)
        self.db = Path(self._tmp.name) / "index.db"
        indexer.sync(self.root, Settings(), db_path=self.db)
        self.store = store_module.Store(self.db, self.root)
        self.addCleanup(self.store.close)

    def plan(self, old, new, **kwargs):
        return rename.plan_rename(self.root, self.store, Settings(), old, new, **kwargs)

    def apply(self, plan):
        return rename.apply_rename(
            self.root, self.store, plan, Settings(), write_guard=lambda _path: None
        )

    def test_dry_run_diff(self):
        before = (self.root / "helpers.py").read_bytes()

        plan = self.plan("describe", "summarize")

        self.assertEqual(plan.files, ["helpers.py"])
        self.assertEqual(plan.replacements, 1)
        changed = [
            line
            for line in plan.diff.splitlines()
            if line[:1] in "+-" and not line.startswith(("+++", "---"))
        ]
        self.assertEqual(changed, ["-def describe(engine):", "+def summarize(engine):"])
        self.assertEqual((self.root / "helpers.py").read_bytes(), before)

    def test_apply_then_reparse(self):
        plan = self.plan("describe", "summarize")
        written = self.apply(plan)

        self.assertEqual(written, 1)
        for path in self.root.glob("*.py"):
            if path.name != "broken.py":
                ast.parse(path.read_text(encoding="utf-8"))
        self.assertTrue(self.store.has_symbol("summarize"))
        self.assertFalse(self.store.has_symbol("describe"))
        refs, _meta = query.find_references(self.store, "describe")
        self.assertEqual(refs, [])

    def test_apply_checks_every_target_before_writing(self):
        plan = self.plan("run", "execute")
        before = {path: (self.root / path).read_bytes() for path in plan.files}
        seen = []

        def guard(path):
            seen.append(path)
            return "Write denied: protected" if path.endswith("usecore.py") else None

        with self.assertRaisesRegex(errors.CartoError, "rename refused: Write denied"):
            rename.apply_rename(
                self.root, self.store, plan, Settings(), write_guard=guard
            )

        self.assertEqual(seen, [str(self.root / path) for path in plan.files])
        for path, data in before.items():
            self.assertEqual((self.root / path).read_bytes(), data)

    def test_refuses_existing_symbol(self):
        with self.assertRaisesRegex(errors.CartoError, "already exists"):
            self.plan("describe", "build")

    def test_refuses_invalid_identifier(self):
        cases = {
            "same name": ("describe", "describe"),
            "not a Python identifier": ("describe", "not an id"),
            "keyword": ("describe", "class"),
            "builtin": ("describe", "print"),
            "supports Python only": ("no_such_symbol", "other"),
        }
        for expected, (old, new) in cases.items():
            with self.subTest(expected):
                with self.assertRaisesRegex(errors.CartoError, expected):
                    self.plan(old, new)

    def test_refuses_non_python_symbol(self):
        js_root = FIXTURES / "project_js"
        js_db = Path(self._tmp.name) / "js-index.db"
        indexer.sync(js_root, Settings(), db_path=js_db)
        store = store_module.Store(js_db, js_root)
        self.addCleanup(store.close)
        with self.assertRaisesRegex(errors.CartoError, "supports Python only"):
            rename.plan_rename(js_root, store, Settings(), "startServer", "bootstrap")

    def test_warns_on_import_alias(self):
        before = (self.root / "aliases.py").read_text(encoding="utf-8")

        plan = self.plan("build", "assemble")

        self.assertTrue(
            any("import alias 'build'" in warning for warning in plan.warnings),
            plan.warnings,
        )
        self.assertEqual(plan.files, ["helpers.py"])
        self.assertEqual((self.root / "aliases.py").read_text(encoding="utf-8"), before)

    def test_apply_refuses_stale_plan(self):
        original = (self.root / "helpers.py").read_text(encoding="utf-8")
        plan = self.plan("describe", "summarize")
        (self.root / "helpers.py").write_text("# edited externally\n" + original, encoding="utf-8")

        with self.assertRaisesRegex(errors.CartoError, "changed since the rename was planned"):
            self.apply(plan)

        text = (self.root / "helpers.py").read_text(encoding="utf-8")
        self.assertIn("# edited externally", text)
        self.assertIn("def describe(engine):", text)

    def test_warns_on_keyword_argument(self):
        (self.root / "caller.py").write_text(
            "def target(x):\n    return x\n\n\ndef call():\n    return helper(target=1)\n",
            encoding="utf-8",
        )
        indexer.sync(self.root, Settings(), db_path=self.db)

        plan = self.plan("target", "renamed")

        self.assertTrue(
            any("keyword argument 'target='" in warning for warning in plan.warnings),
            plan.warnings,
        )
        self.assertEqual(plan.files, ["caller.py"])

    def test_method_attributes_forced(self):
        plan = self.plan("run", "execute")

        self.assertTrue(plan.forced_attributes)
        self.assertEqual(plan.files, ["core.py", "usecore.py"])
        self.assertEqual(plan.replacements, 2)

        self.apply(plan)

        for path in self.root.glob("*.py"):
            if path.name != "broken.py":
                ast.parse(path.read_text(encoding="utf-8"))
        self.assertIn("engine.execute(1)", (self.root / "usecore.py").read_text(encoding="utf-8"))
        self.assertTrue(self.store.has_symbol("execute"))
        self.assertEqual(self.store.references("run", limit=None), [])

    def test_multiline_attribute_call_renamed(self):
        target = self.root / "multiline.py"
        target.write_text(
            "def use(engine):\n    return (\n        engine\n    ).run(1)\n", encoding="utf-8"
        )
        indexer.sync(self.root, Settings(), db_path=self.db)

        plan = self.plan("run", "execute")
        self.apply(plan)

        text = target.read_text(encoding="utf-8")
        self.assertIn(").execute(1)", text)
        ast.parse(text)

    def test_non_ascii_byte_offsets(self):
        target = self.root / "unicode_case.py"
        target.write_text(
            'def target():\n    return "\u00e9" + target()\n', encoding="utf-8"
        )
        indexer.sync(self.root, Settings(), db_path=self.db)

        plan = self.plan("target", "renamed")
        self.apply(plan)

        text = target.read_text(encoding="utf-8")
        self.assertIn('return "\u00e9" + renamed()', text)
        ast.parse(text)


class RenameToolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        shutil.copytree(FIXTURES / "project_a", self.root)
        db = Path(self._tmp.name) / "index.db"
        patcher = mock.patch.object(indexer, "db_path_for", return_value=db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._previous_settings = tools._SETTINGS
        tools._SETTINGS = Settings(roots=(self.root,))
        self.addCleanup(setattr, tools, "_SETTINGS", self._previous_settings)

    def call(self, **args):
        return json.loads(tools.symbol_rename({"path": self.root, **args}))

    def test_dry_run_is_default(self):
        before = (self.root / "helpers.py").read_bytes()

        payload = self.call(old="describe", new="summarize")

        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["applied"])
        self.assertEqual(payload["files_changed"], 1)
        self.assertEqual(payload["replacements"], 1)
        self.assertIn("+def summarize(engine):", payload["diff"])
        self.assertIn("forced_attributes", payload)
        self.assertEqual((self.root / "helpers.py").read_bytes(), before)

    def test_apply_writes(self):
        with mock.patch.object(tools, "_host_write_guard", return_value=None):
            payload = self.call(old="describe", new="summarize", dry_run=False)

        self.assertTrue(payload["applied"])
        self.assertFalse(payload["dry_run"])
        self.assertIn("def summarize", (self.root / "helpers.py").read_text(encoding="utf-8"))

    def test_apply_refused_by_host_guard(self):
        before = (self.root / "helpers.py").read_bytes()

        with mock.patch.object(
            tools, "_host_write_guard", return_value="Write denied: protected file"
        ):
            payload = self.call(old="describe", new="summarize", dry_run=False)

        self.assertIn("rename refused: Write denied", payload["error"])
        self.assertEqual((self.root / "helpers.py").read_bytes(), before)

    def test_apply_outside_allowed_roots_is_refused(self):
        before = (self.root / "helpers.py").read_bytes()
        tools._SETTINGS = Settings(roots=())

        with mock.patch.object(tools, "_host_write_guard", return_value=None) as guard:
            payload = self.call(old="describe", new="summarize", dry_run=False)

        self.assertIn("outside the configured roots", payload["error"])
        self.assertEqual((self.root / "helpers.py").read_bytes(), before)
        guard.assert_not_called()

        dry = self.call(old="describe", new="summarize")
        self.assertTrue(dry["dry_run"])
        self.assertIn("+def summarize(engine):", dry["diff"])

    def test_apply_allowed_inside_session_dir(self):
        tools._SETTINGS = Settings(roots=())

        with (
            mock.patch.object(tools.Path, "cwd", return_value=self.root.parent),
            mock.patch.object(tools, "_host_write_guard", return_value=None),
        ):
            payload = self.call(old="describe", new="summarize", dry_run=False)

        self.assertTrue(payload["applied"])
        self.assertIn("def summarize", (self.root / "helpers.py").read_text(encoding="utf-8"))

    def test_host_guard_fails_closed_without_module(self):
        with mock.patch.dict(sys.modules, {"agent": None, "agent.file_safety": None}):
            denial = tools._host_write_guard("C:/tmp/protected")

        self.assertIn("unavailable", denial)

    def test_refusal_is_error_envelope(self):
        payload = self.call(old="describe", new="class")
        self.assertIn("error", payload)
        self.assertIn("hint", payload)


if __name__ == "__main__":
    unittest.main()
