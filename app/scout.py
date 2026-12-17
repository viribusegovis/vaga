"""Search LinkedIn and company career sites for jobs worth applying to, and
rank them against the CV.

    python scout.py                     run every search in searches.yaml
    python scout.py --only pt-dotnet    run one LinkedIn search
    python scout.py --all               include postings seen on an earlier run
    python scout.py --no-llm            skip the description-reading pass
    python scout.py --no-linkedin       career sites only
    python scout.py --no-careers        LinkedIn only
    python scout.py --fast              career sites and the dataset already on disk; no LinkedIn

Reads the saved searches and rules from searches.yaml, pulls cards from
LinkedIn's public jobs-guest endpoint and postings from the career sites
careers.py reads, drops anything hitting a hard filter, scores the rest against
cv/master.yaml, and writes results.md.

The LinkedIn endpoint is the fragment LinkedIn serves to logged-out visitors. It
is undocumented, rate-limited, and can change shape without notice, so every
selector below is best-effort and a parse miss degrades to a lower-confidence
score rather than a crash.
"""

import argparse
import asyncio
import html as htmllib
import json
import re
import sys
import time
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlencode

import httpx
import yaml
from lxml import html

import enrich
import net
import store

# Job titles are Portuguese, Hungarian, German… and Windows consoles default to
# cp1252, where printing one of those characters raises UnicodeEncodeError and
# kills the run. The web UI reads this stdout, so a crash here is a failed fetch.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = store.ROOT
MASTER = store.CV / "master.yaml"
CONFIG = store.CONFIG
RESULTS = store.DATA / "results.md"

LINKEDIN_API = "https://www.linkedin.com/jobs-guest/jobs/api"
# When LinkedIn last asked us to wait, kept across runs: a fetch started right
# after a rate-limited one would otherwise walk straight back into the limit.
COOLDOWN = store.DATA / "linkedin.json"
# Seconds of randomness added to each gap between LinkedIn requests, so the
# traffic is not a metronome.
JITTER = 0.5

# LinkedIn's filter codes. Measured against the guest endpoint: f_TPR genuinely
# filters (any -> 191-day-old posts, 24h -> 1 day, 7d -> 6), but f_E and f_WT are
# ignored — entry/mid-senior/executive return identical results, and so do
# remote/hybrid/onsite. They are still sent in case that changes, but nothing
# may depend on them: seniority and work mode are decided here, not by LinkedIn.
TPR = {"24h": "r86400", "7d": "r604800", "30d": "r2592000", "any": ""}
EXPERIENCE = {
    "internship": "1", "entry": "2", "associate": "3",
    "mid-senior": "4", "director": "5", "executive": "6",
}
WORK_TYPE = {"onsite": "1", "remote": "2", "hybrid": "3"}

UA = net.UA


# --------------------------------------------------------------------- helpers

def fold(s):
    """Lowercase and strip accents, so 'Santarem' matches 'Santarém'."""
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def term_re(term):
    """Word-boundary match that survives '.NET', 'C#', 'C++', 'Node.js'."""
    return re.compile(r"(?<![a-z0-9+#.])" + re.escape(fold(term)) + r"(?![a-z0-9+#])")


REGION = re.compile(r"\b(europe|european|eu|emea|eea|cet|cest|schengen|"
                    r"worldwide|anywhere|global|globally)\b")
# Words that can sit beside a region without narrowing it.
REGION_FILLER = re.compile(r"\b(remote|remotely|fully|full|distributed|wfh|remoto|"
                           r"teletrabalho|work|from|home|based|time|zones?|timezones?|"
                           r"union|only|first|in|within|or|and|the|preferred|countries)\b")


def open_region(location):
    """Does the location itself open the role to Europe or the world?

    True for "Remote - EMEA", "Europe", "EU (Remote)", "Worldwide". False when
    the word is just part of a place: "MUFG Global Service - Bengaluru",
    "Anywhere in Belgium", "HY EMEA UK Frimley". A segment counts only when
    nothing but region and filler words is left in it. careers.py filters on
    this too.
    """
    for seg in re.split(r"[,;/|()]| - | – ", fold(location)):
        if REGION.search(seg):
            rest = re.sub(r"[^a-z]+", " ", REGION_FILLER.sub(" ", REGION.sub(" ", seg)))
            if not rest.strip():
                return True
    return False


@contextmanager
def timed(stage):
    """Print a stage's wall-clock time to stderr, for before/after comparisons."""
    start = time.perf_counter()
    try:
        yield
    finally:
        print("  timing: %s %.1fs" % (stage, time.perf_counter() - start),
              file=sys.stderr, flush=True)


def text_of(el):
    return re.sub(r"\s+", " ", el.text_content()).strip() if el is not None else ""


def first(doc, xpath):
    found = doc.xpath(xpath)
    return found[0] if found else None


# --------------------------------------------------------------------- fetching

class LinkedIn:
    """Thin client over the jobs-guest endpoints, with backoff on 429.

    Every request goes through `gate`, LinkedIn's one gate: one request at a
    time, `delay` seconds apart, and a 429 pauses all of them. Searches and
    description fetches share it, so nothing can outrun the rate limit.
    """

    def __init__(self, http, gate, cfg, api, cooldown):
        self.http = http
        self.gate = gate
        self.api = api
        self.cooldown = cooldown
        self.requests = 0
        self.delay = cfg.get("delay", 1.5)
        self.detail_delay = cfg.get("detail_delay", 1.0)
        self.retries = cfg.get("retries", 3)
        self.timeout = cfg.get("timeout", 20)
        self.blocked = False

    def resume_cooldown(self):
        """Honour a wait an earlier run was told to observe. Returns seconds left."""
        if not self.cooldown.exists():
            return 0.0
        left = json.loads(self.cooldown.read_text(encoding="utf-8"))["resume_at"] - time.time()
        if left > 0:
            self.gate.back_off(left)
        return max(0.0, left)

    def cool_down(self, seconds):
        """Pause every LinkedIn request for `seconds`, in this run and the next."""
        self.gate.back_off(seconds)
        store.write_atomic(self.cooldown, json.dumps({"resume_at": time.time() + seconds}))

    async def get(self, url):
        wait = self.delay
        for _ in range(self.retries):
            try:
                async with self.gate:
                    self.requests += 1
                    r = await self.http.get(url, timeout=self.timeout)
            except httpx.HTTPError as e:
                print("    ! %s, retrying" % type(e).__name__, file=sys.stderr)
                wait *= 2
                self.gate.back_off(wait)
                continue
            if r.status_code == 200:
                return r.text
            if r.status_code == 429:
                # Rate limited. Back off hard; LinkedIn stays annoyed a while.
                wait = net.retry_after(r) or wait * 3
                print("    ! 429, sleeping %.0fs" % wait, file=sys.stderr)
                self.cool_down(wait)
                continue
            if r.status_code in (400, 404):
                return None
            print("    ! HTTP %s" % r.status_code, file=sys.stderr)
            wait *= 2
            self.gate.back_off(wait)
        self.blocked = True
        return None

    async def search(self, spec, pages):
        """Cards for one saved search, up to `pages` pages.

        Every page is read, even after one with nothing new on it. sortBy=DD is
        not strictly newest-first on the guest endpoint: in a measured run, 3
        of 5 searches had unseen cards only on pages after an all-known page,
        and stopping there would have missed 11 cards in a run that found 11
        new jobs.
        """
        params = {
            "keywords": spec["keywords"],
            "location": spec.get("location", ""),
            "sortBy": "DD",
        }
        tpr = TPR.get(str(spec.get("posted_within", "7d")))
        if tpr:
            params["f_TPR"] = tpr
        levels = spec.get("experience")
        if levels:
            params["f_E"] = ",".join(EXPERIENCE[x] for x in levels if x in EXPERIENCE)
        modes = spec.get("work_type")
        if modes:
            params["f_WT"] = ",".join(WORK_TYPE[m] for m in modes if m in WORK_TYPE)

        # The endpoint pages by whatever it feels like — 10 at a time in
        # practice, not the 25 the URL implies. Stepping by a hardcoded 25 both
        # skipped results 10-24 of every query and tripped a "fewer than 25 means
        # last page" check on page one, so every search only ever returned its
        # first 10 hits and `pages` did nothing. Step by what actually came back.
        out, seen_ids = [], set()
        start = 0
        for _ in range(pages):
            params["start"] = start
            body = await self.get(self.api + "/seeMoreJobPostings/search?" + urlencode(params))
            if not body or not body.strip():
                break
            cards = parse_cards(body)
            if not cards:
                break
            fresh = [c for c in cards if c["id"] not in seen_ids]
            if not fresh:
                break       # the endpoint is repeating itself: no more results
            seen_ids.update(c["id"] for c in fresh)
            out.extend(fresh)
            start += len(cards)
        return out

    async def detail(self, job_id):
        # The gate already paces requests; detail_delay is an *extra* pause on
        # top, so it defaults to 0. Raise it only if LinkedIn starts 429ing.
        body = await self.get(self.api + "/jobPosting/" + job_id)
        if self.detail_delay:
            self.gate.back_off(self.detail_delay)
        return parse_detail(body) if body else {}


def parse_cards(fragment):
    """Pull job records out of one jobs-guest results fragment.

    The endpoint returns bare <li> elements, not a document, so they get wrapped
    before parsing. Every selector is best-effort: LinkedIn changes these class
    names without notice, and a miss should cost one field, not the whole run.
    """
    doc = html.fromstring("<ul>" + fragment + "</ul>")
    jobs = []
    for card in doc.xpath("//*[@data-entity-urn]"):
        job_id = card.get("data-entity-urn", "").rsplit(":", 1)[-1]
        if not job_id.isdigit():
            continue
        link = first(card, ".//a[contains(@class,'base-card__full-link')]/@href")
        posted = first(card, ".//time/@datetime")
        # LinkedIn lazy-loads logos, so the real URL is in data-delayed-url and
        # src is a grey placeholder.
        logo = first(card, ".//img[contains(@class,'artdeco-entity-image')]/@data-delayed-url")
        company_url = first(card, ".//*[contains(@class,'base-search-card__subtitle')]//a/@href")
        jobs.append({
            "id": job_id,
            "logo": logo or "",
            "company_url": (company_url or "").split("?")[0],
            "title": text_of(first(card, ".//*[contains(@class,'base-search-card__title')]")),
            "company": text_of(first(card, ".//*[contains(@class,'base-search-card__subtitle')]")),
            "location": text_of(first(card, ".//*[contains(@class,'job-search-card__location')]")),
            "posted": posted or "",
            "url": (link or "https://www.linkedin.com/jobs/view/" + job_id).split("?")[0],
        })
    return jobs


# LinkedIn writes descriptions with a small, well-behaved tag set. Keeping it
# means the UI can show the poster's own headings and bullet lists instead of
# one flattened wall of text; everything outside the set is unwrapped, and all
# attributes are dropped, so no styling, scripts or tracking pixels come along.
KEEP_TAGS = {"p", "ul", "ol", "li", "strong", "em", "b", "i", "br", "h1", "h2",
             "h3", "h4", "h5", "h6", "blockquote"}


def clean_html(el):
    """Whitelist an element's markup and return its inner HTML."""
    from lxml import etree
    # Unwrapping these would keep their text; they have to go entirely.
    for e in el.xpath(".//script | .//style | .//noscript | .//iframe"):
        e.getparent().remove(e)
    present = {e.tag for e in el.iter() if isinstance(e.tag, str)}
    drop = present - KEEP_TAGS - {el.tag}
    if drop:
        etree.strip_tags(el, *drop)
    for e in el.iter():
        if isinstance(e.tag, str):
            e.attrib.clear()
    # el.text is already unescaped, so it has to be escaped again: "&lt;img
    # onerror=...&gt;" at the start of a description would otherwise come back
    # as a live tag, and this is rendered |safe. Children are escaped by tostring.
    inner = htmllib.escape(el.text or "", quote=False) + "".join(
        html.tostring(c, encoding="unicode") for c in el)
    # LinkedIn pads with <p><br></p> for spacing; collapse the runs.
    inner = re.sub(r"(?:<p>\s*<br\s*/?>\s*</p>\s*)+", "", inner)
    return re.sub(r"\s+", " ", inner).strip()


def parse_detail(body):
    doc = html.fromstring(body)
    desc = first(doc, "//*[contains(@class,'show-more-less-html__markup')]")
    if desc is None:
        desc = first(doc, "//*[contains(@class,'description__text')]")
    criteria = {}
    for item in doc.xpath("//*[contains(@class,'description__job-criteria-item')]"):
        k = text_of(first(item, ".//*[contains(@class,'description__job-criteria-subheader')]"))
        v = text_of(first(item, ".//*[contains(@class,'description__job-criteria-text')]"))
        if k:
            criteria[fold(k)] = v
    return {
        "description": text_of(desc),                       # plain, for the LLM
        "description_html": clean_html(desc) if desc is not None else "",
        "seniority": criteria.get("seniority level", ""),
        "employment_type": criteria.get("employment type", ""),
        "job_function": criteria.get("job function", ""),
    }


# ---------------------------------------------------------------------- judging

def hard_reject(job, rules, commute=None):
    """Return the reason this job is not worth scoring, or None."""
    # A career-site posting its board no longer lists has closed. One already
    # marked interested or applied stays visible, flagged, rather than vanishing.
    if job.get("closed") and job.get("status", "new") in ("new", "dismissed"):
        return "no longer listed on the career site (since %s)" % job["closed"]

    title = fold(job.get("title", ""))
    for term in rules.get("title_terms", []):
        if term_re(term).search(title):
            return "title says %r" % term

    llm = job.get("llm") or {}

    # Where the model has read the posting its answer wins: the regex cannot
    # tell "5 years required" from "5 years preferred", and it only knows the
    # English phrasings. Fall back to the regex when no facts were extracted.
    years = llm.get("years_required")
    if years is not None:
        if years >= rules.get("max_years", 5) and llm.get("years_are_hard_requirement"):
            return "requires %d years" % years
    else:
        desc = fold(job.get("description", ""))
        for pattern in rules.get("description_patterns", []):
            m = re.search(pattern, desc, re.I)
            if m:
                return "wants " + m.group(0).strip()

    speaks = {fold(x) for x in rules.get("languages_spoken", [])}
    for want in llm.get("languages_required", []):
        if speaks and fold(want) not in speaks:
            return "needs " + want

    days = llm.get("onsite_days_per_week")
    if days is not None and days > rules.get("max_onsite_days", 3):
        return "%d days a week on-site" % days

    # Outside a country you can travel in daily, only fully remote is possible.
    # LinkedIn's remote filter is not reliable — a search asking for remote in
    # the EU returned a hybrid role in Budapest — so this checks the posting
    # itself rather than trusting the search that found it.
    countries = rules.get("commutable_countries") or []
    if commute and countries and not locate(job.get("location", ""),
                                            commute, countries)[1]:
        # Abroad. Only remote work is possible at all...
        if job.get("mode") in ("hybrid", "onsite"):
            return "%s, and not commutable from home" % job["mode"]
        # ...and "remote" abroad usually means remote *from that country*.
        # A posting advertised as "Remote — Bulgaria" still wants you living in
        # Bulgaria, so it has to actually permit working from home before it
        # counts. Anything that does not say is treated as not permitting it.
        scope = llm.get("remote_scope", "unclear")
        # Career sites often say it in the location itself — "Remote - Europe" —
        # and that is as good an answer as the model's.
        if scope == "unclear" and open_region(job.get("location", "")):
            scope = "eu_eea"
        allowed = [fold(c) for c in llm.get("remote_countries", [])]
        home = [fold(c) for c in countries]
        if scope == "listed" and not any(c in allowed for c in home):
            where = ", ".join(llm.get("remote_countries") or []) or "elsewhere"
            return "remote, but only from " + where
        if scope == "unclear":
            return "abroad, and does not say it can be done from %s" % countries[0]

    # Only pure on-site is a problem; remote/hybrid in the same city is fine.
    if job.get("mode") == "onsite":
        loc = fold(job.get("location", ""))
        for city in rules.get("onsite_cities", []):
            if fold(city) in loc:
                return "on-site in " + city
    return None


def beyond_rescue(job, rules, commute):
    """The reason hard_reject will drop this posting whatever the model reads, or None.

    Run before the model, so a posting that cannot survive never costs a read.
    Only one case qualifies: a location you cannot commute to, in a posting
    that never mentions remote work or a region. Everything else hard_reject
    decides can be overturned by the model's facts (it can tell "5 years
    preferred" from "required", the regex cannot), so it is left to the model.
    On the 877 postings read so far this drops 37, none the model had kept.
    """
    countries = rules.get("commutable_countries") or []
    if not (commute and countries) or locate(job.get("location", ""), commute, countries)[1]:
        return None
    blob = fold("%s %s %s" % (job.get("title", ""), job.get("location", ""),
                              job.get("description", "")))
    if enrich.REMOTE_HINT.search(blob) or REGION.search(blob):
        return None
    # "Candidates residing in Portugal or Spain welcome": the model can list
    # your country as one the work may be done from.
    if any(term_re(c).search(blob) for c in countries):
        return None
    return "abroad, and the posting never mentions remote work"


def rough_score(job, skills, cfg):
    """score() before the model has read the posting: the order it reads in."""
    probe = dict(job, mode=infer_mode(job), age_days=age_days(job.get("posted", "")))
    return score(probe, skills, cfg["scoring"],
                 cfg["reject"].get("commutable_countries") or [])[0]


def infer_mode(job):
    """Best available reading of where the work happens.

    The model's answer counts only when it can quote the posting for it: asked
    without evidence it will commit to "onsite" from silence, which is how a
    genuinely remote role got rejected for the city its employer sits in. Next
    comes a career site's own workplace field, then the keyword scan, and
    finally "unknown".

    There is deliberately no LinkedIn-workplace fallback here. The guest
    endpoint ignores the f_WT filter entirely — remote, hybrid and onsite return
    byte-identical results — so any workplace value derived from it is invented.
    A career site's `ats_mode` is different: it is the employer's own structured
    answer, read from their ATS.
    """
    llm = job.get("llm") or {}
    mode = llm.get("work_mode", "unclear")
    if mode in ("remote", "hybrid", "onsite") and llm.get("work_mode_evidence"):
        return mode
    if mode in ("remote", "hybrid", "onsite"):
        return mode
    if job.get("ats_mode") in ("remote", "hybrid", "onsite"):
        return job["ats_mode"]
    blob = fold("%s %s %s" % (job.get("title", ""), job.get("location", ""),
                              job.get("description", "")))
    if re.search(r"\bhybrid\b|\bhibrido\b", blob):
        return "hybrid"
    if re.search(r"\b(remote|remoto|teletrabalho|work from home)\b", blob):
        return "remote"
    if re.search(r"\bon[- ]?site\b|\bpresencial\b|\bin[- ]office\b", blob):
        return "onsite"
    return "unknown"


def locate(location, table, countries=()):
    """Return (commute factor, whether daily travel there is possible at all).

    Locations are read left to right, so 'Porto, Portugal' matches Porto and not
    Portugal — LinkedIn writes them most-specific-first, and matching the
    longest key instead would hand a Porto job the country-wide default.

    Two things decide "reachable". A city named in the commute table is
    reachable by definition, which matters because LinkedIn writes plenty of
    locations without a country at all — 'Lisbon Metropolitan Area', 'Greater
    Braga Area'. Otherwise the country has to be one of `countries`. Anything
    else is abroad, and must not score like an unlisted town at home:
    'Budapest, Hungary' was reaching the top of the list on `unknown_city`.
    """
    if not (location or "").strip():
        # No location at all is unknown, not foreign. Dropping a posting for a
        # field LinkedIn simply did not fill in would be the wrong call.
        return table.get("unknown_city", 0.5), True
    for segment in fold(location).split(","):
        segment = segment.strip()
        best = None
        for city, factor in table.items():
            if city in ("unknown_city", "abroad"):
                continue
            if fold(city) in segment and (best is None or len(city) > best[0]):
                best = (len(city), factor)
        if best:
            return best[1], True
    if not countries or any(fold(c) in fold(location) for c in countries):
        return table.get("unknown_city", 0.5), True
    return table.get("abroad", 0.1), False


def commute_factor(location, table, countries=()):
    """How reachable a location is, 0-1, from the commute table in searches.yaml.

    Thin wrapper over locate(), which also returns the matched key; scoring only
    wants the number. See locate() for the left-to-right matching rule.
    """
    return locate(location, table, countries)[0]


def score(job, skills, cfg, countries=()):
    """Rank one posting 0-100 against master.yaml. Returns (score, reasons).

    Four weighted components, all normalised to 0-1 before weighting, except
    seniority which is signed (-1 to 1) so a mid-senior posting actively loses
    points instead of merely failing to gain them.

    Deterministic and cheap: it runs per request, so changing a weight in
    Preferences and reloading re-ranks instantly without refetching anything.
    The LLM never scores — its extracted facts only override the regex guesses
    here, which is what keeps a ranking reproducible and auditable. `reasons` is
    what the "Why 72" panel shows.
    """
    w = cfg["weights"]
    tier_points = cfg["skill_tier_points"]
    blob = fold("%s %s" % (job.get("title", ""), job.get("description", "")))
    llm = job.get("llm") or {}
    reasons = []

    # Skills, tiered: a .NET match counts for more than a Kafka mention.
    hits, points = [], 0
    for tier, names in skills.items():
        for name in names:
            if term_re(name).search(blob):
                hits.append(name)
                points += tier_points.get(tier, 1)
    skills_c = min(points / 18, 1.0)
    if hits:
        reasons.append("matches " + ", ".join(hits[:8]) + ("..." if len(hits) > 8 else ""))

    # Seniority: boost terms, minus LinkedIn's own mid-senior label.
    # Signed, not clamped at zero: a mid-senior posting should lose points, not
    # merely fail to gain them, or a long tech-stack list carries it to the top.
    boost = sum(p for t, p in cfg["boost_terms"].items() if term_re(t).search(blob))
    if fold(job.get("seniority", "")).startswith("mid"):
        boost -= cfg.get("mid_senior_penalty", 8)
    if "junior_suitable" in llm:
        boost += cfg.get("junior_suitable_bonus", 6) * (1 if llm["junior_suitable"] else -2)
    seniority_c = max(-1.0, min(boost / 12, 1.0))
    if boost > 0:
        reasons.append("junior-facing wording")
    elif boost < 0:
        reasons.append("listed as mid-senior")

    # Work mode, discounted by how bad the commute is.
    mode = job.get("mode", "unknown")
    factor = 1.0 if mode == "remote" else commute_factor(job.get("location", ""),
                                                        cfg["commute"], countries)
    mode_c = cfg["mode_weight"].get(mode, 0.6) * factor
    days = llm.get("onsite_days_per_week")
    if days:
        # A stated number of office days beats the mode label: two days in
        # Lisbon is fine, three is workable, four is not.
        mode_c *= cfg.get("onsite_day_factor", {}).get(days, 0.3)
        reasons.append("%s, %d day/wk on-site, commute %.2f" % (mode, days, factor))
    else:
        reasons.append("%s, commute %.2f" % (mode, factor))

    # Freshness: linear decay over 30 days. An unknown date scores neutral, not
    # full marks — otherwise a posting whose date failed to parse quietly
    # outranks one that is genuinely fresh.
    days = job.get("age_days")
    fresh_c = 0.5 if days is None else max(0.0, 1 - days / 30)

    total = (
        w["skills"] * skills_c
        + w["seniority"] * seniority_c
        + w["work_mode"] * mode_c
        + w["freshness"] * fresh_c
    ) / sum(w.values()) * 100
    return max(0, round(total)), reasons


def age_days(posted):
    try:
        d = datetime.fromisoformat(posted).date()
    except (ValueError, TypeError):
        return None
    return max(0, (date.today() - d).days)


# ----------------------------------------------------------------------- output

def slug(job):
    """A stable folder name for cv/applications, e.g. 2026-08-acme-junior-dotnet.

    Dated from when the posting was first seen, not from today. Using today's
    date meant every slug silently changed at the turn of the month, orphaning
    the application folder that had already been written for it — the CV was
    still on disk, but the app no longer believed it existed.
    """
    def clean(s, n):
        return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", fold(s))).strip("-")[:n]
    when = (job.get("first_seen") or date.today().isoformat())[:7]
    stem = "%s-%s-%s" % (when, clean(job.get("company", ""), 20),
                         clean(job.get("title", ""), 30))
    return stem.strip("-")


def entry(job):
    bits = [
        "### %s - %s" % (job["score"], job.get("title", "?")),
        "",
        "**%s** - %s%s" % (
            job.get("company", "?"), job.get("location", ""),
            "" if job.get("age_days") is None else " - posted %dd ago" % job["age_days"]),
        "",
        job.get("url", ""),
        "",
        "- " + "\n- ".join(job["reasons"]),
    ]
    if job.get("employment_type"):
        extra = ", " + job["seniority"] if job.get("seniority") else ""
        bits.append("- " + job["employment_type"] + extra)
    llm = job.get("llm") or {}
    if llm.get("salary"):
        bits.append("- pay: " + llm["salary"])
    if llm.get("summary"):
        bits.append("- " + llm["summary"])
    if not job.get("description"):
        bits.append("- *description not fetched, score is title-only; check manually*")
    elif not llm:
        bits.append("- *not read by the model; scored on keywords alone*")
    bits.append("")
    bits.append("`applications/%s`  <- folder name for the tailor step" % slug(job))
    return "\n".join(bits)


def write_results(kept, rejected, cutoff, blocked):
    good = [j for j in kept if j["score"] >= cutoff]
    borderline = [j for j in kept if j["score"] < cutoff]
    lines = [
        "# Job scout - " + datetime.now().strftime("%Y-%m-%d %H:%M"),
        "",
        "%d worth a look, %d borderline, %d filtered out."
        % (len(good), len(borderline), len(rejected)),
        "",
    ]
    if blocked:
        lines += ["> **Rate-limited partway through** - this run is incomplete. "
                  "Wait an hour and rerun.", ""]
    if good:
        lines += ["## Worth a look", ""] + [entry(j) + "\n" for j in good]
    if borderline:
        lines += ["## Borderline", ""] + [entry(j) + "\n" for j in borderline]
    if rejected:
        lines += ["## Filtered out", ""]
        lines += ["- **%s** - %s - _%s_" % (t, c, r) for t, c, r in rejected]
        lines.append("")
    RESULTS.write_text("\n".join(lines), encoding="utf-8")


# ------------------------------------------------------------------------- main

def same_posting(job):
    """Company and title, normalised: how one posting is recognised across sources."""
    return (re.sub(r"[^a-z0-9]", "", fold(job.get("company", ""))),
            re.sub(r"\s+", " ", fold(job.get("title", ""))).strip())


def origin(job):
    return "linkedin" if job.get("source", "linkedin") == "linkedin" else "careers"


def dedupe(found, jobs):
    """Drop newly found postings that are already cached under the other source.

    The same opening is often on LinkedIn and on the company's own board. Only
    that cross-source copy is dropped: one company can genuinely have five
    ".NET Developer" openings, and those all arrive from the same source. A
    posting already in the cache always survives, so its status and note are
    never split from it. A closed copy blocks nothing, so a reposted role shows
    up again. Between two new copies the career-site one wins: it links
    straight to the employer's form and arrived with its description.
    """
    known = {(origin(j), same_posting(j)) for j in jobs.values() if not j.get("closed")}
    out = {}
    for jid, job in sorted(found.items(), key=lambda kv: origin(kv[1]) == "linkedin"):
        if jid in jobs:
            out[jid] = job
            continue
        other = "careers" if origin(job) == "linkedin" else "linkedin"
        if (other, same_posting(job)) in known:
            continue
        known.add((origin(job), same_posting(job)))
        out[jid] = job
    return out


def judge(jobs, ids, cfg, skills):
    """Filter and score the given job ids. Returns (kept, rejected)."""
    kept, rejected = [], []
    for jid in ids:
        job = jobs[jid]
        job["mode"] = infer_mode(job)
        job["age_days"] = age_days(job.get("posted", ""))
        reason = hard_reject(job, cfg["reject"], cfg["scoring"]["commute"])
        if reason:
            job["rejected"] = reason
            rejected.append((job.get("title", "?"), job.get("company", "?"), reason))
            continue
        job.pop("rejected", None)
        job["score"], job["reasons"] = score(
            job, skills, cfg["scoring"], cfg["reject"].get("commutable_countries") or [])
        kept.append(job)
    kept.sort(key=lambda j: j["score"], reverse=True)
    return kept, rejected


def main():
    ap = argparse.ArgumentParser(description="Job scout: LinkedIn plus company career sites")
    ap.add_argument("--only", metavar="ID", help="run just this LinkedIn search")
    ap.add_argument("--all", action="store_true", help="include already-seen postings")
    ap.add_argument("--no-llm", action="store_true", help="skip the description pass")
    ap.add_argument("--no-linkedin", action="store_true", help="career sites only")
    ap.add_argument("--no-careers", action="store_true", help="LinkedIn only")
    ap.add_argument("--fast", action="store_true",
                    help="career sites and the dataset already on disk; no LinkedIn")
    args = ap.parse_args()

    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    skills = yaml.safe_load(MASTER.read_text(encoding="utf-8"))["skills"]
    jobs = store.load()

    if args.fast and (args.only or args.no_careers):
        sys.exit("--fast reads only the career sites; it cannot be combined with "
                 "--only or --no-careers")
    searches = [] if (args.no_linkedin or args.fast) else cfg["searches"]
    if args.only:
        searches = [s for s in searches if s["id"] == args.only]
        if not searches:
            sys.exit("no search with id %r" % args.only)

    # --only names one LinkedIn search, so it means "just that".
    use_careers = bool(cfg.get("careers", {}).get("enabled")) and not (args.no_careers
                                                                         or args.only)
    use_llm = bool(cfg.get("llm", {}).get("enabled")) and not args.no_llm
    run_start = time.perf_counter()
    # Imported here, not at the top: careers builds on this module's helpers.
    import careers
    chunks = careers.local_chunks if args.fast else careers.dataset_chunks
    kept, rejected = asyncio.run(fetch(cfg, skills, jobs, searches, use_careers, use_llm,
                                       args.all, chunks))
    print("  timing: total %.1fs" % (time.perf_counter() - run_start),
          file=sys.stderr, flush=True)
    # Last, because the web app shows a finished run's final lines.
    above = sum(1 for j in kept if j["score"] >= cfg["scoring"]["interesting_at"])
    print("%d worth a look, %d borderline, %d filtered -> %s"
          % (above, len(kept) - above, len(rejected), RESULTS.name), flush=True)


def take_careers(jobs, before, batch):
    """Merge career-site postings as they arrive. Returns (accepted, fresh ids).

    Safe before LinkedIn has finished: dedupe drops a career-site posting only
    for a LinkedIn copy already in the cache (`before`), never for one found
    this run, so this answer is the one the full dedupe will give.
    """
    accepted = dedupe({j["id"]: j for j in batch}, before)
    fresh = store.merge(jobs, accepted)
    for jid in accepted:
        # Read live this run means open.
        jobs[jid].pop("closed", None)
    return accepted, fresh


def reconcile(jobs, before, found, early, gone):
    """Merge the rest of `found` once every listing is in. Returns (kept, fresh ids).

    `early` is what take_careers already merged. The full dedupe has to agree
    with it; if it ever does not, the early merge was wrong and that is a bug.
    """
    kept = dedupe(found, before)
    if set(early) != {jid for jid in kept if origin(kept[jid]) == "careers"}:
        raise RuntimeError("early career-site merge disagrees with dedupe: %s"
                           % sorted(set(early) ^ {jid for jid in kept
                                                  if origin(kept[jid]) == "careers"}))
    fresh = store.merge(jobs, {jid: j for jid, j in kept.items() if jid not in early})
    today = date.today().isoformat()
    for jid in kept:
        jobs[jid].pop("closed", None)
    for jid in gone:
        jobs[jid].setdefault("closed", today)
    return kept, fresh


async def fetch(cfg, skills, jobs, searches, use_careers, use_llm, rescore_all, chunks):
    """One "Fetch new": every source at once, descriptions read as they land.

    LinkedIn's searches and the career sites run side by side. Career-site
    postings are merged and handed to the model as each board is read.
    LinkedIn's wait until both listings are done, because a LinkedIn posting
    loses to a career-site copy found this run, and the description budget
    goes to the newest of what survives. Returns judge()'s (kept, rejected).
    """
    # What the cache held before this run. Dedupe, `gone` and the dataset's
    # "already have it" all ask about this, not about the jobs merged meanwhile.
    before = {jid: dict(j) for jid, j in jobs.items()}
    fcfg = cfg["fetch"]
    gates = net.Gates(cfg.get("careers", {}).get("workers", 8),
                      cfg.get("careers", {}).get("retries", 3),
                      {"www.linkedin.com": net.Gate(1, fcfg.get("delay", 1.5), JITTER,
                                                    fcfg.get("retries", 3))})
    # LinkedIn has a client of its own: it only ever uses one connection, and
    # in the shared pool a burst of board requests could hold it past its
    # timeout, which would read as LinkedIn blocking the run.
    async with net.client(fcfg.get("timeout", 20)) as http, \
            net.client(fcfg.get("timeout", 20)) as li_http, \
            store.Autosave(*store.whole(jobs, store.JOBS), enrich.SAVE_EVERY) as saver:
        li = LinkedIn(li_http, gates.for_url(LINKEDIN_API), fcfg, LINKEDIN_API, COOLDOWN)
        if searches:
            left = li.resume_cooldown()
            if left:
                print("  LinkedIn asked us to wait; resuming in %.0fs" % left, flush=True)
        reader = enrich.Reader(http, cfg.get("llm", {}), cfg["reject"], cfg["scoring"]["commute"],
                               False, saver, lambda job: rough_score(job, skills, cfg))
        if use_llm and await reader.start():
            # Cached LinkedIn postings first. Cached career-site ones wait for
            # the listings: one that has closed this run is not worth reading.
            for job in jobs.values():
                if origin(job) == "linkedin":
                    reader.offer(job)

        li_found, early, fresh = {}, {}, []
        careers_out = ({}, set())

        def on_careers(batch):
            accepted, new = take_careers(jobs, before, batch)
            early.update(accepted)
            fresh.extend(new)
            saver.mark()
            for jid in accepted:
                reader.offer(jobs[jid])

        async def linkedin():
            with timed("linkedin searches"):
                for spec in searches:
                    print("  %s: %s in %s" % (spec["id"], spec["keywords"],
                                              spec.get("location", "")))
                    for job in await li.search(spec, spec.get("pages", 2)):
                        li_found.setdefault(job["id"], dict(job, via=spec["id"],
                                                            source="linkedin"))
                    print("    %d unique so far" % len(li_found), flush=True)

        async def career_sites():
            nonlocal careers_out
            import careers
            ccfg = cfg["careers"]
            client = careers.Client(http, gates, ccfg["retries"], ccfg["timeout"])
            with timed("careers total"):
                careers_out = await careers.collect(client, cfg, before, on_careers, chunks)

        async with asyncio.TaskGroup() as tg:
            tg.create_task(linkedin())
            if use_careers:
                tg.create_task(career_sites())

        got, gone = careers_out
        found, new = reconcile(jobs, before, {**li_found, **got}, early, gone)
        fresh.extend(new)
        saver.mark()
        for jid in before:
            reader.offer(jobs[jid])
        print("")
        print("%d found, %d new%s" % (len(found), len(fresh),
                                      ", %d no longer listed" % len(gone) if gone else ""),
              flush=True)

        # Descriptions, for the new LinkedIn ones only — the fetch budget is the
        # scarce bit. Career-site postings arrive with theirs.
        budget = fcfg["max_details"]
        wanted = [jid for jid in sorted(fresh, key=lambda j: jobs[j].get("posted", ""),
                                        reverse=True)
                  if jobs[jid].get("source", "linkedin") == "linkedin"
                  # Skip the fetch when the title alone already disqualifies it.
                  and not hard_reject(jobs[jid],
                                      {"title_terms": cfg["reject"].get("title_terms", [])})]
        wanted = wanted[:budget]
        with timed("linkedin descriptions (%d)" % len(wanted)):
            for n, jid in enumerate(wanted, 1):
                jobs[jid].update(await li.detail(jid))
                print("  description %d/%d" % (n, len(wanted)), flush=True)
                saver.mark()
                reader.offer(jobs[jid])

        with timed("llm after fetch"):
            await reader.finish()

        print("  counts: %d LinkedIn requests, %d model calls" % (li.requests, reader.calls),
              file=sys.stderr, flush=True)

        with timed("judge + write"):
            todo = list(jobs) if rescore_all else fresh
            kept, rejected = judge(jobs, todo, cfg, skills)
            write_results(kept, rejected, cfg["scoring"]["interesting_at"], li.blocked)
            saver.mark()
    return kept, rejected


if __name__ == "__main__":
    main()
