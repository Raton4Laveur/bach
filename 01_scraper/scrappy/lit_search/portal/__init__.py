"""Browser automation for databases without an API: record once, replay with the generated query.

Why record-and-replay: every platform's page differs per university and changes over time, so no
selector is guessed here. You do ONE manual search + export per platform while Playwright's
recorder (`playwright codegen`) writes down what you clicked; `portal run` then replays exactly
those steps with the code-generated query typed into the search box, and imports the exported files.

Rules built into the code: a VISIBLE browser; a PERSON does the login (SSO/MFA) and any captcha;
the session lives in .auth/<platform>/ (git-ignored); the replay pauses like a person between steps and
STOPS at the first block / captcha page; recordings never contain credentials (you log in BEFORE
recording, the recording starts already logged in, and a scan refuses recordings with password fields).
Check your library's licence terms for automated access first (plan D5.7).
"""

# platform -> where its query text and start URL come from
PLATFORMS = {
    "psycinfo": {"source": "psycinfo", "url_env": "PSYCINFO_START_URL", "query_file": "ebsco_psycinfo.txt"},
    "embase": {"source": "embase", "url_env": "EMBASE_START_URL", "query_file": "embase_com.txt"},
    "cinahl": {"source": "cinahl", "url_env": "CINAHL_START_URL", "query_file": "ebsco_cinahl.txt"},
    "central": {"source": "central", "url_env": "CENTRAL_START_URL", "query_file": "central.txt"},
    "wos": {"source": "wos", "url_env": "WOS_START_URL", "query_file": "wos.txt"},
    "ictrp": {"source": "ictrp", "url_env": "ICTRP_START_URL", "query_file": "ictrp.txt",
              "default_url": "https://trialsearch.who.int/"},
}
