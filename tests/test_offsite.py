"""live/offsite.py 的测试。全程 tmp 隔离，不碰真实账本与真实配置。"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from live import offsite


def _zip(p: Path, body: str = "{}") -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("autotrade_state.json", body)


class OffsiteCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.src = self.base / "backups"
        self.dest = self.base / "offsite"
        self.logs = self.base / "logs"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sync(self, **kw):
        return offsite.sync(self.dest, src=self.src, logs=self.logs, config={}, **kw)

    def _log_rows(self) -> list[dict]:
        p = self.logs / offsite.LOG_NAME
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]

    def test_not_configured_is_quiet(self):
        r = offsite.sync(src=self.src, logs=self.logs, config={})
        self.assertTrue(r["ok"])
        self.assertEqual(r["skipped"], "not_configured")
        self.assertFalse(self.dest.exists())

    def test_copies_verified_zip(self):
        _zip(self.src / "165106125" / "2026-12-17.zip", '{"closed":53}')
        r = self._sync()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["copied"], ["165106125/2026-12-17.zip"])
        target = self.dest / "165106125" / "2026-12-17.zip"
        self.assertTrue(target.is_file())
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(),
                         hashlib.sha256((self.src / "165106125" / "2026-12-17.zip").read_bytes()).hexdigest())
        self.assertEqual([x["action"] for x in self._log_rows()], ["copied"])

    def test_second_run_is_idempotent(self):
        _zip(self.src / "165106125" / "2026-12-17.zip")
        self._sync()
        r = self._sync()
        self.assertEqual(r["skipped"], ["165106125/2026-12-17.zip"])
        self.assertEqual(r["copied"], [])

    def test_changed_target_is_overwritten_atomically(self):
        _zip(self.src / "165106125" / "2026-12-17.zip", '{"closed":53}')
        self._sync()
        target = self.dest / "165106125" / "2026-12-17.zip"
        target.write_bytes(b"corrupted")
        r = self._sync()
        self.assertIn("165106125/2026-12-17.zip", r["copied"])
        with zipfile.ZipFile(target) as zf:
            self.assertIsNone(zf.testzip())
        self.assertEqual(list((self.dest / "165106125").glob("*.tmp")), [])

    def test_bad_zip_never_reaches_offsite(self):
        bad = self.src / "165106125" / "2026-12-16.zip"
        bad.parent.mkdir(parents=True)
        bad.write_bytes(b"not a zip")
        _zip(self.src / "277733809" / "2026-12-17.zip")
        r = self._sync()
        self.assertFalse(r["ok"])
        self.assertEqual(r["failed"], ["165106125/2026-12-16.zip"])
        self.assertFalse((self.dest / "165106125" / "2026-12-16.zip").exists())
        self.assertTrue((self.dest / "277733809" / "2026-12-17.zip").is_file())

    def test_target_side_rotation(self):
        for i in range(16):
            _zip(self.src / "165106125" / f"2026-12-{i + 1:02d}.zip")
        r = self._sync()
        self.assertEqual(len(r["pruned"]), 2)  # 16 份留最近 14
        self.assertEqual(len(list((self.dest / "165106125").glob("*.zip"))), 14)
        self.assertTrue((self.dest / "165106125" / "2026-12-16.zip").is_file())
        self.assertFalse((self.dest / "165106125" / "2026-12-01.zip").exists())

    def test_foreign_files_in_target_are_untouched(self):
        sub = self.dest / "165106125"
        sub.mkdir(parents=True)
        (sub / "note.txt").write_text("mine", encoding="utf-8")
        _zip(self.src / "165106125" / "2026-12-17.zip")
        self._sync()
        self.assertEqual((sub / "note.txt").read_text(encoding="utf-8"), "mine")

    def test_missing_source_reports_not_ok(self):
        r = self._sync()
        self.assertFalse(r["ok"])
        self.assertIn("备份目录不存在", r["error"])


if __name__ == "__main__":
    unittest.main()
