"""Headless GUI tests: issues #16/#17/#18 + staged Edit mode.

Drives the real IAInteractGUI (withdrawn window) against an in-memory fake
archive.org that models what was live-verified on 2026-11-17:
  - S3 accepts a PUT/copy/delete immediately (200 + ETag md5 / 204), but the
    public /metadata listing only shows the change after "processing";
  - mediatype cannot be patched; tasks summary needs keys.

Run: python -m unittest tests.test_gui_edit_mode -v   (from the repo root)
"""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from urllib.parse import unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ia_interact_gui as gui  # noqa: E402
import ia_upload_log  # noqa: E402

ITEM = "fake-item-ia-interact"
SLOWDOWN_XML = (
    "<?xml version='1.0' encoding='UTF-8'?>\n<Error><Code>SlowDown</Code>"
    "<Message>Please reduce your request rate.</Message>"
    "<Resource>total_tasks_queued exceeds global_limit</Resource></Error>"
)


class FakeResponse:
    def __init__(self, status_code=200, reason="Ok", body="", headers=None, payload=None):
        self.status_code = status_code
        self.reason = reason
        self.text = body if payload is None else json.dumps(payload)
        self.headers = headers or {}
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def iter_content(self, chunk_size=1024):
        data = self.text.encode()
        for i in range(0, len(data), chunk_size):
            yield data[i:i + chunk_size]


class FakeIA:
    """S3 view updates immediately; the public listing only on process()."""

    def __init__(self):
        self.s3 = {}         # path -> bytes  (what S3 accepted)
        self.listed = {}     # path -> bytes  (what /metadata shows)
        self.sources = {}
        self.metadata = {
            "identifier": ITEM, "mediatype": "data", "title": "Fake item",
            "collection": ["test_collection", "community"], "subject": ["alpha", "beta"],
            "curation": "[curator]validator[/curator]",
        }
        self.calls = []
        self.fail_next_puts = 0
        self.slowdown_next_puts = 0
        self.always_fail = set()
        self.forbidden_collections = {"prelinger"}
        self.cancel_after_puts = None
        self.cancel_event = None

    def seed(self, path, data, source="original"):
        self.s3[path] = data
        self.listed[path] = data
        self.sources[path] = source

    def process(self):
        self.listed = dict(self.s3)

    # ---- fake requests API ----
    def _path(self, url):
        parsed = urlparse(url)
        parts = unquote(parsed.path).lstrip("/").split("/", 1)
        return parts[1] if len(parts) > 1 else ""

    def get(self, url, params=None, headers=None, **kw):
        if "s3.us.archive.org" in url and params and params.get("check_limit"):
            return FakeResponse(payload={"over_limit": 0, "detail": {}})
        if "advancedsearch.php" in url:
            docs = [{"identifier": "vhsvault", "title": "The VHS Vault", "item_count": 133830},
                    {"identifier": "vhskids", "title": ["Kid's Shows on VHS"], "item_count": 14446}]
            return FakeResponse(payload={"response": {"numFound": len(docs), "docs": docs}})
        if "services/tasks.php" in url:
            if not (headers or {}).get("Authorization"):
                return FakeResponse(401, "Unauthorized", payload={"success": False})
            return FakeResponse(payload={"success": True, "value": {"summary": {
                "queued": 0 if self.listed == self.s3 else 2, "running": 0, "error": 0, "paused": 0}}})
        if "/metadata/" in url:
            ident = unquote(url.rsplit("/metadata/", 1)[1])
            if ident != ITEM:
                return FakeResponse(payload={})
            files = [{"name": p, "size": str(len(d)), "md5": hashlib.md5(d).hexdigest(),
                      "source": self.sources.get(p, "original")} for p, d in sorted(self.listed.items())]
            return FakeResponse(payload={"metadata": dict(self.metadata), "files": files})
        return FakeResponse(payload={})  # health probe, search, update check

    def put(self, url, headers=None, data=None, **kw):
        return self.request("PUT", url, headers=headers, data=data, **kw)

    def delete(self, url, headers=None, **kw):
        return self.request("DELETE", url, headers=headers, **kw)

    def request(self, method, url, headers=None, data=None, **kw):
        headers = dict(headers or {})
        path = self._path(url)
        self.calls.append((method, path, headers))
        if method == "PUT" and "x-amz-copy-source" in headers:
            source = unquote(headers["x-amz-copy-source"]).lstrip("/").split("/", 1)[1]
            if source not in self.s3:
                return FakeResponse(404, "Not Found", "<Error><Code>NoSuchKey</Code></Error>")
            self.s3[path] = self.s3[source]
            self.sources[path] = "original"
            return FakeResponse(200, "Ok")
        if method == "PUT":
            body = b""
            if data is not None:
                while True:
                    chunk = data.read(65536)
                    if not chunk:
                        break
                    body += chunk
            puts = sum(1 for c in self.calls if c[0] == "PUT" and "x-amz-copy-source" not in c[2])
            if self.cancel_after_puts is not None and puts > self.cancel_after_puts:
                self.cancel_event.set()
                return FakeResponse(500, "Internal Server Error")
            if self.slowdown_next_puts:
                self.slowdown_next_puts -= 1
                return FakeResponse(503, "Slow Down", SLOWDOWN_XML)
            if path in self.always_fail:
                return FakeResponse(500, "Internal Server Error")
            if self.fail_next_puts:
                self.fail_next_puts -= 1
                return FakeResponse(500, "Internal Server Error")
            self.s3[path] = body
            self.sources[path] = "original"
            md5 = hashlib.md5(body).hexdigest()
            return FakeResponse(200, "Ok", headers={"ETag": f'"{md5}"'})
        if method == "DELETE":
            self.s3.pop(path, None)
            return FakeResponse(204, "No Content")
        return FakeResponse(400, "Bad Request")

    def post(self, url, data=None, headers=None, **kw):
        ops = json.loads(data["-patch"])
        self.calls.append(("POST", "metadata", {"ops": ops}))
        for op in ops:
            key = op["path"][1:]
            if key == "mediatype":
                return FakeResponse(400, "Bad Request",
                                    payload={"success": False, "error": "Not authorized to update mediatype"})
            if key == "collection":
                # live-verified 2026-12-10: add-only, and only where authorized
                current = self.metadata.get("collection") or []
                current = current if isinstance(current, list) else [current]
                wanted = op.get("value") or []
                wanted = wanted if isinstance(wanted, list) else [wanted]
                if any(c not in wanted for c in current):
                    return FakeResponse(400, "Bad Request", payload={
                        "success": False, "error": "Not authorized to remove collection(s)"})
                if any(c in self.forbidden_collections for c in wanted):
                    return FakeResponse(400, "Bad Request", payload={
                        "success": False, "error": "Not authorized to add collection(s)"})
        for op in ops:
            key = op["path"][1:]
            if op["op"] == "remove":
                self.metadata.pop(key, None)
            else:
                self.metadata[key] = op["value"]
        return FakeResponse(payload={"success": True, "task_id": 1})


class GuiTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fake = FakeIA()
        cls._saved = {name: getattr(gui.requests, name) for name in ("get", "put", "delete", "request", "post")}
        for name in cls._saved:
            setattr(gui.requests, name, getattr(cls.fake, name))
        # modal helpers must not block a withdrawn test window
        cls._saved_tk = (gui.tk.Toplevel.wait_visibility, gui.tk.Toplevel.grab_set)
        gui.tk.Toplevel.wait_visibility = lambda self, *a: None
        gui.tk.Toplevel.grab_set = lambda self, *a: None
        cls.messages = []
        cls._saved_mb = {n: getattr(gui.messagebox, n) for n in ("showinfo", "showerror", "showwarning", "askyesno")}
        for name in ("showinfo", "showerror", "showwarning"):
            setattr(gui.messagebox, name, lambda *a, _n=name, **k: cls.messages.append((_n, a)))
        gui.messagebox.askyesno = lambda *a, **k: True
        gui.IAInteractGUI._maybe_auto_check = lambda self: None
        gui.IAInteractGUI.refresh_account_repositories = lambda self: None
        cls.root = gui.IAInteractGUI()
        cls.root.withdraw()
        cls.root.login_frame.destroy()
        cls.root.access_key, cls.root.secret_key = "TESTKEY", "TESTSECRET"
        cls.root._build_main_screen()
        cls.root.retry_var.set(1)
        cls.root._ia_alive = True
        cls.root.upload_log = ia_upload_log.UploadLog.in_dir(os.path.join(cls.tmp.name, "log"))
        cls.root.keep_old_var.set(True)

    @classmethod
    def tearDownClass(cls):
        for name, fn in cls._saved.items():
            setattr(gui.requests, name, fn)
        gui.tk.Toplevel.wait_visibility, gui.tk.Toplevel.grab_set = cls._saved_tk
        for name, fn in cls._saved_mb.items():
            setattr(gui.messagebox, name, fn)
        cls.root.destroy()
        cls.tmp.cleanup()

    def pump(self, condition, timeout=15.0, settle=0.3):
        """Run the REAL Tk mainloop until ``condition()`` holds (worker
        threads marshal their after() calls through a running mainloop, as
        in the app), then keep it running ``settle`` s for trailing calls."""
        end = time.time() + timeout
        state = {"ok": False, "met_at": None}

        def check():
            now = time.time()
            if state["met_at"] is None and condition():
                state["ok"] = True
                state["met_at"] = now
            if state["met_at"] is not None and now - state["met_at"] >= settle:
                self.root.quit()
                return
            if now > end:
                self.root.quit()
                return
            self.root.after(20, check)

        self.root.after(20, check)
        self.root.mainloop()
        if not state["ok"]:
            self.fail("timed out waiting for the GUI")
        return True

    def status(self):
        return self.root.status_text.get("1.0", "end")

    def local_file(self, name, data):
        path = os.path.join(self.tmp.name, "local", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data)
        past = time.time() - 600
        os.utime(path, (past, past))
        return path

    def wait_idle(self):
        self.pump(lambda: str(self.root.upload_button["state"]) == "normal" and not self.root._edit_apply_running)

    def clear_status(self):
        self.root.status_text.configure(state="normal")
        self.root.status_text.delete("1.0", "end")
        self.root.status_text.configure(state="disabled")

    def load_item(self):
        self.root.repo_var.set(ITEM)
        self.root.load_repository_files()
        self.pump(lambda: self.root.current_identifier == ITEM and self.root.remote_files)


class LayoutTests(GuiTestBase):
    def test_issue_17_upload_download_far_right(self):
        upload = self.root.upload_button.grid_info()
        download = self.root.download_button.grid_info()
        bar = self.root.upload_button.master
        row0 = [w.grid_info() for w in bar.grid_slaves(row=0)]
        last_col = max(int(info["column"]) for info in row0)
        self.assertEqual(int(download["column"]), last_col)
        self.assertEqual(int(upload["column"]), last_col - 1)
        labels = {w.cget("text"): int(w.grid_info()["column"]) for w in bar.grid_slaves(row=0)
                  if isinstance(w, gui.ttk.Checkbutton)}
        self.assertLess(labels["Derive"], int(upload["column"]))
        self.assertLess(labels["Skip existing"], int(upload["column"]))

    def test_issue_16_upload_preview(self):
        self.root.repo_var.set(ITEM)
        self.root.target_directory_var.set("Games/Foo")
        self.root.update()
        text = self.root.upload_preview_label.cget("text")
        self.assertIn(f"{ITEM}/Games/Foo/", text)
        self.assertIn("REPLACES", text)


class UploadLogTests(GuiTestBase):
    def test_issue_18_flow(self):
        root, fake = self.root, self.fake
        files = [(self.local_file(f"g/{i}.jpg", bytes([i]) * (50 + i)), f"G/{i}.jpg") for i in range(3)]
        root._start_upload(ITEM, files, "Games", skip_existing=True, log_uploads=True)
        self.wait_idle()
        self.assertIn("Upload complete: 3/3 uploaded", self.status())
        index = root.upload_log.load_index()
        for _local, rel in files:
            entry = index[(ITEM, f"Games/{rel}")]
            self.assertEqual(entry["status"], "uploaded")
            self.assertTrue(entry["md5"] and entry["size"])
        # archive.org has NOT processed them yet (listing lag): run again
        puts_before = sum(1 for c in fake.calls if c[0] == "PUT")
        self.clear_status()
        root._start_upload(ITEM, files, "Games", skip_existing=True, log_uploads=True)
        self.wait_idle()
        self.assertEqual(sum(1 for c in fake.calls if c[0] == "PUT"), puts_before)
        self.assertIn("3 skipped (already on item; 3 known from the upload log)", self.status())
        with open(root.upload_log.path, encoding="utf-8") as handle:
            mine = [line for line in handle.read().splitlines() if " | Games/G/" in line]
        self.assertEqual(len(mine), 3)  # the skipped second run added no duplicate lines

    def test_failed_lines_never_skip(self):
        root, fake = self.root, self.fake
        files = [(self.local_file("f/fail.bin", b"will fail"), "fail.bin")]
        fake.fail_next_puts = 5
        root._start_upload(ITEM, files, "failcase", skip_existing=True, log_uploads=True)
        self.wait_idle()
        entry = root.upload_log.load_index()[(ITEM, "failcase/fail.bin")]
        self.assertEqual(entry["status"], "FAILED")
        fake.fail_next_puts = 0
        root._start_upload(ITEM, files, "failcase", skip_existing=True, log_uploads=True)
        self.wait_idle()
        self.assertEqual(root.upload_log.load_index()[(ITEM, "failcase/fail.bin")]["status"], "uploaded")

    def test_log_written_per_file_before_run_ends(self):
        root, fake = self.root, self.fake
        files = [(self.local_file(f"c/{i}.bin", bytes([i]) * 20), f"{i}.bin") for i in range(3)]
        puts = sum(1 for c in fake.calls if c[0] == "PUT" and "x-amz-copy-source" not in c[2])
        fake.cancel_event = root.cancel_event
        fake.cancel_after_puts = puts + 1  # the 2nd upload "loses power"
        root._start_upload(ITEM, files, "cancelcase", skip_existing=True, log_uploads=True)
        self.wait_idle()
        fake.cancel_after_puts = None
        index = root.upload_log.load_index()
        self.assertEqual(index[(ITEM, "cancelcase/0.bin")]["status"], "uploaded")
        self.assertEqual(index[(ITEM, "cancelcase/1.bin")]["status"], "cancelled")
        self.assertNotIn((ITEM, "cancelcase/2.bin"), index)


class RetryAndCreateTests(GuiTestBase):
    """Issues #20 (SlowDown must not burn the Retries count) and #9 (an
    incomplete creation must not leave the item without metadata)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._saved_delay = gui.ia_s3.retry_delay
        gui.ia_s3.retry_delay = lambda attempt, slowdown=False: 0  # no real waiting in tests

    @classmethod
    def tearDownClass(cls):
        gui.ia_s3.retry_delay = cls._saved_delay
        super().tearDownClass()

    def test_issue_20_slowdown_does_not_use_up_retries(self):
        root, fake = self.root, self.fake
        root.retry_var.set(1)             # 1 retry = 2 attempts in total
        fake.slowdown_next_puts = 6       # far more SlowDowns than attempts
        local = self.local_file("slow/a.bin", b"slow but steady")
        self.clear_status()
        root._start_upload(ITEM, [(local, "a.bin")], "slow", skip_existing=False)
        self.wait_idle()
        self.assertEqual(fake.s3.get("slow/a.bin"), b"slow but steady")
        status = self.status()
        self.assertIn("Upload complete: 1/1 uploaded", status)
        self.assertIn("rationing", status)                  # the retries are visible
        self.assertIn("does not use up Retries", status)

    def test_plain_5xx_still_honours_retries(self):
        root, fake = self.root, self.fake
        root.retry_var.set(2)             # 3 attempts
        fake.fail_next_puts = 2           # fails twice, third works
        local = self.local_file("retry/b.bin", b"third time lucky")
        self.clear_status()
        root._start_upload(ITEM, [(local, "b.bin")], "retry", skip_existing=False)
        self.wait_idle()
        self.assertEqual(fake.s3.get("retry/b.bin"), b"third time lucky")
        self.assertIn("attempt 2/3", self.status())
        fake.always_fail = {"retry/c.bin"}
        local_c = self.local_file("retry/c.bin", b"never")
        root._start_upload(ITEM, [(local_c, "c.bin")], "retry", skip_existing=False)
        self.wait_idle()
        fake.always_fail = set()
        puts = [c for c in fake.calls if c[0] == "PUT" and c[1] == "retry/c.bin"]
        self.assertEqual(len(puts), 3)    # exactly Retries + 1, then gives up

    def test_issue_9_incomplete_create_still_has_metadata(self):
        root, fake = self.root, self.fake
        new_item = "fake-new-item-0001"
        files = [(self.local_file(f"new/{i}.txt", f"file {i}".encode()), f"{i}.txt") for i in range(3)]
        fake.always_fail = {"2.txt"}
        root.retry_var.set(1)
        metadata = {"title": "Myth Tools", "description": "Line 1\nLine 2", "subject": ["myth", "bungie"],
                    "collection": "test_collection", "mediatype": "software"}
        self.clear_status()
        root._start_create_repository(new_item, metadata, files, queue_derive=False, skip_existing=False)
        self.wait_idle()
        fake.always_fail = set()
        first = [c for c in fake.calls if c[0] == "PUT" and c[1] == "0.txt"][0][2]
        self.assertEqual(first.get("x-archive-meta-title"), "Myth Tools")
        self.assertEqual(first.get("x-archive-meta-mediatype"), "software")
        self.assertEqual(first.get("x-archive-meta01-subject"), "myth")
        self.assertTrue(first.get("x-archive-meta-description", "").startswith("uri("))
        second = [c for c in fake.calls if c[0] == "PUT" and c[1] == "1.txt"][0][2]
        self.assertNotIn("x-archive-meta-title", second)   # only the first upload carries it
        status = self.status()
        self.assertIn("only 2/3 files uploaded (metadata set with the first upload)", status)
        self.assertNotIn("metadata not submitted", status)


class OverwriteTests(GuiTestBase):
    def test_issue_16_replace_prompt(self):
        root, fake = self.root, self.fake
        fake.seed("docs/readme.txt", b"old content")
        local = self.local_file("docs/readme.txt", b"new content!")
        asked = []
        original_show = gui.OverwriteDialog.show

        def answer(choice):
            def show(dialog):
                asked.append(list(dialog.children))
                dialog.destroy()
                return choice
            return show

        try:
            gui.OverwriteDialog.show = answer("skip")
            root._start_upload(ITEM, [(local, "readme.txt")], "docs", skip_existing=True)
            self.wait_idle()
            self.assertEqual(fake.s3["docs/readme.txt"], b"old content")
            gui.OverwriteDialog.show = answer("replace")
            root._start_upload(ITEM, [(local, "readme.txt")], "docs", skip_existing=True)
            self.wait_idle()
            self.assertEqual(fake.s3["docs/readme.txt"], b"new content!")
            put = [c for c in fake.calls if c[0] == "PUT" and c[1] == "docs/readme.txt"][-1]
            self.assertEqual(put[2].get("x-archive-keep-old-version"), "1")
            self.assertEqual(len(asked), 2)
        finally:
            gui.OverwriteDialog.show = original_show


class EditModeTests(GuiTestBase):
    def setUp(self):
        fake = self.fake
        fake.s3.clear()
        fake.listed.clear()
        fake.calls.clear()
        fake.seed("folder a/t1.txt", b"one")
        fake.seed("folder a/t2.txt", b"two two")
        fake.seed("root.txt", b"root")
        fake.seed("old.txt", b"old")
        fake.seed(f"{ITEM}_meta.xml", b"<xml/>", source="original")
        self.root._recent_changes.clear()
        if self.root.edit_plan is not None:
            self.root.edit_plan.discard_all()
            self.root._leave_edit_mode()
        self.load_item()

    def test_browse_mode_is_read_only(self):
        root = self.root
        menu = root._build_remote_context_menu(0)
        labels = [menu.entrycget(i, "label") for i in range(menu.index("end") + 1)
                  if menu.type(i) == "command"]
        self.assertFalse(any(label.startswith(("Delete", "Rename", "Move")) for label in labels))
        self.assertTrue(any("Edit Mode" in label for label in labels))
        self.assertTrue(any("Upload Into This Folder" in label for label in labels))

    def test_stage_apply_and_processing(self):
        root, fake = self.root, self.fake
        root._enter_edit_mode()
        self.root.update()
        plan = root.edit_plan
        self.assertIsNotNone(plan)
        self.assertEqual(root.remote_frame.cget("text"), root.REMOTE_TITLE_EDIT)
        with self.assertRaises(gui.EditError):
            plan.delete([f"{ITEM}_meta.xml"])  # system file by name
        plan.rename_file("root.txt", "root renamed.txt")
        plan.rename_folder("folder a/", "folder b")
        plan.delete(["old.txt"])
        new_local = self.local_file("edit/new.txt", b"brand new")
        plan.upload(new_local, "folder b/new.txt")
        repl = self.local_file("edit/t2.txt", b"replacement")
        plan.replace_file("folder b/t2.txt", repl)
        plan.set_metadata([{"op": "replace", "path": "/title", "value": "Edited"}], "1 field change(s): title")
        root._refresh_remote_view()
        root._refresh_edit_panel()
        rows = root.remote_listbox.get(0, "end")
        self.assertTrue(any("[delete]" in r for r in rows))
        # 1 rename + folder rename (2 files = 2 moves) + delete + upload + replace + metadata
        self.assertIn("Apply 7 Changes", root.edit_apply_button.cget("text"))

        original_show = gui.ApplyChangesDialog.show
        gui.ApplyChangesDialog.show = lambda dialog: (dialog.destroy(), True)[1]
        try:
            root._edit_apply()
            self.pump(lambda: root._edit_apply_running)
            self.wait_idle()
        finally:
            gui.ApplyChangesDialog.show = original_show

        self.assertEqual(set(fake.s3), {
            "folder b/t1.txt", "folder b/t2.txt", "folder b/new.txt", "root renamed.txt", f"{ITEM}_meta.xml",
        })
        self.assertEqual(fake.s3["folder b/t2.txt"], b"replacement")
        self.assertEqual(fake.metadata["title"], "Edited")
        deletes = [c for c in fake.calls if c[0] == "DELETE"]
        self.assertTrue(all(c[2].get("x-archive-cascade-delete") == "1" for c in deletes))
        self.assertTrue(all(c[2].get("x-archive-keep-old-version") == "1" for c in deletes))
        copies = [c for c in fake.calls if "x-amz-copy-source" in c[2]]
        self.assertIn("/fake-item-ia-interact/folder%20a/t1.txt", [c[2]["x-amz-copy-source"] for c in copies])
        self.assertFalse(plan.has_changes())
        self.assertIn("7 change(s) applied", self.status())
        # listing has NOT caught up: the GUI must show the new state as processing
        view = set(root.remote_view_paths)
        self.assertIn("folder b/new.txt", view)
        self.assertNotIn("old.txt", view)
        self.assertEqual(plan.annotation("folder b/new.txt")[0], "processing")
        with self.assertRaises(gui.EditError):
            plan.delete(["folder b/new.txt"])  # locked until archive.org lists it
        # archive.org catches up -> overlay clears
        fake.process()
        root.load_repository_files(quiet=True)
        self.pump(lambda: not root._recent_changes.get(ITEM))
        self.assertEqual(root.edit_plan.annotation("folder b/new.txt"), (None, ""))

    def test_failed_step_stays_pending(self):
        root, fake = self.root, self.fake
        root._enter_edit_mode()
        plan = root.edit_plan
        local = self.local_file("edit/x.txt", b"x")
        plan.upload(local, "x.txt")
        plan.delete(["old.txt"])
        fake.fail_next_puts = 5
        original_show = gui.ApplyChangesDialog.show
        gui.ApplyChangesDialog.show = lambda dialog: (dialog.destroy(), True)[1]
        try:
            root._edit_apply()
            self.pump(lambda: root._edit_apply_running)
            self.wait_idle()
        finally:
            gui.ApplyChangesDialog.show = original_show
            fake.fail_next_puts = 0
        kinds = [c["kind"] for c in root.edit_plan.changes()]
        self.assertEqual(kinds, ["upload"])
        self.assertIn("1 failed", self.status())

    def test_metadata_dialog_stages_only_changed_fields(self):
        root, fake = self.root, self.fake
        root._enter_edit_mode()
        dialog = gui.EditRepositoryDialog(root, identifier=ITEM, plan=root.edit_plan)
        self.pump(lambda: str(dialog.stage_button["state"]) == "normal")
        dialog.title_var.set("A better title")
        dialog._stage()
        ops = root.edit_plan.metadata["operations"]
        self.assertEqual(ops, [{"op": "replace", "path": "/title", "value": "A better title"}])
        # collection list ["test_collection", "community"] untouched -> no op
        dialog2 = gui.EditRepositoryDialog(root, identifier=ITEM, plan=root.edit_plan)
        self.root.update()
        self.assertEqual(dialog2.title_var.get(), "A better title")  # reopens the staged edit
        dialog2.destroy()

    def test_close_with_pending_changes_asks(self):
        root = self.root
        root._enter_edit_mode()
        root.edit_plan.delete(["old.txt"])
        gui.messagebox.askyesno = lambda *a, **k: False
        try:
            root._on_window_close()
            self.assertTrue(root.winfo_exists())  # user said no: still open
        finally:
            gui.messagebox.askyesno = lambda *a, **k: True

    def _open_metadata_dialog(self):
        dialog = gui.EditRepositoryDialog(self.root, identifier=ITEM, plan=self.root.edit_plan)
        self.pump(lambda: str(dialog.stage_button["state"]) == "normal")
        return dialog

    def _apply(self):
        original_show = gui.ApplyChangesDialog.show
        gui.ApplyChangesDialog.show = lambda dialog: (dialog.destroy(), True)[1]
        try:
            self.root._edit_apply()
            self.pump(lambda: self.root._edit_apply_running)
            self.wait_idle()
        finally:
            gui.ApplyChangesDialog.show = original_show

    def test_collection_is_add_only_and_saved(self):
        root, fake = self.root, self.fake
        fake.metadata["collection"] = ["test_collection", "community"]
        root._enter_edit_mode()
        dialog = self._open_metadata_dialog()
        original_show = gui.CollectionPickerDialog.show
        gui.CollectionPickerDialog.show = lambda picker: (picker.destroy(), "opensource_media")[1]
        try:
            dialog._add_collection()
        finally:
            gui.CollectionPickerDialog.show = original_show
        self.assertIn("+ opensource_media (to add)", dialog.collection_var.get())
        dialog._stage()
        ops = root.edit_plan.metadata["operations"]
        self.assertEqual(ops, [{"op": "replace", "path": "/collection",
                                "value": ["test_collection", "community", "opensource_media"]}])
        self._apply()
        self.assertEqual(fake.metadata["collection"], ["test_collection", "community", "opensource_media"])
        self.assertIsNone(root.edit_plan.metadata)

    def test_refused_collection_does_not_sink_other_fields(self):
        root, fake = self.root, self.fake
        fake.metadata["collection"] = ["test_collection", "community"]
        fake.metadata["title"] = "Before"
        root._enter_edit_mode()
        dialog = self._open_metadata_dialog()
        dialog.title_var.set("After")
        dialog._added_collections = ["prelinger"]   # not ours: archive.org refuses it
        dialog._stage()
        self.clear_status()
        self._apply()
        self.assertEqual(fake.metadata["title"], "After")                       # saved anyway
        self.assertEqual(fake.metadata["collection"], ["test_collection", "community"])
        status = self.status()
        self.assertIn("Collections NOT saved", status)
        self.assertIn("Not authorized to add collection(s)", status)
        remaining = root.edit_plan.metadata["operations"]
        self.assertEqual([op["path"] for op in remaining], ["/collection"])     # only this is still pending

    def test_collection_picker_search(self):
        root = self.root
        picker = gui.CollectionPickerDialog(root)
        self.assertIn("opensource_media", [r["identifier"] for r in picker._results])  # community defaults
        picker.query_var.set("vhs")
        picker._search()
        self.pump(lambda: not picker._searching)
        self.assertEqual([r["identifier"] for r in picker._results], ["vhsvault", "vhskids"])
        self.assertIn("The VHS Vault", picker.listbox.get(0))
        picker.listbox.selection_clear(0, "end")
        picker.listbox.selection_set(1)
        picker._use_selected()
        self.assertEqual(picker.result, "vhskids")

    def test_leave_edit_mode_with_changes_asks(self):
        root = self.root
        root._enter_edit_mode()
        root.edit_plan.delete(["old.txt"])
        gui.messagebox.askyesno = lambda *a, **k: False
        try:
            root.edit_mode_var.set(False)
            root._on_edit_mode_toggled()
            self.assertTrue(root.edit_mode_var.get())  # kept: user said no
        finally:
            gui.messagebox.askyesno = lambda *a, **k: True


if __name__ == "__main__":
    unittest.main()
