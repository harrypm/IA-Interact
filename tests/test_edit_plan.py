"""Headless tests for ia_edit_plan (staged Edit mode).

Run: python -m unittest tests.test_edit_plan -v   (from the repo root)
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ia_edit_plan import EditError, EditPlan  # noqa: E402

FILES = [
    "folder a/t1.txt",
    "folder a/t2.txt",
    "folder a/sub/deep.txt",
    "root.txt",
    "item_meta.xml",
    "video.mp4",
    "video.thumbs/x.jpg",
]
SOURCES = {"item_meta.xml": "metadata", "video.thumbs/x.jpg": "derivative"}


class EditPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.local = os.path.join(self.tmp.name, "new.txt")
        with open(self.local, "w") as handle:
            handle.write("new")
        self.plan = EditPlan("item", FILES, SOURCES)

    def tearDown(self):
        self.tmp.cleanup()

    def ops(self):
        return [
            (s["op"], s.get("src") or s.get("path"), s.get("dst") or s.get("local"))
            for s in self.plan.build_steps()
        ]

    # --- basic actions -------------------------------------------------

    def test_no_changes_no_steps(self):
        self.assertFalse(self.plan.has_changes())
        self.assertEqual(self.plan.build_steps(), [])

    def test_rename_file(self):
        self.plan.rename_file("root.txt", "renamed.txt")
        self.assertIn("renamed.txt", self.plan.projected())
        self.assertNotIn("root.txt", self.plan.projected())
        self.assertEqual(self.ops(), [("move", "root.txt", "renamed.txt")])

    def test_rename_twice_is_one_move_and_back_is_none(self):
        self.plan.rename_file("root.txt", "a.txt")
        self.plan.rename_file("a.txt", "b.txt")
        self.assertEqual(self.ops(), [("move", "root.txt", "b.txt")])
        self.plan.rename_file("b.txt", "root.txt")
        self.assertFalse(self.plan.has_changes())

    def test_rename_into_existing_name_rejected(self):
        with self.assertRaises(EditError):
            self.plan.rename_file("folder a/t1.txt", "t2.txt")

    def test_rename_rejects_slashes(self):
        with self.assertRaises(EditError):
            self.plan.rename_file("root.txt", "x/y.txt")

    def test_delete_renamed_file_deletes_original(self):
        self.plan.rename_file("root.txt", "a.txt")
        self.plan.delete(["a.txt"])
        self.assertEqual(self.ops(), [("delete", "root.txt", None)])

    def test_delete_staged_upload_just_drops_it(self):
        self.plan.upload(self.local, "folder a/new.txt")
        self.plan.delete(["folder a/new.txt"])
        self.assertFalse(self.plan.has_changes())

    def test_system_and_derivative_protection(self):
        with self.assertRaises(EditError):
            self.plan.delete(["item_meta.xml"])
        with self.assertRaises(EditError):
            self.plan.rename_file("video.thumbs/x.jpg", "y.jpg")
        self.plan.delete(["video.thumbs/x.jpg"])  # derivatives may be deleted
        step = self.plan.build_steps()[0]
        self.assertFalse(step["cascade"])  # ...without cascading
        self.plan.delete(["video.mp4"])
        cascade = {s["path"]: s["cascade"] for s in self.plan.build_steps()}
        self.assertTrue(cascade["video.mp4"])

    def test_system_files_protected_by_name(self):
        # live data: archive.org reports these with source "original"
        ident = "ia-interact-probe-20261117-143254"
        names = [f"{ident}_files.xml", f"{ident}_meta.xml", f"{ident}_meta.sqlite",
                 f"{ident}_archive.torrent", "__ia_thumb.jpg", "keep.txt", f"sub/{ident}_meta.xml"]
        plan = EditPlan(ident, names, {n: "original" for n in names})
        for name in names[:5]:
            with self.assertRaises(EditError, msg=name):
                plan.delete([name])
        plan.delete(["keep.txt", f"sub/{ident}_meta.xml"])  # look-alikes in folders are normal files

    def test_processing_files_are_locked(self):
        plan = EditPlan("item", FILES, SOURCES, processing={"root.txt"})
        with self.assertRaises(EditError):
            plan.delete(["root.txt"])
        self.assertEqual(plan.annotation("root.txt")[0], "processing")

    # --- folders --------------------------------------------------------

    def test_rename_folder_moves_all_files(self):
        moved = self.plan.rename_folder("folder a/", "folder b")
        self.assertEqual(moved, 3)
        projected = set(self.plan.projected())
        self.assertIn("folder b/sub/deep.txt", projected)
        self.assertFalse(any(p.startswith("folder a/") for p in projected))

    def test_move_folder_into_itself_rejected(self):
        with self.assertRaises(EditError):
            self.plan.move_folder("folder a/", "folder a/sub/x/")

    def test_move_into_keeps_names(self):
        self.plan.mkdir("archive/")
        self.plan.move_into(["root.txt", "folder a/sub/"], "archive")
        projected = set(self.plan.projected())
        self.assertIn("archive/root.txt", projected)
        self.assertIn("archive/sub/deep.txt", projected)
        # the virtual folder now holds files: no longer a separate change
        self.assertNotIn("mkdir", [c["kind"] for c in self.plan.changes()])

    def test_folder_vs_file_name_clash(self):
        with self.assertRaises(EditError):
            self.plan.upload(self.local, "root.txt/inside.txt")
        with self.assertRaises(EditError):
            self.plan.rename_file("root.txt", "folder a")

    def test_delete_folder(self):
        count = self.plan.delete_folder("folder a/")
        self.assertEqual(count, 3)
        self.assertEqual(sorted(self.plan.deleted()),
                         ["folder a/sub/deep.txt", "folder a/t1.txt", "folder a/t2.txt"])

    # --- upload / replace (issue #16) ------------------------------------

    def test_upload_onto_existing_becomes_replace(self):
        self.assertEqual(self.plan.upload(self.local, "folder a/t1.txt"), "replace")
        self.assertEqual(self.plan.upload(self.local, "folder a/new.txt"), "new")
        kinds = [c["kind"] for c in self.plan.changes()]
        self.assertEqual(sorted(kinds), ["replace", "upload"])

    def test_replace_after_move_targets_new_path(self):
        self.plan.rename_file("root.txt", "moved.txt")
        self.plan.replace_file("moved.txt", self.local)
        self.assertEqual(self.ops(), [("move", "root.txt", "moved.txt"),
                                      ("upload", "moved.txt", self.local)])

    # --- ordering ---------------------------------------------------------

    def test_delete_runs_before_move_into_freed_path(self):
        self.plan.delete(["root.txt"])
        self.plan.move_file("folder a/t1.txt", "root.txt")
        self.assertEqual(self.ops(), [("delete", "root.txt", None),
                                      ("move", "folder a/t1.txt", "root.txt")])

    def test_chain_ordering(self):
        # t1 -> t2's name while t2 moves away: t2 must move first
        self.plan.move_file("folder a/t2.txt", "folder a/t3.txt")
        self.plan.move_file("folder a/t1.txt", "folder a/t2.txt")
        self.assertEqual(self.ops(), [("move", "folder a/t2.txt", "folder a/t3.txt"),
                                      ("move", "folder a/t1.txt", "folder a/t2.txt")])

    def test_swap_is_refused_with_two_round_advice(self):
        # live: archive.org cannot copy an unprocessed (just-created) file,
        # so a temp-name hop would fail half way - refuse up front
        self.plan.move_file("folder a/t1.txt", "tmpname.txt")
        self.plan.move_file("folder a/t2.txt", "folder a/t1.txt")
        with self.assertRaises(EditError) as ctx:
            self.plan.move_file("tmpname.txt", "folder a/t2.txt")  # closes the swap
        self.assertIn("two rounds", str(ctx.exception))
        # rolled back: the plan still holds the first two moves, in a safe order
        self.assertEqual(self.ops(), [("move", "folder a/t1.txt", "tmpname.txt"),
                                      ("move", "folder a/t2.txt", "folder a/t1.txt")])
        # and every remaining change can still be undone on its own
        self.plan.undo(("move", "folder a/t2.txt"))
        self.plan.undo(("move", "folder a/t1.txt"))
        self.assertFalse(self.plan.has_changes())

    def test_three_way_rotation_refused(self):
        t1, t2, root = "folder a/t1.txt", "folder a/t2.txt", "root.txt"
        self.plan.move_file(t1, "parked.txt")
        self.plan.move_file(root, t1)       # root -> t1's old path
        self.plan.move_file(t2, root)       # t2 -> root's old path
        with self.assertRaises(EditError):
            self.plan.move_file("parked.txt", t2)  # t1 -> t2's path closes the loop
        self.assertEqual(len(self.plan.build_steps()), 3)  # the open chain still applies

    def test_metadata_step_is_last(self):
        self.plan.set_metadata([{"op": "replace", "path": "/title", "value": "x"}], "title")
        self.plan.delete(["root.txt"])
        self.assertEqual(self.plan.build_steps()[-1]["op"], "metadata")

    # --- undo / rebase -----------------------------------------------------

    def test_undo_each_kind(self):
        self.plan.delete(["root.txt"])
        self.plan.upload(self.local, "n.txt")
        self.plan.mkdir("empty/")
        for change in list(self.plan.changes()):
            self.plan.undo(change["key"])
        self.assertFalse(self.plan.has_changes())

    def test_undo_blocked_when_path_reused(self):
        self.plan.delete(["root.txt"])
        self.plan.move_file("folder a/t1.txt", "root.txt")
        with self.assertRaises(EditError):
            self.plan.undo(("delete", "root.txt"))

    def test_view_paths_show_deleted_and_empty_dirs(self):
        self.plan.delete(["root.txt"])
        self.plan.mkdir("empty/")
        view = self.plan.view_paths()
        self.assertIn("root.txt", view)
        self.assertIn("empty/", view)
        self.assertEqual(self.plan.annotation("root.txt")[0], "delete")

    def test_rebase_drops_vanished_and_converts_appeared(self):
        self.plan.rename_file("root.txt", "r2.txt")
        self.plan.upload(self.local, "folder a/new.txt")
        dropped = self.plan.rebase([p for p in FILES if p != "root.txt"] + ["folder a/new.txt"], SOURCES)
        self.assertEqual(len(dropped), 1)
        kinds = [c["kind"] for c in self.plan.changes()]
        self.assertEqual(kinds, ["replace"])

    def test_prefix_counts(self):
        self.plan.delete(["folder a/sub/deep.txt"])
        counts = self.plan.pending_prefix_counts()
        self.assertEqual(counts.get("folder a/"), 1)
        self.assertEqual(counts.get("folder a/sub/"), 1)

    def test_large_listing_projection_is_fast(self):
        import time
        files = [f"d{i % 50}/f{i}.bin" for i in range(20000)]
        plan = EditPlan("big", files)
        plan.rename_folder("d1/", "renamed")
        start = time.time()
        for path in plan.view_paths():
            plan.annotation(path)
        self.assertLess(time.time() - start, 2.0)


if __name__ == "__main__":
    unittest.main()
