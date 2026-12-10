"""Internet Archive item-metadata writer for IA Interact.

Implements the metadata WRITE API the way archive.org's own tooling does:

    POST https://archive.org/metadata/<identifier>
    form fields:  -patch  = JSON-Patch operations (draft-02 style)
                  -target = metadata
                  priority = -5
    header:       Authorization: LOW <access_key>:<secret_key>

NOTE: posting form data to ``/metadata/<identifier>/metadata`` (the old
assumption) does NOT hit the write API - it returns the website's HTML page
with HTTP 200 and silently writes NOTHING. That was issue #9.

Pure standard library + requests; importable by CLI and GUI, headless-testable,
bundled by PyInstaller.
"""

import json
from urllib.parse import quote

try:
    import requests
except ModuleNotFoundError:  # pragma: no cover
    requests = None

METADATA_WRITE_TIMEOUT = (30, 120)


def _json_pointer_escape(key):
    """Escape a metadata key for use in a JSON-Patch path (RFC 6901)."""
    return key.replace("~", "~0").replace("/", "~1")


def _patch_operations(metadata, existing_keys):
    """Build add/replace operations: replace for existing keys, add for new."""
    operations = []
    for key, value in metadata.items():
        if not key:
            continue
        op = "replace" if key in existing_keys else "add"
        operations.append(
            {"op": op, "path": "/" + _json_pointer_escape(key), "value": value}
        )
    return operations


def read_item_metadata(identifier, timeout=(6, 30), proxies=None):
    """Read an item's metadata dict. Returns (metadata_or_None, detail).

    (None, "...") means the read failed (network error, missing item or a
    non-API response); (None, reason-string) never raises for network/parse
    problems. A nonexistent item answers HTTP 200 with an empty object, so
    the parsed payload is checked, not the status code.
    """
    if requests is None:
        return None, "requests unavailable"
    try:
        response = requests.get(
            "https://archive.org/metadata/" + quote(identifier),
            timeout=timeout, proxies=proxies,
        )
    except requests.RequestException as exc:
        return None, "Metadata read failed: %s" % exc
    if response.status_code != 200:
        return None, "Metadata read failed: %s %s" % (
            response.status_code, response.reason
        )
    try:
        data = response.json()
    except ValueError:
        return None, "Metadata read returned a non-API response (HTML page)"
    metadata = data.get("metadata") if isinstance(data, dict) else None
    if not isinstance(metadata, dict):
        return None, "Item '%s' does not exist on archive.org." % identifier
    return metadata, "read"


def diff_metadata_changes(original, edited):
    """JSON-Patch operations turning ``original`` into ``edited``.

    Both dicts of key -> value (values may be strings or lists). Changed and
    new keys become add/replace; keys present in ``original`` but absent from
    ``edited`` become remove ops. Equal keys produce no operation. System
    keys archive.org manages itself (identifier, mediatype, ...) are skipped
    - they are either write-once or server-set and a patch touching them
    would fail the whole (all-or-nothing) write.
    """
    operations = []
    original = original or {}
    edited = edited or {}
    for key, value in edited.items():
        if not key or key in UNPATCHABLE_KEYS:
            continue
        if key not in original or original[key] != value:
            op = "replace" if key in original else "add"
            operations.append(
                {"op": op, "path": "/" + _json_pointer_escape(key), "value": value}
            )
    for key in original:
        if not key or key in UNPATCHABLE_KEYS:
            continue
        if key not in edited:
            operations.append({"op": "remove", "path": "/" + _json_pointer_escape(key)})
    return operations


# Keys the write API will not let a normal account patch (write-once or
# server-managed): touching them fails the whole all-or-nothing patch.
# mediatype live-verified 2026-11-17: "400 Not authorized to update mediatype"
# (it can only be set on the item's first upload - see ia_s3.creation_headers).
# curation / collection_added are written by archive.org's own validators.
UNPATCHABLE_KEYS = frozenset({
    "identifier", "mediatype", "files_count", "dir", "item_size",
    "addeddate", "adder", "publicdate", "uploader", "updatedate", "updater",
    "noindex", "curation", "collection_added",
})


def patch_item_metadata(identifier, operations, access_key, secret_key,
                        proxies=None, timeout=METADATA_WRITE_TIMEOUT):
    """POST a raw JSON-Patch operation list for ``identifier``. (ok, detail)."""
    if requests is None:
        return False, "requests unavailable"
    if not operations:
        return False, "no metadata changes to write"
    try:
        response = requests.post(
            "https://archive.org/metadata/" + identifier,
            data={
                "-patch": json.dumps(operations),
                "-target": "metadata",
                "priority": "-5",
            },
            headers={"Authorization": "LOW %s:%s" % (access_key, secret_key)},
            timeout=timeout,
            proxies=proxies,
        )
    except requests.RequestException as exc:
        return False, "Metadata write failed: %s" % exc

    if response.status_code != 200:
        # archive.org explains rejections in a JSON body, e.g.
        # {"success": false, "error": "Not authorized to update mediatype"}
        reason = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                reason = str(body.get("error") or "")
        except ValueError:
            pass
        return False, (
            "Metadata write failed: %s %s%s" % (
                response.status_code, response.reason, (" - " + reason) if reason else ""
            )
        )
    # Success body is JSON like {"success": true, "task_id": ...}; the failure
    # mode of the old code (HTML page) is excluded by checking the content.
    try:
        payload = response.json()
    except ValueError:
        return False, "Metadata write returned a non-API response (HTML page)"
    if isinstance(payload, dict) and payload.get("success"):
        return True, "Metadata written (task %s)" % payload.get("task_id", "?")
    return False, "Metadata write rejected: %s" % response.text[:200]


def write_item_metadata(identifier, metadata, access_key, secret_key,
                        proxies=None, timeout=METADATA_WRITE_TIMEOUT):
    """Write item metadata for ``identifier``. Returns (ok, detail).

    Reads the item's current metadata to decide add-vs-replace per key
    (archive.org auto-sets ``title`` to the identifier on creation, so the
    title needs a replace, not an add).
    """
    if requests is None:
        return False, "requests unavailable"

    existing, _detail = read_item_metadata(identifier, timeout=timeout, proxies=proxies)
    existing_keys = set(existing.keys()) if isinstance(existing, dict) else set()

    # Never send write-once/server keys: ONE rejected key fails the whole
    # patch (that is how a mediatype in the patch would re-break issue #9).
    metadata = {k: v for k, v in (metadata or {}).items() if k not in UNPATCHABLE_KEYS}
    operations = _patch_operations(metadata, existing_keys)
    if not operations:
        return False, "no metadata to write"
    return patch_item_metadata(
        identifier, operations, access_key, secret_key,
        proxies=proxies, timeout=timeout,
    )


def read_task_summary(identifier, access_key, secret_key, proxies=None, timeout=(6, 30)):
    """archive.org task counts for an item: {'queued', 'running', 'error',
    'paused'} or None. Needs the account's keys (anonymous answers 401)."""
    if requests is None or not access_key or not secret_key:
        return None
    try:
        response = requests.get(
            "https://archive.org/services/tasks.php",
            params={"identifier": identifier, "summary": 1},
            headers={"Authorization": "LOW %s:%s" % (access_key, secret_key)},
            timeout=timeout, proxies=proxies,
        )
        payload = response.json()
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(payload, dict) or not payload.get("success"):
        return None
    summary = (payload.get("value") or {}).get("summary")
    return summary if isinstance(summary, dict) else None


def search_collections(query, proxies=None, rows=60, timeout=(10, 40)):
    """Find archive.org collections by title or identifier.

    Returns (results, error); results are {"identifier", "title",
    "item_count"} dicts, largest collections first. Whether the account may
    ADD an item to a collection is decided by archive.org when the change is
    written (it answers "Not authorized to add collection(s)" otherwise).
    """
    if requests is None:
        return [], "requests unavailable"
    words = " ".join(str(query or "").replace('"', " ").replace("(", " ").replace(")", " ").split())
    if not words:
        return [], "Type part of a collection's name or identifier."
    token = "".join(c for c in words.replace(" ", "") if c.isalnum() or c in "_-.")
    lucene = f"mediatype:collection AND (title:({words})"
    if token:
        lucene += f" OR identifier:(*{token}*)"
    lucene += ")"
    try:
        response = requests.get(
            "https://archive.org/advancedsearch.php",
            params={"q": lucene, "fl[]": ["identifier", "title", "item_count"],
                    "rows": rows, "sort[]": "item_count desc", "output": "json"},
            timeout=timeout, proxies=proxies,
        )
    except requests.RequestException as exc:
        return [], "Collection search failed: %s" % exc
    if response.status_code != 200:
        return [], "Collection search failed: %s %s" % (response.status_code, response.reason)
    try:
        docs = (response.json().get("response") or {}).get("docs") or []
    except (ValueError, AttributeError):
        return [], "Collection search returned a non-API response."
    results = []
    for doc in docs:
        identifier = doc.get("identifier")
        if not identifier:
            continue
        title = doc.get("title")
        if isinstance(title, list):
            title = title[0] if title else ""
        try:
            count = int(doc.get("item_count") or 0)
        except (TypeError, ValueError):
            count = 0
        results.append({"identifier": identifier, "title": str(title or ""), "item_count": count})
    return results, None


def split_collection_operations(operations):
    """(collection ops, all other ops) of a JSON-Patch list.

    Collection changes are written as their own request: archive.org may
    refuse them ("Not authorized to add/remove collection(s)", live-verified
    2026-12-10) and a patch is all-or-nothing, so one refused collection
    would otherwise discard every other field edited with it.
    """
    collection = [op for op in operations if op.get("path") == "/collection"]
    others = [op for op in operations if op.get("path") != "/collection"]
    return collection, others
