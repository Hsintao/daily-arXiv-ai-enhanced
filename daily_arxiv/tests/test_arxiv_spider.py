"""Tests for the arXiv listing spider.

Two behaviours have each caused production data loss:

1. Section detection: the Replacement section must be found by its link TEXT,
   not by being the last quick-link anchor -- on a day with no Replacement
   section, the old positional logic skipped the Cross-lists section instead,
   silently dropping every cross-listed paper.
2. Batched metadata fetch: one API request per 100 papers instead of one per
   paper (the old pipeline made a 1200-paper day take ~1 hour of 3s-spaced
   requests).

Run with:
    cd daily_arxiv && PYTHONPATH=. ../.venv/bin/python tests/test_arxiv_spider.py
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scrapy.http import TextResponse

from daily_arxiv.spiders.arxiv import ArxivSpider

URL = "https://arxiv.org/list/cs.CV/new"


def make_spider(client=None, **kwargs) -> ArxivSpider:
    """A spider with the production-like category set (env is read in __init__)."""
    with mock.patch.dict(os.environ, {"CATEGORIES": "cs.CV, cs.CL, cs.AI"}):
        if client is None:
            return ArxivSpider(**kwargs)
        with mock.patch("arxiv.Client", return_value=client):
            return ArxivSpider(**kwargs)


def make_response(html: str, url: str = URL) -> TextResponse:
    return TextResponse(url=url, body=html.encode("utf-8"), encoding="utf-8")


def quick_links(sections) -> str:
    return "".join(
        f'<li><a href="#item{start}">{name}</a></li>' for name, start in sections
    )


def entry(number: int, arxiv_id: str, category: str) -> str:
    return (
        f"<dt><a name='item{number}'>[{number}]</a>"
        f"<a href='/abs/{arxiv_id}' title='Abstract'>arXiv:{arxiv_id}</a></dt>"
        f"<dd><div class='meta'><span class='list-subjects'>"
        f"<span class='primary-subject'>Some Subject ({category})</span>"
        f"</span></div></dd>"
    )


def listing_html(sections, entries) -> str:
    return (
        "<html><body><div id='dlpage'>"
        f"<ul>{quick_links(sections)}</ul>"
        f"<dl id='articles'>{''.join(entries)}</dl>"
        "</div></body></html>"
    )


class ListingDateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.report = Path(directory.name) / "listing-date"
        self.spider = make_spider(listing_report=str(self.report))

    def parse_listing(self, url, date="Tuesday, 29 December 2026"):
        html = f"<div id='dlpage'><h3>Showing new listings for {date}</h3><h3>New submissions</h3></div>"
        list(self.spider.parse(make_response(html, url)))

    def test_matching_categories_report_actual_listing_date(self):
        for url in self.spider.start_urls:
            self.parse_listing(url)
        self.spider.closed("finished")
        self.assertEqual(self.report.read_text().strip(), "2026-12-29")

    def test_missing_category_does_not_publish(self):
        self.parse_listing(URL)
        self.spider.closed("finished")
        self.assertFalse(self.report.exists())

    def test_mixed_dates_do_not_publish(self):
        for url in self.spider.start_urls:
            self.parse_listing(url, "Friday, 25 December 2026" if url == URL else "Tuesday, 29 December 2026")
        self.spider.closed("finished")
        self.assertFalse(self.report.exists())

    def test_missing_date_is_rejected(self):
        with self.assertRaises(ValueError):
            list(self.spider.parse(make_response(listing_html([], []))))
        self.spider.closed("finished")
        self.assertFalse(self.report.exists())


class ListingExtractionTests(unittest.TestCase):
    def test_replacement_section_is_skipped(self):
        html = listing_html(
            [("New submissions", 0), ("Cross-lists", 2), ("Replacements", 3)],
            [
                entry(1, "2601.00001", "cs.CV"),
                entry(2, "2601.00002", "cs.CL"),
                entry(3, "2601.00003", "cs.CV"),  # a replacement, not new
            ],
        )
        ids = make_spider()._listing_ids(make_response(html))

        self.assertEqual(["2601.00001", "2601.00002"], ids)

    def test_day_without_replacement_section_keeps_cross_lists(self):
        """Regression: positional 'skip after the last anchor' dropped Cross-lists."""
        html = listing_html(
            [("New submissions", 0), ("Cross-lists", 2)],
            [
                entry(1, "2601.00001", "cs.CV"),
                entry(2, "2601.00002", "cs.CL"),
            ],
        )
        ids = make_spider()._listing_ids(make_response(html))

        self.assertEqual(["2601.00001", "2601.00002"], ids)

    def test_replacements_only_listing_yields_nothing(self):
        """The announcement-window shape seen in production: no New/Cross yet."""
        html = listing_html(
            [("Replacements", 0)],
            [entry(1, "2601.00001", "cs.CV")],
        )

        self.assertEqual([], make_spider()._listing_ids(make_response(html)))

    def test_non_target_category_is_skipped(self):
        html = listing_html(
            [("New submissions", 0)],
            [
                entry(1, "2601.00001", "cs.CV"),
                entry(2, "2601.00002", "math.OC"),
            ],
        )

        self.assertEqual(
            ["2601.00001"], make_spider()._listing_ids(make_response(html))
        )

    def test_cross_listed_paper_is_extracted_once_across_pages(self):
        """The same paper appears on every category listing it belongs to."""
        spider = make_spider()
        html = listing_html(
            [("New submissions", 0)],
            [entry(1, "2601.00001", "cs.CV")],
        )

        first = spider._listing_ids(make_response(html))
        second = spider._listing_ids(
            make_response(html, url="https://arxiv.org/list/cs.AI/new")
        )

        self.assertEqual(["2601.00001"], first)
        self.assertEqual([], second)


class FakePaper:
    def __init__(self, arxiv_id):
        self.categories = ["cs.CV"]
        self.authors = []
        self.title = f"title {arxiv_id}"
        self.comment = None
        self.summary = f"summary {arxiv_id}"
        self._id = arxiv_id

    def get_short_id(self):
        return f"{self._id}v1"


class FakeClient:
    """Records the id_list of every Search it is asked to resolve."""

    def __init__(self, missing=()):
        self.calls = []
        self.missing = set(missing)

    def results(self, search):
        self.calls.append(list(search.id_list))
        return [FakePaper(i) for i in search.id_list if i not in self.missing]


class BatchedMetadataFetchTests(unittest.TestCase):
    def test_fetches_in_batches(self):
        fake = FakeClient()
        spider = make_spider(fake)
        ids = [f"2601.{i:05d}" for i in range(250)]

        records = list(spider._fetch_metadata(ids))

        self.assertEqual(250, len(records))
        self.assertEqual([100, 100, 50], [len(call) for call in fake.calls])
        self.assertEqual("2601.00000", records[0]["id"])
        self.assertEqual("summary 2601.00000", records[0]["summary"])

    def test_version_suffix_is_stripped_from_ids(self):
        spider = make_spider(FakeClient())

        records = list(spider._fetch_metadata(["2601.00001"]))

        self.assertEqual("2601.00001", records[0]["id"])

    def test_missing_ids_are_dropped_with_a_warning(self):
        spider = make_spider(FakeClient(missing={"2601.00002"}))

        with self.assertLogs("arxiv", level="WARNING"):
            records = list(spider._fetch_metadata(["2601.00001", "2601.00002"]))

        self.assertEqual(["2601.00001"], [r["id"] for r in records])

    def test_failed_chunk_is_logged_and_skipped(self):
        class FailingClient(FakeClient):
            def results(self, search):
                raise RuntimeError("api down")

        spider = make_spider(FailingClient())

        with self.assertLogs("arxiv", level="ERROR"):
            records = list(spider._fetch_metadata(["2601.00001"]))

        self.assertEqual([], records)


def rich_entry(
    number: int,
    arxiv_id: str,
    primary_category: str,
    *,
    secondary_categories=(),
    title: str = "A Sample Paper Title",
    authors=("Alice Smith", "Bob Jones"),
    comment_html=None,
    summary_html: str | None = "A concise abstract.",
) -> str:
    secondary = "".join(
        f"; Extra Area ({cat})" for cat in secondary_categories
    )
    authors_html = ", ".join(
        f'<a href="/search?query={name}">{name}</a>' for name in authors
    )
    comment_block = (
        f"<div class='list-comments mathjax'>"
        f"<span class='descriptor'>Comments:</span> {comment_html}</div>"
        if comment_html is not None
        else ""
    )
    summary_block = (
        f"<p class='mathjax'>{summary_html}</p>"
        if summary_html is not None
        else ""
    )
    return (
        f"<dt><a name='item{number}'>[{number}]</a>"
        f"<a href='/abs/{arxiv_id}' title='Abstract'>arXiv:{arxiv_id}</a></dt>"
        f"<dd><div class='meta'>"
        f"<div class='list-title mathjax'>"
        f"<span class='descriptor'>Title:</span>\n  {title}\n</div>"
        f"<div class='list-authors'>{authors_html}</div>"
        f"{comment_block}"
        f"<div class='list-subjects'><span class='descriptor'>Subjects:</span>"
        f"<span class='primary-subject'>Primary ({primary_category})</span>"
        f"{secondary}</div>"
        f"{summary_block}"
        f"</div></dd>"
    )


class InlineHtmlMetadataTests(unittest.TestCase):
    def test_parse_extracts_full_metadata_without_calling_api(self):
        fake = FakeClient()
        spider = make_spider(fake)
        html = listing_html(
            [("New submissions", 0), ("Replacements", 3)],
            [
                rich_entry(
                    1,
                    "2611.37998",
                    "cs.CV",
                    secondary_categories=("cs.LG", "eess.IV"),
                    title="ODF-Net:\n  Orientation   Diffusion",
                    authors=("Amit Kumar Patel", "Debesh Jha"),
                    comment_html=(
                        '13 pages. Code: '
                        '<a href="https://github.com/amit502/odf-net" '
                        'class="link-external link-https">this https URL</a>.'
                    ),
                    summary_html=(
                        "We release code at "
                        '<a href="https://github.com/amit502/odf-net">this https URL</a> '
                        'and compare with <a href="/abs/2501.00001">arXiv:2501.00001</a>.'
                    ),
                ),
                rich_entry(
                    2,
                    "2611.37999",
                    "cs.CL",
                    title="No Comment Paper",
                    authors=("Jane Doe",),
                    comment_html=None,
                    summary_html="Abstract without comment.",
                ),
                rich_entry(3, "2611.00001", "cs.CV", title="Replacement skipped"),
            ],
        )

        records = list(spider.parse(make_response(html)))

        self.assertEqual([], fake.calls)
        self.assertEqual(2, len(records))
        self.assertEqual(
            {
                "id": "2611.37998",
                "categories": ["cs.CV", "cs.LG", "eess.IV"],
                "pdf": "https://arxiv.org/pdf/2611.37998",
                "abs": "https://arxiv.org/abs/2611.37998",
                "authors": ["Amit Kumar Patel", "Debesh Jha"],
                "title": "ODF-Net: Orientation Diffusion",
                "comment": "13 pages. Code: https://github.com/amit502/odf-net.",
                "summary": (
                    "We release code at https://github.com/amit502/odf-net "
                    "and compare with arXiv:2501.00001."
                ),
            },
            records[0],
        )
        self.assertIsNone(records[1]["comment"])
        self.assertEqual(["cs.CL"], records[1]["categories"])

    def test_parse_falls_back_to_api_only_for_incomplete_entries(self):
        fake = FakeClient()
        spider = make_spider(fake)
        html = listing_html(
            [("New submissions", 0)],
            [
                rich_entry(1, "2611.00001", "cs.CV", title="Complete Inline"),
                rich_entry(
                    2,
                    "2611.00002",
                    "cs.CV",
                    title="Missing Abstract",
                    summary_html=None,
                ),
            ],
        )

        records = list(spider.parse(make_response(html)))

        self.assertEqual([["2611.00002"]], fake.calls)
        self.assertEqual(["2611.00001", "2611.00002"], [r["id"] for r in records])
        self.assertEqual("Complete Inline", records[0]["title"])
        self.assertEqual("summary 2611.00002", records[1]["summary"])


if __name__ == "__main__":
    unittest.main()
