#!/usr/bin/env python3
"""Search the Ascend C development documentation's page index and fetch static HTML."""
from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import search_ascend_docs as community

BASE_URL = "https://asc.gitcode.com"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
PREVIEW_NOTICE = "Development documentation; verify compatibility against the target CANN release."


def safe_url(value: str) -> str:
    url = urljoin(BASE_URL, value)
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != "asc.gitcode.com"
            or parsed.username is not None or parsed.password is not None
            or parsed.port not in (None, 443)):
        raise community.DocsSearchError(f"refusing documentation URL: {url}")
    return quote(url, safe=":/?#%=&+@,;~-._")


class SiteRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, safe_url(newurl))


OPENER = build_opener(SiteRedirectHandler())


def get(url: str, timeout: float) -> tuple[bytes, str, str]:
    url = safe_url(url)
    try:
        with OPENER.open(Request(url, headers={"User-Agent": community.USER_AGENT}), timeout=timeout) as response:
            final_url = safe_url(response.geturl())
            body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise community.DocsSearchError("documentation response exceeds size limit")
            return body, response.headers.get_content_charset() or "utf-8", final_url
    except (HTTPError, URLError, TimeoutError) as exc:
        raise community.DocsSearchError(f"request failed for {url}: {exc}") from exc


def load_site_data(timeout: float) -> dict[str, Any]:
    html = get(BASE_URL, timeout)[0].decode("utf-8")
    match = re.search(r'src="(/assets/chunks/metadata\.[^"/]+\.js)"', html)
    if not match:
        raise community.DocsSearchError("VitePress metadata asset not found")
    metadata = get(safe_url(match[1]), timeout)[0].decode("utf-8")
    match = re.search(r'window\.__VP_SITE_DATA__\s*=\s*JSON\.parse\(("(?:\\.|[^"\\])*")\)', metadata)
    if not match:
        raise community.DocsSearchError("VitePress site data not found")
    data = json.loads(json.loads(match[1]))
    if not isinstance(data, dict) or not isinstance(data.get("themeConfig"), dict):
        raise community.DocsSearchError("unexpected VitePress site data shape")
    return data["themeConfig"]


def search_documents(keyword: str, *, max_results: int, timeout: float) -> list[dict[str, Any]]:
    config = load_site_data(timeout)
    terms = community._query_terms(keyword)
    candidates = {}

    def visit(node):
        if isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, dict):
            link = node.get("link", "")
            title = node.get("unnumberedText") or node.get("text", "")
            if isinstance(link, str) and link.startswith(("/api/", "/guide/")):
                path = link.split("#", 1)[0]
                filename = path.rsplit("/", 1)[-1]
                searchable = (title + " " + filename).casefold()
                if terms and all(term.casefold() in searchable for term in terms):
                    url = safe_url(path if path.endswith(".html") else path + ".html")
                    # Prefer architecture-specific leaves over navigation and deprecated APIs.
                    is_index = filename == path.rsplit("/", 2)[-2]
                    rank = ("deprecated" in path, bool(node.get("items")) or is_index,
                            filename.casefold() != keyword.casefold(), url)
                    candidates[url] = (rank, {
                        "title": title, "url": url,
                        "build": config.get("documentationBuild", {}),
                        "compatibility_notice": PREVIEW_NOTICE,
                        "content_trust": community.CONTENT_TRUST,
                        "content_notice": community.CONTENT_NOTICE,
                    })
            for value in node.values():
                if isinstance(value, (dict, list)):
                    visit(value)

    visit(config.get("sidebar", {}))
    return [item for _, item in sorted(candidates.values(), key=lambda pair: pair[0])][:max_results]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("keyword", help="API symbol or terms in a page title (not full-text search)")
    parser.add_argument("--max-results", type=community._bounded_int(1, 10), default=5)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--full-content", action="store_true")
    parser.add_argument("--timeout", type=float, default=15)
    args = parser.parse_args(argv)
    output = {"success": False, "source": BASE_URL, "query": args.keyword,
              "search_scope": "page_titles_and_api_names", "results": [],
              "compatibility_notice": PREVIEW_NOTICE,
              "content_trust": community.CONTENT_TRUST, "content_notice": community.CONTENT_NOTICE}
    try:
        results = search_documents(args.keyword, max_results=args.max_results, timeout=args.timeout)
        errors = 0
        if args.fetch or args.full_content:
            for result in results:
                try:
                    result["document"] = community.fetch_document(
                        result, args.keyword, timeout=args.timeout, full_content=args.full_content, get=get)
                except community.DocsSearchError as exc:
                    result["document_error"] = str(exc)
                    errors += 1
        output.update(results=results, count=len(results), success=bool(results) and not errors,
                      fetch_error_count=errors, partial_success=bool(results) and bool(errors))
        code = 1 if errors else (0 if results else 2)
    except (community.DocsSearchError, ValueError, UnicodeError) as exc:
        output["error"] = str(exc)
        code = 1
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
