"""进入软件时自动检查更新 + 升级失败降级到原版本。

零外联：网络、线程、安装进程全部 mock。数据根用 AQA_DATA_DIR 换到临时目录，
update.jsonl 和 pending.json 都落进去，不碰真实账本。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import dashboard, updater

LOG = updater.UPDATE_LOG


class _Isolated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"AQA_DATA_DIR": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        with updater._lock:
            updater._state["last_upgrade"] = None
        updater._set("check", status="idle", latest=None, newer=False,
                     error=None)
        updater._set("download", status="idle", file=None)
        dashboard._QUITTING.clear()
        self.addCleanup(dashboard._QUITTING.clear)

    def _logs(self):
        p = self.root / "data" / "logs" / LOG
        if not p.is_file():
            return []
        return [json.loads(line) for line in
                p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _pending(self, body):
        p = updater._pending_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(body), encoding="utf-8")
        return p


class TestAutoCheckOnStart(_Isolated):
    def test_non_full_mode_skips_check_but_still_returns_ok(self):
        with mock.patch.object(updater, "ui_mode", return_value="source"), \
                mock.patch.object(updater, "start_check") as sc:
            r = updater.auto_check_on_start()
        self.assertTrue(r["ok"])
        self.assertEqual(r["skipped"], "not_full")
        sc.assert_not_called()

    def test_full_mode_starts_async_check_and_logs_it(self):
        with mock.patch.object(updater, "ui_mode", return_value="full"), \
                mock.patch.object(updater, "start_check",
                                  return_value={"status": "checking"}) as sc:
            r = updater.auto_check_on_start()
        self.assertTrue(r["ok"])
        self.assertTrue(r["started"])
        sc.assert_called_once_with()
        self.assertIn("startup_check", [x["action"] for x in self._logs()])

    def test_cleanup_failure_degrades_without_raising(self):
        # 启动路径上的任何异常都不许冒泡：返回 ok=True 代表「没挡住启动」。
        with mock.patch.object(updater, "cleanup_stale",
                               side_effect=RuntimeError("boom")), \
                mock.patch.object(updater, "start_check") as sc:
            r = updater.auto_check_on_start()
        self.assertTrue(r["ok"])
        self.assertTrue(r["degraded"])
        self.assertIn("boom", r["error"])
        sc.assert_not_called()
        self.assertIn("startup_error", [x["action"] for x in self._logs()])

    def test_start_check_failure_degrades(self):
        with mock.patch.object(updater, "ui_mode", return_value="full"), \
                mock.patch.object(updater, "start_check",
                                  side_effect=OSError("net down")):
            r = updater.auto_check_on_start()
        self.assertTrue(r["ok"])
        self.assertTrue(r["degraded"])
        self.assertIn("OSError", r["error"])

    def test_log_write_failure_never_breaks_startup(self):
        with mock.patch.object(updater, "ui_mode", return_value="full"), \
                mock.patch.object(updater, "start_check",
                                  return_value={"status": "checking"}), \
                mock.patch.object(updater.appdirs, "logs_dir",
                                  side_effect=OSError("read-only")):
            r = updater.auto_check_on_start()
        self.assertTrue(r["ok"])
        self.assertTrue(r["started"])


class TestUpgradePending(_Isolated):
    def test_no_pending_returns_none(self):
        self.assertIsNone(updater._resolve_pending())
        self.assertIsNone(updater.snapshot()["last_upgrade"])

    def test_corrupt_pending_is_ignored(self):
        updater._pending_path().parent.mkdir(parents=True, exist_ok=True)
        updater._pending_path().write_text("{not json", encoding="utf-8")
        self.assertIsNone(updater._resolve_pending())

    def test_successful_upgrade_clears_pending_and_logs(self):
        p = self._pending({"from": "1.0.0", "to": updater.APP_VERSION,
                           "ts": 1})
        r = updater._resolve_pending()
        self.assertTrue(r["ok"])
        self.assertEqual(r["version"], updater.APP_VERSION)
        self.assertFalse(p.exists())
        self.assertIn("upgrade_ok", [x["action"] for x in self._logs()])
        self.assertTrue(updater.snapshot()["last_upgrade"]["ok"])

    def test_failed_upgrade_keeps_current_version_and_is_visible(self):
        p = self._pending({"from": updater.APP_VERSION, "to": "99.99.99",
                           "ts": 1})
        r = updater._resolve_pending()
        self.assertFalse(r["ok"])
        self.assertEqual(r["version"], updater.APP_VERSION)
        self.assertIn("继续使用", r["reason"])
        self.assertFalse(p.exists())
        self.assertIn("upgrade_failed", [x["action"] for x in self._logs()])
        # 结果必须能经 /api/app/update/progress 带出去，界面才回显得了
        snap = updater.snapshot()["last_upgrade"]
        self.assertFalse(snap["ok"])
        snap["ok"] = True                     # 改副本不许污染内部状态
        self.assertFalse(updater.snapshot()["last_upgrade"]["ok"])

    def test_startup_resolves_pending_before_check(self):
        self._pending({"from": "1.0.0", "to": "99.99.99", "ts": 1})
        with mock.patch.object(updater, "ui_mode", return_value="full"), \
                mock.patch.object(updater, "start_check",
                                  return_value={"status": "checking"}):
            r = updater.auto_check_on_start()
        self.assertFalse(r["last_upgrade"]["ok"])
        self.assertFalse(updater._pending_path().exists())

    def test_target_version_from_setup_delta_and_fallback(self):
        self.assertEqual(updater.target_version("AIQuant-Setup-1.7.2.exe"),
                         "1.7.2")
        self.assertEqual(
            updater.target_version("AIQuant-Delta-1.5.39-to-1.7.2.exe"),
            "1.7.2")
        updater._set("check", latest="8.8.8")
        self.assertEqual(updater.target_version("weird-name.exe"), "8.8.8")
        updater._set("check", latest=None)


class TestSpawnWritesPending(_Isolated):
    def _ready_package(self, name):
        d = self.root / "data" / "update"
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        p.write_bytes(b"MZ" + b"0" * 64)
        updater._set("download", status="done", file=str(p), total=p.stat().st_size)
        return p

    def test_popen_success_writes_pending_and_logs(self):
        self._ready_package("AIQuant-Setup-9.9.9.exe")
        with mock.patch.object(updater.subprocess, "Popen") as popen:
            updater.spawn_setup_then_quit()
        popen.assert_called_once()
        self.assertEqual(updater._read_pending()["to"], "9.9.9")
        self.assertIn("upgrade_spawned", [x["action"] for x in self._logs()])

    def test_popen_failure_leaves_no_pending_and_raises(self):
        self._ready_package("AIQuant-Setup-9.9.9.exe")
        with mock.patch.object(updater.subprocess, "Popen",
                               side_effect=OSError("no cmd")):
            with self.assertRaises(OSError):
                updater.spawn_setup_then_quit()
        self.assertIsNone(updater._read_pending())


class TestApplyFailureFallback(_Isolated):
    """启动安装链失败 = 不许退出，留在当前版本继续用。"""

    def test_spawn_failure_clears_quitting_and_returns_500(self):
        fake = mock.Mock()
        with mock.patch.object(updater, "prepare_apply",
                               return_value={"ok": True}), \
                mock.patch.object(dashboard, "_quit_preview",
                                  return_value={"count": 0}), \
                mock.patch.object(updater, "spawn_setup_then_quit",
                                  side_effect=OSError("no cmd")):
            dashboard.Handler._post_update_apply(fake, {"confirm": True})
        self.assertFalse(dashboard._QUITTING.is_set())
        status, payload = fake._json.call_args.args
        self.assertEqual(status, 500)
        self.assertFalse(payload["ok"])
        self.assertIn("继续使用", payload["error"])
        self.assertIn("no cmd", payload["error"])


class TestStartupUiFallback(unittest.TestCase):
    """前端必须把「升级失败」和「静默退出」区分开，别停在『正在退出…』。"""

    def setUp(self):
        p = Path(__file__).resolve().parent.parent / "tools/ui/js/app-exit.js"
        self.src = p.read_text(encoding="utf-8")

    def test_apply_reads_response_and_shows_failure(self):
        self.assertIn("重试升级", self.src)
        self.assertIn("if (r && !r.ok)", self.src)

    def test_startup_surfaces_last_upgrade_without_popup(self):
        self.assertIn("last_upgrade", self.src)
        self.assertIn("已继续使用", self.src)


if __name__ == "__main__":
    unittest.main()
