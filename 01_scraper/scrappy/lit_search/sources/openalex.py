import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from lit_search import config
from lit_search.http import Client, Skip, log
from lit_search.query import q_openalex
from lit_search.records import blank, clean_doi

OA_SELECT = (
    "id,doi,title,publication_year,abstract_inverted_index,authorships,"
    "primary_location,ids,type,open_access,language"
)


def abstract_from_inverted(inv):
    if not inv:
        return ""
    pos = {i: w for w, idxs in inv.items() for i in idxs}
    return " ".join(pos[i] for i in sorted(pos))


def parse_openalex(w):
    ids = w.get("ids") or {}
    pm = re.search(r"(\d+)$", ids.get("pmid") or "")
    pmc = re.search(r"(PMC\d+)$", ids.get("pmcid") or "")
    src = (w.get("primary_location") or {}).get("source") or {}
    return blank(
        source="openalex",
        source_id=f"openalex:{(w.get('id') or '').rsplit('/', 1)[-1]}",
        pmid=pm.group(1) if pm else "",
        pmcid=pmc.group(1) if pmc else "",
        doi=clean_doi(w.get("doi")),
        title=w.get("title"),
        abstract=abstract_from_inverted(w.get("abstract_inverted_index")),
        journal=src.get("display_name"),
        year=w.get("publication_year"),
        authors="; ".join(
            (a.get("author") or {}).get("display_name", "") for a in w.get("authorships", [])
        ),
        pub_types=w.get("type"),
        oa_pdf_url=(w.get("open_access") or {}).get("oa_url"),
        # passed through as data (OpenAlex detects it automatically); v3 never filters on it
        language=w.get("language"),
    )


def search_openalex():
    if not config.OPENALEX_KEY:
        raise Skip(
            "no OPENALEX_API_KEY (free at openalex.org/settings/api; "
            "without a key you only get 100 credits/day)"
        )
    query = q_openalex()
    # NOTE: OpenAlex rate-limits queries with more than 5 boolean operators (HTTP 429). The
    # rewritten query still has ~45, so this adapter is slow and is no longer a default search
    # source (plan T08): use `enrich` and `citations` for OpenAlex. It stays for `--sources openalex`.
    c = Client(
        "openalex",
        config.OA_RATE,
        headers={"Authorization": f"Bearer {config.OPENALEX_KEY}"},
    )
    url = "https://api.openalex.org/works"
    base = f"title_and_abstract.search:{query}"
    if config.OPENALEX_RESTRICT:
        base += "," + config.OPENALEX_FIELD_FILTER

    # Always defined (v1 had these two lines inside the `if` above: NameError without restriction)
    remaining, search_cost = None, 0.001
    try:
        # never cached: the budget changes with every call
        rl = c.request("GET", "https://api.openalex.org/rate-limit", cache=False).json().get("rate_limit", {})
        remaining = rl.get("daily_remaining_usd")
        search_cost = (rl.get("endpoint_costs_usd") or {}).get("search", search_cost)
        log(
            "openalex",
            f"budget left ${remaining} of ${rl.get('daily_budget_usd')}, "
            f"search call costs ${search_cost}, resets {rl.get('resets_at')}",
        )
    except Exception as e:
        log("openalex", f"(could not read /rate-limit: {str(e)[:120]})")

    if remaining is not None and float(remaining) < 4 * search_cost:
        from lit_search.http import Defer

        raise Defer(f"OpenAlex daily budget used up (${remaining} left), it resets {rl.get('resets_at', 'at midnight UTC')}")

    j = c.request("GET", url, params={"filter": base, "group_by": "publication_year"}).json()
    total = j["meta"]["count"]
    years = sorted(
        (
            (int(g["key"]), g["count"])
            for g in j.get("group_by", [])
            if str(g.get("key", "")).isdigit() and g.get("count")
        ),
        key=lambda x: -x[1],
    )

    per_page = 100
    try:
        probe = c.request(
            "GET", url, params={"filter": base, "per_page": 200, "select": "id"}
        ).json()
        if len(probe.get("results", [])) > 100:
            per_page = 200
    except Exception:
        pass

    pages_est = sum(-(-n // per_page) for _, n in years)
    est_cost = pages_est * search_cost
    log(
        "openalex",
        f"{total} hits in {len(years)} year slices"
        f"{' (health/psychology fields only)' if config.OPENALEX_RESTRICT else ''}; "
        f"~{pages_est} pages at {per_page}/page = ~${est_cost:.2f}",
    )
    # Budget-aware batching (v3.3): instead of skipping everything when the estimate exceeds today's budget,
    # download the year slices that FIT, keep them in the resume ledger, and finish the rest after the reset.
    from lit_search import ledger as _ledger

    cur = _ledger.current()
    led, bkey = cur if cur else (None, None)
    reserve = 3 * search_cost  # a few calls stay in hand for the rate-limit and probe calls
    todo, deferred, spent, already = [], [], 0.0, 0
    for y, n in years:
        ukey = f"{bkey}|{y}" if led else None
        if led and led.done(ukey):
            already += 1  # downloaded in an earlier run
            continue
        cost = -(-n // per_page) * search_cost
        if remaining is not None and spent + cost > float(remaining) - reserve:
            deferred.append((y, n, cost))
            continue
        todo.append((y, ukey))
        spent += cost
    if deferred or already:
        log("openalex", f"{len(todo)} year slices now (~${spent:.2f}), {already} done earlier, {len(deferred)} deferred "
                        f"(~${sum(d[2] for d in deferred):.2f}) because of the daily budget")

    pages, plock = [0], threading.Lock()

    def fetch_year(y, ukey=None):
        params = {
            "filter": f"{base},publication_year:{y}",
            "per_page": per_page,
            "cursor": "*",
            "select": OA_SELECT,
        }
        out = []
        try:
            while True:
                j = c.request("GET", url, params=params).json()
                out += [parse_openalex(w) for w in j["results"]]
                with plock:
                    pages[0] += 1
                    if pages[0] % 25 == 0:
                        log("openalex", f"{pages[0]}/{pages_est} pages fetched")
                nxt = j["meta"].get("next_cursor")
                if not j["results"] or not nxt:
                    if led:
                        led.add(ukey, out)  # this year is finished and safe on disk
                    return y, out, None
                params["cursor"] = nxt
        except Exception as e:
            if led:
                led.add(ukey, out, mark=False)  # keep what arrived; the year is retried next time
            return y, out, str(e)[:200]

    results, failed = {}, {}
    with ThreadPoolExecutor(max_workers=config.OA_WORKERS) as pool:
        for f in as_completed([pool.submit(fetch_year, y, k) for y, k in todo]):
            y, recs, err = f.result()
            for r in recs:
                results[r["source_id"]] = r
            if err:
                failed[y] = err
                log("openalex", f"year {y} incomplete: {err}")
    in_slices = sum(n for _, n in years)
    meta = {
        "query": query,
        "filter": base,
        "hits": total,
        "retrieved": len(results),
        "hits_not_in_year_slices": total - in_slices,
        "incomplete_years": failed,
        "deferred_years": {y: n for y, n, _c in deferred},
    }
    if deferred:
        meta["resume"] = True  # combos.py keeps this batch open: run the same search again after the reset
        meta["incomplete"] = (f"daily budget: {len(deferred)} of {len(years)} year slices (~${sum(d[2] for d in deferred):.2f}) "
                              f"not downloaded yet; run the same search again after the reset")
    if failed:
        log("openalex", f"WARNING: {len(failed)} year(s) incomplete: {sorted(failed)}")
    return list(results.values()), meta

