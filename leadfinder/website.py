"""Polite crawl of a creator's own website for a published contact email.

For each site the creator links to, it checks that page, the site's home page,
and its contact/about pages, and only trusts emails on pages that belong to the
creator's own domain. That way a link that redirects to Skool, Amazon or a
course platform can't hand back the platform's support address. Obeys
robots.txt, caps page size, never submits forms.
"""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from typing import Callable

from .extract import (LINK_IN_BIO, SHORTENERS, SKIP_DOMAINS, _matches, domain_of, find_emails_in_html,
                      is_platform_email, registrable_domain)

USER_AGENT = "Mozilla/5.0 (compatible; LeadFinder/0.2; +contact-page-lookup)"
MAX_BYTES = 1_500_000
CONTACT_WORDS = ("contact", "about", "collab", "work-with", "workwith", "work with", "partner", "sponsor",
                 "press", "business", "advertis", "media-kit", "mediakit", "booking", "hire", "inquir", "connect")
GUESS_PATHS = ("/contact", "/contact-us", "/about", "/work-with-me", "/pages/contact")

Fetcher = Callable[[str], "tuple[str, str] | None"]  # url -> (final_url, html) or None


def default_fetch(url: str) -> tuple[str, str] | None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.5"})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if "html" not in ctype and "text" not in ctype:
                return None
            raw = resp.read(MAX_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.geturl(), raw.decode(charset, errors="replace")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


class SiteCrawler:
    def __init__(self, fetch: Fetcher | None = None, respect_robots: bool = True, delay: float = 0.3):
        self.fetch = fetch or default_fetch
        self.respect_robots = respect_robots
        self.delay = delay
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    def _allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        parts = urllib.parse.urlparse(url)
        base = f"{parts.scheme}://{parts.netloc}"
        if base not in self._robots:
            got = self.fetch(base + "/robots.txt")
            if got is None:
                self._robots[base] = None  # no robots.txt reachable -> allowed
            else:
                rp = urllib.robotparser.RobotFileParser()
                rp.parse(got[1].splitlines())
                self._robots[base] = rp
        rp = self._robots[base]
        return rp is None or rp.can_fetch(USER_AGENT, url)

    def _get(self, url: str) -> tuple[str, str] | None:
        if not self._allowed(url):
            return None
        got = self.fetch(url)
        if self.delay:
            time.sleep(self.delay)
        return got

    @staticmethod
    def contact_links(base_url: str, page: str, limit: int = 4) -> list[str]:
        site = registrable_domain(domain_of(base_url))
        out: list[str] = []
        for m in re.finditer(r"<a\b[^>]*href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", page, re.I | re.S):
            href, label = m.group(1), re.sub(r"<[^>]+>", " ", m.group(2)).lower()
            if href.lower().startswith(("mailto:", "tel:", "javascript:")):
                continue
            absolute = urllib.parse.urljoin(base_url, href)
            if registrable_domain(domain_of(absolute)) != site:
                continue
            haystack = href.lower() + " " + label
            if any(w in haystack for w in CONTACT_WORDS) and absolute not in out and absolute.rstrip("/") != base_url.rstrip("/"):
                out.append(absolute)
            if len(out) >= limit:
                break
        return out

    def find_emails(self, url: str, max_pages: int = 7) -> tuple[list[str], str]:
        """Return (emails, page_url_where_found) for the creator's site behind `url`."""
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        host = domain_of(url)

        # Resolve shorteners to see whose site it really is.
        first = None
        if _matches(host, SHORTENERS):
            first = self._get(url)
            if not first:
                return [], ""
            url, host = first[0], domain_of(first[0])

        if _matches(host, LINK_IN_BIO):  # one page; any non-platform email on it is theirs
            got = first or self._get(url)
            if not got:
                return [], ""
            emails = [e for e in find_emails_in_html(got[1]) if not is_platform_email(e)]
            return (emails, got[0]) if emails else ([], "")

        if _matches(host, SKIP_DOMAINS):
            return [], ""
        site = registrable_domain(host)
        root = f"https://{site}/"  # the site's home page (servers redirect to www. themselves)

        queue = [url, root] + [urllib.parse.urljoin(root, p) for p in GUESS_PATHS]
        seen: set[str] = set()
        pages = 0
        while queue and pages < max_pages:
            target = queue.pop(0)
            norm = target.rstrip("/").lower()
            if norm in seen:
                continue
            seen.add(norm)
            got = first if (first and target == url) else self._get(target)
            pages += 1
            if not got:
                continue
            final_url, page = got
            if registrable_domain(domain_of(final_url)) != site:
                continue  # redirected off their site (e.g. to Skool/Amazon): not their contact info
            emails = [e for e in find_emails_in_html(page) if not is_platform_email(e)]
            if emails:
                return emails, final_url
            # Real contact links found on the page go to the front of the queue.
            queue = [l for l in self.contact_links(final_url, page) if l.rstrip("/").lower() not in seen] + queue
        return [], ""
