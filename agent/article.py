#!/usr/bin/env python3
"""Nova Metrics weekly article agent.

python agent/article.py generate   -> write one SEO article from approved sources into articles-queue/
python agent/article.py publish    -> copy approved (merged) articles to the website repo, update the
                                      articles index and the sitemap

Nothing reaches the website until the founder merges the pull request that generate opens.
"""
import base64
import datetime as dt
import html
import json
import os
import pathlib
import re
import sys
import time
import xml.etree.ElementTree as ET

import requests

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import editor  # noqa: E402
import research  # noqa: E402
import run as base  # noqa: E402  (shared helpers: env, log, llm, events, gather)

ROOT = base.ROOT
AGENT = base.AGENT
OUT = base.OUT
QUEUE = ROOT / "articles-queue"
ARTICLES = ROOT / "data" / "articles.json"
TODAY = base.TODAY
LOGO = base.LOGO
env, log = base.env, base.log

MIN_WORDS, MAX_WORDS = 450, 1300

# Evergreen topics, in the order they are written. Each one is grounded in pages that already
# exist on the website, so the model never has to rely on its own memory for facts.
TOPICS = [
    {"key": "system-sizing",
     "angle": "How solar installers can size a PV and battery system without guesswork: DC/AC ratio, "
              "battery headroom and backup hours",
     "sources": ["resources/system-sizing-guide.html"]},
    {"key": "proposal-numbers",
     "angle": "How to explain the numbers in a solar proposal so clients trust them: production, "
              "savings, tariff escalation and payback",
     "sources": ["resources/solar-intelligence-guide.html"]},
    {"key": "sseg-cape-town",
     "angle": "What solar installers need for a City of Cape Town SSEG application: the steps from permission to install to the commissioning approval letter",
     "sources": ["agent/sources/cape-town-sseg.md"]},
    {"key": "sseg-ekurhuleni",
     "angle": "What solar installers need for a City of Ekurhuleni SSEG application: the documents, the safety labels and the meter",
     "sources": ["agent/sources/ekurhuleni-sseg.md"]},
    {"key": "proposal-that-sells",
     "angle": "What a solar proposal needs so the client can say yes the same week",
     "sources": ["resources/proposal-guide.html"]},
    {"key": "compliance",
     "angle": "Technical compliance for small-scale embedded generation: what installers should check "
              "before a system goes in",
     "sources": ["resources/technical-compliance-guide.html"]},
    {"key": "site-visit",
     "angle": "A practical site visit checklist for solar installers: confirm the design against what is "
              "actually on the roof",
     "sources": ["resources/site-visit-checklist.html"]},
    {"key": "closing-the-job",
     "angle": "Turning a solar proposal into a signed job: follow-up that respects the client",
     "sources": ["resources/sales-closing-guide.html"]},
    {"key": "battery-backup",
     "angle": "Sizing batteries for backup: how to check that the battery meets what the client actually "
              "asked for",
     "sources": ["resources/system-sizing-guide.html", "resources/solar-intelligence-guide.html"]},
    {"key": "commercial-solar-12b",
     "angle": "The financial case for commercial solar: cash flow, NPV, IRR and the Section 12B incentive "
              "explained for business clients",
     "sources": ["resources/solar-intelligence-guide.html"]},
]

RESI_KEYS = {"system-sizing", "proposal-numbers", "sseg-cape-town", "sseg-ekurhuleni", "proposal-that-sells",
             "compliance", "site-visit", "closing-the-job", "battery-backup"}
RETIRED = {"commercial-solar-12b", "compliance"}   # 12b is replaced by the C&I topics below; "compliance" is retired because Nova Metrics is software, not a compliance body
SEG_LABEL = {"ci": "Commercial & Industrial", "resi": "Residential & small commercial"}

TOPICS += [
    {"key": "ci-nersa-registration",
     "angle": "How the 100 kW line decides whether a grid-connected solar project registers with its distributor or with NERSA",
     "sources": ["agent/sources/ci-nersa-registration.md"]},
    {"key": "ci-section-12b",
     "angle": "How Section 12B treats commercial solar: the 1 megawatt line, the three-year write-off above it, and what to confirm with a tax adviser",
     "sources": ["agent/sources/ci-section-12b.md"]},
    {"key": "ci-load-study",
     "angle": "Why a C&I solar design starts with the client's meter data: what an interval load study tells an EPC before a panel is placed",
     "sources": ["agent/sources/ci-load-study.md"]},
    {"key": "ci-offtaker-credit",
     "angle": "Checking the customer before the design work: how an EPC can screen an offtaker's standing early and keep the decision on record",
     "sources": ["agent/sources/ci-offtaker-credit.md"]},
    {"key": "ci-change-orders",
     "angle": "Handling change orders on a C&I build: the events that justify one, what to record, and how a decision is kept",
     "sources": ["agent/sources/ci-change-orders.md"]},
]
TOPICS += [
    {"key": "ci-qualification",
     "angle": "Qualifying a C&I site and customer before the design work starts: the roof, lease tenure, access and structural load, and a clear pass, flag or fail on record",
     "sources": ["agent/sources/ci-qualification.md"]},
    {"key": "ci-yield-p50-p90",
     "angle": "What P50 and P90 mean on a C&I solar project and why a client and a funder both need to see the range, not a single number",
     "sources": ["agent/sources/ci-yield-p50-p90.md"]},
    {"key": "ci-ppa-or-purchase",
     "angle": "Capital purchase, PPA or lease for a commercial client: what changes for the client, the EPC and the funder, and how to compare them on one cash-flow basis",
     "sources": ["agent/sources/ci-ppa-or-purchase.md"]},
    {"key": "ci-lender-package",
     "angle": "What a funder wants from a C&I solar project file, and how an EPC can build it once from the project record instead of for every request",
     "sources": ["agent/sources/ci-lender-package.md"]},
    {"key": "ci-construction-tracking",
     "angle": "Tracking a C&I build against the contract: milestones planned back from completion, red, amber and green status, weekly reports and handover records",
     "sources": ["agent/sources/ci-construction-tracking.md"]},
]
for _t in TOPICS:
    _t.setdefault("seg", "resi" if _t["key"] in RESI_KEYS else "ci")

# Order of the C&I articles: product and process topics first, rule-based topics (NERSA, section 12B) last,
# so the first articles describe what an EPC does and what the platform organises, not what a regulator says.
_CI_ORDER = ["ci-load-study", "ci-qualification", "ci-yield-p50-p90", "ci-ppa-or-purchase", "ci-offtaker-credit",
             "ci-lender-package", "ci-change-orders", "ci-construction-tracking", "ci-nersa-registration", "ci-section-12b"]
TOPICS.sort(key=lambda t: _CI_ORDER.index(t["key"]) if t["key"] in _CI_ORDER else -1)

# Topics, their approved outside sources and their group (C&I or residential) live in
# agent/research_sources.json. Topics there are written first; the older ones above are the fallback.
_cfg = research.load_config()
RETIRED |= set(_cfg.get("retire", []))
_cfg_topics = [dict(t, sources=t.get("sources", [])) for t in _cfg.get("topics", [])]
_cfg_keys = {t["key"] for t in _cfg_topics}
TOPICS = _cfg_topics + [t for t in TOPICS if t["key"] not in _cfg_keys]
RESI_KEYS |= {t["key"] for t in _cfg_topics if t.get("seg") == "resi"}
for _t in TOPICS:
    _t.setdefault("seg", "resi" if _t["key"] in RESI_KEYS else "ci")

SCHEMA = """

THIS TASK IS A WEBSITE ARTICLE, NOT A SOCIAL POST. Ignore the Format, Content types and Event rules
sections above. All other rules above still apply (company voice, no invention, no prices, no first person).

Write ONE article for the audience named in the user message, built only from the source
material in the user message plus the product facts in the brief.

Article rules:
- Total length 700 to 950 words (not shorter than 650). Short paragraphs, at most 70 words each. 4 or 5 sections.
- Stay on the article_angle. Do not write about equipment standards, NRS 097-2-1, DC/AC ratios, inverters, or
  what makes a system "compliant" or "meets" a standard, even if a source mentions them. Keep the title under
  60 characters.
- Plain-spoken, useful, no hype. Teach first. Mention Solar Intelligence at most once, only where it
  genuinely fits, as a tool that helps. Never mention prices, plans, trials or discounts.
- The source material is a research pack: passages from official bodies (regulators, government, utilities,
  intergovernmental agencies) and industry bodies, each marked [official] or [industry] with its publisher and
  the date it was read. Write for an installer or EPC who wants the real picture: what the regulator or agency
  said, what is happening in the country, and where it fits in Africa and the world when the sources say so.
  The article is NOT a description of Solar Intelligence. When you state what a regulator, law or agency says,
  name the body and the year ("NERSA said in a December 2026 note ..."). If two sources give different
  numbers, report both and say who published each. Never use anything that is not in the pack and never write
  a web address.
- Every fact, figure, standard and rule must come from the source material. If a detail is not in the
  sources, leave it out. Use only numbers that appear in the sources.
- Never mention the partner programme, partner portal, partners, commissions or internal documents.
  Address the reader directly as an installer or EPC.
- Never publish the platform's modelling inputs or default values: no yield per kWp, performance ratio,
  availability, tariff escalation, degradation, discount rate, O&M, battery or round-trip figures, and no
  thresholds the platform uses. Say that the installer types these inputs and cites their source.
- Never describe Solar Intelligence as keeping compliance records, making a system compliant or checking that
  a system "meets" a standard. Describe the information it organises, never a regulatory outcome.
- For C&I articles, close by inviting the reader to request a walkthrough. Never mention free trials or sign-up.
- title: at most 65 characters INCLUDING spaces (count them), with the main search phrase used naturally.
- Do not add ANY number that is not written in the source material: no estimates, averages, percentages
  or counts of your own. If you are not sure a number is in the sources, write the sentence without it.
- slug: lowercase words joined by hyphens, at most 60 characters.
- meta_description: 120 to 158 characters. excerpt: at most 180 characters.
- faq: exactly 3 questions an installer might type into Google, each answer 1 to 3 sentences, taken from
  the article or sources. Never put an example number or capacity in a question or answer (say "a small system", not a figure). Word the questions without "I", "my" or "me" (for example "What DC/AC ratio
  should installers aim for?").
- closing: one or two sentences inviting the reader to see how Solar Intelligence handles this.
- You are given verified_facts. Never state what a law, regulator or standard requires, defines or allows,
  and never write "compliant with" or "aligned to" a standard, unless that exact statement is listed in
  verified_facts or in a source_material passage marked [official]. Text from our own website or from a passage marked [industry] is NOT proof of what a standard or law says: attribute it to the body that said it. Describe what
  Solar Intelligence checks or flags instead (for example "Solar Intelligence flags a ratio outside
  1.0 to 1.5" rather than "the standard requires 1.0 to 1.5").
- If an editor note later asks you to fix a claim and you are sure it is right, keep it and add a key
  "pushback": [{"claim": "...", "reason": "...", "quote": "exact words from the source material"}].
- review_notes: up to 6 short strings. Each names a figure, standard or regulatory statement in the
  article that a human should verify against the source.

Return ONLY a JSON object with exactly these keys:
{"title": "...", "slug": "...", "meta_description": "...", "excerpt": "...", "intro": "...",
 "sections": [{"heading": "...", "paragraphs": ["..."], "bullets": ["..."] }],
 "faq": [{"q": "...", "a": "..."}], "closing": "...", "review_notes": ["..."]}
"bullets" may be an empty list. Use plain text only: no HTML, no markdown, no brackets."""

BANNED = re.compile(
    r"guarantee|number one|#1\b|best-in-class|bankable|creditworth|approved by (a|the) lender|\bAI\b|revolutionary|game.?changer|supabase|\bRLS\b|"
    r"edge function|api key|our (customers|clients)|customers say|clients (tell|told) us|testimonial|"
    r"case study|compliance records?|(stay|stays|staying|remain|remains|keep|keeps)\s+(you\s+|your\s+\w+\s+|them\s+)?compliant|\bpartner(s|ship)?\b|\bcommissions?\b|free trial|\bdiscounts?\b(?! rate| future| cash| the| each| them| these| those| expected)|per month|/month|"
    r"(?-i:\bR\s?\d)", re.I)


def banned_hits(text):
    """The exact words that tripped the filter, so the writer can be told precisely what to remove."""
    seen = []
    for m in BANNED.finditer(text):
        w = m.group(0).strip()
        if w.lower() not in [s.lower() for s in seen]:
            seen.append(w)
    return seen[:8]


def clean_source(t):
    """The website guides are written for partners. Strip that wording before the writer sees it,
    so it is never tempted to repeat it (and the numbers check still sees the same text)."""
    t = re.sub(r"(?i)\b(back to portal|partner (network|resource|programme|program|portal))\b", " ", t)
    t = re.sub(r"(?i)\bwhere partners see this\b", "How proposals present this", t)
    t = re.sub(r"(?i)\bpartners\b", "installers", t)
    t = re.sub(r"(?i)\bpartner\b", "installer", t)
    t = re.sub(r"(?i)\bcommissions?\b(?!ing)", "", t)
    return re.sub(r"\s+", " ", t).strip()


def scrub(x):
    """Quietly repair harmless formatting slips instead of rejecting a whole article for them."""
    if isinstance(x, str):
        x = re.sub(r"</?[A-Za-z][^>]*>", "", x)                  # stray html tags
        x = x.replace("**", "").replace("__", "")
        x = re.sub(r"(?m)^\s*#+\s*", "", x)
        x = re.sub(r"\[\d+\]", "", x)                           # citation marks like [1]
        x = x.replace("[", "(").replace("]", ")").replace("{", "(").replace("}", ")")
        x = re.sub(r"\s*>=\s*", " at least ", x)
        x = re.sub(r"\s*<=\s*", " at most ", x)
        x = re.sub(r"\s*<\s*(?=\d)", " under ", x)
        x = re.sub(r"\s*>\s*(?=\d)", " over ", x)
        return re.sub(r"[ \t]{2,}", " ", x).strip()
    if isinstance(x, list):
        return [scrub(i) for i in x]
    if isinstance(x, dict):
        return {k: scrub(v) for k, v in x.items()}
    return x


def coerce(res):
    """Models sometimes wrap the article in a list or in {"article": {...}}. Unwrap it."""
    for _ in range(3):
        if isinstance(res, list):
            res = next((i for i in res if isinstance(i, dict)), res[0] if res else {})
        elif isinstance(res, dict) and "title" not in res and len(res) <= 3:
            inner = next((v for v in res.values() if isinstance(v, (dict, list))), None)
            if inner is None:
                break
            res = inner
        else:
            break
    return res if isinstance(res, dict) else {}


# ----------------------------------------------------------------- history
def load_articles():
    try:
        return json.loads(ARTICLES.read_text())
    except Exception:
        return []


def save_articles(items):
    ARTICLES.parent.mkdir(parents=True, exist_ok=True)
    ARTICLES.write_text(json.dumps(items, indent=2, ensure_ascii=False))


# ----------------------------------------------------------- site repo I/O
def site_repo():
    return env("SITE_REPO", "Kharst/novametricsgroup.github.io")


def site_headers(raw=False):
    h = {"Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json"}
    if env("SITE_REPO_TOKEN"):
        h["Authorization"] = "Bearer " + env("SITE_REPO_TOKEN")
    return h


def strip_html(h, limit=7000):
    h = re.sub(r"(?is)<(script|style|noscript|head).*?</\1>", " ", h)
    t = re.sub(r"<[^>]+>", " ", h)
    return re.sub(r"\s+", " ", html.unescape(t)).strip()[:limit]


def read_site_file(path):
    """Read a file from the (private) website repo; fall back to the live site."""
    url = f"https://api.github.com/repos/{site_repo()}/contents/{path}"
    try:
        r = requests.get(url, headers=site_headers(raw=True), timeout=30)
        r.raise_for_status()
        return r.text
    except Exception as e:
        log("repo read failed for", path, "-", e)
    live = env("SITE_URL", "https://www.novametricsgroup.com").rstrip("/")
    r = requests.get(f"{live}/{re.sub(r'[.]html$', '', path)}", timeout=30,
                     headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    return r.text


def site_get(path):
    r = requests.get(f"https://api.github.com/repos/{site_repo()}/contents/{path}",
                     headers=site_headers(), timeout=30)
    if r.status_code == 404:
        return None, None
    r.raise_for_status()
    j = r.json()
    return base64.b64decode(j["content"]), j["sha"]


def site_put(path, data, message):
    _, sha = site_get(path)
    body = {"message": message, "content": base64.b64encode(data).decode()}
    if sha:
        body["sha"] = sha
    branch = env("SITE_BRANCH")
    if branch:
        body["branch"] = branch
    r = requests.put(f"https://api.github.com/repos/{site_repo()}/contents/{path}",
                     headers=site_headers(), json=body, timeout=60)
    if r.status_code in (401, 403, 404):
        sys.exit(f"Could not write {path} to {site_repo()} (HTTP {r.status_code}). "
                 "SITE_REPO_TOKEN needs 'Contents: Read and write' on the website repository.")
    r.raise_for_status()


# ------------------------------------------------------------ model calls
PAUSE = int(env("ARTICLE_PAUSE", "55"))     # minimum seconds between article requests (free tier: 8000 tokens a minute)
WAIT_BUDGET = int(env("ARTICLE_WAIT_BUDGET", "480"))
_last_call = 0.0
_waited = 0


_model = None


def pick_article_model(url, hdr):
    """Long articles need a plain (non-'thinking') model; fall back to the shared pick."""
    ids = [m["id"] for m in requests.get(url + "/models", headers=hdr, timeout=30).json()["data"]]
    log("models available:", ", ".join(ids))
    skip = re.compile(r"whisper|guard|tts|embed|vision|distil|preview", re.I)
    for pat in ("llama-3.3-70b", "llama-3.1-70b", "70b"):
        for i in ids:
            if pat in i and not skip.search(i):
                return i
    return base.pick_model(url, hdr)


def model_call(msgs):
    """One request to the free model. Prints the reason if the service refuses."""
    global _model
    url = env("LLM_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
    hdr = {"Authorization": "Bearer " + env("LLM_API_KEY")}
    if not _model:
        _model = env("ARTICLE_MODEL") or pick_article_model(url, hdr)
        log("article model:", _model)
    global _last_call
    gap = PAUSE - (time.monotonic() - _last_call)
    if _last_call and gap > 0:
        log(f"resting {gap:.0f}s to stay under the free per-minute limit")
        time.sleep(gap)
    body = {"model": _model, "messages": msgs, "temperature": 0.6,
            "response_format": {"type": "json_object"}}
    if "gpt-oss" in _model:
        body["reasoning_effort"] = "low"      # these models otherwise spend the budget thinking
    r = requests.post(url + "/chat/completions", headers=hdr, timeout=180, json=body)
    _last_call = time.monotonic()
    if not r.ok:
        log(f"model said HTTP {r.status_code} ({_model}):", r.text[:700])
        r.raise_for_status()
    return coerce(json.loads(r.json()["choices"][0]["message"]["content"]))


def ask(msgs):
    """Call the model. Wait and retry if it is busy, retry if it returns a broken reply."""
    global _waited
    broken = 0
    for attempt in range(10):
        try:
            return model_call(msgs)
        except (json.JSONDecodeError, KeyError, IndexError):
            kind, code = "broken", 0
        except requests.HTTPError as e:
            r = e.response
            code = r.status_code if r is not None else 0
            body = (r.text if r is not None else "").lower()
            if code == 400 and ("json" in body or "generate" in body):
                kind = "broken"
            elif code in (429, 500, 502, 503, 504):
                kind = "busy"
            else:
                raise
        if kind == "broken":
            broken += 1
            if broken > 3:
                raise RuntimeError("The model keeps returning a broken reply; try again later.")
            log(f"broken reply from the model; trying again ({broken}/3)")
            time.sleep(8)
            continue
        try:
            wait = float(r.headers.get("retry-after")) + 3
        except Exception:
            wait = 25 * (attempt + 1)
        wait = min(wait, 90)
        if _waited + wait > WAIT_BUDGET:
            raise RuntimeError("The free model stayed busy too long; try again in a few minutes.")
        _waited += wait
        log(f"model busy (HTTP {code}); waiting {wait:.0f}s before trying again")
        time.sleep(wait)
    raise RuntimeError("The model did not answer.")


# ------------------------------------------------------------- tidy-up
def fit(text, lo, hi):
    """Trim text to at most hi characters, preferring a sentence end, then a word boundary."""
    text = " ".join(str(text).split())
    if len(text) <= hi:
        return text
    cut = text[:hi + 1]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    if end >= lo - 1:
        return cut[:end + 1]
    cut = cut[:hi - 1].rsplit(" ", 1)[0].rstrip(",;:- ")
    return cut + "\u2026"


def tidy(s):
    """Remove a stray closing quote mark that the model sometimes leaves at the end of a paragraph."""
    s = s.strip()
    for op, cl in (("\u201c", "\u201d"), ('"', '"')):
        while s.endswith(cl) and s.count(cl) > s.count(op) if op != cl else (s.endswith(cl) and s.count(cl) % 2 == 1):
            s = s[:-1].rstrip()
    while s.startswith("\u201d"):
        s = s[1:].lstrip()
    return s


def shorten_title(t, limit=65):
    """Titles over the limit are cut in code; the model cannot count characters."""
    t = " ".join(str(t).split())
    if len(t) <= limit:
        return t
    for sep in (": ", " \u2014 ", " - ", " | ", ", "):
        head = t.split(sep)[0]
        if sep in t and 25 <= len(head) <= limit:
            return head.rstrip(" .,:;-")
    cut = t[:limit + 1].rsplit(" ", 1)[0]
    words = cut.split()
    while len(words) > 3 and words[-1].lower() in {"a", "an", "the", "of", "for", "to", "and", "or", "with", "in", "on", "at", "by", "is", "are"}:
        words.pop()
    return " ".join(words).rstrip(" .,:;-")


def normalise(a):
    """The model cannot count characters reliably, so fix lengths in code."""
    for k in ("intro", "closing"):
        if isinstance(a.get(k), str):
            a[k] = tidy(a[k])
    for sec in a.get("sections", []) if isinstance(a.get("sections"), list) else []:
        if isinstance(sec, dict):
            sec["paragraphs"] = [tidy(x) if isinstance(x, str) else x for x in sec.get("paragraphs", [])]
            sec["bullets"] = [tidy(x) if isinstance(x, str) else x for x in sec.get("bullets", [])]
    for f in a.get("faq", []) if isinstance(a.get("faq"), list) else []:
        if isinstance(f, dict):
            for k in ("q", "a"):
                if isinstance(f.get(k), str):
                    f[k] = tidy(f[k])
    t = " ".join(a["title"].split())
    if len(t) > 70:
        for sep in (": ", " \u2014 ", " - ", " | "):
            if sep in t and len(t.split(sep)[0]) >= 25:
                t = t.split(sep)[0]
                break
    a["title"] = t.rstrip(" .,:;-")           ; a["title"] = shorten_title(a["title"])
    meta = " ".join(a["meta_description"].split())
    if len(meta) < 120:
        meta = " ".join((meta + " " + a["excerpt"]).split())
    if len(meta) < 120:
        meta = " ".join((meta + " " + a["intro"]).split())
    a["meta_description"] = fit(meta, 120, 158)
    a["excerpt"] = fit(a["excerpt"], 100, 178)


# ---------------------------------------------------------------- validate
def all_text(a):
    parts = [a.get("title", ""), a.get("meta_description", ""), a.get("excerpt", ""),
             a.get("intro", ""), a.get("closing", "")]
    for s in a.get("sections", []):
        parts += [s.get("heading", "")] + list(s.get("paragraphs", [])) + list(s.get("bullets", []))
    for f in a.get("faq", []):
        parts += [f.get("q", ""), f.get("a", "")]
    return [p for p in parts if isinstance(p, str)]


def word_count(a):
    body = [a["intro"], a["closing"]]
    for s in a["sections"]:
        body += [s["heading"]] + s["paragraphs"] + s.get("bullets", [])
    for f in a["faq"]:
        body += [f["q"], f["a"]]
    return len(" ".join(body).split())


def limit_name(a, keep=4):
    """Repair overuse of the product name in code instead of rejecting the whole draft:
    keep the first few mentions, then say "the platform"."""
    skip = ("slug", "review_notes", "pushback")
    count = [0]

    def fix(s):
        def rep(m):
            count[0] += 1
            if count[0] <= keep:
                return m.group(0)
            before = s[:m.start()].rstrip()
            return "The platform" if (not before or before[-1] in ".!?") else "the platform"
        return re.sub(r"Solar Intelligence", rep, s)

    def walk(x):
        if isinstance(x, str):
            return fix(x)
        if isinstance(x, list):
            return [walk(i) for i in x]
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()}
        return x

    for k in list(a.keys()):
        if k not in skip:
            a[k] = walk(a[k])


def voice_hits(text):
    """Real first-person uses only, with a little context. Roman numerals such as 'Phase I' and the noun 'mine' are fine."""
    out = []
    for m in re.finditer(r"\bI(?:['\u2019](?:m|ve|d|ll))?\b", text):
        before = text[max(0, m.start() - 12):m.start()].lower()
        if re.search(r"(phase|part|type|class|category|schedule|annexure|tier|stage|group|level|table|chapter|item|appendix|volume)\s$", before):
            continue
        if text[m.end():m.end() + 1] == "-" or text[max(0, m.start() - 1):m.start()] in ("-", "&"):
            continue
        out.append("'" + text[max(0, m.start() - 25):m.end() + 25].replace("\n", " ").strip() + "'")
    for m in re.finditer(r"\b(?:me|my|myself|mine)\b", text, re.I):
        word = m.group(0)
        before = text[max(0, m.start() - 14):m.start()].lower()
        if word.lower() == "mine" and re.search(r"\b(a|an|the|any|each|every|this|that|their|one|per|coal|gold|open-pit|platinum|chrome|iron|diamond|deep|opencast)\s$", before):
            continue
        if word == "ME":
            continue
        out.append("'" + text[max(0, m.start() - 25):m.end() + 25].replace("\n", " ").strip() + "'")
    return out


def validate(a, corpus, stand, used_slugs):
    errs = []
    if not isinstance(a, dict) or not a:
        return ["the reply must be one JSON object with title, slug, meta_description, excerpt, intro, "
                "sections, faq, closing and review_notes"]
    a.update(scrub({k: v for k, v in a.items() if k != "pushback"}))
    try:
        for k in ("title", "slug", "meta_description", "excerpt", "intro", "closing"):
            if not isinstance(a.get(k), str) or not a[k].strip():
                errs.append(f"missing {k}")
        secs = a.get("sections")
        if not isinstance(secs, list) or not 3 <= len(secs) <= 7:
            errs.append("need 4 or 5 sections")
        else:
            for s in secs:
                if not isinstance(s.get("heading"), str) or not isinstance(s.get("paragraphs"), list) \
                        or not s["paragraphs"] or not all(isinstance(x, str) for x in s["paragraphs"]):
                    errs.append("every section needs a heading and paragraphs (strings)")
                    break
                s.setdefault("bullets", [])
                if not isinstance(s["bullets"], list) or not all(isinstance(x, str) for x in s["bullets"]):
                    errs.append("bullets must be a list of strings")
                    break
        faq = a.get("faq")
        if not isinstance(faq, list) or len(faq) != 3 or not all(
                isinstance(f, dict) and isinstance(f.get("q"), str) and isinstance(f.get("a"), str)
                for f in faq):
            errs.append("faq must be exactly 3 {q, a} items")
        if not isinstance(a.get("review_notes"), list):
            a["review_notes"] = []
        a["review_notes"] = [str(x) for x in a["review_notes"]][:6]
    except Exception as e:  # malformed structure
        return [f"malformed article structure: {e}"]
    if errs:
        return errs

    normalise(a)
    limit_name(a, 4)
    text = " ".join(all_text(a))
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", a["slug"]) or len(a["slug"]) > 60:
        errs.append("slug must be lowercase words joined by hyphens, max 60 characters")
    if a["slug"] in used_slugs:
        errs.append("slug already used; choose a different one")
    if len(a["title"]) > 70:
        errs.append(f"the title is {len(a['title'])} characters and must be 65 or fewer. Write a shorter title, not a trimmed copy of: {a['title']}")
    if not 120 <= len(a["meta_description"]) <= 160:
        errs.append("meta_description must be 120 to 158 characters")
    if len(a["excerpt"]) > 180:
        errs.append("excerpt max 180 characters")
    wc = word_count(a)
    if not MIN_WORDS <= wc <= MAX_WORDS:
        errs.append(f"article is {wc} words; write between {max(MIN_WORDS, 650)} and 1000 words")
    if re.search(r"[\[\]{}<>]|\*\*|^#", text, re.M):
        bad = sorted(set(re.findall(r"[\[\]{}<>]|\*\*|^#", text, re.M)))
        errs.append("plain text only: remove these characters: " + " ".join(bad))
    hits = banned_hits(text)
    if hits:
        errs.append("remove these words and rewrite the sentences that use them (they are not allowed): "
                    + ", ".join(f"'{h}'" for h in hits))
    if re.search(r"\bI(['’](m|ve|d|ll))?\b", text) or re.search(r"\b(me|my|myself|mine)\b", text, re.I):
        vh = voice_hits(text)
        if vh:
            errs.append("company voice: never use I, me or my; write as we, our or Nova Metrics. Found: " + " | ".join(vh[:4]))
    if not stand and re.search(r"\bstand\b", text, re.I):
        errs.append("do not mention a stand")
    if len(re.findall(r"Solar Intelligence", text)) > 6:
        errs.append("you mention Solar Intelligence too often; use the name at most 4 times in total")
    for n in re.findall(r"\d[\d,.]*\d|\d", text):
        plain = n.replace(",", "")
        if plain.isdigit() and int(plain) <= 31:
            continue
        if n not in corpus and plain not in corpus:
            ctx_s = next((s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if n in s), "")
            errs.append(f"number '{n}' is not in the sources; delete the number or this sentence: '{ctx_s[:160]}'")
    return errs


# ------------------------------------------------------------------ render
CSS = """
body{position:relative}
.glow{position:absolute;top:0;left:0;right:0;height:560px;pointer-events:none;z-index:0;background:radial-gradient(640px 300px at 50% 0,rgba(212,175,55,.10),transparent 72%)}
.read-progress{position:fixed;top:64px;left:0;height:2px;width:0;z-index:210;background:linear-gradient(90deg,#B8962E,#E8CB62);border-radius:0 2px 2px 0}
.article-wrap,.art-list{position:relative;z-index:1}
.article-wrap{max-width:740px;margin:0 auto;padding:0 24px 96px}
.article-wrap .page-hero{padding:132px 0 8px}
.article-wrap .page-hero h1{font-size:clamp(32px,4.6vw,50px);line-height:1.08;letter-spacing:-.035em;font-weight:600;color:var(--white)}
.back{display:flex;width:fit-content;align-items:center;gap:8px;font-size:13px;font-weight:500;color:var(--text-dim);text-decoration:none;padding:7px 16px 7px 13px;border:1px solid var(--line-2);border-radius:999px;background:rgba(255,255,255,.03);margin-bottom:28px;transition:color .2s,border-color .2s,transform .2s}
.back:hover{color:var(--white);border-color:rgba(212,175,55,.55);transform:translateX(-2px)}
.eyebrow{display:inline-flex;align-items:center;gap:9px;font-size:12px;font-weight:600;letter-spacing:.02em;color:var(--amber-hi);background:rgba(212,175,55,.10);border:1px solid rgba(212,175,55,.32);padding:6px 15px;border-radius:999px;margin-bottom:20px}
.eyebrow::before{content:'';width:6px;height:6px;border-radius:50%;background:var(--amber);box-shadow:0 0 0 3px rgba(212,175,55,.2)}
.meta{display:flex;flex-wrap:wrap;gap:8px;margin-top:22px;font-size:12.5px;color:var(--text-dim)}
.meta .chip{padding:5px 14px;border:1px solid var(--line-2);border-radius:999px;background:rgba(255,255,255,.03)}
.article-wrap strong{color:var(--white);font-weight:600}
.article-wrap .lead{font-size:19px;line-height:1.7;color:var(--white);margin:38px 0 8px;padding-left:22px;border-left:2px solid var(--amber)}
.article-wrap h2{font-family:var(--f-display);font-weight:600;font-size:clamp(24px,3vw,30px);line-height:1.2;letter-spacing:-.025em;color:var(--white);margin:54px 0 14px}
.article-wrap h3{font-size:16.5px;font-weight:600;letter-spacing:-.01em;color:var(--white);margin:24px 0 6px}
.article-wrap p{font-size:17px;line-height:1.8;color:#C3CCE0;margin:0 0 18px}
.article-wrap ul{margin:0 0 20px;padding-left:0}
.article-wrap li{font-size:17px;line-height:1.7;color:#C3CCE0;padding-left:26px;position:relative;margin-bottom:10px}
.article-wrap li::before{content:'';position:absolute;left:5px;top:.72em;width:6px;height:6px;border-radius:50%;background:var(--amber)}
.qa{background:linear-gradient(160deg,var(--panel-2),var(--panel));border:1px solid var(--line-2);border-radius:18px;padding:22px 26px 6px;margin:0 0 14px}
.qa h3{margin:0 0 8px}
.qa p{font-size:15.5px;line-height:1.75;margin:0 0 16px}
.article-wrap .box{border-radius:24px;padding:30px 30px 26px;margin:38px 0 0;background:radial-gradient(420px 220px at 50% 0,rgba(212,175,55,.14),rgba(212,175,55,0) 70%),linear-gradient(180deg,var(--panel-2),var(--panel));border:1px solid var(--line-2)}
.article-wrap .box p{margin:0 0 18px;font-size:16.5px;line-height:1.7}
.article-wrap .btn,.art-list .btn{margin:4px 10px 0 0}
.art-list{max-width:1080px;margin:0 auto;padding:0 28px 104px}
.art-hero{padding:140px 0 34px;text-align:center}
.art-hero .eyebrow{margin-bottom:24px}
.art-hero h1{text-wrap:balance;font-family:var(--f-display);text-transform:none;font-weight:600;font-size:clamp(36px,5.6vw,64px);line-height:1.05;letter-spacing:-.04em;color:var(--white);max-width:820px;margin:0 auto}
.grad{background:linear-gradient(110deg,#F2D878 0%,#D4AF37 55%,#B8932A 100%);-webkit-background-clip:text;background-clip:text;color:transparent}
.art-hero p{font-size:17.5px;line-height:1.7;color:var(--text-dim);max-width:580px;margin:20px auto 0}
.toolbar{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;margin:30px 0 26px}
.toolbar input{flex:0 1 300px;min-width:0;font:inherit;font-size:14px;color:var(--white);background:rgba(255,255,255,.04);border:1px solid var(--line-2);border-radius:999px;padding:11px 20px;outline:none;transition:border-color .2s,box-shadow .2s}
.toolbar input::placeholder{color:var(--text-dim)}
.toolbar input:focus{border-color:var(--amber);box-shadow:0 0 0 4px rgba(212,175,55,.15)}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chips button{font:inherit;font-size:13px;font-weight:500;color:var(--text-dim);background:transparent;border:1px solid var(--line-2);border-radius:999px;padding:8px 17px;cursor:pointer;transition:all .2s}
.chips button:hover{color:var(--white);border-color:rgba(212,175,55,.6)}
.chips button.on{color:var(--on-gold);font-weight:600;background:var(--amber);border-color:transparent}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:22px}
.tile{position:relative;display:flex;flex-direction:column;min-height:300px;padding:30px;border-radius:24px;border:1px solid var(--line-2);background:radial-gradient(380px 220px at 100% 0,rgba(var(--cr),.10),transparent 70%),linear-gradient(160deg,var(--panel-2),var(--panel));transition:transform .25s ease,border-color .25s,box-shadow .25s}
.tile:hover,.tile:focus-within{transform:translateY(-5px);border-color:rgba(var(--cr),.6);box-shadow:0 26px 50px -28px rgba(var(--cr),.5)}
.tile-top{display:flex;align-items:center;justify-content:space-between;gap:12px}
.tag{font-size:12px;font-weight:600;letter-spacing:.01em;color:var(--c);background:rgba(var(--cr),.10);border:1px solid rgba(var(--cr),.32);border-radius:999px;padding:5px 14px}
.time{font-size:12.5px;color:var(--text-dim)}
.tile h2{font-family:var(--f-sans);font-weight:600;font-size:23px;line-height:1.28;letter-spacing:-.025em;color:var(--white);margin:22px 0 12px}
.tile h2 a{color:inherit;text-decoration:none}
.tile h2 a::after{content:'';position:absolute;inset:0;border-radius:24px}
.tile .x{font-size:15px;line-height:1.75;color:var(--text-dim);margin:0;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.tile-foot{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-top:auto;padding-top:26px}
.tile .d{font-size:12.5px;color:var(--text-dim)}
.more{position:relative;z-index:2;display:inline-flex;align-items:center;gap:8px;font-size:13.5px;font-weight:500;color:var(--c);text-decoration:none;background:rgba(var(--cr),.10);border:1px solid rgba(var(--cr),.38);border-radius:999px;padding:9px 19px;transition:background .2s,color .2s,gap .2s}
.tile:hover .more,.more:hover{background:var(--c);color:var(--on-gold);gap:12px}
.tile.ghost{border-style:dashed;background:transparent;justify-content:center;align-items:flex-start}
.tile.ghost:hover{transform:none;box-shadow:none}
.tile.ghost h2{margin-top:18px}
.tile.ghost .tile-foot{justify-content:flex-start;padding-top:8px;margin-top:0}
.tile.ghost .x{margin-bottom:14px}
.nomatch{display:none;text-align:center;color:var(--text-dim);padding:40px 0}
.band{margin-top:52px;border-radius:32px;padding:56px 32px;text-align:center;background:radial-gradient(560px 260px at 50% 0,rgba(212,175,55,.16),rgba(212,175,55,0) 70%),linear-gradient(180deg,var(--panel-2),var(--panel));border:1px solid var(--line-2)}
.band h2{font-family:var(--f-display);font-weight:600;font-size:clamp(26px,3.6vw,38px);line-height:1.12;letter-spacing:-.03em;color:var(--white);margin:0 0 12px}
.band p{font-size:16px;line-height:1.7;color:var(--text-dim);max-width:480px;margin:0 auto 24px}
.band .btn{margin:4px 5px 0}
@media (max-width:720px){.grid{grid-template-columns:1fr}.art-list{padding:0 18px 72px}.tile{min-height:0;padding:26px}.toolbar input{flex-basis:100%}.band{padding:40px 22px;border-radius:26px}.article-wrap{padding:0 20px 72px}.article-wrap .page-hero{padding-top:112px}.art-hero{padding-top:116px}.article-wrap p,.article-wrap li{font-size:16.5px}}
@media (prefers-reduced-motion:reduce){.tile,.back,.btn,.more{transition:none}.tile:hover{transform:none}}
html{scroll-behavior:smooth}
.article-wrap[data-accent="blue"]{--ac:#5AA9FF;--ac-hi:#9CCBFF;--ac-rgb:90,169,255}
.article-wrap[data-accent="teal"]{--ac:#3DD6A8;--ac-hi:#8BEBCB;--ac-rgb:61,214,168}
.article-wrap[data-accent="orange"]{--ac:#FF9F5A;--ac-hi:#FFC08F;--ac-rgb:255,159,90}
.article-wrap[data-accent="violet"]{--ac:#A98BFF;--ac-hi:#CDBBFF;--ac-rgb:169,139,255}
.article-wrap .lead{border-left-color:var(--ac,var(--amber))}
.article-wrap li::before{background:var(--ac,var(--amber))}
.article-wrap .eyebrow{color:var(--ac-hi,var(--amber-hi));background:rgba(var(--ac-rgb,212,175,55),.10);border-color:rgba(var(--ac-rgb,212,175,55),.32)}
.article-wrap .eyebrow::before{background:var(--ac,var(--amber));box-shadow:0 0 0 3px rgba(var(--ac-rgb,212,175,55),.2)}
.article-wrap h2{scroll-margin-top:96px}
.article-wrap h2::after{content:'';display:block;width:44px;height:3px;border-radius:3px;margin-top:12px;background:var(--ac,var(--amber))}
.article-wrap .toc{margin:30px 0 4px;padding:20px 24px 12px;border:1px solid var(--line-2);border-radius:18px;background:rgba(255,255,255,.03)}
.article-wrap .toc-t{font-size:12px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:var(--text-dim);margin-bottom:12px}
.article-wrap .toc ol{margin:0;padding:0;list-style:none;counter-reset:t}
.article-wrap .toc li{padding-left:0;margin-bottom:10px;font-size:15.5px;line-height:1.5}
.article-wrap .toc li::before{display:none}
.article-wrap .toc a{color:#C3CCE0;text-decoration:none}
.article-wrap .toc a:hover{color:var(--white)}
.article-wrap .glance{margin:30px 0 4px;padding:22px 24px 8px;border:1px solid var(--line-2);border-radius:18px;background:linear-gradient(160deg,var(--panel-2),var(--panel))}
.article-wrap .gl-row{display:flex;flex-direction:column}
.article-wrap .gl-step{position:relative;display:grid;grid-template-columns:34px 1fr;column-gap:16px;padding:0 0 20px;text-decoration:none}
.article-wrap .gl-step::after{content:'';position:absolute;left:16px;top:38px;bottom:4px;width:2px;background:linear-gradient(var(--ac,var(--amber)),rgba(var(--ac-rgb,212,175,55),.12))}
.article-wrap .gl-step:last-child::after{display:none}
.article-wrap .gl-n{grid-row:1/3;width:34px;height:34px;border-radius:50%;display:grid;place-items:center;font-weight:600;font-size:14px;color:var(--ac-hi,var(--amber-hi));background:rgba(var(--ac-rgb,212,175,55),.12);border:1.5px solid var(--ac,var(--amber))}
.article-wrap .gl-t{color:var(--white);font-weight:600;font-size:16.5px;line-height:1.35;padding-top:5px}
.article-wrap .gl-p{color:var(--text-dim);font-size:14.5px;line-height:1.55;margin-top:3px}
.article-wrap .gl-step:hover .gl-t{color:var(--ac-hi,var(--amber-hi))}
.article-wrap .gl-faq{display:inline-block;margin:0 0 16px;font-size:13px;color:var(--text-dim);text-decoration:none;border:1px solid var(--line-2);border-radius:999px;padding:6px 14px}
"""

BRAND_LINK = '<link rel="stylesheet" href="/brand.css?v=1">'   # shared midnight-and-gold theme; bump v when brand.css changes


def site_url():
    return env("SITE_URL", "https://www.novametricsgroup.com").rstrip("/")


def esc(s):
    return html.escape(s, quote=True)


def nice_date(d):
    return f"{d.day} {d.strftime('%B %Y')}"


NAV = [("Platform", "/products"), ("Pricing", "/products#pricing"), ("Residential installers", "/residential"),
       ("Articles", "/articles/"), ("About", "/about"), ("Contact", "/contact")]

MENU_JS = ("<script>(function(){var b=document.querySelector('.nav-hamburger'),m=document.querySelector('.mobile-menu');"
           "if(b&&m){document.addEventListener('click',function(e){if(m.classList.contains('open')&&!m.contains(e.target)"
           "&&e.target!==b){m.classList.remove('open');document.body.classList.remove('menu-open')}});"
           "m.addEventListener('click',function(e){if(e.target.closest('a')){m.classList.remove('open');"
           "document.body.classList.remove('menu-open')}})}})();</script>")


def top(page_title):
    """The site header, identical to the main pages: six links, Sign in, Request a walkthrough."""
    links = "".join(f'<li><a href="{h}">{esc(t)}</a></li>' for t, h in NAV)
    return (f'<header><a href="/" class="brand"><img src="{LOGO}" alt="Nova Metrics" class="brand-mark">'
            f'<div class="brand-text"><div class="brand-name">Nova Metrics</div>'
            f'<div class="brand-sub">Solar Intelligence</div></div></a>'
            f'<button class="nav-hamburger" onclick="document.querySelector(\'.mobile-menu\').classList.toggle(\'open\');'
            f'document.body.classList.toggle(\'menu-open\')" aria-label="Menu">☰</button>'
            f'<div class="mobile-menu"><nav><ul>{links}</ul></nav>'
            f'<div class="nav-actions"><a href="/solar-intelligence" class="btn">Sign in</a>'
            f'<a href="mailto:sales@novametricsgroup.com?subject=C%26I%20walkthrough" class="btn btn-solid">Request a walkthrough</a></div></div></header>' + MENU_JS)


def foot():
    """The site footer, identical to the main pages."""
    return (f'<footer><div class="wrap"><div class="footer-grid"><div>'
            f'<a href="/" class="brand"><img src="{LOGO}" alt="Nova Metrics" class="brand-mark">'
            f'<div class="brand-text"><div class="brand-name">Nova Metrics</div></div></a>'
            f'<p class="footer-desc">Solar Intelligence: software for C&amp;I solar EPCs and for residential and small commercial installers.</p></div>'
            f'<div class="footer-col"><h5>Platform</h5><a href="/products">Solar Intelligence</a>'
            f'<a href="/products#pricing">Pricing</a><a href="/solar-intelligence">Sign in</a></div>'
            f'<div class="footer-col"><h5>Company</h5><a href="/about">About</a><a href="/faq">FAQ</a>'
            f'<a href="/articles/">Articles</a><a href="/partner-apply">Partners</a><a href="/contact">Contact</a></div>'
            f'<div class="footer-col"><h5>Contact</h5><a href="mailto:sales@novametricsgroup.com">sales@novametricsgroup.com</a>'
            f'<a href="tel:+27677167716">+27 67 716 7716</a></div></div>'
            f'<div class="footer-bottom"><span>© 2026 Nova Metrics. All rights reserved. '
            f'<a href="/privacy">Privacy policy</a> · <a href="/terms">Terms of service</a></span>'
            f'<span>Nova Metrics (Pty) Ltd, South Africa</span></div></div></footer>')


def event_block(stand):
    for e in base.events():
        if 0 <= e["days_to_event"] <= 30 and stand:
            start, end = dt.date.fromisoformat(e["start"]), dt.date.fromisoformat(e["end"])
            when = (f"{start.day}–{end.day} {end.strftime('%B %Y')}"
                    if start.month == end.month else f"{nice_date(start)} to {nice_date(end)}")
            return (f'<div class="box"><p><strong>Visiting {esc(e["name"])}?</strong> '
                    f'We are at stand {esc(stand)}, {esc(when)}. Come and see how Solar Intelligence '
                    f'works on a real project.</p>'
                    f'<a class="btn btn-solid" href="{site_url()}/capetown-2026">Book a short demo</a></div>')
    return ""


def render_article(a, date, stand):
    url = f'{site_url()}/articles/{a["slug"]}'
    wc = word_count(a)
    mins = max(3, round(wc / 200))
    body = [f'<p class="lead">{esc(a["intro"])}</p>']
    for s in a["sections"]:
        body.append(f'<h2>{esc(s["heading"])}</h2>')
        body += [f"<p>{esc(p)}</p>" for p in s["paragraphs"]]
        if s["bullets"]:
            body.append("<ul>" + "".join(f"<li>{esc(b)}</li>" for b in s["bullets"]) + "</ul>")
    body.append('<div><h2>Common questions</h2>')
    for f in a["faq"]:
        body.append(f'<div class="qa"><h3>{esc(f["q"])}</h3><p>{esc(f["a"])}</p></div>')
    body.append("</div>")
    if a.get("sources"):
        body.append("<div><h2>Sources</h2><ul>" + "".join(
            f'<li><a href="{esc(s["url"])}" rel="noopener nofollow">{esc(s["title"])}</a>, {esc(s["publisher"])}, read {esc(s["retrieved"])}</li>'
            for s in a["sources"]) + "</ul></div>")
    cta = (f'<div class="box"><p><strong style="color:var(--white)">{esc(a["closing"])}</strong></p>'
           f'<a class="btn btn-solid" href="mailto:sales@novametricsgroup.com?subject=C%26I%20walkthrough">Request a walkthrough</a>'
           f'<a class="btn" href="{site_url()}/products">See the platform</a></div>')
    ld = [{
        "@context": "https://schema.org", "@type": "Article", "headline": a["title"],
        "description": a["meta_description"], "datePublished": date.isoformat(),
        "dateModified": date.isoformat(), "inLanguage": "en-ZA",
        "mainEntityOfPage": url,
        "author": {"@type": "Organization", "name": "Nova Metrics"},
        "publisher": {"@type": "Organization", "name": "Nova Metrics",
                      "logo": {"@type": "ImageObject", "url": LOGO}}},
        {"@context": "https://schema.org", "@type": "FAQPage",
         "mainEntity": [{"@type": "Question", "name": f["q"],
                         "acceptedAnswer": {"@type": "Answer", "text": f["a"]}} for f in a["faq"]]}]
    ld_json = json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en-ZA">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{esc(a["title"])} | Nova Metrics</title>
<meta name="description" content="{esc(a["meta_description"])}">
<link rel="canonical" href="{url}">
<meta property="og:type" content="article">
<meta property="og:title" content="{esc(a["title"])}">
<meta property="og:description" content="{esc(a["meta_description"])}">
<meta property="og:url" content="{url}">
<meta property="og:site_name" content="Nova Metrics">
<meta property="og:image" content="{LOGO}">
<meta name="twitter:card" content="summary">
<link rel="stylesheet" href="/style.css?v=5">
{BRAND_LINK}
<style>{CSS}</style>
<script type="application/ld+json">{ld_json}</script>
</head>
<body>
{top(a["title"])}{DECOR}
<article class="article-wrap">
<div class="page-hero">
<a class="back" href="/articles/">&larr; All articles</a>
<div class="eyebrow">Nova Metrics &middot; Insights</div>
<h1>{esc(a["title"])}</h1>
<div class="meta"><span class="chip">By Nova Metrics</span><span class="chip">{nice_date(date)}</span><span class="chip">{mins} min read</span></div>
</div>
{chr(10).join(body)}
{event_block(stand)}
{cta}
</article>
{foot()}{PROGRESS_JS}
</body>
</html>
"""


TAGS = {"system-sizing": ("Sizing", 0), "proposal-numbers": ("Proposals", 1), "proposal-that-sells": ("Proposals", 1),
        "compliance": ("Compliance", 2), "site-visit": ("Site visits", 3), "closing-the-job": ("Sales", 4),
        "battery-backup": ("Batteries", 0), "commercial-solar-12b": ("Commercial", 3),         "sseg-cape-town": ("Municipalities", 2), "sseg-ekurhuleni": ("Municipalities", 2),
        "ci-nersa-registration": ("Registration", 2), "ci-section-12b": ("Tax", 0), "ci-load-study": ("Load study", 1),
        "ci-offtaker-credit": ("Risk", 4), "ci-change-orders": ("Construction", 3),
        "ci-wheeling-market": ("Market", 1), "ci-pricing-policy": ("Tariffs", 4), "ci-africa-solar-market": ("Africa", 3),
        "resi-sseg-register": ("Registration", 2), "resi-net-billing": ("Tariffs", 4), "resi-africa-growth": ("Africa", 3)}
COLOURS = [("#D4AF37", "212,175,55"), ("#5AA9FF", "90,169,255"), ("#3DD6A8", "61,214,168"), ("#FF9F5A", "255,159,90"), ("#A98BFF", "169,139,255")]   # one accent: gold
DECOR = '<div class="glow"></div><div class="read-progress" id="rp"></div>'
PROGRESS_JS = ("<script>(function(){var b=document.getElementById('rp');if(!b)return;function f(){var h=document.documentElement,"
               "m=h.scrollHeight-h.clientHeight;b.style.width=(m>0?Math.min(100,h.scrollTop/m*100):0)+'%'}"
               "window.addEventListener('scroll',f,{passive:true});f()})();</script>")
FILTER_JS = ("<script>(function(){var q=document.getElementById('q'),tiles=[].slice.call(document.querySelectorAll('.tile[data-t]')),"
             "chips=[].slice.call(document.querySelectorAll('.chips button')),none=document.getElementById('nomatch'),tag='';"
             "function run(){var s=(q?q.value:'').toLowerCase().trim(),n=0;tiles.forEach(function(t){var ok=(!tag||t.dataset.tag===tag)"
             "&&(!s||t.dataset.t.indexOf(s)>-1);t.style.display=ok?'':'none';if(ok)n++});"
             "var g=document.querySelector('.tile.ghost');if(g)g.style.display=(tag||s)?'none':'';none.style.display=n?'none':'block'}"
             "if(q)q.addEventListener('input',run);chips.forEach(function(c){c.addEventListener('click',function(){"
             "tag=c.dataset.tag;chips.forEach(function(x){x.classList.toggle('on',x===c)});run()})})})();</script>")


def tag_of(i):
    label, idx = TAGS.get(i.get("topic_key", ""), ("Insights", 1))
    return label, COLOURS[idx % len(COLOURS)]


def render_index(items):
    pubs = sorted([i for i in items if i["status"] == "published"], key=lambda i: i["date"], reverse=True)
    pubs.sort(key=lambda i: seg_of(i) != "ci")   # C&I first, newest first inside each group
    tiles = []
    for i in pubs:
        label, (c, cr) = tag_of(i)
        url = f'{site_url()}/articles/{esc(i["slug"])}'
        mins = f'<span class="time">{int(i["mins"])} min read</span>' if i.get("mins") else ""
        tiles.append(
            f'<article class="tile" style="--c:{c};--cr:{cr}" data-tag="{esc(SEG_LABEL[seg_of(i)])}" '
            f'data-t="{esc((i["title"] + " " + i["excerpt"]).lower())}">'
            f'<div class="tile-top"><span class="tag">{esc(label)}</span>{mins}</div>'
            f'<h2><a href="{url}">{esc(i["title"])}</a></h2><p class="x">{esc(i["excerpt"])}</p>'
            f'<div class="tile-foot"><span class="d">{nice_date(dt.date.fromisoformat(i["date"]))}</span>'
            f'<a class="more" href="{url}" aria-label="Read more: {esc(i["title"])}">Read more <span aria-hidden="true">&rarr;</span></a>'
            f'</div></article>')
    if pubs and len(pubs) % 2 == 1:
        tiles.append('<article class="tile ghost" style="--c:#D4AF37;--cr:212,175,55"><div class="tile-top">'
                     '<span class="tag">Your turn</span></div><h2>Have a topic in mind?</h2>'
                     '<p class="x">Tell us what you would like to see covered and we will take it from there.</p>'
                     '<div class="tile-foot"><a class="more" href="/contact">Suggest a topic '
                     '<span aria-hidden="true">&rarr;</span></a></div></article>')
    labels = []
    for i in pubs:
        l = SEG_LABEL[seg_of(i)]
        if l not in labels:
            labels.append(l)
    toolbar = ""
    if len(pubs) >= 2:
        chips = '<button class="on" data-tag="">All</button>' + "".join(
            f'<button data-tag="{esc(l)}">{esc(l)}</button>' for l in labels) if len(labels) > 1 else ""
        toolbar = (f'<div class="toolbar"><div class="chips">{chips}</div>'
                   '<input id="q" type="search" placeholder="Search articles" aria-label="Search articles"></div>')
    cards = "".join(tiles) or '<p style="text-align:center;color:var(--text-dim)">New articles are on the way.</p>'
    desc = "Practical guides for South African solar installers from Nova Metrics, the team behind Solar Intelligence."
    return f"""<!DOCTYPE html>
<html lang="en-ZA">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Articles for solar installers | Nova Metrics</title>
<meta name="description" content="{esc(desc)}">
<link rel="canonical" href="{site_url()}/articles/">
<link rel="stylesheet" href="/style.css?v=5">
{BRAND_LINK}
<style>{CSS}</style>
</head>
<body>
{top("Articles")}<div class="glow"></div>
<main class="art-list">
<div class="art-hero">
<div class="eyebrow">Nova Metrics &middot; Insights</div>
<h1>Articles for South African <span class="grad">solar EPCs and installers</span></h1>
<p>{esc(desc)}</p>
</div>
{toolbar}
<div class="grid">{cards}</div>
<p class="nomatch" id="nomatch">Nothing matches that search yet.</p>
<div class="band"><h2>Bring us your next C&amp;I project</h2><p>Solar Intelligence carries a commercial or industrial solar project from load study to operation in one record.</p>
<a class="btn btn-solid" href="mailto:sales@novametricsgroup.com?subject=C%26I%20walkthrough">Request a walkthrough</a><a class="btn" href="/products">See the platform</a></div>
</main>
{foot()}{FILTER_JS}
</body>
</html>
"""


def update_sitemap(existing_xml, items):
    """Keep every existing entry, add the articles, and use the correct sitemap namespace."""
    entries = []
    if existing_xml:
        try:
            root = ET.fromstring(existing_xml)
            for u in root:
                loc = next((c.text for c in u if c.tag.endswith("loc")), None)
                if loc:
                    entries.append(loc.strip())
        except ET.ParseError:
            log("existing sitemap could not be parsed; rebuilding from articles only")
    new = [f"{site_url()}/articles/"] + [
        f'{site_url()}/articles/{i["slug"]}' for i in items if i["status"] == "published"]
    for loc in new:
        if loc not in entries:
            entries.append(loc)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc in entries:
        lines.append(f"  <url><loc>{html.escape(loc)}</loc></url>")
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- stages
def seg_of(i):
    """Which group an article belongs to: 'ci' or 'resi'."""
    if i.get("segment") in SEG_LABEL:
        return i["segment"]
    return "resi" if i.get("topic_key", "") in RESI_KEYS else "ci"


def pick_topic(items):
    """Three C&I articles, then one residential and small commercial article, then repeat."""
    used = {i.get("topic_key") for i in items}
    last = [seg_of(i) for i in sorted(items, key=lambda i: i["date"])[-3:]]
    want = "resi" if len(last) == 3 and "resi" not in last else "ci"
    free = [t for t in TOPICS if t["key"] not in used and t["key"] not in RETIRED]
    for t in free:
        if t["seg"] == want:
            return t
    return free[0] if free else None


def _pick_topic_old(items):
    used = {i.get("topic_key") for i in items}
    for t in TOPICS:
        if t["key"] not in used:
            return t
    return None


PACK = {}


def brand_for_article(brand, topic=None):
    """The social-post sections of the brief are not needed for an article and cost prompt space."""
    parts = re.split(r"(?m)^(?=## )", brand)
    out = "".join(p for p in parts if not re.match(r"## (Content types|Event rules|Format|Founder story)", p))
    seg = (topic or {}).get("seg")
    drop = {"ci": "### Residential and small commercial", "resi": "### C&I solar EPCs"}.get(seg)
    if drop:   # a C&I article does not need the residential product list, and the other way round
        out = re.sub(r"(?ms)^" + re.escape(drop) + r".*?(?=^### |^## |\Z)", "", out)
    return out


def trimmed_ledger(topic):
    """The full ledger still checks every claim; the writer is shown the lines closest to the topic."""
    led = editor.ledger_lines()
    topic = topic or {}
    ver = led["verified"]
    if topic.get("seg") == "ci":
        ver = [v for v in ver if not re.search(r"City of (Cape Town|Ekurhuleni)", v)]
    words = set(re.findall(r"[a-z0-9]{4,}", (topic.get("angle", "") + " " + " ".join(topic.get("keywords", []))).lower()))
    ranked = sorted(ver, key=lambda v: -len(words & set(re.findall(r"[a-z0-9]{4,}", v.lower()))))
    never = led["never_say"]
    if topic.get("seg") == "ci":
        never = [n for n in never if not re.search(r"DC\s*/\s*AC|NRS 097-2-1 compliant|depth of discharge", n)]
    return dict(led, verified=ranked[:10], never_say=never)


def build_context(topic, items):
    recent_social = [h["topic"] for h in base.load_history()[-12:]]
    ctx = {"today": TODAY.isoformat(), "verified_facts": trimmed_ledger(topic),
           "already_written_articles": [{"title": i["title"], "slug": i["slug"]} for i in items]}
    texts = []
    if topic:
        ctx["article_angle"] = topic["angle"]
        ctx["audience"] = ("South African commercial and industrial solar EPCs and developers"
                           if topic.get("seg") == "ci"
                           else "South African residential and small commercial solar installers")
        if topic.get("urls"):
            pack = research.build_pack(topic, search_fn=editor.search)
            PACK.clear()
            PACK.update(pack)
            ctx["source_material"] = {s["label"]: s["text"] for s in pack["sources"]}
            texts.append(pack["editor_text"])
        for path in topic["sources"]:
            if path.startswith("agent/sources/"):
                t = clean_source((ROOT / path).read_text())
            else:
                t = clean_source(strip_html(read_site_file(path)))
            ctx.setdefault("source_material", {})[path] = t
            texts.append(t)
    else:
        facts = base.gather()
        ctx["article_angle"] = ("Choose one fresh, genuinely useful angle for South African solar "
                                "installers that is not covered by already_written_articles. Base it on "
                                "the live site text, recent product changes and recent social topics.")
        ctx["recent_social_topics"] = recent_social
        ctx.update(facts)
        texts.append(json.dumps(facts, ensure_ascii=False))
    return ctx, " ".join(texts)


def pr_body(a, topic_label, wc, open_claims=None, claims=None, pushback=None, note=""):
    lines = [f"## {a['title']}", "",
             f"*Topic:* {topic_label}  \n*Length:* about {wc} words  \n*Will appear at:* "
             f"`{site_url()}/articles/{a['slug']}`", "",
             "**To publish: press Merge pull request. To skip: close it.** Nothing goes on the website "
             "until you merge.", ""]
    if open_claims or note:
        lines[2:2] = ["> **NEEDS YOUR DECISION.** The writer and the editor could not settle the points "
                      "below. Do not merge until you have checked them.", "",
                      (note + "\n" if note else "") + editor.dispute_markdown(open_claims or [], pushback), ""]
    elif claims:
        checked = [c for c in claims if c["status"] in editor.OK]
        lines += ["**Editor check passed.** " + f"{len(checked)} claims checked and backed by the verified "
                  "list, the product facts or an official source.", ""]
    if a["review_notes"]:
        lines += ["### Please double-check these points", ""] + [f"- {n}" for n in a["review_notes"]] + [""]
    if a.get("sources"):
        lines += ["### Sources used (click to check before you merge)", ""] + [
            f"- [{s['title']}]({s['url']}), {s['publisher']}, read {s['retrieved']}" for s in a["sources"]] + [""]
    lines += ["---", "", f"> {a['meta_description']}", "", a["intro"], ""]
    for s in a["sections"]:
        lines += [f"### {s['heading']}", ""] + [p + "\n" for p in s["paragraphs"]]
        lines += [f"- {b}" for b in s["bullets"]] + [""] if s["bullets"] else []
    lines += ["### Common questions", ""]
    for f in a["faq"]:
        lines += [f"**{f['q']}**  ", f["a"], ""]
    lines += ["---", "", a["closing"]]
    return "\n".join(lines)


def generate():
    items = load_articles()
    topic = pick_topic(items)
    stand = env("STAND_NO")
    brand = (AGENT / "brand.md").read_text()
    for _try in range(6):
        try:
            ctx, source_text = build_context(topic, items)
            break
        except research.NotEnoughSources as e:
            log(str(e), "- trying the next topic")
            RETIRED.add(topic["key"])
            topic = pick_topic(items)
    else:
        sys.exit("None of the topics had enough readable approved sources this week; nothing was written.")
    corpus = (brand + source_text + json.dumps(base.events()) + stand
              + f" {TODAY.year} {TODAY.year + 1}")
    used = {i["slug"] for i in items}
    first = [{"role": "system", "content": brand_for_article(brand, topic) + SCHEMA},
             {"role": "user", "content": json.dumps(ctx, ensure_ascii=False)}]
    msgs = first
    problems = []
    a, errs = None, []
    reviews, open_claims, last_claims, note = 0, [], [], ""
    corpus += json.dumps(editor.ledger_lines())
    for _ in range(8):
        a = ask(msgs)
        errs = validate(a, corpus, stand, used)
        text = "\n".join(all_text(a)) if not errs else ""
        if not errs:
            errs = editor.never_hits(text)
        if errs:
            log("rejected:", errs)
            # Keep requests small: send the list of problems, not the whole failed draft.
            problems = (problems + errs)[-8:]
            msgs = first + [{"role": "user", "content":
                             "Your previous draft was rejected for these reasons: " + "; ".join(problems)
                             + ". Write a new article that avoids every one of them. Return the full JSON."}]
            continue
        reviews += 1
        rev = editor.review(text, source_text, a.get("pushback"), kind="article", official=PACK.get("official_text", ""),
                         industry=PACK.get("industry_text", ""))
        if rev["unavailable"]:
            note = "The editor could not be reached, so the claims in this article were NOT checked."
            open_claims = []
            break
        last_claims, open_claims = rev["claims"], rev["open"]
        if rev["ok"]:
            break
        log("editor open claims:", [c["text"] for c in open_claims])
        if reviews >= 3:
            break
        msgs = first + [{"role": "user", "content": editor.feedback(open_claims)
                         + (" Also avoid: " + "; ".join(problems) if problems else "")}]
    else:
        sys.exit("The agent could not produce a compliant article this week: " + "; ".join(errs))

    a["sources"] = PACK.get("public", [])
    QUEUE.mkdir(exist_ok=True)
    (QUEUE / f"{a['slug']}.html").write_text(render_article(a, TODAY, stand))
    key = topic["key"] if topic else "fresh-" + TODAY.isoformat()
    items.append({"slug": a["slug"], "title": a["title"], "excerpt": a["excerpt"],
                  "date": TODAY.isoformat(), "topic_key": key, "status": "queued", "segment": topic["seg"] if topic else "ci"})
    save_articles(items)
    OUT.mkdir(exist_ok=True)
    wc = word_count(a)
    (OUT / "pr-body.md").write_text(pr_body(a, topic["angle"] if topic else "fresh angle", wc,
                                            open_claims, last_claims, a.get("pushback"), note))
    flag = " (needs your decision)" if (open_claims or note) else ""
    (OUT / "article-meta.json").write_text(json.dumps({"slug": a["slug"], "title": a["title"] + flag}))
    log("Article written:", a["title"], f"({wc} words)")


HEADER_RE = re.compile(r"<header>.*?</header>\s*<script>.*?</script>", re.S)
FOOTER_RE = re.compile(r"<footer>.*?</footer>", re.S)
OLD_ARTICLE_RE = re.compile(r'<article class="wrap">(.*?)</article>', re.S)


def modernise(page):
    """Articles published before the site design was shared used their own navy and gold page.
    Rebuild them in the site design, keeping the article text, so every article looks the same."""
    if "<header>" in page or 'class="topbar"' not in page:
        return page
    m = OLD_ARTICLE_RE.search(page)
    if not m:
        return page
    inner = m.group(1)
    hero = re.match(r'\s*(<div class="eyebrow">.*?</div>\s*<h1>.*?</h1>\s*<div class="meta">.*?</div>)\s*', inner, re.S)
    if not hero:
        return page
    rest = inner[hero.end():]
    rest = rest.replace('<div class="faq">', "<div>")
    rest = rest.replace('<div class="event">', '<div class="box">').replace('<div class="cta">', '<div class="box">')
    rest = rest.replace('class="btn alt"', 'class="btn__sec"').replace('class="btn"', 'class="btn btn-solid"')
    rest = rest.replace('class="btn__sec"', 'class="btn"')
    rest = rest.replace('<a class="btn" href="https://www.novametricsgroup.com/contact">', '<a class="btn" href="/contact">')
    rest = re.sub(r'(?<=[.!?])\u201d</p>', "</p>", rest)
    rest = re.sub(r"\bSP (\d)", r"SP\1", rest)
    head = page[:page.index("<style>")]
    head = re.sub(r'<link rel="preconnect".*?rel="stylesheet">\s*', "", head, flags=re.S)
    tail_head = page[page.index("</style>") + len("</style>"):page.index("</head>")]
    return (head + '<link rel="stylesheet" href="/style.css?v=5">\n' + BRAND_LINK + '\n<style>' + CSS + "</style>" + tail_head
            + "</head>\n<body>\n" + top("") + '\n<article class="article-wrap">\n<div class="page-hero">\n'
            + hero.group(1) + "\n</div>\n" + rest.strip() + "\n</article>\n" + foot() + "\n</body>\n</html>\n")


STYLE_RE = re.compile(r"<style>.*?</style>", re.S)
META_RE = re.compile(r'<div class="meta">By Nova Metrics &middot; (.*?) &middot; (\d+ min read)</div>')
QA_RE = re.compile(r"<h3>(.*?)</h3><p>(.*?)</p>", re.S)
MINS_RE = re.compile(r"(\d+) min read")


CTA_RE = re.compile(r'<a class="btn btn-solid" href="[^"]*/solar-intelligence">See Solar Intelligence</a>\s*'
                    r'<a class="btn" href="[^"]*/contact">Talk to us</a>')
CTA_NEW = ('<a class="btn btn-solid" href="mailto:sales@novametricsgroup.com?subject=C%26I%20walkthrough">Request a walkthrough</a>'
           '<a class="btn" href="/products">See the platform</a>')
ACCENTS = ["", "blue", "teal", "orange", "violet"]
H2_RE = re.compile(r"<h2>(.*?)</h2>", re.S)
CANON_RE = re.compile(r'rel="canonical" href="[^"]*/articles/([^"/]+)"')


def accent(page):
    """Colour the article by its topic, looked up from the article list. Gold stays the default."""
    m = CANON_RE.search(page)
    if not m:
        return page
    key = next((i.get("topic_key", "") for i in load_articles() if i["slug"] == m.group(1)), "")
    if not key:
        return page
    name = ACCENTS[TAGS.get(key, ("Insights", 1))[1] % len(ACCENTS)]
    return re.sub(r'<article class="article-wrap"[^>]*>',
                  '<article class="article-wrap"' + (f' data-accent="{name}"' if name else "") + ">",
                  page, count=1)


def add_toc(page):
    """An 'In this article' box with jump links, built from the section headings. Safe to run again."""
    if 'class="toc"' in page or '<p class="lead">' not in page:
        return page
    items = []

    def number(m):
        n = len(items) + 1
        items.append((n, re.sub(r"<[^>]+>", "", m.group(1)).strip()))
        return f'<h2 id="s{n}">{m.group(1)}</h2>'

    page = H2_RE.sub(number, page)
    if len(items) < 3:
        return page
    links = "".join(f'<li><a href="#s{n}">{t}</a></li>' for n, t in items)
    box = f'<nav class="toc" aria-label="In this article"><div class="toc-t">In this article</div><ol>{links}</ol></nav>'
    return re.sub(r'(<p class="lead">.*?</p>)', lambda m: m.group(1) + box, page, count=1, flags=re.S)


TOC_RE = re.compile(r'<nav class="toc".*?</nav>', re.S)


def add_glance(page):
    """A diagram in place of the contents box: one numbered step per section with its first key point.
    It only re-presents the article's own text, so it never adds a claim. Safe to run again."""
    if 'class="glance"' in page:
        return page
    steps = []
    for part in re.split(r'(?=<h2 id="s\d+">)', page)[1:]:
        m = re.match(r'<h2 id="(s\d+)">(.*?)</h2>', part, re.S)
        if not m:
            continue
        raw = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if raw.lower() == "common questions":
            continue
        li = re.search(r"<li>(.*?)</li>", part.split("</article>")[0], re.S)
        point = re.sub(r"<[^>]+>", "", li.group(1)).strip() if li else ""
        steps.append((m.group(1), raw, point))
    if len(steps) < 3:
        return page
    process = all(re.match(r"\d+\.", s[1]) for s in steps)
    label = "The process at a glance" if process else "Key points at a glance"
    cleaned = [(sid, re.sub(r"^\d+\.\s*", "", raw), point) for sid, raw, point in steps]
    rows = "".join(
        f'<a class="gl-step" href="#{sid}"><span class="gl-n">{n}</span><span class="gl-t">{title}</span>'
        + (f'<span class="gl-p">{point}</span>' if point else "") + "</a>"
        for n, (sid, title, point) in enumerate(cleaned, 1))
    faq = re.search(r'<h2 id="(s\d+)">Common questions</h2>', page)
    tail = f'<a class="gl-faq" href="#{faq.group(1)}">Common questions &darr;</a>' if faq else ""
    box = (f'<nav class="glance" aria-label="{label}"><div class="toc-t">{label}</div>'
           f'<div class="gl-row">{rows}</div>{tail}</nav>')
    if 'class="toc"' in page:
        return TOC_RE.sub(lambda m: box, page, count=1)
    return re.sub(r'(<p class="lead">.*?</p>)', lambda m: m.group(1) + box, page, count=1, flags=re.S)


OLD_CTA_RE = re.compile(r'<a class="btn btn-solid" href="/#book-walkthrough">Book a walkthrough</a>\s*'
                        r'<a class="btn" href="/register">(?:Start free trial|Get started)</a>')


def refresh_chrome(page):
    """Current look, plus the booking button, topic colour and contents box."""
    page = refresh_base(page)
    page = CTA_RE.sub(CTA_NEW, page)
    page = OLD_CTA_RE.sub(CTA_NEW, page)
    page = accent(page)
    return add_glance(add_toc(page)) #     return add_glance(page)


def refresh_base(page):
    """Give an already-written article the current header, footer and look, keeping its text exactly as it is.
    Safe to run again and again."""
    page = modernise(page)
    page = HEADER_RE.sub(lambda m: top(""), page, count=1)
    page = FOOTER_RE.sub(lambda m: foot(), page, count=1)
    if "/brand.css" not in page:
        page = re.sub(r'(<link rel="stylesheet" href="/style\.css[^"]*">)', lambda m: m.group(1) + "\n" + BRAND_LINK, page, count=1)
    else:
        page = re.sub(r'<link rel="stylesheet" href="/brand\.css[^"]*">', lambda m: BRAND_LINK, page, count=1)
    page = STYLE_RE.sub(lambda m: "<style>" + CSS + "</style>", page, count=1)
    if 'class="glow"' not in page:
        page = page.replace("</script>\n<article", "</script>" + DECOR + "\n<article", 1) \
            if "</script>\n<article" in page else page.replace("<article", DECOR + "\n<article", 1)
    if 'class="back"' not in page:
        page = page.replace('<div class="page-hero">\n', '<div class="page-hero">\n<a class="back" href="/articles/">&larr; All articles</a>\n', 1)
    page = META_RE.sub(lambda m: '<div class="meta"><span class="chip">By Nova Metrics</span><span class="chip">'
                       + m.group(1) + '</span><span class="chip">' + m.group(2) + "</span></div>", page, count=1)
    if 'class="qa"' not in page and "<div><h2>Common questions</h2>" in page:
        head, _, tail = page.partition("<div><h2>Common questions</h2>")
        faq, sep, rest = tail.partition("</div>")
        faq = QA_RE.sub(lambda m: f'<div class="qa"><h3>{m.group(1)}</h3><p>{m.group(2)}</p></div>', faq)
        page = head + "<div><h2>Common questions</h2>" + faq + sep + rest
    if "id=\"rp\"" in page and "getElementById('rp')" not in page:
        page = page.replace("</body>", PROGRESS_JS + "\n</body>", 1)
    return page


def put_if_changed(path, data, message):
    old, _ = site_get(path)
    if old == data:
        return False
    site_put(path, data, message)
    return True


def publish():
    items = load_articles()
    todo = [i for i in items if i["status"] == "queued" and (QUEUE / f"{i['slug']}.html").exists()]
    if not env("SITE_REPO_TOKEN"):
        sys.exit("SITE_REPO_TOKEN is not set.")
    for i in todo:
        site_put(f"articles/{i['slug']}.html", refresh_chrome((QUEUE / f"{i['slug']}.html").read_text()).encode(),
                 f"Article: {i['title']}")
        i["status"] = "published"
        i["published"] = dt.datetime.now(base.SAST).isoformat(timespec="minutes")
        log("Published:", i["title"])
    for i in items:     # older articles: refresh from the copy that is live on the site, so edits made there are kept
        if i["status"] != "published" or i in todo:
            continue
        live, _ = site_get(f"articles/{i['slug']}.html")
        if not live:
            continue
        live = live.decode()
        fresh = refresh_chrome(live)
        if fresh != live:
            site_put(f"articles/{i['slug']}.html", fresh.encode(), f"Article: refresh look, menu and footer ({i['slug']})")
            log("Refreshed look, menu and footer:", i["slug"])
    for i in items:     # reading time for the tiles, read from the page itself
        if i["status"] != "published":
            continue
        txt = None
        if (QUEUE / f"{i['slug']}.html").exists() and i in todo:
            txt = (QUEUE / f"{i['slug']}.html").read_text()
        else:
            live, _ = site_get(f"articles/{i['slug']}.html")
            txt = live.decode() if live else None
        m = MINS_RE.search(txt or "")
        if m:
            i["mins"] = int(m.group(1))
    put_if_changed("articles/index.html", render_index(items).encode(), "Articles: update index")
    feed = [{"slug": i["slug"], "title": i["title"], "excerpt": i["excerpt"], "date": i["date"],
             "topic_key": i.get("topic_key", ""), "mins": i.get("mins"), "segment": seg_of(i)}
            for i in sorted((x for x in items if x["status"] == "published"),
                            key=lambda x: x["date"], reverse=True)]
    put_if_changed("articles/articles.json", json.dumps(feed, indent=2, ensure_ascii=False).encode(),
                   "Articles: update feed for the homepage")
    old, _ = site_get("sitemap.xml")
    put_if_changed("sitemap.xml", update_sitemap(old.decode() if old else "", items).encode(),
                   "Articles: update sitemap")
    save_articles(items)


if __name__ == "__main__":
    {"generate": generate, "publish": publish}[sys.argv[1]]()
