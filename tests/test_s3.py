"""Headless tests for ia_s3 (creation metadata headers, S3 error parsing).

Run: python -m unittest tests.test_s3 -v   (from the repo root)
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ia_s3  # noqa: E402

SLOWDOWN_XML = (
    "<?xml version='1.0' encoding='UTF-8'?>\n<Error><Code>SlowDown</Code>"
    "<Message>Please reduce your request rate.</Message>"
    "<Resource>total_tasks_queued exceeds global_limit</Resource></Error>"
)


class Response:
    def __init__(self, status_code, reason, text=""):
        self.status_code, self.reason, self.text = status_code, reason, text


class CreationMetadataTests(unittest.TestCase):
    def test_everything_small_goes_in_headers(self):
        """Issue #9: title/description/tags must ride on the first upload."""
        headers, rest = ia_s3.split_creation_metadata({
            "title": "Myth Tools", "description": "Tools for Myth.",
            "subject": ["myth", "bungie"], "collection": "opensource_media",
            "mediatype": "software", "creator": "godz",
        })
        self.assertEqual(rest, {})
        self.assertEqual(headers["x-archive-meta-title"], "Myth Tools")
        self.assertEqual(headers["x-archive-meta-mediatype"], "software")
        self.assertEqual(headers["x-archive-meta01-subject"], "myth")
        self.assertEqual(headers["x-archive-meta02-subject"], "bungie")

    def test_non_ascii_and_newlines_are_uri_encoded(self):
        headers, _rest = ia_s3.split_creation_metadata({"description": "Zeile 1\nÜber"})
        value = headers["x-archive-meta-description"]
        self.assertTrue(value.startswith("uri(") and value.endswith(")"))
        self.assertNotIn("\n", value)
        value.encode("ascii")

    def test_underscore_key_uses_double_dash(self):
        headers, rest = ia_s3.split_creation_metadata({"external_id": "x1"})
        self.assertEqual(headers, {"x-archive-meta-external--id": "x1"})
        self.assertEqual(rest, {})

    def test_unsafe_key_goes_to_patch(self):
        headers, rest = ia_s3.split_creation_metadata({"My Key": "v", "title": "T"})
        self.assertEqual(rest, {"My Key": "v"})
        self.assertIn("x-archive-meta-title", headers)

    def test_oversized_description_goes_to_patch_but_title_stays(self):
        big = "x" * 9000
        headers, rest = ia_s3.split_creation_metadata({
            "description": big, "title": "T", "mediatype": "texts", "collection": "opensource",
        })
        self.assertEqual(rest, {"description": big})
        self.assertEqual(headers["x-archive-meta-title"], "T")
        self.assertEqual(headers["x-archive-meta-mediatype"], "texts")
        self.assertLess(sum(len(k) + len(v) for k, v in headers.items()), ia_s3.HEADER_BUDGET_BYTES)

    def test_empty_values_are_dropped(self):
        headers, rest = ia_s3.split_creation_metadata({"title": "T", "creator": "", "subject": []})
        self.assertEqual(set(headers), {"x-archive-meta-title"})
        self.assertEqual(rest, {})


class ErrorTests(unittest.TestCase):
    def test_slowdown_detected_from_xml_only(self):
        self.assertTrue(ia_s3.is_slowdown(Response(503, "Slow Down", SLOWDOWN_XML)))
        self.assertFalse(ia_s3.is_slowdown(Response(503, "SlowDown", "")))
        self.assertFalse(ia_s3.is_slowdown(Response(500, "Slow Down", SLOWDOWN_XML)))

    def test_detail_names_the_real_reason(self):
        detail = ia_s3.s3_error_detail(Response(503, "Slow Down", SLOWDOWN_XML))
        self.assertIn("rationing", detail)
        self.assertIn("total_tasks_queued exceeds global_limit", detail)

    def test_slowdown_waits_are_longer(self):
        self.assertGreaterEqual(ia_s3.retry_delay(1, True), 30)
        self.assertLessEqual(ia_s3.retry_delay(50, True), 120)
        self.assertLessEqual(ia_s3.retry_delay(3, False), 30)

    def test_urls(self):
        self.assertEqual(ia_s3.object_url("item", "a b/c#.txt"),
                         "https://s3.us.archive.org/item/a%20b/c%23.txt")
        self.assertEqual(ia_s3.copy_source("item", "folder a/t1.txt"), "/item/folder%20a/t1.txt")


if __name__ == "__main__":
    unittest.main()
