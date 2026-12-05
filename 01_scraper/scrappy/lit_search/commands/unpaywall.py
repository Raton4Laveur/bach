import csv
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import quote

from lit_search import config
from lit_search.http import Client
from lit_search.io import write_csv
from lit_search.records import clean_doi


def run(path):
    """Add legal open-access PDF links for every DOI (run on screened/included set)."""
    config.require_email()
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    dois = sorted({clean_doi(r.get("doi")) for r in rows if r.get("doi")})
    c = Client("unpaywall", 8.0)
    print(f"Looking up {len(dois)} DOIs on Unpaywall...")

    def one(doi):
        r = c.request(
            "GET",
            f"https://api.unpaywall.org/v2/{quote(doi, safe='/')}",
            ok=(200, 404),
            params={"email": config.EMAIL},
        )
        if r.status_code == 404:
            return doi, {}
        j = r.json()
        loc = j.get("best_oa_location") or {}
        return doi, {
            "is_oa": j.get("is_oa"),
            "oa_status": j.get("oa_status"),
            "unpaywall_pdf_url": loc.get("url_for_pdf") or "",
            "unpaywall_landing_url": loc.get("url") or "",
            "unpaywall_license": loc.get("license") or "",
        }

    info = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for i, f in enumerate(as_completed([pool.submit(one, d) for d in dois]), 1):
            doi, d = f.result()
            info[doi] = d
            if i % 200 == 0:
                print(f"  {i}/{len(dois)}")

    extra = [
        "is_oa",
        "oa_status",
        "unpaywall_pdf_url",
        "unpaywall_landing_url",
        "unpaywall_license",
    ]
    for r in rows:
        r.update({k: "" for k in extra})
        r.update(info.get(clean_doi(r.get("doi")), {}))
    out = Path(path).with_name(Path(path).stem + "_oa.csv")
    write_csv(out, rows, list(rows[0].keys()))
    n_pdf = sum(1 for r in rows if r["unpaywall_pdf_url"])
    print(f"Saved {out}  ({n_pdf} of {len(rows)} rows have an OA PDF link)")
