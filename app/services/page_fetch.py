"""Optional: fetch a page's title / description / leading text as a short summary."""
import re

import requests
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36 BookmarkTagger/1.0")
MAX_BYTES = 2_000_000


def summarize_html(html: str, text_chars: int = 500) -> str:
    soup = BeautifulSoup(html, "html.parser")
    parts = []
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    if title:
        parts.append(f"標題: {title}")
    desc = ""
    for attrs in ({"name": "description"}, {"property": "og:description"},
                  {"name": "og:description"}, {"name": "twitter:description"}):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content", "").strip():
            desc = tag["content"].strip()
            break
    if desc:
        parts.append(f"描述: {desc}")
    for t in soup(["script", "style", "noscript", "template", "svg", "head", "nav", "footer"]):
        t.decompose()
    body = soup.body or soup
    text = re.sub(r"\s+", " ", body.get_text(" ", strip=True)).strip()
    if text:
        parts.append(f"內文: {text[:text_chars]}")
    return "\n".join(parts)


def fetch(url: str, timeout: float = 8) -> str | None:
    """Return a summary string or None. Never raises."""
    try:
        if not url or not url.lower().startswith(("http://", "https://")):
            return None
        r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"},
                         timeout=timeout, stream=True, allow_redirects=True)
        ctype = r.headers.get("Content-Type", "")
        if r.status_code >= 400 or ("html" not in ctype and "xml" not in ctype and ctype):
            r.close()
            return None
        raw = b""
        for chunk in r.iter_content(65536):
            raw += chunk
            if len(raw) > MAX_BYTES:
                break
        r.close()
        enc = r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else None
        enc = enc or r.apparent_encoding or "utf-8"
        html = raw.decode(enc, errors="replace")
        summary = summarize_html(html)
        return summary or None
    except Exception:
        return None


def fetch_and_cache(conn, bookmark_id: int, url: str, timeout: float = 8, force=False) -> str | None:
    """Return cached bookmarks.page_summary or fetch + store it. Never raises."""
    try:
        if not force:
            row = conn.execute("SELECT page_summary FROM bookmarks WHERE id=?", (bookmark_id,)).fetchone()
            if row and row["page_summary"]:
                return row["page_summary"]
        s = fetch(url, timeout=timeout)
        if s:
            conn.execute("UPDATE bookmarks SET page_summary=? WHERE id=?", (s, bookmark_id))
            conn.commit()
        return s
    except Exception:
        return None
