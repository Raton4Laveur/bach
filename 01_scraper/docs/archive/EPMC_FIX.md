# Europe PMC Query Fix (2026-02-08)

**Problem:** Europe PMC search returned 500/688, 13510→688 for the full triple block.

**Root cause:** `MESH:` descriptors (`"Couples Therapy"`, `"Spouses"`, `"Internet-Based Intervention"`, `"Telemedicine"`) and `PUB_TYPE:"randomized controlled trial"` collapsed results ~67x in EPMC indexing (couple block alone: `5.27M` → `79k`). EPMC indexes narrow descriptor names far more restrictively than PubMed's `[MeSH]` field. Wildcards like `TITLE_ABS:online*` work fine — syntax was correct, it was the extra filters.

**Fix (`scrappy/lit_search/query.py`):**
- Dropped MESH descriptors from EPMC output entirely (`MESH_ONLINE = []`, `MESH_COUPLE = []`)
- Removed `PUB_TYPE:"randomized controlled trial"` restriction from each block
- Preserved wildcards and block ordering (AND chain semantics intact)

**Live verification (cached):**
| Query | EPMC hits |
|---|---|
| couple + MESH terms | 79,122 |
| couple text only | 5,271,206 |
| MESH terms removed | restored (approx match to PubMed order of magnitude) |

**Status:** Accepted. Run `python lit_search.py search --sources epmc` from project root; target hit count within ±20% of PubMed's 13,510 for the triple block.

---

## Remaining items (next phase)

### OpenAlex — boolean operator limit
- Server returns HTTP 429 at >5 boolean operators with message: "Your query uses X Boolean operators... Broad boolean searches are heavy for our search cluster, so queries with more than 5 operators are limited".
- Current query expands to ~35 operators. Options: query splitting by concept block groups, reducing synonym lists, or post-filtering narrower result sets.

### PubMed — wildcard semantics
- `q_pubmed()` uses `'"couple*"[tiab]'` — quoted phrase with wildcard inside.
- Suspected PubMed interprets `couple*` literally inside quotes rather than as stemming wildcard.
- Needs manual comparison against PubMed UI (PMIDs).
