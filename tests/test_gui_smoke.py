"""Smoke tests over the rest of the GUI and the CLI launcher: every dialog
opens and closes, downloads work, the local file list / folder views / drafts
behave, and the launcher answers --version / --help.

Uses the fake archive.org from test_gui_edit_mode (no network).
Run: python -m unittest tests.test_gui_smoke -v   (from the repo root)
"""
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ia_interact_gui as gui  # noqa: E402
from test_gui_edit_mode import ITEM, GuiTestBase  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DialogSmokeTests(GuiTestBase):
    def _open_close(self, factory):
        dialog = factory()
        self.root.update()
        self.assertTrue(dialog.winfo_exists())
        dialog.destroy()
        self.root.update()

    def test_every_dialog_opens_and_closes(self):
        root = self.root
        store_dir = os.path.join(self.tmp.name, "cfg")
        accounts = gui.AccountStore(config_dir=store_dir)
        accounts.load()
        root.draft_store = gui.ia_drafts.DraftStore(config_dir=store_dir)
        root.draft_store.load()
        root.network_store = gui.ia_network.NetworkStore(config_dir=store_dir)
        root.network_store.load()
        plan = gui.ia_edit_plan.EditPlan(ITEM, ["a.txt", "b/c.txt"])
        plan.delete(["a.txt"])
        factories = {
            "Drafts": lambda: gui.DraftsDialog(root),
            "Network": lambda: gui.NetworkDialog(root),
            "CreateRepository": lambda: gui.CreateRepositoryDialog(root),
            "AccountManager": lambda: gui.AccountManagerDialog(root, accounts),
            "Repositories": lambda: gui.RepositoriesDialog(root),
            "Update": lambda: gui.UpdateDialog(root),
            "Overwrite": lambda: gui.OverwriteDialog(root, ITEM, ["a.txt", "b/c.txt"]),
            "ApplyChanges": lambda: gui.ApplyChangesDialog(root, plan),
            "FolderPicker": lambda: gui.FolderPickerDialog(root, "Move To", "Move:", ["b/"], initial="b"),
            "CollectionPicker": lambda: gui.CollectionPickerDialog(root),
        }
        for name, factory in factories.items():
            with self.subTest(dialog=name):
                self._open_close(factory)
        # About builds its own Toplevel
        before = set(root.winfo_children())
        root._open_about_dialog()
        root.update()
        for widget in set(root.winfo_children()) - before:
            widget.destroy()

    def test_menus_exist(self):
        root = self.root
        labels = [root.menubar.entrycget(i, "label") for i in range(root.menubar.index("end") + 1)]
        self.assertEqual(labels, ["Network", "Drafts", "Window", "Help"])
        window = [root.window_menu.entrycget(i, "label") for i in range(root.window_menu.index("end") + 1)
                  if root.window_menu.type(i) != "separator"]
        self.assertIn("Open Upload Log", window)
        self.assertTrue(any("Keep backups" in label for label in window))


class TransferSmokeTests(GuiTestBase):
    def test_download_file_and_folder(self):
        root, fake = self.root, self.fake
        fake.seed("dl/one.txt", b"first file")
        fake.seed("dl/sub/two.txt", b"second file")
        fake.seed("top.txt", b"top")

        # the fake serves /download/ through requests.get
        original_get = fake.get

        def get_with_download(url, params=None, headers=None, **kw):
            if "/download/" in url:
                path = gui.unquote(url.split(f"/download/{ITEM}/", 1)[1])
                data = fake.listed.get(path)
                if data is None:
                    return type(original_get(url))(404, "Not Found")
                response = original_get("https://archive.org/nothing")
                response.status_code, response.reason = 200, "OK"
                response.headers = {"content-length": str(len(data))}
                response.iter_content = lambda chunk_size=1024: iter([data])
                return response
            return original_get(url, params=params, headers=headers, **kw)

        gui.requests.get = get_with_download
        try:
            self.load_item()
            dest = os.path.join(self.tmp.name, "downloads")
            os.makedirs(dest, exist_ok=True)
            root._remote_expand_all()
            rows = root.remote_visible_rows
            folder_index = next(i for i, r in enumerate(rows) if r["type"] == "folder" and r["path"] == "dl/")
            root.remote_listbox.selection_clear(0, "end")
            root.remote_listbox.selection_set(folder_index)
            root._on_remote_select()
            selected, skipped = root._downloadable_paths(root._selected_remote_files())
            self.assertEqual(sorted(selected), ["dl/one.txt", "dl/sub/two.txt"])
            self.assertEqual(skipped, 0)
            root._start_download(ITEM, selected, dest)
            self.wait_idle()
        finally:
            gui.requests.get = fake.get
        with open(os.path.join(dest, "dl", "one.txt"), "rb") as handle:
            self.assertEqual(handle.read(), b"first file")
        with open(os.path.join(dest, "dl", "sub", "two.txt"), "rb") as handle:
            self.assertEqual(handle.read(), b"second file")
        self.assertIn("Download complete: 2/2 succeeded", self.status())

    def test_local_list_folder_views_and_drafts(self):
        root = self.root
        base = os.path.join(self.tmp.name, "tree")
        for rel in ("Album/a.jpg", "Album/Disc 1/b.jpg", "Album/Empty"):
            path = os.path.join(base, rel)
            if "." in os.path.basename(rel):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as handle:
                    handle.write(b"x")
            else:
                os.makedirs(path, exist_ok=True)
        single = self.local_file("loose/solo.txt", b"solo")
        root.clear_local_files()
        existing = root._existing_local_paths()
        self.assertEqual(root._add_file_entries([single], existing), 1)
        self.assertEqual(root._add_file_entries([single], existing), 0)          # no duplicates
        added = root._add_folder_entries(os.path.join(base, "Album"), existing)
        self.assertEqual(added, 3)                                               # 2 files + 1 empty folder
        root._refresh_local_files()
        rels = sorted(root._entry_remote_rel(e) for e in root.local_files)
        self.assertIn("Album/Disc 1/b.jpg", rels)
        # folder view: collapsed by default, expand/collapse all
        self.assertTrue(any("[+] Album/" in row for row in root.local_listbox.get(0, "end")))
        root._local_expand_all()
        self.assertTrue(any("b.jpg" in row for row in root.local_listbox.get(0, "end")))
        root._local_collapse_all()
        # keep folder name off -> paths lose the folder root
        root.keep_folder_name_var.set(False)
        root._on_keep_folder_name_toggled()
        self.assertIn("Disc 1/b.jpg", [root._entry_remote_rel(e) for e in root.local_files])
        root.keep_folder_name_var.set(True)
        # flat view
        root.local_tree_mode_var.set(False)
        root._refresh_local_files()
        self.assertEqual(root.local_listbox.size(), len(root.local_files))
        root.local_tree_mode_var.set(True)
        # upload preview follows the list
        root.repo_var.set(ITEM)
        root.target_directory_var.set("Music")
        root._refresh_local_files()
        self.assertIn(f"{ITEM}/Music/", root.upload_preview_label.cget("text"))
        # drafts: save through the store, clear, apply back
        root.draft_store = gui.ia_drafts.DraftStore(config_dir=os.path.join(self.tmp.name, "cfg2"))
        root.draft_store.load()
        original = gui.simpledialog.askstring
        gui.simpledialog.askstring = lambda *a, **k: "smoke-draft"
        try:
            root._save_draft()
        finally:
            gui.simpledialog.askstring = original
        self.assertIsNotNone(root.draft_store.get_draft("smoke-draft"))
        count = len(root.local_files)
        root.clear_local_files()
        root.target_directory_var.set("")
        root._apply_draft("smoke-draft")
        self.assertEqual(root.target_directory_var.get(), "Music")
        self.assertEqual(len([e for e in root.local_files if not e.get("empty_folder")]), count - 1)

    def test_remote_flat_view_and_context_menus(self):
        root, fake = self.root, self.fake
        fake.seed("ctx/file.txt", b"ctx")
        self.load_item()
        root.remote_tree_mode_var.set(False)
        root._render_remote_rows()
        self.assertIn("ctx/file.txt", root.remote_listbox.get(0, "end"))
        root.remote_tree_mode_var.set(True)
        root._render_remote_rows()
        for edit in (False, True):
            if edit:
                root._enter_edit_mode()
            for index in range(len(root.remote_visible_rows)):
                menu = root._build_remote_context_menu(index)
                self.assertIsNotNone(menu)
                self.assertGreater(menu.index("end"), 0)
        root.edit_plan.discard_all()
        root._leave_edit_mode()


class LauncherSmokeTests(unittest.TestCase):
    def _run(self, *args):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        return subprocess.run(
            [sys.executable, os.path.join(REPO, "ia-interact.py"), *args],
            capture_output=True, text=True, timeout=60, env=env, cwd=REPO,
        )

    def test_version(self):
        from version import __version__
        result = self._run("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(__version__, result.stdout + result.stderr)

    def test_help(self):
        result = self._run("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--gui", result.stdout)


if __name__ == "__main__":
    unittest.main()
