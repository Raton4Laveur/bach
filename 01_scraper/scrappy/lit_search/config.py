import os
import sys
from pathlib import Path

# Resolved after env.bootstrap(); default assumes package layout scrappy/lit_search/
_scrappy = Path(__file__).resolve().parents[1]
PROJECT_ROOT = _scrappy.parent
SEARCH_DIR = PROJECT_ROOT / "01_search"
SCREEN_DIR = PROJECT_ROOT / "02_screen"
DOCS_DIR = PROJECT_ROOT / "docs"

# Credentials / identity: read from the environment (.env), never hard-coded.
# EMAIL is sent to NCBI, Crossref and Unpaywall ("polite pool"). No default on purpose.
EMAIL = None
TOOL = "couple_intervention_metaanalysis"
NCBI_KEY = None
OPENALEX_KEY = None


_warned_email = False
# Full URL of the OpenAIRE research-products endpoint. None = OPENAIRE_BASE + "/research-products".
# Override with OPENAIRE_PRODUCTS_URL in .env if `python run.py keys --live` shows another path works.
OPENAIRE_PRODUCTS_URL = None


def refresh_from_env():
    """(Re)read identity and keys from os.environ. Called by the CLI after .env is loaded."""
    global EMAIL, NCBI_KEY, OPENALEX_KEY, OPENAIRE_PRODUCTS_URL, _warned_email
    OPENAIRE_PRODUCTS_URL = (os.environ.get("OPENAIRE_PRODUCTS_URL") or "").strip() or None
    EMAIL = (os.environ.get("CONTACT_EMAIL") or "").strip() or None
    if not EMAIL and (os.environ.get("EMAIL") or "").strip():
        # v1 used a plain EMAIL= line in .env; keep working but nag once.
        EMAIL = os.environ["EMAIL"].strip()
        if not _warned_email:
            _warned_email = True
            print("NOTE: rename EMAIL= to CONTACT_EMAIL= in .env (EMAIL is accepted for now).", file=sys.stderr)
    NCBI_KEY = (os.environ.get("NCBI_API_KEY") or "").strip() or None
    OPENALEX_KEY = (os.environ.get("OPENALEX_API_KEY") or "").strip() or None


def require_email():
    """Stop with a clear message if no contact address is configured."""
    if not EMAIL:
        raise SystemExit(
            "CONTACT_EMAIL is not set. Add a line  CONTACT_EMAIL=you@university.ch  to .env "
            "(it is sent to NCBI, Crossref and Unpaywall so they can contact you instead of "
            "blocking you). No default is built in."
        )
    return EMAIL


refresh_from_env()

# Every adapter that `search --sources` can run, and the ones that run by default.
# OpenAlex is an enrichment / citation source after the query rewrite (plan T08): it is no
# longer a default search source, but `--sources openalex` still works.
ALL_SOURCES = ("pubmed", "epmc", "openalex", "doaj", "openaire", "osf", "scopus", "ctgov")
# Order = importance for THIS topic (psychological + medical papers). Curated bibliographic
# databases first; OpenAlex runs by default but LAST: its coverage of known studies is very high
# (97-98 % in published checks) but searching it with Boolean queries retrieves few of them
# (19 % in one 860-study check) and returns much noise, so it supplements rather than leads.
# See docs/DECISIONS.md (2026-11-10).
DEFAULT_SOURCES = ("pubmed", "scopus", "epmc", "openaire", "doaj", "osf", "ctgov", "openalex")
# Databases without an API: exported from the platform and loaded with `import`.
# PsycINFO, Embase, CINAHL and CENTRAL are the core of this topic's literature (couple-intervention
# reviews search them almost without exception); the API sources above cannot replace them.
# ICTRP (WHO trial portal) has no open API: results are exported from the portal as XML/CSV.
MANUAL_SOURCES = ("psycinfo", "embase", "cinahl", "central", "scopus", "wos", "ictrp")
# Whose field values win when records are merged (curated databases first)
PRIORITY = (
    "pubmed", "psycinfo", "embase", "cinahl", "scopus", "wos", "central",
    "epmc", "doaj", "openalex", "openaire", "osf", "ctgov", "ictrp", "citations",
)

# --- HTTP cache (plan T07) ---------------------------------------------------------------------
# Idempotent GET responses are cached on disk. The TTL is deliberately short: a systematic
# review must record the day a search was run, so stale answers must not be replayed for weeks.
CACHE_ENABLED = True
CACHE_DIR = PROJECT_ROOT / ".cache" / "http"
CACHE_TTL_HOURS = 24

# --- query planning (queryplan.py) ---------------------------------------------------------------
# Initial operator budget per source (None = send everything). OpenAIRE and DOAJ document no limit but
# reject long queries: 30 is a STARTING GUESS, the accepted size is discovered while searching and
# stored in 01_search/query_limits.json (delete that file to forget it).
# OpenAIRE's limit is KNOWN: its API answers "Too many logical operators found. Max allowed is 4".
# Only limits the servers have TOLD us belong here (OpenAIRE: "Max allowed is 3"). For every other source the
# limit is discovered: the first request is unlimited, a refusal shrinks it (probes fail in seconds), and the
# size that worked is remembered in 01_search/query_limits.json. v3.3.x guessed 30 for DOAJ and Europe PMC,
# which split a single combination into 486 and 324 requests that were probably never needed.
QUERY_BUDGET = {"openaire": 3}
MAX_BATCHES = 1000  # most requests (batches) per source and search; lowest-ranked synonyms are trimmed to fit
QUIET_BATCH_THRESHOLD = 20  # with more batches than this routine log lines are hidden
PROGRESS_EVERY = 10  # ... and one progress line is printed every this many batches
ABORT_AFTER_IDENTICAL_FAILURES = 3  # a source that fails the same way this many batches in a row is stopped
STATE_TTL_DAYS = 14  # unfinished work (ledger.py) older than this is discarded
MAX_TERMS_PER_BLOCK = 30
MIN_WILDCARD_STEM = 4  # PubMed needs at least 4 characters before a trailing *

# --- "at least k of the n blocks" (query.threshold_combos, calibrate.py) ------------------------------------
# Total citations after merging all sources are roughly this many times the PubMed count (OpenAlex,
# OpenAIRE and Scopus add non-MEDLINE works). A judgement call: raise it if your totals come out larger.
CALIBRATION_FACTOR = 8.0
MAX_COMBOS = 64  # refuse more block combinations than this (6 blocks need at most 20 for any k)

# --- automatic synonym gathering (expand.py; judgement calls, not measured) ----------------------------
EXPAND_MIN_SCORE = 0.30  # cut-off on combined = sqrt(forward x back), see expand.py. A STARTING VALUE: tune with `expand --min-score`
EXPAND_PER_SEED = 8  # synonyms / means-like words kept per seed (best combined score first)
EXPAND_MAX_FORMS = 8  # word forms kept per seed (couple -> couples)
EXPAND_MIN_FREQ = 0.1  # per million words of English: rarer candidates almost never occur in abstracts
EXPAND_MIN_FORM_FREQ = 1.0  # forms are judged by frequency (coupley, healthen, effectism are junk: frequency ~ 0)
EXPAND_MAX_FREQ = 150.0  # very common words are too generic (the round trip does most of the filtering)
EXPAND_SECOND_RUN = 6  # how many first-run candidates are expanded again (online -> electronic -> digital)
EXPAND_VALIDATE = 60  # candidates per seed that are compared back to the seed (one Datamuse call each)
EXPAND_TTL_DAYS = 60

# OpenAlex: restrict to medicine / nursing / psychology / health professions
OPENALEX_RESTRICT = True
OPENALEX_FIELD_FILTER = "topics.field.id:27|29|32|36"
OA_RATE = 4.0
OA_WORKERS = 1
OA_BATCH = 50  # DOIs / IDs per OR-filter request (enrich, citation chasing)

PM_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
PM_BATCH = 200

# --- extra API sources (DOAJ, OpenAIRE, OSF, Scopus) ---------------------------------------------
# Secrets are NOT stored here. OPENAIRE_CLIENT_ID +
# OPENAIRE_CLIENT_SECRET), OSF_TOKEN, OPENCITATIONS_TOKEN, SCOPUS_API_KEY and SCOPUS_INSTTOKEN are
# read from the environment / .env when the adapter runs.
DOAJ_BASE = "https://doaj.org/api/v4/search/articles/"
DOAJ_RATE = 1.5  # requests per second (deliberately conservative)
DOAJ_YEAR_FROM = 1950  # only used if one query has > 10,000 hits and must be sliced by year

# Current OpenAIRE Graph docs (v11.1.1, Nov 2026): .../graph/v2/researchProducts. Override with
# OPENAIRE_PRODUCTS_URL in .env if `python run.py keys --live` shows another path answers.
OPENAIRE_BASE = "https://api.openaire.eu/graph/v2"
OPENAIRE_PRODUCTS_PATH = "researchProducts"
# The documented token URL (`/oidc/token`) answers HTTP 410 Gone since OpenAIRE's login server moved
# to Keycloak (the issuer inside personal tokens is .../auth/realms/openaire). auth.token_urls()
# tries, in order: OPENAIRE_TOKEN_URL from .env, the issuer found in your own tokens, the Keycloak
# URL below, then the legacy one. UNVERIFIED: Keycloak URL is the standard path for that realm.
OPENAIRE_TOKEN_URL = "https://aai.openaire.eu/oidc/token"  # legacy
OPENAIRE_KEYCLOAK_TOKEN_URL = "https://aai.openaire.eu/auth/realms/openaire/protocol/openid-connect/token"
OPENAIRE_RATE = 1.5
OPENAIRE_ANON_BUDGET = 55  # unauthenticated limit is 60 requests/hour; keep a margin
OPENAIRE_MAX_RECORDS = 800000  # refuse to download more than this (narrow the query instead)
OPENAIRE_FOS = "03 medical and health sciences"  # optional Field-of-Science filter

OSF_BASE = "https://api.osf.io/v2"
OSF_PROVIDERS = ("psyarxiv",)  # add e.g. "socarxiv" for sociology / family-studies preprints
OSF_RATE = 1.5
OSF_ANON_BUDGET = 90  # unauthenticated limit is ~100 requests/hour

SCOPUS_BASE = "https://api.elsevier.com/content/search/scopus"  # UNVERIFIED: check dev.elsevier.com
SCOPUS_RATE = 2.0  # UNVERIFIED: Scopus quotas are per key and per week; stay conservative
SCOPUS_PAGE = 25  # UNVERIFIED: COMPLETE view returns at most 25 records per request

# ClinicalTrials.gov API v2 (public, no key; classic API retired June 2024). Max 1,000 per page.
CTGOV_BASE = "https://clinicaltrials.gov/api/v2/studies"
CTGOV_RATE = 2.0
CTGOV_PAGE = 200

DATAMUSE_BASE = "https://api.datamuse.com/words"
DATAMUSE_RATE = 4.0
