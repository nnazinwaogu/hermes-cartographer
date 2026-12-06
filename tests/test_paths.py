"""Apply-root containment for rename writes."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from _util import load_submodule

paths = load_submodule("carto.paths")
Settings = load_submodule("carto.settings").Settings


class ProjectRootTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_plain_cwd_without_roots_is_rejected(self):
        plain = self.base / "plain"
        plain.mkdir()
        self.assertIsNone(paths.project_root(Settings(), cwd=plain))

    def test_marker_root_is_used_without_roots(self):
        project = self.base / "project"
        nested = project / "src" / "pkg"
        nested.mkdir(parents=True)
        (project / ".git").mkdir()
        self.assertEqual(paths.project_root(Settings(), cwd=nested), project.resolve())

    def test_configured_root_must_contain_cwd(self):
        root = self.base / "root"
        cwd = root / "src"
        cwd.mkdir(parents=True)
        self.assertEqual(
            paths.project_root(Settings(roots=(root,)), cwd=cwd), root.resolve()
        )
        self.assertIsNone(
            paths.project_root(Settings(roots=(root,)), cwd=self.base / "elsewhere")
        )

    def test_nearest_configured_root_wins(self):
        parent = self.base / "parent"
        nested = parent / "nested"
        cwd = nested / "src"
        cwd.mkdir(parents=True)
        self.assertEqual(
            paths.project_root(Settings(roots=(parent, nested)), cwd=cwd), nested.resolve()
        )


class ApplyRootTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.session = base / "session"
        self.outside = base / "outside"
        self.session.mkdir()
        self.outside.mkdir()

    def error(self, root, settings=None, session=None):
        return paths.apply_root_error(
            root,
            settings if settings is not None else Settings(),
            session_dir=session if session is not None else self.session,
        )

    def test_equal_to_session_dir_allowed(self):
        self.assertIsNone(self.error(self.session))

    def test_inside_session_dir_allowed(self):
        child = self.session / "src"
        child.mkdir()
        self.assertIsNone(self.error(child))

    def test_outside_session_dir_refused(self):
        self.assertIn("outside the configured roots", self.error(self.outside))

    def test_sibling_prefix_is_not_inside(self):
        sibling = self.session.with_name("session-evil")
        sibling.mkdir()
        self.assertIsNotNone(self.error(sibling))

    def test_configured_root_allows_outside_session(self):
        self.assertIsNone(self.error(self.outside, Settings(roots=(self.outside,))))

    def test_stale_configured_root_is_ignored(self):
        missing = Path(self._tmp.name) / "missing"
        self.assertIn(
            "outside the configured roots",
            self.error(self.outside, Settings(roots=(missing,))),
        )


if __name__ == "__main__":
    unittest.main()
