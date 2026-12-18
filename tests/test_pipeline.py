"""Checks for the async fetch pipeline: what must not change when it overlaps.

    python -m unittest discover -s tests

Network paths run against a real HTTP server on 127.0.0.1, not mocks.
"""

import asyncio
import copy
import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import careers  # noqa: E402
import enrich  # noqa: E402
import net  # noqa: E402
import scout  # noqa: E402
import store  # noqa: E402

TODAY = date.today().isoformat()


def li(jid, company, title):
    return {"id": jid, "title": title, "company": company, "location": "Lisbon, Portugal",
            "url": "https://www.linkedin.com/jobs/view/" + jid, "posted": TODAY,
            "source": "linkedin", "via": "pt"}


def cs(jid, company, title, board="greenhouse:acme"):
    return {"id": jid, "title": title, "company": company, "location": "Lisbon, Portugal",
            "url": "https://example.test/" + jid, "posted": TODAY, "source": "greenhouse",
            "board": board, "native": jid, "description": "x" * 200, "via": "careers"}


def cached(job, **extra):
    return {**job, "first_seen": "2026-01-01", "status": "new", "note": "", **extra}


RULES = {"title_terms": [], "commutable_countries": ["Portugal"]}
COMMUTE = {"Lisbon": 1.0, "unknown_city": 0.5, "abroad": 0.1}


class Server:
    """A local HTTP server answering from `routes`: {path: handler(request) -> (status, headers, body)}."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.do_GET()

            def do_GET(self):
                outer.requests.append((self.path, dict(self.headers)))
                route = outer.routes.get(self.path.split("?")[0])
                status, headers, body = route(self) if route else (404, {}, b"")
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def client():
    """A careers Client on its own pool, for one test."""
    http = net.client(5)
    return http, careers.Client(http, net.Gates(4, 1, {}), 1, 5)


class DedupeParity(unittest.TestCase):
    """Merging career-site boards as they arrive, then LinkedIn at the end, must
    leave jobs.json exactly as the old one-shot dedupe + merge did."""

    def fixture(self):
        before = {
            "100": cached(li("100", "Acme", "Backend Developer")),
            "gh-acme-1": cached(cs("gh-acme-1", "Beta", "Data Engineer"), status="applied"),
            "gh-acme-2": cached(cs("gh-acme-2", "Gamma", "QA Engineer"), closed="2026-05-01"),
            "gh-acme-3": cached(cs("gh-acme-3", "Delta", "Frontend Dev")),
        }
        careers_found = {
            # LinkedIn copy is cached: dropped, the cached one stays.
            "gh-acme-9": cs("gh-acme-9", "ACME", "Backend  developer"),
            "gh-acme-10": cs("gh-acme-10", "Epsilon", "Platform Engineer"),
            # Cached career-site posting read again: kept, reopened if closed.
            "gh-acme-2": cs("gh-acme-2", "Gamma", "QA Engineer"),
            "gh-acme-1": cs("gh-acme-1", "Beta", "Data Engineer"),
        }
        li_found = {
            "200": li("200", "Beta", "Data Engineer"),         # cached career copy: dropped
            "201": li("201", "Epsilon", "Platform Engineer"),  # new career copy wins: dropped
            "202": li("202", "Gamma", "QA Engineer"),          # closed copy blocks nothing: kept
            "203": li("203", "Zeta", "Developer"),             # unique: kept
            "100": li("100", "Acme", "Backend Developer"),     # cached: kept
        }
        gone = {"gh-acme-3"}
        return before, careers_found, li_found, gone

    def test_incremental_matches_one_shot(self):
        before, careers_found, li_found, gone = self.fixture()

        old = copy.deepcopy(before)
        found = scout.dedupe({**li_found, **careers_found}, old)
        old_fresh = store.merge(old, found)
        for jid in found:
            old[jid].pop("closed", None)
        for jid in gone:
            old[jid].setdefault("closed", TODAY)

        new = copy.deepcopy(before)
        snapshot = {jid: dict(j) for jid, j in new.items()}
        early, new_fresh = {}, []
        # Boards arrive in any order, in batches.
        batches = [["gh-acme-1", "gh-acme-10"], ["gh-acme-2"], ["gh-acme-9"]]
        for batch in reversed(batches):
            accepted, fresh = scout.take_careers(
                new, snapshot, [copy.deepcopy(careers_found[j]) for j in batch])
            early.update(accepted)
            new_fresh += fresh
        _, fresh = scout.reconcile(new, snapshot, copy.deepcopy({**li_found, **careers_found}),
                                   early, gone)
        new_fresh += fresh

        self.assertEqual(old, new)
        self.assertEqual(set(old_fresh), set(new_fresh))
        self.assertNotIn("gh-acme-9", new)
        self.assertNotIn("201", new)
        self.assertIn("202", new)
        self.assertNotIn("closed", new["gh-acme-2"])
        self.assertEqual(new["gh-acme-3"]["closed"], TODAY)
        self.assertEqual(new["gh-acme-1"]["status"], "applied")

    def test_reconcile_refuses_a_wrong_early_merge(self):
        before, careers_found, li_found, gone = self.fixture()
        jobs = copy.deepcopy(before)
        # gh-acme-9 loses to the cached LinkedIn copy; claiming it was merged is a bug.
        with self.assertRaises(RuntimeError):
            scout.reconcile(jobs, before, {**li_found, **careers_found},
                            {"gh-acme-9": careers_found["gh-acme-9"]}, gone)


class GoneOnBoards(unittest.TestCase):
    """A failed board closes nothing; a partial board closes only postings at home."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = careers.COMPANIES, careers.BOARD_CACHE
        careers.BOARD_CACHE = Path(self.tmp.name) / "boards"
        page = lambda url: {"@context": "https://schema.org", "@type": "JobPosting",
                            "title": "Software Engineer", "url": url, "datePosted": TODAY,
                            "jobLocation": {"address": {"addressLocality": "Lisbon",
                                                        "addressCountry": "Portugal"}},
                            "description": "<p>Build things.</p>"}
        self.server = Server({"/ok": lambda req: (200, {"Content-Type": "text/html"}, (
            '<html><script type="application/ld+json">%s</script></html>'
            % json.dumps(page(self.server.base + "/ok/job/1"))).encode())})
        self.ok = self.server.base + "/ok"
        self.bad = self.server.base + "/missing"
        careers.COMPANIES = Path(self.tmp.name) / "companies.yaml"
        careers.save_companies([{"name": "Ok", "ats": "jsonld", "slug": self.ok},
                                {"name": "Bad", "ats": "jsonld", "slug": self.bad}])

    def tearDown(self):
        careers.COMPANIES, careers.BOARD_CACHE = self.saved
        self.server.close()
        self.tmp.cleanup()

    def test_failed_and_partial_boards(self):
        def old(jid, board, location):
            return cached(dict(cs(jid, "Ok", "Software Engineer", board="jsonld:" + board),
                               source="jsonld", location=location))

        before = {
            "home-missing": old("home-missing", self.ok, "Lisbon, Portugal"),
            "abroad-missing": old("abroad-missing", self.ok, "Berlin, Germany"),
            "bad-board": old("bad-board", self.bad, "Lisbon, Portugal"),
        }
        cfg = {"careers": {"title_include": ["software"], "dataset": False,
                           "max_age_days": 60, "workers": 4, "retries": 1, "timeout": 5},
               "reject": {"title_terms": [], "commutable_countries": ["Portugal"]},
               "scoring": {"commute": {"Lisbon": 1.0, "unknown_city": 0.5, "abroad": 0.1}}}
        batches = []

        async def go():
            http, c = client()
            async with http:
                return await careers.collect(c, cfg, before, batches.append,
                                             careers.local_chunks)

        found, gone = asyncio.run(go())
        self.assertEqual(len(found), 1)
        self.assertEqual([len(b) for b in batches], [1])
        # jsonld listings are partial: only a missing posting at home has closed.
        self.assertEqual(gone, {"home-missing"})

    def test_partial_workday_listing(self):
        homes = ["portugal", "lisbon"]
        jobs = {
            "a": {"board": "workday:t|wd1|s", "native": "1", "location": "Lisbon, Portugal"},
            "b": {"board": "workday:t|wd1|s", "native": "2", "location": "Austin, TX"},
            "c": {"board": "workday:t|wd1|s", "native": "3", "location": "Porto, Portugal"},
        }
        self.assertEqual(careers.closed_on_board(jobs, "workday:t|wd1|s", {"3"}, True, homes),
                         {"a"})
        self.assertEqual(careers.closed_on_board(jobs, "workday:t|wd1|s", {"3"}, False, homes),
                         {"a", "b"})


class BoardCache(unittest.TestCase):
    """An unchanged board answers 304 and is not parsed again."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = careers.BOARD_CACHE
        careers.BOARD_CACHE = Path(self.tmp.name) / "boards"
        self.etag = '"v1"'

        def board(req):
            if req.headers.get("If-None-Match") == self.etag:
                return 304, {"ETag": self.etag}, b""
            return 200, {"ETag": self.etag, "Content-Type": "application/json"}, json.dumps(
                {"jobs": [{"id": 1, "version": self.etag}]}).encode()

        self.server = Server({"/board": board})

    def tearDown(self):
        careers.BOARD_CACHE = self.saved
        self.server.close()
        self.tmp.cleanup()

    def test_304_reuses_the_parse(self):
        parses = []

        def parse(r):
            parses.append(1)
            return r.json()["jobs"]

        async def read():
            http, c = client()
            async with http:
                return await careers.cached_board(c, "test:board", self.server.base + "/board",
                                                  {}, parse)

        first = asyncio.run(read())
        second = asyncio.run(read())
        self.assertEqual(first, second)
        self.assertEqual(len(parses), 1)
        self.assertEqual(self.server.requests[1][1].get("If-None-Match"), '"v1"')

        self.etag = '"v2"'
        third = asyncio.run(read())
        self.assertEqual(len(parses), 2)
        self.assertEqual(third[0]["version"], '"v2"')


class Autosave(unittest.TestCase):
    """Saves are debounced, atomic, and the last one always happens."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "jobs.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_debounced_and_final(self):
        jobs = {}

        async def go():
            start = time.monotonic()
            async with store.Autosave(*store.whole(jobs, self.path), 0.2) as saver:
                for n in range(100):
                    jobs[str(n)] = {"id": str(n)}
                    saver.mark()
                    await asyncio.sleep(0.005)
                    if self.path.exists():
                        # Whatever a reader catches mid-run is whole JSON.
                        json.loads(self.path.read_text(encoding="utf-8"))
            return saver.writes, time.monotonic() - start

        writes, elapsed = asyncio.run(go())
        # One write per 0.2s while dirty, plus the final one; not one per mark.
        self.assertLessEqual(writes, elapsed / 0.2 + 2)
        self.assertLess(writes, 20)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), jobs)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["jobs.json"])

    def test_flushes_when_the_run_raises(self):
        jobs = {"1": {"id": "1"}}

        async def go():
            async with store.Autosave(*store.whole(jobs, self.path), 60) as saver:
                jobs["2"] = {"id": "2"}
                saver.mark()
                raise ValueError("boom")

        with self.assertRaises(ValueError):
            asyncio.run(go())
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), jobs)

    def test_facts_save_keeps_what_others_wrote(self):
        """The background reader holds a copy from when it started; saving its
        facts must not undo a status set in the web app, or a job a fetch added."""
        store.write_atomic(self.path, json.dumps({"1": {"id": "1", "status": "new"}}))
        mine = json.loads(self.path.read_text(encoding="utf-8"))

        # Meanwhile, elsewhere: the user applies, a fetch adds a posting.
        theirs = {"1": {"id": "1", "status": "applied"}, "2": {"id": "2", "status": "new"}}
        store.write_atomic(self.path, json.dumps(theirs))

        mine["1"]["llm"] = {"work_mode": "remote"}
        store.save_facts(self.path, {"1": mine["1"]["llm"]})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {
            "1": {"id": "1", "status": "applied", "llm": {"work_mode": "remote"}},
            "2": {"id": "2", "status": "new"}})


if __name__ == "__main__":
    unittest.main()


def card(jid):
    return ('<li><div data-entity-urn="urn:li:jobPosting:%s">'
            '<a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/%s"></a>'
            '<h3 class="base-search-card__title">Developer %s</h3></div></li>' % (jid, jid, jid))


class LinkedInRequests(unittest.TestCase):
    """LinkedIn: every page is read, and a 429's wait carries over to the next run."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.status = 200
        self.retry_after = "7"
        pages = {0: ["101", "102"], 2: ["103", "104"], 4: ["105", "106"]}

        def search(req):
            if self.status != 200:
                return self.status, {"Retry-After": self.retry_after}, b""
            start = int(req.path.split("start=")[1].split("&")[0])
            return 200, {}, "".join(card(j) for j in pages.get(start, [])).encode()

        self.server = Server({"/seeMoreJobPostings/search": search})
        self.cooldown = Path(self.tmp.name) / "linkedin.json"

    def tearDown(self):
        self.server.close()
        self.tmp.cleanup()

    def linkedin(self, http):
        return scout.LinkedIn(http, net.Gate(1, 0.0, 0.0, 1),
                              {"delay": 0, "detail_delay": 0, "retries": 1, "timeout": 5},
                              self.server.base, self.cooldown)

    def run_search(self):
        async def go():
            async with net.client(5) as http:
                li = self.linkedin(http)
                cards = await li.search({"keywords": "dev"}, 3)
                return [c["id"] for c in cards], li.requests
        return asyncio.run(go())

    def test_reads_every_page(self):
        ids, requests = self.run_search()
        self.assertEqual((len(ids), requests), (6, 3))

    def test_429_cooldown_outlives_the_run(self):
        self.status = 429
        self.run_search()
        saved = json.loads(self.cooldown.read_text(encoding="utf-8"))
        # Retry-After: 7 was honoured and written down for the next run.
        self.assertAlmostEqual(saved["resume_at"] - time.time(), 7, delta=2)

        async def next_run():
            async with net.client(5) as http:
                li = self.linkedin(http)
                return li.resume_cooldown(), li.gate.resume_at - time.monotonic()

        left, gate_wait = asyncio.run(next_run())
        self.assertGreater(left, 4)
        self.assertGreater(gate_wait, 4)

    def test_retry_after_is_capped(self):
        self.status, self.retry_after = 429, "86400"

        async def go():
            async with net.client(5) as http:
                li = self.linkedin(http)
                # get() records the wait, then gives up (retries=1) without sleeping it.
                await li.get(self.server.base + "/seeMoreJobPostings/search?start=0")
        asyncio.run(go())
        saved = json.loads(self.cooldown.read_text(encoding="utf-8"))
        self.assertLessEqual(saved["resume_at"] - time.time(), net.MAX_RETRY_AFTER + 1)


class ModelRequest(unittest.TestCase):
    """What a model call sends, and how its quote is checked."""

    def test_static_prefix_keep_alive_and_evidence_check(self):
        sent = []
        answer = {"work_mode": "remote", "work_mode_evidence": "Fully remote within the EU",
                  "remote_scope": "eu_eea", "remote_countries": [],
                  "onsite_days_per_week": None, "years_required": None,
                  "years_are_hard_requirement": False, "junior_suitable": True,
                  "languages_required": [], "contract_type": "permanent", "salary": None,
                  "summary": "Builds services."}
        job = {"id": "gh-x-1", "title": "Software Engineer", "company": "X",
               "location": "Lisbon, Portugal",
               "description": "Build our .NET services. Fully remote within the EU. " * 4}

        def chat(req):
            sent.append(json.loads(req.body))
            reply = {"message": {"content": json.dumps(answer)}}
            return 200, {"Content-Type": "application/json"}, json.dumps(reply).encode()

        server = Server({"/api/chat": chat})
        try:
            async def go():
                async with net.client(5) as http:
                    return await enrich.facts(http, {"model": "m", "host": server.base}, job)
            got = asyncio.run(go())
        finally:
            server.close()
        prompt = sent[0]["messages"][0]["content"]
        # The rules come first, unchanged, so a prefix cache can reuse them.
        self.assertTrue(prompt.startswith(enrich.PROMPT.split("{title}")[0]))
        self.assertEqual(sent[0]["keep_alive"], enrich.KEEP_ALIVE)
        self.assertEqual(got["work_mode_evidence"], "Fully remote within the EU")
        invented = enrich.check_evidence(dict(got, work_mode_evidence="based in our Porto office"),
                                         job["description"])
        self.assertEqual(invented["work_mode"], "unclear")


def posting(location, description):
    return {"id": "x", "title": "Software Engineer", "location": location,
            "description": description, "status": "new"}


class PreModelRejection(unittest.TestCase):
    """beyond_rescue only rules out what hard_reject rejects whatever the model says."""

    # Every reading the model could give of a posting that says nothing about
    # remote work: no remote evidence can be quoted, so work_mode ends unclear.
    READINGS = [None] + [{"work_mode": mode, "work_mode_evidence": "", "remote_scope": scope,
                          "remote_countries": countries}
                         for mode in ("unclear", "onsite", "hybrid")
                         for scope, countries in (("unclear", []), ("listed", ["Germany"]))]

    def verdict(self, job, llm):
        job = dict(job, llm=llm) if llm else dict(job)
        job["mode"] = scout.infer_mode(job)
        return scout.hard_reject(job, RULES, COMMUTE)

    def test_rules_out_only_what_hard_reject_rules_out(self):
        silent = posting("Munich, Germany", "Join our team in the Munich office building "
                         "payment systems. Five days a week with the team.")
        self.assertIsNotNone(scout.beyond_rescue(silent, RULES, COMMUTE))
        for llm in self.READINGS:
            self.assertIsNotNone(self.verdict(silent, llm), llm)

    def test_leaves_rescuable_postings_to_the_model(self):
        cases = [
            posting("Munich, Germany", "You can work remotely from anywhere in the EU."),
            posting("Munich, Germany", "Homeoffice möglich, mobiles Arbeiten."),
            posting("Berlin, Germany", "Our team spans Europe and works across time zones."),
            posting("Madrid, Spain", "Puedes trabajar remotamente o a distancia."),
            posting("Vienna, Austria", "Telearbeit ist möglich."),
            posting("Madrid, Spain", "Candidates residing in Portugal or Spain welcome."),
            posting("Lisbon, Portugal", "Office based role in Lisbon."),
            posting("", "No location given at all."),
        ]
        for job in cases:
            self.assertIsNone(scout.beyond_rescue(job, RULES, COMMUTE), job["description"])
        # Why the first must reach the model: its reading keeps the job.
        rescued = {"work_mode": "remote", "work_mode_evidence": "work remotely",
                   "remote_scope": "eu_eea", "remote_countries": []}
        self.assertIsNone(self.verdict(cases[0], rescued))

    def test_settled_skips_it_before_the_model(self):
        silent = posting("Munich, Germany", "Office in Munich, five days a week.")
        self.assertTrue(enrich.settled(silent, RULES, COMMUTE))
        self.assertFalse(enrich.settled(posting("Lisbon, Portugal", "Office in Lisbon."),
                                        RULES, COMMUTE))
