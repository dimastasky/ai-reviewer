"""JSON APIs on fixed origins. Never print an API body or an authorization header."""

import json
import time
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class Incomplete(RuntimeError):
    """A bounded or inaccessible source cannot support a complete review."""


class ApiError(RuntimeError):
    def __init__(self, service, status):
        self.status = status
        super().__init__(f"{service}: HTTP {status}" if status else f"{service}: network error")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def public_document(url):
    req = Request(url, headers={"User-Agent": "github-pr-ai-reviewer", "Accept": "text/html,text/plain"})
    try:
        with build_opener(NoRedirect()).open(req, timeout=12) as response:
            mime = response.headers.get_content_type()
            if mime not in ("text/html", "text/plain", "text/markdown"):
                return ""
            data = response.read(1_000_001)
            if len(data) > 1_000_000:
                return ""
            text = data.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
    except (URLError, TimeoutError, OSError, LookupError):
        return ""
    if mime == "text/html":
        parser = PageText()
        parser.feed(text)
        text = " ".join(parser.parts)
    return " ".join(text.split())


def request_json(service, url, headers, method="GET", data=None, retry=False):
    body = None if data is None else json.dumps(data, ensure_ascii=False).encode()
    req = Request(url, data=body, method=method, headers={
        "User-Agent": "github-pr-ai-reviewer", "Content-Type": "application/json", **headers,
    })
    opener = build_opener(NoRedirect())
    for attempt in range(3):
        try:
            with opener.open(req, timeout=180 if service == "OpenAI" else 45) as response:
                raw = response.read(24_000_001)
            if len(raw) > 24_000_000:
                raise Incomplete(f"{service}: ответ превышает лимит чтения")
            try:
                return json.loads(raw) if raw else None
            except ValueError:
                raise Incomplete(f"{service} вернул некорректный JSON") from None
        except HTTPError as error:
            status = error.code
            error.close()
            if status not in (429, 500, 502, 503, 504) or not retry or attempt == 2:
                raise ApiError(service, status) from None
        except (URLError, TimeoutError, OSError):
            if not retry or attempt == 2:
                raise ApiError(service, 0) from None
        time.sleep(2 ** attempt)
