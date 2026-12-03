"""Fetch a web page and return its readable text.

The page is untrusted, and so is the URL (the model picks it, and the model
may have read hostile text). So before any request we check the URL is safe,
and we strip the places where injected instructions usually hide.

Which URLs a given lead may fetch (the lead's own domain, or URLs its
searches returned) is decided in agent.py, because that depends on the run.
This file only enforces rules that hold for every fetch.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx

TIMEOUT_S = 10
MAX_BYTES = 1_000_000  # stop downloading after 1 MB
MAX_CHARS = 5_000  # SPEC: page text is capped at 5,000 characters
MAX_REDIRECTS = 3
ALLOWED_CONTENT_TYPES = ("text/html", "text/plain", "application/xhtml+xml")
# Some sites refuse requests with no browser-like User-Agent.
USER_AGENT = "Mozilla/5.0 (compatible; LEO-research/1.0)"


class FetchError(Exception):
    """Raised when a URL is refused or the page can't be read."""


def fetch_page(url: str) -> str:
    """Return the page's visible text, capped at 5,000 characters."""
    html, content_type = _download(url)
    if "html" in content_type:
        text = html_to_text(html)
    else:
        text = _collapse_whitespace(html)
    return text[:MAX_CHARS]


# --- URL safety -------------------------------------------------------------

def check_url_safe(url: str) -> None:
    """Refuse non-http(s) URLs and hosts that resolve to private addresses.

    This is an SSRF guard (Server-Side Request Forgery): without it, a page
    could steer the agent into requesting http://localhost/... or the cloud
    metadata address 169.254.169.254 from inside our own network.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise FetchError(f"Only http(s) URLs are allowed: {url}")
    if not parsed.hostname:
        raise FetchError(f"URL has no host: {url}")
    try:
        # getaddrinfo returns every address the name resolves to (IPv4 and
        # IPv6). All of them must be public, or a mix could sneak one past.
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or None)
    except socket.gaierror as e:
        raise FetchError(f"Can't resolve host {parsed.hostname}: {e}") from e
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        # is_global is False for private, loopback, link-local, reserved etc.
        if not address.is_global:
            raise FetchError(f"Refusing non-public address {address} for {parsed.hostname}")
    # Known limit: httpx resolves the name again when it connects, so a DNS
    # server that changes its answer in between ("DNS rebinding") could
    # still get through. Closing that needs pinning the IP, which is more
    # than v1 needs, since nothing reachable here holds secrets.


# --- Download ---------------------------------------------------------------

def _download(url: str) -> tuple[str, str]:
    """GET the URL, following redirects by hand so each hop is re-checked."""
    with httpx.Client(timeout=TIMEOUT_S, headers={"User-Agent": USER_AGENT}) as client:
        for _ in range(MAX_REDIRECTS + 1):
            check_url_safe(url)
            # stream=True: read the body in chunks so we can stop at 1 MB
            # instead of downloading a huge file into memory first.
            with client.stream("GET", url, follow_redirects=False) as resp:
                if resp.is_redirect:
                    url = urljoin(url, resp.headers.get("location", ""))
                    continue
                resp.raise_for_status()
                content_type = resp.headers.get("content-type", "").lower()
                if not content_type.startswith(ALLOWED_CONTENT_TYPES):
                    raise FetchError(f"Not a text page ({content_type or 'unknown type'}): {url}")
                body = _read_capped(resp)
                return body.decode(resp.charset_encoding or "utf-8", errors="replace"), content_type
    raise FetchError(f"Too many redirects: {url}")


def _read_capped(resp: httpx.Response) -> bytes:
    chunks: list[bytes] = []
    size = 0
    for chunk in resp.iter_bytes():
        chunks.append(chunk)
        size += len(chunk)
        if size >= MAX_BYTES:
            break  # keep what we have; the text is capped anyway
    return b"".join(chunks)[:MAX_BYTES]


# --- HTML -> text -----------------------------------------------------------

# Tags whose content is never visible text. Injected instructions often hide
# in these (or in hidden elements) where a human reader would never see them.
# (Not <head>: HTML lets pages omit </head>, and skipping it would then drop
# the whole page. Its scripts/styles are skipped anyway; <title> is useful.)
SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "iframe", "object"}
# Tags with no closing tag, so they never go on the open-tag stack.
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
# Tags that start a new line in the text, so words don't run together.
BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "header", "footer", "td", "th", "title"}
HIDDEN_STYLE_RE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)


class _TextExtractor(HTMLParser):
    """Collects visible text. HTMLParser ignores comments unless we override
    handle_comment, so <!-- ... --> is already dropped."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)  # turns &amp; into & etc.
        self.parts: list[str] = []
        # Stack of (tag, hidden) for every open element. Text is kept only
        # when no open element is hidden.
        self.stack: list[tuple[str, bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in BLOCK_TAGS:
            self.parts.append("\n")
        if tag in VOID_TAGS:
            return
        self.stack.append((tag, tag in SKIP_TAGS or _is_hidden(attrs)))

    def handle_endtag(self, tag: str) -> None:
        # Real-world HTML often leaves tags unclosed. Pop back to the
        # matching open tag; ignore a stray closing tag with no opener.
        if any(open_tag == tag for open_tag, _ in self.stack):
            while self.stack and self.stack.pop()[0] != tag:
                pass
        if tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not any(hidden for _, hidden in self.stack):
            self.parts.append(data)


def _is_hidden(attrs: list[tuple[str, str | None]]) -> bool:
    attr = {name.lower(): (value or "") for name, value in attrs}
    return (
        "hidden" in attr
        or attr.get("aria-hidden", "").lower() == "true"
        or bool(HIDDEN_STYLE_RE.search(attr.get("style", "")))
    )


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    return _collapse_whitespace("".join(parser.parts))


def _collapse_whitespace(text: str) -> str:
    """Squash runs of spaces, and drop blank lines, to save tokens."""
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)
