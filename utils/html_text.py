"""Readable text from an HTML page, using only the standard library."""
from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin

_SKIP = {"script", "style", "noscript", "template", "svg", "iframe", "nav", "footer"}
_BLOCK = {"p", "div", "br", "li", "tr", "table", "section", "article", "header", "main", "ul",
          "ol", "dl", "dt", "dd", "pre", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "hr"}
_LINKS_MAX = 100


class _Reader(HTMLParser):
    def __init__(self, base: str, skip: set):
        super().__init__(convert_charrefs=True)
        self._base, self._skip_tags = base, skip
        self._skipping: list[str] = []
        self._href: str | None = None
        self._href_text: list[str] = []
        self.out: list[str] = []
        self.links: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._skip_tags:
            self._skipping.append(tag)
        if self._skipping:
            return
        if tag in _BLOCK:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" ")
        elif tag == "a":
            self._href, self._href_text = dict(attrs).get("href"), []

    def handle_startendtag(self, tag, attrs):
        if tag not in self._skip_tags:      # <svg/> has nothing to skip
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in self._skipping:
            # Also drops skipped tags left open inside this one.
            del self._skipping[self._skipping.index(tag):]
            return
        if self._skipping:
            return
        if tag in _BLOCK:
            self.out.append("\n")
        elif tag == "a" and self._href:
            text = " ".join("".join(self._href_text).split())
            url = urljoin(self._base, self._href)
            if text and url.startswith("http") and "#" not in self._href[:1]:
                self.links.append({"text": text[:100], "url": url})
            self._href = None

    def handle_data(self, data):
        if not self._skipping:
            self.out.append(data)
            if self._href:
                self._href_text.append(data)


def is_html(content_type: str, text: str) -> bool:
    if content_type:
        return "html" in content_type.lower()
    return text.lstrip()[:200].lower().startswith(("<!doctype html", "<html"))


def read_html(html: str, base_url: str = "") -> tuple[str, list[dict]]:
    """(text, links) of a page, without scripts, styles, menus and footers."""
    def read(skip):
        reader = _Reader(base_url, skip)
        reader.feed(html)
        reader.close()
        lines = (" ".join(line.split()) for line in "".join(reader.out).split("\n"))
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
        links = list({link["url"]: link for link in reader.links}.values())
        return text, links[:_LINKS_MAX]

    text, links = read(_SKIP)
    if len(text) < 200:     # an unclosed <nav>, or a page that is nothing but one
        full = read(_SKIP - {"nav", "footer"})
        if len(full[0]) > len(text):
            return full
    return text, links
