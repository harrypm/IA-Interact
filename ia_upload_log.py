"""Upload log for IA Interact (issues #8 and #18).

One human-readable line per file outcome, appended and flushed to disk the
moment that file finishes (not at the end of the run - a crash or power cut
keeps every line written so far)::

    2026-11-17 14:02:11 | my-item | Games/x/0.jpg | uploaded | size=135168 | md5=7f3d...e06 | local=D:\\x\\0.jpg

The same file is read back by "Skip existing". archive.org's public file list
(``/metadata/<id>``) only shows a file once its archive task has finished -
live-verified 2026-11-17: right after three HTTP 200 uploads the item still
reported zero files with 4 tasks queued. Without this log a second upload
run re-sends files that are already on archive.org but still processing.

Rules:
- Only ``uploaded`` lines make a file skippable. FAILED / cancelled lines are
  kept for the record but never count.
- The LAST line for an item + repository path wins: a later ``deleted`` or
  ``moved`` line (written by Edit mode) un-marks a file again.
- A logged file is skipped only while the local file is unchanged since that
  upload: same size, and either not modified since the logged time or the
  same MD5. Edit a file locally and it uploads again.
- The MD5 written here is the one archive.org confirmed (the S3 ``ETag`` of
  the upload response), when the server returned one.

Older logs (v1.2.x: ``time | item | path | status`` with no size/md5) are still
understood: their ``uploaded`` lines skip a file not modified since that time.

Pure standard library: importable by the GUI and CLI, headless-testable,
bundled by PyInstaller.
"""

import hashlib
import os
import threading
import time

LOG_DIRNAME = "IA-Interact"
LOG_FILENAME = "uploads-log.txt"
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
SEPARATOR = " | "

STATUS_UPLOADED = "uploaded"
STATUS_FAILED = "FAILED"
STATUS_CANCELLED = "cancelled"
STATUS_DELETED = "deleted"
STATUS_MOVED = "moved"
STATUS_SKIPPED_IDENTICAL = "skipped (identical)"  # written by v1.2.x only

KNOWN_STATUSES = frozenset({
    STATUS_UPLOADED, STATUS_FAILED, STATUS_CANCELLED, STATUS_DELETED,
    STATUS_MOVED, STATUS_SKIPPED_IDENTICAL,
})

# A file whose mtime is within this many seconds after the logged time still
# counts as unchanged (log timestamps have 1 s resolution).
MTIME_SLACK_SECONDS = 2.0


def default_log_dir(override=""):
    """Folder holding the log: the override if set, else ~/Documents/IA-Interact."""
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), "Documents", LOG_DIRNAME)


def normalize_remote_path(path):
    """Repository path in the form the log and archive.org use: 'a/b/c.ext'."""
    parts = [part for part in str(path or "").replace("\\", "/").split("/") if part]
    return "/".join(parts)


def _clean_field(value):
    """Keep a field on one line and free of the separator sequence."""
    text = str(value).replace("\r", " ").replace("\n", " ")
    return text.replace(SEPARATOR, " / ")


def format_line(identifier, remote_path, status, size=None, md5=None,
                local_path=None, timestamp=None):
    """One log line (no trailing newline)."""
    when = time.strftime(TIME_FORMAT, time.localtime(timestamp if timestamp is not None else time.time()))
    fields = [when, _clean_field(identifier), _clean_field(normalize_remote_path(remote_path)), status]
    if size is not None:
        fields.append(f"size={int(size)}")
    if md5:
        fields.append(f"md5={md5}")
    if local_path:
        fields.append(f"local={_clean_field(local_path)}")
    return SEPARATOR.join(fields)


def parse_line(line):
    """Parse one log line into a dict, or None for blank/unrecognized lines.

    Keys: timestamp (epoch float or None), identifier, path, status,
    size (int or None), md5 (str or ''), local ('' if absent).
    """
    line = (line or "").rstrip("\r\n")
    if not line.strip():
        return None
    fields = line.split(SEPARATOR)
    if len(fields) < 4:
        return None
    # status = first known-status field from index 3 on; the path is
    # everything between the identifier and the status (robust to a path
    # that itself contains the separator).
    status_index = None
    for index in range(3, len(fields)):
        if fields[index].strip() in KNOWN_STATUSES:
            status_index = index
            break
    if status_index is None:
        return None
    try:
        epoch = time.mktime(time.strptime(fields[0].strip(), TIME_FORMAT))
    except (ValueError, OverflowError):
        epoch = None
    entry = {
        "timestamp": epoch,
        "identifier": fields[1].strip(),
        "path": normalize_remote_path(SEPARATOR.join(fields[2:status_index])),
        "status": fields[status_index].strip(),
        "size": None,
        "md5": "",
        "local": "",
    }
    for extra in fields[status_index + 1:]:
        key, _sep, value = extra.partition("=")
        key = key.strip()
        if key == "size":
            try:
                entry["size"] = int(value)
            except ValueError:
                pass
        elif key == "md5":
            entry["md5"] = value.strip().lower()
        elif key == "local":
            # local= is last; a path containing the separator was cleaned on
            # write, so the remainder is the whole value
            entry["local"] = value
    if not entry["identifier"] or not entry["path"]:
        return None
    return entry


def load_index(path):
    """{(identifier, repository path): last entry} for an existing log file.

    Unreadable or missing files give an empty index (a missing log simply
    means nothing was recorded yet).
    """
    index = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                entry = parse_line(line)
                if entry is not None:
                    index[(entry["identifier"], entry["path"])] = entry
    except OSError:
        return {}
    return index


def file_md5(path, chunk_size=1024 * 1024):
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def logged_upload_matches(entry, local_path, md5_func=file_md5):
    """Is ``local_path`` the same file the log entry recorded as uploaded?

    Returns (matches, reason). Cheap checks first: size, then mtime against
    the logged time; the MD5 is only computed when the file was touched after
    the upload but kept its size.
    """
    if not entry or entry.get("status") != STATUS_UPLOADED:
        return False, "not logged as uploaded"
    try:
        stat = os.stat(local_path)
    except OSError:
        return False, "local file not readable"
    logged_size = entry.get("size")
    if logged_size is not None and stat.st_size != logged_size:
        return False, "size changed since the logged upload"
    logged_time = entry.get("timestamp")
    if logged_time is not None and stat.st_mtime <= logged_time + MTIME_SLACK_SECONDS:
        return True, "unchanged since the logged upload"
    logged_md5 = entry.get("md5")
    if logged_md5:
        try:
            if md5_func(local_path) == logged_md5:
                return True, "same content (MD5) as the logged upload"
        except OSError:
            return False, "local file not readable"
        return False, "content changed since the logged upload"
    return False, "modified since the logged upload"


def etag_md5(response_headers):
    """The MD5 archive.org's S3 reports for an upload (ETag), or ''."""
    etag = ""
    if response_headers is not None:
        try:
            etag = response_headers.get("ETag") or response_headers.get("etag") or ""
        except AttributeError:
            etag = ""
    etag = etag.strip().strip('"').lower()
    if len(etag) == 32 and all(c in "0123456789abcdef" for c in etag):
        return etag
    return ""


class UploadLog:
    """Thread-safe appender + reader for one log file."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()

    @classmethod
    def in_dir(cls, directory):
        return cls(os.path.join(directory, LOG_FILENAME))

    def append(self, identifier, remote_path, status, size=None, md5=None,
               local_path=None, timestamp=None):
        """Append one line and push it to disk now. Returns (ok, error)."""
        line = format_line(identifier, remote_path, status, size=size, md5=md5,
                           local_path=local_path, timestamp=timestamp)
        with self._lock:
            try:
                directory = os.path.dirname(self.path)
                if directory:
                    os.makedirs(directory, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                    handle.flush()
                    try:
                        os.fsync(handle.fileno())
                    except OSError:
                        pass  # flushed to the OS; fsync unsupported here
            except OSError as exc:
                return False, str(exc)
        return True, ""

    def load_index(self):
        with self._lock:
            return load_index(self.path)
