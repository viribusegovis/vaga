"""Find jobs on company career sites, alongside the LinkedIn search.

Most companies hire through one of a handful of applicant tracking systems
(Greenhouse, Lever, Ashby, Teamtailor, ...), and most of those publish a public,
keyless feed of every open role: the same feed the company's own careers page is
built from. Reading it is the intended use, so there is none of LinkedIn's
rate-limit dance, and the full description arrives in the same response.

A board gets read one of two ways:

  companies.yaml  boards you chose. Every listing is read from the company's
                  own ATS on each run.
  the dataset     a daily dump of ~1.4M postings from ~29k boards, built from
                  Common Crawl by Feashliaa/job-board-aggregator. It is filtered
                  here for remote-in-Europe and home-country roles, then every
                  match is re-read live from its ATS, so a posting that closed
                  since the dump is dropped instead of shown.

Search engines only ever discover *boards* (`discover`), never jobs. What a
search result says about a posting is weeks stale and knows nothing about the
CV, so every job still comes from a live feed and goes through the same scorer.

    python careers.py detect URL        which ATS a careers page runs on
    python careers.py add URL [NAME]    detect it, then add it to companies.yaml
    python careers.py seed              add boards from the Portugal tech list
    python careers.py discover          find boards with Brave Search

Fetching itself runs from scout.py, so "Fetch new" covers both sources.
"""

import argparse
import gzip
import hashlib
import html as htmllib
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from functools import lru_cache
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote, urljoin, urlparse

import httpx
import yaml
from lxml import etree, html

import scout
import store

# Same reason as in scout.py: company names and titles are not all cp1252.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

COMPANIES = store.COMPANIES
CACHE = store.DATA / "careers"

DATASET = "https://feashliaa.github.io/job-board-data/data/chunks"
PORTUGAL_LIST = ("https://raw.githubusercontent.com/marmelo/"
                 "tech-companies-in-portugal/master/README.md")
BRAVE = "https://api.search.brave.com/res/v1/web/search"

# Prefixes for job ids, which end up in URLs and folder names, so they stay short.
SHORT = {
    "greenhouse": "gh", "lever": "lv", "ashby": "ab", "recruitee": "rc",
    "teamtailor": "tt", "personio": "ps", "smartrecruiters": "sr",
    "workable": "wk", "workday": "wd", "bamboohr": "bh", "jsonld": "ld",
}


class FetchError(Exception):
    """A feed could not be read: network, server, or a status that means no."""


# What a board can raise once HTTP has succeeded: a field the ATS documents but
# this board omits, a type it did not promise, a page that is not the markup
# expected. Caught per board, and logged with the board's name, so one odd feed
# costs that board and not the whole run (and the LinkedIn results with it).
FEED_ERRORS = (FetchError, ValueError, KeyError, TypeError, AttributeError, etree.LxmlError)


class Client:
    """httpx with bounded, backed-off retries on transient failures only.

    404 and 410 come back as None rather than raising, because on these feeds
    they mean something specific: the board or the posting does not exist (any
    more). Callers decide whether that is an error (a board you listed) or news
    (a posting that closed).
    """

    def __init__(self, cfg):
        self.retries = cfg["retries"]
        self.http = httpx.Client(
            timeout=cfg["timeout"], follow_redirects=True,
            headers={"User-Agent": scout.UA,
                     "Accept-Language": "en-GB,en;q=0.9,pt;q=0.8"})

    def request(self, method, url, **kw):
        wait = 1.0
        problem = ""
        for attempt in range(1, self.retries + 1):
            try:
                r = self.http.request(method, url, **kw)
            except httpx.HTTPError as e:
                problem = "%s: %s" % (type(e).__name__, e)
            else:
                if r.status_code < 400:
                    return r
                if r.status_code in (404, 410):
                    return None
                if r.status_code != 429 and r.status_code < 500:
                    raise FetchError("%s %s -> HTTP %d: %s" % (
                        method, url, r.status_code, r.text[:200].strip()))
                problem = "HTTP %d" % r.status_code
            if attempt < self.retries:
                print("    ! %s on %s, retry %d in %.0fs" % (problem, url, attempt, wait),
                      file=sys.stderr)
                time.sleep(wait)
                wait *= 2
        raise FetchError("%s %s failed after %d attempts: %s"
                         % (method, url, self.retries, problem))

    def json(self, url, headers):
        r = self.request("GET", url, headers=headers)
        if r is None:
            return None
        try:
            return r.json()
        except ValueError:
            raise FetchError("GET %s returned %s, not JSON: %s" % (
                url, r.headers.get("content-type", "?"), r.text[:200].strip()))


JSON = {"Accept": "application/json"}


# --------------------------------------------------------------------- helpers

def squash(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def pretty(slug):
    """A display name from a board slug when the feed gives none: thought-machine
    -> Thought Machine. Wrong for 'swordhealth', but recognisable."""
    head = re.sub(r"^www\.", "", slug.split("|")[0]).split(".")[0]
    return " ".join(w.capitalize() for w in re.split(r"[-_\s]+", unquote(head)) if w)


def job_id(ats, slug, native):
    """Stable across sources: the dataset and companies.yaml produce the same id
    for the same posting, so a board in both does not list it twice."""
    raw = "%s-%s-%s" % (SHORT[ats], slug, native)
    clean = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    if len(clean) <= 80:
        return clean
    return clean[:60].strip("-") + "-" + hashlib.sha1(raw.encode()).hexdigest()[:12]


def day(value):
    """Any of the feeds' date formats -> YYYY-MM-DD, or '' when unreadable.

    ISO 8601 (most), epoch milliseconds (Lever), '2025-08-27 12:55:38 UTC'
    (Recruitee) and RFC 822 (RSS).
    """
    if value in (None, ""):
        return ""
    text = str(value).strip()
    if text.isdigit():
        return datetime.fromtimestamp(int(text) / 1000, timezone.utc).date().isoformat()
    try:
        return datetime.fromisoformat(
            text.replace("Z", "+00:00").replace(" UTC", "+00:00")).date().isoformat()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError):
        return ""


BLOCKS = ("p", "li", "br", "div", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "ul", "ol")


def from_html(markup):
    """(plain text, whitelisted HTML) from a feed's description markup."""
    if not (markup or "").strip():
        return "", ""
    el = html.fromstring("<div>%s</div>" % markup)
    # text_content() runs block elements together ("...our team.Requirements"),
    # which reads badly and breaks the word-boundary skill matching.
    for e in el.iter(*BLOCKS):
        e.tail = " " + (e.tail or "")
    plain = scout.text_of(el)
    return plain, scout.clean_html(el)


def posting(ats, slug, native, company, title, location, url, posted, markup,
            mode, employment_type):
    """One job in the shape store.py keeps, from whatever a feed called things."""
    plain, cleaned = from_html(markup)
    return {
        "id": job_id(ats, slug, native),
        "native": str(native),
        "source": ats,
        "board": "%s:%s" % (ats, slug),
        "title": squash(title),
        "company": squash(company) or pretty(slug),
        "location": squash(location),
        "url": url,
        "posted": day(posted),
        "description": plain,
        "description_html": cleaned,
        "ats_mode": mode,
        "employment_type": squash(employment_type),
    }


def described(job, markup, extra):
    """The same job with the description a second request fetched."""
    plain, cleaned = from_html(markup)
    return dict(job, description=plain, description_html=cleaned, **extra)


def places(*parts):
    """Join location fragments once each: 'Lisbon', 'Portugal', 'Lisbon' -> 'Lisbon, Portugal'."""
    out = []
    for p in parts:
        p = squash(p)
        if p and scout.fold(p) not in scout.fold(", ".join(out)):
            out.append(p)
    return ", ".join(out)


# -------------------------------------------------------------------- relevance
# Thousands of boards list every role the company has, in every country. These
# decide what is worth storing at all; scout.hard_reject and the scorer then
# judge what is left exactly as they judge LinkedIn postings.

REMOTE = re.compile(r"\b(remote|remotely|anywhere|worldwide|distributed|work from home|"
                    r"home[- ]based|wfh|remoto|teletrabalho)\b")
FILLER = {"fully", "full", "time", "only", "first", "friendly", "position", "role",
          "option", "flexible", "or", "and", "work", "from", "home", "office", "the",
          "in", "job", "team", "opportunity", "based"}
# "N Locations" is Workday's way of saying nothing; the detail call says where.
MULTI = re.compile(r"^\s*\d+\s+locations?\s*$")
# Porto Alegre is in Brazil. So are Porto Velho and Porto Seguro.
NOT_PORTO = re.compile(r"porto (alegre|velho|seguro)")
# A remote posting with no place named is usually US-only in practice. It is
# kept only when the description names Europe and does not restrict it to the
# US. "Worldwide" and "from anywhere" do not count: in a description they are
# nearly always about the customers ("used by teams worldwide") or qualified
# away ("from anywhere in the contiguous US").
OPEN_TO_EUROPE = re.compile(r"\b(europe|european|eu|emea|eea|cet|cest|portugal)\b")
US = r"(us|u\.s\.|united states)"
US_ONLY = re.compile(r"\b(contiguous %s|%s[- ]only|(reside|located|based|live) in the %s|"
                     r"authori[sz]ed to work in the %s|%s[- ]based|within the %s)"
                     % (US, US, US, US, US, US))


def home_terms(cfg):
    """Countries and cities you can commute to: the commutable countries plus
    every real place in the commute table."""
    table = [k for k in cfg["scoring"]["commute"] if k not in ("Remote", "unknown_city", "abroad")]
    return [scout.fold(t) for t in (cfg["reject"].get("commutable_countries") or []) + table]


def place(location, homes):
    """Where a posting sits, from its location text alone.

    'home'      a commutable country or a city in the commute table
    'remote-eu' remote, or a region, that names Europe/EMEA or the whole world
    'remote'    remote with no place named at all
    'multi'     unknown until a detail call says ("3 Locations", or blank)
    None        somewhere else, so not reachable and not remote from here
    """
    loc = scout.fold(location)
    if not loc.strip() or MULTI.match(loc):
        return "multi"
    if any(scout.term_re(t).search(NOT_PORTO.sub(" ", loc)) for t in homes):
        return "home"
    if scout.open_region(location):
        return "remote-eu"
    if REMOTE.search(loc):
        rest = set(re.sub(r"[^a-z]+", " ", REMOTE.sub(" ", loc)).split()) - FILLER
        if not rest:
            return "remote"
    return None


@lru_cache(maxsize=8)
def any_term(terms):
    """One regex matching any of these terms whole-word. Compiled once: the
    dataset runs every title through it, 1.4M times a run."""
    if not terms:
        return re.compile(r"(?!)")      # matches nothing
    return re.compile("|".join(scout.term_re(t).pattern for t in terms))


def title_ok(title, cfg):
    t = scout.fold(title)
    return (bool(any_term(tuple(cfg["careers"]["title_include"])).search(t))
            and not any_term(tuple(cfg["reject"]["title_terms"])).search(t))


def worth_detail(job, cfg, homes):
    """Cheap check before spending a request on a description."""
    return title_ok(job["title"], cfg) and place(job["location"], homes) is not None


def worth_keeping(job, cfg, homes):
    """The full check, once the description is in hand."""
    if not title_ok(job["title"], cfg):
        return False
    age = scout.age_days(job.get("posted", ""))
    if age is not None and age > cfg["careers"]["max_age_days"]:
        return False
    where = place(job["location"], homes)
    if where in ("home", "remote-eu"):
        return True
    if where == "remote":
        desc = scout.fold(job.get("description", ""))
        return bool(OPEN_TO_EUROPE.search(desc)) and not US_ONLY.search(desc)
    return False


# --------------------------------------------------------------------- the ATSs
# Each board reader takes (client, slug, want) and returns (listed, jobs):
# `listed` is every posting id on the board, which is how a posting that has
# closed gets noticed; `jobs` are the postings `want` accepted, with
# descriptions. Readers whose list call has no descriptions only spend the
# detail request on postings `want` accepted.

def greenhouse_posting(slug, j):
    location = (j.get("location") or {}).get("name", "")
    # The office often says what "Remote" means: "Remote" + office "Europe".
    offices = [o.get("location") or o.get("name") for o in j.get("offices") or []]
    return posting("greenhouse", slug, j["id"], j.get("company_name", ""), j.get("title", ""),
                   places(location, *offices), j.get("absolute_url", ""),
                   j.get("first_published") or j.get("updated_at"),
                   # The API double-escapes: content is "&lt;p&gt;...".
                   htmllib.unescape(j.get("content") or ""), "", "")


def greenhouse(client, slug, want):
    data = client.json("https://boards-api.greenhouse.io/v1/boards/%s/jobs?content=true" % slug,
                       JSON)
    if data is None:
        raise FetchError("no Greenhouse board called %r" % slug)
    jobs = [greenhouse_posting(slug, j) for j in data.get("jobs", [])]
    return {j["native"] for j in jobs}, [j for j in jobs if want(j)]


def greenhouse_job(client, slug, native):
    j = client.json("https://boards-api.greenhouse.io/v1/boards/%s/jobs/%s" % (slug, native),
                    JSON)
    return greenhouse_posting(slug, j) if j else None


LEVER_APIS = ("https://api.lever.co", "https://api.eu.lever.co")
LEVER_MODES = {"remote": "remote", "hybrid": "hybrid", "on-site": "onsite"}


def lever_posting(slug, j):
    cats = j.get("categories") or {}
    lists = "".join("<h3>%s</h3><ul>%s</ul>" % (htmllib.escape(x.get("text", "")),
                                                x.get("content", ""))
                    for x in j.get("lists") or [])
    return posting("lever", slug, j["id"], "", j.get("text", ""),
                   places(*(cats.get("allLocations") or [cats.get("location", "")])),
                   j.get("hostedUrl") or "https://jobs.lever.co/%s/%s" % (slug, j["id"]),
                   j.get("createdAt"),
                   (j.get("description") or "") + lists + (j.get("additional") or ""),
                   LEVER_MODES.get(j.get("workplaceType") or "", ""), cats.get("commitment", ""))


def lever_get(client, path):
    """Lever hosts EU customers on a separate API, and each 404s the other's."""
    for api in LEVER_APIS:
        data = client.json(api + path, JSON)
        if data is not None:
            return data
    return None


def lever(client, slug, want):
    data = lever_get(client, "/v0/postings/%s?mode=json" % slug)
    if data is None:
        raise FetchError("no Lever board called %r" % slug)
    jobs = [lever_posting(slug, j) for j in data]
    return {j["native"] for j in jobs}, [j for j in jobs if want(j)]


def lever_job(client, slug, native):
    j = lever_get(client, "/v0/postings/%s/%s" % (slug, native))
    return lever_posting(slug, j) if j else None


ASHBY_MODES = {"Remote": "remote", "Hybrid": "hybrid", "OnSite": "onsite"}


def ashby(client, slug, want):
    data = client.json("https://api.ashbyhq.com/posting-api/job-board/%s?includeCompensation=true"
                       % quote(unquote(slug)), JSON)
    if data is None:
        raise FetchError("no Ashby board called %r" % slug)
    listed, out = set(), []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        listed.add(j["id"])
        seconds = [s.get("location", "") if isinstance(s, dict) else str(s)
                   for s in j.get("secondaryLocations") or []]
        country = (((j.get("address") or {}).get("postalAddress") or {})
                   .get("addressCountry", ""))
        mode = ASHBY_MODES.get(j.get("workplaceType") or "",
                               "remote" if j.get("isRemote") else "")
        job = posting("ashby", slug, j["id"], "", j.get("title", ""),
                      places(j.get("location", ""), *seconds, country), j.get("jobUrl", ""),
                      j.get("publishedAt"), j.get("descriptionHtml", ""), mode,
                      j.get("employmentType", ""))
        if want(job):
            out.append(job)
    return listed, out


def recruitee(client, slug, want):
    data = client.json("https://%s.recruitee.com/api/offers/" % slug, JSON)
    if data is None:
        raise FetchError("no Recruitee board called %r" % slug)
    listed, out = set(), []
    for o in data.get("offers", []):
        listed.add(str(o["id"]))
        mode = ("hybrid" if o.get("hybrid") else "remote" if o.get("remote")
                else "onsite" if o.get("on_site") else "")
        job = posting("recruitee", slug, o["id"], o.get("company_name", ""), o.get("title", ""),
                      o.get("location", ""), o.get("careers_url", ""), o.get("published_at"),
                      (o.get("description") or "") + (o.get("requirements") or ""), mode,
                      o.get("employment_type_code", ""))
        if want(job):
            out.append(job)
    return listed, out


TT = "{https://teamtailor.com/locations}"
TT_MODES = {"fully": "remote", "hybrid": "hybrid", "none": "onsite"}


def teamtailor(client, slug, want):
    """Teamtailor's public feed is RSS. `slug` is the subdomain, or the whole
    host for a career site on the company's own domain."""
    base = "https://" + (slug if "." in slug else slug + ".teamtailor.com")
    listed, out, offset = set(), [], 0
    while True:
        r = client.request("GET", "%s/jobs.rss?per_page=100&offset=%d" % (base, offset))
        if r is None:
            raise FetchError("no Teamtailor feed at %s" % base)
        try:
            root = etree.fromstring(r.content)
        except etree.XMLSyntaxError as e:
            raise FetchError("%s/jobs.rss is not RSS: %s" % (base, e))
        company = root.findtext("./channel/title") or ""
        items = root.findall("./channel/item")
        fresh = 0
        for it in items:
            native = it.findtext("guid") or it.findtext("link")
            if native in listed:
                continue
            fresh += 1
            listed.add(native)
            where = [places(loc.findtext(TT + "city"), loc.findtext(TT + "country"))
                     or loc.findtext(TT + "name") for loc in it.iter(TT + "location")]
            job = posting("teamtailor", slug, native, company, it.findtext("title"),
                          places(*where), it.findtext("link"), it.findtext("pubDate"),
                          it.findtext("description") or "",
                          TT_MODES.get(it.findtext("remoteStatus") or "", ""), "")
            if want(job):
                out.append(job)
        # Stop on a short page, or when the feed ignores offset and repeats itself.
        if len(items) < 100 or not fresh:
            return listed, out
        offset += 100


def personio(client, slug, want):
    r = client.request("GET", "https://%s.jobs.personio.de/xml?language=en" % slug)
    # An unknown subdomain redirects to personio.com's marketing site.
    if r is None or "jobs.personio" not in r.url.host:
        raise FetchError("no Personio board called %r" % slug)
    try:
        root = etree.fromstring(r.content)
    except etree.XMLSyntaxError as e:
        raise FetchError("Personio %r is not XML: %s" % (slug, e))
    listed, out = set(), []
    for p in root.iter("position"):
        native = p.findtext("id")
        listed.add(native)
        offices = [p.findtext("office")] + [o.text for o in p.findall("./additionalOffices/office")]
        markup = "".join("<h3>%s</h3>%s" % (htmllib.escape(d.findtext("name") or ""),
                                            d.findtext("value") or "")
                         for d in p.findall("./jobDescriptions/jobDescription"))
        job = posting("personio", slug, native, p.findtext("subcompany") or "",
                      p.findtext("name"), places(*offices),
                      "https://%s.jobs.personio.de/job/%s" % (slug, native),
                      p.findtext("createdAt"), markup, "",
                      places(p.findtext("employmentType"), p.findtext("schedule")))
        if want(job):
            out.append(job)
    return listed, out


def smartrecruiters(client, slug, want):
    """The list call has no descriptions; each kept posting costs one more."""
    listed, out, offset = set(), [], 0
    while True:
        data = client.json("https://api.smartrecruiters.com/v1/companies/%s/postings"
                           "?limit=100&offset=%d" % (slug, offset), JSON)
        if data is None:
            raise FetchError("no SmartRecruiters company called %r" % slug)
        content = data.get("content") or []
        for p in content:
            listed.add(p["id"])
            loc = p.get("location") or {}
            mode = ("remote" if loc.get("remote") else "hybrid" if loc.get("hybrid") else "")
            job = posting("smartrecruiters", slug, p["id"],
                          (p.get("company") or {}).get("name", ""), p.get("name", ""),
                          loc.get("fullLocation") or places(loc.get("city"), loc.get("region"),
                                                            loc.get("country")),
                          "https://jobs.smartrecruiters.com/%s/%s" % (slug, p["id"]),
                          p.get("releasedDate"), "", mode,
                          (p.get("typeOfEmployment") or {}).get("label", ""))
            if not want(job):
                continue
            detail = client.json(p["ref"], JSON) if p.get("ref") else None
            sections = ((detail or {}).get("jobAd") or {}).get("sections") or {}
            markup = "".join("<h3>%s</h3>%s" % (htmllib.escape(s.get("title") or ""),
                                                s.get("text") or "")
                             for s in sections.values() if isinstance(s, dict))
            out.append(described(job, markup, {}))
        offset += 100
        if not content or offset >= data.get("totalFound", 0):
            return listed, out


def workable(client, slug, want):
    data = client.json("https://apply.workable.com/api/v1/widget/accounts/%s?details=true"
                       % slug, JSON)
    if data is None:
        raise FetchError("no Workable account called %r" % slug)
    listed, out = set(), []
    for j in data.get("jobs", []):
        native = j.get("shortcode") or str(j.get("id"))
        listed.add(native)
        where = [places(l.get("city"), l.get("region"), l.get("country"))
                 for l in j.get("locations") or []]
        job = posting("workable", slug, native, data.get("name", ""), j.get("title", ""),
                      places(j.get("city"), j.get("state"), j.get("country"), *where),
                      j.get("url") or j.get("shortlink")
                      or "https://apply.workable.com/%s/j/%s/" % (slug, native),
                      j.get("published_on") or j.get("created_at"), j.get("description", ""),
                      "remote" if j.get("telecommuting") else "", j.get("employment_type", ""))
        if want(job):
            out.append(job)
    return listed, out


def workday_parts(slug):
    """'nvidia|wd5|NVIDIAExternalCareerSite' -> (host, tenant, site). The same
    format the dataset uses, so its boards and yours share ids."""
    tenant, wd, site = slug.split("|")
    return "https://%s.%s.myworkdayjobs.com" % (tenant, wd), tenant, site


def workday_native(path):
    """Workday's posting paths end in the requisition id: ..._JR2010147."""
    tail = path.rstrip("/").rsplit("_", 1)
    return tail[1] if len(tail) == 2 else hashlib.sha1(path.encode()).hexdigest()[:12]


WORKDAY_MODES = {"fully remote": "remote", "remote": "remote", "hybrid": "hybrid",
                 "on-site": "onsite", "onsite": "onsite", "on site": "onsite"}


def workday_job(client, slug, path):
    """One posting's detail. `path` is its externalPath, '/job/City/Title_JR1'."""
    host, tenant, site = workday_parts(slug)
    data = client.json("%s/wday/cxs/%s/%s%s" % (host, tenant, site, path), JSON)
    if data is None:
        return None
    info = data.get("jobPostingInfo") or {}
    extra = info.get("additionalLocations") or []
    country = (info.get("country") or {}).get("descriptor", "")
    return posting("workday", slug, workday_native(path),
                   (data.get("hiringOrganization") or {}).get("name") or pretty(tenant),
                   info.get("title", ""), places(info.get("location", ""), *extra, country),
                   info.get("externalUrl") or "%s/%s%s" % (host, site, path),
                   info.get("startDate"), info.get("jobDescription", ""),
                   WORKDAY_MODES.get(scout.fold(info.get("remoteType") or ""), ""),
                   info.get("timeType", ""))


# Above this many postings a Workday board is read for your countries only.
WORKDAY_BIG = 200


def workday_page(client, slug, facets, offset):
    host, tenant, site = workday_parts(slug)
    r = client.request("POST", "%s/wday/cxs/%s/%s/jobs" % (host, tenant, site),
                       json={"appliedFacets": facets, "limit": 20, "offset": offset,
                             "searchText": ""}, headers=JSON)
    if r is None:
        raise FetchError("no Workday site %r" % slug)
    return r.json()


def find_facet(facets, name):
    """A facet's values by parameter name, searched through the nesting: some
    tenants put the location facets under 'locationMainGroup'."""
    for f in facets:
        values = f.get("values") or []
        if f.get("facetParameter") == name:
            return values
        found = find_facet([v for v in values if "values" in v], name)
        if found is not None:
            return found
    return None


def country_facet(facets, countries):
    """{facetParameter: [ids]} selecting your countries from a Workday facet
    tree, or {} when nothing matches. Prefers the country facet; tenants without
    one (a large card network) only have 'locations', whose values read 'Lisbon, Portugal'."""
    wanted = [scout.term_re(c) for c in countries]
    for name in ("locationCountry", "locations"):
        values = find_facet(facets, name) or []
        ids = [v["id"] for v in values
               if any(w.search(scout.fold(v.get("descriptor", ""))) for w in wanted)]
        if ids:
            return {name: ids}
    return {}


def workday(client, slug, want, countries):
    """(listed, jobs, partial). Workday's list call is a POST, 20 at a time,
    and stops at 2,000 results; each kept posting costs a detail request.

    A big board (a global consultancy: 2,000+ worldwide) is read through its country
    facet instead, which is ~100 postings and actually reaches the end. That
    listing is `partial`: it says nothing about postings elsewhere.
    """
    first = workday_page(client, slug, {}, 0)
    total = first.get("total", 0)
    facets = (country_facet(first.get("facets") or [], countries)
              if total > WORKDAY_BIG else {})
    if facets:
        first = workday_page(client, slug, facets, 0)
        total = first.get("total", 0)
    host, tenant, site = workday_parts(slug)
    listed, out, offset, data = set(), [], 0, first
    while True:
        posts = data.get("jobPostings") or []
        for p in posts:
            path = p.get("externalPath", "")
            listed.add(workday_native(path))
            stub = posting("workday", slug, workday_native(path), pretty(tenant),
                           p.get("title", ""), p.get("locationsText", ""),
                           "%s/%s%s" % (host, site, path), "", "", "", "")
            if want(stub):
                job = workday_job(client, slug, path)
                if job:
                    out.append(job)
        offset += 20
        # Only the first page carries the real total; later pages say 0.
        if not posts or offset >= min(total, 2000):
            if total > 2000:
                print("    ! %s lists %d postings; Workday only pages through the first 2000"
                      % (slug, total), file=sys.stderr)
            # Past 2,000 the listing is incomplete too, so it cannot close anything.
            return listed, out, bool(facets) or total > 2000
        data = workday_page(client, slug, facets, offset)


def bamboohr_job(client, slug, native):
    data = client.json("https://%s.bamboohr.com/careers/%s/detail" % (slug, native), JSON)
    o = ((data or {}).get("result") or {}).get("jobOpening")
    if not o:
        return None
    loc = o.get("location") or {}
    country = (o.get("atsLocation") or {}).get("country") or loc.get("addressCountry")
    remote = o.get("isRemote") or scout.fold(loc.get("state") or "") == "remote"
    return posting("bamboohr", slug, native, pretty(slug), o.get("jobOpeningName", ""),
                   places(loc.get("city"), loc.get("state"), country),
                   o.get("jobOpeningShareUrl") or "https://%s.bamboohr.com/careers/%s"
                   % (slug, native), o.get("datePosted"), o.get("description", ""),
                   "remote" if remote else "", o.get("employmentStatusLabel", ""))


def bamboohr(client, slug, want):
    r = client.request("GET", "https://%s.bamboohr.com/careers/list" % slug, headers=JSON)
    # An unknown subdomain redirects to bamboohr.com.
    if r is None or not r.url.host.startswith(slug + "."):
        raise FetchError("no BambooHR board called %r" % slug)
    listed, out = set(), []
    for o in r.json().get("result", []):
        native = str(o["id"])
        listed.add(native)
        loc = o.get("location") or {}
        stub = posting("bamboohr", slug, native, pretty(slug), o.get("jobOpeningName", ""),
                       places(loc.get("city"), loc.get("state")), "", "", "",
                       "remote" if o.get("isRemote") else "", "")
        if want(stub):
            job = bamboohr_job(client, slug, native)
            if job:
                out.append(job)
    return listed, out


# Career pages that run on no ATS above. Sites publish schema.org JobPosting
# markup because Google for Jobs requires it, so it is the one structure a
# hand-built careers page is likely to share with every other.
JOB_LINK = re.compile(r"/(jobs?|careers?|vagas?|positions?|openings?|offers?|vacanc(y|ies)|"
                      r"oportunidades|empregos?|roles?)/[^/?#]+", re.I)
MAX_JOB_PAGES = 40


def jobpostings(text):
    """Every schema.org JobPosting object in a page's JSON-LD blocks."""
    found = []

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            kind = node.get("@type")
            if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
                found.append(node)
            for key in ("@graph", "itemListElement", "item"):
                if key in node:
                    walk(node[key])

    try:
        doc = html.fromstring(text)
    except (etree.ParserError, ValueError):
        return found
    for script in doc.xpath("//script[@type='application/ld+json']"):
        try:
            walk(json.loads(script.text_content() or "null"))
        except ValueError:
            continue        # one malformed block should not hide the others
    return found


def ld_text(value):
    if isinstance(value, dict):
        return value.get("name") or value.get("@value") or ""
    if isinstance(value, list):
        return ", ".join(ld_text(v) for v in value)
    return str(value or "")


def ld_posting(slug, page_url, p):
    where = []
    for loc in p.get("jobLocation") if isinstance(p.get("jobLocation"), list) \
            else [p.get("jobLocation") or {}]:
        # Hand-written markup: a location is a Place, or sometimes just "Lisbon".
        addr = loc if isinstance(loc, str) else (loc or {}).get("address") or {}
        if isinstance(addr, str):
            where.append(addr)
        else:
            where.append(places(addr.get("addressLocality"), addr.get("addressRegion"),
                                ld_text(addr.get("addressCountry"))))
    remote = "TELECOMMUTE" in str(p.get("jobLocationType", "")).upper()
    # Who may apply from where, for remote roles: "Portugal", "European Union".
    allowed = ld_text(p.get("applicantLocationRequirements"))
    url = p.get("url")
    # Third-party markup: anything but a plain web link (a list, javascript:)
    # falls back to the page it was found on.
    if not (isinstance(url, str) and url.startswith(("http://", "https://"))):
        url = page_url
    return posting("jsonld", slug, hashlib.sha1(url.encode()).hexdigest()[:12],
                   ld_text(p.get("hiringOrganization")), ld_text(p.get("title")),
                   places("Remote" if remote else "", allowed, *where), url,
                   p.get("datePosted"), htmllib.unescape(str(p.get("description") or "")),
                   "remote" if remote else "", ld_text(p.get("employmentType")))


def jsonld(client, slug, want):
    """`slug` is the careers page URL. Reads JobPosting markup on the page
    itself, then on up to 40 job-looking links from it on the same site."""
    r = client.request("GET", slug)
    if r is None:
        raise FetchError("careers page %s is gone" % slug)
    pages = [(str(r.url), r.text)]
    host = r.url.host
    links = []
    for href in html.fromstring(r.text).xpath("//a/@href"):
        url = urljoin(str(r.url), href).split("#")[0]
        if (urlparse(url).hostname == host and JOB_LINK.search(urlparse(url).path)
                and url.rstrip("/") != str(r.url).rstrip("/") and url not in links):
            links.append(url)
    for url in links[:MAX_JOB_PAGES]:
        try:
            page = client.request("GET", url)
        except FetchError as e:
            print("    ! %s" % e, file=sys.stderr)
            continue
        if page is not None:
            pages.append((url, page.text))
    listed, out = set(), []
    for url, text in pages:
        for p in jobpostings(text):
            job = ld_posting(slug, url, p)
            if job["native"] in listed:
                continue
            listed.add(job["native"])
            if want(job):
                out.append(job)
    return listed, out


BOARDS = {
    "greenhouse": greenhouse, "lever": lever, "ashby": ashby, "recruitee": recruitee,
    "teamtailor": teamtailor, "personio": personio, "smartrecruiters": smartrecruiters,
    "workable": workable, "bamboohr": bamboohr, "jsonld": jsonld,
    # The whole board: verify() and anything else that is not filtering by place.
    "workday": lambda client, slug, want: workday(client, slug, want, [])[:2],
}


# --------------------------------------------------------------------- detection

PATTERNS = [
    ("workday", re.compile(r"([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/wday/cxs/[\w-]+/([\w-]+)")),
    ("workday", re.compile(r"([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)")),
    ("greenhouse", re.compile(r"boards-api(?:\.eu)?\.greenhouse\.io/v1/boards/([\w-]+)")),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/"
                              r"(?:embed/job_board(?:/js)?\?for=)?([\w-]+)")),
    ("lever", re.compile(r"jobs(?:\.eu)?\.lever\.co/([\w.-]+)")),
    ("ashby", re.compile(r"api\.ashbyhq\.com/posting-api/job-board/([\w.%-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)")),
    ("recruitee", re.compile(r"([\w-]+)\.recruitee\.com")),
    ("teamtailor", re.compile(r"([\w-]+)\.teamtailor\.com")),
    ("personio", re.compile(r"([\w-]+)\.jobs\.personio\.(?:de|com)")),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)")),
    ("workable", re.compile(r"apply\.workable\.com/(?:api/v\d/(?:widget/)?accounts/)?([\w-]+)")),
    ("bamboohr", re.compile(r"([\w-]+)\.bamboohr\.com")),
]
# Path segments and subdomains that sit where a slug would but never are one.
NOT_SLUGS = {"embed", "api", "www", "app", "jobs", "careers", "static", "assets", "cdn", "j",
             "widget", "v1", "en", "wday", "cxs", "s", "images", "img", "js", "css", "apply",
             "scripts", "media", "help", "support", "blog", "login", "signup", "career"}


def slugs_in(text):
    """Every (ats, slug) the text mentions, most-mentioned first."""
    seen = Counter()
    for ats, pattern in PATTERNS:
        for m in pattern.finditer(text):
            if ats == "workday":
                slug = "%s|%s|%s" % m.groups()
                if m.group(3).lower() in NOT_SLUGS:
                    continue
            else:
                slug = m.group(1).rstrip(".")
                if slug.lower() in NOT_SLUGS:
                    continue
                slug = slug.lower() if ats not in ("ashby", "smartrecruiters", "lever") else slug
            seen[(ats, slug)] += 1
    return [k for k, _ in seen.most_common()]


def verify(client, ats, slug):
    """How many postings the board lists, or None if it is not a working board."""
    try:
        if ats == "workday":
            # Paging a Workday board is up to 100 requests; the first page says.
            host, tenant, site = workday_parts(slug)
            r = client.request("POST", "%s/wday/cxs/%s/%s/jobs" % (host, tenant, site),
                               json={"appliedFacets": {}, "limit": 1, "offset": 0,
                                     "searchText": ""}, headers=JSON)
            return None if r is None else r.json().get("total", 0)
        listed, _ = BOARDS[ats](client, slug, lambda j: False)
    except FEED_ERRORS:
        return None
    return len(listed)


def detect(client, url):
    """Which board a careers URL runs on: (ats, slug, open postings) or None.

    Tries, in order: the URL itself; wherever it redirects; ATS links and
    embeds in the page; a Teamtailor site on the company's own domain; and
    finally JobPosting markup, read as a 'jsonld' board.
    """
    for ats, slug in slugs_in(url)[:1]:
        n = verify(client, ats, slug)
        if n is not None:
            return ats, slug, n
    try:
        r = client.request("GET", url)
    except FetchError as e:
        print("    ! %s" % e, file=sys.stderr)
        return None
    if r is None:
        return None
    for ats, slug in slugs_in(str(r.url))[:1] + slugs_in(r.text)[:3]:
        n = verify(client, ats, slug)
        if n is not None:
            return ats, slug, n
    if "teamtailor" in r.text:
        n = verify(client, "teamtailor", r.url.host)
        if n is not None:
            return "teamtailor", r.url.host, n
    n = verify(client, "jsonld", str(r.url))
    if n:
        return "jsonld", str(r.url), n
    return None


# ------------------------------------------------------------------- companies

HEADER = """\
# Company career boards Vaga reads directly, on every "Fetch new".
#
#   ats   which applicant tracking system the board runs on
#   slug  the board's name on that ATS: the bit of the careers URL that names
#         the company. Workday is tenant|wdN|site. jsonld is a careers page URL.
#   from  how it got here: manual, portugal-list or brave
#
# Add one from Preferences -> Career sites by pasting a careers URL, or
#   python app/careers.py add https://jobs.lever.co/example
"""


def load_companies():
    if not COMPANIES.exists():
        return []
    data = yaml.safe_load(COMPANIES.read_text(encoding="utf-8")) or {}
    return data.get("companies") or []


def save_companies(companies):
    body = yaml.safe_dump({"companies": companies}, allow_unicode=True, sort_keys=False)
    COMPANIES.write_text(HEADER + "\n" + body, encoding="utf-8")


def with_company(companies, name, ats, slug, origin):
    """The list with this board added, or unchanged if it is already there."""
    if any(c["ats"] == ats and c["slug"] == slug for c in companies):
        return companies
    return companies + [{"name": name, "ats": ats, "slug": slug, "from": origin}]


# ---------------------------------------------------------------------- dataset

def dump_url(job):
    """The URL the dump lists a dataset posting under, lowercased for matching."""
    return (job.get("dataset_url") or job.get("url") or "").lower()


def dataset_stub(rec):
    """A dataset record as a job without a description, or None when it is on
    an ATS this module cannot read live (iCIMS, Paylocity)."""
    url = rec.get("url") or ""
    ats = (rec.get("ats") or "").lower()
    if ats == "greenhouse":
        m = re.search(r"/jobs/(\d+)", url) or re.search(r"gh_jid=(\d+)", url)
        slug, native = rec.get("company") or "", m and m.group(1)
    elif ats == "lever":
        m = re.search(r"jobs(?:\.eu)?\.lever\.co/([^/]+)/([0-9a-f-]{36})", url)
        slug, native = (m.group(1), m.group(2)) if m else ("", None)
    elif ats == "ashby":
        m = re.search(r"jobs\.ashbyhq\.com/([^/]+)/([0-9a-f-]{36})", url)
        slug, native = (m.group(1), m.group(2)) if m else ("", None)
    elif ats == "workday":
        m = re.match(r"https://([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?"
                     r"([\w-]+)(/job/.+)$", url)
        slug, native = ("%s|%s|%s" % m.group(1, 2, 3), m.group(4)) if m else ("", None)
    elif ats == "bamboohr":
        m = re.search(r"([\w-]+)\.bamboohr\.com/careers/(\d+)", url)
        slug, native = (m.group(1), m.group(2)) if m else ("", None)
    else:
        return None
    if not slug or not native:
        return None
    # Workday's "native" here is the posting path the detail call needs; the id
    # uses the requisition number at its end, as the board reader does.
    job = posting(ats, slug, workday_native(native) if ats == "workday" else native,
                  pretty(slug), rec.get("title", ""), rec.get("location", ""), url,
                  rec.get("first_seen"), "", "", "")
    job["path"] = native if ats == "workday" else ""
    return job


def dataset_chunks(client, workers):
    """Paths of today's dump on disk, downloading it only when it has changed."""
    manifest = client.json(DATASET + "/jobs_manifest.json", JSON)
    if not manifest or not manifest.get("chunks"):
        raise FetchError("the dataset manifest is missing or empty: %r" % manifest)
    CACHE.mkdir(parents=True, exist_ok=True)
    stamp = CACHE / "manifest.json"
    have = json.loads(stamp.read_text(encoding="utf-8")) if stamp.exists() else {}
    names = manifest["chunks"]
    paths = [CACHE / n for n in names]
    if have.get("last_updated") == manifest["last_updated"] and all(p.exists() for p in paths):
        return paths, manifest

    print("  downloading the career-site dataset (%s jobs, %d files)"
          % (manifest.get("totalJobs", "?"), len(names)), flush=True)

    def fetch(name):
        r = client.request("GET", "%s/%s?v=%s" % (DATASET, name, quote(manifest["last_updated"])))
        if r is None:
            raise FetchError("dataset file %s is missing" % name)
        tmp = CACHE / (name + ".part")
        tmp.write_bytes(r.content)
        tmp.replace(CACHE / name)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(fetch, names))
    for old in CACHE.glob("jobs_chunk_*.json.gz"):
        if old.name not in names:
            old.unlink()
    stamp.write_text(json.dumps(manifest), encoding="utf-8")
    return paths, manifest


def dataset(client, cfg, homes, watch):
    """(candidates worth a live check, which `watch` URLs are still listed)."""
    paths, manifest = dataset_chunks(client, cfg["careers"]["workers"])
    cands, seen, skipped = [], set(), Counter()
    for path in paths:
        for rec in json.loads(gzip.decompress(path.read_bytes())):
            url = rec.get("url")
            if (url or "").lower() in watch:
                seen.add(url.lower())
            # Agencies reposting other companies' roles (the dump flags them):
            # the same opening, one step removed from the employer.
            if rec.get("is_recruiter"):
                continue
            if not title_ok(rec.get("title", ""), cfg):
                continue
            if place(rec.get("location", ""), homes) in (None, "multi"):
                continue
            job = dataset_stub(rec)
            if job is None:
                skipped[rec.get("ats", "?")] += 1
                continue
            cands.append(job)
    print("  dataset of %s: %d postings in reach%s" % (
        manifest["last_updated"][:10], len(cands),
        "" if not skipped else " (%s skipped: no live feed)" % ", ".join(
            "%d %s" % (n, a) for a, n in skipped.items())), flush=True)
    return cands, seen


def confirm(client, board, stubs):
    """Re-read dataset postings live from their ATS. A posting that has closed
    since the dump comes back None and is dropped."""
    ats, slug = board.split(":", 1)
    if ats == "ashby":
        wanted = {s["native"] for s in stubs}
        return ashby(client, slug, lambda j: j["native"] in wanted)[1]
    live = []
    for s in stubs:
        if ats == "greenhouse":
            job = greenhouse_job(client, slug, s["native"])
        elif ats == "lever":
            job = lever_job(client, slug, s["native"])
        elif ats == "workday":
            job = workday_job(client, slug, s["path"])
        else:
            job = bamboohr_job(client, slug, s["native"])
        if job:
            live.append(job)
    return live


# ---------------------------------------------------------------------- collect

def read_board(client, company, cfg, homes):
    """(ok, listed ids, kept jobs, partial) for one companies.yaml entry.

    `partial` means the listing only covered your countries (a big Workday
    board), so a posting elsewhere missing from it has not necessarily closed.
    """
    ats, slug = company["ats"], str(company["slug"])
    if ats not in BOARDS:
        print("    ! %s: unknown ats %r" % (company.get("name", slug), ats), file=sys.stderr)
        return False, set(), [], False
    want = lambda j: worth_detail(j, cfg, homes)
    try:
        if ats == "workday":
            listed, got, partial = workday(client, slug, want,
                                           cfg["reject"].get("commutable_countries") or [])
        else:
            # A careers page is read through at most 40 of its links, and a
            # failed one is skipped: what it lists is a sample, not the board.
            (listed, got), partial = BOARDS[ats](client, slug, want), ats == "jsonld"
    except FEED_ERRORS as e:
        print("    ! %s: %s: %s" % (company.get("name", slug), type(e).__name__, e),
              file=sys.stderr)
        return False, set(), [], False
    for job in got:
        job["company"] = company.get("name") or job["company"]
        job["via"] = "careers"
    return True, listed, [j for j in got if worth_keeping(j, cfg, homes)], partial


def collect(cfg, jobs):
    """Everything on the career sites worth scoring. Returns (found, gone).

    `found` is {id: job} in store.merge's shape. `gone` is the ids of cached
    career-site postings that are no longer listed: their board was read
    successfully this run and they were not on it, or the dump no longer has
    them. A board that failed to load closes nothing.
    """
    ccfg = cfg["careers"]
    client = Client(ccfg)
    homes = home_terms(cfg)
    found, gone = {}, set()
    lock = threading.Lock()

    companies = load_companies()
    if companies:
        print("  career sites: reading %d boards" % len(companies), flush=True)
        done = 0

        def one(company):
            nonlocal done
            result = read_board(client, company, cfg, homes)
            with lock:
                done += 1
                print("    [%d/%d] %s: %d kept" % (done, len(companies),
                                                   company.get("name") or company["slug"],
                                                   len(result[2])), flush=True)
            return result

        with ThreadPoolExecutor(max_workers=ccfg["workers"]) as pool:
            results = list(pool.map(one, companies))
        for company, (ok, listed, got, partial) in zip(companies, results):
            if not ok:
                continue
            board = "%s:%s" % (company["ats"], company["slug"])
            found.update((j["id"], j) for j in got)
            gone |= {jid for jid, j in jobs.items()
                     if (j.get("board") or "").lower() == board.lower()
                     and j.get("native") not in listed
                     and (not partial or place(j.get("location", ""), homes) == "home")}

    if ccfg["dataset"]:
        # Matched on the dump's own URL, which is not always the URL the live
        # feed gives (Workday's externalUrl keeps the site's case; the dump
        # lowercases it), so compare case-insensitively.
        watch = {dump_url(j) for j in jobs.values() if j.get("via") == "dataset"}
        try:
            cands, seen = dataset(client, cfg, homes, watch)
        except FetchError as e:
            print("  ! dataset unavailable, skipped: %s" % e, file=sys.stderr)
        else:
            gone |= {jid for jid, j in jobs.items()
                     if j.get("via") == "dataset" and dump_url(j) not in seen}
            new = [c for c in cands if c["id"] not in jobs and c["id"] not in found]
            # Newest first, so the cap drops the stalest.
            new.sort(key=lambda j: j.get("posted", ""), reverse=True)
            if len(new) > ccfg["max_new"]:
                print("  %d new in the dataset; checking the newest %d (careers.max_new)"
                      % (len(new), ccfg["max_new"]), flush=True)
                new = new[:ccfg["max_new"]]
            boards = {}
            for c in new:
                boards.setdefault(c["board"], []).append(c)
            print("  confirming %d postings live on %d boards" % (len(new), len(boards)),
                  flush=True)
            done, kept = 0, 0

            def check(item):
                nonlocal done, kept
                board, stubs = item
                try:
                    live = confirm(client, board, stubs)
                except FEED_ERRORS as e:
                    print("    ! %s: %s: %s" % (board, type(e).__name__, e), file=sys.stderr)
                    live = []
                urls = {s["id"]: s["url"] for s in stubs}
                live = [dict(j, via="dataset", dataset_url=urls.get(j["id"], ""))
                        for j in live if worth_keeping(j, cfg, homes)]
                with lock:
                    done += len(stubs)
                    kept += len(live)
                    print("    confirmed %d/%d, %d kept" % (done, len(new), kept), flush=True)
                return live

            with ThreadPoolExecutor(max_workers=ccfg["workers"]) as pool:
                for live in pool.map(check, boards.items()):
                    found.update((j["id"], j) for j in live)

    # Read live this run means open, whatever any other source says.
    return found, gone - set(found)


# ------------------------------------------------------------------------ seeding

ROW = re.compile(r"^\|\s*\[([^\]]+)\]\(([^)]+)\)\s*(?:\[:rocket:\]\(([^)]+)\))?")


def portugal_list(client):
    """(name, careers URL) for every company on marmelo/tech-companies-in-portugal
    that links a careers page. Falls back to the homepage when it has none."""
    r = client.request("GET", PORTUGAL_LIST)
    if r is None:
        raise FetchError("the Portugal company list moved: %s" % PORTUGAL_LIST)
    out = []
    for line in r.text.splitlines():
        m = ROW.match(line)
        if m:
            out.append((m.group(1).strip(), m.group(3) or m.group(2)))
    return out


def seed(cfg):
    """Detect the board behind every company on the Portugal list and add the
    ones that work. Already-listed boards are left alone."""
    client = Client(cfg["careers"])
    rows = portugal_list(client)
    print("  %d companies on the Portugal list" % len(rows), flush=True)
    done, lock = 0, threading.Lock()

    def one(row):
        nonlocal done
        name, url = row
        # LinkedIn company pages are on half the rows; they say nothing here.
        hit = None if "linkedin.com" in url else detect(client, url)
        with lock:
            done += 1
            print("    [%d/%d] %s: %s" % (done, len(rows), name,
                                         "%s %s (%d open)" % hit if hit else "no board found"),
                  flush=True)
        return name, url, hit

    with ThreadPoolExecutor(max_workers=cfg["careers"]["workers"]) as pool:
        results = list(pool.map(one, rows))
    # Read only now: detection takes minutes, and a board added or removed in
    # Preferences meanwhile must not be undone by a stale copy.
    companies = load_companies()
    added, missed = 0, []
    for name, url, hit in results:
        if not hit:
            missed.append(name)
            continue
        before = len(companies)
        companies = with_company(companies, name, hit[0], hit[1], "portugal-list")
        added += len(companies) - before
    save_companies(companies)
    print("added %d boards to companies.yaml; %d companies had no readable board"
          % (added, len(missed)))


# ---------------------------------------------------------------------- discovery

# Hosts that are a board, so a search result on them names one.
BOARD_HOSTS = ["boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io",
               "jobs.lever.co", "jobs.eu.lever.co", "jobs.ashbyhq.com", "teamtailor.com",
               "recruitee.com", "jobs.personio.de", "jobs.smartrecruiters.com",
               "apply.workable.com", "myworkdayjobs.com"]


def discover(cfg):
    """Find boards with Brave Search and add the new ones to companies.yaml.

    Only boards are taken from the results, never postings: each board is then
    read live like any other, so a stale or irrelevant search hit costs nothing
    worse than an empty board. Needs BRAVE_API_KEY (Brave's free monthly credit
    covers roughly 1,000 queries; this uses one per host and term).
    """
    key = os.environ.get("BRAVE_API_KEY")
    if not key:
        sys.exit("discover needs a Brave Search API key in the BRAVE_API_KEY environment "
                 "variable: https://brave.com/search/api/")
    ccfg = cfg["careers"]
    client = Client(ccfg)
    companies = load_companies()
    found = []
    for term in ccfg["discover_terms"]:
        for host in BOARD_HOSTS:
            q = 'site:%s "%s"' % (host, term)
            data = client.json(BRAVE + "?" + "&".join([
                "q=" + quote(q), "count=20",
                # Past month: boards with recent postings, not long-dead pages.
                "freshness=pm"]), {"Accept": "application/json", "X-Subscription-Token": key})
            urls = [r.get("url", "") for r in ((data or {}).get("web") or {}).get("results", [])]
            hits = {s for u in urls for s in slugs_in(u)[:1]}
            print("    %s: %d boards" % (q, len(hits)), flush=True)
            found += sorted(hits)
            time.sleep(1.1)     # the free plan allows one query a second
    new = [(a, s) for a, s in dict.fromkeys(found)
           if not any(c["ats"] == a and str(c["slug"]) == s for c in companies)]
    print("  %d new boards; checking they answer" % len(new), flush=True)
    working = []
    for ats, slug in new:
        n = verify(client, ats, slug)
        if n is not None:
            working.append((ats, slug))
            print("    + %s %s (%d open)" % (ats, slug, n), flush=True)
    # Re-read: a board added or removed in Preferences during the run stays so.
    companies = load_companies()
    for ats, slug in working:
        companies = with_company(companies, pretty(slug), ats, slug, "brave")
    save_companies(companies)
    print("added %d boards to companies.yaml" % len(working))


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Career-site boards for Vaga")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("detect", help="which ATS a careers page runs on")
    p.add_argument("url")
    p = sub.add_parser("add", help="detect a careers page and add it to companies.yaml")
    p.add_argument("url")
    p.add_argument("name", nargs="?", default="")
    sub.add_parser("seed", help="add boards from the Portugal tech-company list")
    sub.add_parser("discover", help="find boards with Brave Search (BRAVE_API_KEY)")
    args = ap.parse_args()

    cfg = yaml.safe_load(store.CONFIG.read_text(encoding="utf-8"))
    if "careers" not in cfg:
        sys.exit("searches.yaml has no `careers:` section; see searches.example.yaml")

    if args.cmd in ("detect", "add"):
        hit = detect(Client(cfg["careers"]), args.url)
        if not hit:
            sys.exit("no readable job board found behind %s" % args.url)
        print("%s %s (%d open)" % hit)
        if args.cmd == "add":
            name = args.name or pretty(hit[1] if hit[0] != "jsonld" else urlparse(hit[1]).hostname)
            save_companies(with_company(load_companies(), name, hit[0], hit[1], "manual"))
            print("added %s to companies.yaml" % name)
    elif args.cmd == "seed":
        seed(cfg)
    else:
        discover(cfg)


if __name__ == "__main__":
    main()
