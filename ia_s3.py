"""archive.org S3 helpers shared by the IA Interact GUI and CLI.

Facts these helpers encode (live-checked against archive.org 2026-11-17):

- A successful PUT answers ``200 Ok`` with ``ETag: "<md5 of the body>"``.
- ``mediatype`` can only be set when the item is created - as an
  ``x-archive-meta-mediatype`` header on the first upload. Patching it later
  through the metadata API answers ``400 Not authorized to update mediatype``
  and, the write being all-or-nothing, fails EVERY other field in that patch.
- When archive.org rations new tasks it answers ``503 Slow Down`` with an S3
  XML error (``<Code>SlowDown</Code>`` ... ``<Resource>total_tasks_queued
  exceeds global_limit</Resource>``); ``GET s3.us.archive.org?check_limit=1``
  reports the same state as JSON (``over_limit``, ``detail``).
- Copies use ``x-amz-copy-source: /<quoted identifier/path>`` (the form
  archive.org's own ``ia copy`` sends).

Pure standard library + requests; headless-testable, bundled by PyInstaller.
"""

import re
from urllib.parse import quote

try:
    import requests
except ModuleNotFoundError:  # pragma: no cover
    requests = None

S3_BASE = "https://s3.us.archive.org"

# Item metadata that has to travel as headers on the item's FIRST upload.
CREATION_HEADER_KEYS = ("mediatype", "collection")


def object_url(identifier, path):
    return f"{S3_BASE}/{identifier}/{quote(path, safe='/')}"


def copy_source(identifier, path):
    """``x-amz-copy-source`` value for a file of ``identifier``."""
    return "/" + quote(f"{identifier}/{path}")


def _header_value(value):
    """Header-safe metadata value: ASCII as-is, anything else uri()-encoded
    (archive.org's documented form for non-ASCII x-archive-meta values)."""
    text = str(value)
    try:
        text.encode("ascii")
    except UnicodeEncodeError:
        return "uri(%s)" % quote(text, safe="")
    if any(ord(c) < 32 for c in text):
        return "uri(%s)" % quote(text, safe="")
    return text


# A metadata key can travel as a header when it is a plain lowercase token;
# archive.org maps "--" in the header name back to "_" in the key.
_HEADER_KEY = re.compile(r"^[a-z][a-z0-9_-]*$")

# Budget for all x-archive-meta headers of one request. Web servers cap the
# total header block (commonly 8 KiB); anything that does not fit goes to the
# follow-up metadata patch instead.
HEADER_BUDGET_BYTES = 6000


def _key_headers(key, value):
    """{header: value} for one metadata key ({} if it has no value).

    Lists become numbered headers (x-archive-meta01-subject, ...), the S3
    convention for repeated values.
    """
    values = value if isinstance(value, (list, tuple)) else [value]
    values = [str(v).strip() for v in values if v is not None and str(v).strip()]
    name = key.replace("_", "--")
    if not values:
        return {}
    if len(values) == 1:
        return {f"x-archive-meta-{name}": _header_value(values[0])}
    return {
        f"x-archive-meta{number:02d}-{name}": _header_value(item)
        for number, item in enumerate(values, start=1)
    }


def creation_headers(metadata):
    """x-archive-meta-* headers for the keys that MUST be set at creation
    (mediatype, collection)."""
    headers = {}
    for key in CREATION_HEADER_KEYS:
        headers.update(_key_headers(key, (metadata or {}).get(key)))
    return headers


def split_creation_metadata(metadata, budget=HEADER_BUDGET_BYTES):
    """(headers for the item's first upload, the rest for the metadata patch).

    Everything that fits travels with the first upload - what archive.org's
    own ``ia upload`` does - so the item has its title, description and tags
    from its first file on, even when later files fail (issue #9: a creation
    that ended "255/263 files uploaded; metadata not submitted" left the item
    blank). mediatype and collection always go as headers (they cannot be
    set later). Keys that are not header-safe, or do not fit the size
    budget, are returned for the JSON-Patch write instead.
    """
    metadata = dict(metadata or {})
    headers = creation_headers(metadata)
    used = sum(len(k) + len(v) + 4 for k, v in headers.items())
    rest = {}
    # small keys first, so one long description cannot crowd out the title
    others = [k for k in metadata if k not in CREATION_HEADER_KEYS]
    sized = []
    for key in others:
        if not _HEADER_KEY.match(key or ""):
            rest[key] = metadata[key]
            continue
        candidate = _key_headers(key, metadata[key])
        sized.append((sum(len(k) + len(v) + 4 for k, v in candidate.items()), key, candidate))
    for size, key, candidate in sorted(sized, key=lambda item: item[0]):
        if not candidate:
            continue
        if used + size > budget:
            rest[key] = metadata[key]
            continue
        headers.update(candidate)
        used += size
    return headers, rest


_XML_FIELD = re.compile(r"<(Code|Message|Resource)>(.*?)</\1>", re.S)


def s3_error_fields(text):
    """{'Code', 'Message', 'Resource'} from an S3 XML error body (may be empty)."""
    fields = {}
    for name, value in _XML_FIELD.findall(text or ""):
        fields.setdefault(name, value.strip())
    return fields


def is_slowdown(response):
    if response is None or response.status_code != 503:
        return False
    try:
        text = response.text
    except Exception:
        text = ""
    # the XML <Code> is authoritative (live: reason "Slow Down" + Code SlowDown)
    return s3_error_fields(text).get("Code") == "SlowDown"


def s3_error_detail(response):
    """Human-readable reason for a failed S3 response.

    '503 Slow Down - archive.org is rationing new tasks (total_tasks_queued
    exceeds global_limit)' rather than a bare '503 Slow Down'.
    """
    if response is None:
        return "no response"
    base = f"{response.status_code} {response.reason}"
    try:
        fields = s3_error_fields(response.text)
    except Exception:
        fields = {}
    if fields.get("Code") == "SlowDown":
        resource = fields.get("Resource") or fields.get("Message") or ""
        return f"{base} - archive.org is rationing new tasks" + (f" ({resource})" if resource else "")
    extra = fields.get("Message") or fields.get("Code") or ""
    if fields.get("Resource") and fields.get("Resource") not in extra:
        extra = f"{extra} ({fields['Resource']})" if extra else fields["Resource"]
    return f"{base} - {extra}" if extra else base


def check_limit(access_key, identifier=None, proxies=None, timeout=12):
    """archive.org's S3 rationing state for this key/item, or None if unknown.

    Returns the parsed JSON: {'over_limit': 0|1, 'detail': {...}}.
    """
    if requests is None:
        return None
    params = {"check_limit": 1, "accesskey": access_key}
    if identifier:
        params["bucket"] = identifier
    try:
        response = requests.get(S3_BASE, params=params, timeout=timeout, proxies=proxies)
        data = response.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def describe_limit(info):
    """One line for the UI from a check_limit() result ('' when not limited)."""
    if not info or not info.get("over_limit"):
        return ""
    detail = info.get("detail") or {}
    reason = detail.get("limit_reason") or "over limit"
    queued = detail.get("total_tasks_queued")
    limit = detail.get("total_global_limit")
    if queued is not None and limit is not None and "global" in reason:
        return f"archive.org is rationing new tasks: {queued} queued site-wide (limit {limit})"
    return f"archive.org is rationing new tasks: {reason}"


# SlowDown ("come back later") waits do not use up the user's Retries count
# (issue #20: with 2-16 s backoff, 5 retries were gone in 30 s while
# rationing lasts minutes to hours). They are capped on their own instead:
# 40 waits of 30-120 s is roughly 75 minutes per file.
SLOWDOWN_MAX_WAITS = 40


def retry_delay(attempt, slowdown=False):
    """Seconds to wait before retry ``attempt`` (1-based).

    SlowDown means archive.org's task queue is full - coming back in a few
    seconds only gets rejected again, so those waits are longer.
    """
    if slowdown:
        return min(120, 30 * attempt)
    return min(30, 2 ** attempt)
