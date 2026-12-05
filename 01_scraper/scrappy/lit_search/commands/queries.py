from lit_search import config
from lit_search.query import api_queries, manual_queries, operator_report, terms_snapshot

INTRO = (
    "Paste into each platform's advanced search. Add thesaurus headings yourself "
    "(PsycINFO Index Terms, Emtree): look them up there, they are not guessed here.\n"
    "After pasting, check the search-history echo and the hit count, and note database, "
    "date, exact query and hits for PRISMA.\n"
)
EXPORT_HELP = (
    "Export formats: RIS (PsycINFO, Embase, CENTRAL), CSV with abstracts (Scopus), tab-delimited "
    "full record (Web of Science).\nExports are capped per file, so export in slices "
    "(e.g. by publication year) and import all files together.\n"
    "WHO ICTRP: no API. Paste ictrp.txt into the portal's advanced search and use 'Export results to XML' "
    "(or CSV). If the portal rejects the long query, search the blocks separately (online AND couple, ...) "
    "and import all exports together."
)


def run():
    """Print the concept blocks translated for every database and save them as text files.

    manual databases -> scopus.txt, wos.txt, ovid.txt, ebsco_psycinfo.txt, embase_com.txt
    API sources      -> pubmed.txt, epmc.txt, doaj.txt, openaire.txt, openalex.txt
    (the API strings are the exact ones the adapters send: they belong in the PRISMA-S appendix)
    """
    out = config.SEARCH_DIR / "queries"
    out.mkdir(parents=True, exist_ok=True)
    print(f"Terms: {terms_snapshot()['status']} (seeds in search_seeds.json, synonyms gathered by `expand`)\n")
    print(INTRO)
    for fname, label, text in manual_queries():
        (out / fname).write_text(text, encoding="utf-8")
        print(f"--- {label}  [{out.name}/{fname}]")
        print(text + "\n")
    for fname, label, text in api_queries():
        (out / fname).write_text(text, encoding="utf-8")
    print(EXPORT_HELP)
    print(f"\nBoolean operators in the FIRST query each API source is sent: {operator_report()}\n"
          "(sources that refuse it get a smaller one; what is sent is recorded in search_log.json)")
    print(f"\nSaved to {out}. If you edit a query in the platform, record the edited version "
          f"with: import --query-file <file>")
