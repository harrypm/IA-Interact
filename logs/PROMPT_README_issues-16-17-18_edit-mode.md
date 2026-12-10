# Session: issues #16 / #17 / #18 + staged "Edit mode" (2026-11-17)

Agent: Claude Code (Opus 5.5). Working copy: `C:\Users\Harry\IA-Interact` (main @ b139ca8 = v1.2.1,
in sync with origin; the `F:\...\Github Atom Editing\IA-Interact` checkout is stale @ dfab380 - not used).

## Input

> Lets work on fixing and improving IA interact https://github.com/harrypm/IA-Interact/issues
> also need a proper "edit repo mode"

User decisions (asked up front):
- Edit repo mode = **Staged edit mode**: an Edit mode toggle on Repository Files. Off = read-only
  browse/download. On = Rename / Move / Delete / Replace with local file / Upload into folder /
  New folder + Edit Metadata; edits queue in a Pending changes list, one Apply button sends them.
- Live tests: **yes**, one throwaway item in `test_collection` (auto-deleted after 30 days).

## Open issues at start

| # | Title | By |
|---|---|---|
| 18 | [Bug] Issues with the new .txt log upload functionality | gabrielwoj |
| 17 | Move Upload/Download buttons to far right | godzfire |
| 16 | More intuitive way of being able to overwrite existing files | godzfire |

## Pre-existing uncommitted work found (not mine, no log entry)

Nov 10 edits to `ia_interact_gui.py`, `ia_metadata.py`, `ia-interact.py` (~600 lines):
metadata-only `EditRepositoryDialog`, `read_item_metadata` / `diff_metadata_changes` /
`patch_item_metadata`, explicit `mediatype` + MARC21 language codes on Create.
Saved before any change as a restore patch:
`C:\Users\Harry\Documents\futo-notes\AI Notebook\restore-points\IA-Interact_b139ca8_uncommitted-edit-dialog_2026-11-17.patch`

## #18 root cause (from code)

1. `Skip existing` only consults the public `/metadata/<id>` file list. archive.org does not
   list a file until its task finishes, so freshly uploaded files look absent and get re-uploaded.
2. The `.txt` log was write-only: never read back for the skip decision.
3. Lines were buffered in memory and appended once at the END of the run - a crash/power cut loses them.
4. FAILED lines were mixed in with no rule for how they count.

## Environment

- Python for tests/build: `C:\Users\Harry\AppData\Local\Programs\Python\Python312\python.exe`
  (3.12.10, requests 2.34.2, tkinterdnd2, PyInstaller 6.22.2). msys64 pythons lack `requests`.
- Settings: `~/.config/ia-interact/settings.json` (has an unused `log_directory` key).

## Live archive.org findings (test item `ia-interact-probe-20261117-143254`, test_collection)

Probe script: scratchpad `ia_live_probe.py`; raw results in `probe-results.jsonl`.

| Probe | Result (hard data) |
|---|---|
| 3x S3 PUT (`x-archive-meta-collection/mediatype/title` headers on the first) | 200 `Ok`; `ETag` = `"<md5 of body>"` exactly (e.g. `7f3d153a...e06` for `hello one\n`) |
| `/metadata/<id>` right after the 3 PUTs | item reported as NOT existing, 0 files; tasks summary `queued: 4` |
| Listing lag | 3 files visible ~60 s after the uploads returned; 4 system files ~70 s later |
| Tasks API `services/tasks.php?identifier=..&summary=1` | anonymous = 401; `Authorization: LOW key:secret` = 200 `{queued,running,error,paused}` |
| File `source` field | `_files.xml`, `_meta.xml`, `_meta.sqlite` report `source: original` (!); only `_archive.torrent` reports `metadata` -> system files must be protected BY NAME |
| Metadata patch title + subject list | 200 `success`, task id returned |
| Metadata patch `replace /mediatype` | **400 `Not authorized to update mediatype`** -> the uncommitted Create change (mediatype inside the patch) would fail the whole all-or-nothing write = #9 regression. mediatype must go as `x-archive-meta-mediatype` on the first upload |
| S3 copy / delete / overwrite at 14:57 | **503 `SlowDown` - `total_tasks_queued exceeds global_limit`** (archive.org-wide overload). Error XML must be surfaced to the user; retry later |
| `GET s3.us.archive.org?check_limit=1&accesskey=..&bucket=..` (23:31) | `over_limit: 1`, `total_tasks_queued 12047 > total_global_limit 11999`, our account had 1 queued -> site-wide rationing, not us |
| Overwrite PUT + `x-archive-keep-old-version: 1` (23:31) | 200, ETag = new md5; old content listed as `history/files/root.txt.~1~` (md5 = original) |
| Copy (`x-amz-copy-source: /<id>/folder%20a/t1.txt`, metadata-directive COPY) 23:36 | 200 |
| Delete + `x-archive-cascade-delete: 1` 23:36 | 204; task args show it also removed `folder a/t1.txt_meta.txt` |
| Copy of a file uploaded 1 s earlier (23:51) | **400 `InvalidArgument` - copy-source refers to missing object** -> S3 copies only PROCESSED files: Edit mode locks "processing" files; name swaps (temp-name hop) refused at staging |
| Probe item task queue | red `book_op.php VirusCheck` (archive.org's own) blocked the item's later tasks for 35+ min - archive.org side |

### Live end-to-end with the real GUI code (`scratchpad/live_gui_e2e.py`, new item `ia-interact-e2e-20261118-001205`)

| Phase | Result |
|---|---|
| Create via `_start_create_repository` (mediatype `texts`) | done in 62 s; both uploads "MD5 verified by archive.org"; metadata: mediatype **texts** (header path works), title, subject list, collection `[test_collection, community]`, description all landed |
| Immediate re-upload, Skip existing (#18) | "Skipped (upload log: uploaded 00:12; archive.org may still be processing it)" x2; "0/2 uploaded, 2 skipped (already on item; 2 known from the upload log)"; log = 2 lines with size + ETag md5 + local path |
| Edit mode Apply: rename in `sub dir/`, replace `a.txt`, upload `added/new file.txt`, description patch | 4/4 applied in 37 s, nothing left pending |
| Listing after 248 s | `sub dir/b renamed.txt` md5 = original b; `a.txt` md5 = replacement; `history/files/a.txt.~1~` + `history/files/sub dir/b.txt.~1~` backups; description updated |
| Cleanup | 10 S3 deletes (cascade, no backups) on both test items -> all 204 |

## Work log

- New `ia_upload_log.py` (#18): per-file append + flush + fsync; read back by Skip existing;
  only `uploaded` counts; last line per item+path wins; size + mtime / MD5 match; ETag MD5 recorded;
  legacy v1.2.x lines understood.
- New `ia_edit_plan.py` (staged Edit mode model): projection, compose/undo, safe step ordering
  (deletes -> dependency-ordered moves -> replaces -> uploads -> metadata). Name cycles (swaps)
  refused at staging with two-round advice (live: S3 cannot copy unprocessed files). System files
  protected BY NAME (live: `_files.xml`/`_meta.xml`/`_meta.sqlite` report source "original").
- New `ia_s3.py`: object URLs, copy-source form, creation headers (mediatype/collection on the first
  upload, uri()-encoding for non-ASCII), S3 XML error parsing, SlowDown detection (XML Code only),
  `check_limit`, longer SlowDown backoff (30-120 s).
- `ia_metadata.py`: unpatchable keys + `curation`/`collection_added`; `write_item_metadata` strips
  them (a mediatype in the patch failed the whole write); rejection reason from the JSON body;
  `read_task_summary`.
- `ia-interact.py` (CLI create): creation headers on first upload; '/' paths + URL quoting on Windows.
- GUI (`ia_interact_gui.py`):
  - #17: Upload / Download are the last two controls on row 0 (after Derive, Skip existing).
  - #16: full-width **Upload to** row + "Item root" + live "Files land at: item/folder/file" preview;
    right-click repo folder -> Upload Into This Folder / Copy Repository Path; upload preflight lists
    files that would REPLACE different files -> Replace / Skip / Cancel dialog (keep-backups toggle).
  - #18: ledger skip + per-file logging (uploads + create), MD5 streamed while uploading and checked
    against the ETag; `cancelled` status; Window menu: Open Upload Log, Keep backups (history/).
  - Edit mode: toggle (top-bar Edit Repository / Repository Files checkbox / right-click), projected
    tree with coloured annotations, Pending changes panel (Undo / Discard / Apply N), Apply review
    dialog, apply worker (delete cascade, copy+delete moves, uploads, metadata), "processing" overlay
    until the listing catches up (30 s auto-refresh), task summary + rationing line, F2 / Del keys,
    guards on repo switch / leaving edit mode / closing the window.
  - Browse mode is read-only (old right-click Delete/Move removed; they live in Edit mode now).
  - EditRepositoryDialog rewritten as the staged metadata editor: untouched fields keep their exact
    original value (2-entry collection list survives), list values = one row per value.
  - **Deadlock fix**: `_SafeToplevel` releases a dialog's Tk variables on the main thread at destroy.
    faulthandler dump proved: main thread blocked in `Thread.start()` while the new thread ran GC ->
    `tkinter.Variable.__del__` -> Tcl call needing the main thread. Hit 3 of ~14 suite runs before,
    0 of 8 after. Production-relevant (the app starts threads from the main thread constantly).
- Tests: `tests/test_upload_log.py`, `tests/test_edit_plan.py`, `tests/test_gui_edit_mode.py`
  (headless GUI vs in-memory fake archive.org with the live-verified lag semantics): **56 tests, OK**
  (8 consecutive runs with a faulthandler stall detector). Existing `tests/gui_loadtest.py` 3/3 PASS.
- CI: `build-binaries.yml` runs the suite before building (xvfb-run on Linux). Not yet run on GitHub.
- Docs: README (features, GUI flow, sections 11 Edit Mode + 12 Upload Log), RELEASE_NOTES "New in",
  dev-notes/FEATURE-PARITY.md.
- Build: `dist\ia-interact.exe` rebuilt 2026-11-18 00:20 (new modules confirmed in PYZ-00.toc).

## Round 2 (2026-12-10): cleanup pass, issues #19 / #20 / #21 + #9 reopened

> look at bugs and issues on the GH repo, lets do a cleanup pass for IA interaction

State at start: everything from round 1 still uncommitted (main = b139ca8). New issues by godzfire
(2026-12-08), screenshots read:

| # | Report | Root cause (from screenshot + code) | Fix |
|---|---|---|---|
| 20 | Retries setting ignored | failure was `503 Slow Down` (rationing); 2/4/8/16 s backoff used all 5 retries in ~30 s; retries only showed on the progress line | SlowDown waits (30-120 s) no longer count against Retries (own cap `SLOWDOWN_MAX_WAITS` = 40); every retry also written to Status |
| 9 (comment) | metadata still blank in 1.2.1 | status line "255/263 files uploaded; metadata not submitted" - any failed file skipped the metadata write | all header-safe metadata goes as `x-archive-meta-*` on the FIRST upload (`ia_s3.split_creation_metadata`, 6000-byte budget, rest patched with 6 tries); incomplete create now reports "created, only N/M files" |
| 21 | no way to delete files/folders | old right-click Delete was undiscoverable | Edit mode + visible **Delete Selected / Rename... / Move...** buttons |
| 19 | Mac app version 0.0.0 | PyInstaller default Info.plist | workflow: `plutil -replace` both version keys from version.py, ad-hoc `codesign --force --deep`, verify. Not yet run on a Mac runner |

Live check (item `ia-interact-hdr-20261210-051800`, test_collection): ONE upload with 12 meta headers
(numbered subject x3, uri()-encoded 2-line non-ASCII description, `external--id`) -> metadata read
back 23 s later: all 10 fields match exactly. Probe file deleted (204).

Tests: new `tests/test_s3.py` + `RetryAndCreateTests` -> **69 tests OK**.

## Round 3 (2026-12-10): collection editing + lookup

> metadata editing of collections does not work, also there is no lookup feature for selecting collections...

Rounds 1+2 were committed (fb2ad0c) and released as **v1.3.0** (aa9ef56) on the user's request first.

Live probe (item `ia-interact-coll-20261210-061635`, collection `[test_collection, community]`):

| Patch | archive.org answer |
|---|---|
| replace with `opensource_media` (drops both) | 400 `Not authorized to remove collection(s)` |
| replace with `[test_collection, community, opensource_media]` | 200, listed after 60 s |
| replace with `[opensource_media, community]` | 400 `Not authorized to remove collection(s)` |
| add `no_such_collection_zzz9` | 400 `Collection "..." not found` |
| add `prelinger` | 400 `Not authorized to add collection(s)` |

Cause of the bug: the dialog's collection combobox replaced the whole value when an entry was picked
-> a removal -> 400, and the all-or-nothing patch took every other edited field down with it.

Fix: collections add-only in EditRepositoryDialog (read-only current list + Add Collection... /
Undo Added); new `CollectionPickerDialog` (community defaults, `ia_metadata.search_collections` via
advancedsearch `mediatype:collection`, Use Typed Identifier, Open in Browser), also behind Find... in
Create Repository; Apply sends collection ops as their own request
(`ia_metadata.split_collection_operations`) and keeps only the refused part pending.
Tests: **72 OK**.

## Round 4 (2026-12-10): sanity check, installers, v1.3.1

> sanity check outher features, then commit push and cut a new release, also make a .deb and .exe installer version

- Sanity check: new `tests/test_gui_smoke.py` (every dialog opens/closes, menus, download of a folder,
  local list + folder/flat views + keep-folder toggle, drafts save/apply, remote flat view + context
  menus in both modes, launcher `--version` / `--help`). Suite: **79 tests OK**; `gui_loadtest.py`
  PASS in `--skip-existing` and `--offline-start` modes.
- Bug found by it: drafts did not store the empty-folder flag -> applying a draft turned an empty
  folder row into a "missing file". Fixed (flag saved; directories recognised for older drafts).
- Windows installer: `packaging/windows/ia-interact.iss` (Inno Setup 6; per-user by default, Start
  menu, optional desktop icon, uninstaller). Built locally: `release/ia-interact-windows-x86_64-setup.exe`
  15.3 MB; silent install to a temp dir (exit 0, exe + uninstaller present) and silent uninstall
  (exit 0, exe removed) both verified here.
- `.deb`: `scripts/build-deb.sh` (/opt/ia-interact + /usr/bin launcher + desktop entry + icon,
  amd64/arm64). No dpkg on this machine: verified in CI (apt install, `ia-interact --version`, remove).
- CI: both built + install-tested in `build-binaries.yml`; artifacts now upload `release/*`;
  `release.yml` attaches `*.deb`; RELEASE_NOTES download table links the new files (validated at release).

## Not done / open

- Awaiting the user's real-world GUI check (global rule: human confirm) - nothing committed or pushed.
- CI test step unverified until the first GitHub run (no local YAML validator).
- Pending-changes list shows a folder rename as one row per file (accurate, but long for big folders).
- CLI has no upload log / skip-existing yet (FEATURE-PARITY backlog).

## Draft issue replies (post only when the user says so)

**#18** - The upload log is now part of Skip existing. Each file's outcome is written the moment it
finishes (flushed to disk, so a power cut keeps every line so far), with size, the MD5 archive.org
confirmed, and the local path. Skip existing reads it back: a file logged as `uploaded` to the same
item + path is skipped while the local file is unchanged, even though archive.org has not listed it
yet (verified live: right after upload the item still reported 0 files with 4 tasks queued; the
re-run skipped both files "known from the upload log"). FAILED / cancelled lines never cause a skip,
the last line for a path wins, and re-runs add no duplicate lines.

**#17** - Upload and Download are now the last controls on the right, after Derive and Skip existing.

**#16** - The target folder has its own full-width "Upload to" row with a live "Files land at:
item/folder/file" preview. Right-click any folder in Repository Files -> "Upload Into This Folder"
fills it in. If an upload would replace a different file already on the item, it lists them first
(Replace / Skip / Cancel), keeping the old copies under history/ by default. For editing an item in
place there is a new Edit mode: rename, move, replace with a local file, delete, upload into a folder
and edit metadata - all staged and sent together when you click Apply.

## Commands run

| # | Command | Result |
|---|---|---|
| 1 | `git fetch origin` (both checkouts) | C: copy current (b139ca8 = origin/main) |
| 2 | `gh issue view 16/17/18/8 --json ...` | issue text above |
| 3 | `git diff > restore-points/...patch` | 777-line restore patch saved |
| 4 | `python ia_live_probe.py create/status/copy/delete/put/patch/meta` (scratchpad) | live table above |
| 5 | `GET s3.us.archive.org?check_limit=1` | rationing state (table above) |
| 6 | `pip download internetarchive --no-deps` (scratchpad, read-only source) | header names for copy/move/delete/keep-old |
| 7 | `python -m unittest discover -s tests -p "test_*.py"` | 56 tests OK (x8 with faulthandler) |
| 8 | `python tests/gui_loadtest.py --files 12 --size-kb 16 --skip-existing` | 3/3 PASS |
| 9 | `python scratchpad/live_gui_e2e.py` | live E2E table above |
| 10 | `python -m PyInstaller --clean --onefile --windowed --collect-all tkinterdnd2 ... ia-interact.py` | `dist/ia-interact.exe` 13,768,641 B |
| 11 | S3 DELETE x10 (cleanup) | all 204 |
| - | `pip download pyflakes` | denied by the permission classifier; replaced by a stdlib AST name check + the headless GUI tests |
