import gc
import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import duckdb
import pymupdf as fitz
from tqdm import tqdm

# ==================== CONFIGURATION ====================
SCRIPT_DIR = Path(__file__).resolve().parent
INPUT_DIR = Path(r"W:\KingBach\pdfs")
OUTPUT_DIR = Path(r"W:\KingBach\extract")
DB_PATH = SCRIPT_DIR / "extraction_tracker.duckdb"

BLACKLISTED_FILES = {"10.3390_ijerph18094402.pdf"}

MIN_IMAGE_DIM = 100
CONTEXT_CHARS = 1000
IMAGES_SCALE = 1.25          # Lower from 1.5 -> 1.0 or 1.25 for faster render & smaller PNGs
NUM_WORKERS = 2              # Set to 2 only if GPU VRAM >= 16-24 GB without OOM
CPU_THREADS = min(8, os.cpu_count() or 4)
BATCH_SIZE = 8               # Tune to 4, 8, or 16 based on VRAM and page density

DOCUMENT_TIMEOUT_SEC = 180.0
WORKER_HARD_TIMEOUT_SEC = 240.0
WORKER_INIT_TIMEOUT_SEC = 300.0
EVENT_PREFIX = "WORKER_EVENT:"
# =======================================================


def _log(msg: str):
    tqdm.write(msg, file=sys.stdout)
    sys.stdout.flush()


def init_duckdb(db_path: Path):
    conn = duckdb.connect(str(db_path))
    table_exists = conn.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'processed_pdfs'"
    ).fetchone()[0] > 0

    if table_exists:
        cols = [row[1] for row in conn.execute("PRAGMA table_info('processed_pdfs')").fetchall()]
        if "pdf_type" not in cols:
            _log("🔄 Upgrading database schema...")
            conn.execute("DROP TABLE processed_pdfs;")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed_pdfs (
            file_hash VARCHAR PRIMARY KEY,
            filename VARCHAR,
            pdf_type VARCHAR,
            status VARCHAR,
            error_message VARCHAR,
            processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.close()


def get_file_hash(file_path: Path) -> str:
    hasher = hashlib.md5()
    with open(file_path, "rb") as f:
        while True:
            buf = f.read(1024 * 1024)
            if not buf:
                break
            hasher.update(buf)
    return hasher.hexdigest()


def _item_label(element) -> str:
    label = getattr(element, "label", "")
    return str(getattr(label, "value", label)).lower()


def _item_text(element) -> str:
    text = getattr(element, "text", None)
    return str(text).strip() if text else ""


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def hash_pil_image(img) -> str:
    return hashlib.md5(img.tobytes()).hexdigest()


def _collect_text_window(items: list, start: int, step: int, limit: int) -> str:
    chunks: list[str] = []
    total = 0
    i = start
    n = len(items)
    while 0 <= i < n and total < limit:
        if _item_label(items[i]) in ("picture", "table"):
            i += step
            continue
        text = _norm_ws(_item_text(items[i]))
        if text:
            chunks.append(text)
            total += len(text) + 1
        i += step
    if not chunks:
        return ""
    joined = _norm_ws(" ".join(reversed(chunks) if step < 0 else chunks))
    if len(joined) <= limit:
        return joined
    return joined[-limit:] if step < 0 else joined[:limit]


def extract_adjacent_context(doc, items: list, index: int) -> str:
    element = items[index]
    parts: list[str] = []

    caption_fn = getattr(element, "caption_text", None)
    if callable(caption_fn):
        try:
            caption = _norm_ws(caption_fn(doc) or "")
            if caption:
                parts.append(f"Caption: {caption}")
        except Exception:
            pass

    prev_text = _collect_text_window(items, index - 1, -1, CONTEXT_CHARS)
    next_text = _collect_text_window(items, index + 1, 1, CONTEXT_CHARS)
    if prev_text:
        parts.append(f"Preceding: {prev_text}")
    if next_text:
        parts.append(f"Following: {next_text}")
    return "\n\n".join(parts)


def save_filtered_artifacts(doc, img_dir: Path) -> tuple[int, int, int, int]:
    items = [el for el, _ in doc.iterate_items()]
    seen_hashes: set[str] = set()
    table_cnt = pic_cnt = skipped_small = skipped_dup = 0

    for idx, element in enumerate(items):
        label = _item_label(element)
        if label not in ("table", "picture"):
            continue
        try:
            img = element.get_image(doc)
        except Exception:
            img = None
        if not img:
            continue
        if img.width < MIN_IMAGE_DIM or img.height < MIN_IMAGE_DIM:
            skipped_small += 1
            continue
        digest = hash_pil_image(img)
        if digest in seen_hashes:
            skipped_dup += 1
            continue
        seen_hashes.add(digest)

        if label == "table":
            table_cnt += 1
            stem = f"table_{table_cnt}"
        else:
            pic_cnt += 1
            stem = f"picture_{pic_cnt}"

        # compress_level=1 trades a tiny bit of extra disk space for much faster PNG encoding
        img.save(img_dir / f"{stem}.png", "PNG", compress_level=1)
        context = extract_adjacent_context(doc, items, idx)
        if context:
            (img_dir / f"{stem}.txt").write_text(context, encoding="utf-8")

    return table_cnt, pic_cnt, skipped_small, skipped_dup


def is_digital_pdf(pdf_path: Path, threshold: int = 100) -> bool:
    try:
        fitz.TOOLS.mupdf_display_errors(False)
        with fitz.open(pdf_path) as doc:
            total_text = sum(
                len(doc[i].get_text("text").strip()) for i in range(min(len(doc), 3))
            )
            return total_text >= threshold
    except Exception:
        return False


def _release_cuda():
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def _emit(event: dict):
    print(EVENT_PREFIX + json.dumps(event, ensure_ascii=False), flush=True)


def _apply_batch_options(options, batch_size: int):
    for attr in ("ocr_batch_size", "layout_batch_size", "table_batch_size"):
        if hasattr(options, attr):
            try:
                setattr(options, attr, batch_size)
            except Exception:
                pass


def build_converters():
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    cuda_accelerator = AcceleratorOptions(device=AcceleratorDevice.CUDA, num_threads=CPU_THREADS)
    common = dict(
        accelerator_options=cuda_accelerator,
        do_table_structure=True,
        generate_picture_images=True,
        images_scale=IMAGES_SCALE,
        document_timeout=DOCUMENT_TIMEOUT_SEC,
    )

    fast_options = PdfPipelineOptions(do_ocr=False, **common)
    _apply_batch_options(fast_options, BATCH_SIZE)
    fast_converter = DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=fast_options)}
    )

    heavy_options = PdfPipelineOptions(do_ocr=True, **common)
    heavy_options.ocr_options = RapidOcrOptions(backend="onnxruntime")
    _apply_batch_options(heavy_options, BATCH_SIZE)
    heavy_converter = DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=heavy_options)}
    )
    return fast_converter, heavy_converter


def convert_and_save(pdf_path: Path, converter) -> tuple[int, int, int, int]:
    from docling_core.types.doc.base import ImageRefMode

    doc_output_dir = OUTPUT_DIR / pdf_path.stem
    doc_output_dir.mkdir(parents=True, exist_ok=True)

    conv_res = converter.convert(str(pdf_path))

    md_path = doc_output_dir / f"{pdf_path.stem}.md"
    conv_res.document.save_as_markdown(md_path, image_mode=ImageRefMode.REFERENCED)

    img_dir = doc_output_dir / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    counts = save_filtered_artifacts(conv_res.document, img_dir)
    del conv_res
    _release_cuda()
    return counts


def gpu_worker_main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass

    try:
        fast_converter, heavy_converter = build_converters()
        _emit({"kind": "ready"})
    except Exception as e:
        _emit({"kind": "init_error", "error": str(e)})
        return

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        job = json.loads(line)
        if job.get("cmd") == "quit":
            break
        pdf_path = Path(job["pdf"])
        pdf_type = job["pdf_type"]
        converter = fast_converter if pdf_type == "digital" else heavy_converter
        try:
            counts = convert_and_save(pdf_path, converter)
            _emit({"kind": "ok", "counts": list(counts), "pdf_type": pdf_type})
        except Exception as e:
            _release_cuda()
            _emit({"kind": "err", "error": str(e), "pdf_type": pdf_type})


def _pipe_reader(pipe, line_q: queue.Queue):
    try:
        for line in iter(pipe.readline, ""):
            line_q.put(line)
    finally:
        line_q.put(None)


def _stop_proc(proc: subprocess.Popen | None):
    if proc is None:
        return
    try:
        if proc.stdin:
            proc.stdin.close()
    except Exception:
        pass
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


class GpuSubprocess:
    def __init__(self, worker_id: int = 0):
        self.worker_id = worker_id
        self.proc: subprocess.Popen | None = None
        self.line_q: queue.Queue = queue.Queue()

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve()), "--gpu-worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            cwd=str(SCRIPT_DIR),
        )
        threading.Thread(target=_pipe_reader, args=(self.proc.stdout, self.line_q), daemon=True).start()
        event = self.wait_event(WORKER_INIT_TIMEOUT_SEC)
        if event.get("kind") == "ready":
            _log(f"Worker-{self.worker_id}: ready.")
            return
        _stop_proc(self.proc)
        self.proc = None
        raise RuntimeError(f"GPU worker {self.worker_id} init failed: {event}")

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def send(self, payload: dict):
        if not self.alive():
            raise RuntimeError(f"GPU worker {self.worker_id} is not running")
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def wait_event(self, timeout: float) -> dict:
        deadline = time.time() + timeout
        while True:
            if self.proc is not None and self.proc.poll() is not None and self.line_q.empty():
                return {"kind": "crash", "error": f"native/GPU abort (exit={self.proc.returncode})"}
            remaining = deadline - time.time()
            if remaining <= 0:
                return {"kind": "timeout", "error": f"hard timeout after {timeout:.0f}s"}
            try:
                line = self.line_q.get(timeout=min(1.0, remaining))
            except queue.Empty:
                continue
            if line is None:
                code = self.proc.returncode if self.proc is not None else "unknown"
                return {"kind": "crash", "error": f"native/GPU abort (exit={code})"}
            if line.startswith(EVENT_PREFIX):
                return json.loads(line[len(EVENT_PREFIX):])
            _log(f"[W{self.worker_id}] {line.rstrip()}")

    def stop(self):
        try:
            if self.alive():
                self.send({"cmd": "quit"})
        except Exception:
            pass
        _stop_proc(self.proc)
        self.proc = None


def _record(conn, file_hash, filename, pdf_type, status, error_message=None):
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_pdfs (file_hash, filename, pdf_type, status, error_message)
        VALUES (?, ?, ?, ?, ?)
        """,
        [file_hash, filename, pdf_type, status, error_message],
    )


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass

    fitz.TOOLS.mupdf_display_errors(False)
    _log("--- Starting High-Speed Continuous GPU Docling Pipeline ---")
    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    init_duckdb(DB_PATH)

    pdf_files = sorted(INPUT_DIR.glob("*.pdf"))
    if not pdf_files:
        _log(f"⚠️ No PDF files found in '{INPUT_DIR}'.")
        return

    conn = duckdb.connect(str(DB_PATH))
    pending_jobs = []
    skipped_done = 0

    scan_bar = tqdm(pdf_files, desc="Scanning PDFs", unit="pdf", dynamic_ncols=True)
    for pdf_path in scan_bar:
        filename = pdf_path.name
        scan_bar.set_postfix_str(filename[:35])
        if filename in BLACKLISTED_FILES:
            continue
        file_hash = get_file_hash(pdf_path)
        res = conn.execute(
            "SELECT status FROM processed_pdfs WHERE file_hash = ? AND status = 'success'",
            [file_hash],
        ).fetchone()
        if res:
            skipped_done += 1
            continue
        pdf_type = "digital" if is_digital_pdf(pdf_path) else "scanned"
        pending_jobs.append((pdf_path, file_hash, filename, pdf_type))
    scan_bar.close()

    if skipped_done:
        _log(f"Skipped {skipped_done} already completed PDF(s).")

    if not pending_jobs:
        _log("No new PDFs to process.")
        conn.close()
        return

    _log(f"Queuing {len(pending_jobs)} PDFs across {NUM_WORKERS} GPU worker(s)...")
    workers = [GpuSubprocess(i) for i in range(NUM_WORKERS)]
    for w in workers:
        w.start()

    ok_cnt = err_cnt = 0
    extract_bar = tqdm(total=len(pending_jobs), desc="Extracting", unit="pdf", dynamic_ncols=True)

    try:
        active: dict[int, tuple[GpuSubprocess, tuple, float]] = {}
        job_iter = iter(pending_jobs)

        for w in workers:
            nxt = next(job_iter, None)
            if nxt is None:
                break
            pdf_path, file_hash, filename, pdf_type = nxt
            w.send({"pdf": str(pdf_path), "pdf_type": pdf_type})
            active[w.worker_id] = (w, nxt, time.time() + WORKER_HARD_TIMEOUT_SEC)

        while active:
            progressed = False
            for wid in list(active.keys()):
                w, job_info, deadline = active[wid]
                pdf_path, file_hash, filename, pdf_type = job_info
                extract_bar.set_postfix(ok=ok_cnt, err=err_cnt, file=filename[:25])

                if not w.alive():
                    err = f"native/GPU abort (exit={w.proc.returncode if w.proc else 'unknown'})"
                    _log(f"CRASH on {filename}: {err}")
                    _record(conn, file_hash, filename, pdf_type, "failed", err)
                    w.stop()
                    w.start()
                    err_cnt += 1
                    extract_bar.update(1)
                    progressed = True
                elif time.time() > deadline:
                    err = f"hard timeout after {WORKER_HARD_TIMEOUT_SEC:.0f}s"
                    _log(f"TIMEOUT on {filename}: {err}")
                    _record(conn, file_hash, filename, pdf_type, "failed", err)
                    w.stop()
                    w.start()
                    err_cnt += 1
                    extract_bar.update(1)
                    progressed = True
                else:
                    try:
                        line = w.line_q.get_nowait()
                    except queue.Empty:
                        continue

                    progressed = True
                    if line is None:
                        err = f"native/GPU abort (exit={w.proc.returncode if w.proc else 'unknown'})"
                        _log(f"CRASH on {filename}: {err}")
                        _record(conn, file_hash, filename, pdf_type, "failed", err)
                        w.stop()
                        w.start()
                        err_cnt += 1
                        extract_bar.update(1)
                    elif line.startswith(EVENT_PREFIX):
                        event = json.loads(line[len(EVENT_PREFIX):])
                        kind = event.get("kind")
                        extract_bar.update(1)
                        if kind == "ok":
                            ok_cnt += 1
                            t_cnt, p_cnt, s_small, s_dup = event["counts"]
                            _record(conn, file_hash, filename, event.get("pdf_type", pdf_type), "success")
                            _log(
                                f"OK {filename} [{pdf_type.upper()}] "
                                f"(tables={t_cnt}, pictures={p_cnt}, skipped_small={s_small}, skipped_dup={s_dup})"
                            )
                        else:
                            err_cnt += 1
                            err_msg = event.get("error", str(event))
                            _record(conn, file_hash, filename, pdf_type, "failed", err_msg)
                            _log(f"ERROR on {filename}: {err_msg}")
                    else:
                        _log(f"[W{wid}] {line.rstrip()}")
                        continue

                del active[wid]
                nxt = next(job_iter, None)
                if nxt is not None and w.alive():
                    n_path, n_hash, n_name, n_type = nxt
                    w.send({"pdf": str(n_path), "pdf_type": n_type})
                    active[wid] = (w, nxt, time.time() + WORKER_HARD_TIMEOUT_SEC)

            if not progressed:
                time.sleep(0.05)
    finally:
        extract_bar.close()
        for w in workers:
            w.stop()
        conn.close()

    _log(f"\n--- High-Speed Batch Run Complete (ok={ok_cnt}, err={err_cnt}) ---")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--gpu-worker":
        gpu_worker_main()
    else:
        main()