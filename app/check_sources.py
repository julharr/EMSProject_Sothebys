"""Check that each free source answers from this computer, without touching the NewsAPI quota.

    python -m app.check_sources

Each line says OK or what went wrong (HTTP status, missing key, blocked connection). Lookups here
are not cached, so the check can be rerun at any time.
"""
import requests

from . import config, edgar, enrich, met_local, museums, rtb


def _try(label, fn):
    try:
        print(f"  OK    {label}: {fn()}")
    except Exception as e:  # report every failure, keep checking the rest
        print(f"  FAIL  {label}: {museums._describe(e) if isinstance(e, requests.RequestException) else e}")


def _wiki():
    p = enrich._lookup("Alice Walton")
    if not p.get("found"):
        raise RuntimeError("answered, but found no page for Alice Walton")
    return f"found '{p['name']}'"


def _met():
    if met_local.available():
        return f"using the local Open Access copy ({len(met_local.search('Rockefeller'))} Rockefeller credit lines)"
    ids = (museums._get(museums.MET_SEARCH, q="Rockefeller") or {}).get("objectIDs") or []
    obj = museums._get(museums.MET_OBJECT + str(ids[0])) if ids else {}
    return f"search returned {len(ids)} objects; first credit line: {obj.get('creditLine') or 'n/a'}"


def _cleveland():
    rows = (museums._get(museums.CLEVELAND, credit="Leonard C. Hanna", limit=3) or {}).get("data") or []
    if not rows:
        raise RuntimeError("answered, but returned no works credited to Leonard C. Hanna")
    return f"{len(rows)} works, e.g. '{rows[0].get('creditline')}'"


def _harvard():
    if not config.HARVARD_API_KEY:
        raise RuntimeError("no HARVARD_API_KEY in .env (optional source)")
    data = museums._get(museums.HARVARD, apikey=config.HARVARD_API_KEY, q='creditline:"Winthrop"', size=1,
                        fields="title,creditline") or {}
    recs = data.get("records") or []
    return f"{(data.get('info') or {}).get('totalrecords', len(recs))} Winthrop credit lines" + \
           (f", e.g. '{recs[0].get('creditline')}'" if recs else "")


def _rtb():
    return f"{rtb.refresh_index(force=True)} billionaires in the Forbes index"


def _sec():
    if "@" not in config.CONTACT:
        print("        (set CONTACT=your email in .env; the SEC may refuse requests without one)")
    return f"{len(edgar.latest_filings(count=10))} recent Form 4 filings"


def main():
    print(f"Contact sent with requests: {config.CONTACT}")
    print("Free sources:")
    _try("Wikipedia / Wikidata", _wiki)
    _try("The Met", _met)
    _try("Cleveland Museum of Art", _cleveland)
    _try("Harvard Art Museums", _harvard)
    _try("Forbes billionaires (rtb-api)", _rtb)
    _try("SEC EDGAR", _sec)
    print(f"  --    NewsAPI: key {'set' if config.NEWSAPI_KEY else 'MISSING'} (not called here, to save your daily quota)")


if __name__ == "__main__":
    from . import db
    db.init()
    main()
