"""OpenAIRE bearer tokens and the key audit behind `python run.py keys`.

v3: the refresh-token routes are gone. The registered service (OPENAIRE_CLIENT_ID +
OPENAIRE_CLIENT_SECRET) is the way to authenticate, and the token is fetched again whenever it is
about to expire or the server rejects it (HTTP 401 or 403, which OpenAIRE uses for a bad token).
A static OPENAIRE_TOKEN is only a fallback for when no service credentials are configured.

The documented token URL (`/oidc/token`) answers HTTP 410 Gone since OpenAIRE moved to Keycloak,
so token_urls() tries several endpoints and logs why each failed.
"""

import base64
import json
import os
import time

import requests

from lit_search import config, env
from lit_search.http import log


def jwt_claims(token):
    """Claims of a JWT as a dict ({} if it is not a JWT). Decoded only, never verified."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def jwt_expiry(token):
    try:
        return float(jwt_claims(token)["exp"])
    except Exception:
        return None


def describe_expiry(exp, now=None):
    if exp is None:
        return "expiry unknown"
    left = exp - (now or time.time())
    if left <= 0:
        return f"EXPIRED {abs(left) / 3600:.1f} h ago"
    if left < 3600:
        return f"expires in {left / 60:.0f} min"
    if left < 172800:
        return f"expires in {left / 3600:.1f} h"
    return f"expires in {left / 86400:.0f} days"


def token_urls():
    """Candidate OIDC token endpoints, best first, without duplicates."""
    urls = []

    def add(u):
        u = (u or "").strip()
        if u and u not in urls:
            urls.append(u)

    add(os.environ.get("OPENAIRE_TOKEN_URL"))
    iss = str(jwt_claims((os.environ.get("OPENAIRE_TOKEN") or "").strip()).get("iss") or "").rstrip("/")
    if iss.startswith("https://"):
        add(iss + "/protocol/openid-connect/token")  # Keycloak: issuer + standard path
    add(config.OPENAIRE_KEYCLOAK_TOKEN_URL)
    add(config.OPENAIRE_TOKEN_URL)
    return urls


class TokenProvider:
    def __init__(self, name="openaire", skew=120, now=time.time):
        self.name, self.skew, self.now = name, skew, now
        self.token, self.expires, self.how = None, None, "anonymous"

    def _client_credentials(self):
        cid = (os.environ.get("OPENAIRE_CLIENT_ID") or "").strip()
        secret = (os.environ.get("OPENAIRE_CLIENT_SECRET") or "").strip()
        if not (cid and secret):
            return None
        for url in token_urls():
            try:
                r = requests.post(url, data={"grant_type": "client_credentials"}, auth=(cid, secret), timeout=60)
                if getattr(r, "status_code", 200) != 200:
                    log(self.name, f"service token request to {url} failed: HTTP {r.status_code} {str(r.text)[:120]!r}")
                    continue
                j = r.json()
                return j["access_token"], self.now() + float(j.get("expires_in") or 3600)
            except Exception as e:
                log(self.name, f"service token request to {url} failed ({str(e)[:100]})")
        return None

    def refresh(self, force=False):
        if force:  # a token pasted into .env while a long harvest runs is picked up without a restart
            env.reload(("OPENAIRE_TOKEN", "OPENAIRE_CLIENT_ID", "OPENAIRE_CLIENT_SECRET"))
        got = self._client_credentials()
        if got:
            self.token, self.expires = got
            self.how = "registered service"
            return
        static = (os.environ.get("OPENAIRE_TOKEN") or "").strip()
        if static:
            exp = jwt_expiry(static)
            self.token, self.expires = static, exp
            self.how = "personal token" if exp is None or exp > self.now() else "personal token (expired?)"
            if exp is not None and exp < self.now():
                log(self.name, f"OPENAIRE_TOKEN {describe_expiry(exp, self.now())} and the service credentials failed")
            return
        self.token, self.expires, self.how = None, None, "anonymous"

    def header(self, force=False):
        if force or self.token is None or (self.expires is not None and self.expires - self.now() <= self.skew):
            self.refresh(force=force)
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}


# --- step-by-step OpenAIRE diagnosis (`keys --live`) ------------------------------------------------
def diagnose_openaire(post=None, get=None, now=time.time):
    """Test every stage separately and return printable lines. Never includes a token or secret."""
    post, get = post or requests.post, get or requests.get
    out = []
    cid = (os.environ.get("OPENAIRE_CLIENT_ID") or "").strip()
    secret = (os.environ.get("OPENAIRE_CLIENT_SECRET") or "").strip()
    static = (os.environ.get("OPENAIRE_TOKEN") or "").strip()
    token = None
    out.append(f"1. OPENAIRE_TOKEN (optional fallback)  {describe_expiry(jwt_expiry(static), now()) if static else 'not set'}")
    urls = token_urls()
    out.append("   token endpoints tried, in order: " + " | ".join(urls))
    if cid and secret:
        for u in urls:
            label = f"2. client credentials @ {u.split('//')[1][:44]}"
            try:
                r = post(u, data={"grant_type": "client_credentials"}, auth=(cid, secret), timeout=60)
            except Exception as e:
                out.append(f"{label} request error: {type(e).__name__}: {str(e)[:120]}")
                continue
            if r.status_code == 200:
                j = r.json()
                out.append(f"{label} OK: got a token, expires_in={j.get('expires_in', '?')}")
                token = token or j.get("access_token")
            else:
                out.append(f"{label} FAILED: HTTP {r.status_code} {r.text[:160]!r}")
    else:
        out.append("2. client credentials  not configured (OPENAIRE_CLIENT_ID / OPENAIRE_CLIENT_SECRET)")
    use = token or static
    out.append(f"3. token used for the API probes: {'a fresh service token' if token else ('OPENAIRE_TOKEN' if use else 'none (anonymous)')}")
    products = config.OPENAIRE_PRODUCTS_URL or f"{config.OPENAIRE_BASE}/{config.OPENAIRE_PRODUCTS_PATH}"
    cands = []
    for u in (products, "https://api.openaire.eu/graph/v2/researchProducts", "https://api.openaire.eu/graph/v1/researchProducts",
              "https://api.openaire.eu/graph/v3/research-products"):
        if u not in cands:
            cands.append(u)
    headers = {"Authorization": f"Bearer {use}"} if use else {}
    for u in cands:
        try:
            r = get(u, params={"search": "couple therapy", "type": "publication", "pageSize": 1}, headers=headers, timeout=60)
            if r.status_code == 200:
                try:
                    n = (r.json().get("header") or {}).get("numFound", "?")
                except Exception:
                    n = "?"
                out.append(f"4. API {u}\n       HTTP 200, numFound={n}")
            else:
                out.append(f"4. API {u}\n       HTTP {r.status_code} {r.text[:160]!r}")
        except Exception as e:
            out.append(f"4. API {u}\n       request error: {type(e).__name__}: {str(e)[:120]}")
    out.append("If one URL answers 200 and it is not the first, put it in .env as OPENAIRE_PRODUCTS_URL=<that url>.")
    return out


# --- key audit (offline by default) --------------------------------------------------------------------
KEYS = [
    ("CONTACT_EMAIL", "NCBI, Crossref, Unpaywall", "required"),
    ("NCBI_API_KEY", "PubMed (faster limits)", "recommended"),
    ("OPENALEX_API_KEY", "OpenAlex (search, enrich, citations)", "required for OpenAlex"),
    ("OPENAIRE_CLIENT_ID", "OpenAIRE (registered service)", "required for OpenAIRE"),
    ("OPENAIRE_CLIENT_SECRET", "OpenAIRE (registered service)", "required for OpenAIRE"),
    ("OPENAIRE_TOKEN", "OpenAIRE (fallback only, expires ~10 min)", "optional"),
    ("OSF_TOKEN", "OSF / PsyArXiv", "needed for a full run"),
    ("OPENCITATIONS_TOKEN", "OpenCitations", "optional"),
    ("SCOPUS_API_KEY", "Scopus API", "needed for scopus"),
    ("SCOPUS_INSTTOKEN", "Scopus API off campus", "optional"),
    ("WOS_API_KEY", "Web of Science API", "not available (portal automation instead)"),
    ("PSYCINFO_START_URL", "portal automation", "needed for psycinfo portal"),
    ("EMBASE_START_URL", "portal automation", "optional"),
    ("CINAHL_START_URL", "portal automation", "optional"),
    ("CENTRAL_START_URL", "portal automation", "optional"),
    ("WOS_START_URL", "portal automation", "optional"),
    ("ICTRP_START_URL", "portal automation (default: WHO portal)", "optional"),
]


def audit(now=None):
    """[(variable, used_by, need, state)]. State says set/missing (+ expiry); values are never shown."""
    now = now or time.time()
    rows = []
    for var, used, need in KEYS:
        val = (os.environ.get(var) or "").strip()
        if var == "CONTACT_EMAIL" and not val:
            val = (os.environ.get("EMAIL") or "").strip()
            state = "set (as EMAIL, rename it)" if val else "missing"
        else:
            state = "set" if val else "missing"
        if val and var == "OPENAIRE_TOKEN":
            state += f", {describe_expiry(jwt_expiry(val), now)}"
        rows.append((var, used, need, state))
    return rows
