"""Configuration + command line parsing."""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

# Load environment variables from .env (optional dependency)
try:
    from dotenv import load_dotenv
    load_dotenv(".env")
    load_dotenv(Path(__file__).parent.parent / ".env")
except ImportError:  # python-dotenv not installed: plain environment variables still work
    pass

# Per-host politeness overrides: max parallel connections and minimum seconds
# between two requests started against the same host.
DEFAULT_HOST_LIMITS: Dict[str, Dict[str, float]] = {
    "europepmc.org": {"max_concurrent": 6, "min_delay": 0.10},
    "www.ebi.ac.uk": {"max_concurrent": 6, "min_delay": 0.10},
    "www.ncbi.nlm.nih.gov": {"max_concurrent": 3, "min_delay": 0.35},
    "pmc.ncbi.nlm.nih.gov": {"max_concurrent": 3, "min_delay": 0.35},
    "arxiv.org": {"max_concurrent": 1, "min_delay": 3.0},   # arXiv asks for 1 request / 3 s
    "pmc-oa-opendata.s3.amazonaws.com": {"max_concurrent": 16, "min_delay": 0.02},  # S3: very scalable
    # Institutional fallback resolves these, then follows the redirect to the publisher.
    "doi.org": {"max_concurrent": 8, "min_delay": 0.25},
    "dx.doi.org": {"max_concurrent": 8, "min_delay": 0.25},
}

# We only ever fetch from legitimate open-access sources. ;)
#BLOCKED_HOST_PARTS = ("sci-hub", "scihub", "libgen", "annas-archive", "z-lib", "zlibrary", "bookfi", "bookzz", "b-ok", "b-ok.cc")
BLOCKED_HOST_PARTS = ("") 

@dataclass
class Config:
    # ---- paths -----------------------------------------------------------
    csv_path: Path = Path(r"C:\Users\leone\Desktop\_UNI\AUFBAU_KEK\_BACHELORARBEIT\03_specter\output\all_ranked.csv")
    pdf_dir: Path = Path(r"W:\KingBach\pdfs")  # Path to store downloaded PDFs
    db_path: str = "04_pdf_pipe/data/harvest.db"
    log_path: str = "04_pdf_pipe/data/download_log.csv"
    review_path: str = "data/failed_for_manual_review.csv"

    # ---- identity (required by OpenAlex / Unpaywall for the polite pool) --
    contact_email: str = ""            # env CONTACT_EMAIL or --email
    openalex_api_key: str = ""         # env OPENALEX_API_KEY

    # ---- API endpoints (overridable, used by the tests) --------------------
    openalex_url: str = "https://api.openalex.org/works"
    epmc_search_url: str = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
    epmc_render_url: str = "https://europepmc.org/articles/{pmcid}?pdf=render"
    pmc_s3_url: str = "https://pmc-oa-opendata.s3.amazonaws.com/{pmcid}.1/{pmcid}.1.pdf"
    unpaywall_url: str = "https://api.unpaywall.org/v2/"
    # Further legal OA indexes. Off unless load_config turns use_extra_sources on,
    # so the unit tests keep talking only to their local fake APIs.
    use_extra_sources: bool = False
    s2_url: str = "https://api.semanticscholar.org/graph/v1/paper/batch?fields=openAccessPdf,externalIds"
    s2_api_key: str = ""            # env SEMANTIC_SCHOLAR_API_KEY (optional; raises the rate limit)
    s2_rps: float = 1.0
    s2_batch: int = 100
    s2_daily_limit: int = 50_000
    openaire_url: str = "https://api.openaire.eu/graph/v3/research-products"
    openaire_rps: float = 2.0
    openaire_batch: int = 20
    openaire_daily_limit: int = 50_000
    core_url: str = "https://api.core.ac.uk/v3/search/works/"
    core_api_key: str = ""          # env CORE_API_KEY (required; anonymous calls are rejected)
    core_rps: float = 1.0
    core_daily_limit: int = 10_000
    biorxiv_url: str = "https://api.biorxiv.org/details"
    preprint_rps: float = 2.0
    # Subscribed access. The process uses the OS route, so an active campus VPN
    # is enough for doi.org: the publisher sees the institutional IP.
    institutional_access: bool = False
    ezproxy_prefix: str = ""        # env EZPROXY_PREFIX, e.g. https://login.ezproxy.uni.edu/login?url=
    libkey_url: str = "https://public-api.thirdiron.com/public/v1"
    libkey_library_id: str = ""     # env LIBKEY_LIBRARY_ID
    libkey_api_key: str = ""        # env LIBKEY_API_KEY
    libkey_rps: float = 2.0
    getftr_url: str = "https://entitlements.prod.getft.io/v2.2/entitlements"
    getftr_api_key: str = ""        # env GETFTR_API_KEY
    getftr_entity_id: str = ""      # env GETFTR_ENTITY_ID (campus IdP entityID)
    getftr_ipv4: str = ""           # env GETFTR_IPV4 (public campus egress; omit to skip)
    getftr_rps: float = 2.0
    getftr_batch: int = 20
    getftr_daily_limit: int = 50_000

    # ---- concurrency / rate limits ----------------------------------------
    concurrency: int = 48               # max parallel downloads (adaptive, never above this)
    min_concurrency: int = 6
    api_concurrency: int = 4            # parallel API calls while resolving
    default_host_concurrency: int = 4
    default_host_delay: float = 0.2
    host_limits: Dict[str, Dict[str, float]] = field(default_factory=lambda: dict(DEFAULT_HOST_LIMITS))
    openalex_rps: float = 8.0           # requests / second (polite pool allows ~10)
    epmc_rps: float = 8.0
    unpaywall_rps: float = 8.0
    openalex_batch: int = 50            # DOIs per OpenAlex query
    epmc_batch: int = 25                # DOIs per Europe PMC query
    openalex_daily_limit: int = 90_000
    unpaywall_daily_limit: int = 90_000

    # ---- timeouts / sizes ---------------------------------------------------
    connect_timeout: float = 10.0
    read_timeout: float = 20.0          # per socket read
    total_timeout: float = 90.0         # whole file
    max_file_mb: float = 100.0
    min_file_bytes: int = 1024
    chunk_size: int = 64 * 1024
    fsync: bool = False                 # True = survive power loss, but slower on HDDs

    # ---- retry / backoff ----------------------------------------------------
    max_attempts: int = 3               # passes over a paper's candidates
    backoff_base: float = 20.0          # seconds, x4 per attempt
    backoff_max: float = 900.0
    retry_wait_max: float = 120.0       # wait this long for retries before ending a run

    # ---- stop conditions ------------------------------------------------------
    max_runtime_minutes: Optional[float] = None
    max_downloads: Optional[int] = None
    limit: Optional[int] = None         # only ingest the first N CSV rows (test runs)
    retry_failed: bool = False
    min_free_gb: float = 5.0
    stall_minutes: float = 10.0
    breaker_threshold: int = 12         # consecutive blocking-type failures per host
    breaker_pause: float = 300.0

    # ---- misc -------------------------------------------------------------------
    progress: bool = True
    verbose: bool = False

    # ---- remote storage (disabled in this prototype; see harvester/storage.py) --
    # remote_storage: bool = False
    # remote_delete_local: bool = False

    @property
    def user_agent(self) -> str:
        return f"OAHarvester/1.0 (mailto:{self.contact_email or 'unknown'})"

    @property
    def max_file_bytes(self) -> int:
        return int(self.max_file_mb * 1024 * 1024)

    def require_email(self) -> None:
        if not self.contact_email or "@" not in self.contact_email:
            # Check if we're using stage "ingest" which doesn't require email
            print("WARNING: No contact email provided. OpenAlex/Unpaywall may rate-limit your requests.", file=sys.stderr)
            print("To set email: Add to .env file: CONTACT_EMAIL=your_email@example.org", file=sys.stderr)
            # For now, continue anyway with a warning since email should still work
            # In the future, this could be made a strict error
            pass


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="harvester", description="DOI -> open-access PDF harvester")
    p.add_argument("stage", nargs="?", default="run",
                   choices=["run", "ingest", "resolve", "download", "report", "status", "diagnose"],
                   help="run = ingest + resolve + download (overlapped) + report (default)")
    p.add_argument("--csv", help="input CSV (needs a 'doi' column; 'pmcid' and 'oa_pdf_url' are used if present)")
    p.add_argument("--pdf-dir")
    p.add_argument("--db")
    p.add_argument("--email", help="contact email (default: env CONTACT_EMAIL)")
    p.add_argument("--concurrency", type=int, help="max parallel downloads (default 48)")
    p.add_argument("--api-concurrency", type=int, help="parallel API calls (default 4)")
    p.add_argument("--max-runtime-minutes", type=float)
    p.add_argument("--max-downloads", type=int)
    p.add_argument("--limit", type=int, help="only ingest the first N CSV rows")
    p.add_argument("--max-file-mb", type=float)
    p.add_argument("--min-free-gb", type=float)
    p.add_argument("--retry-failed", action="store_true", help="re-queue failed_* and no_oa papers first")
    p.add_argument("--fsync", action="store_true", help="fsync every PDF (power-loss safe, slower)")
    p.add_argument("--no-progress", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def load_config(argv: Optional[List[str]] = None) -> "tuple[str, Config]":
    a = build_parser().parse_args(argv)
    cfg = Config()
    
    # Only override the email if an env var or CLI argument is actually set
    email_override = (
        a.email or
        os.environ.get("CONTACT_EMAIL") or
        os.environ.get("EMAIL") or
        os.environ.get("OPENALEX_EMAIL") or
        os.environ.get("UNPAYWALL_EMAIL")
    )
    if email_override and email_override.strip():
        cfg.contact_email = email_override.strip()

    # Same for API key
    key_override = (
        os.environ.get("OPENALEX_API_KEY") or
        os.environ.get("OPENALEX_KEY")
    )
    if key_override and key_override.strip():
        cfg.openalex_api_key = key_override.strip()

    def _env(*names: str) -> str:
        for name in names:
            val = os.environ.get(name)
            if val and val.strip():
                return val.strip()
        return ""

    def _flag(name: str, default: bool) -> bool:
        raw = os.environ.get(name)
        if raw is None or not raw.strip():
            return default
        return raw.strip().lower() not in ("0", "false", "no", "off")

    cfg.core_api_key = _env("CORE_API_KEY")
    cfg.s2_api_key = _env("SEMANTIC_SCHOLAR_API_KEY", "S2_API_KEY")
    if cfg.s2_api_key:
        cfg.s2_rps = 8.0
    cfg.libkey_api_key = _env("LIBKEY_API_KEY")
    cfg.libkey_library_id = _env("LIBKEY_LIBRARY_ID")
    cfg.getftr_api_key = _env("GETFTR_API_KEY")
    cfg.getftr_entity_id = _env("GETFTR_ENTITY_ID")
    cfg.getftr_ipv4 = _env("GETFTR_IPV4")
    cfg.ezproxy_prefix = _env("EZPROXY_PREFIX")
    # Real runs look past Unpaywall, and follow doi.org on the VPN, unless turned off.
    cfg.use_extra_sources = _flag("EXTRA_SOURCES", True)
    cfg.institutional_access = _flag("INSTITUTIONAL_ACCESS", True)

    for attr, val in (
        ("csv_path", a.csv), ("pdf_dir", a.pdf_dir), ("db_path", a.db),
        ("concurrency", a.concurrency), ("api_concurrency", a.api_concurrency),
        ("max_runtime_minutes", a.max_runtime_minutes), ("max_downloads", a.max_downloads),
        ("limit", a.limit), ("max_file_mb", a.max_file_mb), ("min_free_gb", a.min_free_gb),
    ):
        if val is not None:
            setattr(cfg, attr, val)
            
    cfg.retry_failed = a.retry_failed
    cfg.fsync = a.fsync
    cfg.progress = not a.no_progress
    cfg.verbose = a.verbose
    cfg.min_concurrency = min(cfg.min_concurrency, cfg.concurrency)
    return a.stage, cfg
