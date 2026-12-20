"""Research step for the article agent.

Before an article is written, this module reads a short list of approved outside pages
(regulators, government, utilities, intergovernmental agencies, industry bodies), keeps the
passages that matter for the topic, and hands them to the writer as the source material.
Nothing here uses a language model, so what the writer sees is exactly what the page said.

Approved domains, topics and their pages live in agent/research_sources.json. Edit that file
to add a source or a topic; no code change is needed.
"""
import datetime as dt
import html
import io
import json
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "agent" / "research_sources.json"

MIN_SOURCES = 2          # fewer readable sources than this and the topic is skipped
MAX_SOURCES = 4          # keeps the prompt inside the free per-minute token limit
PER_SOURCE_CHARS = 1500
UA = {"User-Agent": "Mozilla/5.0 (compatible; NovaMetricsResearch/1.0; +https://www.novametricsgroup.com)",
      "Accept": "text/html,application/pdf,*/*;q=0.8"}

STOP = set("""about above after again against also among because been before being between both could does doing
during each from have having here into just more most much other over same should some such than that their them
then there these they this those through under until very were what when where which while will with would your
solar south africa african installers installer systems system what how why must need""".split())
BOILER = re.compile(r"cookie|subscribe|newsletter|all rights reserved|privacy policy|terms of use|"
                    r"sign in|log in|javascript|skip to|follow us|share this", re.I)


def log(*a):
    print("[research]", *a, flush=True)


def load_config():
    try:
        return json.loads(CONFIG.read_text())
    except Exception as e:                      # a broken file must not stop the other agents
        log("could not read research_sources.json:", e)
        return {"official_domains": [], "industry_domains": [], "publishers": {}, "topics": []}


def _host(url):
    return urlparse(url).netloc.lower().split(":")[0]


def tier(url, cfg=None):
    """'official', 'industry' or None for a url."""
    cfg = cfg or load_config()
    h = _host(url)
    for name in ("official", "industry"):
        if any(h == d or h.endswith("." + d) for d in cfg.get(name + "_domains", [])):
            return name
    return None


def publisher(url, cfg):
    h = _host(url)
    for d, name in cfg.get("publishers", {}).items():
        if h == d or h.endswith("." + d):
            return name
    return h.removeprefix("www.")


# ------------------------------------------------------------------ reading a page
def _strip_html(raw):
    t = re.sub(r"(?is)<(head|script|style|noscript|svg|nav|header|footer|form|aside)\b.*?</\1>", " ", raw)
    t = re.sub(r"(?i)</(p|div|li|h[1-6]|tr|br|section|article)\s*>|<br\s*/?>", "\n", t)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = html.unescape(t)
    return re.sub(r"[ \t\r\f\v\u00a0]+", " ", t)


def _title(raw, fallback):
    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", raw)
    t = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""
    t = re.split(r"\s[|\u2013\u2014-]\s", t)[0].strip()
    return t[:110] or fallback


def _pdf_text(data):
    try:
        from pypdf import PdfReader            # optional: pip install pypdf
    except ImportError:
        return None
    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((p.extract_text() or "") for p in reader.pages[:60])
    except Exception as e:
        log("pdf could not be read:", e)
        return None


def _pdf_link(raw, base, cfg, kw):
    """On a landing page that only links to the real document, find the best approved PDF link."""
    links = []
    for href in re.findall(r"""href=["']([^"']+?\.pdf[^"']*)["']""", raw, re.I):
        full = urljoin(base, html.unescape(href))
        if tier(full, cfg):
            links.append(full)
    if not links:
        return None
    links.sort(key=lambda u: -len({w for w in kw if w in u.lower()}))
    return links[0]


def fetch(url, cfg, kw=None, _depth=0):
    """Return (title, text) for an approved page, or raise RuntimeError with the reason."""
    if tier(url, cfg) is None:
        raise RuntimeError("domain is not on the approved list")
    last = None
    for attempt in range(2):
        try:
            r = requests.get(url, headers=UA, timeout=30, allow_redirects=True)
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code}")
            if tier(r.url, cfg) is None:
                raise RuntimeError("redirected to a domain that is not approved")
            ctype = r.headers.get("content-type", "").lower()
            if "pdf" in ctype or r.url.lower().split("?")[0].endswith(".pdf"):
                text = _pdf_text(r.content)
                if not text:
                    raise RuntimeError("PDF text could not be extracted")
                return urlparse(r.url).path.rsplit("/", 1)[-1][:110], text[:400000]
            raw = r.text[:900000]
            title, text = _title(raw, _host(url)), _strip_html(raw)[:400000]
            if len(text) < 4000 and _depth == 0:                 # landing page: read the document it links to
                pdf = _pdf_link(raw, r.url, cfg, kw or set())
                if pdf:
                    try:
                        _, ptext = fetch(pdf, cfg, kw, _depth=1)
                        return title, ptext
                    except RuntimeError as e:
                        log("linked document skipped:", pdf, "-", e)
            return title, text
        except requests.RequestException as e:
            last = RuntimeError(str(e)[:120])
            time.sleep(2)
        except RuntimeError as e:
            last = e
            break
    raise last or RuntimeError("could not be read")


# ------------------------------------------------------------------ choosing passages
def keywords(topic):
    text = topic.get("angle", "") + " " + " ".join(topic.get("keywords", []))
    return {w for w in re.findall(r"[a-z0-9]{4,}", text.lower()) if w not in STOP}


def passages(text, kw, limit=PER_SOURCE_CHARS):
    """Pick the passages that mention the topic's words most, in their original order."""
    flat = re.sub(r"\s*\n\s*", "\n", text)
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n", flat) if len(s.strip()) > 30]
    chunks, cur = [], ""
    for s in sentences:
        if BOILER.search(s):
            continue
        if cur and len(cur) + len(s) > 420:
            chunks.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip()
    if cur:
        chunks.append(cur)
    scored = []
    for i, c in enumerate(chunks):
        words = set(re.findall(r"[a-z0-9]{4,}", c.lower()))
        hits = len(words & kw)
        digits = min(3, len(re.findall(r"\b\d[\d,.]*\b", c)))
        if len(c.split()) >= 8:
            scored.append((hits * 3 + digits, i, c))
    best, used = [], 0
    for score, i, c in sorted(scored, key=lambda x: (-x[0], x[1])):
        if score <= 0 or used + len(c) > limit:
            continue
        best.append((i, c))
        used += len(c) + 3
    return " ... ".join(c for _, c in sorted(best))


# ------------------------------------------------------------------ the research pack
class NotEnoughSources(RuntimeError):
    pass


def build_pack(topic, search_fn=None, today=None):
    """Read the topic's approved pages. Returns {sources, public, official_text, editor_text, failed}."""
    cfg = load_config()
    today = today or dt.datetime.now(dt.timezone.utc).date().isoformat()
    kw = keywords(topic)
    urls = list(dict.fromkeys(topic.get("urls", [])))
    sources, failed = [], []

    def take(url, how=""):
        if len(sources) >= MAX_SOURCES or any(s["url"] == url for s in sources):
            return
        try:
            title, text = fetch(url, cfg, kw)
        except RuntimeError as e:
            failed.append(f"{url} ({e})")
            log("skipped", url, "-", e)
            return
        picked = passages(text, kw)
        if len(picked) < 200:
            failed.append(f"{url} (nothing relevant to the topic on the page)")
            log("skipped", url, "- nothing relevant")
            return
        sources.append({"url": url, "title": title, "tier": tier(url, cfg), "publisher": publisher(url, cfg),
                        "retrieved": today, "text": picked})
        log("read", url, f"({len(picked)} chars kept){how}")

    for u in urls:
        take(u)
    if len(sources) < 3 and search_fn:                     # optional: look for more approved pages
        try:
            for hit in search_fn(topic.get("angle", "")[:150] + " South Africa 2026"):
                if tier(hit["url"], cfg):
                    take(hit["url"], " (found by search)")
        except Exception as e:
            log("search step skipped:", e)

    if len(sources) < MIN_SOURCES:
        raise NotEnoughSources(f"only {len(sources)} approved source(s) could be read for '{topic.get('key')}' "
                               f"(need {MIN_SOURCES}). Failed: " + ("; ".join(failed) or "none"))
    for s in sources:
        s["label"] = f"[{s['tier']}] {s['publisher']}: {s['title']} (read {s['retrieved']})"
    return {
        "sources": sources,
        "public": [{"url": s["url"], "title": s["title"], "publisher": s["publisher"],
                    "retrieved": s["retrieved"]} for s in sources],
        "official_text": " ".join(s["text"] for s in sources if s["tier"] == "official"),
        "industry_text": " ".join(s["text"] for s in sources if s["tier"] == "industry"),
        "editor_text": "\n".join(f"{s['label']}: {s['text']}" for s in sources),
        "failed": failed,
    }
