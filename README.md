# Vaga

Finds jobs on LinkedIn and on companies' own career sites, throws out the ones
that can't work, and ranks the rest against your actual CV — then hands the good ones to the `cv/` half to tailor.

*Vaga* is Portuguese for a job opening.

![The jobs list](docs/screenshots/jobs-list.png)

*Screenshots use the fictional data in `demo/` — see [Trying it
out](#trying-it-out).*

Double-click **`Vaga.cmd`**. It starts Ollama if it isn't up, starts the server,
waits for the port, and opens the browser. Double-clicking it again just opens
the tab. **`Vaga - Stop.cmd`** shuts it down, and so does the **Quit** button in
the app's header.

For a Start Menu or taskbar entry, right-click `Vaga.cmd` → Send to → Desktop,
then pin the shortcut.

```
python launcher.py            same as Vaga.cmd
python launcher.py stop
python launcher.py restart
python launcher.py status     is Vaga up? is Ollama up?
python serve.py               run it in the foreground, to see errors
```

Everything is reachable from the app. The command line still works if you prefer:

```
python scout.py                     run every saved search
python scout.py --only pt-dotnet    run one
python scout.py --all               re-score everything cached, not just new
python scout.py --no-llm            skip the description-reading pass
python enrich.py --redo             re-read cached descriptions with the model
```

## The app

**Jobs** is a ranked list. Each posting shows its company logo, a one-line
summary of what the role actually involves, and a row of chips carrying the
facts you'd otherwise dig for: remote or hybrid and how many office days, how
reachable the commute is, years required and whether they're a real requirement,
salary if stated, languages needed.

- **Why 72** expands the scoring breakdown, so no ranking is a mystery.
- **Full description** shows the posting's own headings and bullet lists, not a
  flattened wall of text.
- **Interested / Applied / Dismissed** and a free-text note per job, saved to
  `jobs.json` — the same file the CLI reads, so both stay in sync.
- Filter by status, work mode, source, age or free text; sort by match, date
  or company. Status changes and notes save in place, with Undo.
- Keyboard triage: `j`/`k` to move, `i`/`a`/`d` to mark, `Enter` to open, `/`
  to filter; `?` lists the rest.
- **Fetch new** runs a search in the background; the top bar shows its progress
  and offers a refresh when it lands, without reordering the page under you.
  **Re-read descriptions** re-runs the model over what's already cached.

![A job page](docs/screenshots/job-page.png)

**Preferences** edits everything that used to mean opening a YAML file: saved
searches, deal-breakers, scoring weights, the commute table, and which model
reads descriptions. Your comments in `searches.yaml` survive — the forms rewrite
individual values and data blocks, never the whole file. A raw YAML editor
covers anything the forms don't, and refuses to save invalid YAML.

![Preferences](docs/screenshots/preferences.png)

Scoring runs per request, so changing a weight and reloading re-ranks instantly:
nothing is refetched from LinkedIn and the model is not re-run.

## Trying it out

```
pip install -r requirements.txt
python demo/run.py            http://localhost:8010
```

Sixteen invented postings from fictional companies, scored against a fictional
CV. No LinkedIn, no Ollama, no setup — the whole app, with fake input. It is
what the screenshots above are taken from.

The demo copies the app into a temp directory and lays its own `master.yaml`,
`searches.yaml` and `jobs.json` over the copy, so it cannot read or write your
real files. Marking a job applied there changes a throwaway. It runs on port
8010, so it can sit alongside the real thing on 8000.

Nine postings survive the hard filters and seven don't — one per rule, so the
rejected panel shows each filter actually firing rather than one example.

## Setting it up

```
pip install -r requirements.txt
```

Python 3.11 or newer. Chrome or Edge needs to be installed — `cv/render.py`
drives one headless to print the PDFs. Ollama is optional; see below.

Your CV content and your search preferences are **not** in this repo — they hold
personal details, so they are gitignored. Copy the examples and fill them in:

```
cp cv/master.example.yaml   cv/master.yaml      your CV: every bullet, project, skill
cp cv/profile.example.md    cv/profile.md       the fuller private reference
cp searches.example.yaml    searches.yaml       what to search for, and your rules
cp companies.example.yaml   companies.yaml      career-site boards to watch (optional)
```

Then put a photo at `cv/assets/photo.png`, or point `profile.photo` in
`master.yaml` at the placeholder that ships here. Ollama is optional — without
it everything works, descriptions just get scored on keywords rather than read.

## Layout

Two halves of one system: `app/` finds and judges jobs, `cv/` turns a chosen one
into a tailored CV and cover letter. `app/tailor.py` is the seam between them.

```
searches.yaml         every setting, hand-editable and commented
companies.yaml        the career-site boards you watch
requirements.txt      pip install -r this
Vaga.cmd              double-click to start
Vaga - Stop.cmd       double-click to stop

app/
  launcher.py         start/stop/status; what Vaga.cmd calls
  serve.py            the web app
  scout.py            fetch -> filter -> score
  careers.py          company job boards: ATS feeds, detection, the dataset
  enrich.py           the model reads descriptions, extracts facts
  assistant.py        the grounded chat on a job page
  tailor.py           seeds cv/applications/<slug>/, drives cv/render.py
  prefs.py            reads/writes searches.yaml without destroying comments
  store.py            the repo layout and the job cache
  templates/          base layout, jobs page, job page, preferences

cv/
  master.yaml         every CV bullet, project and skill — the superset
  profile.md          fuller reference: skill levels, gaps, constraints, bands
  render.py           master + tailored -> HTML -> PDF
  templates/          A4 CV and cover letter
  applications/       one folder per job: tailored.yaml, then the PDFs

demo/                 fictional data; `python demo/run.py` to try it
  postings.py         the invented job postings
  master.yaml         Alex Example's CV, the demo scores against
  run.py              builds a throwaway sandbox and serves it

data/                 generated, gitignored: jobs.json, logos, results.md
```

### Why there's no .exe

Packaging this with PyInstaller would produce a 40–60 MB binary that needs
rebuilding on every change, makes `searches.yaml`, the templates and the
extraction prompt awkward to edit — and would still need Ollama installed
separately, which is the real heavyweight dependency. The launcher gives you the
double-clickable icon without giving up the thing that makes the tool useful,
which is that all of its behaviour is a text file you can open.

**Quit** refuses while a search or enrichment is running, and `launcher.py stop`
reports that rather than forcing it: those passes write `jobs.json` as they go,
and killing one mid-write is the only way to damage the cache. If the server
ever wedges, `stop` falls back to the recorded pid and then to whatever holds
port 8000, so it works regardless of how the server was started.

## Where the data comes from

LinkedIn's `jobs-guest` endpoint — the fragment served to logged-out visitors.
No login, no API key. Two consequences worth knowing:

- **No personalisation.** This is keyword + location + LinkedIn's own filters.
  It cannot see the "Jobs for you" feed, match percentages or applicant counts —
  those need a session. Ranking comes from `master.yaml` instead, which knows
  things LinkedIn doesn't: your skill tiers, and that Porto on-site is not
  commutable.
- **Undocumented and rate-limited.** LinkedIn 429s quickly; requests are spaced
  by `fetch.delay` with exponential backoff, and a throttled run says so at the
  top of the digest. Scripting it is against LinkedIn's ToS, so keep the delays
  and don't run it in a loop.

### Career sites

Most companies hire through an applicant tracking system — Greenhouse, Lever,
Ashby, Teamtailor, Recruitee, Personio, SmartRecruiters, Workable, Workday,
BambooHR — and each publishes a public feed of the company's open roles, the
same one its careers page is built from. Vaga reads those directly, alongside
the LinkedIn searches: no key, no rate-limit dance, and the description comes in
the same response. Pages on no ATS are read through the schema.org `JobPosting`
markup Google for Jobs requires.

Postings reach it two ways:

- **Boards you watch**, in `companies.yaml`. Paste a careers URL into
  Preferences → Career sites and Vaga works out the ATS behind it, from the URL,
  its redirects, or the embed in the page. **Add boards from the Portugal tech
  list** does that for every company on
  [marmelo/tech-companies-in-portugal](https://github.com/marmelo/tech-companies-in-portugal).
- **The dataset**: a daily dump of ~1.4M postings from ~29k boards that
  [Riley-Dorrington/job-board-aggregator](https://github.com/Riley-Dorrington/job-board-aggregator)
  builds from Common Crawl. Vaga downloads it once a day (~70 MB), keeps titles
  matching `careers.title_include` that are remote-in-Europe, remote with no
  place named, or in a commutable country, and **re-reads every match live from
  its ATS** before keeping it. A posting that closed since the dump is dropped,
  not shown.

Every career-site posting then goes through the same deal-breakers, model pass
and scoring as a LinkedIn one, so remote ranks first, then the commute table
does the rest. A remote posting that names no place is kept only when its
description opens it to Europe or the world; most are US-only. When a board
stops listing a posting, it is flagged *No longer listed* and dropped from the
list, unless you had marked it interested or applied. A posting found on both
LinkedIn and a career site is kept once, preferring the copy already cached.

**Discover boards with Brave** finds boards the other two miss, by searching
each ATS host for `careers.discover_terms`. It needs a
[Brave Search API](https://brave.com/search/api/) key in `BRAVE_API_KEY`; the
monthly free credit covers about 1,000 queries, and one run uses one per host and
term. It only takes *boards* from the results, never postings — a search result
is weeks stale and knows nothing of your CV, so every posting still comes from a
live feed.

Limits worth knowing: Workday pages stop at 2,000 postings, so a board bigger
than 200 is read through its country facet (your `commutable_countries` only);
career pages that build their job list with JavaScript, with no ATS link in the
HTML, can't be read; iCIMS and Paylocity postings in the dataset are skipped,
since they have no public feed.

```
python app/careers.py detect URL       which ATS a careers page runs on
python app/careers.py add URL [NAME]   detect it and add it to companies.yaml
python app/careers.py seed             the Portugal list
python app/careers.py discover         Brave Search (BRAVE_API_KEY)
python app/scout.py --no-linkedin      career sites only
```

## Reading descriptions with a local model

Off unless Ollama is running; toggle it in Preferences.

    winget install Ollama.Ollama
    ollama pull granite4.2:8b

The model **extracts facts, it does not score**. It reads each description and
returns work mode, office days, years required *and whether they're actually
required*, languages, contract type, pay. Those feed the same deterministic
scorer below.

That split is the point. A model asked to rate a job 0–100 gives numbers that
wobble between runs and can't be audited; facts feeding a rubric stay
reproducible, and every ranking is explainable from the reasons listed under it.
If Ollama is down the pass is skipped and scoring falls back to regex — a run
degrades, it never breaks.

### Which model

Benchmarked on ten real postings against a hand-written answer key (17
verifiable fields: work mode, years required, junior suitability). Fields that
couldn't be confirmed from the posting text were left unscored.

| model | size | correct | per description |
|---|---|---|---|
| granite4.2:8b | 5.3 GB | **14/16** | 17.7 s |
| **granite4.2:3b** | 2.2 GB | 13/16 | **6.0 s** |
| gemma4:e2b-it-qat | 4.3 GB | 11/15* | ~3 s |

Two models are configured, because the two jobs want different things.
`model` does bulk extraction over every new posting, where throughput decides
whether a fetch takes 4 minutes or 12 — that's `granite4.2:3b`. `chat_model`
answers one question at a time on a job page, where quality matters and volume
is one — that's `granite4.2:8b`. Both are set in Preferences.

Timings are three descriptions at a time (`llm.workers`). Ollama 0.35 serves
one request at a time by default, so the others queue; raising
`OLLAMA_NUM_PARALLEL` measured only 1.08x faster with 2 slots on an RX 5700 XT,
because the time goes on reading the description, which already saturates the
GPU.

The 8B's extra point is `work_mode` on a posting whose only signal is
"Location Flexibility: Primary Location Only" — no regex would catch that, and
the 3B doesn't either. It drives a hard reject, so the miss puts one
uncommutable job in the list. Set `model: granite4.2:8b` if you'd rather wait
three times as long and catch it.

Both list Portuguese among fully-tested languages, and both read the one
Portuguese-language posting in the set correctly as hybrid in Porto.

\* Two caveats on these numbers. The `gemma4` row is from the original 15-field
key and wasn't re-run. And an earlier version of this table had the 8B at 14/15
against the 3B's 13/15, then both at 13/15 after descriptions were re-fetched
with structure preserved — bullet characters had been arriving mangled and the
location was missing from the prompt. The models are deterministic at
temperature 0 (same posting three times, same answer), so a benchmark is only
valid for the exact inputs it ran on. Re-run it after any change to what gets
fed in, and fix the answer key when you verify a field you'd left unscored —
that correction alone moved the ranking.

`gemma4:e2b-it-qat` lost on both axes and returned `["C#", "TypeScript"]` as
*human* languages — which is why `enrich.py` whitelists that field instead of
trusting the prompt. Without the guard it would have hard-rejected the job for
requiring a language you don't speak.

Not viable on an 8 GB card: `qwen3.8` is 27B dense, `qwen3.6` is 27B/35B,
`qwen3.8-flash-next` is 125B despite the name, `nemotron-3.5-lightning` is a
23 GB MoE.

Ollama reaches the RX 5700 XT through Vulkan — `ollama ps` reports `100% GPU`
despite ROCm not supporting RDNA1 on Windows. The big speed lever is
`think: false`, sent on every request: reasoning models otherwise spend ~1300
tokens thinking first, which measured 45.4 s per description against 2.7 s with
it off, for identical accuracy.

## Asking about an application

Every job page has an assistant, running on the same local Ollama. It is
grounded in three things and told it may use nothing else: `master.yaml` and
`profile.md` for what you have actually done, the cached posting for what
the employer wants, and the current `tailored.yaml` for what this application
claims. The system prompt tells it to name gaps rather than write around them.

That grounding is the point. A model asked to write a cover letter with no facts
to hand invents plausible ones — a team size, a technology, a metric — and a
fluent fabrication in a real application is exactly the kind you don't catch by
skimming.

One-click presets: cover letter as **plain text** for a web form, three LinkedIn
headlines, a LinkedIn About section, why-I-fit bullets, gaps to expect,
interview questions both ways, and a full CV re-tailor. Or just ask it anything.
The transcript is saved per job in `jobs.json`.

When you ask it to change the CV or cover, it returns a complete `tailored.yaml`
in a fenced block and the page offers an **Apply** button. Edits are proposed,
never applied — and the same validation guards the write.

### Speed, honestly

The system prompt is ~6k tokens, and processing it is the slow part on this GPU:

| | first token |
|---|---|
| cold, no warming | ~178 s |
| after the page warmed it | ~35 s |
| follow-up, model still hot | ~8 s |

So opening a job page fires a background request that pushes the prompt through
the model once, and the panel says whether it's ready. Ollama caches the prefix
and `keep_alive` holds the model for 30 minutes. Pick a smaller `chat_model` in
Preferences to trade prose quality for latency.

## Keeping up to date

Set **Search again automatically** in Preferences to a number of minutes and
Vaga re-runs every saved search on a timer in the background.

A background fetch never rearranges the page you're reading. The jobs list
records a counter when it renders and polls for changes; when a run lands it
raises a banner — *New jobs have been fetched, click to refresh* — and waits.
Nothing moves until you say so, so you can't lose your place mid-read.

While a run is going the page shows its live progress (`description 12/38`,
`[7/38] Junior Backend Developer`), because `spawn` reads the subprocess's
stdout line by line instead of waiting for it to exit. Postings are saved to
`jobs.json` every few fetches, so they show up as they arrive.

## How judging works

**Hard filters** drop a posting outright: senior/lead/manager wording in the
title, more office days than `max_onsite_days`, a hard requirement above
`max_years`, a language you don't speak, a pure on-site role in a city that
isn't commutable, or a hybrid/on-site role outside `commutable_countries`. Hybrid and remote in those same cities survive — only on-site
disqualifies. What got dropped, and why, is listed at the bottom of the jobs
page so a filter quietly eating everything stays visible.

![Hard filters](docs/screenshots/rejected.png)

![Match breakdowns](docs/screenshots/scoring.png)

**Score**, 0–100, from four weighted parts:

| part | what it reads |
|---|---|
| skills 40 | terms from `master.yaml`, tiered — a `core` hit is worth 3× a `familiar` one |
| seniority 20 | junior wording, **minus** a penalty for "Mid-Senior level" |
| work_mode 30 | remote > hybrid > on-site, times a per-city commute factor and office days |
| freshness 10 | linear decay over 30 days |

Extracted facts override the regexes wherever they exist: a stated number of
office days beats the hybrid/on-site label, and the model's junior-suitability
call moves the seniority component in both directions.

The seniority component is signed, so a mid-senior posting actively loses
points. Without that, a job listing twenty technologies out-scores a real junior
role just by mentioning more of the stack.

### Jobs in other countries

The `remote-eu` search asks LinkedIn for remote roles across the EU, and
LinkedIn's remote filter is not reliable — it returned a **hybrid** role in
Budapest, which then scored 81 and topped the list. Two things had let it
through: `onsite_cities` only named Portuguese places, and an unrecognised
location fell back to `unknown_city`, so Budapest scored like an unlisted
Portuguese town.

The rule now is the real-world one: outside `commutable_countries`, only fully
remote works, checked against what the posting says rather than the search that
found it. Unrecognised foreign locations get the `abroad` factor (0.1) instead
of `unknown_city` (0.5).

Two subtleties worth keeping if you touch this. A city named in the commute
table counts as reachable regardless of country, because LinkedIn writes plenty
of locations with no country in them at all — "Lisbon Metropolitan Area",
"Greater Braga Area" — and a naive `"Portugal" in location` test rejects those.
And a *blank* location is unknown, not foreign; dropping a posting over a field
LinkedIn didn't fill in would be the wrong call.

Foreign postings whose work mode the model couldn't determine are kept but
scored near-zero on location, since they may genuinely be remote. The
**Commutable only** filter on the jobs list hides them.

## Tuning

The commute table matters most. It reads a location left-to-right, so
`Porto, Portugal` matches `Porto` (0.15) and not `Portugal` (0.70); an unlisted
city falls back to `unknown_city`. Edit it in Preferences.

If everything scores 50-something, the skills cap is why — it saturates at 18
tier-points and most full-stack ads clear that. Raise the divisor in `score()`
to spread the range.

## Handing a posting to the tailor step

**Create tailored application** on a job page writes
`cv/applications/<slug>/tailored.yaml`, seeded from the posting: the skills it
names that `master.yaml` already claims, the cleaned-up job title, and a cover
skeleton with the argument left blank. It selects, it never invents — see
`tailor.py`. Edit the YAML in the page, hit **Render**, and the CV and cover
PDFs download from the same panel.

Only that button creates a folder; nothing is seeded automatically. Most
postings in a digest aren't worth applying to, and empty folders pile up fast.

The `cv/` half also runs standalone, which is what the app shells out to:

```
python render.py applications/_demo
```

## Licence

Apache 2.0 — see [LICENSE](LICENSE).

Vaga reads LinkedIn's public logged-out job fragments, which is against their
Terms of Service to script. It is written for one person checking their own job
search, and the delays and backoff in `fetch` are there to keep it that way.
Don't point it at a loop, and don't build a dataset with it. Not affiliated with
or endorsed by LinkedIn.
