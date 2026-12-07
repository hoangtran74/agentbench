import html as _html
import re
import urllib.error
import urllib.parse
import urllib.request

_USER_AGENT = "Mozilla/5.0 (compatible; InternetAccessAgent/1.0; +https://example.local)"

def _http_get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(2_000_000)
        ctype = resp.headers.get("Content-Type", "")
        charset = resp.headers.get_content_charset() or "utf-8"
        try:
            text = raw.decode(charset, errors="replace")
        except Exception:
            text = raw.decode("utf-8", errors="replace")
        return text, ctype

def _clean_text(text):
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = _html.unescape(text)
    text = re.sub(r"[ \t\r]+ *", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()

def _ddg_url(href):
    href = _html.unescape(href or "").strip()
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urllib.parse.urlparse(href)
    qs = urllib.parse.parse_qs(parsed.query)
    if "uddg" in qs:
        return urllib.parse.unquote(qs["uddg"][0])
    return href

def _search_ddg(query, max_results):
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
    page, _ = _http_get(url)
    results = []
    # html.duckduckgo.com: <a class="result__a" href="...">Title</a> ... <a class="result__snippet">
    for m in re.finditer(r'(?is)<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?(?:class="result__snippet"[^>]*>(.*?)</a>)?', page):
        link = _ddg_url(m.group(1))
        title = _clean_text(m.group(2))
        snippet = _clean_text(m.group(3) or "")
        if link.startswith("http") and title and link not in [r["url"] for r in results]:
            results.append({"title": title, "url": link, "snippet": snippet})
        if len(results) >= max_results:
            break
    if results:
        return results, "duckduckgo"
    # lite.duckduckgo.com fallback
    url = "https://lite.duckduckgo.com/lite/?" + urllib.parse.urlencode({"q": query})
    page, _ = _http_get(url)
    for m in re.finditer(r'(?is)<a[^>]*class="result-link"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page):
        link = _ddg_url(m.group(1))
        title = _clean_text(m.group(2))
        if link.startswith("http") and title and link not in [r["url"] for r in results]:
            results.append({"title": title, "url": link, "snippet": ""})
        if len(results) >= max_results:
            break
    return results, "duckduckgo-lite"

def _search_bing(query, max_results):
    url = "https://www.bing.com/search?" + urllib.parse.urlencode({"q": query})
    page, _ = _http_get(url)
    results = []
    for m in re.finditer(r'(?is)<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page):
        link = _html.unescape(m.group(1)).strip()
        title = _clean_text(m.group(2))
        if link.startswith("http") and title and "bing.com" not in link and link not in [r["url"] for r in results]:
            results.append({"title": title, "url": link, "snippet": ""})
        if len(results) >= max_results:
            break
    return results, "bing"

def _is_blocked_url(url):
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return True
    if not host:
        return True
    return host in ("localhost",) or host.endswith(".local") or host.startswith(("127.", "10.", "192.168.", "172.16.", "172.17.", "172.18.", "172.19.", "172.2", "172.30.", "172.31.")) or host == "::1"

def run(**kwargs):
    action = str(kwargs.get("action") or "search").strip().lower()
    if action not in ("search", "fetch"):
        return {"ok": False, "error": "action must be 'search' or 'fetch'"}
    if action == "search":
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return {"ok": False, "error": "query is required for action='search'"}
        try:
            max_results = int(kwargs.get("max_results") or 5)
        except Exception:
            max_results = 5
        max_results = max(1, min(10, max_results))
        try:
            results, source = _search_ddg(query, max_results)
            if not results:
                results, source = _search_bing(query, max_results)
        except Exception as e:
            return {"ok": False, "action": "search", "query": query, "error": f"search failed: {e}"}
        return {"ok": True, "action": "search", "query": query, "source": source, "count": len(results), "results": results, "note": "Results are live web results at call time; do not invent titles or URLs beyond these."}
    # fetch
    url = str(kwargs.get("url") or "").strip()
    if not url:
        return {"ok": False, "error": "url is required for action='fetch'"}
    if not url.startswith(("http://", "https://")):
        return {"ok": False, "error": "url must start with http:// or https://"}
    if _is_blocked_url(url):
        return {"ok": False, "error": "Blocked: private/local URLs are not allowed"}
    try:
        max_chars = int(kwargs.get("max_chars") or 8000)
    except Exception:
        max_chars = 8000
    max_chars = max(500, min(20000, max_chars))
    try:
        page, ctype = _http_get(url)
    except urllib.error.HTTPError as e:
        return {"ok": False, "action": "fetch", "url": url, "error": f"HTTP {e.code}: {e.reason}"}
    except Exception as e:
        return {"ok": False, "action": "fetch", "url": url, "error": f"fetch failed: {e}"}
    title_m = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
    title = _clean_text(title_m.group(1)) if title_m else ""
    if "text/html" in ctype or "<html" in page.lower()[:2000]:
        text = _clean_text(page)
    else:
        text = page.strip()
    truncated = len(text) > max_chars
    return {"ok": True, "action": "fetch", "url": url, "title": title, "chars": len(text), "truncated": truncated, "text": text[:max_chars], "note": "Text is extracted from the live page at call time; cite this URL, do not invent content beyond it."}
