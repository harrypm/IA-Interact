"""Headless tests for ia_upload_log (issues #8 / #18).

Run: python -m unittest tests.test_upload_log -v   (from the repo root)
"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ia_upload_log as log  # noqa: E402


class FormatParseTests(unittest.TestCase):
    def test_round_trip_full_line(self):
        line = log.format_line(
            "steam-game-avatars", "Games/A (1)/184x184 - full/0.jpg", log.STATUS_UPLOADED,
            size=135168, md5="7f3d153acc6786644c2eba0554adfe06",
            local_path=r"D:\x\Games\A (1)\184x184 - full\0.jpg", timestamp=1_700_000_000,
        )
        entry = log.parse_line(line)
        self.assertEqual(entry["identifier"], "steam-game-avatars")
        self.assertEqual(entry["path"], "Games/A (1)/184x184 - full/0.jpg")
        self.assertEqual(entry["status"], "uploaded")
        self.assertEqual(entry["size"], 135168)
        self.assertEqual(entry["md5"], "7f3d153acc6786644c2eba0554adfe06")
        self.assertEqual(entry["local"], r"D:\x\Games\A (1)\184x184 - full\0.jpg")
        self.assertAlmostEqual(entry["timestamp"], 1_700_000_000, delta=1)

    def test_legacy_v12_lines_from_issue_18(self):
        # exact shapes posted in issue #18
        for line, status in (
            ("2026-11-10 18:24:39 | steam-game-avatars | Games/.../184x184 - full/..._full.jpg | uploaded", "uploaded"),
            ("2026-11-10 18:38:09 | steam-game-avatars | Games/.../32x32 - small/....jpg | FAILED", "FAILED"),
            ("2026-11-10 18:38:09 | item | a/b.jpg | skipped (identical)", "skipped (identical)"),
        ):
            entry = log.parse_line(line)
            self.assertIsNotNone(entry, line)
            self.assertEqual(entry["status"], status)
            self.assertIsNone(entry["size"])
            self.assertEqual(entry["md5"], "")

    def test_path_containing_separator_survives(self):
        line = "2026-11-10 18:24:39 | item | odd | name.jpg | uploaded | size=5"
        entry = log.parse_line(line)
        self.assertEqual(entry["path"], "odd | name.jpg")
        self.assertEqual(entry["size"], 5)

    def test_garbage_lines_ignored(self):
        for line in ("", "   ", "hello", "a | b | c", "2026-11-10 | item | path | weird-status"):
            self.assertIsNone(log.parse_line(line), line)

    def test_newlines_in_fields_are_flattened(self):
        line = log.format_line("item", "a/b.txt", "uploaded", local_path="C:\\x\ny")
        self.assertNotIn("\n", line)

    def test_etag_md5(self):
        self.assertEqual(log.etag_md5({"ETag": '"7F3D153ACC6786644C2EBA0554ADFE06"'}),
                         "7f3d153acc6786644c2eba0554adfe06")
        self.assertEqual(log.etag_md5({"ETag": '"abc-2"'}), "")
        self.assertEqual(log.etag_md5({}), "")
        self.assertEqual(log.etag_md5(None), "")


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.ulog = log.UploadLog.in_dir(os.path.join(self.dir, "logs"))
        self.local = os.path.join(self.dir, "0.jpg")
        with open(self.local, "wb") as handle:
            handle.write(b"x" * 100)
        past = time.time() - 3600
        os.utime(self.local, (past, past))

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_creates_dir_and_is_on_disk_immediately(self):
        ok, err = self.ulog.append("item", "a/0.jpg", log.STATUS_UPLOADED, size=100,
                                   md5=log.file_md5(self.local), local_path=self.local)
        self.assertTrue(ok, err)
        # read through a fresh handle: the line must already be on disk
        with open(self.ulog.path, encoding="utf-8") as handle:
            self.assertEqual(len(handle.read().splitlines()), 1)

    def test_last_line_wins(self):
        self.ulog.append("item", "a/0.jpg", log.STATUS_UPLOADED, size=100)
        self.ulog.append("item", "a/0.jpg", log.STATUS_DELETED)
        index = self.ulog.load_index()
        self.assertEqual(index[("item", "a/0.jpg")]["status"], "deleted")

    def test_skip_only_for_uploaded_status(self):
        for status in (log.STATUS_FAILED, log.STATUS_CANCELLED, log.STATUS_DELETED, log.STATUS_MOVED):
            entry = {"status": status, "size": 100, "timestamp": time.time(), "md5": "", "local": ""}
            self.assertFalse(log.logged_upload_matches(entry, self.local)[0], status)

    def test_unchanged_file_matches_by_mtime(self):
        entry = {"status": "uploaded", "size": 100, "timestamp": time.time(), "md5": "", "local": self.local}
        self.assertTrue(log.logged_upload_matches(entry, self.local)[0])

    def test_size_change_never_matches(self):
        entry = {"status": "uploaded", "size": 99, "timestamp": time.time(), "md5": "", "local": self.local}
        self.assertFalse(log.logged_upload_matches(entry, self.local)[0])

    def test_modified_after_upload_falls_back_to_md5(self):
        entry_time = time.time() - 7200  # logged BEFORE the file's mtime
        same = {"status": "uploaded", "size": 100, "timestamp": entry_time,
                "md5": log.file_md5(self.local), "local": self.local}
        self.assertTrue(log.logged_upload_matches(same, self.local)[0])
        other = dict(same, md5="0" * 32)
        self.assertFalse(log.logged_upload_matches(other, self.local)[0])
        legacy = dict(same, md5="", size=None)
        self.assertFalse(log.logged_upload_matches(legacy, self.local)[0])

    def test_md5_not_computed_when_mtime_proves_unchanged(self):
        calls = []

        def md5_spy(path):
            calls.append(path)
            return "x"

        entry = {"status": "uploaded", "size": 100, "timestamp": time.time(), "md5": "y", "local": self.local}
        self.assertTrue(log.logged_upload_matches(entry, self.local, md5_func=md5_spy)[0])
        self.assertEqual(calls, [])

    def test_issue_18_second_run_is_skipped(self):
        """The reported flow: upload 9 files, run again -> all 9 skipped."""
        files = []
        for i in range(9):
            path = os.path.join(self.dir, f"{i}.jpg")
            with open(path, "wb") as handle:
                handle.write(bytes([i]) * (10 + i))
            past = time.time() - 600
            os.utime(path, (past, past))
            files.append((path, f"Games/G/{i}.jpg"))
        for path, remote in files:  # first run, written per file
            self.ulog.append("steam-game-avatars", remote, log.STATUS_UPLOADED,
                             size=os.path.getsize(path), md5=log.file_md5(path), local_path=path)
        index = self.ulog.load_index()
        skipped = [
            remote for path, remote in files
            if log.logged_upload_matches(index.get(("steam-game-avatars", remote)), path)[0]
        ]
        self.assertEqual(len(skipped), 9)
        # a different item is NOT affected
        self.assertIsNone(index.get(("other-item", "Games/G/0.jpg")))

    def test_failed_then_uploaded_counts_as_uploaded(self):
        self.ulog.append("item", "a/0.jpg", log.STATUS_FAILED)
        self.ulog.append("item", "a/0.jpg", log.STATUS_UPLOADED, size=100, local_path=self.local)
        entry = self.ulog.load_index()[("item", "a/0.jpg")]
        self.assertTrue(log.logged_upload_matches(entry, self.local)[0])

    def test_missing_log_is_empty(self):
        self.assertEqual(log.load_index(os.path.join(self.dir, "nope.txt")), {})


if __name__ == "__main__":
    unittest.main()
