"""The cached job records that scout, enrich and serve all read and write.

One file, `jobs.json`, keyed by job id: LinkedIn's numeric id, or for a
career-site posting an id careers.py builds from the ATS, board and posting
("gh-feedzai-4012345"). It holds the full posting — description included — so
the LLM pass and the web UI can work without going back to the source, and so
re-scoring after a weights change costs nothing.

Record shape:

    {"id", "title", "company", "location", "url", "posted",
     "description", "seniority", "employment_type",   # from the detail fetch
     "source": "linkedin" | "greenhouse" | ...,       # absent on old LinkedIn records
     "first_seen", "via",                             # bookkeeping
     "status": "new" | "interested" | "applied" | "dismissed",
     "note": "",
     "llm": {...}}                                    # see enrich.py, may be absent

Career-site records also carry "board" ("greenhouse:feedzai"), "native" (the
ATS's own posting id), "ats_mode" (the employer's structured remote/hybrid/
onsite field, when the feed has one) and "closed" (the date the posting stopped
being listed, when it has).
"""

import asyncio
import json
import os
import tempfile
import time
from datetime import date
from pathlib import Path

# The repo layout, defined once and imported everywhere else.
#   app/    this package and its templates
#   cv/     master.yaml, render.py and the rendered applications
#   data/   everything generated: the job cache, logos, the digest
APP = Path(__file__).parent
ROOT = APP.parent
CV = ROOT / "cv"
DATA = ROOT / "data"
CONFIG = ROOT / "searches.yaml"
COMPANIES = ROOT / "companies.yaml"

JOBS = DATA / "jobs.json"
LEGACY_SEEN = DATA / "seen.json"

STATUSES = ("new", "interested", "applied", "dismissed")

# Company logos are cached here rather than hotlinked. LinkedIn's media CDN is
# blocked by most ad and tracker blockers, so an <img> pointing at licdn.com
# silently fails in a normal browser even though the URL is fine; the signed
# URLs also expire. One small JPEG per company, fetched once.
LOGOS = DATA / "logos"


def load():
    if JOBS.exists():
        return json.loads(JOBS.read_text(encoding="utf-8"))
    # First run after the jobs.json change: keep whatever seen.json knew, so a
    # posting already reviewed does not resurface as new. Descriptions are lost
    # (seen.json never had them) and get refetched only if still listed.
    if LEGACY_SEEN.exists():
        old = json.loads(LEGACY_SEEN.read_text(encoding="utf-8"))
        return {jid: dict(rec, id=jid, status="new", note="") for jid, rec in old.items()}
    return {}


def save(jobs):
    write_atomic(JOBS, json.dumps(jobs, indent=1, ensure_ascii=False))


# How long a rename waits out a reader holding the file open. On Windows a
# replace fails while any process has the target open, and serve.py reads
# jobs.json on every status poll; those reads take milliseconds.
REPLACE_ATTEMPTS = 20
REPLACE_PAUSE = 0.05


def write_atomic(path, text):
    """Write `text` to `path` so a reader only ever sees the old or the new file.

    Written to a temp file beside it, then renamed over it. Each write gets its
    own temp name, because the web app and a fetch can save at the same moment.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        for attempt in range(1, REPLACE_ATTEMPTS + 1):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == REPLACE_ATTEMPTS:
                    raise
                time.sleep(REPLACE_PAUSE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save_facts(path, facts):
    """Write the model's facts into the jobs.json on disk, changing nothing else.

    The background reader runs for as long as the model takes, often hours,
    while the web app saves status changes and a fetch saves new postings. It
    must not write back its own stale copy over theirs, so it reads the file
    fresh and sets only `llm`. A job removed meanwhile is skipped.
    """
    jobs = json.loads(path.read_text(encoding="utf-8"))
    for jid, llm in facts.items():
        if jid in jobs:
            jobs[jid]["llm"] = llm
    write_atomic(path, json.dumps(jobs, indent=1, ensure_ascii=False))


class Autosave:
    """Saves at most once per `interval` seconds while marked dirty, and once
    more on exit, whether the run finished or raised.

    `snapshot()` runs on the event loop, where the data is changed, and must
    return a value nothing else will mutate; `persist(value)` writes it from a
    worker thread. A fetch snapshots the whole job dict as JSON text; the
    background reader snapshots just its facts and merges them (save_facts).

    A fetch changes jobs.json hundreds of times; rewriting 8 MB on each was the
    I/O stall. The UI still sees new postings within a few seconds.

        async with Autosave(snap, persist, 3.0) as saver:
            ...; saver.mark()
    """

    def __init__(self, snapshot, persist, interval):
        self.snapshot = snapshot
        self.persist = persist
        self.interval = interval
        self.dirty = False
        self.writes = 0
        self._task = None
        self._stop = asyncio.Event()

    def mark(self):
        self.dirty = True

    async def flush(self):
        self.dirty = False
        await asyncio.to_thread(self.persist, self.snapshot())
        self.writes += 1

    async def _loop(self):
        # Stopped by an event, never cancelled: cancelling would abandon a write
        # already running in its thread, which could then land after the final one.
        while True:
            try:
                await asyncio.wait_for(self._stop.wait(), self.interval)
                return
            except TimeoutError:
                pass
            if self.dirty:
                await self.flush()

    async def __aenter__(self):
        self._task = asyncio.create_task(self._loop())
        return self

    async def __aexit__(self, *exc):
        self._stop.set()
        await self._task
        await self.flush()
        return False


def whole(jobs, path):
    """(snapshot, persist) for an Autosave that writes all of `jobs` to `path`."""
    return (lambda: json.dumps(jobs, indent=1, ensure_ascii=False),
            lambda text: write_atomic(path, text))


def merge(jobs, found):
    """Fold freshly fetched postings into the store, returning the new ids.

    An existing record keeps its status, note and llm facts — a rerun must not
    undo a job already marked applied. Fetched fields are refreshed, but only
    when non-empty, so a failed detail fetch cannot blank a good description.
    """
    today = date.today().strftime("%Y-%m-%d")
    fresh = []
    for jid, job in found.items():
        if jid not in jobs:
            jobs[jid] = {"first_seen": today, "status": "new", "note": ""}
            fresh.append(jid)
        jobs[jid].update({k: v for k, v in job.items() if v not in ("", None)})
        jobs[jid]["id"] = jid
    return fresh
