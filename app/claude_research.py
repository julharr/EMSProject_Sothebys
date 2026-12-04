"""Optional, paid Claude steps. On only when ANTHROPIC_API_KEY is set and FREE_APIS_ONLY=false.

1. clean_names()  Fix the people named in stored keyword-classified signal stories (one batched call
                  per 40 stories): real individuals only, full names as written, principal first.
2. research(name) For a buy-signal person:
                  a. social posts: their Instagram and X accounts, taken only from Wikidata (so the
                     desk never attaches the wrong person's account), pulled through Scrape Creators
                     (SCRAPECREATORS_API_KEY) and filtered on this computer to posts that mention a
                     collecting category, so Claude reads ~40 posts instead of 300;
                  b. Claude web search (a few searches) for press reports of collecting;
                  c. one structured Claude call that turns everything the desk knows into a short,
                     factual bio and collecting categories graded "active" or "reported". Brand deals,
                     endorsements and products named after the person never count.
Results are cached per person (people table, keys "cr:<name>" and "social:<name>") and refreshed
after RESEARCH_REFRESH_DAYS. RESEARCH_PER_DAY caps the background research.
"""
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import requests

from . import config, db, enrich, rtb, edgar
from .enrich import name_key

log = logging.getLogger(__name__)

SC_BASE = "https://api.scrapecreators.com"
CATEGORY_LABELS = {
    "contemporary": "Contemporary", "impmod": "Impressionist & Modern", "british": "British Masters",
    "oldmasters": "Old Masters", "asian": "Asian Art", "latam": "Latin American Art",
    "african": "African Modern & Contemporary", "islamic": "Islamic & Middle Eastern Art", "photos": "Photographs",
    "design": "Design & Decorative Arts", "americana": "Americana", "books": "Books & Manuscripts",
    "jewelry": "Jewelry", "watches": "Watches", "cars": "Collectible Cars", "wine": "Wine & Spirits",
    "handbags": "Handbags & Accessories", "prints": "Prints & Multiples", "sports": "Sports Memorabilia",
    "streetwear": "Sneakers & Streetwear",
}
# Words that make a post worth sending to Claude (anything about owning, buying or seeing collectibles).
POST_FILTER = re.compile(
    r"collect|auction|sotheby|christie|phillips|bonhams|gallery|museum|exhibit|art basel|frieze|\bart\b|artist|painting|"
    r"sculpt|basquiat|warhol|picasso|kaws|wine|vino|cellar|bottle|vintage|burgundy|bordeaux|napa|champagne|whisk|"
    r"watch\b|watches|timepiece|rolex|patek|audemars|richard mille|cartier|horolog|jewel|diamond|ferrari|porsche|"
    r"lamborghini|bugatti|maybach|mclaren|concours|pebble beach|classic car|my collection|first edition|manuscript|"
    r"herm[eè]s|birkin|memorabilia|sneaker|grail|design|architect|antique|photograph", re.I)


def enabled():
    return config.USE_CLAUDE and config.CLAUDE_RESEARCH


def _client():
    import anthropic
    return anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)


def _structured(client, system, user, schema, effort="medium", max_tokens=16000, model=None):
    model = model or config.CLAUDE_MODEL
    msg = client.beta.messages.create(
        model=model, max_tokens=max_tokens, **config.claude_fallback_args(model),
        thinking={"type": "adaptive"},
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        system=system, messages=[{"role": "user", "content": user}],
    )
    if msg.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"stop_reason={msg.stop_reason}")
    text = next(b.text for b in msg.content if b.type == "text")
    return json.loads(text), msg.usage


# --- 1. name cleanup --------------------------------------------------------------------

_NAMES_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["stories"],
    "properties": {"stories": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["id", "people"],
        "properties": {"id": {"type": "integer"}, "people": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "role"],
            "properties": {"name": {"type": "string"}, "role": {"type": "string"}}}}}}}},
}
_NAMES_SYSTEM = (
    "You check the people a keyword script pulled from news headlines for an auction house's client team. "
    "For each story, return the individual people it is about, the principal first: the person whose wealth or "
    "assets are affected. Write each name in full exactly as the story spells it, without titles or descriptors "
    "(\"Nigel Ashcombe\", not \"Sir Nigel Ashcombe\" or \"billionaire Nigel Ashcombe\"). If the story gives only a "
    "surname for someone named in full elsewhere in it, use the full name. Never list companies, apps, brands, funds, "
    "teams, buildings or places, even when they look like names (\"Cash App\" is not a person). Drop words that are "
    "not part of the name (\"Inside Jensen Huang\" is \"Jensen Huang\"). Role is a short phrase such as \"founder "
    "selling stake\", \"heir\" or \"deceased\". Use only the story text; return an empty list when no individual is named."
)


def clean_names(limit=200):
    """Re-check people names in stored keyword-classified signal stories. Returns how many changed."""
    if not config.USE_CLAUDE:
        return 0
    with db.connect() as conn:
        rows = conn.execute("""SELECT id, title, description, people FROM articles WHERE classifier='rules'
                               AND event_type IS NOT NULL ORDER BY id DESC LIMIT ?""", (limit,)).fetchall()
    if not rows:
        return 0
    client, changed = _client(), 0
    for i in range(0, len(rows), 40):
        batch = rows[i:i + 40]
        payload = [{"id": r["id"], "headline": r["title"], "description": r["description"] or "",
                    "names_found_by_script": [p.get("name") for p in json.loads(r["people"] or "[]")]} for r in batch]
        try:
            out, _ = _structured(client, _NAMES_SYSTEM, "Stories:\n" + json.dumps(payload, ensure_ascii=False),
                                 _NAMES_SCHEMA, effort="low")
        except Exception as e:                      # keep the script's names if Claude is unavailable
            log.warning("Claude name cleanup failed: %s", e)
            return changed
        fixed = {s["id"]: s["people"][:4] for s in out.get("stories", [])}
        with db.connect() as conn:
            for r in batch:
                if r["id"] in fixed:
                    conn.execute("UPDATE articles SET people=?, classifier='rules+claude' WHERE id=?",
                                 (json.dumps(fixed[r["id"]]), r["id"]))
                    changed += int(json.dumps(fixed[r["id"]]) != r["people"])
    log.info("Claude name cleanup: %d stories checked, %d changed", len(rows), changed)
    return changed


# --- 2a. social posts -------------------------------------------------------------------

def _sc_get(path, **params):
    r = requests.get(SC_BASE + path, params=params, headers={"x-api-key": config.SCRAPECREATORS_API_KEY}, timeout=90)
    r.raise_for_status()
    return r.json()


def social_accounts(name):
    """Instagram and X handles recorded on Wikidata (never guessed from the name)."""
    wiki = db.get_person(name_key(name)) or {}
    if wiki.get("found") and "socials" not in wiki:       # cached before handles were stored: look up again
        try:
            wiki = enrich._lookup(name)
            db.put_person(name_key(name), wiki)
        except requests.RequestException:
            return {}
    return wiki.get("socials") or {}


def social_posts(name):
    """Recent posts that mention a collecting category, from the person's own accounts. Cached."""
    key = f"social:{name_key(name)}"
    hit = db.get_person(key)
    if hit and _fresh(hit):
        return hit
    acct = social_accounts(name)
    out = {"accounts": acct, "posts": [], "scanned": 0, "checked_at": db.now_iso()}
    if not config.SCRAPECREATORS_API_KEY or not acct:
        out["note"] = "No Scrape Creators key" if not config.SCRAPECREATORS_API_KEY else "No Instagram or X account on Wikidata"
        db.put_person(key, out)
        return out
    try:
        if acct.get("instagram"):
            cursor = None
            for _ in range(config.SOCIAL_PAGES):
                params = {"handle": acct["instagram"]}
                if cursor:
                    params["next_max_id"] = cursor
                d = _sc_get("/v2/instagram/user/posts", **params)
                for it in d.get("items") or []:
                    cap = it.get("caption")
                    text = (cap or {}).get("text", "") if isinstance(cap, dict) else (cap or "")
                    loc = (it.get("location") or {}).get("name") or ""
                    out["scanned"] += 1
                    if POST_FILTER.search(f"{text} {loc}"):
                        when = datetime.fromtimestamp(it.get("taken_at") or 0, timezone.utc).date().isoformat()
                        out["posts"].append({"site": "instagram", "date": when, "text": text[:500], "place": loc,
                                             "url": f"https://www.instagram.com/p/{it.get('code')}/"})
                cursor = d.get("next_max_id")
                if not d.get("more_available") or not cursor:
                    break
        if acct.get("x"):
            d = _sc_get("/v1/twitter/user-tweets", handle=acct["x"])
            for t in d.get("tweets") or []:
                leg = t.get("legacy") or t
                text = leg.get("full_text") or leg.get("text") or ""
                out["scanned"] += 1
                if POST_FILTER.search(text):
                    out["posts"].append({"site": "x", "date": (leg.get("created_at") or "")[-4:], "text": text[:500],
                                         "url": f"https://x.com/{acct['x']}/status/{t.get('rest_id') or leg.get('id_str') or ''}"})
    except requests.RequestException as e:
        log.warning("Scrape Creators failed for %s: %s", name, e)
        out["note"] = f"Scrape Creators error: {e}"
    out["posts"] = out["posts"][:60]
    db.put_person(key, out)
    return out


# --- 2b/2c. web search and the structured verdict -----------------------------------------

def _web_search_tool():
    kind = "web_search_20250305" if config.RESEARCH_MODEL.startswith("claude-haiku") else "web_search_20260209"
    return {"type": kind, "name": "web_search", "max_uses": config.RESEARCH_WEB_SEARCHES}


def web_notes(client, name, context):
    """Claude searches the web for reports of the person's collecting. Returns (notes, source URLs)."""
    if config.RESEARCH_WEB_SEARCHES <= 0:
        return "", []
    cats = ", ".join(CATEGORY_LABELS.values())
    messages = [{"role": "user", "content": (
        f"Research whether {name} ({context}) personally collects or buys in any of these categories: {cats}. "
        f"Use at most {config.RESEARCH_WEB_SEARCHES} web searches, in this order: (1) a broad one (\"{name} collector OR "
        "collection\"); then one each for the four categories that matter most, even if the broad search shows nothing: "
        f"(2) \"{name} watch collection\", (3) \"{name} wine cellar OR wine collector\", (4) \"{name} art collection\", "
        f"(5) \"{name} car collection\"; then (6) links to auction houses (Sotheby's, Christie's, Phillips, Bonhams, RM "
        "Sotheby's, Gooding) and collectors in their circle (agent, partner, family). Use any searches left over on the "
        "most promising other category. For every finding, give each separate outlet that reports it. "
        "Report what sources say, with dates. Separate personal collecting and buying (owning pieces, a cellar, "
        "bidding, lending to museums, attending fairs or auctions) from brand deals (ambassador roles, endorsements, "
        "sponsorships, investments in a brand, product collaborations), and report both. Also note any link to an "
        "auction house or a well-known collector. "
        "Say plainly when you find nothing. Be brief: notes, not an essay. Never answer from memory: if the searches "
        "return no results or errors, reply only with the word SEARCH_FAILED.")}]
    for attempt in range(3):                 # searches can fail on busy moments (rate limits): wait and retry
        texts, urls, hits, errors = _search_once(client, messages)
        failed = hits == 0 or "SEARCH_FAILED" in "".join(texts) or re.search(r"from memory", "".join(texts), re.I)
        if not failed:
            return "".join(texts).strip(), urls[:20]
        log.warning("Web search for %s returned no results (attempt %d%s)", name, attempt + 1,
                    f"; errors: {', '.join(errors)}" if errors else "")
        time.sleep(20 * (attempt + 1))
    raise RuntimeError("web search returned no results" + (f" ({', '.join(sorted(set(errors)))})" if errors else "")
                       + "; check that web search is allowed in the Claude Console, or lower RESEARCH_WORKERS")


def _search_once(client, messages):
    """One research turn with web search. Returns texts, URLs, number of search results, and search error codes."""
    texts, urls, done, hits, errors = [], [], [], 0, []
    for _ in range(3):                       # resume server-side search loops that pause
        msg = client.beta.messages.create(model=config.RESEARCH_MODEL, max_tokens=16000,
                                          **config.claude_fallback_args(config.RESEARCH_MODEL),
                                          thinking={"type": "adaptive"}, output_config={"effort": "medium"},
                                          tools=[_web_search_tool()], messages=messages)
        for b in msg.content:
            found = []
            if b.type == "text":
                texts.append(b.text)
                found += [getattr(c, "url", None) for c in getattr(b, "citations", None) or []]
                found += re.findall(r"https?://[^\s)\]>\"']+", b.text)      # filtered search cites links inline
            elif b.type == "web_search_tool_result":
                content = getattr(b, "content", None)
                if isinstance(content, list):
                    hits += len(content)
                    found += [getattr(r, "url", None) for r in content]
                elif getattr(content, "error_code", None):      # failed searches come back as errors, not exceptions
                    errors.append(str(content.error_code))
            for u in found:
                if u and u.rstrip(".,") not in urls:
                    urls.append(u.rstrip(".,"))
        if msg.stop_reason != "pause_turn":
            break
        done += list(msg.content)            # send the paused turn back unchanged; the server resumes it
        messages = messages[:1] + [{"role": "assistant", "content": done}]
    return texts, urls, hits, errors


_RESEARCH_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["bio", "categories", "markers"],
    "properties": {
        "bio": {"type": "string"},
        "categories": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["key", "level", "proof", "evidence", "sources"],
            "properties": {"key": {"type": "string", "enum": list(CATEGORY_LABELS)},
                           "level": {"type": "string", "enum": ["active", "reported", "brand"]},
                           "proof": {"type": "string", "enum": ["first_hand", "multiple_reputable", "weak"]},
                           "evidence": {"type": "string"},
                           "sources": {"type": "array", "items": {"type": "string"}}}}},
        "markers": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["kind", "label", "source"],
            "properties": {"kind": {"type": "string", "enum": ["aff"]},
                           "label": {"type": "string"}, "source": {"type": "string"}}}},
    },
}
_RESEARCH_SYSTEM = (
    "You are a research analyst on an auction house's client-development team. From the records supplied, write:\n"
    "1. bio: two or three plain, factual sentences on who the person is, what their wealth comes from, and anything "
    "relevant to collecting. No praise, no speculation; use only the records.\n"
    "2. categories: the collecting categories with real evidence. Grade each one:\n"
    "   - active: their own posts or words show them owning, buying, commissioning or collecting it, or attending "
    "collector events (auctions, fairs, concours), within roughly the last three years; or several independent "
    "sources describe current collecting.\n"
    "   - reported: reliable press describes them as a collector of it, or they are repeatedly documented owning "
    "several pieces in it (for example watch press cataloguing pieces from several top makers), but nothing recent "
    "or first-hand.\n"
    "   - brand: the link is a brand deal in the category: an ambassador role, endorsement, sponsorship, investment "
    "in a brand, or a product collaboration (for example a watch they co-designed, or a stake in a wine or spirits "
    "label). Use active or reported instead when there is also evidence of personal owning or buying.\n"
    "   Leave a category out only when there is no source at all, or when the person is merely the subject of the "
    "item (their own jersey or trading card is not collecting).\n"
    "   proof: how well the link is proven. first_hand = their own posts or words, an interview, a home tour, or an "
    "auction or museum record of their buying, lending or consigning. multiple_reputable = at least two independent "
    "reputable outlets (major newspapers and magazines, specialist press such as Robb Report, Hodinkee or Wine "
    "Spectator). weak = anything less, such as one outlet, listicles, retailer or fan blogs, or unsourced lists.\n"
    "   evidence: one sentence naming the specific facts and dates. sources: where each fact came from "
    "(\"Instagram\", \"X\", a web page URL, \"Wikipedia\", \"Forbes\", \"SEC Form 4\", \"news story\").\n"
    "3. markers: at most three affiliations a specialist would act on, and only these kinds: a documented link to an "
    "auction house (bought, sold or consigned there), a museum board, trustee or acquisitions-committee seat, or a "
    "collector who is close to them (say how: agent, spouse, business partner). Never list a collector with no tie "
    "to this person. Do not restate net worth, rankings, jobs, teams or charity work. Keep each under 90 characters. "
    "kind is always \"aff\".\n"
    "Never invent facts. If the records show nothing, return empty lists and a bio from what is known."
)


# Restated facts are not affiliations.
NOT_MEANINGFUL = re.compile(r"forbes|net worth|\brank|richest|billionaire|self-made|joins|joined|signed with|team|"
                            r"foundation|charity", re.I)


def proven(result):
    """Collecting links shown on the desk: every category with at least one source, brand deals included.
    How strong each one is shows in its label (active, proven, single source, brand deal)."""
    return [c for c in (result or {}).get("categories") or [] if any(s.strip() for s in c.get("sources") or [])]


def strength(c):
    """Short label for how a link is backed, shown before its evidence."""
    if c.get("level") == "brand":
        return "Brand deal"
    if c.get("level") == "active":
        return "Active"
    return {"first_hand": "Proven (first-hand)", "multiple_reputable": "Proven (several reputable outlets)"}.get(
        c.get("proof"), "Reported (single source)")


# Claude's markers must tie the person to an auction house, a museum seat, or someone close to them.
ACTIONABLE = re.compile(r"sotheby|christie|phillips|bonhams|gooding|heritage auction|auction|consign|trustee|board|"
                        r"committee|\bagent\b|wife|husband|spouse|partner|son\b|daughter|father|mother|brother|sister|"
                        r"friend|family office", re.I)


def meaningful_markers(result):
    """Affiliations a specialist would act on (auction houses, museum seats, collectors nearby); no restated facts."""
    return [m for m in (result or {}).get("markers") or []
            if ACTIONABLE.search(m.get("label", "")) and not NOT_MEANINGFUL.search(m.get("label", ""))][:3]


def _fresh(hit):
    """Results are reused for RESEARCH_REFRESH_DAYS; a failed attempt is retried after a day, not every minute."""
    when = hit.get("checked_at")
    days = 1 if hit.get("error") else config.RESEARCH_REFRESH_DAYS
    return bool(when) and datetime.now(timezone.utc) - datetime.fromisoformat(when) < timedelta(days=days)


def cached(name):
    return db.get_person(f"cr:{name_key(name)}")


def done_today():
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    with db.connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM people WHERE name_key LIKE 'cr:%' AND fetched_at >= ?",
                            (since,)).fetchone()[0]


def research(name, story_texts=(), force=False):
    """Social posts + web search + structured verdict for one person. Cached; returns the result or None."""
    key = f"cr:{name_key(name)}"
    hit = db.get_person(key)
    if hit and _fresh(hit) and not force:
        return hit
    if not enabled():
        return hit
    wiki = db.get_person(name_key(name)) or {}
    fb = rtb.cached(name) if config.RTB_ENABLED else None
    sec = edgar.insiders_for(name)
    credits = [c for p in ("met", "cma", "ham") for c in ((db.get_person(f"{p}:{name_key(name)}") or {}).get("credits") or [])]
    context = wiki.get("description") or ", ".join(wiki.get("occupations") or []) or "named in recent news"
    client = _client()
    try:
        social = social_posts(name)
        notes, urls = web_notes(client, name, context)   # no results -> the attempt fails and is retried tomorrow
        records = {
            "name": name,
            "wikipedia": {"summary": wiki.get("bio"), "description": wiki.get("description"),
                          "occupations": wiki.get("occupations"), "born": wiki.get("born"),
                          "net_worth": wiki.get("net_worth"), "family": wiki.get("family")} if wiki.get("found") else None,
            "forbes": {"rank": fb.get("rank"), "net_worth_millions": fb.get("networth"), "as_of": fb.get("listed"),
                       "profile": fb.get("info")} if fb else None,
            "sec_form4": [{k: r.get(k) for k in ("issuer", "role", "sale_value", "holdings_value", "filed_at")} for r in sec[:5]],
            "museum_credit_lines": [{"museum": c.get("museum"), "credit": c.get("credit"), "department": c.get("department")}
                                    for c in credits[:12]],
            "news_stories": list(story_texts)[:8],
            "own_social_posts_mentioning_collectibles": social.get("posts", []),
            "web_search_notes": notes, "web_sources": urls,
        }
        out, usage = _structured(client, _RESEARCH_SYSTEM, json.dumps(records, ensure_ascii=False, default=str),
                                 _RESEARCH_SCHEMA, effort="high", model=config.RESEARCH_MODEL)
    except Exception as e:
        log.warning("Claude research failed for %s: %s", name, e)
        failed = {"error": str(e)[:300], "checked_at": db.now_iso(), "bio": "", "categories": [], "markers": [],
                  "model": config.RESEARCH_MODEL, "web_sources": [], "social": {}}
        db.put_person(key, failed)
        return failed
    result = {**out, "model": config.RESEARCH_MODEL, "checked_at": db.now_iso(), "web_sources": urls,
              "web_notes": notes[:6000],
              "social": {"accounts": social.get("accounts"), "scanned": social.get("scanned", 0),
                         "matched": len(social.get("posts", [])), "note": social.get("note")},
              "tokens": {"input": getattr(usage, "input_tokens", None), "output": getattr(usage, "output_tokens", None)}}
    db.put_person(key, result)
    return result


# --- one-off batch run ------------------------------------------------------------------

def show_person(name):
    """Everything saved for one person: shown links, hidden links with their sources, markers and web notes."""
    r = cached(name)
    if not r:
        print(f"No research saved for {name}. Run: python -m app.claude_research --redo \"{name}\"")
        return 1
    if r.get("error"):
        print(f"Last attempt failed ({str(r.get('checked_at'))[:10]}): {r['error']}")
        return 1
    shown = proven(r)
    print(f"{name}: researched {str(r.get('checked_at'))[:10]} with {r.get('model')}, "
          f"{len(r.get('web_sources') or [])} web sources, social {r.get('social')}")
    print(f"\nBio: {r.get('bio')}\n")
    for c in r.get("categories") or []:
        state = "SHOWN " if c in shown else "HIDDEN"
        print(f"  {state} {CATEGORY_LABELS.get(c['key'], c['key'])} [{c['level']}, proof: {c.get('proof', '?')}]: {c.get('evidence')}")
        print(f"         sources: {', '.join(c.get('sources') or []) or 'none'}")
    for m in r.get("markers") or []:
        print(f"  marker: {m.get('label')}  <- {m.get('source')}")
    print("\nWeb notes:\n" + (r.get("web_notes") or "(none saved)")[:4000])
    return 0


def report():
    """What the research found across everyone, and why people come back empty. Reads the cache only."""
    import collections
    with db.connect() as conn:
        rows = conn.execute("SELECT name_key, data FROM people WHERE name_key LIKE 'cr:%'").fetchall()
    res = [(r[0][3:], json.loads(r[1])) for r in rows]
    if not res:
        print("No Claude research saved yet.")
        return 0
    errors = [(n, r) for n, r in res if r.get("error")]
    ok = [(n, r) for n, r in res if not r.get("error")]
    with_social = [n for n, r in ok if (r.get("social") or {}).get("accounts")]
    any_cat = [(n, r) for n, r in ok if r.get("categories")]
    shown = [(n, r) for n, r in ok if proven(r)]
    print(f"Researched: {len(res)}   failed: {len(errors)}   finished: {len(ok)}")
    print(f"  Instagram or X account on Wikidata: {len(with_social)} of {len(ok)}")
    print(f"  Wikipedia page found:               {sum(1 for n, _ in ok if (db.get_person(n) or {}).get('found'))} of {len(ok)}")
    print(f"  any collecting evidence at all:     {len(any_cat)} of {len(ok)}")
    print(f"  collecting links shown on the desk: {len(shown)} of {len(ok)}")
    if errors:
        print("\nFailures (most common first):")
        for msg, n in collections.Counter(r["error"][:140] for _, r in errors).most_common(5):
            print(f"  {n} x {msg}")
    if shown:
        print("\nPeople with proven links:")
        for n, r in shown:
            print("  " + n.title() + ": " + ", ".join(f"{CATEGORY_LABELS.get(c['key'], c['key'])} ({c['level']})" for c in proven(r)))
    weak = [(n, c) for n, r in ok for c in r.get("categories", []) if c.get("proof") == "weak"]
    if weak:
        print(f"\nWeak links hidden ({len(weak)}), first 10:")
        for n, c in weak[:10]:
            print(f"  {n.title()}: {CATEGORY_LABELS.get(c['key'], c['key'])}: {c.get('evidence', '')[:120]}")
    empty = [n for n, r in ok if not r.get("categories")]
    if empty:
        print(f"\nNo collecting evidence ({len(empty)}), first 15: " + ", ".join(n.title() for n in empty[:15]))
    return 0


def main(argv=None):
    """python -m app.claude_research --people 100

    Research the N most promising buy-signal people on the desk now (highest net worth first, then the
    newest stories), several at a time. People researched in the last RESEARCH_REFRESH_DAYS are skipped
    at no cost. Ignores RESEARCH_PER_DAY. Needs the same .env as the server."""
    import argparse
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from . import live
    ap = argparse.ArgumentParser(description="Run Claude research on the top buy-signal people now")
    ap.add_argument("--people", type=int, default=25, help="how many people (default 25)")
    ap.add_argument("--workers", type=int, default=config.RESEARCH_WORKERS, help="people at the same time")
    ap.add_argument("--report", action="store_true", help="summarize research already done (no API calls)")
    ap.add_argument("--person", help="show everything saved for one person, hidden links included (no API calls)")
    ap.add_argument("--redo", help="research one person again now, ignoring the saved result")
    ap.add_argument("--clear", action="store_true",
                    help="delete all saved Claude research (stories, Wikipedia, Forbes and museum data stay)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    if args.clear:
        db.init()
        with db.connect() as conn:
            n = conn.execute("DELETE FROM people WHERE name_key LIKE 'cr:%'").rowcount
        print(f"Cleared saved Claude research for {n} people. Run --people N to research them again.")
        return 0
    if args.report:
        db.init()
        return report()
    if args.person:
        db.init()
        return show_person(args.person)
    if args.redo:
        if not enabled():
            print("Claude research is off: set ANTHROPIC_API_KEY and FREE_APIS_ONLY=false in .env.")
            return 1
        db.init()
        from . import live
        live.fetch_sources(args.redo)
        stories, _ = live.stories_and_people()
        texts = [f"{s['headline']}. {s['summary']}" for s in stories if s["person"] == "p:" + name_key(args.redo)]
        print(f"Researching {args.redo} again (2-3 minutes)…")
        research(args.redo, texts, force=True)
        return show_person(args.redo)
    if not enabled():
        print(f"Claude research is off. Settings read from {config.ENV_FILE} (file found: {config.ENV_FILE_FOUND}):")
        print(f"  ANTHROPIC_API_KEY: {'set (' + config.ANTHROPIC_API_KEY[:10] + '…)' if config.ANTHROPIC_API_KEY else 'MISSING'}")
        print(f"  FREE_APIS_ONLY:    {'true  <- must be false' if config.FREE_APIS_ONLY else 'false'}")
        print(f"  CLAUDE_RESEARCH:   {'true' if config.CLAUDE_RESEARCH else 'false  <- must be true'}")
        print("Fix the line(s) marked above in .env, save, and run this again.")
        return 1
    db.init()
    stories, people = live.stories_and_people()
    buyers = [(pid, p) for pid, p in people.items() if p["signal"] == "buy"]
    newest = {}
    for s in stories:
        newest[s["person"]] = max(newest.get(s["person"], ""), s["pulled"])
    buyers.sort(key=lambda x: (x[1].get("worth") or 0, newest.get(x[0], "")), reverse=True)   # richest, then newest
    picked = buyers[:args.people]
    todo = [(p["name"], [f"{s['headline']}. {s['summary']}" for s in stories if s["person"] == pid])
            for pid, p in picked if not ((cached(p["name"]) or {}) and _fresh(cached(p["name"])) and not cached(p["name"]).get("error"))]
    print(f"{len(buyers)} buy-signal people on the desk; {len(picked)} picked, {len(picked) - len(todo)} already done, "
          f"{len(todo)} to research with {args.workers} at a time.")
    if not config.SCRAPECREATORS_API_KEY:
        print("No SCRAPECREATORS_API_KEY: social posts are skipped (web search and records only).")
    t0, n_ok, n_err = time.time(), 0, 0

    def one(item):
        name, texts = item
        if db.get_person(name_key(name)) is None:        # make sure the free sources ran first
            live.fetch_sources(name)
        return name, research(name, texts)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for i, fut in enumerate(as_completed([pool.submit(one, it) for it in todo]), 1):
            name, r = fut.result()
            if not r or r.get("error"):
                n_err += 1
                print(f"[{i}/{len(todo)}] {name}: failed ({(r or {}).get('error', 'unknown')[:120]})")
                continue
            n_ok += 1
            shown = proven(r)
            act = [CATEGORY_LABELS.get(c["key"], c["key"]) for c in shown if c["level"] == "active"]
            doc = [CATEGORY_LABELS.get(c["key"], c["key"]) for c in shown if c["level"] != "active"]
            hidden = len(r.get("categories", [])) - len(shown)
            print(f"[{i}/{len(todo)}] {name}: active {', '.join(act) or '-'} | proven {', '.join(doc) or '-'}"
                  + (f" | {hidden} weak link{'s' if hidden != 1 else ''} hidden" if hidden else ""))
    mins = (time.time() - t0) / 60
    print(f"Done in {mins:.0f} min: {n_ok} researched, {n_err} failed. Estimated cost about ${n_ok * 0.05:.2f} of Claude "
          f"and {n_ok * (config.SOCIAL_PAGES + 1)} Scrape Creators credits at most. Restart or refresh the desk to see them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
