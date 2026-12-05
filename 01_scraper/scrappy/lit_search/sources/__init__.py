from lit_search.sources.combos import run_combos
from lit_search.sources.ctgov import search_ctgov
from lit_search.sources.doaj import search_doaj
from lit_search.sources.epmc import search_epmc
from lit_search.sources.openaire import search_openaire
from lit_search.sources.openalex import search_openalex
from lit_search.sources.osf import search_osf
from lit_search.sources.pubmed import search_pubmed
from lit_search.sources.scopus import search_scopus

_RAW = {
    "pubmed": search_pubmed,
    "epmc": search_epmc,
    "openalex": search_openalex,
    "doaj": search_doaj,
    "openaire": search_openaire,
    "osf": search_osf,
    "scopus": search_scopus,
    "ctgov": search_ctgov,
}
# OSF harvests everything and filters locally, so it applies "at least k blocks" itself, in one pass
NATIVE_THRESHOLD = {"osf"}


def _wrap(name, fn):
    def run():
        return run_combos(name, fn)

    run.__name__ = f"search_{name}_combinations"
    return run


ADAPTERS = {name: (fn if name in NATIVE_THRESHOLD else _wrap(name, fn)) for name, fn in _RAW.items()}

__all__ = ["ADAPTERS", "run_combos"] + [f"search_{n}" for n in _RAW]
