# Wealth Signal Monitor

A local web app that pulls news headlines from NewsAPI every 30 minutes, tags every story, and flags
**wealth-changing events** — the "3 Ds" (death, divorce, debt) plus the events around them — that an
auction-house client team would want to know about. Click any story to see the factor that triggered
it, plus a short bio and the immediate family (spouse, parents, children) of each key person.

```
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # add NEWSAPI_KEY (and optionally ANTHROPIC_API_KEY)
python server.py              # open http://localhost:5050
```

With no `NEWSAPI_KEY` it runs in **demo mode** with a fictional feed, so you can review the design
without spending requests. "Pull now" simulates the next pull.

## Pages

- **`/` — Signal Desk (live).** The concept layout (Overview, Signal feed, Pipeline, Profile builder,
  Export table, Methods & data) fed by the real NewsAPI pulls, running on **free sources only**:
  - NewsAPI free developer plan for the news
  - Wikipedia and Wikidata for bios and recorded net worth
  - The Met Collection API, the Cleveland Museum of Art Open Access API and the Harvard Art Museums
    API (free key in `HARVARD_API_KEY`) for credit lines ("Gift of…", "Lent by…") and the departments
    of those works
  - Forbes real-time billionaires via the community [rtb-api](https://github.com/komed3/rtb-api)
    (free, no key): net worth, rank, self-made, title, residence and children for ~5,000 billionaires.
    Only the 650 KB name index is downloaded (once a day); one small profile file is fetched per
    matched person. Figures are Forbes's, about monthly, and shown with their list date. Fine for the
    prototype; production use needs a Forbes data licence.
  - SEC EDGAR Form 4 filings (free, no key): an insider's open-market stock sale of $5M or more
    (`EDGAR_MIN_SALE_USD`) becomes a buy-signal story, and the stock they still hold sets a floor on
    their net worth. Checked every 10 minutes, with the last 3 days of filings read on first start.
    The SEC asks for an email in the User-Agent, so set `CONTACT=you@example.com` in `.env`.

  **Optional, paid: Claude research.** With `ANTHROPIC_API_KEY` set and `FREE_APIS_ONLY=false`, Claude
  (Haiku 5.5 unless `CLAUDE_MODEL` says otherwise) also cleans up the names pulled from older articles, writes a
  short factual bio for each buy-signal person, and lists collecting links with how each is backed: **Active**
  (their own posts or words, recent), **Proven** (first-hand, or several reputable outlets), **Reported (single
  source)**, or **Brand deal** (ambassador roles, endorsements, collaborations). Research runs on `RESEARCH_MODEL`
  (Sonnet 5.5 by default). It reads the person's own Instagram and X posts that mention
  collectibles (via Scrape Creators, `SCRAPECREATORS_API_KEY`; accounts are taken only from Wikidata, never
  guessed) and runs a few web searches. Their own jerseys or trading cards don't count as collecting. About $0.20–0.30 a person;
  `RESEARCH_PER_DAY` caps background research (`app/claude_research.py`). To research a set number of people
  right away (richest first, already-researched people skipped), run `python3 -m app.claude_research --people 100`.

  To see whether each free source answers from your computer (without using NewsAPI requests), run
  `python3 -m app.check_sources`.

  For The Met, a local copy of its Open Access dataset ([metmuseum/openaccess](https://github.com/metmuseum/openaccess),
  CC0, ~340 MB) is faster and searches credit lines directly: run `python3 -m app.met_local` once (or
  `python3 -m app.met_local --csv path/to/MetObjects.csv` if you already cloned it with `git lfs clone`).
  Without it, the desk falls back to the Met API.

  Tags are written by keyword rules in `app/live.py`; nothing calls Claude, X or Forbes while
  `FREE_APIS_ONLY=true` (the default). Buy-signal people are looked up in the background (about six
  free API calls each, `PROFILES_PER_PULL` per minute); the profile builder looks up any name on demand.
  When no net worth is on record, collecting tags show dashed: the tier bar could not be checked.
  The **Calendar** tab lists Sotheby's top sales and events for 2026–27 (from
  `Sothebys_Top_Sales_Events_2026-27.xlsx`; edit the `EVENTS` list in the page to change them). Select
  an event to rank the desk's people by collecting tags in the event's categories, matching markers and
  location, with consignment leads whose items fit upcoming sales.
- **`/concept`** — the live page's exact template with fictional people and stories, for demos. It is
  one self-contained file (`static/concept/index.html`) that opens without the server. It is generated:
  after changing `static/live/index.html`, run `python3 tools/build_concept.py` (the fictional data is in
  `static/concept/demo_data.js`).
- **`/desk`** — the first Signal Desk layout (lead scores, AI researcher).
- **`/classic`** — the original single table of every article.

## How it works

```
 every 30 min ──► NewsAPI (1 request) ──► dedupe by URL ──► classify ──► SQLite ──► table UI (polls every 60s)
                                                              │                         │ click a row
                                              keyword rules or Claude          Wikipedia + Wikidata lookup
                                              (tags, event, people)            (bio, spouse, parents, children; cached)
```

| File | What it does |
|---|---|
| `server.py` | Flask app + JSON API; starts the pull scheduler |
| `app/pipeline.py` | Scheduler loop; one NewsAPI request per pull; hard 24h quota guard |
| `app/newsapi_client.py` | The NewsAPI call and response cleanup |
| `app/taxonomy.py` | **The fixed tag list and wealth-event definitions — edit this to tune** |
| `app/classifier.py` | Keyword classifier (free) and Claude classifier (optional, much better) |
| `app/enrich.py` | Person profiles from Wikipedia/Wikidata, cached in SQLite |
| `app/desk.py` | Builds Signal Desk leads from the classified articles |
| `app/research.py` | AI researcher brief (Claude) |
| `static/desk.html` | Signal Desk UI (main page) |
| `static/index.html` | Classic table UI (`/classic`) |

### Request budget (100/day on the free plan)

- Each pull is exactly **one** request. At 30-minute intervals that's 48/day.
- `DAILY_REQUEST_LIMIT` (default 95) is enforced over a rolling 24 hours, including "Pull now" clicks
  and failed requests. The header shows the meter.
- On startup the app catches up on the **last 7 full days** (`BACKFILL_DAYS`): one wealth-query request
  per day, since NewsAPI returns at most 100 articles per request. The first start costs 7 requests. After
  that a day is only fetched again until it's complete (the free plan delays search results ~24h), so a
  restart usually costs 0–1 requests. Turn it off with `BACKFILL_ON_START=false`.
- `PULL_MODE=alternate` (default) switches between `/top-headlines` (general US news) and
  `/everything` with a wealth-event query (`EVERYTHING_QUERY` in `app/config.py`). The second one is
  where most signals come from; general headlines alone rarely mention private wealth.

### Wealth events

| Event | Examples |
|---|---|
| Death | "dies at 91", obituary, passed away |
| Divorce | files for divorce, prenup, alimony, separation |
| Debt & Distress | Chapter 11, bankruptcy, margin call, foreclosure, creditors |
| Estate & Succession | inheritance, heirs, probate, will contests, succession fights |
| Collection & Property Sale | estate sale, consignment, "heads to auction", trophy home listed |
| Liquidity Event | IPO, founder sells company or stake — new money, a potential buyer |

Each flag gets a confidence level. **High** = the event and a wealthy principal are both explicit
("billionaire collector dies"); **medium** = one is inferred; **low** = keyword only. The table
defaults to medium & high. Things like "death toll", "debt ceiling" and "national debt" are excluded.

### Classifiers

- **Keyword rules** (default, free): regex over title + description. Good at catching events; weaker
  at telling a wealthy principal from anyone else, and at pulling out names (it skips Title-Case
  headlines and relies on the description).
- **Claude** (set `ANTHROPIC_API_KEY`): one batched call per pull, constrained by a JSON schema to
  the same tags and event types. It also names each person's role in the story ("deceased",
  "spouse filing for divorce"). Only new articles are sent. The default model is the cheapest,
  `claude-haiku-5-5` ($0.10 / $0.50 per million input / output tokens): a 100-article pull costs well
  under a cent. For sharper judgment set `CLAUDE_MODEL=claude-sonnet-5-5` or `claude-opus-5-5`. If a call fails, that batch falls back to the rules.

### Names

`app/names.py` pulls people out of headlines and descriptions without an NLP model, the way wire copy
introduces them: a role or relationship word before the name ("co-founder Adaeze Okafor", "his wife,
Celine"), an honorific ("Sir Nigel"), the surname used again ("Whitmore, who built…"), or an age or death
right after it. Known companies and places are masked, and words like "Resorts", "Beach" or "Exchange"
break a name, so "Goldman Sachs" or "Palm Beach" never become people. Title-Case headlines are only
mined for names the description confirms. `tests/name_fixtures.py` holds the test headlines; on the set
written after the extractor (scored before tuning) it found 13 of 15 people with 1 false positive. Lone
names with no cue ("Jane Roe donated…") are skipped on purpose. With `ANTHROPIC_API_KEY` set, Claude
extracts names instead and lists the principal first.

### People profiles

When you open a story, each named person is looked up on Wikipedia, checked against Wikidata to make
sure it's a human (not a company with the same name), and these fields come back: summary bio, birth
and death dates, occupation, net worth (when Wikidata has it), spouses, parents, children and siblings.
Results are cached, so each name is looked up only once. Private individuals usually won't have a
page, and the panel says so.

## Caveats

- **NewsAPI's free Developer plan** is licensed for development and testing only, and its
  `/everything` results may be delayed (24h on the free tier at time of writing).
  Check your plan terms before using this for business.
- Wikipedia/Wikidata family data is only as complete as the public record.
- Classification is a triage aid. Verify a story before acting on it.

## Tests

```
python -m unittest discover tests
```
