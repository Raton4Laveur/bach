"""
Removes NON-English citations (keeps everything else). Fast AND accurate.

Requirements: pip install pandas fasttext-wheel lingua-language-detector tqdm
"""
import os
import re
from multiprocessing import Pool
from pathlib import Path

import pandas as pd
from tqdm import tqdm

# ============================ CONFIG ==========================================
INPUT_FOLDER = Path(r"C:\Users\leone\Desktop\_UNI\AUFBAU_KEK\_BACHELORARBEIT\01_scraper\01_search")
SCRIPT_DIR = Path(__file__).resolve().parent
FT_MODEL_PATH = SCRIPT_DIR / "lid.176.bin"
OUT_KEPT = SCRIPT_DIR / "english_citations.csv"
OUT_DROPPED = SCRIPT_DIR / "non_english_citations_AUDIT.csv"

CHUNK_SIZE = 200_000
TASK_SIZE = 5_000
WORKERS = max(1, (os.cpu_count() or 4) - 2)  # lower this if RAM is tight

MAX_CHARS = 600               # chars of each field sent to fastText
LINGUA_CHARS = 500            # chars sent to Lingua (borderline cases only)
MIN_ANY_CHARS = 10            # minimum chars to bother judging
CAPS_RATIO = 0.50             # field with > this share of uppercase letters gets lowercased
DROP_IF_ANY_FIELD_NON_ENGLISH = True   # False: drop only if ALL judged fields are non-English
# ==============================================================================

# HTML tags, URLs/emails/DOIs, copyright & publisher boilerplate (always English, misleading)
_NOISE = re.compile(
    r"<[^>]+>|https?://\S+|www\.\S+|\S+@\S+|doi:\s*\S+"
    r"|©[^.]*\.?|\(c\)\s*\d{4}[^.]*\.?|copyright\s+\d{4}[^.]*\.?"
    r"|all rights reserved\.?|published by[^.]*\.?|\[?article in [a-z]+\]?",
    re.I,
)

# Comprehensive foreign diacritics & extended Latin characters 
_FOREIGN_ACCENTS = re.compile(r"[àäüöéèãîâêÿĀžŁłŚśŹźŃńĆćĐđŠšŽžČčĄąĘęĮįŲūŪ]")

_ft = None
_lingua = None
_ENGLISH = None


def _init_worker():
    global _ft
    import fasttext

    _ft = fasttext.load_model(str(FT_MODEL_PATH))


def _get_lingua():
    global _lingua, _ENGLISH
    if _lingua is None:
        from lingua import Language, LanguageDetectorBuilder
        _ENGLISH = Language.ENGLISH
        _lingua = LanguageDetectorBuilder.from_all_languages().build()
    return _lingua


def _normalize(text: str) -> str:
    text = _NOISE.sub(" ", text[: MAX_CHARS + 400])
    text = " ".join(text.split())[:MAX_CHARS]
    letters = [c for c in text if c.isalpha()]
    if len(letters) >= 8 and sum(map(str.isupper, letters)) / len(letters) > CAPS_RATIO:
        text = text.lower()           # fixes CAPS LOCK titles/abstracts
    return text


def _field_verdict(raw: str):
    """Returns (is_non_english, lang, p_english)."""
    if not raw or not isinstance(raw, str):
        return False, "", 1.0

    text = _normalize(raw)
    if len(text) < MIN_ANY_CHARS:
        return False, "", 1.0

    # 0. Foreign Accent / Diacritic Fast Guard
    if _FOREIGN_ACCENTS.search(raw) or _FOREIGN_ACCENTS.search(text):
        return True, "foreign_accent", 0.0

    labels, probs = _ft.predict(text, k=5)
    p_en, top_lang, top_p = 0.0, "", 0.0
    for label, p in zip(labels, probs):
        lang = label.replace("__label__", "")
        if lang in ("en", "sco"):      # fastText often confuses English with Scots
            p_en += p
        if p > top_p:
            top_p, top_lang = p, lang

    # Fast path 1: Clearly English according to fastText
    if p_en >= 0.70:
        return False, "en", p_en

    # Fast path 2: Clearly foreign according to fastText with very low English probability
    if top_lang != "en" and top_p >= 0.80 and p_en < 0.20:
        return True, top_lang, p_en

    # Borderline cases: Let Lingua decide with high precision
    lg = _get_lingua().detect_language_of(text[:LINGUA_CHARS])
    if lg is not None and lg != _ENGLISH:
        return True, lg.iso_code_639_1.name.lower(), p_en

    # If Lingua is English or returns None, check fastText confidence
    if p_en >= 0.60:
        return False, "en", p_en
    return True, top_lang if top_lang else "unknown", p_en


def _find_columns(df_columns):
    """Dynamically locates title and abstract columns regardless of naming convention."""
    cols_lower = {c.lower().strip(): c for c in df_columns}
    
    title_candidates = ["title", "ti", "article title", "document title", "paper title", "item title"]
    abstract_candidates = ["abstract", "ab", "summary", "description", "text", "notes"]

    tcol = next((cols_lower[k] for k in title_candidates if k in cols_lower), None)
    acol = next((cols_lower[k] for k in abstract_candidates if k in cols_lower), None)

    if not tcol and len(df_columns) > 0:
        tcol = df_columns[0]
    if not acol and len(df_columns) > 1:
        acol = df_columns[1]

    return tcol, acol


def _judge_batch(rows):
    out = []
    for title, abstract in rows:
        t_verdict = _field_verdict(title)
        a_verdict = _field_verdict(abstract)

        verdicts = [v for v in (t_verdict, a_verdict) if v[1] != "" or v[0]]
        if not verdicts:
            out.append((False, "", 1.0))
            continue

        non_en = [v for v in verdicts if v[0]]
        drop = bool(non_en) if DROP_IF_ANY_FIELD_NON_ENGLISH else len(non_en) == len(verdicts)
        
        if drop:
            lang = non_en[0][1] if non_en[0][1] else "unknown"
            p_en = round(non_en[0][2], 3)
            out.append((True, lang, p_en))
        else:
            out.append((False, "", 1.0))
    return out


def main():
    # Safely clear old outputs (handles Windows file locking gracefully)
    for p in (OUT_KEPT, OUT_DROPPED):
        try:
            if p.exists():
                p.unlink()
        except PermissionError:
            print(f"\n[ERROR] Could not delete '{p.name}'. Please close the file tab if it is open in VS Code or another program and re-run.")
            return

    csv_files = sorted(INPUT_FOLDER.glob("*.csv"))
    print(f"{len(csv_files)} CSV files, {WORKERS} workers\n")
    kept_total = dropped_total = 0
    first_kept = first_dropped = True

    with Pool(WORKERS, initializer=_init_worker) as pool:
        for file_path in csv_files:
            fk = fd = 0
            with tqdm(desc=file_path.name[:30], unit="rows", ncols=100) as pbar:
                for chunk in pd.read_csv(
                    file_path, chunksize=CHUNK_SIZE, dtype=str, keep_default_na=False,
                    encoding_errors="replace", low_memory=False,
                ):
                    tcol, acol = _find_columns(chunk.columns)
                    if not tcol:
                        tqdm.write(f"  !! No valid columns found in {file_path.name}, skipped")
                        break

                    titles = chunk[tcol].tolist() if tcol in chunk.columns else [""] * len(chunk)
                    abstracts = chunk[acol].tolist() if acol and acol in chunk.columns else [""] * len(chunk)
                    
                    pairs = list(zip(titles, abstracts))
                    tasks = [pairs[i:i + TASK_SIZE] for i in range(0, len(pairs), TASK_SIZE)]

                    results = []
                    for r in pool.imap(_judge_batch, tasks):
                        results.extend(r)

                    drop_mask = pd.Series([r[0] for r in results], index=chunk.index)
                    kept = chunk[~drop_mask]
                    kept.to_csv(OUT_KEPT, mode="a", index=False, header=first_kept)
                    first_kept = False

                    if drop_mask.any():
                        idx = drop_mask.to_numpy().nonzero()[0]
                        pd.DataFrame({
                            "source_file": file_path.name,
                            "title": [titles[i][:200] for i in idx],
                            "abstract": [abstracts[i][:200] for i in idx],
                            "detected_lang": [results[i][1] for i in idx],
                            "p_english": [results[i][2] for i in idx],
                        }).to_csv(OUT_DROPPED, mode="a", index=False, header=first_dropped)
                        first_dropped = False

                    fk += len(kept)
                    fd += int(drop_mask.sum())
                    pbar.update(len(chunk))
                    pbar.set_postfix(kept=f"{fk:,}", dropped=f"{fd:,}")
            kept_total += fk
            dropped_total += fd

    print(f"\nKept    : {kept_total:,} -> {OUT_KEPT}")
    print(f"Dropped : {dropped_total:,} -> {OUT_DROPPED} (audit this)")


if __name__ == "__main__":   # required on Windows for multiprocessing
    main()