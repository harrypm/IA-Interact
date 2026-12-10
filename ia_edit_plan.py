"""Staged repository edits ("Edit mode") for IA Interact.

The user edits a PROJECTION of the item - what it will look like after
Apply - and nothing touches archive.org until the plan is applied:

- every action takes projected paths, so chained edits compose (rename a
  file twice = one move; delete a renamed file = delete the original; delete
  a staged upload = drop the upload);
- each pending change can be undone on its own;
- ``build_steps()`` orders the S3 operations so they cannot clobber each
  other: deletes first (a path freed by a delete may be the target of a
  move), then moves in dependency order, then content replacements, then
  new uploads, then the metadata patch. Name swaps/rotations are refused
  with an explanation: archive.org only copies fully processed files, so a
  temporary-name hop cannot complete in the same Apply.

archive.org has no real directories - an item is a flat list of file paths
- so "folders" here are path prefixes, and a new empty folder only exists
locally until a file is put in it.

Pure standard library: GUI-independent and headless-testable.
"""

import os

# File "source" values from the metadata API's files list.
SOURCE_ORIGINAL = "original"
SOURCE_DERIVATIVE = "derivative"
SOURCE_METADATA = "metadata"

TEMP_SUFFIX = ".ia-interact-tmp"

# Files archive.org writes and manages itself, at the item root. The metadata
# API reports most of them as source "original" (live-checked 2026-11-17:
# _files.xml, _meta.xml, _meta.sqlite all say "original"; only the torrent
# says "metadata"), so they are recognised by NAME, not by source.
SYSTEM_FILE_SUFFIXES = (
    "_meta.xml", "_files.xml", "_meta.sqlite", "_archive.torrent", "_reviews.xml",
)
SYSTEM_FILE_NAMES = ("__ia_thumb.jpg",)


def is_system_file(identifier, path):
    """True for archive.org-managed files of ``identifier`` (item root only)."""
    path = str(path or "").strip("/")
    if not path or "/" in path:
        return False
    if path in SYSTEM_FILE_NAMES:
        return True
    return bool(identifier) and any(path == identifier + suffix for suffix in SYSTEM_FILE_SUFFIXES)


class EditError(ValueError):
    """An edit that cannot be staged; the message is shown to the user."""


def norm_path(path):
    """'a//b/c' / '/a/b/c/' -> 'a/b/c' (repository file path form)."""
    return "/".join(part for part in str(path or "").replace("\\", "/").split("/") if part)


def norm_dir(path):
    """Folder form: 'a/b/' ('' = item root)."""
    path = norm_path(path)
    return path + "/" if path else ""


def join_path(folder, name):
    folder = norm_path(folder)
    name = norm_path(name)
    return f"{folder}/{name}" if folder else name


def parent_dir(path):
    """Folder (with trailing '/') that holds ``path``; '' for root entries."""
    path = norm_path(path)
    return path.rsplit("/", 1)[0] + "/" if "/" in path else ""


def base_name(path):
    return norm_path(path).rsplit("/", 1)[-1]


def ancestor_dirs(path):
    """'a/b/c' -> ['a/', 'a/b/'] (folders containing the file)."""
    parts = norm_path(path).split("/")[:-1]
    return ["/".join(parts[:depth]) + "/" for depth in range(1, len(parts) + 1)]


def validate_name(name):
    """A single path component a user typed for a rename / new folder."""
    name = (name or "").strip()
    if not name:
        raise EditError("The name cannot be empty.")
    if "/" in name or "\\" in name:
        raise EditError("A name cannot contain '/' or '\\' - use Move to change folders.")
    if name in (".", ".."):
        raise EditError("'.' and '..' are not valid names.")
    if any(ord(c) < 32 for c in name):
        raise EditError("The name contains control characters.")
    return name


class EditPlan:
    """Pending edits for one item, on top of its current file listing.

    ``remote_files``: current repository paths. ``file_sources``: optional
    {path: 'original' | 'derivative' | 'metadata'}. ``processing``: paths
    that are shown but still being processed by archive.org (not editable:
    S3 operations on them would race the pending task).
    """

    def __init__(self, identifier, remote_files, file_sources=None, processing=()):
        self.identifier = identifier
        self.base = []
        seen = set()
        for path in remote_files:
            path = norm_path(path)
            if path and path not in seen:
                seen.add(path)
                self.base.append(path)
        self._base_set = seen
        self.sources = dict(file_sources or {})
        for path in self.base:
            if is_system_file(identifier, path):
                self.sources[path] = SOURCE_METADATA
        self.processing = {norm_path(p) for p in processing}
        self.fate = {}        # original path -> projected path (None = delete)
        self.replace = {}     # original path -> local file replacing its content
        self.new_files = {}   # projected path -> local file (brand-new upload)
        self.new_dirs = set()  # virtual empty folders, 'a/b/' form
        self.metadata = None   # {"operations", "summary", "original", "edited"}
        self._cache = None

    def _touch(self):
        """Invalidate the cached projection (called after every mutation)."""
        self._cache = None

    # ------------------------------------------------------------------
    # projection
    # ------------------------------------------------------------------

    def projected(self):
        """{projected path: info} for every file that will exist after Apply.

        info: {"origin": original path or None, "moved": bool,
               "replace": local or None, "new": local or None}

        Cached until the next mutation - callers must not modify it.
        """
        if self._cache is not None:
            return self._cache
        out = {}
        for original in self.base:
            dst = self.fate.get(original, original)
            if dst is None:
                continue
            out[dst] = {
                "origin": original,
                "moved": dst != original,
                "replace": self.replace.get(original),
                "new": None,
            }
        for path, local in self.new_files.items():
            out[path] = {"origin": None, "moved": False, "replace": None, "new": local}
        self._cache = out
        return out

    def deleted(self):
        return [p for p in self.base if p in self.fate and self.fate[p] is None]

    def projected_dirs(self):
        """Every folder ('a/', 'a/b/') present after Apply, incl. virtual ones."""
        dirs = set()
        for path in self.projected():
            dirs.update(ancestor_dirs(path))
        for folder in self.new_dirs:
            dirs.update(ancestor_dirs(folder.rstrip("/") + "/x"))
        return dirs

    def _file_dirs(self):
        dirs = set()
        for path in self.projected():
            dirs.update(ancestor_dirs(path))
        return dirs

    def view_paths(self):
        """Paths for the Edit-mode tree: projected files, deleted originals
        (shown marked, unless a projected file took their path) and empty
        virtual folders as 'a/b/' markers."""
        projected = self.projected()
        paths = list(projected)
        for path in self.deleted():
            if path not in projected:
                paths.append(path)
        file_dirs = self._file_dirs()
        for folder in sorted(self.new_dirs):
            if folder not in file_dirs:
                paths.append(folder)
        return paths

    def _owner(self, path):
        """('orig', original) / ('new', path) / None for a projected path."""
        info = self.projected().get(norm_path(path))
        if info is None:
            return None
        if info["new"] is not None:
            return ("new", norm_path(path))
        return ("orig", info["origin"])

    def origin_of(self, path):
        """The repository path that currently holds a projected file (None for
        staged uploads / unknown paths). Used for downloads in Edit mode."""
        owner = self._owner(path)
        if owner and owner[0] == "orig":
            return owner[1]
        return None

    def is_deleted_view_path(self, path):
        path = norm_path(path)
        return path in self.fate and self.fate[path] is None and path not in self.projected()

    def annotation(self, path):
        """(kind, text) describing a view path's pending state, or (None, '').

        kinds: delete / new / move / replace / processing / system / None.
        """
        path = norm_path(path)
        info = self.projected().get(path)
        if info is None:
            if path in self.fate and self.fate[path] is None:
                return ("delete", "delete")
            return (None, "")
        if info["new"]:
            return ("new", f"+ upload {os.path.basename(info['new'])}")
        if info["origin"] in self.processing:
            return ("processing", "processing on archive.org")
        parts = []
        kind = None
        if info["moved"]:
            parts.append(f"<- from {info['origin']}")
            kind = "move"
        if info["replace"]:
            parts.append(f"replace with {os.path.basename(info['replace'])}")
            kind = kind or "replace"
        if not parts:
            source = self.sources.get(info["origin"])
            if source == SOURCE_METADATA:
                return ("system", "system file")
            if source == SOURCE_DERIVATIVE:
                return ("system", "derivative")
        return (kind, "  ".join(parts))

    def pending_prefix_counts(self):
        """{folder 'a/b/': number of pending changes touching anything under it}."""
        counts = {}
        for change in self.changes():
            folders = set()
            for path in change.get("paths", ()):
                if str(path).endswith("/"):
                    folders.update(ancestor_dirs(str(path).rstrip("/") + "/x"))
                else:
                    folders.update(ancestor_dirs(path))
            for folder in folders:
                counts[folder] = counts.get(folder, 0) + 1
        return counts

    # ------------------------------------------------------------------
    # validation helpers
    # ------------------------------------------------------------------

    def _check_editable(self, path, action):
        owner = self._owner(path)
        if owner is None:
            if self.is_deleted_view_path(path):
                raise EditError(
                    f"'{norm_path(path)}' is already marked for deletion - undo that change first."
                )
            raise EditError(f"'{norm_path(path)}' is not in this repository.")
        if owner[0] == "orig":
            original = owner[1]
            if original in self.processing:
                raise EditError(
                    f"'{norm_path(path)}' is still being processed by archive.org - wait "
                    "until it finishes (refresh the file list), then edit it."
                )
            source = self.sources.get(original, SOURCE_ORIGINAL)
            if source == SOURCE_METADATA:
                raise EditError(
                    f"'{norm_path(path)}' is a system file archive.org manages itself "
                    "(item metadata / file list) - it cannot be edited."
                )
            if source == SOURCE_DERIVATIVE and action != "delete":
                raise EditError(
                    f"'{norm_path(path)}' is a derivative archive.org generated from "
                    "another file - it can be deleted but not renamed, moved or replaced."
                )
        return owner

    def _path_taken(self, path, ignore=()):
        """Is there a projected file at ``path`` or inside folder ``path/``?"""
        path = norm_path(path)
        ignore = set(ignore)
        prefix = path + "/"
        for projected in self.projected():
            if projected in ignore:
                continue
            if projected == path or projected.startswith(prefix):
                return True
        return False

    def _file_blocks_folder(self, folder, ignore=()):
        """A projected FILE sitting where folder ``folder`` (or a parent) would go."""
        parts = norm_path(folder).split("/")
        projected = self.projected()
        ignore = set(ignore)
        for depth in range(1, len(parts) + 1):
            candidate = "/".join(parts[:depth])
            if candidate and candidate in projected and candidate not in ignore:
                return candidate
        return None

    def _check_target_free(self, dest, ignore=()):
        if self._path_taken(dest, ignore=ignore):
            raise EditError(f"'{dest}' already exists in this repository.")
        folder = parent_dir(dest)
        if folder:
            blocker = self._file_blocks_folder(folder, ignore=ignore)
            if blocker:
                raise EditError(f"'{blocker}' is a file, so it cannot be used as a folder.")

    # ------------------------------------------------------------------
    # actions (all take projected paths)
    # ------------------------------------------------------------------

    def delete(self, paths):
        """Stage deletion of files. Returns how many were staged."""
        owners = [self._check_editable(p, "delete") for p in paths]
        for kind, key in owners:
            if kind == "new":
                self.new_files.pop(key, None)
            else:
                self.fate[key] = None
                self.replace.pop(key, None)
        self._touch()
        return len(owners)

    def delete_folder(self, folder):
        prefix = norm_dir(folder)
        files = [p for p in self.projected() if p.startswith(prefix)]
        empty = {d for d in self.new_dirs if d.startswith(prefix)}
        if not files and not empty:
            raise EditError(f"'{prefix}' has nothing to delete.")
        count = self.delete(files) if files else 0
        self.new_dirs -= empty
        self._touch()
        return count

    def _move_cycle(self):
        """Originals whose staged moves form a cycle (a -> b's path while b ->
        a's path, or longer rotations); [] when there is none."""
        moving = {o: d for o, d in self.fate.items() if d is not None and d != o}
        for start in moving:
            seen = []
            node = start
            while node in moving and node not in seen:
                seen.append(node)
                node = moving[node]
            if node == start:
                return seen
        return []

    def _apply_moves(self, owners_targets):
        """Point each owner at its target in one pass (owners resolved first).

        A move that would close a name cycle (swap/rotation) is refused and
        rolled back: archive.org copies only fully processed files, so the
        temporary-name hop a swap needs cannot happen inside one Apply.
        """
        saved_fate, saved_new = dict(self.fate), dict(self.new_files)
        self._apply_moves_unchecked(owners_targets)
        cycle = self._move_cycle()
        if cycle:
            self.fate, self.new_files = saved_fate, saved_new
            self._touch()
            raise EditError(
                "That would swap/rotate names between " + ", ".join(sorted(cycle)) + ". "
                "archive.org can only copy files it has finished processing, so do it in two "
                "rounds: Apply the changes staged so far, wait until Repository Files no longer "
                "shows them as 'processing', then stage the last rename."
            )

    def _apply_moves_unchecked(self, owners_targets):
        new_entries = {}
        for (kind, key), target in owners_targets:
            if kind == "new":
                new_entries[target] = self.new_files.pop(key)
            elif target == key:
                self.fate.pop(key, None)
            else:
                self.fate[key] = target
        self.new_files.update(new_entries)
        self._touch()

    def move_file(self, path, new_path):
        """Rename/move one file to ``new_path`` (full repository path).
        Returns False when it is already there."""
        path = norm_path(path)
        new_path = norm_path(new_path)
        if not new_path:
            raise EditError("The new path is empty.")
        owner = self._check_editable(path, "move")
        if new_path == path:
            return False
        self._check_target_free(new_path, ignore={path})
        self._apply_moves([(owner, new_path)])
        return True

    def rename_file(self, path, new_name):
        name = validate_name(new_name)
        return self.move_file(path, join_path(parent_dir(path), name))

    def move_folder(self, folder, new_folder):
        """Move/rename every file under ``folder`` to ``new_folder``."""
        src = norm_dir(folder)
        dst = norm_dir(new_folder)
        if not src:
            raise EditError("The repository root cannot be moved.")
        if dst == src:
            return 0
        if dst.startswith(src):
            raise EditError("A folder cannot be moved into itself.")
        files = sorted(p for p in self.projected() if p.startswith(src))
        empty = sorted(d for d in self.new_dirs if d.startswith(src))
        if not files and not empty:
            raise EditError(f"'{src}' is empty.")
        owners = [(p, self._check_editable(p, "move")) for p in files]
        moving = set(files)
        for p in files:
            self._check_target_free(dst + p[len(src):], ignore=moving)
        if dst:
            blocker = self._file_blocks_folder(dst, ignore=moving)
            if blocker:
                raise EditError(f"'{blocker}' is a file, so it cannot be used as a folder.")
        self._apply_moves([(owner, dst + p[len(src):]) for p, owner in owners])
        for marker in empty:
            self.new_dirs.discard(marker)
            self.new_dirs.add(dst + marker[len(src):])
        self._touch()
        return len(files)

    def rename_folder(self, folder, new_name):
        name = validate_name(new_name)
        src = norm_dir(folder)
        return self.move_folder(src, parent_dir(src) + name + "/")

    def move_into(self, items, target_folder):
        """Move files and folders ('folder/' form) into ``target_folder``,
        each keeping its own name. Returns the number of files moved."""
        target = norm_dir(target_folder)
        moved = 0
        for item in items:
            if str(item).endswith("/"):
                src = norm_dir(item)
                moved += self.move_folder(src, target + base_name(src) + "/")
            elif self.move_file(item, target + base_name(item)):
                moved += 1
        return moved

    def replace_file(self, path, local_path):
        """Stage new content for an existing (or staged) file."""
        if not os.path.isfile(local_path):
            raise EditError(f"Local file not found: {local_path}")
        kind, key = self._check_editable(path, "replace")
        if kind == "new":
            self.new_files[key] = local_path
        else:
            self.replace[key] = local_path
        self._touch()

    def upload(self, local_path, dest_path):
        """Stage a local file at ``dest_path``. A file already there becomes
        a content replacement. Returns 'new' or 'replace'."""
        if not os.path.isfile(local_path):
            raise EditError(f"Local file not found: {local_path}")
        dest = norm_path(dest_path)
        if not dest:
            raise EditError("The destination path is empty.")
        if dest in self.projected():
            self.replace_file(dest, local_path)
            return "replace"
        self._check_target_free(dest)
        self.new_files[dest] = local_path
        self._touch()
        return "new"

    def mkdir(self, folder):
        folder = norm_dir(folder)
        if not folder:
            raise EditError("Enter a folder name.")
        for part in folder.rstrip("/").split("/"):
            validate_name(part)
        if folder in self.projected_dirs():
            raise EditError(f"'{folder}' already exists.")
        blocker = self._file_blocks_folder(folder)
        if blocker:
            raise EditError(f"'{blocker}' is a file, so it cannot be used as a folder.")
        self.new_dirs.add(folder)
        self._touch()

    def set_metadata(self, operations, summary="", original=None, edited=None):
        if operations:
            self.metadata = {
                "operations": list(operations),
                "summary": summary,
                "original": original,
                "edited": edited,
            }
        else:
            self.metadata = None

    # ------------------------------------------------------------------
    # pending-changes list + undo
    # ------------------------------------------------------------------

    def changes(self):
        """Pending changes in display order: dicts with key, kind, label and
        paths (the repository paths involved)."""
        out = []
        for original in self.base:
            if original not in self.fate:
                continue
            dst = self.fate[original]
            if dst is None:
                out.append({"key": ("delete", original), "kind": "delete",
                            "label": f"Delete    {original}", "paths": (original,)})
            else:
                out.append({"key": ("move", original), "kind": "move",
                            "label": f"Move      {original}  ->  {dst}",
                            "paths": (original, dst)})
        for original, local in self.replace.items():
            dst = self.fate.get(original, original)
            out.append({"key": ("replace", original), "kind": "replace",
                        "label": f"Replace   {dst}  <-  {local}", "paths": (dst,)})
        for path in sorted(self.new_files):
            out.append({"key": ("upload", path), "kind": "upload",
                        "label": f"Upload    {self.new_files[path]}  ->  {path}",
                        "paths": (path,)})
        file_dirs = self._file_dirs()
        for folder in sorted(self.new_dirs):
            if folder in file_dirs:
                continue  # files went in: the folder now exists through them
            out.append({"key": ("mkdir", folder), "kind": "mkdir",
                        "label": f"New folder {folder}  (stays local until a file goes in)",
                        "paths": (folder,)})
        if self.metadata:
            summary = self.metadata.get("summary") or (
                f"{len(self.metadata['operations'])} field change(s)"
            )
            out.append({"key": ("metadata", None), "kind": "metadata",
                        "label": f"Metadata  {summary}", "paths": ()})
        return out

    def actionable_count(self):
        """Changes that send something to archive.org (not empty folders)."""
        return sum(1 for change in self.changes() if change["kind"] != "mkdir")

    def has_changes(self):
        return bool(self.fate or self.replace or self.new_files or self.new_dirs or self.metadata)

    def undo(self, key):
        kind, target = key
        if kind in ("delete", "move"):
            if target not in self.fate:
                return
            current = self.fate[target]
            ignore = {current} if current else set()
            if self._path_taken(target, ignore=ignore):
                raise EditError(
                    f"Cannot restore '{target}': another pending change puts a file "
                    "there. Undo that change first."
                )
            folder = parent_dir(target)
            blocker = self._file_blocks_folder(folder, ignore=ignore) if folder else None
            if blocker:
                raise EditError(
                    f"Cannot restore '{target}': a pending change put a file at '{blocker}'."
                )
            self.fate.pop(target, None)
        elif kind == "replace":
            self.replace.pop(target, None)
        elif kind == "upload":
            self.new_files.pop(target, None)
        elif kind == "mkdir":
            self.new_dirs.discard(target)
        elif kind == "metadata":
            self.metadata = None
        self._touch()

    def discard_all(self):
        self.fate.clear()
        self.replace.clear()
        self.new_files.clear()
        self.new_dirs.clear()
        self.metadata = None
        self._touch()

    # ------------------------------------------------------------------
    # apply
    # ------------------------------------------------------------------

    def build_steps(self):
        """Ordered S3/metadata steps. Each step is a dict:

        {"op": "delete", "path", "cascade", "change"}
        {"op": "move", "src", "dst", "change", "final"}   (S3 copy + delete)
        {"op": "upload", "local", "path", "replace", "change"}
        {"op": "metadata", "operations", "change"}

        ``change`` is the pending-change key the step belongs to; ``final``
        is False for the first hop of a cycle-breaking temporary move.
        """
        steps = []
        current = set(self.base)
        for original in self.base:
            if original in self.fate and self.fate[original] is None:
                steps.append({
                    "op": "delete", "path": original,
                    # derivatives are deleted alone; originals take their
                    # derivatives with them (what archive.org's own tool does)
                    "cascade": self.sources.get(original, SOURCE_ORIGINAL) != SOURCE_DERIVATIVE,
                    "change": ("delete", original),
                })
                current.discard(original)

        pending = {}
        for original in self.base:
            dst = self.fate.get(original)
            if dst is not None and dst != original:
                pending[original] = dst
        location = {original: original for original in pending}
        while pending:
            # a move is ready once nothing occupies its destination; after the
            # deletes, an occupied destination always holds a file that is
            # itself still waiting to move away
            ready = sorted(o for o, dst in pending.items() if dst not in current)
            if ready:
                original = ready[0]
                dst = pending.pop(original)
                steps.append({"op": "move", "src": location[original], "dst": dst,
                              "change": ("move", original), "final": True})
                current.discard(location[original])
                current.add(dst)
                continue
            # Only cycles are left (e.g. a <-> b swapping names). They cannot
            # be done in one Apply: the classic fix (park one file under a
            # temporary name) needs a COPY of that just-created temp file, and
            # archive.org refuses to copy a file it has not finished
            # processing (live-verified 2026-11-17: copy 1 s after a 200
            # upload -> 400 "copy-source refers to missing object").
            blocked = sorted(f"{location[o]} -> {dst}" for o, dst in pending.items())
            raise EditError(
                "These renames swap or rotate names: " + ", ".join(blocked) + ". "
                "archive.org can only copy files it has finished processing, so do it in two "
                "rounds: Apply a rename to a temporary name first, wait until Repository Files "
                "lists it (no longer 'processing'), then rename again."
            )

        for original, local in self.replace.items():
            dst = self.fate.get(original, original)
            if dst is None:
                continue
            steps.append({"op": "upload", "local": local, "path": dst, "replace": True,
                          "change": ("replace", original)})
        for path in sorted(self.new_files):
            steps.append({"op": "upload", "local": self.new_files[path], "path": path,
                          "replace": False, "change": ("upload", path)})
        if self.metadata:
            steps.append({"op": "metadata", "operations": list(self.metadata["operations"]),
                          "change": ("metadata", None)})
        return steps

    def complete(self, change_key):
        """Drop a change that was applied (or abandoned after a partial failure)."""
        kind, target = change_key
        if kind in ("delete", "move"):
            self.fate.pop(target, None)
        elif kind == "replace":
            self.replace.pop(target, None)
        elif kind == "upload":
            self.new_files.pop(target, None)
        elif kind == "metadata":
            self.metadata = None
        self._touch()

    def rebase(self, remote_files, file_sources=None, processing=()):
        """Re-anchor pending changes on a fresh listing. Changes whose original
        file is gone are dropped; returns their descriptions."""
        dropped = []
        fresh = EditPlan(self.identifier, remote_files, file_sources, processing)
        base = fresh._base_set
        for original, dst in self.fate.items():
            if original not in base:
                dropped.append(f"{original} (no longer on the item)")
            elif dst is not None and dst in base and dst not in self.fate:
                # a file appeared at the destination meanwhile (and is staying)
                dropped.append(f"move {original} -> {dst} ('{dst}' now exists)")
            else:
                fresh.fate[original] = dst
        for original, local in self.replace.items():
            if original in base:
                fresh.replace[original] = local
            else:
                dropped.append(f"replace {original} (no longer on the item)")
        for path, local in self.new_files.items():
            if path in base and path not in fresh.fate:
                fresh.replace[path] = local  # it appeared meanwhile: now a replace
            else:
                fresh.new_files[path] = local
        fresh.new_dirs = set(self.new_dirs)
        fresh.metadata = self.metadata
        fresh._touch()
        self.__dict__.update(fresh.__dict__)
        return dropped
