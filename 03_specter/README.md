Purpose

It reads CSV files from input_csvs/ containing paper metadata (title, abstract, IDs).
It encodes papers and a user-defined QUESTION into dense vector embeddings using allenai/specter2_base with proximity/query adapters.
It computes cosine similarity between the question embedding and each paper embedding.
It outputs scored CSVs per input file (output/scored/) and a globally ranked overview (output/all_ranked.csv).


Key mechanics

Resumable encoding (Phase 1): It tokenizes chunks of CSV rows, encodes them with GPU acceleration (torch.inference_mode, AMP, batch splitting on OOM), and saves .npy shards to output/work/shards/. It skips already-existing shards so it can resume if interrupted.

Scoring (Phase 2): It loads cached embeddings and multiplies them by the question embedding (torch.from_numpy(emb) @ q.T) to get relevance scores. It writes per-file CSVs and aggregates a light ranked file with IDs, titles, and scores.

Adapters: It loads specter2_proximity for papers and tries specter2_adhoc_query for the question (USE_QUERY_ADAPTER), falling back to proximity.

Safety/Performance: Prefetch threading overlaps tokenization with GPU work, OOM is handled by recursive batch splitting, and fingerprinting in meta.json ensures cached embeddings match current settings.


Inputs/Outputs

Input: .csv files in input/*.csv (needs at least a title/abstract column).
Output: output/work/ (cached .npy shards), output/scored/*.csv, output/all_ranked.csv.