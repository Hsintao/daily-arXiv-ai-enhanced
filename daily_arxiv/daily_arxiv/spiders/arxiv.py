import os
import re
from datetime import datetime
from pathlib import Path

import arxiv
import scrapy


class ArxivSpider(scrapy.Spider):
    name = "arxiv"  # 爬虫名称
    allowed_domains = ["arxiv.org"]  # 允许爬取的域名

    # One API request per this many papers: used only as a fallback when an
    # entry on /list/<cat>/new omits inline metadata (title/abstract/subjects).
    METADATA_PAGE_SIZE = 100

    # arXiv listing pages rewrite raw URLs in abstracts and comments into
    # <a href="https://...">this https URL</a>; restore the href so downstream
    # code-link extraction (ai/enhance.py) sees the real URL just like the API.
    _EXTERNAL_URL_PLACEHOLDER_RE = re.compile(
        r"^this\s+(?:https?|ftp)\s+url$", re.IGNORECASE
    )

    def __init__(self, *args, listing_report=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.listing_report = listing_report
        self.listing_dates: dict[str, str] = {}
        categories = os.environ.get("CATEGORIES", "cs.CV").split(",")
        # 保存目标分类列表，用于后续验证
        self.target_categories = set(map(str.strip, categories))
        self.start_urls = [
            f"https://arxiv.org/list/{cat}/new" for cat in self.target_categories
        ]  # 起始URL（计算机科学领域的最新论文）
        # A cross-listed paper appears once per category listing; fetching its
        # metadata once is enough (enhance.py dedups by id again on load).
        self._seen_ids = set()
        self._client = arxiv.Client(page_size=self.METADATA_PAGE_SIZE)

    @staticmethod
    def _replacement_cutoff(response) -> "int | None":
        """Item number at which the Replacement section starts, if it exists.

        The old logic skipped everything after the LAST quick-link anchor,
        assuming it always marks the Replacement section. On a day with no
        Replacement section that skipped the Cross-lists instead, silently
        dropping every cross-listed paper. Identify the section by its link
        text instead of by position.
        """
        cutoffs = []
        for li in response.css("div[id=dlpage] ul li"):
            href = li.css("a::attr(href)").get()
            text = " ".join(li.css("a::text").getall())
            if href and "item" in href and "replacement" in text.lower():
                cutoffs.append(int(href.split("item")[-1]))
        return min(cutoffs) if cutoffs else None

    @classmethod
    def _render_node_text(cls, node, skip_descriptor: bool = False) -> str:
        """Flatten an lxml node to whitespace-normalized plain text.

        Restores arXiv's ``this https URL`` anchor placeholders back to their
        ``href`` attribute, and optionally drops ``<span class="descriptor">``
        prefixes such as ``Title:`` or ``Comments:``.
        """
        parts = []

        def walk(el):
            if (
                skip_descriptor
                and el.tag == "span"
                and "descriptor" in (el.get("class") or "").split()
            ):
                return
            if el.tag == "a":
                href = (el.get("href") or "").strip()
                link_text = "".join(el.itertext()).strip()
                if href and cls._EXTERNAL_URL_PLACEHOLDER_RE.match(link_text):
                    parts.append(href)
                    return
            if el.text:
                parts.append(el.text)
            for child in el:
                walk(child)
                if child.tail:
                    parts.append(child.tail)

        walk(node)
        return re.sub(r"\s+", " ", "".join(parts)).strip()

    @classmethod
    def _parse_dd_metadata(cls, arxiv_id: str, paper_dd) -> "dict | None":
        """Extract complete paper metadata from a listing ``<dd>`` element.

        Returns ``None`` when required fields (title, summary, categories) are
        missing so the caller can fall back to the arXiv Atom API.
        """
        title_sel = paper_dd.css(".list-title")
        summary_sel = paper_dd.css("p.mathjax")
        if not title_sel or not summary_sel:
            return None

        title = cls._render_node_text(title_sel[0].root, skip_descriptor=True)
        summary = cls._render_node_text(summary_sel[0].root)

        all_subjects_text = " ".join(paper_dd.css(".list-subjects ::text").getall())
        categories = re.findall(r"\(([^)]+)\)", all_subjects_text)

        if not title or not summary or not categories:
            return None

        authors = [
            re.sub(r"\s+", " ", name).strip()
            for name in paper_dd.css(".list-authors a::text").getall()
            if name and name.strip()
        ]

        comment_sel = paper_dd.css(".list-comments")
        comment = None
        if comment_sel:
            rendered = cls._render_node_text(
                comment_sel[0].root, skip_descriptor=True
            )
            if rendered:
                comment = rendered

        return {
            "id": arxiv_id,
            "categories": categories,
            "pdf": f"https://arxiv.org/pdf/{arxiv_id}",
            "abs": f"https://arxiv.org/abs/{arxiv_id}",
            "authors": authors,
            "title": title,
            "comment": comment,
            "summary": summary,
        }

    def _listing_entries(self, response) -> list:
        """Extract qualifying ``(arxiv_id, paper_dd)`` pairs from one listing page."""
        cutoff = self._replacement_cutoff(response)
        entries = []
        for paper in response.css("dl dt"):
            paper_anchor = paper.css("a[name^='item']::attr(name)").get()
            if not paper_anchor:
                continue

            paper_id = int(paper_anchor.split("item")[-1])
            # Replacement 区块是旧论文的更新版，不属于"今日新论文"
            if cutoff is not None and paper_id >= cutoff:
                continue

            # 获取论文ID
            abstract_link = paper.css("a[title='Abstract']::attr(href)").get()
            if not abstract_link:
                continue

            arxiv_id = abstract_link.split("/")[-1]
            if arxiv_id in self._seen_ids:
                continue

            # 获取对应的论文描述部分 (dd元素)
            paper_dd = paper.xpath("following-sibling::dd[1]")
            if not paper_dd:
                continue

            # 提取论文分类信息 - 在subjects部分
            subjects_text = paper_dd.css(".list-subjects .primary-subject::text").get()
            if not subjects_text:
                # 如果找不到主分类，尝试其他方式获取分类
                subjects_text = paper_dd.css(".list-subjects::text").get()

            if subjects_text:
                # 解析分类信息，通常格式如 "Computer Vision and Pattern Recognition (cs.CV)"
                # 提取括号中的分类代码
                categories_in_paper = re.findall(r'\(([^)]+)\)', subjects_text)

                # 检查论文分类是否与目标分类有交集
                paper_categories = set(categories_in_paper)
                if not paper_categories.intersection(self.target_categories):
                    self.logger.debug(f"Skipped paper {arxiv_id} with categories {paper_categories} (not in target {self.target_categories})")
                    continue
            else:
                # 如果无法获取分类信息，记录警告但仍然返回论文（保持向后兼容）
                self.logger.warning(f"Could not extract categories for paper {arxiv_id}, including anyway")

            self._seen_ids.add(arxiv_id)
            entries.append((arxiv_id, paper_dd))
        return entries

    def _listing_ids(self, response) -> list:
        """Extract qualifying arXiv ids from one listing page (no network)."""
        return [arxiv_id for arxiv_id, _ in self._listing_entries(response)]

    def closed(self, reason):
        if not self.listing_report:
            return
        # Scrapy may exit successfully even if one category failed to load.
        # Only a complete, consistent batch gets a date for the workflow.
        dates = set(self.listing_dates.values())
        if (
            reason != "finished"
            or self.listing_dates.keys() != set(self.start_urls)
            or len(dates) != 1
        ):
            self.logger.error("Incomplete or inconsistent arXiv listings: %s", self.listing_dates)
            return
        Path(self.listing_report).write_text(dates.pop() + "\n", encoding="utf-8")

    def parse(self, response):
        listing_date = None
        if self.listing_report:
            heading = response.css("#dlpage h3").xpath("normalize-space(.)").get()
            listing_date = datetime.strptime(
                heading or "", "Showing new listings for %A, %d %B %Y"
            ).date().isoformat()
            self.logger.info("%s: listing date %s", response.url, listing_date)

        entries = self._listing_entries(response)
        inline_records = []
        fallback_ids = []
        for arxiv_id, paper_dd in entries:
            record = self._parse_dd_metadata(arxiv_id, paper_dd)
            if record is not None:
                inline_records.append(record)
            else:
                fallback_ids.append(arxiv_id)

        self.logger.info(
            f"{response.url}: {len(entries)} new paper(s) "
            f"({len(inline_records)} parsed inline, {len(fallback_ids)} via API fallback)"
        )
        yield from inline_records
        if fallback_ids:
            yield from self._fetch_metadata(fallback_ids)
        if listing_date is not None:
            self.listing_dates[response.url] = listing_date

    def _fetch_metadata(self, ids):
        """Fetch full metadata in batches and yield one record per paper.

        Batched id_list lookup: one request covers METADATA_PAGE_SIZE papers
        instead of one request per paper (the old pipeline behaviour, which
        made a 1200-paper day take ~1 hour of 3s-spaced requests).
        """
        for start in range(0, len(ids), self.METADATA_PAGE_SIZE):
            chunk = ids[start:start + self.METADATA_PAGE_SIZE]
            try:
                results = list(self._client.results(arxiv.Search(id_list=chunk)))
            except Exception as error:
                # The client already retried internally. Dropping a whole chunk
                # silently would lose up to 100 papers, so log loudly.
                self.logger.error(
                    f"Metadata fetch failed for {len(chunk)} ids "
                    f"({chunk[0]}..{chunk[-1]}): {error}"
                )
                continue

            returned = set()
            for paper in results:
                # e.g. "2610.19007v1" -> "2610.19007"
                arxiv_id = paper.get_short_id().rsplit("v", 1)[0]
                returned.add(arxiv_id)
                yield {
                    "id": arxiv_id,
                    "categories": paper.categories,
                    "pdf": f"https://arxiv.org/pdf/{arxiv_id}",
                    "abs": f"https://arxiv.org/abs/{arxiv_id}",
                    "authors": [a.name for a in paper.authors],
                    "title": paper.title,
                    "comment": paper.comment,
                    "summary": paper.summary,
                }

            missing = sorted(set(chunk) - returned)
            if missing:
                self.logger.warning(
                    f"{len(missing)} id(s) returned no metadata (withdrawn?): {missing}"
                )
