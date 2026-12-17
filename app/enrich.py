"""Read job descriptions with a local LLM and pull out the facts scoring needs.

    python enrich.py              enrich every cached job that has no facts yet
    python enrich.py --redo       re-read jobs already enriched
    python enrich.py --limit 10   stop after N

Extraction, not judgement. The model returns structured facts; scout.py's
deterministic scorer decides what they are worth. Asking a model to rate a job
0-100 gives numbers that wobble between runs and cannot be audited — this way a
ranking is always explainable, and a model that is offline or returns garbage
leaves the run scoring exactly as it did before, on regex alone.

Needs Ollama running locally:  https://ollama.com/download
Then pull the model named in searches.yaml under `llm.model`.
"""

import argparse
import asyncio
import itertools
import json
import math
import re
import sys
import unicodedata

import httpx
import yaml

import net
import store

# Job titles are Portuguese, Hungarian, German… and Windows consoles default to
# cp1252, where printing one of those characters raises UnicodeEncodeError and
# kills the run. The web UI reads this stdout, so a crash here is a failed fetch.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

CONFIG = store.CONFIG
# How long Ollama keeps the model loaded after a call. Longer would save the
# 17.7s reload between passes, but pins ~5 GB on a machine with little free.
KEEP_ALIVE = "5m"
# Seconds between jobs.json writes while results are coming in.
SAVE_EVERY = 3.0
# The same for the background reader, which writes only its facts. A fact takes
# ~30s to produce, so this is about one write per fact, and stopping the
# reader (a new fetch, Quit) loses at most the read in progress.
FACTS_SAVE_EVERY = 1.0

# Kept narrow on purpose. Every field is something the scorer or a hard filter
# actually consumes; anything else is a nicety the model can get wrong for free.
SCHEMA = {
    "type": "object",
    "properties": {
        "work_mode": {"type": "string", "enum": ["remote", "hybrid", "onsite", "unclear"]},
        # "Remote" usually comes with a catch: remote *from where*. A posting
        # advertised as "Remote — Bulgaria" wants you living in Bulgaria, which
        # is useless from Portugal, and nothing else in this schema can tell
        # that apart from genuinely location-free remote work.
        # The exact words that establish work_mode, so a reading can be told
        # from a guess. Empty means the posting never says, and the caller
        # falls back to LinkedIn's own workplace filter instead.
        "work_mode_evidence": {"type": "string"},
        "remote_scope": {"type": "string",
                         "enum": ["anywhere", "eu_eea", "listed", "unclear"]},
        "remote_countries": {"type": "array", "items": {"type": "string"}},
        "onsite_days_per_week": {"type": ["integer", "null"], "minimum": 0, "maximum": 5},
        "years_required": {"type": ["integer", "null"], "minimum": 0, "maximum": 30},
        "years_are_hard_requirement": {"type": "boolean"},
        "junior_suitable": {"type": "boolean"},
        "languages_required": {"type": "array", "items": {"type": "string"}},
        "contract_type": {"type": "string",
                          "enum": ["permanent", "contract", "internship", "unclear"]},
        "salary": {"type": ["string", "null"]},
        "summary": {"type": "string"},
    },
    "required": ["work_mode", "work_mode_evidence", "remote_scope", "remote_countries",
                 "onsite_days_per_week", "years_required",
                 "years_are_hard_requirement", "junior_suitable",
                 "languages_required", "contract_type", "salary", "summary"],
}

PROMPT = """You are extracting facts from a job posting. Report only what the \
posting states. Do not infer, do not flatter the posting, do not guess.

Rules:
- work_mode: "remote" only if the posting says fully remote. "hybrid" if it \
mixes office and home. "onsite" if it requires being in the office full time. \
"unclear" if it genuinely does not say. Do not assume onsite from silence.
- work_mode_evidence: the exact phrase from the posting that establishes work_mode, copied verbatim and at most 15 words — "fully remote", "regime híbrido", "based in our Porto office", "2 days per week on site". If the posting never states where the work happens, return an empty string and set work_mode to "unclear". Do not fill this with a guess or a paraphrase: an empty string here is the correct, useful answer for a posting that is silent.
- remote_scope: where the person must live. Decide in this order, and stop at the first that applies:
  (a) "anywhere" — the text says you may work from any country, anywhere in the world, or that the company is globally distributed with no location requirement.
  (b) "eu_eea" — the text says anywhere in the EU, the EEA, or Europe. This wins over the posting's own city: a role listed in Berlin that says "work from anywhere in the European Union" is "eu_eea", NOT "listed".
  (c) "listed" — particular countries are required: living in, residing in, based in, or legally able to work in them. This includes the case where the only signal is the posting's location, e.g. "Remote - Poland", or a remote posting whose only location is Sofia.
  (d) "unclear" — none of the above, or the role is not remote at all.
  Only consider the posting's location under (c). If the text names a region, that region is the answer.
- remote_countries: the countries the person must live in, when remote_scope is "listed". Use the country name, e.g. ["Bulgaria"]. Empty otherwise.
- onsite_days_per_week: only if a number of office days is stated, else null.
- years_required: the minimum years of professional experience asked for, else null.
- years_are_hard_requirement: true if phrased as required/mandatory/minimum. \
false if phrased as preferred, a plus, nice to have, or desirable.
- junior_suitable: true if a candidate with roughly one year of professional \
experience plus internships could plausibly be hired. Graduate programmes, \
trainee roles and "junior" titles are true. Roles wanting an experienced \
engineer are false.
- languages_required: human languages the posting requires. Look for them in \
whatever language the posting itself is written in — "Deutschkenntnisse" or \
"sehr gute Deutsch- und Englischkenntnisse" mean German, "domínio do português" \
and "bom nível de inglês" mean Portuguese and English, "maîtrise du français" \
means French. Include a language whenever fluency, good knowledge or working \
proficiency in it is asked for, even inside a requirements or benefits list. \
Answer with English names, e.g. ["German", "English"]. Never list programming \
languages. Empty list only if the posting really asks for none.
- salary: the stated pay, verbatim, or null. Most postings state none.
- summary: one sentence, max 25 words, on what the role actually involves.

Posting title: {title}
Company: {company}
Location: {location}

Description:
{description}

Return JSON only."""


async def facts(http, cfg, job):
    """Ask the model about one posting. Returns the facts dict, or None."""
    desc = (job.get("description") or "").strip()
    if len(desc) < 120:
        return None     # nothing to read; leave it to the regexes

    # The rules come first and never change between postings, so a model that
    # can reuse a cached prompt prefix only reads the posting part anew.
    prompt = PROMPT.format(
        title=job.get("title", ""), company=job.get("company", ""),
        location=job.get("location", ""), description=desc[:cfg.get("max_chars", 6000)],
    )
    body = {
        "model": cfg["model"],
        "messages": [{"role": "user", "content": prompt}],
        "format": SCHEMA,          # Ollama constrains decoding to the schema
        "stream": False,
        # Reasoning-capable models otherwise spend ~1300 tokens thinking before
        # answering — a 5x slowdown for no accuracy gain on schema-bound
        # extraction. Measured on granite4.2:3b: 21.9s -> 4.1s per description.
        "think": False,
        "keep_alive": KEEP_ALIVE,
        "options": {"temperature": 0, "num_ctx": cfg.get("num_ctx", 8192)},
    }
    url = cfg.get("host", "http://localhost:11434") + "/api/chat"
    timeout = cfg.get("timeout", 180)
    try:
        r = await http.post(url, json=body, timeout=timeout)
        if r.status_code == 400:
            # Model has no thinking mode; the parameter is not accepted.
            body.pop("think")
            r = await http.post(url, json=body, timeout=timeout)
        r.raise_for_status()
        raw = r.json()["message"]["content"]
    except httpx.HTTPError as e:
        print("    ! ollama: %s" % e, file=sys.stderr)
        return None
    except (KeyError, ValueError) as e:
        print("    ! bad ollama response: %s" % e, file=sys.stderr)
        return None

    try:
        out = json.loads(raw)
    except ValueError:
        # Schema-constrained decoding should prevent this, but small models
        # sometimes wrap the object in prose. Salvage the outermost braces.
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return None
        try:
            out = json.loads(m.group(0))
        except ValueError:
            return None
    return check_evidence(sane(out), desc)


# Only these count as a language requirement, and every alias maps to one
# canonical English name. Two reasons this is a whitelist rather than a
# blocklist of programming languages:
#   - models leak "C#" and "TypeScript" into this field despite the prompt
#     forbidding it (seen on gemma4:e2b-it-qat), and an unrecognised value here
#     hard-rejects the posting for a language you supposedly do not speak;
#   - a Portuguese posting says "Português", which must match the "Portuguese"
#     in searches.yaml `languages_spoken` or it rejects itself.
LANGUAGES = {
    "portuguese": "Portuguese", "portugues": "Portuguese", "português": "Portuguese",
    "english": "English", "ingles": "English", "inglês": "English",
    "spanish": "Spanish", "espanhol": "Spanish", "español": "Spanish",
    "french": "French", "frances": "French", "français": "French",
    "german": "German", "alemao": "German", "alemão": "German", "deutsch": "German",
    "italian": "Italian", "italiano": "Italian",
    "dutch": "Dutch", "neerlandes": "Dutch", "nederlands": "Dutch",
    "polish": "Polish", "romanian": "Romanian", "russian": "Russian",
    "ukrainian": "Ukrainian", "czech": "Czech", "swedish": "Swedish",
    "danish": "Danish", "norwegian": "Norwegian", "finnish": "Finnish",
    "greek": "Greek", "turkish": "Turkish", "arabic": "Arabic",
    "hebrew": "Hebrew", "hindi": "Hindi", "mandarin": "Mandarin",
    "chinese": "Mandarin", "japanese": "Japanese", "korean": "Korean",
    "catalan": "Catalan", "galician": "Galician",
}


def languages(raw):
    """Keep only real human languages, under one canonical spelling each."""
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, str):
            continue
        # "Fluent English (mandatory)" -> tokens -> "english" -> "English"
        for word in re.split(r"[^\w]+", item.lower()):
            if word in LANGUAGES:
                out.append(LANGUAGES[word])
                break
    return sorted(set(out))[:6]


def fold(text):
    """Lowercase and strip accents. Local copy: scout imports this module."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def quoted_in(phrase, description):
    """Is this phrase really in the posting, ignoring case, accents and spacing?"""
    if not phrase:
        return False
    squash = lambda t: re.sub(r"[^a-z0-9]+", " ", fold(t)).strip()
    return squash(phrase) in squash(description)


# Any word a model could read as remote work, in the languages these postings
# come in, matched against fold()ed text. Deliberately broad ("tele" also hits
# "telecom"): a false hit only costs a model read, a miss can lose a job.
# scout.beyond_rescue rules a posting out only when none of these is there.
REMOTE_HINT = re.compile(
    r"\b(remot\w*|tele\w*|anywhere|from home|home[- ]?office|homeoffice|home ?working|"
    r"hybrid\w*|hibrid\w*|distributed|distan\w*|wfh|virtual\w*|location[- ]independent|"
    r"mobiles? arbeiten|thuiswerk\w*|zdaln\w*|smart working|work from|flexible location)")
def check_evidence(facts_out, description):
    """Drop a work_mode the model could not actually quote the posting for.

    Granite invented "based in our Porto office" for two postings whose text
    says nothing of the sort, and claimed "onsite" for a third with no quote
    at all. Both would have hard-rejected genuinely remote jobs on their
    city. An unverifiable claim is downgraded to "unclear", which sends
    infer_mode to LinkedIn's own workplace filter instead.
    """
    if facts_out is None:
        return None
    evidence = facts_out.get("work_mode_evidence", "")
    if evidence and not quoted_in(evidence, description):
        facts_out["work_mode_evidence"] = ""
        facts_out["work_mode_fabricated"] = evidence[:120]
    if not facts_out.get("work_mode_evidence"):
        facts_out["work_mode"] = "unclear"
    return facts_out


def sane(out):
    """Clamp the model's answer to values the scorer can trust."""
    if not isinstance(out, dict):
        return None
    mode = str(out.get("work_mode", "unclear")).lower()
    days = out.get("onsite_days_per_week")
    years = out.get("years_required")
    scope = str(out.get("remote_scope", "unclear")).lower()
    evidence = str(out.get("work_mode_evidence", "") or "").strip()[:120]
    return {
        "work_mode_evidence": evidence,
        "work_mode": mode if mode in ("remote", "hybrid", "onsite") else "unclear",
        "remote_scope": scope if scope in ("anywhere", "eu_eea", "listed") else "unclear",
        "remote_countries": [str(x) for x in out.get("remote_countries", [])
                             if isinstance(x, str)][:8],
        "onsite_days_per_week": days if isinstance(days, int) and 0 <= days <= 5 else None,
        "years_required": years if isinstance(years, int) and 0 <= years <= 30 else None,
        "years_are_hard_requirement": bool(out.get("years_are_hard_requirement")),
        "junior_suitable": bool(out.get("junior_suitable", True)),
        "languages_required": languages(out.get("languages_required")),
        "contract_type": str(out.get("contract_type", "unclear")).lower(),
        "salary": out.get("salary") if isinstance(out.get("salary"), str) else None,
        "summary": str(out.get("summary", ""))[:300],
    }


def model_ready(cfg, tags):
    """(ok, message) from Ollama's /api/tags answer: is the configured model pulled?"""
    names = [m.get("name", "") for m in tags.get("models", [])]
    want = cfg["model"]
    if not any(n == want or n.startswith(want + ":") for n in names):
        return False, "model %r not pulled. Run: ollama pull %s\nHave: %s" % (
            want, want, ", ".join(names) or "nothing")
    return True, "ok"


def available(cfg):
    """Is Ollama up with the configured model pulled?  (ok, message)

    Blocking, for the web app's request handlers; a fetch uses available_async.
    """
    host = cfg.get("host", "http://localhost:11434")
    try:
        r = httpx.get(host + "/api/tags", timeout=3)
        r.raise_for_status()
    except httpx.HTTPError:
        return False, "Ollama not reachable at %s — is it running?" % host
    return model_ready(cfg, r.json())


async def available_async(http, cfg):
    """available() on the shared async client."""
    host = cfg.get("host", "http://localhost:11434")
    try:
        r = await http.get(host + "/api/tags", timeout=3)
        r.raise_for_status()
    except httpx.HTTPError:
        return False, "Ollama not reachable at %s — is it running?" % host
    return model_ready(cfg, r.json())


def settled(job, rules, commute):
    """Is this posting out whatever the model would say about it?

    Dismissed, closed, rejected on its title, or abroad with no word of remote
    work for the model to find (scout.beyond_rescue): hard_reject drops these
    however the facts come out, so reading them only spends GPU time.
    """
    # Imported here: scout imports this module at its top.
    import scout
    if job.get("status") == "dismissed":
        return True
    if scout.hard_reject(job, {"title_terms": rules.get("title_terms", [])}) is not None:
        return True
    return scout.beyond_rescue(job, rules, commute) is not None


class Reader:
    """Reads descriptions with Ollama as they are handed over, best first.

    A fetch offers each posting the moment its description arrives, so the
    model works while the network is still busy instead of after it. The queue
    is ordered by `rank(job)`, highest first (the regex-only score), so the
    postings most likely to matter are read and saved first. `workers`
    descriptions are sent at once. Ollama 0.35 serves one at a time unless
    OLLAMA_NUM_PARALLEL is raised, so the extra ones just queue; and raising it
    barely helps on this machine's GPU (measured: 1.08x with 2 slots, 1.18x
    with 3 plus a q8_0 KV cache, the latter with more drift in the answers).

        reader = Reader(http, cfg, rules, commute, redo, saver, rank)
        if await reader.start(): ...offer(job)...; await reader.finish()
    """

    def __init__(self, http, cfg, rules, commute, redo, saver, rank):
        self.http = http
        self.cfg = cfg
        self.rules = rules
        self.commute = commute
        self.redo = redo
        self.saver = saver
        self.rank = rank
        self.queue = asyncio.PriorityQueue()
        self.order = itertools.count()
        self.offered = set()
        self.total = 0
        self.done = 0
        self.calls = 0
        self.enriched = 0
        self.read_ids = []
        self.workers = []
        self.enabled = False

    def wants(self, job):
        return (bool(job.get("description")) and (self.redo or not job.get("llm"))
                and job["id"] not in self.offered
                and not settled(job, self.rules, self.commute))

    def offer(self, job):
        """Queue this posting if it needs reading. A no-op when Ollama is off."""
        if self.enabled and self.wants(job):
            self.offered.add(job["id"])
            self.total += 1
            # The counter breaks ties in arrival order; dicts do not compare.
            self.queue.put_nowait((-self.rank(job), next(self.order), job))

    async def start(self):
        """Check Ollama and start the workers. False, with the reason printed, if it is down."""
        ok, msg = await available_async(self.http, self.cfg)
        if not ok:
            print("  skipping LLM pass — " + msg, file=sys.stderr)
            return False
        n = max(1, int(self.cfg.get("workers", 3)))
        print("  reading descriptions with %s (%d at a time) as they arrive"
              % (self.cfg["model"], n), flush=True)
        self.enabled = True
        self.workers = [asyncio.create_task(self._work()) for _ in range(n)]
        return True

    async def finish(self):
        """Read everything offered so far, then stop. Returns how many were enriched."""
        for _ in self.workers:
            # Sorts after every real job, so the queue drains first.
            self.queue.put_nowait((math.inf, next(self.order), None))
        await asyncio.gather(*self.workers)
        self.enabled = False
        return self.enriched

    async def _work(self):
        while True:
            _, _, job = await self.queue.get()
            if job is None:
                return
            # Dismissed or closed since it was offered: reading it is wasted.
            if settled(job, self.rules, self.commute):
                self.total -= 1
                continue
            self.calls += 1
            got = await facts(self.http, self.cfg, job)
            self.done += 1
            if got:
                job["llm"] = got
                self.enriched += 1
                self.read_ids.append(job["id"])
                self.saver.mark()
            # Progress goes to stdout so the web UI can show it live.
            print("    [%d/%d] %s%s" % (self.done, self.total, job.get("title", "?")[:48],
                                        "" if got else "  (failed)"), flush=True)


def config():
    """searches.yaml, read when a pass starts rather than passed in, so a rule
    changed in Preferences applies to the very next pass."""
    return yaml.safe_load(CONFIG.read_text(encoding="utf-8"))


async def run(jobs, cfg, redo, limit):
    """Enrich cached jobs that need it, best first. Returns how many were enriched.

    Saves only the facts it reads, merged into jobs.json as it is on disk then
    (store.save_facts), so it can run beside the web app and a fetch.
    """
    import scout
    full = config()
    skills = yaml.safe_load(scout.MASTER.read_text(encoding="utf-8"))["skills"]
    def snapshot():
        return {jid: jobs[jid]["llm"] for jid in reader.read_ids}

    async with net.client(cfg.get("timeout", 180)) as http, \
            store.Autosave(snapshot, lambda facts: store.save_facts(store.JOBS, facts),
                           FACTS_SAVE_EVERY) as saver:
        reader = Reader(http, cfg, full["reject"], full["scoring"]["commute"], redo, saver,
                        lambda job: scout.rough_score(job, skills, full))
        if not await reader.start():
            return 0
        for job in jobs.values():
            if limit and reader.total >= limit:
                break
            reader.offer(job)
        return await reader.finish()


def main():
    ap = argparse.ArgumentParser(description="LLM extraction pass over cached jobs")
    ap.add_argument("--redo", action="store_true", help="re-read already-enriched jobs")
    ap.add_argument("--limit", type=int, help="stop after N jobs")
    args = ap.parse_args()

    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8")).get("llm", {})
    if not cfg.get("enabled"):
        sys.exit("llm.enabled is false in searches.yaml")
    jobs = store.load()
    n = asyncio.run(run(jobs, cfg, args.redo, args.limit))
    print("enriched %d" % n)


if __name__ == "__main__":
    main()
