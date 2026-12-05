"""`keys`: which credentials exist and when they expire. Offline unless --live. Never prints values."""

import os

from lit_search import auth, config
from lit_search.http import Client


def _live():
    out = []
    probes = []
    if config.OPENALEX_KEY:
        probes.append(("OPENALEX_API_KEY", lambda: Client("openalex", 1, headers={"Authorization": f"Bearer {config.OPENALEX_KEY}"}).request("GET", "https://api.openalex.org/rate-limit", cache=False)))
    if os.environ.get("OSF_TOKEN"):
        probes.append(("OSF_TOKEN", lambda: Client("osf", 1, headers={"Authorization": f"Bearer {os.environ['OSF_TOKEN']}"}).request("GET", config.OSF_BASE + "/users/me/", cache=False)))
    if os.environ.get("SCOPUS_API_KEY"):
        probes.append(("SCOPUS_API_KEY", lambda: Client("scopus", 1, headers={"X-ELS-APIKey": os.environ["SCOPUS_API_KEY"], "Accept": "application/json"}).request("GET", config.SCOPUS_BASE, params={"query": "TITLE(test)", "count": 1}, cache=False)))
    for name, fn in probes:
        try:
            fn()
            out.append((name, "accepted by the server"))
        except Exception as e:
            out.append((name, f"REJECTED: {str(e)[:100]}"))
    return out


def run(live=False):
    print(f"{'variable':<26}{'status':<34}{'used for'}")
    for var, used, need, state in auth.audit():
        print(f"{var:<26}{state:<34}{used} ({need})")
    if live:
        print("\nLive checks (one cheap request each):")
        for name, res in _live():
            print(f"  {name:<22}{res}")
        print("\nOpenAIRE, step by step (no secrets are printed):")
        for line in auth.diagnose_openaire():
            print("  " + line)
    else:
        print("\nAdd --live to test the keys against the servers.")
