# IA Interact @TAG@

A native desktop client for uploading, downloading and managing Internet Archive repositories.

<!-- Screenshots are captured automatically by the release pipeline
     (tests/capture_screenshots.py on the Windows build job) and attached
     as release assets; the links below are validated against the built
     assets by the release workflow. -->

| Login | Main window |
---|---|
![Login](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/gui-login.png) | ![Main window](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/gui-main.png) |

![Create Repository page](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/gui-create-repository.png)

## New in @TAG@

- **Collection editing fixed + collection lookup** — Edit Metadata no longer fails when the collection field is touched: collections are add-only (archive.org refuses removals for normal accounts), picked through a new **Add Collection...** lookup that searches archive.org collections by name or identifier. A refused collection no longer discards the other edited fields. Create Repository has the same lookup behind **Find...**.

- **Installers** — a Windows installer (`-setup.exe`: Start-menu entry, optional desktop icon, uninstaller, no admin rights needed) and a Debian/Ubuntu package (`.deb`: `sudo apt install ./ia-interact-linux-x86_64.deb`), next to the portable builds.
- **Drafts keep empty folders** — applying a draft no longer turns an empty folder row into a "missing file".

### In v1.3.0

- **Edit mode** — a proper way to change an existing repository: rename, move, replace, delete, upload into folders, new folders and metadata edits are **staged** in a Pending changes list (with per-change Undo) and only sent when you click **Apply**, after a review screen. The tree shows the item as it will look afterwards; applied changes show as *processing* until archive.org lists them. Outside Edit mode the repository view is read-only.
- **Upload log now drives Skip existing (#18)** — each file's outcome is written to `uploads-log.txt` the moment it finishes, with size and the MD5 archive.org confirmed; Skip existing reads it back, so files archive.org is still processing are no longer re-uploaded and re-logged. FAILED lines never cause a skip.
- **Overwriting is explicit (#16)** — the target folder has its own full-width **Upload to** row with a live "Files land at" preview; right-click a repository folder → **Upload Into This Folder**; uploads that would replace different files already on the item list them first (Replace / Skip / Cancel), keeping backups in `history/` by default.
- **Upload / Download moved to the far right (#17)**, after the Derive and Skip existing options.
- **Clearer archive.org errors** — S3 errors show archive.org's reason (e.g. task rationing: `total_tasks_queued exceeds global_limit`) and rationing waits longer before retrying; uploads are MD5-verified against archive.org's ETag.
- **Create Repository keeps its metadata (#9)** — title, description, tags, collection and mediatype now travel with the item's first upload, so the item is described even if later files fail. Before, one failed file ended in "metadata not submitted" and a blank item.
- **Retries during archive.org rationing (#20)** — `503 Slow Down` waits (30–120 s) no longer use up the Retries count, so uploads ride out rationing instead of failing after 30 seconds; every retry is shown in the Status log.
- **Delete / Rename / Move buttons (#21)** — Edit mode has visible buttons for the selected files and folders (multi-select and whole folders work); no right-click needed.
- **macOS version number (#19)** — the app bundle now carries the real version (Finder → Get Info showed 0.0.0).

### In v1.2.1

- **Remember-window fix** — with "Remember window size/position" enabled, the size/position you set on the Main Window is now kept after logging in (the post-login auto-fit no longer re-expands the window over your choice).
- **Clearer expand controls** — the tree's expand/collapse markers are now square control-style **[+] / [-]** buttons; single-click the bracket to toggle, double-click the row still works.

### In v1.2.0

- **Window menu** (top bar) with user choices: **Remember window size/position** (opt-in), **Auto-expand folders when added**, and **Log uploads to .txt** (per-file upload record at `~/Documents/IA-Interact/uploads-log.txt`, on by default).
- **Create Repository metadata fix** — the metadata write now goes through the real JSON-Patch API and is verified to land: title, description, subject tags, collection, license, and custom fields.
- **Empty folders** show in folder view as `(0 files)` rows (uploads nothing — archive.org stores files only).
- **Clickable +/−** tree markers and **Expand all / Collapse all** buttons on both file viewers.
- **Progress panel** no longer squeezes the neighbouring panels during transfers.

## Highlights

- **Create Repository page** — full item-creation form (title, identifier with availability check + slug auto-suggest, description, subject tags, collection, creator/date/language/license, custom key:value metadata), modeled on ia-gui's editor.
- **IA status indicator + offline queue** — live `IA: Online / Offline` badge; uploads, downloads and creations queue automatically while archive.org is unreachable and start when it's back.
- **Network profiles** — named proxy configs (direct / system / manual with optional auth) + connectivity test; all GUI archive.org traffic follows the active profile.
- **Folder view** — collapsible folder trees in both file viewers (folders start collapsed, `+`/`−` expand markers, folder-aware select/remove).
- **Retries selector (0 = unlimited)** — transfers retry transient failures with exponential backoff until they stick.
- **Skip existing** — identical files (name + repository path + size, md5-verified when available) are skipped, so re-running an interrupted upload resumes where it stopped.
- **Derivatives off by default** — items upload as-is (`x-archive-queue-derive: 0`); archive.org transcodes can be enabled per upload or triggered later from the item's page.
- **CLI parity** — the GUI gained delete/move file operations; credentials resolve from env vars or saved GUI profiles on both front-ends.
- **Clean launches** — windowed build (no empty console), GUI opens centered on the main monitor, dialogs open over the main window.

## Downloads

| Platform | Download |
|---|---|
| Windows x86_64 | Installer: [ia-interact-windows-x86_64-setup.exe](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/ia-interact-windows-x86_64-setup.exe) · Portable: [ia-interact-windows-x86_64.exe](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/ia-interact-windows-x86_64.exe) |
| Windows ARM64 | Installer: [ia-interact-windows-arm64-setup.exe](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/ia-interact-windows-arm64-setup.exe) · Portable: [ia-interact-windows-arm64.exe](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/ia-interact-windows-arm64.exe) |
| Linux x86_64 | Debian/Ubuntu: [ia-interact-linux-x86_64.deb](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/ia-interact-linux-x86_64.deb) · Portable: [ia-interact-linux-x86_64.AppImage](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/ia-interact-linux-x86_64.AppImage) |
| Linux ARM64 | Debian/Ubuntu: [ia-interact-linux-aarch64.deb](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/ia-interact-linux-aarch64.deb) · Portable: [ia-interact-linux-aarch64.AppImage](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/ia-interact-linux-aarch64.AppImage) |
| macOS (Apple Silicon + Intel) | [ia-interact-macos-universal.app.zip](https://github.com/harrypm/IA-Interact/releases/download/@TAG@/ia-interact-macos-universal.app.zip) |

## Notes

- S3 keys come from `S3_ACCESS_KEY` / `S3_SECRET_KEY` environment variables — or save them once in the GUI Account Manager (the CLI reuses the active profile).
- Get keys at [archive.org/account/s3.php](https://archive.org/account/s3.php). Keys never leave your machine except to authenticate with archive.org.
