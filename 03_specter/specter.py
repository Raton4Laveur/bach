import json
import os
import queue
import re
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from transformers import AutoTokenizer
from adapters import AutoAdapterModel
from tqdm import tqdm

# BERTopic imports
from bertopic import BERTopic
from bertopic.backend import BaseEmbedder
from umap import UMAP
from hdbscan import HDBSCAN
from bertopic.representation import KeyBERTInspired, MaximalMarginalRelevance

# =====================================================================
# CONFIG & MULTI-QUERY SETUP
# =====================================================================
BASE_DIR = Path(__file__).resolve().parent
INPUT_DIR = BASE_DIR / "input"         # Put all your CSV files here
OUTPUT_DIR = BASE_DIR / "output"
WORK_DIR = OUTPUT_DIR / "work"            # Cached embeddings (enables resume)
SCORED_DIR = OUTPUT_DIR / "scored"        # One scored CSV per input CSV
RANKED_FILE = OUTPUT_DIR / "all_ranked.csv"  # Light, globally ranked overview
TOPIC_INFO_FILE = OUTPUT_DIR / "topic_info.csv" # BERTopic summary output

# Multi-Query setup: Short phrase + your comprehensive thesis abstract/objective
SHORT_QUESTION = "Effects of online couple interventions on individual health outcomes"

LONG_QUESTION = (
    "The increasing prevalence of digital health interventions for couples has expanded "
    "access to mental health support in relationship distress, providing an important addition "
    "to traditional face-to-face counselling and couple therapy. Prior research suggests that "
    "online interventions can reduce stress, improve well-being and enhance emotional resilience. "
    "Furthermore, online couple interventions are shown to improve relationship satisfaction, "
    "couple communication, and dyadic coping. Satisfaction in close relationships is associated "
    "with well-being and various health outcomes (e.g. affective disorders, substance abuse, and wound healing). "
    "The objective of this thesis is to conduct a systematic review of the current empirical literature "
    "on the effects of online couple interventions on individual health outcomes (e.g. depression, anxiety, "
    "well-being, stress, health behaviour, physical health, and health related quality of life). The primary "
    "focus of this work lies on providing a comprehensive overview of the current state of evidence regarding "
    "the effectiveness of online couple interventions, not only on relationship functioning and satisfaction, "
    "but also on individual health outcomes of each partner. Insights into the existing body of research are "
    "intended to inform future research and promote the development and improvement of effective and low "
    "threshold online couple interventions."
)

MODEL_NAME = "allenai/specter2_base"
PAPER_ADAPTER = "allenai/specter2_proximity"      # Used for papers
QUERY_ADAPTER = "allenai/specter2_adhoc_query"    # Used for the questions
USE_QUERY_ADAPTER = True   # Falls back to the paper adapter if it can't load

SCORE_THRESHOLD = 0.75      # Filter out papers scoring at or below this threshold

MAX_LEN = 512
BATCH_SIZE = 256           # Optimized to saturate RTX 4060 Tensor Cores
CHUNK_ROWS = 50_000        # Rows per checkpoint shard
PREFETCH_DEPTH = 6

TITLE_COLS = ["title"]
ABSTRACT_COLS = ["abstract", "abstracttext", "abstract_text"]
ID_COLS = ["id", "pmid", "pmcid", "doi", "source"]  # Included in ranked file if present


# =====================================================================
# Helpers
# =====================================================================
def log(msg):
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def prefetch(gen, depth=PREFETCH_DEPTH):
    """Run a generator in a background thread (tokenization/preprocessing overlaps GPU work)."""
    q = queue.Queue(maxsize=depth)
    end = object()

    def worker():
        try:
            for item in gen:
                q.put(item)
            q.put(end)
        except BaseException as e:
            q.put(e)

    threading.Thread(target=worker, daemon=True).start()
    while True:
        item = q.get()
        if item is end:
            return
        if isinstance(item, BaseException):
            raise item
        yield item


def iter_chunks(path):
    try:
        yield from pd.read_csv(
            path, dtype=str, na_filter=False, chunksize=CHUNK_ROWS,
            encoding="utf-8-sig", encoding_errors="replace", on_bad_lines="warn",
        )
    except pd.errors.EmptyDataError:
        return


def find_col(columns, candidates):
    lower = {str(c).lower(): c for c in columns}
    for cand in candidates:
        if cand in lower:
            return lower[cand]
    return None


def build_texts(chunk, sep):
    tcol = find_col(chunk.columns, TITLE_COLS)
    acol = find_col(chunk.columns, ABSTRACT_COLS)
    empty = pd.Series("", index=chunk.index)
    title = (chunk[tcol].str.slice(0, 500).str.strip() if tcol else empty)
    abstract = (chunk[acol].str.slice(0, 4000).str.strip() if acol else empty)
    has_text = ((title != "") | (abstract != "")).to_numpy()
    return (title + sep + abstract).tolist(), has_text, tcol, acol


def safe_name(path):
    return re.sub(r"[^\w.\-]", "_", path.stem)


def shard_dir_for(path):
    return WORK_DIR / "shards" / f"{safe_name(path)}__{path.stat().st_size}"


# =====================================================================
# Custom BERTopic Backend Wrapper for SPECTER2 Encoder
# =====================================================================
class SpecterBERTopicBackend(BaseEmbedder):
    """Bridges your custom SPECTER2 Encoder into BERTopic's backend architecture."""
    def __init__(self, encoder):
        super().__init__()
        self.encoder = encoder

    def embed(self, documents, verbose=False):
        return self.encoder.encode(documents)


# =====================================================================
# Encoder (Batch-Level Progress Updates & Pipeline Optimized)
# =====================================================================
class Encoder:
    def __init__(self, tokenizer, model, device, amp_dtype, compile_model=True):
        self.tok, self.model = tokenizer, model
        self.device, self.amp_dtype = device, amp_dtype
        self.dim = model.config.hidden_size

        if compile_model:
            log("Configuring torch.compile()...")
            try:
                self.model = torch.compile(self.model, mode="default")
            except Exception as e:
                log(f"torch.compile failed ({e}), running standard mode.")

    @torch.inference_mode()
    def _forward(self, inputs):
        with torch.autocast("cuda", dtype=self.amp_dtype):
            cls = self.model(**inputs).last_hidden_state[:, 0, :]
        return torch.nn.functional.normalize(cls.float(), dim=-1).half()

    @torch.inference_mode()
    def _forward_safe(self, inputs):
        try:
            return self._forward(inputs)
        except torch.cuda.OutOfMemoryError:
            torch.cuda.empty_cache()
            n = next(iter(inputs.values())).shape[0]
            if n == 1:
                raise RuntimeError("CUDA out of memory even with a batch of 1. Lower MAX_LEN or BATCH_SIZE.")
            log(f"  CUDA OOM on batch of {n}, splitting")
            h = n // 2
            a = self._forward_safe({k: v[:h] for k, v in inputs.items()})
            b = self._forward_safe({k: v[h:] for k, v in inputs.items()})
            return torch.cat([a, b])

    @torch.inference_mode()
    def encode_batch(self, batch_texts):
        if not batch_texts:
            return np.empty((0, self.dim), dtype=np.float16)

        enc = self.tok(
            batch_texts,
            padding=True,
            truncation=True,
            max_length=MAX_LEN,
            return_tensors="pt",
            return_token_type_ids=False,
        )
        inputs = {k: v.to(self.device, non_blocking=True) for k, v in enc.items()}
        emb = self._forward_safe(inputs)
        return emb.cpu().numpy()

    @torch.inference_mode()
    def encode(self, texts):
        return self.encode_batch(texts)

    def warmup_compile(self):
        log(f"Triggering torch.compile() kernel generation for batch size {BATCH_SIZE} (First-time C++ compilation takes 1-3 minutes)...")
        done_event = threading.Event()
        error_container = []

        def worker():
            try:
                dummy_batch = ["Warmup test sentence for torch compilation."] * BATCH_SIZE
                self.encode_batch(dummy_batch)
            except Exception as e:
                error_container.append(e)
            finally:
                done_event.set()

        t = threading.Thread(target=worker, daemon=True)
        t.start()

        start_time = time.time()
        while not done_event.is_set():
            elapsed = int(time.time() - start_time)
            print(f"\r[Compiling Kernels for batch size {BATCH_SIZE}...] Elapsed: {elapsed // 60:02d}:{elapsed % 60:02d}", end="", flush=True)
            time.sleep(1)
        print()

        if error_container:
            raise error_container[0]
        log("Model compilation and warmup completed successfully!")


# =====================================================================
# Phase 1: Encode every CSV in resumable shards (Asynchronous Pipeline)
# =====================================================================
def phase1_encode(files, enc, sep, total_rows):
    with tqdm(total=total_rows, desc="Phase 1 (Encoding)", unit="rows", mininterval=1.0) as pbar:
        for path in files:
            sdir = shard_dir_for(path)
            sdir.mkdir(parents=True, exist_ok=True)
            
            for idx, chunk in enumerate(iter_chunks(path)):
                shard = sdir / f"{idx:06d}.npy"
                if shard.exists():
                    pbar.update(len(chunk))
                    continue
                
                texts, _, tcol, acol = build_texts(chunk, sep)
                if tcol is None and acol is None:
                    log(f"  WARNING: no title/abstract column in {path.name}; skipping file")
                    break
                
                n = len(texts)
                if n == 0:
                    continue
                
                lengths = np.fromiter((len(t) for t in texts), dtype=np.int64, count=n)
                order = np.argsort(-lengths, kind="stable")
                sorted_texts = [texts[i] for i in order]
                
                batches = []
                batch_indices_list = []
                for start_idx in range(0, n, BATCH_SIZE):
                    b_texts = sorted_texts[start_idx:start_idx + BATCH_SIZE]
                    b_orig_idx = order[start_idx:start_idx + len(b_texts)]
                    batches.append(b_texts)
                    batch_indices_list.append(b_orig_idx)
                
                out = torch.empty((n, enc.dim), dtype=torch.float16)
                
                def batch_generator():
                    for b_texts in batches:
                        yield b_texts
                
                batch_iter = prefetch(batch_generator(), depth=PREFETCH_DEPTH)
                
                for b_texts, b_orig_idx in zip(batch_iter, batch_indices_list):
                    emb_np = enc.encode_batch(b_texts)
                    out[b_orig_idx] = torch.from_numpy(emb_np)
                    pbar.update(len(b_texts))
                
                tmp = sdir / f"{idx:06d}.tmp.npy"
                np.save(tmp, out.numpy())
                os.replace(tmp, shard)


# =====================================================================
# Phase 2: Hybrid Multi-Query & Lexical Safety Net Scoring
# =====================================================================
def compute_lexical_safety_scores(chunk, tcol, acol):
    combined_text = (
        (chunk[tcol].astype(str) + " " if tcol else "") +
        (chunk[acol].astype(str) if acol else "")
    ).str.lower()

    has_couple = combined_text.str.contains(r"\b(?:couple|couples|partner|partners|dyadic|spouse|spouses|marriage)\b", regex=True)
    has_online = combined_text.str.contains(r"\b(?:online|digital|web|internet|telehealth|app|mobile|virtual|eHealth|mHealth)\b", regex=True)
    has_health = combined_text.str.contains(r"\b(?:health|mental|wellbeing|well-being|depression|anxiety|distress|outcome)\b", regex=True)

    safety_mask = (has_couple & has_online & has_health).astype(np.float32)
    return safety_mask


def phase2_score(files, q_emb_short, q_emb_long, sep, device, total_rows):
    SCORED_DIR.mkdir(parents=True, exist_ok=True)
    q_s = torch.from_numpy(q_emb_short).to(device).float()
    q_l = torch.from_numpy(q_emb_long).to(device).float()
    
    light_parts = []
    total_scored_rows = 0

    with tqdm(total=total_rows, desc="Phase 2 (Hybrid Scoring)", unit="rows", mininterval=1.0) as pbar:
        for fi, path in enumerate(files, 1):
            sdir = shard_dir_for(path)
            out_path = SCORED_DIR / f"{safe_name(path)}.csv"
            emb_out_path = SCORED_DIR / f"{safe_name(path)}_embeddings.npy"
            tmp_out = out_path.with_suffix(".csv.tmp")
            tmp_emb_out = SCORED_DIR / f"{safe_name(path)}_embeddings.tmp.npy"
            
            first, offset, wrote = True, 0, False
            file_filtered_embeddings = []

            for idx, chunk in enumerate(iter_chunks(path)):
                _, has_text, tcol, acol = build_texts(chunk, sep)
                chunk_len = len(chunk)
                if tcol is None and acol is None:
                    log(f"  WARNING: no title/abstract column in {path.name}; skipped")
                    break
                shard = sdir / f"{idx:06d}.npy"
                if not shard.exists():
                    raise RuntimeError(f"Missing shard {shard}. Re-run the script to finish encoding.")
                
                emb = np.load(shard)
                if emb.shape[0] != chunk_len:
                    raise RuntimeError(f"Shard {shard} has {emb.shape[0]} rows but the CSV chunk has "
                                       f"{chunk_len}. Delete {WORK_DIR} and re-run.")
                
                emb_tensor = torch.from_numpy(emb).to(device).float()
                
                scores_short = (emb_tensor @ q_s.T).squeeze(1).cpu().numpy()
                scores_long = (emb_tensor @ q_l.T).squeeze(1).cpu().numpy()
                semantic_score = np.maximum(scores_short, scores_long)
                
                lexical_score = compute_lexical_safety_scores(chunk, tcol, acol)
                
                final_scores = (0.85 * semantic_score) + (0.15 * lexical_score)
                final_scores = final_scores.astype(np.float32)
                final_scores[~has_text] = np.nan

                chunk["relevance_score"] = final_scores
                chunk["semantic_score"] = semantic_score.astype(np.float32)
                chunk["lexical_match"] = lexical_score
                
                mask = (final_scores > SCORE_THRESHOLD) & (~np.isnan(final_scores))
                filtered_chunk = chunk[mask]

                if not filtered_chunk.empty:
                    filtered_chunk.to_csv(tmp_out, mode="w" if first else "a", header=first,
                                         index=False, float_format="%.6f")
                    
                    filtered_embs = emb[mask]
                    file_filtered_embeddings.append(filtered_embs)
                    
                    first = False
                    wrote = True

                    light = {
                        "source_file": path.name,
                        "row_in_file": np.arange(offset, offset + chunk_len)[mask]
                    }
                    for c in ID_COLS:
                        col = find_col(chunk.columns, [c])
                        if col is not None:
                            light[c] = chunk[col].to_numpy()[mask]
                    light["title"] = chunk[tcol].to_numpy()[mask] if tcol else ""
                    light["relevance_score"] = final_scores[mask]
                    light_parts.append(pd.DataFrame(light))
                
                offset += chunk_len
                pbar.update(chunk_len)

            if wrote:
                os.replace(tmp_out, out_path)
                if file_filtered_embeddings:
                    all_file_embs = np.concatenate(file_filtered_embeddings, axis=0)
                    np.save(tmp_emb_out, all_file_embs)
                    os.replace(tmp_emb_out, emb_out_path)
            total_scored_rows += offset

    if not light_parts:
        log("No rows scored above the threshold.")
        return
    
    log("Building globally ranked file ...")
    ranked = pd.concat(light_parts, ignore_index=True)
    ranked = ranked.sort_values("relevance_score", ascending=False, na_position="last")
    ranked.insert(0, "rank", np.arange(1, len(ranked) + 1))
    ranked.to_csv(RANKED_FILE, index=False, float_format="%.6f")
    
    s = ranked["relevance_score"].dropna()
    log(f"Done. Total rows above threshold: {len(ranked):,} | "
        f"score quantiles 50/75/90/99%: "
        f"{s.quantile(.5):.3f} / {s.quantile(.75):.3f} / {s.quantile(.9):.3f} / {s.quantile(.99):.3f}")
    log(f"Ranked overview: {RANKED_FILE}")


# =====================================================================
# Phase 3: BERTopic Semantic Modeling & Outlier Rescue
# =====================================================================
def phase3_bertopic(files, sep, enc):
    log("Starting Phase 3: BERTopic Analysis on filtered corpus...")
    
    docs = []
    embedding_list = []

    for path in files:
        scored_file = SCORED_DIR / f"{safe_name(path)}.csv"
        emb_file = SCORED_DIR / f"{safe_name(path)}_embeddings.npy"
        
        if not scored_file.exists() or not emb_file.exists():
            continue
            
        scored_df = pd.read_csv(scored_file, dtype=str)
        if scored_df.empty:
            continue
            
        tcol = find_col(scored_df.columns, TITLE_COLS)
        acol = find_col(scored_df.columns, ABSTRACT_COLS)
        
        # Safely handle missing/NaN fields and cast explicitly to string
        titles = scored_df[tcol].fillna("").astype(str).str.slice(0, 500).str.strip() if tcol else pd.Series("", index=scored_df.index)
        abstracts = scored_df[acol].fillna("").astype(str).str.slice(0, 4000).str.strip() if acol else pd.Series("", index=scored_df.index)
        
        doc_texts = (titles + sep + abstracts).tolist()
        doc_texts = [str(text) for text in doc_texts]
        
        file_embs = np.load(emb_file)
        
        docs.extend(doc_texts)
        embedding_list.append(file_embs)

    if not docs:
        log("No documents available for BERTopic analysis.")
        return

    embeddings = np.concatenate(embedding_list, axis=0).astype(np.float32)
    log(f"Loaded {len(docs):,} documents and embeddings matrix of shape {embeddings.shape} for BERTopic.")

    # Wrap Encoder into BERTopic backend
    embedding_backend = SpecterBERTopicBackend(enc)

    umap_model = UMAP(
        n_components=15,
        metric="cosine",
        random_state=42,
        n_neighbors=25
    )

    hdbscan_model = HDBSCAN(
        min_cluster_size=40,
        cluster_selection_method="leaf",
        min_samples=6,
        prediction_data=True
    )

    representation_model = [
        KeyBERTInspired(top_n_words=30),
        MaximalMarginalRelevance(diversity=0.5)
    ]

    log("Initializing BERTopic model...")
    topic_model = BERTopic(
        embedding_model=embedding_backend,
        umap_model=umap_model,
        hdbscan_model=hdbscan_model,
        representation_model=representation_model,
        calculate_probabilities=False
    )

    log("Fitting BERTopic model using precomputed embeddings...")
    topics, probs = topic_model.fit_transform(docs, embeddings)

    log("Executing post-analysis outlier rescue step using embeddings strategy...")
    new_topics = topic_model.reduce_outliers(docs, topics, strategy="embeddings", embeddings=embeddings)

    log("Updating topic representations with rescued documents...")
    topic_model.update_topics(docs, topics=new_topics, representation_model=representation_model)

    topic_info = topic_model.get_topic_info()
    topic_info.to_csv(TOPIC_INFO_FILE, index=False)
    log(f"BERTopic complete. Found {len(topic_info)-1} topics (excluding outlier topic).")
    log(f"Topic summary saved to: {TOPIC_INFO_FILE}")


# =====================================================================
# Main
# =====================================================================
def main():
    if not torch.cuda.is_available():
        raise SystemExit(f"CUDA not available (torch {torch.__version__}). "
                         "Install a CUDA build of PyTorch first.")
    device = torch.device("cuda")
    amp_dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    torch.backends.cuda.matmul.allow_tf32 = True
    torch.backends.cudnn.allow_tf32 = True
    log(f"GPU: {torch.cuda.get_device_name(0)} | AMP dtype: {amp_dtype}")

    if not INPUT_DIR.is_dir():
        raise SystemExit(f"Input folder not found: {INPUT_DIR}\nCreate it and put your CSV files inside.")
    files = sorted(p for p in INPUT_DIR.glob("*.csv") if p.is_file())
    if not files:
        raise SystemExit(f"No .csv files found in {INPUT_DIR}")
    log(f"Found {len(files)} CSV file(s)")

    WORK_DIR.mkdir(parents=True, exist_ok=True)

    fingerprint = {
        "model": MODEL_NAME, "paper_adapter": PAPER_ADAPTER, "max_len": MAX_LEN,
        "chunk_rows": CHUNK_ROWS, "format": "title+sep+abstract;t500;a4000;v8_clean_regex"
    }
    meta_path = WORK_DIR / "meta.json"
    if meta_path.exists():
        if json.loads(meta_path.read_text()) != fingerprint:
            raise SystemExit(f"Settings differ from the cached run in {WORK_DIR}.\n"
                             "Delete that folder to start fresh.")
    else:
        meta_path.write_text(json.dumps(fingerprint, indent=2))

    log("Scanning input CSV files to determine total rows...")
    total_rows = 0
    tokenizer_temp = AutoTokenizer.from_pretrained(MODEL_NAME)
    for path in files:
        for chunk in iter_chunks(path):
            _, _, tcol, acol = build_texts(chunk, tokenizer_temp.sep_token)
            if tcol is not None or acol is not None:
                total_rows += len(chunk)
    log(f"Total rows to process: {total_rows:,}")

    tokenizer = tokenizer_temp
    model = AutoAdapterModel.from_pretrained(
        MODEL_NAME, 
        attn_implementation="sdpa"
    )
    model.load_adapter(PAPER_ADAPTER, source="hf", load_as="proximity")
    query_adapter_name = "proximity"
    if USE_QUERY_ADAPTER:
        try:
            model.load_adapter(QUERY_ADAPTER, source="hf", load_as="adhoc_query")
            query_adapter_name = "adhoc_query"
        except Exception as e:
            log(f"Could not load query adapter ({e}); using the paper adapter for the questions.")
            
    model.to(device).eval()
    model.set_active_adapters("proximity")

    if 

    enc = Encoder(tokenizer, model, device, amp_dtype, compile_model=False)
    sep = tokenizer.sep_token

    enc.warmup_compile()

    model.set_active_adapters(query_adapter_name)
    q_emb_short = enc.encode([SHORT_QUESTION])
    q_emb_long = enc.encode([LONG_QUESTION])
    log(f"Short phrase and comprehensive thesis text encoded with adapter '{query_adapter_name}'")

    model.set_active_adapters("proximity")
    try:
        phase1_encode(files, enc, sep, total_rows)
    except KeyboardInterrupt:
        raise SystemExit("\nInterrupted. Progress is saved; run the script again to resume.")

    phase2_score(files, q_emb_short, q_emb_long, sep, device, total_rows)
    
    # Run BERTopic Phase 3 analysis on the filtered corpus, passing `enc`
    phase3_bertopic(files, sep, enc)


if __name__ == "__main__":
    main()