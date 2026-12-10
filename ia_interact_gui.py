#!/usr/bin/env python3
import os
import re
import threading
import time
import webbrowser
from urllib.parse import quote, urlparse, unquote
from urllib.request import url2pathname
from tkinter import simpledialog
try:
    import requests
except ModuleNotFoundError as e:
    raise SystemExit(
        "Missing dependency 'requests'. Install it with: python3 -m pip install requests"
    ) from e
try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ModuleNotFoundError as e:
    raise SystemExit(
        "Tkinter is not available in this Python environment. "
        "Install tkinter support (for example: sudo apt install python3-tk) "
        "or run this script with a Python build that includes Tk support."
    ) from e

# Optional drag & drop support (files/folders dropped from the OS file manager).
# Importing tkinterdnd2 patches tkinter widgets with drop_target_register()/
# dnd_bind(); TkinterDnD.require(root) loads the tkdnd Tcl extension. The GUI
# works normally without it - drag & drop is simply disabled.
try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
except Exception:
    TkinterDnD = None
    DND_FILES = None

try:
    from ia_accounts import AccountStore
except Exception:
    AccountStore = None

try:
    import ia_network
except Exception:
    ia_network = None

try:
    import ia_drafts
except Exception:
    ia_drafts = None

try:
    import ia_metadata
except Exception:
    ia_metadata = None

try:
    import ia_settings
except Exception:
    ia_settings = None

try:
    from version import __version__
except Exception:
    __version__ = "unknown"

try:
    import ia_update
except Exception:
    ia_update = None

try:
    import ia_upload_log
except Exception:
    ia_upload_log = None

import ia_s3
import ia_edit_plan
from ia_edit_plan import EditError


_dpi_awareness_done = False


def _enable_windows_dpi_awareness():
    """Make this process DPI-aware on Windows (idempotent, no-op elsewhere).

    Must run before the Tk root is created. Without it Windows virtualizes the
    process to 96 DPI and DWM bitmap-stretches the window (blurry text), and
    the app cannot see the display's real scaling at all. Tk then derives its
    point-based font scaling from the real DPI automatically.
    """
    global _dpi_awareness_done
    if _dpi_awareness_done or os.name != "nt":
        return
    _dpi_awareness_done = True
    try:
        import ctypes
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 (Windows 10 1703+)
            if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
        except Exception:
            pass
        try:
            # Per-monitor v1 (Windows 8.1+); S_OK == 0
            if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:
                return
        except Exception:
            pass
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # system-aware fallback
        except Exception:
            pass
    except Exception:
        pass


def _resource_path(relative_path):
    """Absolute path to a bundled resource, working from source and frozen.

    In a PyInstaller bundle, data files (--add-data) land under sys._MEIPASS;
    from a source checkout they resolve relative to this file.
    """
    import sys
    if getattr(sys, "_MEIPASS", None):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative_path)


def _fmt_bytes(n):
    if n is None:
        return "?"
    if n < 1024:
        return f"{n} B"
    value = float(n)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024.0
        if value < 1024:
            return f"{value:.1f} {unit}"
    return f"{value:.1f} PiB"


def enumerate_folder_files(folder_path):
    """Recursively collect every file under folder_path.

    Returns (entries, errors). Each entry is a dict with:
      - "local_path": absolute path of the file on disk
      - "rel": the file path relative to folder_path, using "/" separators
    errors is a list of (path, message) tuples for directories that could
    not be read (e.g. permission problems); the walk continues past them.
    """
    entries = []
    errors = []

    def on_error(err):
        errors.append((getattr(err, "filename", None) or folder_path, str(err)))

    for root, dirs, files in os.walk(folder_path, onerror=on_error):
        dirs.sort()
        for file_name in sorted(files):
            file_path = os.path.join(root, file_name)
            rel = os.path.relpath(file_path, folder_path).replace(os.sep, "/")
            if not rel or rel == "." or rel.startswith("../"):
                continue
            entries.append({"local_path": os.path.abspath(file_path), "rel": rel})
    return entries, errors


SCRAPE_URL = "https://archive.org/services/search/v1/scrape"

# (label, collection identifier, mediatype) for the Create Repository page.
# The mediatype MUST be sent explicitly: archive.org defaults every item to
# 'data' when none is given (live-verified 2026-11: opensource_media items
# created via S3/CLI are ~90% mediatype='data'), so without this a video or
# audio upload gets no player on the item page. Mapping matches the choices
# archive.org's own web uploader offers.
IA_COLLECTIONS = [
    ("Community data", "opensource_media", "data"),
    ("Community texts", "opensource", "texts"),
    ("Community audio", "opensource_audio", "audio"),
    ("Community video", "opensource_movies", "movies"),
    ("Community software", "open_source_software", "software"),
    ("Community images", "opensource_image", "image"),
    ("Test collection (item is deleted after 30 days)", "test_collection", "data"),
]

# (label, licenseurl)
IA_LICENSES = [
    ("No license selected", ""),
    ("CC0 1.0 Universal (public domain dedication)", "https://creativecommons.org/publicdomain/zero/1.0/"),
    ("CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/"),
    ("CC BY-SA 4.0", "https://creativecommons.org/licenses/by-sa/4.0/"),
    ("CC BY-NC 4.0", "https://creativecommons.org/licenses/by-nc/4.0/"),
    ("CC BY-NC-SA 4.0", "https://creativecommons.org/licenses/by-nc-sa/4.0/"),
    ("CC BY-ND 4.0", "https://creativecommons.org/licenses/by-nd/4.0/"),
    ("GPL-3.0", "https://www.gnu.org/licenses/gpl-3.0.html"),
    ("Public Domain Mark 1.0", "https://creativecommons.org/publicdomain/mark/1.0/"),
]

# (label, MARC21 language code) for the language field. archive.org accepts
# any value but PREFERS MARC21 codes (their docs), and real items store codes
# ('eng', 'jpn', 'fre'...). The label is shown in the dropdown, the code is
# what gets written to the item.
IA_LANGUAGES = [
    ("", ""),
    ("German", "ger"),
    ("English", "eng"),
    ("French", "fre"),
    ("Spanish", "spa"),
    ("Italian", "ita"),
    ("Dutch", "dut"),
    ("Portuguese", "por"),
    ("Russian", "rus"),
    ("Japanese", "jpn"),
    ("Chinese", "chi"),
]

# Accepts codes and English names (older items carry either form); unknown
# values pass through unchanged so custom entries survive round-trips.
_LANGUAGE_CODE_BY_LABEL = {label: code for label, code in IA_LANGUAGES if code}


def language_to_code(value):
    """Normalize a language field to a MARC21-style code where known.

    'German' -> 'ger', 'ger' -> 'ger', 'deu' -> 'ger' (MARC alternative),
    anything else comes back stripped/unchanged.
    """
    value = (value or "").strip()
    if not value:
        return ""
    code = _LANGUAGE_CODE_BY_LABEL.get(value)
    if code:
        return code
    aliases = {"deu": "ger", "fra": "fre", "zho": "chi"}
    return aliases.get(value.lower(), value)

# archive.org identifier rules: 5-100 chars, alphanumeric plus ._-,
# must start with an alphanumeric character.
IA_IDENTIFIER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{4,99}$")


def slugify_identifier(title):
    """Suggest an archive.org identifier from a title (ia-gui style)."""
    slug = (title or "").strip().lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug).strip("-._")
    return slug[:100]


def identifier_valid(identifier):
    return bool(IA_IDENTIFIER_RE.match(identifier or ""))


# Lightweight reachability probe for the status indicator. A small, stable
# metadata item; 200 means the archive.org API is serving requests.
IA_HEALTH_URL = "https://archive.org/metadata/nasa"


def fetch_item_file_info(identifier, timeout=(6, 30), proxies=None):
    """Map of remote file name -> {"size", "md5"} for an item (empty if absent)."""
    try:
        response = requests.get(
            f"https://archive.org/metadata/{quote(identifier)}",
            timeout=timeout,
            proxies=proxies,
        )
    except requests.RequestException:
        return None  # network problem: unknown
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    info = {}
    for file_info in (data.get("files") or []) if isinstance(data, dict) else []:
        name = file_info.get("name")
        if not name:
            continue
        try:
            size = int(file_info.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        info[name] = {
            "size": size,
            "md5": file_info.get("md5") or "",
            "source": file_info.get("source") or "",
        }
    return info

def file_md5(path, chunk_size=1024 * 1024):
    """MD5 hex digest of a local file (streamed)."""
    import hashlib
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()

def is_duplicate_upload(local_path, remote_entry):
    """True when the local file is already on the item, identical.

    Requires exact size match; when the remote file carries an md5, the
    local hash must match too. Callers compare full repository paths, so a
    same-named file in a DIFFERENT folder is never considered a duplicate.
    """
    if not remote_entry:
        return False
    try:
        if os.path.getsize(local_path) != remote_entry.get("size"):
            return False
    except OSError:
        return False
    remote_md5 = (remote_entry.get("md5") or "").strip()
    if not remote_md5:
        return True  # same path + same size, no hash to check
    try:
        return file_md5(local_path) == remote_md5
    except OSError:
        return False

def check_ia_alive(timeout=6, proxies=None):
    """Probe archive.org reachability. Returns (alive, detail)."""
    try:
        response = requests.get(IA_HEALTH_URL, timeout=timeout, proxies=proxies)
    except requests.RequestException as exc:
        return False, str(exc)
    if response.status_code == 200:
        return True, "archive.org is reachable"
    return False, f"HTTP {response.status_code} {response.reason}"

def identifier_exists(identifier, timeout=(6, 30), proxies=None):
    """True when the identifier already exists on archive.org.

    The metadata API answers HTTP 200 with an empty JSON object for
    nonexistent items, so the parsed payload must be checked (not the code).
    """
    try:
        response = requests.get(
            f"https://archive.org/metadata/{quote(identifier)}",
            timeout=timeout,
            proxies=proxies,
        )
    except requests.RequestException:
        return None  # network problem: unknown, not taken
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    metadata = data.get("metadata") if isinstance(data, dict) else None
    return bool(isinstance(metadata, dict) and metadata.get("identifier"))


def extract_screenname(value):
    """Extract a screenname from a bare name, @name, or profile URL."""
    value = (value or "").strip()
    if not value:
        return ""
    if "://" in value or value.lower().startswith("archive.org/"):
        candidate = value if "://" in value else "https://" + value
        try:
            path = urlparse(candidate).path
        except ValueError:
            return ""
        for part in path.split("/"):
            if part.startswith("@") and len(part) > 1:
                return part[1:].strip()
        return ""
    return value.lstrip("@").strip()


def parse_screennames(raw):
    """Split a raw screenname field (names, @names, or URLs) into names."""
    names = []
    for part in re.split(r"[,\s]+", raw or ""):
        name = extract_screenname(part)
        if name and name not in names:
            names.append(name)
    return names


def scrape_search_items(query, proxies=None):
    """Page through archive.org's search/scrape API for one query.

    Returns (items, error); items are {"identifier", "title"} dicts.
    Note: the endpoint returns 0 items when `fields` does not include
    `title`, so both fields are always requested here.
    """
    items = []
    cursor = None
    for _ in range(50):  # hard cap on pages
        params = {"q": query, "fields": "identifier,title", "count": 10000}
        if cursor:
            params["cursor"] = cursor
        try:
            response = requests.get(SCRAPE_URL, params=params, timeout=(30, 120), proxies=proxies)
        except requests.RequestException as exc:
            return [], f"Search request failed: {exc}"
        if response.status_code != 200:
            return [], f"Search error: {response.status_code} {response.reason}"
        try:
            data = response.json()
        except ValueError:
            return [], "Search response was not valid JSON."
        if data.get("error"):
            return [], f"Search error: {data['error']}"
        page = data.get("items") or []
        items.extend(
            {"identifier": item.get("identifier", ""), "title": item.get("title", "")}
            for item in page
            if item.get("identifier")
        )
        cursor = data.get("cursor")
        if not cursor or not page:
            break
    items.sort(key=lambda item: item["identifier"].lower())
    return items, None


def build_file_tree_rows(file_paths):
    """Build directory-style rows from flat 'a/b/c' file paths.
    Paths ending with '/' are folder markers: they emit a folder row even
    when they contain no files (empty folders, issue #10).

    Returns a list of row dicts:
      files:   {"type": "file", "label", "depth", "file_index", "path"}
      folders: {"type": "folder", "label", "depth", "path",
                "file_indices": [flat indices of every contained file],
                "children": [child rows], "collapsed": False}
    Folders are listed before files at each level, both alphabetical.
    """
    root = {"dirs": {}, "files": []}
    for index, path in enumerate(file_paths):
        parts = [part for part in path.split("/") if part]
        if not parts:
            continue
        node = root
        for part in parts[:-1]:
            node = node["dirs"].setdefault(part, {"dirs": {}, "files": []})
        if path.endswith("/"):
            # empty-folder marker: a childless folder row (0 files)
            node["dirs"].setdefault(parts[-1], {"dirs": {}, "files": []})
        else:
            node["files"].append((index, path))

    def build(node, depth, prefix):
        rows = []
        for name in sorted(node["dirs"], key=str.lower):
            child = node["dirs"][name]
            folder_path = f"{prefix}{name}/"
            children = build(child, depth + 1, folder_path)
            file_indices = []
            for row in children:
                if row["type"] == "folder":
                    file_indices.extend(row["file_indices"])
                else:
                    file_indices.append(row["file_index"])
            rows.append(
                {
                    "type": "folder",
                    "label": f"{name}/",
                    "depth": depth,
                    "path": folder_path,
                    "file_indices": file_indices,
                    "children": children,
                    "collapsed": False,
                }
            )
        for index, path in sorted(node["files"], key=lambda item: item[1].lower()):
            name = path.rsplit("/", 1)[-1]
            rows.append(
                {
                    "type": "file",
                    "label": name,
                    "depth": depth,
                    "file_index": index,
                    "path": path,
                }
            )
        return rows

    return build(root, 0, "")


def fetch_account_repositories(names, include_favorites=True, proxies=None):
    """Fetch every repository uploaded by the given account name(s).

    For each name both uploader search forms are queried and merged (union by
    identifier) so items appear no matter which uploader field they carry;
    names containing uppercase that find nothing are retried in lowercase.
    Optionally each account's favorites collection (fav-<name>) is included.
    Returns (items, error) where items are {"identifier", "title", "saved"}
    dicts sorted by identifier.
    """
    merged = {}
    upload_ids = set()
    for name in names:
        variants = [name]
        if name != name.lower():
            variants.append(name.lower())
        for variant in variants:
            found_for_variant = 0
            queries = [
                f"_uploader_screenname:{variant}",
                f"_uploader_useritem:@{variant}",
            ]
            if include_favorites:
                queries.append(f"collection:fav-{variant}")
            for query in queries:
                fetched, error = scrape_search_items(query, proxies=proxies)
                if error:
                    return [], error
                found_for_variant += len(fetched)
                is_favorites = query.startswith("collection:fav-")
                for item in fetched:
                    identifier = item["identifier"]
                    if not is_favorites:
                        upload_ids.add(identifier)
                    existing = merged.get(identifier)
                    if existing is None:
                        record = dict(item)
                        record["saved"] = is_favorites
                        merged[identifier] = record
                    elif not existing.get("title") and item.get("title"):
                        existing["title"] = item["title"]
            if found_for_variant:
                break
    # Anything actually uploaded by one of the accounts is not tagged
    # [saved], even if another account also favorited it.
    for identifier in upload_ids:
        record = merged.get(identifier)
        if record is not None:
            record["saved"] = False
    items = list(merged.values())
    items.sort(key=lambda item: item["identifier"].lower())
    return items, None


class ProgressFileWrapper:
    """Wraps an open binary file so requests streams the upload while we count
    bytes - and, with ``hasher``, MD5 the exact bytes sent (no second read of
    the file; compared against archive.org's ETag after the PUT)."""

    def __init__(self, file_obj, on_read=None, hasher=None):
        self._file = file_obj
        self._on_read = on_read
        self._hasher = hasher

    def read(self, amt=-1):
        data = self._file.read(amt)
        if data:
            if self._hasher is not None:
                self._hasher.update(data)
            if self._on_read is not None:
                self._on_read(len(data))
        return data

    def __getattr__(self, name):
        return getattr(self._file, name)


class _ProgressReporter:
    """Thread-side progress bridge: funnels updates to the Tk thread via after()."""

    def __init__(self, gui, total_files, kind):
        self.gui = gui
        self.total_files = total_files
        self.kind = kind
        self.file_index = 0
        self.file_name = ""
        self.total_bytes = 0
        self.transferred = 0
        self._last_ui = 0.0
        self._file_start = 0.0

    def start_file(self, index, name, total_bytes):
        self.file_index = index
        self.file_name = name
        self.total_bytes = total_bytes or 0
        self.transferred = 0
        self._file_start = time.time()
        self._sync(True)

    def add_bytes(self, n):
        self.transferred += n
        now = time.time()
        if now - self._last_ui >= 0.1:
            self._last_ui = now
            self._sync(False)

    def finish_file(self):
        self._sync(True)

    def idle(self, text="Idle"):
        def _do():
            self.gui.progress_bar.configure(value=0)
            self.gui.progress_label.configure(text=text)
        self.gui.after(0, _do)

    def _sync(self, force):
        total = self.total_bytes
        transferred = self.transferred
        pct = min(100.0, transferred / total * 100.0) if total > 0 else 0.0
        elapsed = time.time() - self._file_start
        speed = transferred / elapsed if elapsed > 0 else 0.0
        index = self.file_index
        total_files = self.total_files
        name = self.file_name
        kind = self.kind

        def _do():
            self.gui.progress_bar.configure(value=pct)
            self.gui.progress_label.configure(
                text=(
                    f"{kind.capitalize()} {index}/{total_files}: {name}  "
                    f"{_fmt_bytes(transferred)} / {_fmt_bytes(total)} ({pct:.1f}%)  "
                    f"{_fmt_bytes(speed)}/s"
                )
            )
        self.gui.after(0, _do)


class IAInteractGUI(tk.Tk):
    COLOR_BG = "#0f1218"
    COLOR_PANEL = "#161b24"
    COLOR_PANEL_ALT = "#1c2330"
    COLOR_ENTRY = "#0c1016"
    COLOR_BORDER = "#2a3445"
    COLOR_TEXT = "#e6ebf5"
    COLOR_MUTED = "#aab6c9"
    COLOR_ACCENT = "#4d8edb"
    COLOR_ACCENT_ACTIVE = "#63a0e8"
    COLOR_ACCENT_MUTED = "#2d3f5b"
    COLOR_SELECTION_BG = "#2f6eb6"
    COLOR_SELECTION_FG = "#ffffff"
    # Repository Files: pending Edit-mode states / processing overlay.
    EDIT_COLORS = {
        "delete": "#ef7a7a",
        "new": "#7fd88f",
        "move": "#e8c06a",
        "replace": "#e8c06a",
        "processing": "#8fa3c0",
        "system": "#8a96a8",
    }
    REMOTE_TITLE_BROWSE = "Repository Files (select for download)"
    REMOTE_TITLE_EDIT = "Repository Files - EDIT MODE (changes are staged until you Apply)"
    def __init__(self):
        _enable_windows_dpi_awareness()
        super().__init__()
        self._set_window_icon()
        self._ui_scale = 1.0
        self._configure_scaling()
        # Row counts are DPI-adaptive so the fixed parts of the layout keep
        # fitting as fonts grow with the display scaling.
        self._list_rows = max(6, round(16 / self._ui_scale))
        self._status_rows = max(4, round(7 / self._ui_scale))
        self.title(f"IA Interact GUI v{__version__}")
        # Wide-first window: the file lists are the centerpiece and get the
        # vertical budget; controls live in compact horizontal strips.
        self.geometry(f"{int(1280 * self._ui_scale)}x{int(700 * self._ui_scale)}")
        self.minsize(
            min(int(1060 * self._ui_scale), int(self.winfo_screenwidth() * 0.95)),
            min(int(560 * self._ui_scale), int(self.winfo_screenheight() * 0.9)),
        )
        self._configure_dark_theme()

        self.access_key = ""
        self.secret_key = ""
        self.current_identifier = ""

        self.remote_files = []
        self.remote_tree_rows = []
        self.remote_visible_rows = []
        self._remote_select_lock = False
        self.local_files = []
        self._local_select_lock = False

        self.access_key_var = tk.StringVar()
        self.secret_key_var = tk.StringVar()
        self.repo_var = tk.StringVar()
        self.target_directory_var = tk.StringVar(value="uploads")
        self.keep_folder_name_var = tk.BooleanVar(value=True)
        # Upload defaults: derivative generation off by stock (issue #7);
        # skip already-uploaded identical files (issue #5).
        self.upload_derive_var = tk.BooleanVar(value=False)
        self.skip_existing_var = tk.BooleanVar(value=True)
        # Viewers: collapsible folder-tree view mode (folders start COLLAPSED
        # - you see just folders until a folder is expanded; off = flat list).
        self.remote_tree_mode_var = tk.BooleanVar(value=True)
        self.local_tree_mode_var = tk.BooleanVar(value=True)
        self._local_expanded = set()    # local tree: folder paths expanded
        self._remote_expanded = set()   # remote tree: folder paths expanded
        self.local_tree_rows = []
        self.local_visible_rows = []

        # Repository listing details ({path: {size, md5, source}}) and the
        # paths the remote viewer shows (listing + recent changes still being
        # processed by archive.org, or the Edit-mode projection).
        self.remote_file_info = {}
        self.remote_view_paths = []
        # Recent changes archive.org has accepted but not yet processed:
        # {identifier: {"added": {path: md5 or ""}, "removed": set(paths)}}.
        # Its public file list lags minutes to days behind (issue #18).
        self._recent_changes = {}
        self._recent_lock = threading.Lock()
        self._task_summary_text = ""
        self.remote_tasks_label = None
        self._edit_change_keys = []

        # Staged Edit mode: nothing is sent until "Apply" (ia_edit_plan).
        self.edit_mode_var = tk.BooleanVar(value=False)
        self.edit_plan = None
        self._edit_apply_running = False
        self.edit_panel = None
        self.edit_changes_listbox = None
        self.edit_apply_button = None
        self.edit_tasks_label = None
        self.remote_frame = None
        self.upload_preview_label = None

        self.login_frame = None
        self.main_frame = None
        self.remote_listbox = None
        self.local_listbox = None
        self.local_files_frame = None
        self.dnd_hint_label = None
        self.status_text = None
        self.account_repos = []
        self.account_repos_listbox = None
        self.account_repos_count_label = None
        self._repos_fetch_running = False

        self.account_store = AccountStore() if AccountStore is not None else None
        if self.account_store is not None:
            try:
                self.account_store.load()
            except Exception:
                pass
        self.current_profile = None

        # Network profiles (proxy config) + per-transfer retry count.
        self.network_store = ia_network.NetworkStore() if ia_network is not None else None
        if self.network_store is not None:
            try:
                self.network_store.load()
            except Exception:
                pass
        self.retry_var = tk.IntVar(value=5)

        # Drafts: named, saved upload workspaces (repo field, target dir,
        # keep-folder flag, local file list).
        self.draft_store = ia_drafts.DraftStore() if ia_drafts is not None else None
        if self.draft_store is not None:
            try:
                self.draft_store.load()
            except Exception:
                pass
        self._network_active_var = tk.StringVar(value="")

        # User choices (Window menu) - persisted in settings.json.
        self.settings_store = ia_settings.SettingsStore() if ia_settings is not None else None
        if self.settings_store is not None:
            try:
                self.settings_store.load()
            except Exception:
                pass
        self.remember_window_var = tk.BooleanVar(value=bool(self.settings_store.get("remember_window"))) if self.settings_store else tk.BooleanVar(value=False)
        self.auto_expand_var = tk.BooleanVar(value=bool(self.settings_store.get("auto_expand_folders"))) if self.settings_store else tk.BooleanVar(value=False)
        self.log_txt_var = tk.BooleanVar(value=bool(self.settings_store.get("log_uploads_txt"))) if self.settings_store else tk.BooleanVar(value=True)
        self.keep_old_var = tk.BooleanVar(
            value=bool(self.settings_store.get("keep_old_versions")) if self.settings_store else True
        )
        # Upload log (issues #8/#18): written per file, read by Skip existing.
        log_dir_override = ""
        if self.settings_store is not None:
            try:
                log_dir_override = self.settings_store.get("log_directory") or ""
            except Exception:
                log_dir_override = ""
        self.upload_log = (
            ia_upload_log.UploadLog.in_dir(ia_upload_log.default_log_dir(log_dir_override))
            if ia_upload_log is not None else None
        )

        self.cancel_event = threading.Event()

        # IA status indicator + offline action queue (see _ia_* methods).
        self._ia_alive = None          # None=unknown, True/False from last check
        self._ia_check_running = False
        self._ia_check_scheduled = False
        self._ia_last_checked = 0.0
        self._ia_action_queue = []     # FIFO: {kind, description, starter, queued_at}
        self.ia_status_label = None
        self._ia_queue_frame = None
        self._ia_queue_listbox = None

        self.profile_combobox = None
        self.current_profile_label = None
        self.progress_bar = None
        self.progress_label = None
        self.cancel_transfer_button = None
        self.upload_button = None
        self.download_button = None
        self.dnd_enabled = False
        self._dnd_load_failed = False

        self.update_store = ia_update.UpdateStore() if ia_update is not None else None
        self._update_check_lock = threading.Lock()
        self._update_check_running = False
        self._update_check_pending = None

        self._build_menu()
        self._build_login_screen()
        self._restore_or_center()
        self.protocol("WM_DELETE_WINDOW", self._on_window_close)

    def _set_window_icon(self):
        """Show the Internet Archive logo in the title bar and taskbar.

        iconphoto(True, ...) also applies to every Toplevel opened from this
        root (account manager, create-repository page, ...). PNG works on
        all platforms with Tk 8.6+; silently skipped if the asset is missing.
        """
        try:
            icon_path = _resource_path(os.path.join("assets", "icons", "internet-archive.png"))
            if os.path.exists(icon_path):
                self._icon_photo = tk.PhotoImage(file=icon_path)
                self.iconphoto(True, self._icon_photo)
        except Exception:
            pass  # icon is cosmetic; never block startup on it

    def _configure_scaling(self):
        """Compute the UI pixel scale factor from the display's real DPI.

        Tk derives its font scaling (points -> pixels) from the process DPI
        automatically once the process is DPI-aware (see
        _enable_windows_dpi_awareness); it must NOT be overridden. The old
        implementation set `tk scaling` from winfo_fpixels("1i"), which is
        itself just 72 * the current scaling, so on every start it silently
        multiplied the font scale by 0.75 - all text rendered ~25% smaller
        than in other applications. Window geometry is scaled by this
        factor instead, and fixed row counts are divided by it.
        """
        try:
            dpi = self.winfo_fpixels("1i")
        except tk.TclError:
            dpi = 96.0
        self._ui_scale = max(1.0, min(2.0, dpi / 96.0))

    def _fit_window_to_content(self):
        """Enlarge the window to fit the current content, clamped to the screen.
        Skipped when the user opted into "Remember window size/position" -
        their remembered size must win over the content's preference
        (otherwise the post-login re-fit wiped their size: issue #13)."""
        if self.remember_window_var.get():
            return
        try:
            self.update_idletasks()
            needed_w = self.main_frame.winfo_reqwidth() + 24
            needed_h = self.main_frame.winfo_reqheight() + 48  # + title bar
            max_w = int(self.winfo_screenwidth() * 0.95)
            max_h = int(self.winfo_screenheight() * 0.92)
            width = min(max(self.winfo_width(), needed_w), max_w)
            height = min(max(self.winfo_height(), needed_h), max_h)
            self.geometry(f"{width}x{height}")
        except tk.TclError:
            pass

    def _center_on_screen(self):
        """Center this window on the primary monitor (called once at open)."""
        try:
            # winfo_width is unreliable before the window is mapped; the
            # explicitly-set geometry string is authoritative for the size
            # we asked for, and winfo/req sizes win once real.
            match = re.match(r"(\d+)x(\d+)", self.geometry())
            self.update_idletasks()
            width = self.winfo_width()
            height = self.winfo_height()
            if match:
                width = max(width, int(match.group(1)))
                height = max(height, int(match.group(2)))
            width = max(width, self.winfo_reqwidth())
            height = max(height, self.winfo_reqheight())
            screen_w = self.winfo_screenwidth()
            screen_h = self.winfo_screenheight()
            x = max(0, (screen_w - width) // 2)
            y = max(0, (screen_h - height) // 2)
            self.geometry(f"+{x}+{y}")
        except tk.TclError:
            pass

    def center_dialog(self, dialog):
        """Place a Toplevel centered over this window (wherever it is).

        Deliberately NOT clamped to the primary monitor: the dialog is smaller
        than the main window, so centering over it is always on-screen - and
        this way dialogs follow the main window onto other monitors too.
        """
        try:
            match = re.match(r"(\d+)x(\d+)", dialog.geometry())
            dialog.update_idletasks()
            width = dialog.winfo_width()
            height = dialog.winfo_height()
            if match:
                width = max(width, int(match.group(1)))
                height = max(height, int(match.group(2)))
            width = max(width, dialog.winfo_reqwidth())
            height = max(height, dialog.winfo_reqheight())
            px = self.winfo_rootx() + max(0, (self.winfo_width() - width) // 2)
            py = self.winfo_rooty() + max(0, (self.winfo_height() - height) // 2)
            dialog.geometry(f"+{px}+{py}")
        except tk.TclError:
            pass

    def _configure_dark_theme(self):
        self.configure(bg=self.COLOR_BG)
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")

        style.configure(
            ".",
            background=self.COLOR_BG,
            foreground=self.COLOR_TEXT,
            fieldbackground=self.COLOR_ENTRY,
            troughcolor=self.COLOR_PANEL,
            bordercolor=self.COLOR_BORDER,
            lightcolor=self.COLOR_BORDER,
            darkcolor=self.COLOR_BORDER,
            insertcolor=self.COLOR_TEXT,
        )
        style.configure("TFrame", background=self.COLOR_BG)
        style.configure("Card.TFrame", background=self.COLOR_PANEL)
        style.configure("TLabelframe", background=self.COLOR_BG, bordercolor=self.COLOR_BORDER)
        style.configure("TLabelframe.Label", background=self.COLOR_BG, foreground=self.COLOR_MUTED)
        style.configure("Card.TLabelframe", background=self.COLOR_PANEL, bordercolor=self.COLOR_BORDER)
        style.configure("Card.TLabelframe.Label", background=self.COLOR_PANEL, foreground=self.COLOR_TEXT)
        style.configure("TLabel", background=self.COLOR_BG, foreground=self.COLOR_TEXT)
        style.configure("Card.TLabel", background=self.COLOR_PANEL, foreground=self.COLOR_TEXT)
        style.configure("MutedCard.TLabel", background=self.COLOR_PANEL, foreground=self.COLOR_MUTED)
        style.configure("Muted.TLabel", background=self.COLOR_BG, foreground=self.COLOR_MUTED)
        style.configure("TCheckbutton", background=self.COLOR_BG, foreground=self.COLOR_TEXT)
        style.map(
            "TCheckbutton",
            background=[("active", self.COLOR_BG)],
            foreground=[("disabled", self.COLOR_MUTED)],
        )
        style.configure("Card.TCheckbutton", background=self.COLOR_PANEL, foreground=self.COLOR_TEXT)
        style.map(
            "Card.TCheckbutton",
            background=[("active", self.COLOR_PANEL)],
            foreground=[("disabled", self.COLOR_MUTED)],
        )
        style.configure(
            "Header.TLabel",
            background=self.COLOR_PANEL,
            foreground=self.COLOR_TEXT,
            font=("TkDefaultFont", 16, "bold"),
        )
        style.configure("TEntry", fieldbackground=self.COLOR_ENTRY, foreground=self.COLOR_TEXT, insertcolor=self.COLOR_TEXT)
        style.map("TEntry", fieldbackground=[("disabled", self.COLOR_PANEL_ALT)])
        # Readonly comboboxes (login Saved Profile) default to a light field
        # with light text in clam - unreadable. Give them dark fields.
        style.configure(
            "TCombobox",
            fieldbackground=self.COLOR_ENTRY,
            foreground=self.COLOR_TEXT,
            background=self.COLOR_PANEL_ALT,
            arrowcolor=self.COLOR_TEXT,
            bordercolor=self.COLOR_BORDER,
            lightcolor=self.COLOR_BORDER,
            darkcolor=self.COLOR_BORDER,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", self.COLOR_ENTRY), ("disabled", self.COLOR_PANEL_ALT)],
            foreground=[("readonly", self.COLOR_TEXT), ("disabled", self.COLOR_MUTED)],
            arrowcolor=[("disabled", self.COLOR_MUTED)],
            background=[("active", self.COLOR_BORDER)],
        )
        # The Retries TSpinbox (and any other spinbox): clam leaves unstyled
        # spinboxes with black text on the dark field and dark up/down arrows
        # that are nearly invisible. Give both full contrast.
        style.configure(
            "TSpinbox",
            fieldbackground=self.COLOR_ENTRY,
            foreground=self.COLOR_TEXT,
            background=self.COLOR_PANEL_ALT,
            arrowcolor=self.COLOR_TEXT,
            bordercolor=self.COLOR_BORDER,
            lightcolor=self.COLOR_BORDER,
            darkcolor=self.COLOR_BORDER,
            insertcolor=self.COLOR_TEXT,
        )
        style.map(
            "TSpinbox",
            fieldbackground=[("readonly", self.COLOR_ENTRY), ("disabled", self.COLOR_PANEL_ALT)],
            foreground=[("disabled", self.COLOR_MUTED)],
            arrowcolor=[("disabled", self.COLOR_MUTED)],
        )
        style.configure("TButton", background=self.COLOR_PANEL_ALT, foreground=self.COLOR_TEXT, padding=(10, 6))
        style.map(
            "TButton",
            background=[
                ("active", self.COLOR_BORDER),
                ("pressed", self.COLOR_BORDER),
                ("disabled", self.COLOR_PANEL_ALT),
            ],
            foreground=[("disabled", self.COLOR_MUTED)],
        )
        style.configure("Accent.TButton", background=self.COLOR_ACCENT, foreground=self.COLOR_SELECTION_FG, padding=(10, 6))
        style.map(
            "Accent.TButton",
            background=[
                ("active", self.COLOR_ACCENT_ACTIVE),
                ("pressed", self.COLOR_ACCENT_ACTIVE),
                ("disabled", self.COLOR_ACCENT_MUTED),
            ],
            foreground=[("disabled", self.COLOR_MUTED)],
        )
        # ttk.Combobox popdowns are plain Tk listboxes that ignore the ttk
        # style; theme them via the option database so dropdown items (e.g.
        # the My Repositories picker) are readable and have a visible
        # selection highlight.
        self.option_add("*TCombobox*Listbox.background", self.COLOR_ENTRY)
        self.option_add("*TCombobox*Listbox.foreground", self.COLOR_TEXT)
        self.option_add("*TCombobox*Listbox.selectBackground", self.COLOR_ACCENT_ACTIVE)
        self.option_add("*TCombobox*Listbox.selectForeground", self.COLOR_ENTRY)
        self.option_add("*TCombobox*Listbox.justify", "left")

        style.configure(
            "Vertical.TScrollbar",
            background=self.COLOR_PANEL_ALT,
            troughcolor=self.COLOR_PANEL,
            bordercolor=self.COLOR_BORDER,
            arrowcolor=self.COLOR_TEXT,
            darkcolor=self.COLOR_PANEL_ALT,
            lightcolor=self.COLOR_PANEL_ALT,
        )
        style.configure(
            "Horizontal.TScrollbar",
            background=self.COLOR_PANEL_ALT,
            troughcolor=self.COLOR_PANEL,
            bordercolor=self.COLOR_BORDER,
            arrowcolor=self.COLOR_TEXT,
            darkcolor=self.COLOR_PANEL_ALT,
            lightcolor=self.COLOR_PANEL_ALT,
        )
        # Scrollbar "proper theme modes": muted arrows and a quiet thumb when
        # there is nothing to scroll (empty file lists), and a subtle active
        # highlight otherwise - instead of full-contrast white arrows always.
        for orient in ("Vertical", "Horizontal"):
            style.map(
                f"{orient}.TScrollbar",
                arrowcolor=[
                    ("disabled", self.COLOR_MUTED),
                ],
                background=[
                    ("disabled", self.COLOR_PANEL),
                    ("active", self.COLOR_BORDER),
                ],
                darkcolor=[("disabled", self.COLOR_PANEL)],
                lightcolor=[("disabled", self.COLOR_PANEL)],
            )
        # Progressbar: dark trough + accent fill (clam's default is a light
        # gray/white slider that clashes with the dark theme).
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=self.COLOR_ENTRY,
            background=self.COLOR_ACCENT,
            bordercolor=self.COLOR_BORDER,
            lightcolor=self.COLOR_ACCENT,
            darkcolor=self.COLOR_ACCENT,
        )

    def _apply_dark_text_widget_theme(self, widget):
        # High-contrast selection: bright blue background with near-black
        # text (far more readable against the dark theme than white on blue).
        widget.configure(
            bg=self.COLOR_ENTRY,
            fg=self.COLOR_TEXT,
            selectbackground=self.COLOR_ACCENT_ACTIVE,
            selectforeground=self.COLOR_ENTRY,
            highlightthickness=1,
            highlightbackground=self.COLOR_BORDER,
            highlightcolor=self.COLOR_ACCENT,
            borderwidth=0,
            relief="flat",
        )

    @staticmethod
    def _extract_identifier_from_archive_url(value):
        candidate = value
        if "://" not in candidate and candidate.startswith("archive.org/"):
            candidate = f"https://{candidate}"

        try:
            parsed = urlparse(candidate)
        except ValueError:
            return None

        host = (parsed.hostname or "").lower()
        if host not in ("archive.org", "www.archive.org"):
            return None

        path_parts = [part for part in parsed.path.split("/") if part]
        if not path_parts:
            return None

        if path_parts[0] in ("details", "download", "metadata"):
            if len(path_parts) < 2:
                return None
            return path_parts[1]

        return path_parts[0]

    @staticmethod
    def extract_repo_identifier(repo_input):
        value = repo_input.strip().strip('"').strip("'")
        if not value:
            return None

        identifier = IAInteractGUI._extract_identifier_from_archive_url(value)
        if identifier:
            return identifier

        if "/" not in value and " " not in value:
            return value

        return None

    def _build_login_screen(self):
        self.login_frame = ttk.Frame(self, padding=20, style="TFrame")
        self.login_frame.pack(fill="both", expand=True)

        card = ttk.Frame(self.login_frame, padding=20, style="Card.TFrame")
        card.pack(expand=True)

        ttk.Label(card, text="IA Interact Login", style="Header.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 16)
        )

        profile_row = 1
        if self.account_store is not None:
            ttk.Label(card, text="Saved Profile", style="Card.TLabel").grid(
                row=profile_row, column=0, sticky="w", pady=(0, 8)
            )
            profile_combo_frame = ttk.Frame(card, style="Card.TFrame")
            profile_combo_frame.grid(row=profile_row, column=1, sticky="ew", pady=(0, 8))
            self.profile_combobox = ttk.Combobox(
                profile_combo_frame, values=[], state="readonly", width=46
            )
            self.profile_combobox.pack(side="left", fill="x", expand=True)
            self.profile_combobox.bind("<<ComboboxSelected>>", self._on_profile_selected)
            ttk.Button(
                profile_combo_frame, text="Manage", command=self._open_login_account_manager, width=10
            ).pack(side="left", padx=(8, 0))
            profile_row += 1

        ttk.Label(card, text="S3 Access Key", style="Card.TLabel").grid(row=profile_row, column=0, sticky="w", pady=(0, 8))
        ttk.Entry(card, textvariable=self.access_key_var, width=56).grid(row=profile_row, column=1, sticky="ew", pady=(0, 8))
        profile_row += 1

        ttk.Label(card, text="S3 Secret Key", style="Card.TLabel").grid(row=profile_row, column=0, sticky="w", pady=(0, 16))
        ttk.Entry(card, textvariable=self.secret_key_var, show="*", width=56).grid(row=profile_row, column=1, sticky="ew", pady=(0, 16))
        profile_row += 1

        ttk.Button(card, text="Login", command=self._handle_login, style="Accent.TButton").grid(row=profile_row, column=0, columnspan=2, sticky="ew")
        card.columnconfigure(1, weight=1)

        if self.account_store is not None:
            self._refresh_login_profiles()
            try:
                active = self.account_store.get_active()
            except Exception:
                active = None
            if active:
                self.profile_combobox.set(active)
                self._on_profile_selected()

    def _handle_login(self):
        access_key = self.access_key_var.get().strip()
        secret_key = self.secret_key_var.get().strip()

        if not access_key or not secret_key:
            messagebox.showerror("Missing credentials", "Both S3 Access Key and S3 Secret Key are required.")
            return

        self.access_key = access_key
        self.secret_key = secret_key

        os.environ["S3_ACCESS_KEY"] = access_key
        os.environ["S3_SECRET_KEY"] = secret_key

        selected = ""
        if self.profile_combobox is not None:
            selected = (self.profile_combobox.get() or "").strip()
        if selected and self.account_store is not None:
            try:
                if self.account_store.get_profile(selected):
                    self.account_store.set_active(selected)
                    self.current_profile = selected
            except Exception:
                pass

        self.login_frame.destroy()
        self._build_main_screen()
        self.append_status("Login complete. Credentials loaded for this session.")
        if self.current_profile:
            self.append_status(f"Active account profile: {self.current_profile}")

    def _build_main_screen(self):
        self.main_frame = ttk.Frame(self, padding=12, style="TFrame")
        self.main_frame.pack(fill="both", expand=True)

        account_bar = ttk.Frame(self.main_frame, style="TFrame")
        account_bar.pack(fill="x", pady=(0, 8))
        self.current_profile_label = ttk.Label(
            account_bar,
            text=f"Account: {self.current_profile or 'Manual (no profile)'}",
            style="TLabel",
        )
        self.current_profile_label.pack(side="left")

        self.ia_status_label = ttk.Label(account_bar, text="IA: checking\u2026", style="MutedCard.TLabel")
        self.ia_status_label.pack(side="left", padx=(14, 0))
        self.ia_status_label.bind("<Button-1>", lambda event: self._ia_check_now())

        ttk.Button(
            account_bar, text="Create Repository", command=self._open_create_repository_dialog
        ).pack(side="right", padx=(0, 8))
        ttk.Button(
            account_bar, text="Edit Repository", command=self._enter_edit_mode
        ).pack(side="right", padx=(0, 8))
        ttk.Button(
            account_bar, text="Browse Repositories", command=self._open_repositories_page
        ).pack(side="right", padx=(0, 8))
        if self.account_store is not None:
            ttk.Button(
                account_bar, text="Accounts", command=self._open_main_account_manager
            ).pack(side="right")

        # Command strip. Row 0: the repository, then the transfer options,
        # then the two actions LAST on the far right - options are set first,
        # the action is the final step (issue #17). Row 1: where uploads land,
        # full width with a live path preview (issue #16).
        command_bar = ttk.LabelFrame(self.main_frame, text="Repository & Actions", padding=8, style="Card.TLabelframe")
        command_bar.pack(fill="x")
        command_bar.columnconfigure(1, weight=1)
        ttk.Label(command_bar, text="Repository", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(command_bar, textvariable=self.repo_var).grid(row=0, column=1, sticky="ew", padx=(0, 6))
        ttk.Button(command_bar, text="Load Files", command=self.load_repository_files, style="Accent.TButton").grid(row=0, column=2, padx=(0, 14))
        ttk.Checkbutton(
            command_bar, text="Derive", variable=self.upload_derive_var,
            style="Card.TCheckbutton",
        ).grid(row=0, column=3, padx=(0, 8))
        ttk.Checkbutton(
            command_bar, text="Skip existing", variable=self.skip_existing_var,
            style="Card.TCheckbutton",
        ).grid(row=0, column=4, padx=(0, 14))
        self.upload_button = ttk.Button(command_bar, text="Upload", command=self.upload_selected_local_files, style="Accent.TButton")
        self.upload_button.grid(row=0, column=5, padx=(0, 6))
        self.download_button = ttk.Button(command_bar, text="Download", command=self.download_selected_repository_files, style="Accent.TButton")
        self.download_button.grid(row=0, column=6)

        ttk.Label(command_bar, text="Upload to", style="Card.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=(8, 0))
        target_row = ttk.Frame(command_bar, style="Card.TFrame")
        target_row.grid(row=1, column=1, columnspan=6, sticky="ew", pady=(8, 0))
        target_row.columnconfigure(1, weight=1)
        ttk.Label(target_row, text="folder in the item:", style="MutedCard.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(target_row, textvariable=self.target_directory_var).grid(row=0, column=1, sticky="ew")
        ttk.Button(
            target_row, text="Item root", command=lambda: self.target_directory_var.set("")
        ).grid(row=0, column=2, padx=(6, 0))
        self.upload_preview_label = ttk.Label(
            command_bar, text="", style="MutedCard.TLabel", justify="left",
            wraplength=int(1000 * self._ui_scale),
        )
        self.upload_preview_label.grid(row=2, column=1, columnspan=6, sticky="w", pady=(3, 0))
        for var in (self.repo_var, self.target_directory_var, self.keep_folder_name_var):
            var.trace_add("write", lambda *_: self._update_upload_preview())

        # Queued actions panel: shown only while actions wait for archive.org
        # to come back online (see _submit_ia_action / _refresh_ia_queue_ui).
        self._ia_queue_frame = ttk.LabelFrame(
            self.main_frame, text="Queued - waiting for archive.org", padding=8, style="Card.TLabelframe"
        )
        self._ia_queue_listbox = tk.Listbox(
            self._ia_queue_frame, selectmode=tk.EXTENDED, exportselection=False,
            activestyle="none", height=4,
        )
        self._apply_dark_text_widget_theme(self._ia_queue_listbox)
        self._ia_queue_listbox.pack(side="left", fill="both", expand=True)
        queue_buttons = ttk.Frame(self._ia_queue_frame, style="TFrame")
        queue_buttons.pack(side="left", anchor="n", padx=(8, 0))
        ttk.Button(queue_buttons, text="Try now", command=self._ia_check_now).pack(anchor="e")
        ttk.Button(
            queue_buttons, text="Remove selected", command=self._remove_queued_ia_actions
        ).pack(anchor="e", pady=(4, 0))

        list_container = ttk.Frame(self.main_frame, style="TFrame")
        list_container.pack(fill="both", expand=True, pady=(8, 8))
        list_container.columnconfigure(0, weight=1)
        list_container.columnconfigure(1, weight=1)
        list_container.rowconfigure(0, weight=1)

        remote_frame = ttk.LabelFrame(list_container, text=self.REMOTE_TITLE_BROWSE, padding=8, style="Card.TLabelframe")
        self.remote_frame = remote_frame
        remote_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        remote_frame.columnconfigure(0, weight=1)
        remote_frame.rowconfigure(0, weight=1)

        self.remote_listbox = tk.Listbox(
            remote_frame,
            selectmode=tk.EXTENDED,
            exportselection=False,
            activestyle="none",
            height=self._list_rows,
        )
        self._apply_dark_text_widget_theme(self.remote_listbox)
        self.remote_listbox.bind("<<ListboxSelect>>", self._on_remote_select)
        self.remote_listbox.bind("<Double-Button-1>", self._toggle_remote_folder)
        self.remote_listbox.bind("<Button-1>", self._on_viewer_click)
        self.remote_listbox.bind("<Button-3>", self._show_remote_context_menu)
        if self.tk.call("tk", "windowingsystem") == "aqua":
            # macOS: secondary click arrives as Button-2 / Control-click
            self.remote_listbox.bind("<Button-2>", self._show_remote_context_menu)
            self.remote_listbox.bind("<Control-Button-1>", self._show_remote_context_menu)
        self.remote_listbox.bind("<Delete>", lambda event: self._edit_delete_selected())
        self.remote_listbox.bind("<F2>", lambda event: self._edit_rename_selected())
        remote_scroll = ttk.Scrollbar(remote_frame, orient="vertical", command=self.remote_listbox.yview)
        remote_scroll_x = ttk.Scrollbar(remote_frame, orient="horizontal", command=self.remote_listbox.xview)
        self.remote_listbox.configure(yscrollcommand=remote_scroll.set, xscrollcommand=remote_scroll_x.set)
        self.remote_listbox.grid(row=0, column=0, sticky="nsew")
        remote_scroll.grid(row=0, column=1, sticky="ns")
        remote_scroll_x.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        remote_options = ttk.Frame(remote_frame, style="Card.TFrame")
        remote_options.grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Checkbutton(
            remote_options,
            text="Folder view",
            variable=self.remote_tree_mode_var,
            command=self._render_remote_rows,
            style="Card.TCheckbutton",
        ).pack(side="left")
        ttk.Button(remote_options, text="Expand all", width=10, command=self._remote_expand_all).pack(side="left", padx=(10, 0))
        ttk.Button(remote_options, text="Collapse all", width=10, command=self._remote_collapse_all).pack(side="left", padx=(6, 0))
        ttk.Checkbutton(
            remote_options,
            text="Edit mode",
            variable=self.edit_mode_var,
            command=self._on_edit_mode_toggled,
            style="Card.TCheckbutton",
        ).pack(side="left", padx=(16, 0))
        self._build_edit_panel(remote_frame)

        local_frame = ttk.LabelFrame(list_container, text="Local Files (select for upload)", padding=8, style="Card.TLabelframe")
        local_frame.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        self.local_files_frame = local_frame
        local_frame.columnconfigure(0, weight=1)
        local_frame.rowconfigure(0, weight=1)

        self.local_listbox = tk.Listbox(
            local_frame,
            selectmode=tk.EXTENDED,
            exportselection=False,
            activestyle="none",
            height=self._list_rows,
        )
        self._apply_dark_text_widget_theme(self.local_listbox)
        self.local_listbox.bind("<<ListboxSelect>>", self._on_local_select)
        self.local_listbox.bind("<Double-Button-1>", self._toggle_local_folder)
        self.local_listbox.bind("<Button-1>", self._on_viewer_click)
        local_scroll = ttk.Scrollbar(local_frame, orient="vertical", command=self.local_listbox.yview)
        local_scroll_x = ttk.Scrollbar(local_frame, orient="horizontal", command=self.local_listbox.xview)
        self.local_listbox.configure(yscrollcommand=local_scroll.set, xscrollcommand=local_scroll_x.set)
        self.local_listbox.grid(row=0, column=0, sticky="nsew")
        local_scroll.grid(row=0, column=1, sticky="ns")
        local_scroll_x.grid(row=1, column=0, sticky="ew", pady=(6, 0))

        local_buttons = ttk.Frame(local_frame, style="Card.TFrame")
        local_buttons.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(local_buttons, text="Add Files", command=self.select_local_files).pack(side="left")
        ttk.Button(local_buttons, text="Add Folder", command=self.select_local_folder).pack(side="left", padx=8)
        ttk.Button(local_buttons, text="Remove Selected", command=self.remove_selected_local_files).pack(side="left")
        ttk.Button(local_buttons, text="Clear", command=self.clear_local_files).pack(side="left", padx=8)

        local_options = ttk.Frame(local_frame, style="Card.TFrame")
        local_options.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Checkbutton(
            local_options,
            text="Keep folder name in upload path",
            variable=self.keep_folder_name_var,
            command=self._on_keep_folder_name_toggled,
            style="Card.TCheckbutton",
        ).pack(side="left")
        ttk.Checkbutton(
            local_options,
            text="Folder view",
            variable=self.local_tree_mode_var,
            command=self._refresh_local_files,
            style="Card.TCheckbutton",
        ).pack(side="left", padx=(16, 0))
        ttk.Button(local_options, text="Expand all", width=10, command=self._local_expand_all).pack(side="left", padx=(10, 0))
        ttk.Button(local_options, text="Collapse all", width=10, command=self._local_collapse_all).pack(side="left", padx=(6, 0))

        self.dnd_hint_label = ttk.Label(local_frame, text="", style="MutedCard.TLabel")
        self.dnd_hint_label.grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # Bottom info strip: three compact cells side by side (My Repositories
        # | Progress | Status) instead of stacked full-width frames.
        info_container = ttk.Frame(self.main_frame, style="TFrame")
        info_container.pack(fill="x")
        info_container.columnconfigure(0, weight=2)
        info_container.columnconfigure(1, weight=3)
        info_container.columnconfigure(2, weight=3)

        repos_frame = ttk.LabelFrame(
            info_container, text="My Repositories (double-click to open)", padding=8, style="Card.TLabelframe"
        )
        repos_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        repos_frame.columnconfigure(0, weight=1)
        self.account_repos_listbox = tk.Listbox(
            repos_frame,
            selectmode=tk.BROWSE,
            activestyle="none",
            exportselection=False,
            height=4,
        )
        self._apply_dark_text_widget_theme(self.account_repos_listbox)
        self.account_repos_listbox.bind("<Double-Button-1>", self._use_account_repository)
        self.account_repos_listbox.grid(row=0, column=0, sticky="ew")
        repos_scroll = ttk.Scrollbar(repos_frame, orient="vertical", command=self.account_repos_listbox.yview)
        self.account_repos_listbox.configure(yscrollcommand=repos_scroll.set)
        repos_scroll.grid(row=0, column=1, sticky="ns")
        repos_footer = ttk.Frame(repos_frame, style="Card.TFrame")
        repos_footer.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        ttk.Button(repos_footer, text="Refresh", command=self.refresh_account_repositories).pack(side="left")
        self.account_repos_count_label = ttk.Label(repos_footer, text="", style="MutedCard.TLabel")
        self.account_repos_count_label.pack(side="left", padx=(8, 0))

        progress_frame = ttk.LabelFrame(info_container, text="Progress", padding=8, style="Card.TLabelframe")
        progress_frame.grid(row=0, column=1, sticky="nsew", padx=(0, 6))
        progress_frame.columnconfigure(0, weight=1)

        self.progress_bar = ttk.Progressbar(progress_frame, mode="determinate", maximum=100)
        self.progress_bar.grid(row=0, column=0, sticky="ew")
        self.cancel_transfer_button = ttk.Button(
            progress_frame, text="Cancel", command=self._cancel_transfer, state="disabled", width=10
        )
        self.cancel_transfer_button.grid(row=0, column=1, sticky="w", padx=(8, 0))
        ttk.Label(progress_frame, text="Retries (0=\u221e)", style="MutedCard.TLabel").grid(
            row=0, column=2, sticky="e", padx=(8, 4)
        )
        retries_spin = ttk.Spinbox(
            progress_frame, from_=0, to=10, textvariable=self.retry_var, width=3
        )
        retries_spin.grid(row=0, column=3, sticky="e")
        # wraplength keeps long progress lines from widening the grid column
        # and squeezing the neighbouring panels during transfers (issue #11).
        self.progress_label = ttk.Label(
            progress_frame, text="Idle", style="Card.TLabel",
            wraplength=int(300 * self._ui_scale), justify="left",
        )
        self.progress_label.grid(row=1, column=0, columnspan=4, sticky="w", pady=(4, 0))

        status_frame = ttk.LabelFrame(info_container, text="Status", padding=8, style="Card.TLabelframe")
        status_frame.grid(row=0, column=2, sticky="nsew")
        status_frame.columnconfigure(0, weight=1)
        status_frame.rowconfigure(0, weight=1)

        # Text + themed ttk scrollbar instead of ScrolledText: the classic
        # ScrolledText scrollbar is a native light-white widget that cannot
        # be themed - it glared against the dark theme.
        status_inner = ttk.Frame(status_frame, style="TFrame")
        status_inner.grid(row=0, column=0, sticky="nsew")
        status_inner.columnconfigure(0, weight=1)
        status_inner.rowconfigure(0, weight=1)
        self.status_text = tk.Text(
            status_inner, height=self._status_rows, wrap="word", state="disabled", padx=8, pady=8
        )
        self._apply_dark_text_widget_theme(self.status_text)
        self.status_text.grid(row=0, column=0, sticky="nsew")
        status_scroll = ttk.Scrollbar(status_inner, orient="vertical", command=self.status_text.yview)
        self.status_text.configure(yscrollcommand=status_scroll.set)
        status_scroll.grid(row=0, column=1, sticky="ns")

        # Enable drag & drop (optional tkinterdnd2) now that the local files
        # panel exists.
        self._set_dnd_hint(self._configure_dnd())
        if self.dnd_enabled:
            self.append_status(
                "Drag & drop enabled: drop files or folders onto the Local Files panel."
            )

        # Grow the window if the DPI-scaled content needs more room than the
        # default geometry provides (never beyond the screen). Deliberately NO
        # re-centering here: that would yank the window away from wherever
        # the user moved it during login.
        self._fit_window_to_content()

        # Auto-list this account's repositories from the profile's saved IA
        # screenname (no typing needed).
        self.refresh_account_repositories()

        # First IA reachability check shortly after the main screen exists;
        # the indicator then refreshes itself on an adaptive schedule.
        self.after(300, self._ia_check_now)

        # Defer the automatic background update check until the main screen
        # (and its status log) exist so any "update available" notice has
        # somewhere to land. Runs at most once every 7 days (see ia_update).
        self.after(2000, self._maybe_auto_check)

    def _make_dark_menu(self, parent=None):
        """A tk.Menu with explicit dark colors (tk menus ignore the ttk style)."""
        return tk.Menu(
            parent or self,
            tearoff=0,
            bg=self.COLOR_PANEL,
            fg=self.COLOR_TEXT,
            activebackground=self.COLOR_ACCENT,
            activeforeground="#ffffff",
            disabledforeground=self.COLOR_MUTED,
        )

    def _build_menu(self):
        menubar = self._make_dark_menu()
        self.menubar = menubar

        network_menu = self._make_dark_menu(menubar)
        network_menu.add_command(label="Network Settings...", command=self._open_network_dialog)
        network_menu.add_command(label="Test Connection", command=self._ia_check_now)
        network_menu.add_separator()
        menubar.add_cascade(label="Network", menu=network_menu)
        self.network_menu = network_menu

        drafts_menu = self._make_dark_menu(menubar)
        drafts_menu.add_command(label="Save Draft...", command=self._save_draft)
        drafts_menu.add_command(label="Manage Drafts...", command=self._open_drafts_dialog)
        drafts_menu.add_separator()
        menubar.add_cascade(label="Drafts", menu=drafts_menu)
        self.drafts_menu = drafts_menu

        window_menu = self._make_dark_menu(menubar)
        window_menu.add_checkbutton(
            label="Remember window size/position",
            variable=self.remember_window_var,
            command=self._on_remember_window_toggled,
        )
        window_menu.add_checkbutton(
            label="Auto-expand folders when added",
            variable=self.auto_expand_var,
            command=self._on_auto_expand_toggled,
        )
        window_menu.add_checkbutton(
            label="Log uploads to .txt (Skip existing reads it too)",
            variable=self.log_txt_var,
            command=self._on_log_txt_toggled,
        )
        window_menu.add_command(label="Open Upload Log", command=self._open_upload_log)
        window_menu.add_separator()
        window_menu.add_checkbutton(
            label="Keep backups of replaced/deleted files (history/)",
            variable=self.keep_old_var,
            command=self._on_keep_old_toggled,
        )
        menubar.add_cascade(label="Window", menu=window_menu)
        self.window_menu = window_menu

        help_menu = self._make_dark_menu(menubar)
        help_menu.add_command(label="Check for Updates...", command=self._open_update_dialog)
        help_menu.add_separator()
        help_menu.add_command(label="About IA Interact", command=self._open_about_dialog)
        menubar.add_cascade(label="Help", menu=help_menu)
        self.configure(menu=menubar)
        self._rebuild_network_menu()
        self._rebuild_drafts_menu()

    def _on_window_close(self):
        plan = self.edit_plan
        if plan is not None and plan.has_changes():
            if not messagebox.askyesno(
                "Unapplied changes",
                f"Edit mode has {len(plan.changes())} pending change(s) for '{plan.identifier}' "
                "that were never applied. Quit and discard them?",
                parent=self,
            ):
                return
        if self._edit_apply_running:
            if not messagebox.askyesno(
                "Apply in progress",
                "Changes are being sent to archive.org right now. Quit anyway? "
                "(Steps not yet sent are lost; sent ones still complete on archive.org.)",
                parent=self,
            ):
                return
        self._save_window_geometry()
        self.destroy()

    # ---------------- Window menu user choices ----------------

    def _persist_setting(self, key, value):
        if self.settings_store is not None:
            try:
                self.settings_store.set(key, value)
            except Exception:
                pass

    def _on_remember_window_toggled(self):
        self._persist_setting("remember_window", self.remember_window_var.get())
        if self.remember_window_var.get():
            # remember the CURRENT geometry right away
            self._persist_setting("window_geometry", self.geometry())

    def _on_auto_expand_toggled(self):
        self._persist_setting("auto_expand_folders", self.auto_expand_var.get())

    def _on_log_txt_toggled(self):
        self._persist_setting("log_uploads_txt", self.log_txt_var.get())

    def _on_keep_old_toggled(self):
        self._persist_setting("keep_old_versions", self.keep_old_var.get())

    def _keep_old_headers(self, keep_old=None):
        """x-archive-keep-old-version: archive.org moves a replaced/deleted
        file to history/files/<name>.~N~ instead of discarding it."""
        if keep_old is None:
            keep_old = self.keep_old_var.get()
        return {"x-archive-keep-old-version": "1"} if keep_old else {}

    @staticmethod
    def _open_path(path):
        """Open a file/folder with the OS default handler (cross-platform)."""
        import subprocess
        import sys
        if os.name == "nt":
            os.startfile(path)  # noqa: S606 - user-requested local open
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])

    def _open_upload_log(self):
        if self.upload_log is None:
            messagebox.showerror("Upload log", "The upload log module is unavailable.", parent=self)
            return
        path = self.upload_log.path
        target = path if os.path.isfile(path) else os.path.dirname(path)
        if not os.path.exists(target):
            messagebox.showinfo(
                "Upload log",
                "Nothing has been logged yet. The log will be created at: " + path,
                parent=self,
            )
            return
        try:
            self._open_path(target)
        except Exception as exc:
            messagebox.showerror("Upload log", f"Could not open {target}: {exc}", parent=self)

    def _restore_or_center(self):
        """Restore the remembered size/position (clamped to screen) when the
        user opted in; otherwise center on the primary monitor."""
        if self.remember_window_var.get() and self.settings_store is not None:
            geometry = self.settings_store.get("window_geometry") or ""
            match = re.match(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", geometry)
            if match:
                try:
                    self.update_idletasks()
                    w, h, x, y = (int(g) for g in match.groups())
                    screen_w = self.winfo_screenwidth()
                    screen_h = self.winfo_screenheight()
                    # keep it reachable: clamp inside the visible screen
                    x = min(max(x, -w + 120), max(0, screen_w - 120))
                    y = min(max(y, 0), max(0, screen_h - 120))
                    self.geometry(f"{w}x{h}+{x}+{y}")
                    return
                except tk.TclError:
                    pass
        self._center_on_screen()

    def _save_window_geometry(self):
        if self.remember_window_var.get() and self.settings_store is not None:
            self._persist_setting("window_geometry", self.geometry())

    def _log_transfer(self, run_state, identifier, remote_path, status,
                      size=None, md5=None, local_path=None):
        """Append ONE file outcome to the upload log right away (issue #18:
        a crash or power cut keeps every line written so far). Worker-thread
        safe. ``run_state`` is a per-run dict so a write error is reported
        once per run instead of once per file."""
        if self.upload_log is None or not run_state.get("log"):
            return
        ok, error = self.upload_log.append(
            identifier, remote_path, status, size=size, md5=md5, local_path=local_path,
        )
        if not ok and not run_state.get("log_error_shown"):
            run_state["log_error_shown"] = True
            self.append_status(f"Could not write the upload log ({self.upload_log.path}): {error}")

    def _rebuild_network_menu(self):
        """Refresh the Network menu's quick profile entries (radiobuttons)."""
        menu = getattr(self, "network_menu", None)
        if menu is None:
            return
        menu.delete(3, "end")  # keep Settings / Test Connection / separator
        names = []
        active = ""
        if self.network_store is not None:
            try:
                names = self.network_store.list_names()
                active = self.network_store.get_active() or ""
            except Exception:
                pass
        self._network_active_var.set(active)
        for name in names:
            menu.add_radiobutton(
                label=name,
                variable=self._network_active_var,
                value=name,
                command=lambda n=name: self._activate_network_profile(n),
            )
        if not names:
            menu.add_command(label="(no saved profiles)", state="disabled")

    def _activate_network_profile(self, name):
        try:
            self.network_store.set_active(name)
        except ValueError as exc:
            self.append_status(f"Network profile switch failed: {exc}")
            return
        self.append_status(f"Network profile '{name}' applied.")
        self._ia_check_now()  # indicator reflects the new route

    def _rebuild_drafts_menu(self):
        """Refresh the Drafts menu's quick-apply entries."""
        menu = getattr(self, "drafts_menu", None)
        if menu is None:
            return
        menu.delete(3, "end")  # keep Save / Manage / separator
        drafts = []
        if self.draft_store is not None:
            try:
                drafts = self.draft_store.list_drafts()
            except Exception:
                pass
        for draft in drafts[:12]:  # cap the quick-apply section
            menu.add_command(
                label=f"Apply: {draft['name']}",
                command=lambda n=draft["name"]: self._apply_draft(n),
            )
        if not drafts:
            menu.add_command(label="(no drafts)", state="disabled")

    # ---------------- Drafts ----------------

    def _save_draft(self):
        if self.draft_store is None:
            return
        default_name = self.repo_var.get().strip() or time.strftime("draft-%Y%m%d-%H%M%S")
        name = simpledialog.askstring(
            "Save Draft", "Draft name:", initialvalue=default_name, parent=self
        )
        if not name or not name.strip():
            return
        name = name.strip()
        if self.draft_store.get_draft(name) is not None:
            if not messagebox.askyesno(
                "Save Draft", f"A draft named '{name}' already exists. Overwrite it?",
                parent=self,
            ):
                return
        data = {
            "repo": self.repo_var.get().strip(),
            "target_directory": self.target_directory_var.get().strip(),
            "keep_folder_name": self.keep_folder_name_var.get(),
            "local_files": [
                {
                    "local_path": entry["local_path"],
                    "rel": entry["rel"],
                    "folder_root": entry.get("folder_root"),
                    "empty_folder": bool(entry.get("empty_folder")),
                }
                for entry in self.local_files
            ],
        }
        try:
            self.draft_store.save_draft(name, data)
        except ValueError as exc:
            messagebox.showerror("Save Draft", str(exc), parent=self)
            return
        self._rebuild_drafts_menu()
        self.append_status(
            f"Draft '{name}' saved ({len(data['local_files'])} file(s))."
        )

    def _apply_draft(self, name):
        if self.draft_store is None:
            return
        draft = None
        try:
            draft = self.draft_store.get_draft(name)
        except Exception:
            pass
        if not draft:
            messagebox.showerror("Drafts", f"Draft '{name}' not found.", parent=self)
            return
        data = draft.get("data", {})
        self.repo_var.set(data.get("repo", ""))
        self.target_directory_var.set(data.get("target_directory", "uploads"))
        self.keep_folder_name_var.set(bool(data.get("keep_folder_name", True)))
        self.local_files = []
        for entry in data.get("local_files", []):
            if not isinstance(entry, dict) or not entry.get("local_path"):
                continue
            restored = {
                "local_path": entry["local_path"],
                "rel": entry.get("rel", os.path.basename(entry["local_path"])),
                "folder_root": entry.get("folder_root"),
            }
            # Empty-folder rows (issue #10) must come back as folder rows.
            # Drafts saved before v1.3.1 did not store the flag, so a path
            # that is a directory on disk is recognised as one too.
            if entry.get("empty_folder") or os.path.isdir(entry["local_path"]):
                restored["empty_folder"] = True
            self.local_files.append(restored)
        self._refresh_local_files()
        self._warn_duplicate_targets()
        missing = sum(
            1 for entry in self.local_files
            if not entry.get("empty_folder") and not os.path.isfile(entry["local_path"])
        )
        note = f"; {missing} file(s) missing on disk" if missing else ""
        self.append_status(f"Draft '{name}' applied ({len(self.local_files)} file(s){note}).")

    def _open_drafts_dialog(self):
        DraftsDialog(self)

    def _open_about_dialog(self):
        dialog = tk.Toplevel(self)
        dialog.title("About IA Interact")
        dialog.configure(bg=self.COLOR_BG)
        dialog.transient(self)
        dialog.resizable(False, False)

        body = ttk.Frame(dialog, padding=20, style="TFrame")
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="IA Interact", style="Header.TLabel").pack(anchor="w")
        ttk.Label(body, text=f"Version {__version__}", style="Card.TLabel").pack(anchor="w", pady=(4, 12))

        repo_url = (
            ia_update.RELEASES_LATEST_URL
            if ia_update is not None
            else "https://github.com/harrypm/IA-Interact"
        )
        info = (
            "A small desktop client for interacting with Internet Archive\n"
            "repositories (upload, download, list, delete, move).\n\n"
            f"Source / releases:\n{repo_url}\n\n"
            "S3 credentials are stored locally only; see README for details."
        )
        ttk.Label(body, text=info, style="Card.TLabel", justify="left").pack(anchor="w")

        ttk.Button(body, text="Close", command=dialog.destroy, style="Accent.TButton").pack(anchor="e", pady=(16, 0))
        self.center_dialog(dialog)

        try:
            dialog.wait_visibility()
        except tk.TclError:
            pass
        try:
            dialog.grab_set()
        except tk.TclError:
            pass
        try:
            dialog.focus_set()
        except tk.TclError:
            pass

    def _open_update_dialog(self):
        UpdateDialog(self)

    def _maybe_auto_check(self):
        if ia_update is None or self.update_store is None:
            return
        try:
            due = self.update_store.is_due()
        except Exception:
            due = False
        if due:
            self._run_update_check(manual=False)

    @staticmethod
    def _update_result_error(message):
        return {"ok": False, "tag": "", "available": False, "cmp": None, "error": message}

    def _run_update_check(self, manual, on_result=None):
        """Run a single update check on a daemon thread.

        Shared by the automatic background check (manual=False) and the Update
        dialog (manual=True). Guarded so only one check runs at a time.

        Thread safety: the worker thread NEVER touches Tk. It only computes the
        result (ia_update.check_for_update) and stashes it in
        ``self._update_check_pending`` under the lock. A main-thread poller
        (``_poll_update_check``, scheduled via ``after`` from here) drains the
        pending result and does all UI/store work on the Tk thread. This avoids
        the ``RuntimeError: main thread is not in main loop`` that calling
        ``after``/widget methods from a background thread can raise.
        """
        if ia_update is None or self.update_store is None:
            if on_result is not None:
                on_result(self._update_result_error("Update checker unavailable."))
            return

        with self._update_check_lock:
            if self._update_check_running:
                if on_result is not None:
                    on_result(self._update_result_error("An update check is already running."))
                return
            self._update_check_running = True
            self._update_check_pending = None

        def worker():
            result = ia_update.check_for_update(__version__)
            with self._update_check_lock:
                self._update_check_pending = (result, manual, on_result)
                self._update_check_running = False

        threading.Thread(target=worker, daemon=True).start()
        self.after(50, self._poll_update_check)

    def _poll_update_check(self):
        """Main-thread poller: drain a completed update check and finish it on the Tk thread."""
        with self._update_check_lock:
            pending = self._update_check_pending
            self._update_check_pending = None
            running = self._update_check_running
        if pending is not None:
            result, manual, on_result = pending
            self._on_update_check_done(result, manual, on_result)
            return
        if running:
            self.after(50, self._poll_update_check)

    def _on_update_check_done(self, result, manual, on_result):
        # Persist the result + cached availability on the Tk thread (no race with reads).
        if result.get("ok") and self.update_store is not None:
            try:
                self.update_store.record(result["tag"], __version__)
            except Exception:
                pass
        if on_result is not None:
            try:
                on_result(result)
            except Exception:
                pass
        # Silent auto-check: only surface a notice when an update is actually
        # available and the status log exists. Manual results are shown by the dialog.
        if (
            not manual
            and self.status_text is not None
            and result.get("ok")
            and result.get("available")
        ):
            self.append_status(
                f"Update available: {result['tag']} (current v{__version__}). "
                "See Help > Check for Updates."
            )

    def append_status(self, message):
        def _append():
            self.status_text.configure(state="normal")
            self.status_text.insert("end", f"{message}\n")
            self.status_text.see("end")
            self.status_text.configure(state="disabled")

        if self.status_text is None:
            return
        self.status_text.after(0, _append)

    def _set_transfer_running(self, running):
        def _do():
            if self.upload_button is not None:
                self.upload_button.configure(state="normal" if not running else "disabled")
            if self.download_button is not None:
                self.download_button.configure(state="normal" if not running else "disabled")
            if self.cancel_transfer_button is not None:
                self.cancel_transfer_button.configure(state="normal" if running else "disabled")
        self.after(0, _do)

    def _cancel_transfer(self):
        self.cancel_event.set()
        self.append_status("Cancel requested; finishing current operation...")

    def _refresh_login_profiles(self):
        if self.profile_combobox is None or self.account_store is None:
            return
        try:
            names = self.account_store.list_names()
        except Exception:
            names = []
        self.profile_combobox["values"] = names
        current = (self.profile_combobox.get() or "").strip()
        if current and current not in names:
            self.profile_combobox.set("")

    def _on_profile_selected(self, event=None):
        if self.profile_combobox is None or self.account_store is None:
            return
        name = (self.profile_combobox.get() or "").strip()
        if not name:
            return
        try:
            profile = self.account_store.get_profile(name)
        except Exception:
            profile = None
        if profile:
            self.access_key_var.set(profile.get("access_key", ""))
            self.secret_key_var.set(profile.get("secret_key", ""))

    def _refresh_profile_label(self):
        if self.current_profile_label is None:
            return
        name = self.current_profile or "Manual (no profile)"
        self.current_profile_label.configure(text=f"Account: {name}")

    def _refresh_account_ui(self):
        self._refresh_login_profiles()
        self._refresh_profile_label()

    def _open_login_account_manager(self):
        if self.account_store is None:
            return
        AccountManagerDialog(
            self,
            self.account_store,
            on_change=self._refresh_account_ui,
            mode="manage",
            switch_callback=None,
        )

    def _open_main_account_manager(self):
        if self.account_store is None:
            return
        AccountManagerDialog(
            self,
            self.account_store,
            on_change=self._refresh_account_ui,
            mode="switch",
            switch_callback=self._switch_account_from_dialog,
        )

    def _open_repositories_page(self):
        RepositoriesDialog(self)

    def _account_screennames(self):
        """Screennames saved on the active account profile (may be several)."""
        if self.account_store is None or not self.current_profile:
            return []
        try:
            profile = self.account_store.get_profile(self.current_profile)
        except Exception:
            profile = None
        if not profile:
            return []
        return parse_screennames(profile.get("screenname") or "")

    def refresh_account_repositories(self):
        """Load the account's repositories into the main-window picker."""
        if self._repos_fetch_running:
            return
        names = self._account_screennames()
        if not names:
            self.account_repos = []
            if self.account_repos_listbox is not None:
                self.account_repos_listbox.delete(0, "end")
            if self.account_repos_count_label is not None:
                self.account_repos_count_label.configure(
                    text="No IA screenname set for this account (add one in Accounts)."
                )
            return
        self._repos_fetch_running = True
        if self.account_repos_count_label is not None:
            self.account_repos_count_label.configure(text="Loading account repositories...")
        names_label = ", ".join(names)

        def worker():
            items, error = fetch_account_repositories(
                names, include_favorites=True, proxies=self._proxies()
            )

            def done():
                self._repos_fetch_running = False
                if self.account_repos_count_label is not None:
                    self.account_repos_count_label.configure(text="")
                if error:
                    self.append_status(f"Account repositories load failed: {error}")
                    return
                self.account_repos = items
                if self.account_repos_listbox is not None:
                    self.account_repos_listbox.delete(0, "end")
                    for item in items:
                        title = item["title"] or ""
                        line = f"{item['identifier']}    {title}" if title else item["identifier"]
                        if item.get("saved"):
                            line += "  [saved]"
                        self.account_repos_listbox.insert("end", line)
                if self.account_repos_count_label is not None:
                    uploads = sum(1 for item in items if not item.get("saved"))
                    saved = len(items) - uploads
                    text = f"{len(items)} repositories for {names_label}"
                    if saved:
                        text += f" ({uploads} uploaded, {saved} saved)"
                    self.account_repos_count_label.configure(text=text)

            self.after(0, done)

        threading.Thread(target=worker, daemon=True).start()

    def _use_account_repository(self, event=None):
        """Load the repository picked in the account repositories list."""
        if self.account_repos_listbox is None:
            return
        selection = list(self.account_repos_listbox.curselection())
        if not selection:
            return
        index = selection[0]
        if not 0 <= index < len(self.account_repos):
            return
        item = self.account_repos[index]
        identifier = item["identifier"]
        self.repo_var.set(identifier)
        self.append_status(
            f"Repository '{identifier}' selected from account list; loading files..."
        )
        self.load_repository_files()

    def _switch_account_from_dialog(self, name):
        return self._apply_account(name)

    def _apply_account(self, profile_name):
        if self.account_store is None:
            return False
        try:
            profile = self.account_store.get_profile(profile_name)
        except Exception:
            profile = None
        if not profile:
            messagebox.showerror("Account", f"Profile '{profile_name}' not found.")
            return False
        self.access_key = profile.get("access_key", "")
        self.secret_key = profile.get("secret_key", "")
        os.environ["S3_ACCESS_KEY"] = self.access_key
        os.environ["S3_SECRET_KEY"] = self.secret_key
        self.current_profile = profile_name
        try:
            self.account_store.set_active(profile_name)
        except Exception:
            pass
        self._refresh_profile_label()
        self.append_status(f"Switched to account '{profile_name}'.")
        self.refresh_account_repositories()
        return True

    # ---------------- Network (proxy profiles + retries) ----------------

    def _proxies(self):
        """Requests 'proxies=' argument from the active network profile.

        direct -> explicitly no proxy (overrides env vars)
        system -> None (requests follows HTTP_PROXY/HTTPS_PROXY env)
        manual -> {"http": url, "https": url} from the stored host/port/auth
        """
        if self.network_store is None:
            return None
        try:
            profile = self.network_store.get_active_profile()
        except Exception:
            profile = None
        mode = (profile or {}).get("mode", "system")
        if mode == "direct":
            return {"http": None, "https": None}
        if mode == "manual":
            url = ia_network.proxy_url_from(profile)
            if url:
                return {"http": url, "https": url}
        return None

    def _retry_attempts(self):
        """Total attempts per transfer file. None = unlimited (Retries = 0)."""
        try:
            retries = int(self.retry_var.get())
        except Exception:
            retries = 5
        if retries <= 0:
            return None  # unlimited
        return min(11, retries + 1)

    # ---------------- IA status indicator + offline action queue ----------------

    def _ia_check_now(self, event=None):
        """Run an archive.org reachability check in the background now."""
        if self._ia_check_running:
            return
        self._ia_check_running = True
        self._set_ia_indicator(checking=True)

        def worker():
            alive, detail = check_ia_alive(proxies=self._proxies())
            try:
                self.after(0, lambda: self._ia_check_done(alive, detail))
            except RuntimeError:
                pass  # app is shutting down (mainloop gone)

        threading.Thread(target=worker, daemon=True).start()

    def _ia_check_done(self, alive, detail):
        self._ia_check_running = False
        previous = self._ia_alive
        self._ia_alive = alive
        self._ia_last_checked = time.time()
        self._set_ia_indicator(alive=alive, detail=detail)
        if previous is not None and previous != alive:
            self.append_status(
                "archive.org is reachable again (IA: Online)."
                if alive
                else "archive.org became unreachable (IA: Offline) - new actions will be queued."
            )
        if alive and self._ia_action_queue:
            self._drain_ia_queue()
        self._schedule_ia_check()

    def _schedule_ia_check(self):
        """Schedule the next reachability check.

        Polls fast (20s) while offline or while actions sit queued, slow
        (5 min) once things are known-good.
        """
        if self._ia_check_scheduled:
            return
        if self._ia_action_queue or self._ia_alive is False:
            interval = 20_000
        else:
            interval = 300_000

        def fire():
            self._ia_check_scheduled = False
            self._ia_check_now()

        self._ia_check_scheduled = True
        self.after(interval, fire)

    def _expand_entries_folders(self):
        """Auto-expand (issue #12): reveal every folder path the current
        Local Files list contains, including each folder's own root name."""
        for entry in self.local_files:
            parts = [p for p in self._entry_remote_rel(entry).split("/") if p]
            for depth in range(1, len(parts)):
                self._local_expanded.add("/".join(parts[:depth]) + "/")

    def _set_ia_indicator(self, checking=False, alive=None, detail=""):
        if self.ia_status_label is None:
            return
        if checking:
            self.ia_status_label.configure(
                text="IA: checking\u2026", foreground=self.COLOR_MUTED
            )
            return
        if alive:
            self.ia_status_label.configure(text="IA: Online", foreground="#5fbf6f")
        else:
            self.ia_status_label.configure(text="IA: Offline", foreground="#e05555")

    def _submit_ia_action(self, kind, description, starter):
        """Run an IA action now, or queue it while archive.org is unreachable.

        Returns True when the action was started immediately; False when it
        was queued and will start automatically once IA is back online.
        """
        if self._ia_alive is False:
            self._ia_action_queue.append(
                {
                    "kind": kind,
                    "description": description,
                    "starter": starter,
                    "queued_at": time.time(),
                }
            )
            self._refresh_ia_queue_ui()
            self.append_status(
                f"archive.org is not reachable - queued {kind}: {description}. "
                "It will start automatically once IA is back online."
            )
            self._ia_check_now()
            return False
        if self._ia_alive is None:
            # Status unknown (e.g. acting before the first check finished):
            # queue and immediately probe, then drain if the probe succeeds.
            self._ia_action_queue.append(
                {
                    "kind": kind,
                    "description": description,
                    "starter": starter,
                    "queued_at": time.time(),
                }
            )
            self._refresh_ia_queue_ui()
            self._ia_check_now()
            return False
        return starter()

    def _drain_ia_queue(self):
        queued = self._ia_action_queue
        self._ia_action_queue = []
        self._refresh_ia_queue_ui()
        for item in queued:
            self.append_status(
                f"archive.org is back online - starting queued {item['kind']}: "
                f"{item['description']}"
            )
            try:
                item["starter"]()
            except Exception as exc:
                self.append_status(
                    f"Queued {item['kind']} failed to start: {exc}"
                )

    def _remove_queued_ia_actions(self):
        if self._ia_queue_listbox is None:
            return
        for index in reversed(list(self._ia_queue_listbox.curselection())):
            if 0 <= index < len(self._ia_action_queue):
                del self._ia_action_queue[index]
        self._refresh_ia_queue_ui()

    def _refresh_ia_queue_ui(self):
        if self._ia_queue_frame is None or self._ia_queue_listbox is None:
            return
        count = len(self._ia_action_queue)
        self._ia_queue_listbox.delete(0, "end")
        for item in self._ia_action_queue:
            self._ia_queue_listbox.insert("end", f"[{item['kind']}] {item['description']}")
        if count:
            self._ia_queue_frame.pack(
                fill="x", padx=(0, 0), pady=(8, 0), after=self.download_button.master
            )
            self._ia_queue_frame.configure(
                text=f"Queued - waiting for archive.org ({count})"
            )
        else:
            self._ia_queue_frame.pack_forget()

    def _open_network_dialog(self):
        NetworkDialog(self)

    def _open_create_repository_dialog(self):
        CreateRepositoryDialog(self)

    def _start_upload(self, identifier, files_to_upload, target_directory, queue_derive=False,
                      skip_existing=True, log_uploads=False, confirm_overwrite=True):
        """Upload ``files_to_upload`` [(local, path relative to target)].

        Skip existing (issue #18) skips a file when either
          - the upload log records it as uploaded to this item + path and the
            local file is unchanged since (archive.org lists a new file only
            after its task finishes - often minutes, sometimes days), or
          - archive.org already lists an identical file (path + size + MD5).
        Files that would REPLACE a different file already on the item are
        listed first and the user picks Replace / Skip / Cancel (issue #16).
        Every outcome is written to the log the moment it happens.
        """
        self.append_status(
            f"Starting upload of {len(files_to_upload)} file(s) to '{identifier}' "
            f"directory '{target_directory or '(root)'}'."
        )
        run_state = {"log": bool(log_uploads)}
        if log_uploads and self.upload_log is not None:
            self.append_status(f"Upload log: {self.upload_log.path} (written after every file).")

        def worker():
            reporter = _ProgressReporter(self, len(files_to_upload), "upload")
            reporter.idle("Checking what is already on the item...")
            try:
                remote_info = fetch_item_file_info(identifier, proxies=self._proxies()) or {}
            except Exception:
                remote_info = {}  # unknown: nothing is skipped or flagged
            ledger = {}
            if skip_existing and self.upload_log is not None:
                ledger = self.upload_log.load_index()

            plan = []
            skipped_identical = 0
            skipped_logged = 0
            overwrites = []
            for file_path, remote_rel in files_to_upload:
                if self.cancel_event.is_set():
                    break
                full_remote_path = f"{target_directory}/{remote_rel}" if target_directory else remote_rel
                if skip_existing:
                    entry = ledger.get((identifier, ia_upload_log.normalize_remote_path(full_remote_path)))
                    if entry is not None:
                        matched, _reason = ia_upload_log.logged_upload_matches(entry, file_path)
                        if matched:
                            skipped_logged += 1
                            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(entry["timestamp"])) if entry.get("timestamp") else "earlier"
                            self.append_status(
                                f"Skipped (upload log: uploaded {when}; archive.org may still be "
                                f"processing it): {full_remote_path}"
                            )
                            continue
                    if is_duplicate_upload(file_path, remote_info.get(full_remote_path)):
                        skipped_identical += 1
                        self.append_status(f"Skipped (already on item, identical): {full_remote_path}")
                        continue
                if full_remote_path in remote_info:
                    overwrites.append(full_remote_path)
                plan.append((file_path, remote_rel, full_remote_path))

            skipped_replace = 0
            if overwrites and confirm_overwrite and not self.cancel_event.is_set():
                choice = self._ask_overwrite_from_worker(identifier, overwrites)
                if choice == "cancel":
                    self.append_status(
                        f"Upload cancelled before sending anything ({len(overwrites)} file(s) would "
                        "have replaced files already on the item)."
                    )
                    self._set_transfer_running(False)
                    reporter.idle("Idle")
                    return
                if choice == "skip":
                    overwrite_set = set(overwrites)
                    plan = [item for item in plan if item[2] not in overwrite_set]
                    skipped_replace = len(overwrites)
                    self.append_status(f"Not replacing {skipped_replace} existing file(s) (you chose Skip).")
                else:
                    self.append_status(f"Replacing {len(overwrites)} existing file(s) on '{identifier}'.")

            # headers resolved AFTER the prompt: it can change keep-backups
            extra_headers = {} if queue_derive else {"x-archive-queue-derive": "0"}
            extra_headers.update(self._keep_old_headers())

            reporter = _ProgressReporter(self, len(plan), "upload")
            success_count = 0
            for index, (file_path, remote_rel, full_remote_path) in enumerate(plan, start=1):
                if self.cancel_event.is_set():
                    self.append_status("Upload cancelled by user.")
                    break
                result = {}
                ok, detail = self.upload_single_file(
                    identifier, file_path, remote_rel, target_directory, reporter, index,
                    extra_headers=extra_headers, result=result,
                )
                self.append_status(detail)
                reporter.finish_file()
                if ok:
                    success_count += 1
                    self._note_recent_change(identifier, added={full_remote_path: result.get("md5", "")})
                    self._log_transfer(
                        run_state, identifier, full_remote_path, ia_upload_log.STATUS_UPLOADED,
                        size=result.get("size"), md5=result.get("md5"), local_path=file_path,
                    )
                else:
                    status = (ia_upload_log.STATUS_CANCELLED if self.cancel_event.is_set()
                              else ia_upload_log.STATUS_FAILED)
                    self._log_transfer(run_state, identifier, full_remote_path, status, local_path=file_path)
            cancelled = self.cancel_event.is_set()
            self._set_transfer_running(False)
            if not cancelled:
                skipped_total = skipped_identical + skipped_logged
                summary = f"Upload complete: {success_count}/{len(files_to_upload)} uploaded"
                if skipped_total:
                    summary += f", {skipped_total} skipped (already on item"
                    if skipped_logged:
                        summary += f"; {skipped_logged} known from the upload log"
                    summary += ")"
                if skipped_replace:
                    summary += f", {skipped_replace} not replaced"
                self.append_status(summary + ".")
                if success_count:
                    self.append_status(
                        "archive.org lists new files once its tasks finish - they show as "
                        "'processing' in Repository Files until then."
                    )
            reporter.idle("Cancelled" if cancelled else "Idle")
            if success_count and identifier == self.current_identifier:
                self.after(0, self._refresh_remote_view)
                self._refresh_task_summary(identifier)

        self.cancel_event.clear()
        self._set_transfer_running(True)
        threading.Thread(target=worker, daemon=True).start()

    def _ask_overwrite_from_worker(self, identifier, paths):
        """Ask (on the Tk thread) whether to replace existing files; blocks the
        calling worker until answered. Returns 'replace', 'skip' or 'cancel'."""
        answer = {"choice": "cancel"}
        done = threading.Event()

        def ask():
            try:
                answer["choice"] = OverwriteDialog(self, identifier, paths).show()
            except Exception as exc:  # never leave the worker hanging
                self.append_status(f"Overwrite prompt failed ({exc}); upload cancelled.")
                answer["choice"] = "cancel"
            finally:
                done.set()

        self.after(0, ask)
        done.wait()
        return answer["choice"]

    def _start_download(self, identifier, selected_files, destination_dir):
        self.append_status(f"Starting download of {len(selected_files)} file(s) to '{destination_dir}'.")

        def worker():
            reporter = _ProgressReporter(self, len(selected_files), "download")
            success_count = 0
            for index, file_name in enumerate(selected_files, start=1):
                if self.cancel_event.is_set():
                    self.append_status("Download cancelled by user.")
                    break
                ok, detail = self.download_single_file(identifier, file_name, destination_dir, reporter, index)
                self.append_status(detail)
                reporter.finish_file()
                if ok:
                    success_count += 1
            cancelled = self.cancel_event.is_set()
            self._set_transfer_running(False)
            if not cancelled:
                self.append_status(f"Download complete: {success_count}/{len(selected_files)} succeeded.")
            reporter.idle("Cancelled" if cancelled else "Idle")

        self.cancel_event.clear()
        self._set_transfer_running(True)
        threading.Thread(target=worker, daemon=True).start()

    def _start_create_repository(self, identifier, metadata, files_to_upload, queue_derive=True, skip_existing=True, log_uploads=False):
        """Create a new item: upload the files (auto-makes the bucket), then
        POST the item metadata - the same flow as the CLI's create option.

        queue_derive=False sends x-archive-queue-derive: 0 on every upload so
        archive.org does not generate derivative files for the item.
        """
        self.repo_var.set(identifier)
        self.current_identifier = identifier
        self.append_status(
            f"Creating repository '{identifier}' with {len(files_to_upload)} file(s)"
            + ("" if queue_derive else " (derivative generation disabled)")
            + "..."
        )
        extra_headers = {} if queue_derive else {"x-archive-queue-derive": "0"}
        extra_headers.update(self._keep_old_headers())
        # mediatype + collection can only be set on the item's FIRST upload
        # (live-verified: a later mediatype patch answers 400 "Not authorized
        # to update mediatype" and fails the whole all-or-nothing patch).
        creation_headers, patch_metadata = ia_s3.split_creation_metadata(metadata)
        run_state = {"log": bool(log_uploads)}

        def worker():
            # Re-verify availability at run time: for a queued creation the
            # check made in the dialog may be minutes old (or was skipped
            # because archive.org was unreachable).
            if identifier_exists(identifier):
                self._set_transfer_running(False)
                self.append_status(
                    f"Repository creation aborted: '{identifier}' already exists on archive.org."
                )
                return
            remote_info = {}
            if skip_existing:
                # Resumes a partially-failed creation: identical files already
                # on the half-built item are skipped, the rest upload.
                remote_info = fetch_item_file_info(identifier, proxies=self._proxies()) or {}
            skipped_count = 0
            reporter = _ProgressReporter(self, len(files_to_upload), "create")
            success_count = 0
            created = False
            for index, (file_path, remote_rel) in enumerate(files_to_upload, start=1):
                if self.cancel_event.is_set():
                    self.append_status("Repository creation cancelled by user.")
                    break
                if skip_existing and is_duplicate_upload(file_path, remote_info.get(remote_rel)):
                    skipped_count += 1
                    self.append_status(f"Skipped (already on item, identical): {remote_rel}")
                    success_count += 1  # counts toward the item being complete
                    created = True
                    continue
                headers = dict(extra_headers)
                if not created:
                    headers.update(creation_headers)
                result = {}
                ok, detail = self.upload_single_file(
                    identifier, file_path, remote_rel, "", reporter, index,
                    extra_headers=headers, result=result,
                )
                self.append_status(detail)
                reporter.finish_file()
                if ok:
                    created = True
                    success_count += 1
                    self._note_recent_change(identifier, added={remote_rel: result.get("md5", "")})
                    self._log_transfer(
                        run_state, identifier, remote_rel, ia_upload_log.STATUS_UPLOADED,
                        size=result.get("size"), md5=result.get("md5"), local_path=file_path,
                    )
                else:
                    status = (ia_upload_log.STATUS_CANCELLED if self.cancel_event.is_set()
                              else ia_upload_log.STATUS_FAILED)
                    self._log_transfer(run_state, identifier, remote_rel, status, local_path=file_path)
            cancelled = self.cancel_event.is_set()
            total = len(files_to_upload)
            if not created:
                # nothing reached archive.org: there is no item to describe
                self._set_transfer_running(False)
                if not cancelled:
                    self.append_status(
                        f"Repository creation failed: 0/{total} files uploaded, so '{identifier}' "
                        "was not created. Fix the errors above and try again."
                    )
                reporter.idle("Cancelled" if cancelled else "Idle")
                return
            # The item exists and already carries the metadata sent with its
            # first upload. What did not fit in headers is patched now - also
            # when some files failed (issue #9: an incomplete creation used to
            # skip the metadata entirely and leave the item blank).
            metadata_note = "metadata set with the first upload"
            if patch_metadata and not cancelled:
                self.append_status(
                    "Submitting remaining metadata (" + ", ".join(sorted(patch_metadata)) + ")..."
                )
                ok, detail = False, ""
                for attempt in range(1, 7):
                    ok, detail = ia_metadata.write_item_metadata(
                        identifier, patch_metadata, self.access_key, self.secret_key,
                        proxies=self._proxies(),
                    )
                    if ok or self.cancel_event.is_set() or attempt == 6:
                        break
                    # a brand-new item can take a minute to exist for the metadata API
                    self.append_status(f"Metadata not accepted yet ({detail}) - retrying in 30s ({attempt}/5)")
                    deadline = time.time() + 30
                    while time.time() < deadline and not self.cancel_event.is_set():
                        time.sleep(0.2)
                if ok:
                    metadata_note = "metadata saved"
                else:
                    metadata_note = "some metadata NOT saved"
                    self.append_status(
                        f"These metadata fields were not saved for '{identifier}': "
                        + ", ".join(sorted(patch_metadata)) + f" ({detail}). "
                        "Add them later with Edit Repository -> Edit Metadata."
                    )
            if cancelled:
                self.append_status(
                    f"Repository '{identifier}' exists with {success_count}/{total} file(s) "
                    f"({metadata_note}); creation was cancelled."
                )
            elif success_count < total:
                self.append_status(
                    f"Repository '{identifier}' created, but only {success_count}/{total} files "
                    f"uploaded ({metadata_note}). Send the rest with Upload: Skip existing "
                    "leaves out the files that already made it."
                )
            else:
                self.append_status(
                    f"Repository '{identifier}' created with {success_count} file(s) ({metadata_note})."
                )
            self._set_transfer_running(False)
            self.after(0, self.load_repository_files)
            reporter.idle("Cancelled" if cancelled else "Idle")

        self.cancel_event.clear()
        self._set_transfer_running(True)
        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Repository Files viewer: listing + "processing" overlay + Edit mode
    # ------------------------------------------------------------------

    def _set_remote_files(self, files, info=None, keep_expanded=False):
        self.remote_files = list(files)
        self.remote_file_info = dict(info or {})
        if not keep_expanded:
            self._remote_expanded.clear()  # fresh listing: folders start collapsed
        self._reconcile_recent_changes()
        plan = self.edit_plan
        if plan is not None:
            if plan.identifier == self.current_identifier:
                dropped = plan.rebase(
                    self._base_view_files(), self._file_sources(), self._processing_paths()
                )
                for item in dropped:
                    self.append_status(f"Pending change dropped: {item}")
            else:
                self._leave_edit_mode()
        self._refresh_remote_view()
        self._schedule_processing_poll()

    # --- recent changes archive.org has accepted but not yet listed -------

    def _note_recent_change(self, identifier, added=None, removed=None):
        """Remember accepted changes until archive.org's listing shows them
        (called from worker threads)."""
        with self._recent_lock:
            entry = self._recent_changes.setdefault(identifier, {"added": {}, "removed": set()})
            for path, md5 in (added or {}).items():
                entry["added"][path] = md5 or ""
                entry["removed"].discard(path)
            for path in removed or ():
                entry["removed"].add(path)
                entry["added"].pop(path, None)

    def _reconcile_recent_changes(self):
        """Drop overlay entries the current listing now reflects."""
        identifier = self.current_identifier
        with self._recent_lock:
            entry = self._recent_changes.get(identifier)
            if not entry:
                return
            listed = set(self.remote_files)
            for path, md5 in list(entry["added"].items()):
                info = self.remote_file_info.get(path)
                if info is not None and (not md5 or not info.get("md5") or info.get("md5") == md5):
                    del entry["added"][path]
            for path in list(entry["removed"]):
                if path not in listed:
                    entry["removed"].discard(path)
            if not entry["added"] and not entry["removed"]:
                del self._recent_changes[identifier]

    def _recent_for_current(self):
        with self._recent_lock:
            entry = self._recent_changes.get(self.current_identifier) or {}
            return dict(entry.get("added") or {}), set(entry.get("removed") or ())

    def _base_view_files(self):
        """What the item holds as far as IA Interact knows: archive.org's
        listing plus accepted-but-unprocessed adds, minus pending removals."""
        added, removed = self._recent_for_current()
        files = [path for path in self.remote_files if path not in removed]
        listed = set(files)
        files.extend(path for path in added if path not in listed)
        return files

    def _processing_paths(self):
        added, _removed = self._recent_for_current()
        return set(added)

    def _file_sources(self):
        return {path: (info or {}).get("source") or "" for path, info in self.remote_file_info.items()}

    def _schedule_processing_poll(self):
        """While accepted changes are still unlisted, re-check every 30 s."""
        if getattr(self, "_processing_poll_pending", False):
            return
        added, removed = self._recent_for_current()
        if not added and not removed:
            return
        self._processing_poll_pending = True

        def poll():
            self._processing_poll_pending = False
            if self._edit_apply_running or not self.current_identifier:
                self._schedule_processing_poll()
                return
            added_now, removed_now = self._recent_for_current()
            if added_now or removed_now:
                self.load_repository_files(quiet=True)

        self.after(30000, poll)

    def _refresh_task_summary(self, identifier):
        """Show archive.org's task counts for the item (needs the keys)."""
        if not identifier or ia_metadata is None or not self.access_key:
            return
        access_key, secret_key, proxies = self.access_key, self.secret_key, self._proxies()

        def worker():
            summary = ia_metadata.read_task_summary(identifier, access_key, secret_key, proxies=proxies)
            limit = ia_s3.check_limit(access_key, identifier, proxies=proxies)
            try:
                self.after(0, lambda: self._show_task_summary(identifier, summary, limit))
            except (RuntimeError, tk.TclError):
                pass  # window closed while the request was in flight

        threading.Thread(target=worker, daemon=True).start()

    def _show_task_summary(self, identifier, summary, limit=None):
        if identifier != self.current_identifier or self.remote_tasks_label is None:
            return
        parts = []
        if summary:
            queued = int(summary.get("queued") or 0)
            running = int(summary.get("running") or 0)
            errors = int(summary.get("error") or 0)
            if queued or running:
                parts.append(f"archive.org: {queued} task(s) queued, {running} running for this item "
                             "- new/changed files appear when they finish")
            if errors:
                parts.append(f"{errors} archive.org task(s) in error for this item (click to open its history)")
        rationing = ia_s3.describe_limit(limit)
        if rationing:
            parts.append(rationing + " - S3 requests are retried with longer waits")
        self._task_summary_text = "  |  ".join(parts)
        self.remote_tasks_label.configure(text=self._task_summary_text)

    def _open_item_history(self, event=None):
        if self.current_identifier:
            webbrowser.open(f"https://archive.org/history/{self.current_identifier}")

    # --- rendering ---------------------------------------------------------

    def _edit_active(self):
        return bool(self.edit_mode_var.get()) and self.edit_plan is not None

    def _refresh_remote_view(self):
        if self._edit_active():
            self.remote_view_paths = self.edit_plan.view_paths()
        else:
            self.remote_view_paths = self._base_view_files()
        self.remote_tree_rows = build_file_tree_rows(self.remote_view_paths)
        self._render_remote_rows()

    def _row_annotation(self, path):
        """(kind, text) for a view path (Edit-mode plan or processing overlay)."""
        if self._edit_active():
            return self.edit_plan.annotation(path)
        if path in self._processing_paths():
            return ("processing", "processing on archive.org")
        return (None, "")

    def _render_remote_rows(self):
        """Draw the repository file list.

        Folder view: a collapsible tree (folders first, contents indented,
        click [+]/[-] or double-click a folder to collapse/expand). Flat
        view: a plain sorted list. Rows with pending Edit-mode changes or
        still being processed by archive.org are tagged and coloured.
        """
        listbox = self.remote_listbox
        listbox.delete(0, "end")
        edit = self._edit_active()
        folder_counts = self.edit_plan.pending_prefix_counts() if edit else {}
        colors = self.EDIT_COLORS

        if not self.remote_tree_mode_var.get():
            self.remote_visible_rows = []
            for index, path in enumerate(self.remote_view_paths):
                if path.endswith("/"):
                    row = {"type": "folder", "label": path, "depth": 0, "path": path,
                           "file_indices": [], "children": []}
                    label = f"{path}  (new, empty)"
                    kind = "new"
                else:
                    row = {"type": "file", "label": path, "depth": 0, "path": path,
                           "file_index": index, "file_indices": [index]}
                    kind, note = self._row_annotation(path)
                    label = f"{path}    [{note}]" if note else path
                self.remote_visible_rows.append(row)
                listbox.insert("end", label)
                if kind in colors:
                    listbox.itemconfig("end", foreground=colors[kind])
            return

        def apply_collapsed(rows):
            for row in rows:
                if row["type"] == "folder":
                    # folders start collapsed; only user-expanded ones open
                    row["collapsed"] = row["path"] not in self._remote_expanded
                    apply_collapsed(row["children"])

        apply_collapsed(self.remote_tree_rows)
        visible = []

        def collect(rows):
            for row in rows:
                visible.append(row)
                if row["type"] == "folder" and not row.get("collapsed"):
                    collect(row["children"])

        collect(self.remote_tree_rows)
        self.remote_visible_rows = visible
        for row in visible:
            indent = "    " * row["depth"]
            kind = None
            if row["type"] == "folder":
                count = len(row["file_indices"])
                plural = "s" if count != 1 else ""
                marker = "[-]" if not row.get("collapsed") else "[+]"
                label = f"{indent}{marker} {row['label']}  ({count} file{plural})"
                if not count and edit:
                    label += "  [new, empty]"
                    kind = "new"
                pending = folder_counts.get(row["path"], 0)
                if pending:
                    label += f"  [{pending} pending]"
                    kind = kind or "move"
            else:
                kind, note = self._row_annotation(row["path"])
                label = f"{indent}{row['label']}"
                if note:
                    label += f"    [{note}]"
            listbox.insert("end", label)
            if kind in colors:
                listbox.itemconfig("end", foreground=colors[kind])

    def _on_remote_select(self, event=None):
        """Selecting a folder row also selects every file it contains."""
        if self._remote_select_lock:
            return
        selection = list(self.remote_listbox.curselection())
        if not selection:
            return
        folder_file_sets = []
        for index in selection:
            if 0 <= index < len(self.remote_visible_rows):
                row = self.remote_visible_rows[index]
                if row["type"] == "folder":
                    folder_file_sets.append(set(row["file_indices"]))
        if not folder_file_sets:
            return
        extra = []
        for visible_index, visible_row in enumerate(self.remote_visible_rows):
            if visible_row["type"] == "file":
                for file_set in folder_file_sets:
                    if visible_row["file_index"] in file_set:
                        extra.append(visible_index)
                        break
            elif visible_row["file_indices"]:
                # nested folder rows inside a selected folder are selected too
                nested_set = set(visible_row["file_indices"])
                for file_set in folder_file_sets:
                    if nested_set <= file_set:
                        extra.append(visible_index)
                        break
        if not extra:
            return
        self._remote_select_lock = True
        try:
            for visible_index in extra:
                self.remote_listbox.selection_set(visible_index)
        finally:
            self._remote_select_lock = False

    def _toggle_remote_folder(self, event=None):
        """Double-click a folder row to collapse/expand it."""
        selection = list(self.remote_listbox.curselection())
        if not selection:
            return
        index = selection[0]
        if not 0 <= index < len(self.remote_visible_rows):
            return
        row = self.remote_visible_rows[index]
        if row["type"] != "folder":
            return
        path = row["path"]
        if path in self._remote_expanded:
            self._remote_expanded.discard(path)
        else:
            self._remote_expanded.add(path)
        self._render_remote_rows()

    def _remote_row_at_y(self, y):
        """Row index under a click y-position (None if the list is empty)."""
        if not self.remote_visible_rows:
            return None
        index = self.remote_listbox.nearest(y)
        if 0 <= index < len(self.remote_visible_rows):
            bbox = self.remote_listbox.bbox(index)
            if bbox and y > bbox[1] + bbox[3]:
                return None  # click below the last row: the empty area
            return index
        return None

    def _show_remote_context_menu(self, event):
        """Right-click menu: downloads + upload target (always), staged edits
        (Edit mode only - browse mode is read-only)."""
        index = self._remote_row_at_y(event.y)
        if index is not None and index not in self.remote_listbox.curselection():
            self.remote_listbox.selection_clear(0, "end")
            self.remote_listbox.selection_set(index)
            self._on_remote_select()
        menu = self._build_remote_context_menu(index)
        if menu is None:
            return
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _build_remote_context_menu(self, clicked_index=None):
        edit = self._edit_active()
        if not self.remote_view_paths and not edit:
            return None
        menu = self._make_dark_menu()
        row = None
        if clicked_index is not None and 0 <= clicked_index < len(self.remote_visible_rows):
            row = self.remote_visible_rows[clicked_index]
        selected = self._selected_remote_files()
        primary_paths = set()
        if row is not None:
            if row["type"] == "folder":
                primary_paths = {self.remote_view_paths[i] for i in row["file_indices"]}
                if row["file_indices"]:
                    menu.add_command(label="Download This Folder",
                                     command=lambda: self._download_remote_row(clicked_index))
            else:
                primary_paths = {row["path"]}
                menu.add_command(label="Download This File",
                                 command=lambda: self._download_remote_row(clicked_index))
        if selected and any(path not in primary_paths for path in selected):
            count = len(selected)
            menu.add_command(
                label=f"Download Selected ({count} file{'s' if count != 1 else ''})",
                command=self.download_selected_repository_files,
            )

        if row is not None:
            folder = row["path"] if row["type"] == "folder" else ia_edit_plan.parent_dir(row["path"])
            if menu.index("end") is not None:
                menu.add_separator()
            shown = folder.rstrip("/") or "(item root)"
            menu.add_command(
                label=f"Upload Into This Folder  (Upload to: {shown})",
                command=lambda: self._set_upload_target(folder),
            )
            menu.add_command(label="Copy Repository Path",
                             command=lambda: self._copy_to_clipboard(row["path"]))

        if not edit:
            if menu.index("end") is not None:
                menu.add_separator()
            menu.add_command(label="Edit Mode (rename, move, replace, delete)...",
                             command=self._enter_edit_mode)
            return menu

        if menu.index("end") is not None:
            menu.add_separator()
        plan = self.edit_plan
        if row is not None and row["type"] == "folder":
            folder = row["path"]
            count = len(row["file_indices"])
            menu.add_command(label="Rename Folder...", command=lambda: self._edit_rename_row(clicked_index))
            menu.add_command(label="Move Folder To...", command=lambda: self._edit_move_items([folder]))
            menu.add_command(label="Upload Files Into This Folder...",
                             command=lambda: self._edit_upload_files_into(folder))
            menu.add_command(label="Upload a Folder Into This Folder...",
                             command=lambda: self._edit_upload_folder_into(folder))
            menu.add_command(label="New Subfolder...", command=lambda: self._edit_new_folder(folder))
            menu.add_command(label=f"Delete Folder ({count} file{'s' if count != 1 else ''})",
                             command=lambda: self._edit_delete_items([folder]))
        elif row is not None:
            path = row["path"]
            if plan.is_deleted_view_path(path):
                menu.add_command(label="Undo Delete", command=lambda: self._edit_undo_key(("delete", path)))
            else:
                menu.add_command(label="Rename...   (F2)", command=lambda: self._edit_rename_row(clicked_index))
                menu.add_command(label="Move To...", command=lambda: self._edit_move_items([path]))
                menu.add_command(label="Replace With Local File...",
                                 command=lambda: self._edit_replace_path(path))
                menu.add_command(label="Delete   (Del)", command=lambda: self._edit_delete_items([path]))
        items = self._selected_remote_items()
        if len(items) > 1 or (items and row is None):
            count = len(self._selected_remote_files())
            menu.add_separator()
            menu.add_command(label="Move Selected To...", command=lambda: self._edit_move_items(items))
            menu.add_command(label=f"Delete Selected ({count} file{'s' if count != 1 else ''})",
                             command=lambda: self._edit_delete_items(items))
        menu.add_separator()
        menu.add_command(label="New Folder at Item Root...", command=lambda: self._edit_new_folder(""))
        menu.add_command(label="Upload Files to Item Root...", command=lambda: self._edit_upload_files_into(""))
        menu.add_command(label="Edit Metadata...", command=self._open_metadata_editor)
        return menu

    def _set_upload_target(self, folder):
        self.target_directory_var.set(ia_edit_plan.norm_path(folder))
        self.append_status(
            f"Upload to set to '{ia_edit_plan.norm_path(folder) or '(item root)'}' - "
            "Upload sends the Local Files list there."
        )

    def _copy_to_clipboard(self, text):
        self.clipboard_clear()
        self.clipboard_append(text)
        self.append_status(f"Copied: {text}")

    def _download_remote_row(self, index):
        """Right-click action: download exactly the file/folder at this row."""
        self.remote_listbox.selection_clear(0, "end")
        self.remote_listbox.selection_set(index)
        self._on_remote_select()
        self.download_selected_repository_files()

    def _selected_remote_files(self):
        """Flat list of the VIEW paths of every selected file.

        Folder rows contribute every file they contain - including files
        hidden inside a collapsed folder.
        """
        selected = []
        seen = set()
        for index in self.remote_listbox.curselection():
            if not 0 <= index < len(self.remote_visible_rows):
                continue
            row = self.remote_visible_rows[index]
            indices = [row["file_index"]] if row["type"] == "file" else row["file_indices"]
            for file_index in indices:
                if file_index not in seen and 0 <= file_index < len(self.remote_view_paths):
                    seen.add(file_index)
                    selected.append(self.remote_view_paths[file_index])
        return selected

    def _selected_remote_items(self):
        """Top-level selected entries: folders as 'a/b/', files as paths;
        anything inside a selected folder is covered by that folder."""
        items = []
        for index in self.remote_listbox.curselection():
            if 0 <= index < len(self.remote_visible_rows):
                row = self.remote_visible_rows[index]
                items.append(row["path"])
        folders = [item for item in items if item.endswith("/")]
        return [
            item for item in items
            if not any(item != folder and item.startswith(folder) for folder in folders)
        ]

    def _downloadable_paths(self, view_paths):
        """Map view paths to paths archive.org can serve now. Returns
        (paths, skipped) - staged uploads and unprocessed files are skipped."""
        processing = self._processing_paths()
        paths, skipped = [], 0
        for path in view_paths:
            if self._edit_active():
                plan = self.edit_plan
                source = path if plan.is_deleted_view_path(path) else plan.origin_of(path)
            else:
                source = path
            if not source or source in processing or source not in self.remote_file_info:
                skipped += 1
                continue
            paths.append(source)
        return paths, skipped

    # ------------------------------------------------------------------
    # Edit mode
    # ------------------------------------------------------------------

    def _build_edit_panel(self, parent):
        """Pending-changes panel under the repository tree (Edit mode only)."""
        panel = ttk.Frame(parent, style="Card.TFrame")
        self.edit_panel = panel
        panel.columnconfigure(0, weight=1)
        self.edit_header_label = ttk.Label(panel, text="Pending changes (0)", style="Card.TLabel")
        self.edit_header_label.grid(row=0, column=0, columnspan=2, sticky="w", pady=(8, 4))
        self.edit_changes_listbox = tk.Listbox(
            panel, selectmode=tk.EXTENDED, exportselection=False, activestyle="none", height=5,
        )
        self._apply_dark_text_widget_theme(self.edit_changes_listbox)
        self.edit_changes_listbox.grid(row=1, column=0, sticky="nsew")
        changes_scroll = ttk.Scrollbar(panel, orient="vertical", command=self.edit_changes_listbox.yview)
        self.edit_changes_listbox.configure(yscrollcommand=changes_scroll.set)
        changes_scroll.grid(row=1, column=1, sticky="ns")
        self.edit_changes_listbox.bind("<Delete>", lambda event: self._edit_undo_selected())

        buttons = ttk.Frame(panel, style="Card.TFrame")
        buttons.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        # visible buttons for the common edits (issue #21: delete must not
        # depend on discovering the right-click menu); they act on the rows
        # selected in the tree above, folders included
        ttk.Button(buttons, text="Delete Selected", command=self._edit_delete_selected).pack(side="left")
        ttk.Button(buttons, text="Rename...", command=self._edit_rename_selected).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Move...", command=self._edit_move_selected).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Edit Metadata...", command=self._open_metadata_editor).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="New Folder...", command=lambda: self._edit_new_folder("")).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Undo Selected", command=self._edit_undo_selected).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Discard All", command=self._edit_discard_all).pack(side="left", padx=(6, 0))
        self.edit_apply_button = ttk.Button(
            buttons, text="Apply Changes", command=self._edit_apply, style="Accent.TButton", state="disabled",
        )
        self.edit_apply_button.pack(side="right")
        ttk.Label(
            panel,
            text="Right-click files or folders to rename, move, replace or delete (F2 / Del work too). "
                 "Nothing is sent to archive.org until Apply.",
            style="MutedCard.TLabel", wraplength=int(520 * self._ui_scale), justify="left",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))

        self.remote_tasks_label = ttk.Label(
            parent, text="", style="MutedCard.TLabel", cursor="hand2",
            wraplength=int(560 * self._ui_scale), justify="left",
        )
        self.remote_tasks_label.grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.remote_tasks_label.bind("<Button-1>", self._open_item_history)

    def _enter_edit_mode(self):
        """Top-bar 'Edit Repository' / menu entry: (load and) edit the item."""
        identifier = self.extract_repo_identifier(self.repo_var.get().strip())
        if not identifier and not self.current_identifier:
            messagebox.showerror("Edit Repository", "Enter a repository identifier or link first.", parent=self)
            return
        if identifier and identifier != self.current_identifier:
            self.load_repository_files(enter_edit=True)
            return
        self.edit_mode_var.set(True)
        self._on_edit_mode_toggled()

    def _on_edit_mode_toggled(self):
        if self.edit_mode_var.get():
            if not self.current_identifier:
                self.edit_mode_var.set(False)
                messagebox.showinfo(
                    "Edit mode", "Load a repository first (Repository field -> Load Files).", parent=self,
                )
                return
            if not self.access_key or not self.secret_key:
                self.edit_mode_var.set(False)
                messagebox.showerror("Edit mode", "Editing needs your S3 keys - log in first.", parent=self)
                return
            if self.edit_plan is None or self.edit_plan.identifier != self.current_identifier:
                self.edit_plan = ia_edit_plan.EditPlan(
                    self.current_identifier, self._base_view_files(),
                    self._file_sources(), self._processing_paths(),
                )
            self.edit_panel.grid(row=3, column=0, columnspan=2, sticky="ew")
            self.remote_frame.configure(text=self.REMOTE_TITLE_EDIT)
            self.append_status(
                f"Edit mode on for '{self.current_identifier}': changes are staged and only sent when you Apply."
            )
            self._refresh_task_summary(self.current_identifier)
        else:
            plan = self.edit_plan
            if plan is not None and plan.has_changes():
                if not messagebox.askyesno(
                    "Leave Edit mode",
                    f"Discard {len(plan.changes())} pending change(s) for '{plan.identifier}'?",
                    parent=self,
                ):
                    self.edit_mode_var.set(True)
                    return
            self._leave_edit_mode()
            return
        self._refresh_remote_view()
        self._refresh_edit_panel()

    def _leave_edit_mode(self):
        self.edit_plan = None
        self.edit_mode_var.set(False)
        if self.edit_panel is not None:
            self.edit_panel.grid_remove()
        if self.remote_frame is not None:
            self.remote_frame.configure(text=self.REMOTE_TITLE_BROWSE)
        self._refresh_remote_view()

    def _refresh_edit_panel(self):
        if self.edit_changes_listbox is None:
            return
        plan = self.edit_plan
        changes = plan.changes() if plan is not None else []
        self._edit_change_keys = [change["key"] for change in changes]
        self.edit_changes_listbox.delete(0, "end")
        for change in changes:
            self.edit_changes_listbox.insert("end", change["label"])
            color = self.EDIT_COLORS.get(
                {"upload": "new", "mkdir": "new", "metadata": "replace"}.get(change["kind"], change["kind"])
            )
            if color:
                self.edit_changes_listbox.itemconfig("end", foreground=color)
        actionable = plan.actionable_count() if plan is not None else 0
        self.edit_header_label.configure(
            text=f"Pending changes ({len(changes)})" + ("  - applying..." if self._edit_apply_running else "")
        )
        self.edit_apply_button.configure(
            text=f"Apply {actionable} Change{'s' if actionable != 1 else ''}",
            state="normal" if actionable and not self._edit_apply_running else "disabled",
        )

    def _edit_ready(self):
        if not self._edit_active():
            return None
        if self._edit_apply_running:
            messagebox.showinfo("Edit mode", "Changes are being applied - wait for that to finish.", parent=self)
            return None
        return self.edit_plan

    def _edit_run(self, action, *args):
        """Run a plan action; show EditError to the user; refresh on success.
        Returns (ok, result)."""
        try:
            result = action(*args)
        except EditError as exc:
            messagebox.showwarning("Edit", str(exc), parent=self)
            return False, None
        self._refresh_remote_view()
        self._refresh_edit_panel()
        return True, result

    def _edit_rename_row(self, index):
        plan = self._edit_ready()
        if plan is None or index is None or not 0 <= index < len(self.remote_visible_rows):
            return
        row = self.remote_visible_rows[index]
        if row["type"] == "folder":
            old = row["path"]
            name = simpledialog.askstring(
                "Rename Folder", f"New name for folder '{old}':",
                initialvalue=ia_edit_plan.base_name(old), parent=self,
            )
            if name is None:
                return
            ok, _moved = self._edit_run(plan.rename_folder, old, name)
            if ok:
                new = ia_edit_plan.parent_dir(old) + name.strip() + "/"
                for path in list(self._remote_expanded):
                    if path.startswith(old):
                        self._remote_expanded.add(new + path[len(old):])
                self._render_remote_rows()
        else:
            path = row["path"]
            name = simpledialog.askstring(
                "Rename", f"New name for '{path}':",
                initialvalue=ia_edit_plan.base_name(path), parent=self,
            )
            if name is not None:
                self._edit_run(plan.rename_file, path, name)

    def _edit_rename_selected(self):
        selection = list(self.remote_listbox.curselection())
        if selection and self._edit_active():
            self._edit_rename_row(selection[0])

    def _edit_move_items(self, items):
        plan = self._edit_ready()
        if plan is None or not items:
            return
        first = items[0]
        current = ia_edit_plan.parent_dir(first.rstrip("/")) if first.endswith("/") else ia_edit_plan.parent_dir(first)
        target = FolderPickerDialog(
            self, "Move To", f"Move {len(items)} item(s) into folder (keeps their names):",
            sorted(plan.projected_dirs()), initial=current.rstrip("/"),
        ).show()
        if target is None:
            return
        ok, moved = self._edit_run(plan.move_into, items, target)
        if ok:
            self.append_status(f"Staged: move {moved} file(s) to '{target or '(item root)'}'.")
            for folder in ia_edit_plan.ancestor_dirs(ia_edit_plan.join_path(target, "x")):
                self._remote_expanded.add(folder)
            self._render_remote_rows()

    def _edit_replace_path(self, path):
        plan = self._edit_ready()
        if plan is None:
            return
        local = filedialog.askopenfilename(title=f"Replace '{path}' with...", parent=self)
        if local:
            self._edit_run(plan.replace_file, path, os.path.normpath(local))

    def _edit_upload_files_into(self, folder):
        plan = self._edit_ready()
        if plan is None:
            return
        locals_ = filedialog.askopenfilenames(
            title=f"Upload files into '{folder or '(item root)'}'", parent=self,
        )
        if locals_:
            self._edit_stage_uploads(
                [(os.path.normpath(p), ia_edit_plan.join_path(folder, os.path.basename(p))) for p in locals_]
            )

    def _edit_upload_folder_into(self, folder):
        plan = self._edit_ready()
        if plan is None:
            return
        local_dir = filedialog.askdirectory(title=f"Upload a folder into '{folder or '(item root)'}'", parent=self)
        if not local_dir:
            return
        entries, errors = enumerate_folder_files(local_dir)
        root_name = os.path.basename(os.path.normpath(local_dir))
        pairs = [
            (entry["local_path"], ia_edit_plan.join_path(folder, f"{root_name}/{entry['rel']}"))
            for entry in entries
        ]
        if errors:
            self.append_status(f"Warning: {len(errors)} subfolder(s) could not be read under '{local_dir}'.")
        if not pairs:
            messagebox.showinfo("Upload folder", f"No files found in '{local_dir}'.", parent=self)
            return
        self._edit_stage_uploads(pairs)
        self._remote_expanded.add(ia_edit_plan.norm_dir(ia_edit_plan.join_path(folder, root_name)))
        self._render_remote_rows()

    def _edit_stage_uploads(self, pairs):
        plan = self.edit_plan
        new = replaced = 0
        problems = []
        for local, dest in pairs:
            try:
                kind = plan.upload(local, dest)
            except EditError as exc:
                problems.append(str(exc))
                continue
            if kind == "replace":
                replaced += 1
            else:
                new += 1
        self._refresh_remote_view()
        self._refresh_edit_panel()
        message = f"Staged {new} new upload(s)"
        if replaced:
            message += f" and {replaced} replacement(s) of existing files (same path = replace)"
        self.append_status(message + ".")
        if problems:
            messagebox.showwarning(
                "Edit", f"{len(problems)} file(s) not staged:\n" + "\n".join(problems[:10]), parent=self,
            )

    def _edit_new_folder(self, parent_folder):
        plan = self._edit_ready()
        if plan is None:
            return
        name = simpledialog.askstring(
            "New Folder", f"New folder inside '{parent_folder or '(item root)'}':", parent=self,
        )
        if name is None:
            return
        try:
            ia_edit_plan.validate_name(name)
        except EditError as exc:
            messagebox.showwarning("New Folder", str(exc), parent=self)
            return
        folder = ia_edit_plan.norm_dir(ia_edit_plan.join_path(parent_folder, name.strip()))
        ok, _result = self._edit_run(plan.mkdir, folder)
        if ok:
            for ancestor in ia_edit_plan.ancestor_dirs(folder + "x"):
                self._remote_expanded.add(ancestor)
            self._render_remote_rows()

    def _edit_delete_items(self, items):
        plan = self._edit_ready()
        if plan is None or not items:
            return
        files = [i for i in items if not i.endswith("/") and not plan.is_deleted_view_path(i)]
        folders = [i for i in items if i.endswith("/")]
        try:
            count = plan.delete(files) if files else 0
            for folder in folders:
                count += plan.delete_folder(folder)
        except EditError as exc:
            messagebox.showwarning("Delete", str(exc), parent=self)
        else:
            self.append_status(f"Staged: delete {count} file(s).")
        self._refresh_remote_view()
        self._refresh_edit_panel()

    def _edit_delete_selected(self):
        if not self._edit_active():
            return
        items = self._selected_remote_items()
        if not items:
            messagebox.showinfo(
                "Delete", "Select the files or folders to delete in Repository Files first.", parent=self,
            )
            return
        self._edit_delete_items(items)

    def _edit_move_selected(self):
        if not self._edit_active():
            return
        items = self._selected_remote_items()
        if not items:
            messagebox.showinfo(
                "Move", "Select the files or folders to move in Repository Files first.", parent=self,
            )
            return
        self._edit_move_items(items)

    def _edit_undo_key(self, key):
        plan = self._edit_ready()
        if plan is not None:
            self._edit_run(plan.undo, key)

    def _edit_undo_selected(self):
        plan = self._edit_ready()
        if plan is None:
            return
        keys = [self._edit_change_keys[i] for i in self.edit_changes_listbox.curselection()
                if 0 <= i < len(getattr(self, "_edit_change_keys", []))]
        for key in keys:
            try:
                plan.undo(key)
            except EditError as exc:
                messagebox.showwarning("Undo", str(exc), parent=self)
        self._refresh_remote_view()
        self._refresh_edit_panel()

    def _edit_discard_all(self):
        plan = self._edit_ready()
        if plan is None or not plan.has_changes():
            return
        if messagebox.askyesno("Discard All", f"Discard all {len(plan.changes())} pending change(s)?", parent=self):
            plan.discard_all()
            self._refresh_remote_view()
            self._refresh_edit_panel()

    def _open_metadata_editor(self):
        plan = self._edit_ready()
        if plan is None:
            if not self._edit_active():
                messagebox.showinfo("Edit Metadata", "Turn on Edit mode first.", parent=self)
            return
        EditRepositoryDialog(self, identifier=plan.identifier, plan=plan)

    def _edit_apply(self):
        plan = self._edit_ready()
        if plan is None or not plan.has_changes():
            return
        try:
            steps = plan.build_steps()
        except EditError as exc:
            messagebox.showwarning("Apply", str(exc), parent=self)
            return
        if not steps:
            messagebox.showinfo(
                "Apply", "Only empty new folders are pending - archive.org stores files, not folders. "
                "Put files in them first.", parent=self,
            )
            return
        dialog = ApplyChangesDialog(self, plan)
        if not dialog.show():
            return
        identifier = plan.identifier
        keep_old = dialog.keep_old
        derive = dialog.derive
        self._submit_ia_action(
            "edit",
            f"apply {plan.actionable_count()} change(s) to '{identifier}'",
            lambda: self._start_apply_edits(identifier, keep_old, derive),
        )

    def _start_apply_edits(self, identifier, keep_old, derive):
        plan = self.edit_plan
        if plan is None or plan.identifier != identifier:
            self.append_status(f"Apply skipped: Edit mode for '{identifier}' was closed.")
            return
        try:
            steps = plan.build_steps()
        except EditError as exc:
            self.append_status(f"Apply stopped: {exc}")
            return
        if not steps:
            return
        self._edit_apply_running = True
        self._refresh_edit_panel()
        derive_headers = {} if derive else {"x-archive-queue-derive": "0"}
        keep_headers = self._keep_old_headers(keep_old)
        run_state = {"log": bool(self.log_txt_var.get())}
        file_info = dict(self.remote_file_info)
        access_key, secret_key = self.access_key, self.secret_key
        self.append_status(f"Applying {len(steps)} step(s) to '{identifier}'...")

        def worker():
            reporter = _ProgressReporter(self, len(steps), "edit")
            outcomes = {}
            hopped = set()  # changes whose temporary first move already happened
            for index, step in enumerate(steps, start=1):
                if self.cancel_event.is_set():
                    self.append_status("Apply cancelled by user - the remaining changes stay pending.")
                    break
                key = step["change"]
                if outcomes.get(key) in ("failed", "partial"):
                    continue  # an earlier hop of this change already failed
                op = step["op"]
                ok, partial = False, False
                if op == "delete":
                    reporter.start_file(index, f"delete {step['path']}", 0)
                    ok, detail = self.delete_single_file(
                        identifier, step["path"], cascade=step["cascade"], extra_headers=keep_headers,
                    )
                    if ok:
                        self._note_recent_change(identifier, removed={step["path"]})
                        self._log_transfer(run_state, identifier, step["path"], ia_upload_log.STATUS_DELETED)
                elif op == "move":
                    reporter.start_file(index, f"move {step['src']}", 0)
                    ok, detail, partial = self.move_file_s3(
                        identifier, step["src"], step["dst"], extra_headers={**derive_headers, **keep_headers},
                    )
                    md5 = (file_info.get(key[1]) or {}).get("md5", "")
                    if ok or partial:
                        self._note_recent_change(identifier, added={step["dst"]: md5})
                    if ok:
                        self._note_recent_change(identifier, removed={step["src"]})
                        self._log_transfer(run_state, identifier, step["src"], ia_upload_log.STATUS_MOVED)
                        if not step["final"]:
                            hopped.add(key)
                elif op == "upload":
                    result = {}
                    ok, detail = self.upload_single_file(
                        identifier, step["local"], step["path"], "", reporter, index,
                        extra_headers={**derive_headers, **keep_headers}, result=result,
                    )
                    if ok:
                        self._note_recent_change(identifier, added={step["path"]: result.get("md5", "")})
                        self._log_transfer(
                            run_state, identifier, step["path"], ia_upload_log.STATUS_UPLOADED,
                            size=result.get("size"), md5=result.get("md5"), local_path=step["local"],
                        )
                    else:
                        self._log_transfer(run_state, identifier, step["path"], ia_upload_log.STATUS_FAILED,
                                           local_path=step["local"])
                else:  # metadata
                    reporter.start_file(index, "metadata", 0)
                    # collection changes go as their OWN request: archive.org
                    # may refuse them, and a patch is all-or-nothing
                    collection_ops, other_ops = ia_metadata.split_collection_operations(step["operations"])
                    ok, parts = True, []
                    for label, ops in (("Metadata", other_ops), ("Collections", collection_ops)):
                        if not ops:
                            continue
                        part_ok, part_detail = ia_metadata.patch_item_metadata(
                            identifier, ops, access_key, secret_key, proxies=self._proxies(),
                        )
                        ok = ok and part_ok
                        if part_ok:
                            parts.append(f"{label}: {part_detail}")
                            self.after(0, lambda done=ops: self._metadata_ops_applied(identifier, done))
                        else:
                            hint = ""
                            if "collection" in part_detail.lower():
                                hint = (" - archive.org only lets you ADD collections your account has "
                                        "rights to; removing one needs an archive.org admin")
                            parts.append(f"{label} NOT saved: {part_detail}{hint}")
                    detail = "; ".join(parts)
                self.append_status(detail)
                reporter.finish_file()
                if ok:
                    if op != "move" or step["final"]:
                        outcomes.setdefault(key, "done")
                else:
                    outcomes[key] = "partial" if (partial or key in hopped) else "failed"
            cancelled = self.cancel_event.is_set()
            self._set_transfer_running(False)
            reporter.idle("Cancelled" if cancelled else "Idle")
            self.after(0, lambda: self._apply_finished(identifier, outcomes))

        self.cancel_event.clear()
        self._set_transfer_running(True)
        threading.Thread(target=worker, daemon=True).start()

    def _metadata_ops_applied(self, identifier, done_ops):
        """Drop metadata operations archive.org accepted from the staged edit,
        so a partly refused edit (e.g. the collection part) keeps only what
        still has to be retried or undone."""
        plan = self.edit_plan
        if plan is None or plan.identifier != identifier or not plan.metadata:
            return
        done_paths = {op.get("path") for op in done_ops}
        remaining = [op for op in plan.metadata["operations"] if op.get("path") not in done_paths]
        if remaining:
            keys = [op["path"][1:] for op in remaining]
            plan.metadata["operations"] = remaining
            plan.metadata["summary"] = f"{len(keys)} field change(s) not saved yet: " + ", ".join(keys)
            # the staged form no longer matches the item: reload it on reopen
            plan.metadata["original"] = None
            plan.metadata["edited"] = None
        else:
            plan.metadata = None

    def _apply_finished(self, identifier, outcomes):
        self._edit_apply_running = False
        done = [k for k, v in outcomes.items() if v == "done"]
        partial = [k for k, v in outcomes.items() if v == "partial"]
        failed = [k for k, v in outcomes.items() if v == "failed"]
        plan = self.edit_plan
        if plan is not None and plan.identifier == identifier:
            for key in done + partial:
                plan.complete(key)
            plan.rebase(self._base_view_files(), self._file_sources(), self._processing_paths())
        summary = f"Apply finished for '{identifier}': {len(done)} change(s) applied"
        if failed:
            summary += f", {len(failed)} failed (still listed under Pending changes - Apply again to retry)"
        if partial:
            summary += (f", {len(partial)} partly applied (copied but the original could not be "
                        "removed - see the status lines above)")
        self.append_status(summary + ".")
        if done:
            self.append_status(
                "archive.org applies changes through its task queue: Repository Files shows them as "
                "'processing' until its listing catches up."
            )
        self._refresh_remote_view()
        self._refresh_edit_panel()
        self._refresh_task_summary(identifier)
        self._schedule_processing_poll()

    # ------------------------------------------------------------------
    # S3 file operations (Edit mode)
    # ------------------------------------------------------------------

    def _s3_request(self, method, url, headers, describe):
        """One S3 call with the Retries setting: transient failures (network,
        500/502/503/504) retried; SlowDown waits longer. Returns
        (response or None, detail)."""
        attempts = self._retry_attempts()
        attempt = 0
        slow_waits = 0
        detail = ""
        while True:
            attempt += 1
            if self.cancel_event.is_set():
                return None, f"{describe}: cancelled"
            slowdown = False
            try:
                response = requests.request(method, url, headers=headers, timeout=(30, 120),
                                            proxies=self._proxies())
            except requests.RequestException as exc:
                detail = f"{describe} failed: {exc}"
            else:
                if response.status_code in (200, 201, 204):
                    return response, ""
                slowdown = ia_s3.is_slowdown(response)
                detail = f"{describe} failed: {ia_s3.s3_error_detail(response)}"
                if response.status_code not in (500, 502, 503, 504):
                    return None, detail
            if slowdown and slow_waits < ia_s3.SLOWDOWN_MAX_WAITS:
                # rationing: wait it out without using up the Retries count
                slow_waits += 1
                attempt -= 1
                delay = ia_s3.retry_delay(slow_waits, True)
            elif attempts is not None and attempt >= attempts:
                return None, detail
            else:
                delay = ia_s3.retry_delay(attempt, slowdown)
            self.append_status(f"{detail} - retrying in {delay}s")
            deadline = time.time() + delay
            while time.time() < deadline and not self.cancel_event.is_set():
                time.sleep(0.2)

    def delete_single_file(self, identifier, file_name, cascade=False, extra_headers=None):
        """Delete one file from the item (S3 DELETE, answers 204).

        cascade=True also removes the derivatives archive.org made from it
        (x-archive-cascade-delete, what `ia move`/`ia delete --cascade` send).
        """
        headers = {"Authorization": f"AWS {self.access_key}:{self.secret_key}"}
        if cascade:
            headers["x-archive-cascade-delete"] = "1"
        if extra_headers:
            headers.update(extra_headers)
        response, detail = self._s3_request(
            "DELETE", ia_s3.object_url(identifier, file_name), headers, f"Delete '{file_name}'",
        )
        if response is not None:
            return True, f"Deleted: {file_name}"
        return False, detail

    def move_file_s3(self, identifier, source_path, destination_path, extra_headers=None):
        """Move/rename a file inside the item: S3 copy (x-amz-copy-source)
        then delete the original with cascade - archive.org's `ia move`.
        Returns (ok, detail, partial); partial = copied but original kept."""
        if destination_path == source_path:
            return True, f"Already at {destination_path}", False
        headers = {
            "Authorization": f"AWS {self.access_key}:{self.secret_key}",
            "x-amz-copy-source": ia_s3.copy_source(identifier, source_path),
            "x-amz-metadata-directive": "COPY",
        }
        if extra_headers:
            headers.update(extra_headers)
        response, detail = self._s3_request(
            "PUT", ia_s3.object_url(identifier, destination_path), headers,
            f"Copy '{source_path}' -> '{destination_path}'",
        )
        if response is None:
            return False, detail, False
        delete_headers = {k: v for k, v in (extra_headers or {}).items() if k == "x-archive-keep-old-version"}
        ok, delete_detail = self.delete_single_file(
            identifier, source_path, cascade=True, extra_headers=delete_headers,
        )
        if ok:
            return True, f"Moved: {source_path} -> {destination_path}", False
        return False, (
            f"Copied to '{destination_path}' but could not remove the original '{source_path}': "
            f"{delete_detail}"
        ), True

    def _update_upload_preview(self):
        """'Files land at: item/folder/file' under the Upload to field (#16)."""
        if self.upload_preview_label is None:
            return
        identifier = (
            self.extract_repo_identifier(self.repo_var.get().strip())
            or self.current_identifier or "<item>"
        )
        target = ia_edit_plan.norm_path(self.target_directory_var.get())
        files = [entry for entry in self.local_files if not entry.get("empty_folder")]
        example = self._entry_remote_rel(files[0]) if files else "<file name>"
        destination = "/".join(part for part in (identifier, target, example) if part)
        text = f"Files land at:  {destination}"
        if len(files) > 1:
            text += f"   (+{len(files) - 1} more)"
        text += (
            "\nA file at the same path as an existing one REPLACES it (you are asked first). "
            "Right-click a repository folder -> Upload Into This Folder to fill this in."
        )
        self.upload_preview_label.configure(text=text)

    def _refresh_local_files(self):
        self.local_listbox.delete(0, "end")
        self._update_upload_preview()
        if self.local_tree_mode_var.get():
            self._render_local_tree()
            return
        for entry in self.local_files:
            if entry.get("empty_folder"):
                display = f"{self._entry_remote_rel(entry)}/  [empty folder - uploads nothing]"
            elif entry.get("folder_root"):
                display = f"{self._entry_remote_rel(entry)}    [{entry['local_path']}]"
            else:
                display = entry["local_path"]
            self.local_listbox.insert("end", display)

    def _render_local_tree(self):
        """Draw the local upload list as a collapsible folder tree.

        Grouped by repository-side path (target dir + folder-root name +
        subfolders), mirroring what the upload will look like on archive.org.
        """
        # empty-folder entries end with '/' so they build as folder rows
        self.local_tree_rows = build_file_tree_rows(
            [self._entry_remote_rel(entry) + ("/" if entry.get("empty_folder") else "")
             for entry in self.local_files]
        )

        def apply_collapsed(rows):
            for row in rows:
                if row["type"] == "folder":
                    # folders start collapsed; only user-expanded ones open
                    row["collapsed"] = row["path"] not in self._local_expanded
                    apply_collapsed(row["children"])

        apply_collapsed(self.local_tree_rows)
        visible = []

        def collect(rows):
            for row in rows:
                visible.append(row)
                if row["type"] == "folder" and not row.get("collapsed"):
                    collect(row["children"])

        collect(self.local_tree_rows)
        self.local_visible_rows = visible
        for row in visible:
            indent = "    " * row["depth"]
            if row["type"] == "folder":
                count = len(row["file_indices"])
                plural = "s" if count != 1 else ""
                marker = "[-]" if not row.get("collapsed") else "[+]"
                self.local_listbox.insert("end", f"{indent}{marker} {row['label']}  ({count} file{plural})")
            else:
                entry = self.local_files[row["file_index"]]
                self.local_listbox.insert(
                    "end", f"{indent}{os.path.basename(entry['local_path'])}"
                )

    def _on_viewer_click(self, event):
        """Single-click on a +/- marker toggles the folder (issue #14).
        Returns 'break' to suppress the select when we toggle."""
        if event.widget is self.remote_listbox:
            rows, expanded = self.remote_visible_rows, self._remote_expanded
            tree_on = self.remote_tree_mode_var.get()
        else:
            rows, expanded = self.local_visible_rows, self._local_expanded
            tree_on = self.local_tree_mode_var.get()
        if not tree_on:
            return None
        row_index = event.widget.nearest(event.y)
        if not (0 <= row_index < len(rows)):
            return None
        row = rows[row_index]
        if row["type"] != "folder":
            return None
        import tkinter.font as tkfont
        char_width = tkfont.Font(font=event.widget["font"]).measure("0")
        # marker region: indent + the whole "[+] " control (4 chars)
        if event.x <= (row["depth"] * 4 + 4) * char_width:
            path = row["path"]
            if path in expanded:
                expanded.discard(path)
            else:
                expanded.add(path)
            if event.widget is self.remote_listbox:
                self._render_remote_rows()
            else:
                self._refresh_local_files()
            return "break"
        return None

    def _local_expand_all(self):
        def collect(rows):
            for row in rows:
                if row["type"] == "folder":
                    self._local_expanded.add(row["path"])
                    collect(row["children"])
        collect(self.local_tree_rows)
        self._refresh_local_files()

    def _local_collapse_all(self):
        self._local_expanded.clear()
        self._refresh_local_files()

    def _remote_expand_all(self):
        def collect(rows):
            for row in rows:
                if row["type"] == "folder":
                    self._remote_expanded.add(row["path"])
                    collect(row["children"])
        collect(self.remote_tree_rows)
        self._render_remote_rows()

    def _remote_collapse_all(self):
        self._remote_expanded.clear()
        self._render_remote_rows()

    def _on_local_select(self, event=None):
        """Selecting a folder row also selects every file it contains."""
        if self._local_select_lock or not self.local_tree_mode_var.get():
            return
        selection = list(self.local_listbox.curselection())
        if not selection:
            return
        folder_file_sets = [
            set(self.local_visible_rows[index]["file_indices"])
            for index in selection
            if 0 <= index < len(self.local_visible_rows)
            and self.local_visible_rows[index]["type"] == "folder"
        ]
        if not folder_file_sets:
            return
        extra = [
            visible_index
            for visible_index, row in enumerate(self.local_visible_rows)
            if row["type"] == "file"
            and any(row["file_index"] in file_set for file_set in folder_file_sets)
        ]
        if not extra:
            return
        self._local_select_lock = True
        try:
            for visible_index in extra:
                self.local_listbox.selection_set(visible_index)
        finally:
            self._local_select_lock = False

    def _toggle_local_folder(self, event=None):
        """Double-click a folder row to collapse/expand it."""
        if not self.local_tree_mode_var.get():
            return
        selection = list(self.local_listbox.curselection())
        if not selection:
            return
        index = selection[0]
        if not 0 <= index < len(self.local_visible_rows):
            return
        row = self.local_visible_rows[index]
        if row["type"] != "folder":
            return
        path = row["path"]
        if path in self._local_expanded:
            self._local_expanded.discard(path)
        else:
            self._local_expanded.add(path)
        self._refresh_local_files()

    def _entry_remote_rel(self, entry):
        """Repository-side path for a list entry, relative to the target directory."""
        folder_root = entry.get("folder_root")
        if folder_root and self.keep_folder_name_var.get():
            return f"{folder_root}/{entry['rel']}"
        return entry["rel"]

    def _on_keep_folder_name_toggled(self):
        self._refresh_local_files()

    def _existing_local_paths(self):
        return {entry["local_path"] for entry in self.local_files}

    def _add_file_entries(self, file_paths, existing):
        """Append individually selected files; returns how many were added."""
        added = 0
        for file_path in file_paths:
            file_path = os.path.normpath(file_path)
            if file_path in existing:
                continue
            existing.add(file_path)
            self.local_files.append(
                {"local_path": file_path, "rel": os.path.basename(file_path), "folder_root": None}
            )
            added += 1
        return added

    def _add_folder_entries(self, folder_path, existing):
        """Recursively append every file under folder_path; returns how many
        were added. Leaf folders with no files are added too (issue #10) -
        they show in folder view but upload nothing."""
        folder_path = os.path.abspath(folder_path)
        entries, errors = enumerate_folder_files(folder_path)
        root_name = os.path.basename(os.path.normpath(folder_path))
        # issue #10: collect empty leaf dirs (no files, no subdirs) - they
        # are shown in folder view; archive.org itself stores files only.
        empty_entries = []
        for dir_path, dir_names, file_names in os.walk(folder_path):
            if not dir_names and not file_names:
                rel_dir = os.path.relpath(dir_path, folder_path).replace(os.sep, "/")
                if rel_dir == ".":
                    rel_dir = ""  # the added folder itself is the empty leaf
                empty_entries.append(
                    {
                        "local_path": os.path.abspath(dir_path),
                        "rel": rel_dir,
                        "folder_root": root_name or None,
                        "empty_folder": True,
                    }
                )
        if not entries and not errors and not empty_entries:
            self.append_status(f"No files found in folder: {folder_path}")
            return 0
        added = 0
        for entry in entries:
            if entry["local_path"] in existing:
                continue
            existing.add(entry["local_path"])
            entry["folder_root"] = root_name or None
            self.local_files.append(entry)
            added += 1
        for entry in empty_entries:
            if entry["local_path"] in existing:
                continue
            existing.add(entry["local_path"])
            self.local_files.append(entry)
            added += 1
        if errors:
            first_path, first_message = errors[0]
            self.append_status(
                f"Warning: {len(errors)} subfolder(s) under '{folder_path}' could not be read "
                f"(first: {first_path}: {first_message})."
            )
        if self.auto_expand_var.get():
            self._expand_entries_folders()
        return added

    def _warn_duplicate_targets(self):
        seen = set()
        duplicates = set()
        for entry in self.local_files:
            target = self._entry_remote_rel(entry)
            if target in seen:
                duplicates.add(target)
            seen.add(target)
        if duplicates:
            self.append_status(
                "Warning: duplicate upload target name(s): "
                + ", ".join(sorted(duplicates))
                + ". Files uploading to the same repository path overwrite each other."
            )

    def select_local_files(self):
        file_paths = filedialog.askopenfilenames(title="Select files to upload")
        if not file_paths:
            return

        existing = self._existing_local_paths()
        added = self._add_file_entries(file_paths, existing)

        self._refresh_local_files()
        if added:
            self.append_status(f"Added {added} file(s) to upload list.")
        else:
            self.append_status("No new files added (selected file(s) were already in the list).")
        self._warn_duplicate_targets()

    def select_local_folder(self):
        folder_path = filedialog.askdirectory(title="Select a folder to upload")
        if not folder_path:
            return

        existing = self._existing_local_paths()
        added = self._add_folder_entries(folder_path, existing)

        self._refresh_local_files()
        if added:
            structure = (
                "structure kept under the folder's name"
                if self.keep_folder_name_var.get()
                else "structure kept, folder name excluded"
            )
            self.append_status(f"Added {added} file(s) from folder '{folder_path}' ({structure}).")
        self._warn_duplicate_targets()

    def remove_selected_local_files(self):
        selected_rows = list(self.local_listbox.curselection())
        if not selected_rows:
            return

        if self.local_tree_mode_var.get() and self.local_visible_rows:
            # Tree view: listbox rows are tree rows, not entry indices - map
            # them back (a folder row removes every file it contains).
            entry_indices = set()
            for row_index in selected_rows:
                if not 0 <= row_index < len(self.local_visible_rows):
                    continue
                row = self.local_visible_rows[row_index]
                if row["type"] == "folder":
                    if row["file_indices"]:
                        entry_indices.update(row["file_indices"])
                    else:
                        # an empty-folder row maps to its synthetic entry
                        rel_target = row["path"].rstrip("/")
                        for entry_index, entry in enumerate(self.local_files):
                            if entry.get("empty_folder") and self._entry_remote_rel(entry).rstrip("/") == rel_target:
                                entry_indices.add(entry_index)
                else:
                    entry_indices.add(row["file_index"])
            for index in sorted(entry_indices, reverse=True):
                del self.local_files[index]
        else:
            for index in reversed(selected_rows):
                del self.local_files[index]

        self._refresh_local_files()
        self.append_status("Removed selected local file(s) from upload list.")

    def clear_local_files(self):
        self.local_files.clear()
        self._refresh_local_files()
        self.append_status("Cleared local upload file list.")

    def _configure_dnd(self):
        """Register the Local Files panel as a drag & drop target.

        Uses the optional tkinterdnd2 package (tkdnd Tcl extension). Returns
        True when drag & drop is active; the GUI works normally without it.
        """
        if TkinterDnD is None or self._dnd_load_failed:
            return False
        if getattr(self, "TkdndVersion", None) is None:
            try:
                self.TkdndVersion = TkinterDnD.require(self)
            except (RuntimeError, tk.TclError):
                self._dnd_load_failed = True
                return False
        try:
            for widget in (self.local_listbox, self.local_files_frame):
                if widget is None:
                    continue
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_dnd_drop)
        except (tk.TclError, AttributeError):
            return False
        self.dnd_enabled = True
        return True

    def _set_dnd_hint(self, enabled):
        if self.dnd_hint_label is None:
            return
        if enabled:
            text = "Drag & drop: drop files or folders here to add them"
        elif TkinterDnD is None:
            text = "Drag & drop unavailable (optional: pip install tkinterdnd2)"
        else:
            text = "Drag & drop unavailable (tkdnd failed to load)"
        self.dnd_hint_label.configure(text=text)

    @staticmethod
    def _normalize_dnd_path(path):
        path = path.strip()
        if path.startswith("{") and path.endswith("}"):
            path = path[1:-1]
        if path.startswith("file://"):
            path = url2pathname(unquote(urlparse(path).path))
        return os.path.normpath(path)

    def _on_dnd_drop(self, event):
        """<<Drop>> handler: adds dropped files and folders to the upload list."""
        try:
            raw_paths = list(self.tk.splitlist(event.data))
        except (tk.TclError, ValueError):
            raw_paths = [event.data]

        paths = [self._normalize_dnd_path(raw) for raw in raw_paths if raw and raw.strip()]
        if not paths:
            return event.action

        existing = self._existing_local_paths()
        direct_added = 0
        folder_added = 0
        folder_count = 0
        for path in paths:
            if os.path.isdir(path):
                added = self._add_folder_entries(path, existing)
                if added:
                    folder_added += added
                    folder_count += 1
            elif os.path.isfile(path):
                direct_added += self._add_file_entries([path], existing)
            else:
                self.append_status(f"Skipped dropped item (not a file or folder): {path}")

        total = direct_added + folder_added
        if total:
            self._refresh_local_files()
            self.append_status(
                f"Added {total} file(s) to upload list via drag & drop "
                f"({direct_added} file(s), {folder_added} from {folder_count} folder(s))."
            )
        self._warn_duplicate_targets()
        return event.action

    def load_repository_files(self, enter_edit=False, quiet=False):
        repo_value = self.repo_var.get().strip()
        identifier = self.extract_repo_identifier(repo_value)
        if quiet and self.current_identifier:
            identifier = self.current_identifier  # background refresh of the open item
        if not identifier:
            messagebox.showerror("Invalid repository", "Enter a valid archive.org/details/<identifier> link or identifier.")
            return
        plan = self.edit_plan
        if plan is not None and plan.identifier != identifier:
            if plan.has_changes() and not messagebox.askyesno(
                "Pending changes",
                f"'{plan.identifier}' has {len(plan.changes())} pending change(s) in Edit mode. "
                f"Discard them and open '{identifier}'?",
                parent=self,
            ):
                return
            self._leave_edit_mode()
        if not quiet:
            self.append_status(f"Loading repository files for '{identifier}'...")

        def worker():
            files, info, error = self.fetch_repository_listing(identifier, proxies=self._proxies())

            def apply():
                if error:
                    if not quiet:
                        self._set_remote_files([])
                        self.append_status(error)
                    return
                same = identifier == self.current_identifier
                self.current_identifier = identifier
                self._set_remote_files(files, info, keep_expanded=same)
                if not quiet:
                    note = ""
                    if not files:
                        note = " (a brand-new item can take a minute or more to appear on archive.org)"
                    self.append_status(f"Loaded {len(files)} file(s) from '{identifier}'{note}.")
                if enter_edit:
                    self.edit_mode_var.set(True)
                    self._on_edit_mode_toggled()
                elif self._edit_active() or self._processing_paths():
                    self._refresh_task_summary(identifier)
                elif self.remote_tasks_label is not None:
                    self.remote_tasks_label.configure(text="")

            self.after(0, apply)

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def fetch_repository_listing(identifier, proxies=None):
        """(file paths, {path: {size, md5, source}}, error) for an item.

        .thumbs folders (archive.org's video thumbnail derivatives) are left
        out of the viewer, as before.
        """
        url = f"https://archive.org/metadata/{quote(identifier)}"
        try:
            response = requests.get(url, timeout=(30, 120), proxies=proxies)
        except requests.RequestException as e:
            return [], {}, f"Repository request failed: {e}"

        if response.status_code != 200:
            return [], {}, f"Repository metadata error: {response.status_code} {response.reason}"

        try:
            data = response.json()
        except ValueError:
            return [], {}, "Repository metadata response was not valid JSON."

        files = []
        info = {}
        for file_info in (data.get("files") or []) if isinstance(data, dict) else []:
            name = file_info.get("name")
            if not name:
                continue
            parts = name.split("/")
            if any(part.endswith(".thumbs") for part in parts):
                continue
            files.append(name)
            try:
                size = int(file_info.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            info[name] = {
                "size": size,
                "md5": file_info.get("md5") or "",
                "source": file_info.get("source") or "",
            }
        return files, info, None

    @classmethod
    def fetch_repository_files(cls, identifier, proxies=None):
        files, _info, error = cls.fetch_repository_listing(identifier, proxies=proxies)
        return files, error

    def upload_selected_local_files(self):
        repo_identifier = self.extract_repo_identifier(self.repo_var.get().strip())
        identifier = repo_identifier or self.current_identifier
        if not identifier:
            messagebox.showerror("Repository missing", "Enter a valid repository link or identifier first.")
            return

        if identifier != self.current_identifier:
            self.current_identifier = identifier
            self.append_status(f"Using repository '{identifier}' for upload.")
        if not self.local_files:
            messagebox.showerror("No files selected", "Add one or more local files to upload.")
            return

        target_directory = self.target_directory_var.get().strip().strip("/")
        # Resolve remote paths on the Tk thread before the worker starts so
        # the upload thread never reads Tk variables. Empty folders are noted
        # but not queued (issue #10: archive.org stores files only).
        files_to_upload = [
            (entry["local_path"], self._entry_remote_rel(entry))
            for entry in self.local_files if not entry.get("empty_folder")
        ]
        empty_count = sum(1 for entry in self.local_files if entry.get("empty_folder"))
        if empty_count:
            self.append_status(
                f"Note: {empty_count} empty folder(s) shown in the list upload nothing "
                "(archive.org stores files, not directories)."
            )

        self._submit_ia_action(
            "upload",
            f"upload {len(files_to_upload)} file(s) to '{identifier}'",
            lambda: self._start_upload(
                identifier, files_to_upload, target_directory,
                queue_derive=self.upload_derive_var.get(),
                skip_existing=self.skip_existing_var.get(),
                log_uploads=self.log_txt_var.get(),
            ),
        )

    def upload_single_file(self, identifier, file_path, object_rel_path, directory, reporter=None,
                           file_index=1, extra_headers=None, result=None):
        """Upload one local file to the repository.

        object_rel_path is the repository-side path (relative to the target
        directory); it may contain '/'-separated subdirectories for files
        that were added from a folder. extra_headers adds per-call S3 headers
        (x-archive-queue-derive, x-archive-keep-old-version, creation meta).

        The bytes are MD5-hashed while they stream (no second read) and
        compared with the ETag archive.org returns, which is the MD5 of what
        it stored. ``result`` (optional dict) receives "md5" and "size".
        """
        import hashlib

        if not os.path.isfile(file_path):
            return False, f"Skipped missing file: {file_path}"

        object_path = f"{directory}/{object_rel_path}" if directory else object_rel_path
        upload_url = ia_s3.object_url(identifier, object_path)
        headers = {
            "x-amz-auto-make-bucket": "1",
            "Authorization": f"AWS {self.access_key}:{self.secret_key}",
        }
        if extra_headers:
            headers.update(extra_headers)

        try:
            total = os.path.getsize(file_path)
        except OSError:
            total = 0

        # Retry loop (Retries selector on the Progress panel): transient
        # failures (network errors, HTTP 500/502/503/504, MD5 mismatch) are
        # retried with backoff; local file errors and other statuses are not.
        attempts = self._retry_attempts()  # None = unlimited
        last_detail = ""
        attempt = 0
        slow_waits = 0
        while True:
            attempt += 1
            if self.cancel_event.is_set():
                break
            if reporter is not None:
                # re-called per attempt: resets the byte counters
                reporter.start_file(file_index, object_rel_path, total)
            hasher = hashlib.md5()
            slowdown = False
            try:
                with open(file_path, "rb") as file_data:
                    body = ProgressFileWrapper(
                        file_data, reporter.add_bytes if reporter is not None else None, hasher,
                    )
                    response = requests.put(
                        upload_url, headers=headers, data=body,
                        timeout=(60, 600), proxies=self._proxies(),
                    )
            except requests.RequestException as e:
                last_detail = f"Upload failed for '{file_path}': {e}"
            except OSError as e:
                return False, f"Upload failed opening '{file_path}': {e}"
            else:
                if response.status_code == 200:
                    sent_md5 = hasher.hexdigest()
                    stored_md5 = ia_upload_log.etag_md5(getattr(response, "headers", None)) if ia_upload_log else ""
                    if stored_md5 and stored_md5 != sent_md5:
                        last_detail = (
                            f"Upload of '{object_path}' was corrupted in transit "
                            f"(sent MD5 {sent_md5}, archive.org stored {stored_md5}) - re-sending"
                        )
                    else:
                        if result is not None:
                            result["md5"] = stored_md5 or sent_md5
                            result["size"] = total
                        verified = " (MD5 verified by archive.org)" if stored_md5 else ""
                        return True, f"Uploaded: {file_path} -> {object_path}{verified}"
                else:
                    slowdown = ia_s3.is_slowdown(response)
                    last_detail = (
                        f"Upload failed for '{file_path}' -> '{object_path}': "
                        f"{ia_s3.s3_error_detail(response)}"
                    )
                    if response.status_code not in (500, 502, 503, 504):
                        break  # not a transient error: no point retrying
            if slowdown and slow_waits < ia_s3.SLOWDOWN_MAX_WAITS:
                # archive.org is rationing tasks ("come back later"): wait it
                # out WITHOUT using up the Retries count (issue #20)
                slow_waits += 1
                attempt -= 1
                delay = ia_s3.retry_delay(slow_waits, True)
                note = (f"archive.org is rationing tasks - waiting {delay}s, then retrying "
                        f"{object_rel_path} (wait {slow_waits}/{ia_s3.SLOWDOWN_MAX_WAITS}, "
                        "does not use up Retries)")
            elif attempts is not None and attempt >= attempts:
                break
            else:
                delay = ia_s3.retry_delay(attempt, slowdown)
                note = (f"Retrying {object_rel_path} (attempt {attempt + 1}"
                        + (f"/{attempts}" if attempts else "") + f") in {delay}s")
            # visible in the Status log too, not only the progress line
            self.append_status(f"{last_detail} - {note[0].lower()}{note[1:]}")
            if reporter is not None:
                reporter.idle(note)
            deadline = time.time() + delay
            while time.time() < deadline and not self.cancel_event.is_set():
                time.sleep(0.2)
        return False, last_detail or f"Upload failed: {file_path}"

    def download_selected_repository_files(self):
        repo_identifier = self.extract_repo_identifier(self.repo_var.get().strip())
        if repo_identifier and self.current_identifier and repo_identifier != self.current_identifier:
            messagebox.showerror(
                "Repository changed",
                "Repository field changed since files were loaded. Click 'Load Repository Files' to refresh list before downloading.",
            )
            return

        identifier = self.current_identifier or repo_identifier
        if not identifier:
            messagebox.showerror("Repository not loaded", "Load repository files first.")
            return
        if not self.remote_files:
            messagebox.showerror("No repository files loaded", "Load repository files first.")
            return

        selected_files, skipped = self._downloadable_paths(self._selected_remote_files())
        if skipped:
            self.append_status(
                f"{skipped} selected file(s) are not downloadable yet (staged uploads or still "
                "processing on archive.org) - skipped."
            )
        if not selected_files:
            messagebox.showerror(
                "No files selected",
                "Select one or more repository files (or a whole folder) to download.",
            )
            return

        destination_dir = filedialog.askdirectory(title="Select destination folder")
        if not destination_dir:
            return

        self._submit_ia_action(
            "download",
            f"download {len(selected_files)} file(s) from '{identifier}'",
            lambda: self._start_download(identifier, selected_files, destination_dir),
        )

    def download_single_file(self, identifier, file_name, destination_dir, reporter=None, file_index=1):
        safe_relative_path = os.path.normpath(file_name).lstrip("/\\")
        if safe_relative_path.startswith(".."):
            return False, f"Skipped unsafe file path: {file_name}"

        output_path = os.path.join(destination_dir, safe_relative_path)
        output_dir = os.path.dirname(output_path)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)

        download_url = f"https://archive.org/download/{identifier}/{quote(file_name, safe='/')}"

        # Retry loop (Retries selector on the Progress panel): transient
        # failures (network errors, HTTP 500/502/503/504) are retried with
        # exponential backoff; local write errors and other statuses are not.
        attempts = self._retry_attempts()  # None = unlimited
        last_detail = ""
        attempt = 0
        while True:
            attempt += 1
            if self.cancel_event.is_set():
                break
            cancelled = False
            try:
                response = requests.get(
                    download_url, stream=True, timeout=(60, 600),
                    proxies=self._proxies(),
                )
            except requests.RequestException as e:
                last_detail = f"Download failed for '{file_name}': {e}"
            else:
                if response.status_code != 200:
                    last_detail = (
                        f"Download failed for '{file_name}': "
                        f"{response.status_code} {response.reason}"
                    )
                    if response.status_code not in (500, 502, 503, 504):
                        break  # not a transient error: no point retrying
                else:
                    try:
                        total_header = response.headers.get("content-length")
                        total = int(total_header) if total_header else 0
                    except (TypeError, ValueError):
                        total = 0
                    if reporter is not None:
                        reporter.start_file(file_index, os.path.basename(file_name), total)
                    try:
                        with open(output_path, "wb") as output_file:
                            for chunk in response.iter_content(chunk_size=1024 * 1024):
                                if not chunk:
                                    continue
                                output_file.write(chunk)
                                if reporter is not None:
                                    reporter.add_bytes(len(chunk))
                                if self.cancel_event.is_set():
                                    cancelled = True
                                    break
                    except OSError as e:
                        return False, f"Download failed writing '{output_path}': {e}"
                    if cancelled:
                        return False, f"Download cancelled: {file_name}"
                    return True, f"Downloaded: {output_path}"
            if attempts is not None and attempt >= attempts:
                break
            delay = min(30, 2 ** attempt)
            if reporter is not None:
                reporter.idle(
                    f"Retrying {file_name} (attempt {attempt + 1}"
                    + (f"/{attempts}" if attempts else "") + f") in {delay}s"
                )
            deadline = time.time() + delay
            while time.time() < deadline and not self.cancel_event.is_set():
                time.sleep(0.2)
        return False, last_detail or f"Download failed: {file_name}"


def _release_tk_variables(owner):
    """Release an object's Tk variables NOW, on the Tk (main) thread.

    tkinter.Variable.__del__ calls into Tcl. A destroyed dialog sits in
    reference cycles, so its variables are freed later by the cyclic garbage
    collector - on whatever thread happens to allocate at that moment. When
    that is a worker thread being started, Variable.__del__ waits for the main
    thread while the main thread waits in Thread.start() for the worker:
    a deadlock (caught by faulthandler in the test suite, 2026-11-18). After
    this, the deferred __del__ is a no-op on any thread.
    """
    found = []
    for value in list(vars(owner).values()):
        if isinstance(value, tk.Variable):
            found.append(value)
        elif isinstance(value, (list, tuple)):
            found.extend(v for v in value if isinstance(v, tk.Variable))
        elif isinstance(value, dict):
            found.extend(v for v in value.values() if isinstance(v, tk.Variable))
    for var in found:
        tk_app = getattr(var, "_tk", None)
        if tk_app is None:
            continue
        try:
            if tk_app.getboolean(tk_app.call("info", "exists", var._name)):
                tk_app.globalunsetvar(var._name)
        except Exception:
            pass
        commands = getattr(var, "_tclCommands", None) or ()
        for name in commands:
            try:
                tk_app.deletecommand(name)
            except Exception:
                pass
        var._tclCommands = None
        var._tk = None


class _SafeToplevel(tk.Toplevel):
    """Toplevel that releases its Tk variables on the main thread when it is
    destroyed (see _release_tk_variables)."""

    def destroy(self):
        try:
            super().destroy()
        finally:
            _release_tk_variables(self)


class DraftsDialog(_SafeToplevel):
    """Manage saved drafts: list, apply to the main window, delete."""

    def __init__(self, parent):
        super().__init__(parent)
        self.parent_gui = parent
        self.title("Drafts")
        scale = getattr(parent, "_ui_scale", 1.0)
        self.geometry(f"{int(620 * scale)}x{int(380 * scale)}")
        self.minsize(int(520 * scale), int(300 * scale))
        self.configure(bg=IAInteractGUI.COLOR_BG)
        self.transient(parent)

        frame = ttk.LabelFrame(self, text="Saved drafts", padding=10, style="Card.TLabelframe")
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        self.listbox = tk.Listbox(frame, selectmode=tk.BROWSE, activestyle="none", exportselection=False)
        self.listbox.configure(
            bg=IAInteractGUI.COLOR_ENTRY,
            fg=IAInteractGUI.COLOR_TEXT,
            selectbackground=IAInteractGUI.COLOR_ACCENT_ACTIVE,
            selectforeground=IAInteractGUI.COLOR_ENTRY,
            highlightthickness=1,
            highlightbackground=IAInteractGUI.COLOR_BORDER,
            highlightcolor=IAInteractGUI.COLOR_ACCENT,
            borderwidth=0,
            relief="flat",
        )
        self.listbox.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=scroll.set)
        scroll.grid(row=0, column=1, sticky="ns")
        self.listbox.bind("<Double-Button-1>", lambda _e: self._apply())

        buttons = ttk.Frame(self, style="TFrame")
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Apply", style="Accent.TButton", command=self._apply).pack(side="left")
        ttk.Button(buttons, text="Delete", command=self._delete).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side="right")

        self._refresh()
        self.parent_gui.center_dialog(self)
        try:
            self.wait_visibility()
        except tk.TclError:
            pass
        try:
            self.grab_set()
        except tk.TclError:
            pass
        try:
            self.focus_set()
        except tk.TclError:
            pass

    def _selected_draft(self):
        selection = self.listbox.curselection()
        if not selection or not 0 <= selection[0] < len(self.listbox_drafts):
            return None
        return self.listbox_drafts[selection[0]]["name"]

    def _refresh(self):
        drafts = self.parent_gui.draft_store.list_drafts() if self.parent_gui.draft_store else []
        self.listbox_drafts = drafts
        self.listbox.delete(0, "end")
        for draft in drafts:
            count = len((draft.get("data") or {}).get("local_files", []))
            updated = time.strftime("%Y-%m-%d %H:%M", time.localtime(draft.get("updated", 0)))
            self.listbox.insert("end", f"{draft['name']}    {count} file(s)    {updated}")

    def _apply(self):
        name = self._selected_draft()
        if not name:
            return
        self.parent_gui._apply_draft(name)
        self._refresh()

    def _delete(self):
        name = self._selected_draft()
        if not name:
            return
        if not messagebox.askyesno("Drafts", f"Delete draft '{name}'?", parent=self):
            return
        try:
            self.parent_gui.draft_store.delete_draft(name)
        except ValueError as exc:
            messagebox.showerror("Drafts", str(exc), parent=self)
            return
        self.parent_gui._rebuild_drafts_menu()
        self._refresh()


class NetworkDialog(_SafeToplevel):
    """Network settings page: named proxy profiles + a live connectivity test.

    Profiles are stored in ~/.config/ia-interact/network.json (0600) via
    ia_network.NetworkStore. The active profile applies to all archive.org
    traffic the GUI generates (health checks, listings, searches, uploads,
    downloads, metadata posts).
    """

    MODE_LABELS = {"Direct (no proxy)": "direct", "System (env vars)": "system", "Manual proxy": "manual"}

    def __init__(self, parent):
        super().__init__(parent)
        self.parent_gui = parent
        self.title("Network")
        scale = getattr(parent, "_ui_scale", 1.0)
        self.geometry(f"{int(560 * scale)}x{int(430 * scale)}")
        self.minsize(int(480 * scale), int(360 * scale))
        self.configure(bg=IAInteractGUI.COLOR_BG)
        self.transient(parent)

        self.profile_var = tk.StringVar()
        self.name_var = tk.StringVar()
        self.mode_var = tk.StringVar(value="System (env vars)")
        self.host_var = tk.StringVar()
        self.port_var = tk.StringVar()
        self.user_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.show_password_var = tk.BooleanVar(value=False)

        self._build_ui()
        self._refresh_profiles()
        active = None
        try:
            active = parent.network_store.get_active() if parent.network_store else None
        except Exception:
            pass
        if active:
            self.profile_var.set(active)
            self._load_profile(active)
        parent.center_dialog(self)
        try:
            self.wait_visibility()
        except tk.TclError:
            pass
        try:
            self.grab_set()
        except tk.TclError:
            pass
        try:
            self.focus_set()
        except tk.TclError:
            pass

    def _build_ui(self):
        root = ttk.Frame(self, padding=12, style="TFrame")
        root.pack(fill="both", expand=True)

        # ----- proxy mode + connection fields -----
        form = ttk.LabelFrame(root, text="Proxy", padding=10, style="Card.TLabelframe")
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        form.columnconfigure(3, weight=1)

        ttk.Label(form, text="Profile name", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(form, textvariable=self.name_var).grid(row=0, column=1, columnspan=3, sticky="ew", pady=(0, 6))

        ttk.Label(form, text="Mode", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=(0, 6))
        self.mode_combo = ttk.Combobox(
            form, textvariable=self.mode_var,
            values=list(self.MODE_LABELS.keys()), state="readonly",
        )
        self.mode_combo.grid(row=1, column=1, columnspan=3, sticky="ew", pady=(0, 6))

        ttk.Label(form, text="Proxy host", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(form, textvariable=self.host_var).grid(row=2, column=1, sticky="ew", padx=(0, 8), pady=(0, 6))
        ttk.Label(form, text="Port", style="Card.TLabel").grid(row=2, column=2, sticky="e", pady=(0, 6))
        ttk.Entry(form, textvariable=self.port_var, width=8).grid(row=2, column=3, sticky="w", pady=(0, 6))

        ttk.Label(form, text="User (optional)", style="Card.TLabel").grid(row=3, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(form, textvariable=self.user_var).grid(row=3, column=1, sticky="ew", padx=(0, 8), pady=(0, 6))
        ttk.Label(form, text="Password (optional)", style="Card.TLabel").grid(row=3, column=2, sticky="e", pady=(0, 6))
        self.password_entry = ttk.Entry(form, textvariable=self.password_var, show="*")
        self.password_entry.grid(row=3, column=3, sticky="ew", pady=(0, 6))

        # ----- saved profiles -----
        saved = ttk.LabelFrame(root, text="Saved profiles", padding=10, style="Card.TLabelframe")
        saved.pack(fill="x", pady=(8, 0))
        saved.columnconfigure(1, weight=1)
        ttk.Label(saved, text="Active", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.profile_combo = ttk.Combobox(saved, textvariable=self.profile_var, state="readonly")
        self.profile_combo.grid(row=0, column=1, sticky="ew", pady=(0, 6))
        self.profile_combo.bind("<<ComboboxSelected>>", lambda _e: self._load_profile(self.profile_var.get()))
        buttons = ttk.Frame(saved, style="Card.TFrame")
        buttons.grid(row=1, column=0, columnspan=2, sticky="ew")
        ttk.Button(buttons, text="Save as new", command=self._save_new).pack(side="left")
        ttk.Button(buttons, text="Update", command=self._update).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Remove", command=self._remove).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Use", style="Accent.TButton", command=self._use).pack(side="right")

        # ----- connectivity test -----
        test_row = ttk.Frame(root, style="TFrame")
        test_row.pack(fill="x", pady=(8, 0))
        self.test_button = ttk.Button(test_row, text="Test connection", command=self._test)
        self.test_button.pack(side="left")
        self.test_result = ttk.Label(test_row, text="", style="MutedCard.TLabel")
        self.test_result.pack(side="left", padx=(10, 0))

        ttk.Button(root, text="Close", command=self.destroy).pack(anchor="e", pady=(10, 0))

    # ---------- form <-> store ----------

    def _collect(self):
        mode = self.MODE_LABELS.get(self.mode_var.get(), "system")
        return {
            "name": self.name_var.get().strip(),
            "mode": mode,
            "host": self.host_var.get().strip(),
            "port": self.port_var.get().strip(),
            "username": self.user_var.get().strip(),
            "password": self.password_var.get(),
        }

    def _load_profile(self, name):
        profile = self.parent_gui.network_store.get_profile(name) if self.parent_gui.network_store else None
        if not profile:
            return
        self.name_var.set(profile.get("name", ""))
        mode = profile.get("mode", "system")
        for label, value in self.MODE_LABELS.items():
            if value == mode:
                self.mode_var.set(label)
                break
        self.host_var.set(profile.get("host", ""))
        self.port_var.set(str(profile.get("port", "")))
        self.user_var.set(profile.get("username", ""))
        self.password_var.set(profile.get("password", ""))

    def _refresh_profiles(self):
        names = self.parent_gui.network_store.list_names() if self.parent_gui.network_store else []
        self.profile_combo.configure(values=names)
        current = self.profile_var.get()
        if current not in names:
            self.profile_var.set(names[0] if names else "")

    def _save_new(self):
        data = self._collect()
        if not data["name"]:
            messagebox.showerror("Network", "Profile name is required.", parent=self)
            return
        try:
            self.parent_gui.network_store.add_profile(**data)
            self.parent_gui.network_store.set_active(data["name"])
        except ValueError as exc:
            messagebox.showerror("Network", str(exc), parent=self)
            return
        self.profile_var.set(data["name"])
        self._refresh_profiles()
        self._applied()

    def _update(self):
        name = self.profile_var.get().strip()
        if not name:
            messagebox.showerror("Network", "Select a saved profile first.", parent=self)
            return
        data = self._collect()
        try:
            self.parent_gui.network_store.update_profile(
                name, mode=data["mode"], host=data["host"], port=data["port"],
                username=data["username"], password=data["password"],
            )
        except ValueError as exc:
            messagebox.showerror("Network", str(exc), parent=self)
            return
        self._applied()

    def _remove(self):
        name = self.profile_var.get().strip()
        if not name:
            return
        try:
            self.parent_gui.network_store.remove_profile(name)
        except ValueError as exc:
            messagebox.showerror("Network", str(exc), parent=self)
            return
        self.profile_var.set("")
        self._refresh_profiles()
        self._applied()

    def _use(self):
        name = self.profile_var.get().strip()
        if not name:
            messagebox.showerror("Network", "Select a saved profile first.", parent=self)
            return
        try:
            self.parent_gui.network_store.set_active(name)
        except ValueError as exc:
            messagebox.showerror("Network", str(exc), parent=self)
            return
        self._applied()
        self.destroy()

    def _applied(self):
        self.parent_gui._rebuild_network_menu()  # quick-switch list follows changes
        self.parent_gui.append_status(
            f"Network profile '{self.profile_var.get() or '(none)'}' applied."
        )
        self.parent_gui._ia_check_now()  # indicator reflects the new route

    # ---------- connectivity test ----------

    def _test(self):
        data = self._collect()
        proxies = None
        if data["mode"] == "direct":
            proxies = {"http": None, "https": None}
        elif data["mode"] == "manual":
            url = ia_network.proxy_url_from(data)
            if not url:
                self.test_result.configure(text="Enter a proxy host first.")
                return
            proxies = {"http": url, "https": url}
        self.test_button.configure(state="disabled")
        self.test_result.configure(text="Testing\u2026")

        def worker():
            alive, detail = check_ia_alive(timeout=8, proxies=proxies)
            try:
                self.after(0, lambda: self._test_done(alive, detail))
            except RuntimeError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _test_done(self, alive, detail):
        self.test_button.configure(state="normal")
        if not self.winfo_exists():
            return
        self.test_result.configure(
            text=("Online" if alive else "Failed") + f" - {detail}",
            foreground=("#5fbf6f" if alive else "#e05555"),
        )


class CreateRepositoryDialog(_SafeToplevel):
    """Create a new Internet Archive item from the current Local Files list.

    Modeled on ia-gui's upload editor: required title / identifier /
    description / subject tags / collection, optional creator, date,
    language, license, and custom key:value metadata rows. Includes an
    identifier availability check with slug auto-suggestion from the title.

    The creation (and its uploads) goes through the main window's IA action
    queue, so it waits automatically while archive.org is unreachable.
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.parent_gui = parent
        self.result = None
        self._avail_check_running = False

        scale = getattr(parent, "_ui_scale", 1.0)
        self.title("Create Repository")
        # No fixed geometry: the window sizes itself to its DPI-scaled
        # content (which is what makes scaling correct at every DPI);
        # minsize only guarantees a comfortable minimum.
        self.minsize(int(580 * scale), int(560 * scale))
        self.configure(bg=IAInteractGUI.COLOR_BG)
        self.transient(parent)

        self.title_var = tk.StringVar()
        self.identifier_var = tk.StringVar()
        self.subjects_var = tk.StringVar()
        self.creator_var = tk.StringVar()
        self.date_var = tk.StringVar()
        self.collection_var = tk.StringVar()
        self.language_var = tk.StringVar(value="")
        self.license_var = tk.StringVar(value=IA_LICENSES[0][0])
        # Derivative generation: OFF by stock - archive.org's auto-transcodes
        # are annoying for users who upload already-final files. When off,
        # uploads send x-archive-queue-derive: 0 (IA's documented opt-out;
        # the same thing `ia upload --no-derive` does). Derives can always be
        # started later from the item's "Item Manager" page.
        self.derive_var = tk.BooleanVar(value=False)

        self._build_ui()
        self.title_var.trace_add("write", lambda *_: self._update_ident_note())
        self.identifier_var.trace_add("write", lambda *_: self._update_ident_note())

        parent.center_dialog(self)
        try:
            self.wait_visibility()
        except tk.TclError:
            pass
        try:
            self.grab_set()
        except tk.TclError:
            pass
        try:
            self.focus_set()
        except tk.TclError:
            pass

    # ---------- UI ----------

    def _build_ui(self):
        root = ttk.Frame(self, padding=12, style="TFrame")
        root.pack(fill="both", expand=True)

        required = ttk.LabelFrame(root, text="Required", padding=10, style="Card.TLabelframe")
        required.pack(fill="x")
        required.columnconfigure(1, weight=1)

        ttk.Label(required, text="Title *", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        title_edit = ttk.Entry(required, textvariable=self.title_var)
        title_edit.grid(row=0, column=1, sticky="ew", pady=(0, 6))

        ttk.Label(required, text="Identifier *", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=(0, 2))
        ident_row = ttk.Frame(required, style="Card.TFrame")
        ident_row.grid(row=1, column=1, sticky="ew", pady=(0, 2))
        ident_row.columnconfigure(0, weight=1)
        ident_edit = ttk.Entry(ident_row, textvariable=self.identifier_var)
        ident_edit.grid(row=0, column=0, sticky="ew")
        ident_edit.configure(font="TkFixedFont")
        ttk.Button(ident_row, text="Check", width=8, command=self._check_identifier).grid(row=0, column=1, padx=(8, 0))
        self.identifier_note = tk.Label(
            ident_row, text="", bg=IAInteractGUI.COLOR_PANEL, fg=IAInteractGUI.COLOR_MUTED,
            font=("TkDefaultFont", 8), anchor="w", justify="left",
        )
        self.identifier_note.grid(row=1, column=0, columnspan=2, sticky="ew")

        ttk.Label(required, text="Description *", style="Card.TLabel").grid(row=2, column=0, sticky="nw", pady=(6, 6))
        self.description_edit = tk.Text(
            required, height=5, wrap="word", bg=IAInteractGUI.COLOR_ENTRY, fg=IAInteractGUI.COLOR_TEXT,
            insertbackground=IAInteractGUI.COLOR_TEXT, relief="flat", highlightthickness=1,
            highlightbackground=IAInteractGUI.COLOR_BORDER, highlightcolor=IAInteractGUI.COLOR_ACCENT,
            padx=6, pady=4,
        )
        self.description_edit.grid(row=2, column=1, sticky="ew", pady=(6, 6))

        ttk.Label(required, text="Subject tags *", style="Card.TLabel").grid(row=3, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(required, textvariable=self.subjects_var).grid(row=3, column=1, sticky="ew", pady=(0, 6))
        ttk.Label(
            required, text="comma-separated, e.g. minecraft, backup, german", style="MutedCard.TLabel"
        ).grid(row=4, column=1, sticky="w", pady=(0, 6))

        ttk.Label(required, text="Collection *", style="Card.TLabel").grid(row=5, column=0, sticky="w", pady=(0, 6))
        collection_row = ttk.Frame(required, style="Card.TFrame")
        collection_row.grid(row=5, column=1, sticky="ew", pady=(0, 6))
        collection_row.columnconfigure(0, weight=1)
        self.collection_combo = ttk.Combobox(
            collection_row, textvariable=self.collection_var,
            values=[label for label, _ident, _mt in IA_COLLECTIONS],
        )
        self.collection_combo.grid(row=0, column=0, sticky="ew")
        ttk.Button(collection_row, text="Find...", command=self._find_collection).grid(row=0, column=1, padx=(8, 0))

        optional = ttk.LabelFrame(root, text="Optional", padding=10, style="Card.TLabelframe")
        optional.pack(fill="x", pady=(8, 0))
        optional.columnconfigure(1, weight=1)

        ttk.Label(optional, text="Creator", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(optional, textvariable=self.creator_var).grid(row=0, column=1, sticky="ew", pady=(0, 6))

        ttk.Label(optional, text="Date", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(optional, textvariable=self.date_var).grid(row=1, column=1, sticky="ew", pady=(0, 6))
        ttk.Label(optional, text="YYYY-MM-DD (or partial: YYYY / YYYY-MM)", style="MutedCard.TLabel").grid(
            row=1, column=2, sticky="w", padx=(8, 0)
        )

        ttk.Label(optional, text="Language", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=(0, 6))
        self.language_combo = ttk.Combobox(
            optional, textvariable=self.language_var,
            values=[label for label, _code in IA_LANGUAGES],
        )
        self.language_combo.grid(row=2, column=1, sticky="ew", pady=(0, 6))

        ttk.Label(optional, text="License", style="Card.TLabel").grid(row=3, column=0, sticky="w", pady=(0, 6))
        self.license_combo = ttk.Combobox(
            optional, textvariable=self.license_var, values=[label for label, _ in IA_LICENSES],
            state="readonly",
        )
        self.license_combo.grid(row=3, column=1, sticky="ew", pady=(0, 6))

        ttk.Label(optional, text="Derivatives", style="Card.TLabel").grid(row=4, column=0, sticky="w", pady=(0, 6))
        derive_row = ttk.Frame(optional, style="Card.TFrame")
        derive_row.grid(row=4, column=1, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Checkbutton(
            derive_row,
            text="Generate derivatives on archive.org (transcodes etc.)",
            variable=self.derive_var,
            style="Card.TCheckbutton",
        ).pack(side="left")
        ttk.Label(
            derive_row, text="off = upload as-is (can derive later from the item's page)",
            style="MutedCard.TLabel",
        ).pack(side="left", padx=(8, 0))

        custom = ttk.LabelFrame(
            root, text="Additional metadata (any key : value pair the item should carry)",
            padding=10, style="Card.TLabelframe",
        )
        custom.pack(fill="both", expand=True, pady=(8, 0))
        self._custom_rows_frame = ttk.Frame(custom, style="TFrame")
        self._custom_rows_frame.pack(fill="both", expand=True)
        custom_buttons = ttk.Frame(custom, style="TFrame")
        custom_buttons.pack(fill="x", pady=(6, 0))
        ttk.Button(custom_buttons, text="Add field", command=self._add_custom_row).pack(side="left")
        ttk.Button(custom_buttons, text="Remove selected", command=self._remove_custom_row).pack(side="left", padx=(8, 0))

        buttons = ttk.Frame(root, style="TFrame")
        buttons.pack(fill="x", pady=(12, 0))
        file_count = len(self.parent_gui.local_files)
        ttk.Label(
            buttons,
            text=(f"Will upload the {file_count} file(s) in the Local Files list" if file_count
                  else "Local Files list is empty - add files first"),
            style="MutedCard.TLabel",
        ).pack(side="left")
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons, text="Create Repository", command=self._create, style="Accent.TButton"
        ).pack(side="right", padx=(0, 8))

        self._update_ident_note()

    # ---------- custom metadata rows ----------

    def _add_custom_row(self):
        row = ttk.Frame(self._custom_rows_frame, style="TFrame")
        row.pack(fill="x", pady=(0, 4))
        key_edit = ttk.Entry(row)
        key_edit.configure(font="TkFixedFont")
        key_edit.pack(side="left", fill="x", expand=True)
        ttk.Label(row, text=" = ", style="MutedCard.TLabel").pack(side="left")
        value_edit = ttk.Entry(row)
        value_edit.pack(side="left", fill="x", expand=True)
        self._custom_rows_frame.row_frames = getattr(self._custom_rows_frame, "row_frames", []) + [(row, key_edit, value_edit)]

    def _remove_custom_row(self):
        rows = getattr(self._custom_rows_frame, "row_frames", [])
        if rows:
            row, _key_edit, _value_edit = rows[-1]
            row.destroy()
            self._custom_rows_frame.row_frames = rows[:-1]

    # ---------- identifier helpers ----------

    def _find_collection(self):
        """Look a collection up on archive.org and put its identifier in the
        Collection field."""
        picked = CollectionPickerDialog(self.parent_gui, owner=self).show()
        try:
            self.grab_set()   # the picker took the grab: give it back
            self.lift()
        except tk.TclError:
            pass
        if picked:
            label = picked
            for known_label, ident, _mt in IA_COLLECTIONS:
                if ident == picked:
                    label = known_label  # keeps the mediatype mapping of the built-in list
                    break
            self.collection_var.set(label)

    def _effective_identifier(self):
        return self.identifier_var.get().strip() or slugify_identifier(self.title_var.get())

    def _update_ident_note(self):
        ident = self._effective_identifier()
        if not ident:
            text = "leave empty to derive the identifier from the title"
            color = IAInteractGUI.COLOR_MUTED
        elif not identifier_valid(ident):
            text = f"invalid identifier: {ident!r} (5-100 chars; letters, digits, . _ -; must start with a letter or digit)"
            color = "#e05555"
        else:
            text = f"archive.org/details/{ident}"
            color = IAInteractGUI.COLOR_MUTED
        self._set_note(text, color)

    def _set_note(self, text, color):
        try:
            self.identifier_note.configure(text=text, fg=color)
        except tk.TclError:
            pass  # dialog closed while a background check was returning

    def _check_identifier(self):
        ident = self.identifier_var.get().strip()
        if not identifier_valid(ident):
            self._set_note("Fix the identifier first (see the rules below).", "#e05555")
            return
        if self._avail_check_running:
            return
        self._avail_check_running = True
        self._set_note(f"Checking availability of '{ident}'\u2026", IAInteractGUI.COLOR_MUTED)

        def worker():
            exists = identifier_exists(ident, proxies=self.parent_gui._proxies())
            try:
                self.after(0, lambda: self._avail_check_done(ident, exists))
            except RuntimeError:
                pass  # dialog/app closed while the check was in flight

        threading.Thread(target=worker, daemon=True).start()

    def _avail_check_done(self, ident, exists):
        self._avail_check_running = False
        if not self.winfo_exists():
            return
        if self.identifier_var.get().strip() != ident and slugify_identifier(self.title_var.get()) != ident:
            return  # user edited the field meanwhile; ignore stale result
        if exists is None:
            self._set_note("Availability check failed (network error) - try again.", "#e0a855")
        elif exists:
            self._set_note(f"'{ident}' is already taken on archive.org.", "#e05555")
        else:
            self._set_note(f"'{ident}' is available.", "#5fbf6f")

    # ---------- submit ----------

    def _collect_metadata(self):
        collection_text = self.collection_var.get().strip()
        collection = collection_text
        mediatype = "data"  # archive.org's default when no mediatype is sent
        for label, ident, item_mediatype in IA_COLLECTIONS:
            if collection_text == label:
                collection = ident
                mediatype = item_mediatype
                break
        subjects = [s.strip() for s in self.subjects_var.get().split(",") if s.strip()]
        license_url = ""
        for label, url in IA_LICENSES:
            if self.license_var.get() == label:
                license_url = url
                break
        metadata = {
            "title": self.title_var.get().strip(),
            "description": self.description_edit.get("1.0", "end").strip(),
            # List of tags (IA's own uploader stores subject this way; the
            # write API keeps lists as repeatable values).
            "subject": subjects,
            "collection": collection,
            # Without mediatype archive.org defaults the item to 'data',
            # which leaves video/audio items without a player.
            "mediatype": mediatype,
        }
        creator = self.creator_var.get().strip()
        if creator:
            metadata["creator"] = creator
        date = self.date_var.get().strip()
        if date:
            metadata["date"] = date
        language = language_to_code(self.language_var.get())
        if language:
            metadata["language"] = language
        if license_url:
            metadata["licenseurl"] = license_url
        for row, key_edit, value_edit in getattr(self._custom_rows_frame, "row_frames", []):
            key = key_edit.get().strip()
            if key:
                metadata[key] = value_edit.get().strip()
        return metadata, subjects

    def _create(self):
        parent = self.parent_gui
        metadata, subjects = self._collect_metadata()
        identifier = self._effective_identifier()

        if not metadata["title"]:
            messagebox.showerror("Missing title", "A title is required.", parent=self)
            return
        if not identifier_valid(identifier):
            messagebox.showerror(
                "Invalid identifier",
                "The identifier must be 5-100 characters using letters, digits, '.', '_' or '-', "
                "and start with a letter or digit. Leave it empty to derive it from the title.",
                parent=self,
            )
            return
        if not metadata["description"]:
            messagebox.showerror("Missing description", "A description is required.", parent=self)
            return
        if not subjects:
            messagebox.showerror("Missing subject tags", "At least one subject tag is required.", parent=self)
            return
        if not metadata["collection"]:
            messagebox.showerror("Missing collection", "Pick or enter a collection.", parent=self)
            return
        if not parent.local_files:
            messagebox.showerror(
                "No files selected",
                "Repository creation uploads the files in the Local Files list. Add files first.",
                parent=self,
            )
            return

        exists = identifier_exists(identifier, proxies=parent._proxies())
        if exists:
            messagebox.showerror(
                "Identifier taken",
                f"'{identifier}' already exists on archive.org. Pick another identifier.",
                parent=self,
            )
            return
        if exists is None:
            # Unreachable right now: queue the whole creation; the identifier
            # is re-verified when the queued action actually runs.
            pass

        # Resolve remote paths on the Tk thread before queueing so the
        # creation thread never reads Tk variables. Empty folders upload
        # nothing (issue #10).
        files_to_upload = [
            (entry["local_path"], parent._entry_remote_rel(entry))
            for entry in parent.local_files if not entry.get("empty_folder")
        ]

        started = parent._submit_ia_action(
            "create",
            f"create '{identifier}' with {len(files_to_upload)} file(s)",
            lambda: parent._start_create_repository(
                identifier, metadata, files_to_upload, queue_derive=self.derive_var.get(),
                skip_existing=parent.skip_existing_var.get(), log_uploads=parent.log_txt_var.get(),
            ),
        )
        self.result = identifier
        if started:
            self.destroy()
        else:
            self.destroy()  # queued: dialog closes, action runs when IA is back


def _setup_modal(dialog, parent, title, min_w=420, min_h=200):
    """Shared modal setup: dark, transient, centred on the main window."""
    scale = getattr(parent, "_ui_scale", 1.0)
    dialog.title(title)
    dialog.minsize(int(min_w * scale), int(min_h * scale))
    dialog.configure(bg=IAInteractGUI.COLOR_BG)
    dialog.transient(parent)


def _show_modal(dialog, parent):
    parent.center_dialog(dialog)
    try:
        dialog.wait_visibility()
    except tk.TclError:
        pass
    try:
        dialog.grab_set()
    except tk.TclError:
        pass
    try:
        dialog.focus_set()
    except tk.TclError:
        pass
    parent.wait_window(dialog)


def _themed_listbox(parent_gui, master, height=8, selectmode=tk.BROWSE):
    frame = ttk.Frame(master, style="TFrame")
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    listbox = tk.Listbox(frame, height=height, selectmode=selectmode, exportselection=False,
                         activestyle="none")
    parent_gui._apply_dark_text_widget_theme(listbox)
    listbox.grid(row=0, column=0, sticky="nsew")
    scroll_y = ttk.Scrollbar(frame, orient="vertical", command=listbox.yview)
    scroll_x = ttk.Scrollbar(frame, orient="horizontal", command=listbox.xview)
    listbox.configure(yscrollcommand=scroll_y.set, xscrollcommand=scroll_x.set)
    scroll_y.grid(row=0, column=1, sticky="ns")
    scroll_x.grid(row=1, column=0, sticky="ew")
    return frame, listbox


class OverwriteDialog(_SafeToplevel):
    """Issue #16: uploading onto paths that already hold DIFFERENT files is a
    replace - say so, list them, and let the user choose."""

    def __init__(self, parent, identifier, paths):
        super().__init__(parent)
        self.parent_gui = parent
        self.choice = "cancel"
        _setup_modal(self, parent, "Replace existing files?", 560, 360)
        root = ttk.Frame(self, padding=12, style="TFrame")
        root.pack(fill="both", expand=True)
        count = len(paths)
        ttk.Label(
            root,
            text=(f"{count} file{'s' if count != 1 else ''} already exist{'s' if count == 1 else ''} in "
                  f"'{identifier}' with different content. Uploading will REPLACE "
                  f"{'them' if count != 1 else 'it'}:"),
            style="TLabel", wraplength=int(520 * getattr(parent, "_ui_scale", 1.0)), justify="left",
        ).pack(anchor="w")
        frame, listbox = _themed_listbox(parent, root, height=min(12, max(4, count)))
        frame.pack(fill="both", expand=True, pady=(8, 8))
        for path in paths:
            listbox.insert("end", path)
        ttk.Checkbutton(
            root, text="Keep the old versions on archive.org (moved to the item's history/ folder)",
            variable=parent.keep_old_var, command=parent._on_keep_old_toggled, style="TCheckbutton",
        ).pack(anchor="w")
        buttons = ttk.Frame(root, style="TFrame")
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Cancel Upload", command=lambda: self._done("cancel")).pack(side="right")
        ttk.Button(buttons, text="Skip These, Upload the Rest",
                   command=lambda: self._done("skip")).pack(side="right", padx=(0, 8))
        ttk.Button(buttons, text="Replace Them", style="Accent.TButton",
                   command=lambda: self._done("replace")).pack(side="right", padx=(0, 8))
        self.protocol("WM_DELETE_WINDOW", lambda: self._done("cancel"))

    def _done(self, choice):
        self.choice = choice
        self.destroy()

    def show(self):
        _show_modal(self, self.parent_gui)
        return self.choice


class ApplyChangesDialog(_SafeToplevel):
    """Review screen for Edit mode's Apply: the exact list, the destructive
    counts, keep-backups and derive options."""

    def __init__(self, parent, plan):
        super().__init__(parent)
        self.parent_gui = parent
        self.confirmed = False
        self.keep_old = bool(parent.keep_old_var.get())
        self.derive = bool(parent.upload_derive_var.get())
        _setup_modal(self, parent, f"Apply changes to '{plan.identifier}'", 620, 380)
        changes = [c for c in plan.changes() if c["kind"] != "mkdir"]
        counts = {}
        for change in changes:
            counts[change["kind"]] = counts.get(change["kind"], 0) + 1
        names = (("delete", "delete"), ("move", "move/rename"), ("replace", "replace"),
                 ("upload", "new upload"), ("metadata", "metadata update"))
        summary = ", ".join(f"{counts[k]} {label}{'s' if counts[k] != 1 and k != 'metadata' else ''}"
                            for k, label in names if counts.get(k))
        root = ttk.Frame(self, padding=12, style="TFrame")
        root.pack(fill="both", expand=True)
        ttk.Label(root, text=f"About to send: {summary}.", style="TLabel").pack(anchor="w")
        frame, listbox = _themed_listbox(parent, root, height=min(14, max(4, len(changes))))
        frame.pack(fill="both", expand=True, pady=(8, 8))
        for change in changes:
            listbox.insert("end", change["label"])
        if counts.get("delete") or counts.get("replace"):
            ttk.Label(
                root,
                text="Deleted and replaced files are removed from the item. With the option below "
                     "archive.org keeps the old copies under history/ (they can be restored from there).",
                style="MutedCard.TLabel", wraplength=int(580 * getattr(parent, "_ui_scale", 1.0)),
                justify="left",
            ).pack(anchor="w")
        self.keep_var = tk.BooleanVar(value=self.keep_old)
        self.derive_var = tk.BooleanVar(value=self.derive)
        ttk.Checkbutton(root, text="Keep backups of replaced/deleted files (history/)",
                        variable=self.keep_var, style="TCheckbutton").pack(anchor="w", pady=(6, 0))
        ttk.Checkbutton(root, text="Derive (let archive.org make derivatives of new/moved files)",
                        variable=self.derive_var, style="TCheckbutton").pack(anchor="w")
        buttons = ttk.Frame(root, style="TFrame")
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text=f"Apply {len(changes)} Change{'s' if len(changes) != 1 else ''}",
                   style="Accent.TButton", command=self._apply).pack(side="right", padx=(0, 8))

    def _apply(self):
        self.confirmed = True
        self.keep_old = bool(self.keep_var.get())
        self.derive = bool(self.derive_var.get())
        if self.keep_old != bool(self.parent_gui.keep_old_var.get()):
            self.parent_gui.keep_old_var.set(self.keep_old)
            self.parent_gui._on_keep_old_toggled()
        self.destroy()

    def show(self):
        _show_modal(self, self.parent_gui)
        return self.confirmed


class FolderPickerDialog(_SafeToplevel):
    """Pick (or type) a repository folder; '(item root)' = ''."""

    ROOT_LABEL = "(item root)"

    def __init__(self, parent, title, prompt, folders, initial=""):
        super().__init__(parent)
        self.parent_gui = parent
        self.result = None
        _setup_modal(self, parent, title, 480, 150)
        root = ttk.Frame(self, padding=12, style="TFrame")
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        ttk.Label(root, text=prompt, style="TLabel").grid(row=0, column=0, sticky="w")
        values = [self.ROOT_LABEL] + [f.rstrip("/") for f in folders if f]
        self.var = tk.StringVar(value=initial or self.ROOT_LABEL)
        combo = ttk.Combobox(root, textvariable=self.var, values=values)
        combo.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        combo.focus_set()
        ttk.Label(root, text="Pick a folder or type a new path (a/b/c) - new folders are created by the move.",
                  style="MutedCard.TLabel").grid(row=2, column=0, sticky="w", pady=(4, 0))
        buttons = ttk.Frame(root, style="TFrame")
        buttons.grid(row=3, column=0, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="OK", style="Accent.TButton", command=self._ok).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left", padx=(8, 0))
        self.bind("<Return>", lambda event: self._ok())
        self.bind("<Escape>", lambda event: self.destroy())

    def _ok(self):
        value = self.var.get().strip()
        if value == self.ROOT_LABEL:
            value = ""
        parts = [p for p in value.replace("\\", "/").split("/") if p]
        try:
            for part in parts:
                ia_edit_plan.validate_name(part)
        except EditError as exc:
            messagebox.showwarning(self.title(), str(exc), parent=self)
            return
        self.result = "/".join(parts)
        self.destroy()

    def show(self):
        _show_modal(self, self.parent_gui)
        return self.result


class CollectionPickerDialog(_SafeToplevel):
    """Look up an archive.org collection by name or identifier.

    Opens with the community collections every account can upload to; Search
    queries archive.org (largest collections first). Returns the chosen
    collection IDENTIFIER, or None. Whether the account may put an item in a
    collection is archive.org's decision when the change is written.
    """

    def __init__(self, parent, owner=None):
        super().__init__(parent)
        self.parent_gui = parent
        self.owner = owner
        self.result = None
        self._results = []
        self._searching = False
        _setup_modal(self, parent, "Find Collection", 620, 420)
        if owner is not None:
            try:
                self.transient(owner)   # stay above the dialog that opened it
            except tk.TclError:
                pass
        root = ttk.Frame(self, padding=12, style="TFrame")
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        search_row = ttk.Frame(root, style="TFrame")
        search_row.grid(row=0, column=0, sticky="ew")
        search_row.columnconfigure(0, weight=1)
        self.query_var = tk.StringVar()
        entry = ttk.Entry(search_row, textvariable=self.query_var)
        entry.grid(row=0, column=0, sticky="ew")
        entry.bind("<Return>", lambda event: self._search())
        entry.focus_set()
        self.search_button = ttk.Button(search_row, text="Search", style="Accent.TButton", command=self._search)
        self.search_button.grid(row=0, column=1, padx=(8, 0))
        ttk.Button(search_row, text="Community", command=self._show_defaults).grid(row=0, column=2, padx=(6, 0))

        self.info_label = ttk.Label(root, text="", style="MutedCard.TLabel")
        self.info_label.grid(row=1, column=0, sticky="w", pady=(6, 4))

        frame, self.listbox = _themed_listbox(parent, root, height=12)
        frame.grid(row=2, column=0, sticky="nsew")
        self.listbox.bind("<Double-Button-1>", lambda event: self._use_selected())
        self.listbox.bind("<Return>", lambda event: self._use_selected())

        ttk.Label(
            root,
            text="archive.org decides whether your account may add to a collection: the community "
                 "collections accept everyone, most others only their owners.",
            style="MutedCard.TLabel", wraplength=int(580 * getattr(parent, "_ui_scale", 1.0)), justify="left",
        ).grid(row=3, column=0, sticky="w", pady=(6, 0))

        buttons = ttk.Frame(root, style="TFrame")
        buttons.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Use Typed Identifier", command=self._use_typed).pack(side="right", padx=(0, 8))
        ttk.Button(buttons, text="Use Selected", style="Accent.TButton",
                   command=self._use_selected).pack(side="right", padx=(0, 8))
        ttk.Button(buttons, text="Open in Browser", command=self._open_selected).pack(side="left")
        self.bind("<Escape>", lambda event: self.destroy())
        self._show_defaults()

    def _set_results(self, results, info):
        self._results = list(results)
        self.listbox.delete(0, "end")
        for item in self._results:
            count = f"   ({item['item_count']:,} items)" if item.get("item_count") else ""
            title = f"  -  {item['title']}" if item.get("title") else ""
            self.listbox.insert("end", f"{item['identifier']}{title}{count}")
        if self._results:
            self.listbox.selection_set(0)
        self.info_label.configure(text=info)

    def _show_defaults(self):
        seen, results = set(), []
        for label, ident, _mt in IA_COLLECTIONS:
            if ident not in seen:
                seen.add(ident)
                results.append({"identifier": ident, "title": label, "item_count": 0})
        self._set_results(results, "Community collections (open to every account). Search for others above.")

    def _search(self):
        if self._searching:
            return
        query = self.query_var.get().strip()
        if not query:
            self.info_label.configure(text="Type part of a collection's name or identifier, then Search.")
            return
        self._searching = True
        self.search_button.configure(state="disabled")
        self.info_label.configure(text=f"Searching archive.org collections for '{query}'...")
        proxies = self.parent_gui._proxies()

        def worker():
            results, error = ia_metadata.search_collections(query, proxies=proxies)
            try:
                self.after(0, lambda: self._search_done(query, results, error))
            except (RuntimeError, tk.TclError):
                pass  # dialog closed while searching

        threading.Thread(target=worker, daemon=True).start()

    def _search_done(self, query, results, error):
        self._searching = False
        if not self.winfo_exists():
            return
        self.search_button.configure(state="normal")
        if error:
            self.info_label.configure(text=error)
            return
        if not results:
            self._set_results([], f"No collections match '{query}'.")
            return
        self._set_results(results, f"{len(results)} collection(s) for '{query}', largest first.")

    def _selected(self):
        selection = self.listbox.curselection()
        if selection and 0 <= selection[0] < len(self._results):
            return self._results[selection[0]]["identifier"]
        return None

    def _use_selected(self):
        identifier = self._selected()
        if identifier:
            self.result = identifier
            self.destroy()

    def _use_typed(self):
        typed = IAInteractGUI.extract_repo_identifier(self.query_var.get().strip()) or self.query_var.get().strip()
        if not identifier_valid(typed):
            self.info_label.configure(
                text="Type a collection identifier (letters, digits, . _ -) or an archive.org/details/ link."
            )
            return
        self.result = typed
        self.destroy()

    def _open_selected(self):
        identifier = self._selected()
        if identifier:
            webbrowser.open(f"https://archive.org/details/{identifier}")

    def show(self):
        _show_modal(self, self.parent_gui)
        return self.result


class EditRepositoryDialog(_SafeToplevel):
    """Edit an existing item's metadata - staged into Edit mode's plan.

    Loads the live metadata (or the already-staged edit), renders title /
    description / subject tags / collection / creator / date / language /
    license plus every other patchable key as key = value rows (list values
    become one row per value), and stages ONLY the differences as one
    JSON-Patch. A field the user did not touch keeps its exact original value
    (so a 2-entry collection list or a ';'-separated subject string is never
    rewritten by accident); clearing a field removes that key.

    identifier and mediatype are read-only: archive.org rejects mediatype
    changes (400 "Not authorized to update mediatype", live-verified).
    """

    _STANDARD_KEYS = ("title", "description", "subject", "collection",
                      "creator", "date", "language", "licenseurl")

    def __init__(self, parent, identifier="", plan=None):
        super().__init__(parent)
        self.parent_gui = parent
        self.plan = plan
        self._original = None
        self._initial_display = {}
        self._custom_rows = []
        self._initial_custom = {}
        self._added_collections = []
        self._identifier = identifier
        _setup_modal(self, parent, f"Edit Metadata - {identifier}", 640, 600)

        self.title_var = tk.StringVar()
        self.subjects_var = tk.StringVar()
        self.creator_var = tk.StringVar()
        self.date_var = tk.StringVar()
        self.collection_var = tk.StringVar()
        self.language_var = tk.StringVar()
        self.license_var = tk.StringVar()

        self._build_ui()
        parent.center_dialog(self)
        try:
            self.wait_visibility()
        except tk.TclError:
            pass
        try:
            self.grab_set()
        except tk.TclError:
            pass
        staged = (plan.metadata if plan is not None else None) or None
        if staged and staged.get("original") is not None and staged.get("edited") is not None:
            self._show(staged["original"], staged["edited"])
            self._set_info("Showing your staged (not yet applied) metadata edit.")
        else:
            self.after(100, self._load)

    # ---------- UI ----------

    def _build_ui(self):
        root = ttk.Frame(self, padding=12, style="TFrame")
        root.pack(fill="both", expand=True)

        item = ttk.LabelFrame(root, text="Item", padding=10, style="Card.TLabelframe")
        item.pack(fill="x")
        item.columnconfigure(1, weight=1)
        ttk.Label(item, text="Identifier", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(item, text=self._identifier, style="Card.TLabel").grid(row=0, column=1, sticky="w")
        ttk.Label(item, text="Mediatype", style="Card.TLabel").grid(row=1, column=0, sticky="w")
        self.mediatype_label = ttk.Label(item, text="(loading)", style="MutedCard.TLabel")
        self.mediatype_label.grid(row=1, column=1, sticky="w")

        fields = ttk.LabelFrame(root, text="Metadata", padding=10, style="Card.TLabelframe")
        fields.pack(fill="x", pady=(8, 0))
        fields.columnconfigure(1, weight=1)
        row = 0

        def entry_row(label, var, hint=None, widget=None):
            nonlocal row
            ttk.Label(fields, text=label, style="Card.TLabel").grid(row=row, column=0, sticky="w", pady=(0, 4))
            (widget or ttk.Entry(fields, textvariable=var)).grid(row=row, column=1, sticky="ew", pady=(0, 4))
            row += 1
            if hint:
                ttk.Label(fields, text=hint, style="MutedCard.TLabel").grid(row=row, column=1, sticky="w", pady=(0, 4))
                row += 1

        entry_row("Title *", self.title_var)
        ttk.Label(fields, text="Description", style="Card.TLabel").grid(row=row, column=0, sticky="nw", pady=(0, 4))
        self.description_edit = tk.Text(
            fields, height=5, wrap="word", bg=IAInteractGUI.COLOR_ENTRY, fg=IAInteractGUI.COLOR_TEXT,
            insertbackground=IAInteractGUI.COLOR_TEXT, relief="flat", highlightthickness=1,
            highlightbackground=IAInteractGUI.COLOR_BORDER, highlightcolor=IAInteractGUI.COLOR_ACCENT,
            padx=6, pady=4,
        )
        self.description_edit.grid(row=row, column=1, sticky="ew", pady=(0, 4))
        row += 1
        entry_row("Subject tags", self.subjects_var, "comma-separated")
        # Collections are ADD-ONLY for a normal account (live-verified
        # 2026-12-10: dropping one answers 400 "Not authorized to remove
        # collection(s)"), so the current ones are shown read-only and new
        # ones are picked through the collection lookup.
        collection_row = ttk.Frame(fields, style="Card.TFrame")
        collection_row.columnconfigure(0, weight=1)
        self.collection_label = ttk.Label(
            collection_row, textvariable=self.collection_var, style="Card.TLabel",
            wraplength=int(360 * getattr(self.parent_gui, "_ui_scale", 1.0)), justify="left",
        )
        self.collection_label.grid(row=0, column=0, sticky="w")
        ttk.Button(collection_row, text="Add Collection...", command=self._add_collection).grid(row=0, column=1, padx=(8, 0))
        self.collection_undo_button = ttk.Button(
            collection_row, text="Undo Added", command=self._clear_added_collections, state="disabled",
        )
        self.collection_undo_button.grid(row=0, column=2, padx=(6, 0))
        entry_row("Collection(s)", None,
                  "archive.org lets you add collections your account has rights to; it does not let you remove one",
                  widget=collection_row)
        entry_row("Creator", self.creator_var, "several creators: separate with ;")
        entry_row("Date", self.date_var)
        self.language_combo = ttk.Combobox(
            fields, textvariable=self.language_var, values=[label for label, _code in IA_LANGUAGES],
        )
        entry_row("Language", None, widget=self.language_combo)
        self.license_combo = ttk.Combobox(
            fields, textvariable=self.license_var, values=[label for label, _ in IA_LICENSES],
        )
        entry_row("License", None, widget=self.license_combo)

        custom = ttk.LabelFrame(root, text="Other metadata keys (one row per value)", padding=10,
                                style="Card.TLabelframe")
        custom.pack(fill="both", expand=True, pady=(8, 0))
        canvas = tk.Canvas(custom, bg=IAInteractGUI.COLOR_PANEL, highlightthickness=0, height=140)
        scroll = ttk.Scrollbar(custom, orient="vertical", command=canvas.yview)
        self._custom_rows_frame = ttk.Frame(canvas, style="Card.TFrame")
        self._custom_rows_frame.bind(
            "<Configure>", lambda event: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        window = canvas.create_window((0, 0), window=self._custom_rows_frame, anchor="nw")
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")
        custom_buttons = ttk.Frame(root, style="TFrame")
        custom_buttons.pack(fill="x", pady=(6, 0))
        ttk.Button(custom_buttons, text="Add Row", command=self._add_custom_row).pack(side="left")
        ttk.Label(custom_buttons, text="Clearing a field or a row's value removes that key from the item.",
                  style="MutedCard.TLabel").pack(side="left", padx=(10, 0))

        buttons = ttk.Frame(root, style="TFrame")
        buttons.pack(fill="x", pady=(12, 0))
        self.info_label = ttk.Label(buttons, text="Loading metadata...", style="MutedCard.TLabel")
        self.info_label.pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Open in Browser", command=self._open_in_browser).pack(side="right", padx=(0, 8))
        self.stage_button = ttk.Button(buttons, text="Stage Changes", style="Accent.TButton",
                                       command=self._stage, state="disabled")
        self.stage_button.pack(side="right", padx=(0, 8))

    def _add_custom_row(self, key="", value=""):
        row = ttk.Frame(self._custom_rows_frame, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 3))
        key_edit = ttk.Entry(row, width=22)
        key_edit.configure(font="TkFixedFont")
        key_edit.insert(0, key)
        key_edit.pack(side="left")
        ttk.Label(row, text=" = ", style="MutedCard.TLabel").pack(side="left")
        value_edit = ttk.Entry(row)
        value_edit.insert(0, value)
        value_edit.pack(side="left", fill="x", expand=True)
        record = (row, key_edit, value_edit)
        ttk.Button(row, text="x", width=2, command=lambda: self._remove_custom_row(record)).pack(side="left", padx=(4, 0))
        self._custom_rows.append(record)

    def _remove_custom_row(self, record):
        record[0].destroy()
        if record in self._custom_rows:
            self._custom_rows.remove(record)

    def _set_info(self, text):
        try:
            self.info_label.configure(text=text)
        except tk.TclError:
            pass

    # ---------- collections (add-only) ----------

    def _refresh_collection_label(self):
        current = self._as_list((self._original or {}).get("collection"))
        parts = list(current) + [f"+ {c} (to add)" for c in self._added_collections]
        self.collection_var.set(",  ".join(parts) if parts else "(none)")
        self.collection_undo_button.configure(state="normal" if self._added_collections else "disabled")

    def _add_collection(self):
        if self._original is None:
            return
        picked = CollectionPickerDialog(self.parent_gui, owner=self).show()
        try:
            self.grab_set()   # the picker took the grab: give it back to this dialog
            self.lift()
        except tk.TclError:
            pass
        if not picked:
            return
        current = self._as_list(self._original.get("collection"))
        if picked in current:
            self._set_info(f"'{picked}' is already one of this item's collections.")
            return
        if picked not in self._added_collections:
            self._added_collections.append(picked)
        self._refresh_collection_label()
        self._set_info(f"'{picked}' will be added when you Stage Changes and Apply.")

    def _clear_added_collections(self):
        self._added_collections = []
        self._refresh_collection_label()

    # ---------- value <-> text ----------

    @staticmethod
    def _as_list(value):
        if value is None:
            return []
        if isinstance(value, (list, tuple)):
            return [str(v) for v in value]
        return [str(value)]

    def _display(self, metadata):
        """Text shown per standard field for a metadata dict."""
        def label_for(table, value):
            for entry in table:
                if entry[1] == value and value:
                    return entry[0]
            return value

        collections = [label_for(IA_COLLECTIONS, v) for v in self._as_list(metadata.get("collection"))]
        languages = [label_for(IA_LANGUAGES, v) for v in self._as_list(metadata.get("language"))]
        return {
            "title": "; ".join(self._as_list(metadata.get("title"))),
            "description": "\n".join(self._as_list(metadata.get("description"))),
            "subject": ", ".join(self._as_list(metadata.get("subject"))),
            "collection": ", ".join(collections),
            "creator": "; ".join(self._as_list(metadata.get("creator"))),
            "date": "; ".join(self._as_list(metadata.get("date"))),
            "language": ", ".join(languages),
            "licenseurl": label_for(IA_LICENSES, (self._as_list(metadata.get("licenseurl")) or [""])[0]),
        }

    def _widget_values(self):
        return {
            "title": self.title_var.get().strip(),
            "description": self.description_edit.get("1.0", "end").strip(),
            "subject": self.subjects_var.get().strip(),
            "collection": self.collection_var.get().strip(),
            "creator": self.creator_var.get().strip(),
            "date": self.date_var.get().strip(),
            "language": self.language_var.get().strip(),
            "licenseurl": self.license_var.get().strip(),
        }

    @staticmethod
    def _one_or_list(values):
        return values[0] if len(values) == 1 else values

    def _parse(self, key, text):
        """Typed text -> metadata value ('' / [] means: remove the key)."""
        if key == "subject":
            return [s.strip() for s in re.split(r"[,;]", text) if s.strip()]
        if key == "collection":
            ids = []
            for part in [p.strip() for p in text.split(",") if p.strip()]:
                for label, ident, _mt in IA_COLLECTIONS:
                    if part == label:
                        part = ident
                        break
                ids.append(part)
            return self._one_or_list(ids) if ids else ""
        if key == "creator":
            parts = [p.strip() for p in text.split(";") if p.strip()]
            return self._one_or_list(parts) if parts else ""
        if key == "language":
            codes = [language_to_code(p) for p in text.split(",") if p.strip()]
            return self._one_or_list(codes) if codes else ""
        if key == "licenseurl":
            for label, url in IA_LICENSES:
                if text == label:
                    return url
            return text if text.lower().startswith(("http://", "https://")) else ""
        return text

    # ---------- load / show ----------

    def _load(self):
        identifier = self._identifier
        self._set_info(f"Loading metadata for '{identifier}'...")

        def worker():
            metadata, detail = ia_metadata.read_item_metadata(identifier, proxies=self.parent_gui._proxies())
            try:
                self.after(0, lambda: self._load_done(metadata, detail))
            except (RuntimeError, tk.TclError):
                pass  # dialog closed while loading

        threading.Thread(target=worker, daemon=True).start()

    def _load_done(self, metadata, detail):
        if not self.winfo_exists():
            return
        if metadata is None:
            self._set_info(f"Load failed: {detail}")
            return
        self._show(metadata, metadata)
        self._set_info("Edit the fields, then Stage Changes (sent with Apply).")

    def _show(self, original, shown):
        self._original = dict(original)
        self._initial_display = self._display(original)
        self.mediatype_label.configure(text=f"{original.get('mediatype') or '?'}  (set at creation, cannot be changed)")
        display = self._display(shown)
        self.title_var.set(display["title"])
        self.description_edit.delete("1.0", "end")
        self.description_edit.insert("1.0", display["description"])
        self.subjects_var.set(display["subject"])
        original_collections = self._as_list(original.get("collection"))
        self._added_collections = [
            c for c in self._as_list(shown.get("collection")) if c not in original_collections
        ]
        self._refresh_collection_label()
        self.creator_var.set(display["creator"])
        self.date_var.set(display["date"])
        self.language_var.set(display["language"])
        self.license_var.set(display["licenseurl"])
        for record in list(self._custom_rows):
            self._remove_custom_row(record)
        self._initial_custom = {}
        for key, value in original.items():
            if key in self._STANDARD_KEYS or key in ia_metadata.UNPATCHABLE_KEYS:
                continue
            self._initial_custom[key] = self._as_list(value)
        for key, value in shown.items():
            if key in self._STANDARD_KEYS or key in ia_metadata.UNPATCHABLE_KEYS:
                continue
            for item in self._as_list(value):
                self._add_custom_row(key, item)
        self.stage_button.configure(state="normal")

    # ---------- stage ----------

    def _collect_edited(self):
        original = self._original or {}
        edited = {k: v for k, v in original.items() if k in ia_metadata.UNPATCHABLE_KEYS}
        current = self._widget_values()
        # collections are add-only: the original ones always stay, in order
        original_collections = self._as_list(original.get("collection"))
        added = [c for c in self._added_collections if c not in original_collections]
        if added:
            edited["collection"] = original_collections + added
        elif "collection" in original:
            edited["collection"] = original["collection"]
        for key in self._STANDARD_KEYS:
            if key == "collection":
                continue
            text = current[key]
            if text == self._initial_display.get(key, ""):
                if key in original:
                    edited[key] = original[key]  # untouched: exact original value
                continue
            value = self._parse(key, text)
            if value not in ("", [], None):
                edited[key] = value
        grouped = {}
        for _row, key_edit, value_edit in self._custom_rows:
            key = key_edit.get().strip()
            value = value_edit.get().strip()
            if key and value:
                grouped.setdefault(key, []).append(value)
        for key, values in grouped.items():
            if key in self._STANDARD_KEYS or key in ia_metadata.UNPATCHABLE_KEYS:
                continue
            if values == self._initial_custom.get(key):
                edited[key] = original[key]  # untouched: exact original value
            else:
                edited[key] = self._one_or_list(values)
        return edited

    def _stage(self):
        if self._original is None:
            return
        edited = self._collect_edited()
        if not edited.get("title"):
            messagebox.showerror("Edit Metadata", "The title cannot be empty.", parent=self)
            return
        operations = ia_metadata.diff_metadata_changes(self._original, edited)
        plan = self.plan
        if not operations:
            if plan is not None:
                plan.set_metadata([])
            self.parent_gui._refresh_edit_panel()
            self._set_info("No changes compared with the item - nothing staged.")
            return
        keys = []
        for op in operations:
            key = op["path"][1:].replace("~1", "/").replace("~0", "~")
            if key not in keys:
                keys.append(key)
        summary = f"{len(keys)} field change(s): " + ", ".join(keys[:6]) + ("..." if len(keys) > 6 else "")
        if plan is not None:
            plan.set_metadata(operations, summary, original=self._original, edited=edited)
            self.parent_gui._refresh_edit_panel()
            self.parent_gui.append_status(f"Staged metadata edit for '{self._identifier}': {summary}.")
        self.destroy()

    def _open_in_browser(self):
        try:
            webbrowser.open(f"https://archive.org/details/{self._identifier}")
        except Exception as exc:
            messagebox.showerror("Browser", f"Failed to open browser: {exc}", parent=self)


class AccountManagerDialog(_SafeToplevel):
    """Dialog to add/edit/remove saved S3 profiles, and (in switch mode) pick one to use."""

    def __init__(self, parent, store, on_change=None, mode="manage", switch_callback=None):
        super().__init__(parent)
        self.store = store
        self.on_change = on_change
        self.mode = mode
        self.switch_callback = switch_callback
        self.selected_name = None

        scale = getattr(parent, "_ui_scale", 1.0)
        self.title("Account Manager")
        self.geometry(f"{int(660 * scale)}x{int(470 * scale)}")
        self.minsize(int(580 * scale), int(400 * scale))
        self.configure(bg=IAInteractGUI.COLOR_BG)
        self.transient(parent)

        self.name_var = tk.StringVar()
        self.access_var = tk.StringVar()
        self.secret_var = tk.StringVar()
        self.screenname_var = tk.StringVar()
        self.notes_var = tk.StringVar()
        self.show_secret_var = tk.BooleanVar(value=False)

        self._build_ui()
        self._refresh_list()
        parent.center_dialog(self)
        try:
            self.wait_visibility()
        except tk.TclError:
            pass
        try:
            self.grab_set()
        except tk.TclError:
            pass
        try:
            self.focus_set()
        except tk.TclError:
            pass

    def _build_ui(self):
        root = ttk.Frame(self, padding=12, style="TFrame")
        root.pack(fill="both", expand=True)

        list_frame = ttk.LabelFrame(root, text="Saved Profiles", padding=8, style="Card.TLabelframe")
        list_frame.pack(fill="both", expand=True)
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)

        self.profile_listbox = tk.Listbox(list_frame, height=8, activestyle="none")
        self._apply_listbox_theme(self.profile_listbox)
        list_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.profile_listbox.yview)
        self.profile_listbox.configure(yscrollcommand=list_scroll.set)
        self.profile_listbox.grid(row=0, column=0, sticky="nsew")
        list_scroll.grid(row=0, column=1, sticky="ns")
        self.profile_listbox.bind("<<ListboxSelect>>", self._on_list_select)
        self.profile_listbox.bind("<Double-Button-1>", self._on_list_double)

        form_frame = ttk.LabelFrame(root, text="Profile Details", padding=8, style="Card.TLabelframe")
        form_frame.pack(fill="x", pady=(8, 0))
        form_frame.columnconfigure(1, weight=1)

        ttk.Label(form_frame, text="Profile name", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(form_frame, textvariable=self.name_var).grid(row=0, column=1, columnspan=2, sticky="ew", pady=(0, 6))

        ttk.Label(form_frame, text="S3 access key", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(form_frame, textvariable=self.access_var).grid(row=1, column=1, columnspan=2, sticky="ew", pady=(0, 6))

        ttk.Label(form_frame, text="S3 secret key", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=(0, 6))
        self._secret_entry = ttk.Entry(form_frame, textvariable=self.secret_var, show="*")
        self._secret_entry.grid(row=2, column=1, sticky="ew", pady=(0, 6))
        ttk.Checkbutton(form_frame, text="Show", variable=self.show_secret_var, command=self._toggle_secret, style="Card.TCheckbutton").grid(
            row=2, column=2, padx=(8, 0), pady=(0, 6)
        )

        ttk.Label(form_frame, text="IA screenname (optional)", style="Card.TLabel").grid(row=3, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(form_frame, textvariable=self.screenname_var).grid(row=3, column=1, columnspan=2, sticky="ew", pady=(0, 6))

        ttk.Label(form_frame, text="Notes", style="Card.TLabel").grid(row=4, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(form_frame, textvariable=self.notes_var).grid(row=4, column=1, columnspan=2, sticky="ew", pady=(0, 6))

        button_frame = ttk.Frame(root, style="TFrame")
        button_frame.pack(fill="x", pady=(8, 0))
        ttk.Button(button_frame, text="Add", command=self._add).pack(side="left")
        ttk.Button(button_frame, text="Update", command=self._update).pack(side="left", padx=8)
        ttk.Button(button_frame, text="Remove", command=self._remove).pack(side="left")
        if self.mode == "switch" and self.switch_callback is not None:
            ttk.Button(button_frame, text="Use", command=self._use, style="Accent.TButton").pack(side="right")
        ttk.Button(button_frame, text="Close", command=self._close).pack(side="right")

    @staticmethod
    def _apply_listbox_theme(widget):
        widget.configure(
            bg=IAInteractGUI.COLOR_ENTRY,
            fg=IAInteractGUI.COLOR_TEXT,
            selectbackground=IAInteractGUI.COLOR_ACCENT_ACTIVE,
            selectforeground=IAInteractGUI.COLOR_ENTRY,
            highlightthickness=1,
            highlightbackground=IAInteractGUI.COLOR_BORDER,
            highlightcolor=IAInteractGUI.COLOR_ACCENT,
            borderwidth=0,
            relief="flat",
        )

    def _toggle_secret(self):
        self._secret_entry.configure(show="" if self.show_secret_var.get() else "*")

    def _refresh_list(self):
        self.profile_listbox.delete(0, "end")
        try:
            names = self.store.list_names()
        except Exception:
            names = []
        for name in names:
            self.profile_listbox.insert("end", name)

    def _notify_change(self):
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:
                pass

    def _on_list_select(self, event=None):
        selection = self.profile_listbox.curselection()
        if not selection:
            return
        name = self.profile_listbox.get(selection[0])
        self.selected_name = name
        try:
            profile = self.store.get_profile(name)
        except Exception:
            profile = None
        if profile:
            self.name_var.set(profile.get("name", ""))
            self.access_var.set(profile.get("access_key", ""))
            self.secret_var.set(profile.get("secret_key", ""))
            self.screenname_var.set(profile.get("screenname", ""))
            self.notes_var.set(profile.get("notes", ""))

    def _on_list_double(self, event=None):
        if self.mode == "switch" and self.switch_callback is not None:
            self._use()

    def _clear_form(self):
        self.name_var.set("")
        self.access_var.set("")
        self.secret_var.set("")
        self.screenname_var.set("")
        self.notes_var.set("")
        self.selected_name = None

    def _add(self):
        name = self.name_var.get().strip()
        access = self.access_var.get().strip()
        secret = self.secret_var.get().strip()
        notes = self.notes_var.get().strip()
        screenname = self.screenname_var.get().strip()
        if not name or not access or not secret:
            messagebox.showerror("Missing fields", "Profile name, access key, and secret key are required.")
            return
        try:
            self.store.add_profile(name, access, secret, notes, screenname=screenname)
        except Exception as exc:
            messagebox.showerror("Add failed", str(exc))
            return
        self._refresh_list()
        self._notify_change()
        self._clear_form()
        self._log(f"Added profile '{name}'.")

    def _update(self):
        if not self.selected_name:
            messagebox.showerror("No selection", "Select a profile from the list to update.")
            return
        name = self.name_var.get().strip()
        access = self.access_var.get().strip()
        secret = self.secret_var.get().strip()
        notes = self.notes_var.get().strip()
        screenname = self.screenname_var.get().strip()
        if not name or not access or not secret:
            messagebox.showerror("Missing fields", "Profile name, access key, and secret key are required.")
            return
        rename = name if name != self.selected_name else None
        try:
            self.store.update_profile(
                self.selected_name,
                access_key=access,
                secret_key=secret,
                notes=notes,
                screenname=screenname,
                rename=rename,
            )
        except Exception as exc:
            messagebox.showerror("Update failed", str(exc))
            return
        self.selected_name = name
        self._refresh_list()
        self._notify_change()
        self._log(f"Updated profile '{name}'.")

    def _remove(self):
        selection = self.profile_listbox.curselection()
        if not selection:
            messagebox.showerror("No selection", "Select a profile from the list to remove.")
            return
        name = self.profile_listbox.get(selection[0])
        if not messagebox.askyesno("Remove profile", f"Remove profile '{name}'? This cannot be undone."):
            return
        try:
            self.store.remove_profile(name)
        except Exception as exc:
            messagebox.showerror("Remove failed", str(exc))
            return
        if self.selected_name == name:
            self._clear_form()
        self._refresh_list()
        self._notify_change()
        self._log(f"Removed profile '{name}'.")

    def _use(self):
        selection = self.profile_listbox.curselection()
        name = None
        if selection:
            name = self.profile_listbox.get(selection[0])
        elif self.selected_name:
            name = self.selected_name
        if not name:
            messagebox.showerror("No selection", "Select a profile to use.")
            return
        if self.switch_callback is None:
            return
        try:
            ok = self.switch_callback(name)
        except Exception as exc:
            messagebox.showerror("Switch failed", str(exc))
            return
        if ok:
            self.destroy()

    def _close(self):
        self.destroy()

    def _log(self, message):
        parent = self.master
        if isinstance(parent, IAInteractGUI):
            parent.append_status(message)


class RepositoriesDialog(_SafeToplevel):
    """Account profile page: lists every repository (item) uploaded by an account.

    Uses archive.org's public search API (no credentials required): items are
    looked up via both the screenname (_uploader_screenname) and user-item
    (_uploader_useritem) forms and merged, so all uploads are listed no matter
    which uploader field they carry. One or more screennames can be entered
    (comma separated; @names and profile URLs are parsed too), and items the
    account saved (favorites) can be included. Selecting a repository loads it
    straight into the main window.
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.parent_gui = parent
        self.title("My Repositories")
        scale = getattr(parent, "_ui_scale", 1.0)
        self.geometry(f"{int(780 * scale)}x{int(560 * scale)}")
        self.minsize(int(620 * scale), int(440 * scale))
        self.configure(bg=IAInteractGUI.COLOR_BG)
        self.transient(parent)

        self.repositories = []  # list of {"identifier", "title"}
        self.filtered = []
        self._fetch_running = False

        self.screenname_var = tk.StringVar(value=self._initial_screenname())
        self.filter_var = tk.StringVar()
        self.include_favorites_var = tk.BooleanVar(value=True)
        self.info_var = tk.StringVar(
            value="Enter one or more archive.org screennames (case-sensitive) and click Load."
        )

        self._build_ui()
        parent.center_dialog(self)
        try:
            self.wait_visibility()
        except tk.TclError:
            pass
        try:
            self.grab_set()
        except tk.TclError:
            pass
        try:
            self.focus_set()
        except tk.TclError:
            pass
        if self.screenname_var.get():
            self.after(150, self._start_fetch)

    def _initial_screenname(self):
        gui = self.parent_gui
        if gui.account_store is not None and gui.current_profile:
            try:
                profile = gui.account_store.get_profile(gui.current_profile)
            except Exception:
                profile = None
            if profile:
                return (profile.get("screenname") or "").strip()
        return ""

    def _build_ui(self):
        root = ttk.Frame(self, padding=12, style="TFrame")
        root.pack(fill="both", expand=True)

        header = f"Account Repositories — {self.parent_gui.current_profile or 'Manual (no profile)'}"
        ttk.Label(root, text=header, style="Header.TLabel").pack(anchor="w")
        ttk.Label(
            root,
            text="Every archive.org item uploaded by these accounts. Enter one or more "
            "screennames (comma separated, case-sensitive); profile URLs also work.",
            style="Muted.TLabel",
            wraplength=int(740 * getattr(self.parent_gui, "_ui_scale", 1.0)),
            justify="left",
        ).pack(anchor="w", fill="x", pady=(2, 8))

        name_row = ttk.Frame(root, style="TFrame")
        name_row.pack(fill="x", pady=(0, 6))
        ttk.Label(name_row, text="IA screenname(s)", style="TLabel").pack(side="left")
        ttk.Entry(name_row, textvariable=self.screenname_var).pack(
            side="left", fill="x", expand=True, padx=8
        )
        self.load_button = ttk.Button(
            name_row, text="Load", command=self._start_fetch, style="Accent.TButton"
        )
        self.load_button.pack(side="left")
        ttk.Checkbutton(
            name_row, text="Include saved items", variable=self.include_favorites_var
        ).pack(side="left", padx=(8, 0))

        filter_row = ttk.Frame(root, style="TFrame")
        filter_row.pack(fill="x", pady=(0, 6))
        ttk.Label(filter_row, text="Filter", style="TLabel").pack(side="left")
        ttk.Entry(filter_row, textvariable=self.filter_var).pack(
            side="left", fill="x", expand=True, padx=8
        )
        self.filter_var.trace_add("write", lambda *_: self._apply_filter())

        list_frame = ttk.Frame(root, style="Card.TFrame")
        list_frame.pack(fill="both", expand=True)
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)

        self.repo_listbox = tk.Listbox(
            list_frame, selectmode=tk.EXTENDED, activestyle="none", exportselection=False
        )
        AccountManagerDialog._apply_listbox_theme(self.repo_listbox)
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.repo_listbox.yview)
        self.repo_listbox.configure(yscrollcommand=scroll.set)
        self.repo_listbox.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.repo_listbox.bind("<Double-Button-1>", lambda event: self._use_selected())

        ttk.Label(root, textvariable=self.info_var, style="Muted.TLabel").pack(
            anchor="w", fill="x", pady=(6, 0)
        )

        buttons = ttk.Frame(root, style="TFrame")
        buttons.pack(fill="x", pady=(8, 0))
        self.use_button = ttk.Button(
            buttons, text="Use Selected", command=self._use_selected, style="Accent.TButton"
        )
        self.use_button.pack(side="left")
        ttk.Button(buttons, text="Open in Browser", command=self._open_in_browser).pack(
            side="left", padx=8
        )
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side="right")

    def _start_fetch(self):
        names = parse_screennames(self.screenname_var.get())
        if not names:
            self.info_var.set("Enter at least one archive.org screenname (case-sensitive).")
            return
        if self._fetch_running:
            return
        names_label = ", ".join(names)
        include_favorites = self.include_favorites_var.get()
        self._fetch_running = True
        self.load_button.configure(state="disabled")
        self.use_button.configure(state="disabled")
        self.info_var.set(f"Loading repositories for '{names_label}'...")
        self.repositories = []
        self._apply_filter()

        # Shared fetch logic (both uploader forms per name, union, lowercase
        # retry, optional favorites) lives in fetch_account_repositories().
        def worker():
            items, error = fetch_account_repositories(names, include_favorites)
            self.after(0, lambda: self._fetch_done(names_label, items, error))

        threading.Thread(target=worker, daemon=True).start()

    def _fetch_done(self, names_label, items, error):
        self._fetch_running = False
        self.load_button.configure(state="normal")
        self.use_button.configure(state="normal")
        if error:
            self.info_var.set(f"Failed: {error}")
            self.parent_gui.append_status(f"Repository listing failed: {error}")
            return
        self.repositories = items
        self._apply_filter()
        if items:
            uploads = sum(1 for item in items if not item.get("saved"))
            saved = len(items) - uploads
            summary = f"{len(items)} repositories found for '{names_label}'"
            if saved:
                summary += f" ({uploads} uploaded, {saved} saved)"
            self.info_var.set(summary + ".")
            self.parent_gui.append_status(f"Account repositories: {summary}.")
            self._save_screenname_to_profile(names_label)
        else:
            self.info_var.set(
                f"No repositories found for '{names_label}'. Check the screenname(s) - they "
                "are case-sensitive and must match the name in the archive.org profile URL "
                "(archive.org/details/@name). Separate multiple names with commas."
            )

    def _save_screenname_to_profile(self, screenname):
        gui = self.parent_gui
        if gui.account_store is None or not gui.current_profile:
            return
        try:
            profile = gui.account_store.get_profile(gui.current_profile)
        except Exception:
            return
        if not profile or (profile.get("screenname") or "") == screenname:
            return
        try:
            gui.account_store.update_profile(gui.current_profile, screenname=screenname)
            gui.append_status(
                f"Saved IA screenname '{screenname}' to profile '{gui.current_profile}'."
            )
            gui.refresh_account_repositories()
        except Exception:
            pass

    def _apply_filter(self):
        term = self.filter_var.get().strip().lower()
        if term:
            self.filtered = [
                item
                for item in self.repositories
                if term in item["identifier"].lower()
                or term in (item["title"] or "").lower()
            ]
        else:
            self.filtered = list(self.repositories)
        self.repo_listbox.delete(0, "end")
        for item in self.filtered:
            title = item["title"] or ""
            line = f"{item['identifier']}    {title}" if title else item["identifier"]
            if item.get("saved"):
                line += "  [saved]"
            self.repo_listbox.insert("end", line)

    def _selected_repository(self):
        selection = self.repo_listbox.curselection()
        if not selection:
            return None
        index = selection[0]
        if 0 <= index < len(self.filtered):
            return self.filtered[index]
        return None

    def _use_selected(self):
        item = self._selected_repository()
        if not item:
            self.info_var.set("Select a repository from the list first.")
            return
        identifier = item["identifier"]
        gui = self.parent_gui
        gui.repo_var.set(identifier)
        gui.append_status(
            f"Repository '{identifier}' selected from account list; loading files..."
        )
        gui.load_repository_files()
        self.destroy()

    def _open_in_browser(self):
        item = self._selected_repository()
        if not item:
            self.info_var.set("Select a repository from the list first.")
            return
        try:
            webbrowser.open(f"https://archive.org/details/{item['identifier']}")
        except Exception as exc:
            messagebox.showerror("Browser", f"Failed to open browser:\n{exc}")


class UpdateDialog(_SafeToplevel):
    """Dialog showing update status with Check Now / Download Latest / Close.

    Opens with the cached last-check state, then kicks a fresh check if there
    is no cached result yet. Mirrors MISRC-GUI's version-info update row.
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.parent = parent
        scale = getattr(parent, "_ui_scale", 1.0)
        self.title("Check for Updates")
        self.geometry(f"{int(560 * scale)}x{int(300 * scale)}")
        self.minsize(int(460 * scale), int(260 * scale))
        self._notes_loading = False
        self.configure(bg=IAInteractGUI.COLOR_BG)
        self.transient(parent)

        self._latest_tag = None

        self.body = ttk.Frame(self, padding=16, style="TFrame")
        self.body.pack(fill="both", expand=True)

        ttk.Label(self.body, text="Check for Updates", style="Header.TLabel").pack(anchor="w")
        ttk.Label(self.body, text=f"Installed version: v{__version__}", style="Card.TLabel").pack(anchor="w", pady=(4, 8))

        self.status_label = ttk.Label(self.body, text="", style="Card.TLabel", wraplength=420, justify="left")
        self.status_label.pack(anchor="w", fill="x", expand=True)

        buttons = ttk.Frame(self.body, style="TFrame")
        buttons.pack(fill="x", pady=(12, 0))
        self.check_button = ttk.Button(buttons, text="Check Now", command=self._check_now, style="Accent.TButton")
        self.check_button.pack(side="left")
        self.download_button = ttk.Button(buttons, text="Download Latest", command=self._download_latest, state="disabled")
        self.download_button.pack(side="left", padx=8)
        ttk.Button(buttons, text="Close", command=self._close).pack(side="right")

        self._show_cached_state()
        # Auto-check on open only if we have no cached result yet.
        parent_store = parent.update_store if isinstance(parent, IAInteractGUI) else None
        if ia_update is None or parent_store is None or not parent_store.get_last_release_tag():
            self.after(100, self._check_now)

        if isinstance(parent, IAInteractGUI):
            parent.center_dialog(self)
        try:
            self.wait_visibility()
        except tk.TclError:
            pass
        try:
            self.grab_set()
        except tk.TclError:
            pass
        try:
            self.focus_set()
        except tk.TclError:
            pass

    def _show_cached_state(self):
        parent = self.parent
        if ia_update is None or not isinstance(parent, IAInteractGUI) or parent.update_store is None:
            self.status_label.configure(text="Update checker unavailable.")
            return
        tag = parent.update_store.get_last_release_tag()
        if not tag:
            self.status_label.configure(text="Not checked yet. Click \"Check Now\".")
            return
        self._latest_tag = tag
        cmp = ia_update.compare_versions(__version__, tag)
        if cmp < 0:
            self.status_label.configure(text=f"Update available: {tag}\n(installed v{__version__}).")
            self.download_button.configure(state="normal")
            self._load_release_notes(tag)  # pull the release notes in
        elif cmp == 0:
            self.status_label.configure(text=f"You are up to date (latest {tag}).")
            self.download_button.configure(state="disabled")
        else:
            self.status_label.configure(text=f"Running a newer build than the latest release ({tag}).")
            self.download_button.configure(state="disabled")

    def _check_now(self):
        parent = self.parent
        if not isinstance(parent, IAInteractGUI):
            return
        self.check_button.configure(state="disabled")
        self.download_button.configure(state="disabled")
        self.status_label.configure(text="Checking for updates...")
        parent._run_update_check(manual=True, on_result=self._apply_result)

    def _load_release_notes(self, tag):
        """Pull the new release's notes from GitHub and show them in-page."""
        parent = self.parent
        if ia_update is None or not isinstance(parent, IAInteractGUI) or self._notes_loading:
            return
        self._notes_loading = True
        proxies = parent._proxies() if hasattr(parent, "_proxies") else None

        def worker():
            info, error = ia_update.fetch_release_notes(tag, proxies=proxies)
            try:
                self.after(0, lambda: self._show_release_notes(info, error))
            except RuntimeError:
                pass  # dialog/app closed while fetching

        threading.Thread(target=worker, daemon=True).start()

    def _show_release_notes(self, info, error):
        self._notes_loading = False
        if not self.winfo_exists():
            return
        if error:
            note = f"(Release notes could not be loaded: {error})"
        else:
            note = (info or {}).get("body") or "(No release notes were published for this release.)"
        if getattr(self, "notes_text", None) is None:
            self.notes_header = ttk.Label(self.body, text="", style="Header.TLabel")
            self.notes_header.pack(anchor="w", pady=(12, 4))
            notes_frame = ttk.Frame(self.body, style="TFrame")
            notes_frame.pack(fill="both", expand=True)
            notes_frame.columnconfigure(0, weight=1)
            notes_frame.rowconfigure(0, weight=1)
            self.notes_text = tk.Text(
                notes_frame, height=12, wrap="word", padx=8, pady=6,
                bg=IAInteractGUI.COLOR_ENTRY, fg=IAInteractGUI.COLOR_TEXT,
                insertbackground=IAInteractGUI.COLOR_TEXT, relief="flat",
                highlightthickness=1, highlightbackground=IAInteractGUI.COLOR_BORDER,
            )
            self.notes_text.grid(row=0, column=0, sticky="nsew")
            notes_scroll = ttk.Scrollbar(notes_frame, orient="vertical", command=self.notes_text.yview)
            self.notes_text.configure(yscrollcommand=notes_scroll.set)
            notes_scroll.grid(row=0, column=1, sticky="ns")
            self.geometry(f"{int(560 * self._ui_scale_dialog())}x{int(620 * self._ui_scale_dialog())}")
        self.notes_header.configure(text=f"What's new in {(info or {}).get('tag', '')}")
        self.notes_text.configure(state="normal")
        self.notes_text.delete("1.0", "end")
        self.notes_text.insert("1.0", note)
        self.notes_text.configure(state="disabled")

    def _ui_scale_dialog(self):
        return getattr(self.parent, "_ui_scale", 1.0) if isinstance(self.parent, IAInteractGUI) else 1.0

    def _apply_result(self, result):
        self.check_button.configure(state="normal")
        if not result.get("ok"):
            self.status_label.configure(text=f"Update check failed:\n{result.get('error') or 'unknown error'}")
            self.download_button.configure(state="disabled")
            return
        tag = result.get("tag") or ""
        self._latest_tag = tag or self._latest_tag
        if result.get("available"):
            self.status_label.configure(text=f"Update available: {tag}\n(installed v{__version__}).")
            self.download_button.configure(state="normal")
            self._load_release_notes(tag)
        elif result.get("cmp") == 0:
            self.status_label.configure(text=f"You are up to date (latest {tag}).")
            self.download_button.configure(state="disabled")
        else:
            self.status_label.configure(text=f"Running a newer build than the latest release ({tag}).")
            self.download_button.configure(state="disabled")

    def _download_latest(self):
        tag = self._latest_tag
        url = None
        if tag and ia_update is not None:
            url = ia_update.build_release_asset_url(tag)
        if not url:
            url = ia_update.RELEASES_LATEST_URL if ia_update is not None else None
        if not url:
            messagebox.showerror("Download", "No download URL available for this platform.")
            return
        try:
            webbrowser.open(url)
        except Exception as exc:
            messagebox.showerror("Download", f"Failed to open browser:\n{exc}")

    def _close(self):
        self.destroy()


def main():
    app = IAInteractGUI()
    app.mainloop()


if __name__ == "__main__":
    main()
