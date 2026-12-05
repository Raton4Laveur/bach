import atexit
import base64
import http.client
import io
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image
from tqdm import tqdm


# ============================================================
# LOAD .ENV (NEXT TO THIS SCRIPT)
# ============================================================

def load_local_env(env_path: Path | None = None) -> dict[str, str]:
    """Load KEY=VALUE entries from .env next to this script without external deps."""
    target = env_path or (Path(__file__).resolve().parent.parent / ".env")
    loaded: dict[str, str] = {}

    if not target.exists():
        return loaded

    for raw_line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]

        if key:
            loaded[key] = value
            if key not in os.environ or not os.environ[key]:
                os.environ[key] = value

    hf_token = os.environ.get("HF_TOKEN")
    if hf_token:
        os.environ.setdefault("HF_TOKEN", hf_token)

    return loaded


load_local_env()


# ============================================================
# CONFIGURATION
# ============================================================

# CHANGE THIS to the root folder containing your DOI folders.
ROOT_DIR = Path(r"W:\KingBach\extract")

MODEL_ID = "Qwen/Qwen3-VL-4B-Instruct"

# Path to your compiled llama.cpp folder.
LLAMA_CPP_DIR = Path(r"C:\Users\leone\Desktop\_CODE\llama.cpp-1.1.1")

# Local folder right next to the script for GGUF model + mmproj files.
MODELS_DIR = Path(__file__).resolve().parent.parent / "XX_models"

# Hugging Face GGUF repo & preferred quant/projector patterns.
GGUF_REPO_ID = "unsloth/Qwen3-VL-4B-Instruct-GGUF"
GGUF_QUANT_TAG = "Q4_K_M"
AUTO_DOWNLOAD_GGUF = True

# Local llama-server settings.
LLAMA_SERVER_HOST = "127.0.0.1"
LLAMA_SERVER_PORT = 8080
LLAMA_GPU_LAYERS = 999
LLAMA_CTX_SIZE = 8192

# Stall / timeout & recovery settings (no periodic weight reloads).
REQUEST_CONNECT_TIMEOUT_S = 15.0
STREAM_IDLE_TIMEOUT_S = 60.0
REQUEST_MAX_TOTAL_S = 300.0
MAX_IMAGE_LONG_EDGE = 2048

# Maximum generated tokens per image.
MAX_NEW_TOKENS = 1600

# Skip images that already have a description.
SKIP_EXISTING = True

# Maximum context length in characters.
MAX_CONTEXT_CHARS = 16000

# Supported image extensions.
IMAGE_EXTENSIONS = {".png"}

# Only collect .png files inside folders with this name.
TARGET_FOLDER_NAME = "images"

# Use a separate output file for each image.
OUTPUT_SUFFIX = ".description.md"

# Global reference so signal/atexit handlers can always clean up llama-server.
_ACTIVE_SERVER_PROC: subprocess.Popen[bytes] | None = None
_CLEANUP_IN_PROGRESS = False


# ============================================================
# LLAMA.CPP SERVER & MODEL HELPERS
# ============================================================

def _terminate_process(proc: subprocess.Popen[bytes] | None, timeout: float = 5.0) -> None:
    """Terminate a subprocess cleanly (including taskkill fallback on Windows)."""
    if proc is None or proc.poll() is not None:
        return

    try:
        proc.terminate()
        proc.wait(timeout=timeout)
        return
    except Exception:
        pass

    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except Exception:
            pass

    try:
        proc.kill()
        proc.wait(timeout=2.0)
    except Exception:
        pass


def cleanup_server() -> None:
    global _ACTIVE_SERVER_PROC, _CLEANUP_IN_PROGRESS
    if _CLEANUP_IN_PROGRESS:
        return
    _CLEANUP_IN_PROGRESS = True
    try:
        if _ACTIVE_SERVER_PROC is not None:
            _terminate_process(_ACTIVE_SERVER_PROC)
            _ACTIVE_SERVER_PROC = None
    finally:
        _CLEANUP_IN_PROGRESS = False


def _signal_handler(signum: int, frame: Any) -> None:
    cleanup_server()
    raise KeyboardInterrupt()


atexit.register(cleanup_server)
signal.signal(signal.SIGINT, _signal_handler)
if hasattr(signal, "SIGTERM"):
    signal.signal(signal.SIGTERM, _signal_handler)


def find_llama_server_exe(llama_cpp_dir: Path) -> Path:
    """Locate llama-server.exe inside a CMake build tree."""
    candidates = [
        llama_cpp_dir / "build" / "bin" / "Release" / "llama-server.exe",
        llama_cpp_dir / "build" / "bin" / "llama-server.exe",
        llama_cpp_dir / "build" / "Release" / "llama-server.exe",
        llama_cpp_dir / "llama-server.exe",
    ]
    for path in candidates:
        if path.exists():
            return path

    if llama_cpp_dir.exists():
        matches = list(llama_cpp_dir.rglob("llama-server.exe"))
        if matches:
            return matches[0]

    raise FileNotFoundError(
        f"Could not find llama-server.exe under {llama_cpp_dir}. "
        "Make sure the CMake Release build completed."
    )


def resolve_gguf_files(models_dir: Path) -> tuple[Path, Path]:
    """Find model GGUF and mmproj GGUF in XX_models, or download if enabled."""
    models_dir.mkdir(parents=True, exist_ok=True)

    gguf_files = sorted(models_dir.glob("*.gguf"))
    mmproj_files = [p for p in gguf_files if "mmproj" in p.name.lower()]
    model_files = [
        p
        for p in gguf_files
        if "mmproj" not in p.name.lower() and not p.name.lower().endswith(".aria2")
    ]

    preferred_models = [
        p for p in model_files if GGUF_QUANT_TAG.lower() in p.name.lower()
    ]
    chosen_model = (
        preferred_models[0]
        if preferred_models
        else (model_files[0] if model_files else None)
    )
    chosen_mmproj = mmproj_files[0] if mmproj_files else None

    if chosen_model and chosen_mmproj:
        return chosen_model, chosen_mmproj

    if AUTO_DOWNLOAD_GGUF:
        hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
        tqdm.write(
            f"\nGGUF files not yet in '{models_dir}'. "
            f"Attempting download from '{GGUF_REPO_ID}' "
            f"({'using HF_TOKEN' if hf_token else 'without token'})..."
        )
        try:
            from huggingface_hub import HfApi, hf_hub_download

            api = HfApi(token=hf_token)
            repo_files = [
                f
                for f in api.list_repo_files(repo_id=GGUF_REPO_ID, token=hf_token)
                if f.lower().endswith(".gguf")
            ]

            remote_mmproj = next(
                (
                    f
                    for f in repo_files
                    if "mmproj" in f.lower()
                    and ("f16" in f.lower() or "bf16" in f.lower())
                ),
                next((f for f in repo_files if "mmproj" in f.lower()), None),
            )
            remote_model = next(
                (
                    f
                    for f in repo_files
                    if "mmproj" not in f.lower()
                    and GGUF_QUANT_TAG.lower() in f.lower()
                ),
                next((f for f in repo_files if "mmproj" not in f.lower()), None),
            )

            if remote_model and remote_mmproj:
                if chosen_model is None:
                    tqdm.write(f"Downloading model GGUF: {remote_model}")
                    downloaded_model = hf_hub_download(
                        repo_id=GGUF_REPO_ID,
                        filename=remote_model,
                        local_dir=str(models_dir),
                        token=hf_token,
                    )
                    chosen_model = Path(downloaded_model)

                if chosen_mmproj is None:
                    tqdm.write(f"Downloading mmproj GGUF: {remote_mmproj}")
                    downloaded_mmproj = hf_hub_download(
                        repo_id=GGUF_REPO_ID,
                        filename=remote_mmproj,
                        local_dir=str(models_dir),
                        token=hf_token,
                    )
                    chosen_mmproj = Path(downloaded_mmproj)

                if chosen_model.exists() and chosen_mmproj.exists():
                    return chosen_model, chosen_mmproj
            else:
                tqdm.write(
                    f"WARNING: Could not auto-match both model and mmproj GGUF "
                    f"in '{GGUF_REPO_ID}'."
                )
        except Exception as exc:
            tqdm.write(f"WARNING: Automatic GGUF download failed: {exc}")

    raise FileNotFoundError(
        f"Missing required GGUF files in '{models_dir}'.\n"
        "Place BOTH a Qwen3-VL-4B model .gguf (e.g., Q4_K_M) AND a matching "
        "mmproj*.gguf file inside:\n"
        f"  {models_dir}"
    )


def _wait_for_server(
    base_url: str,
    proc: subprocess.Popen[bytes],
    timeout_s: float = 180.0,
) -> None:
    """Poll llama-server health endpoint until ready or process exits."""
    deadline = time.time() + timeout_s
    health_urls = [f"{base_url}/health", f"{base_url}/v1/models"]

    while time.time() < deadline:
        if proc.poll() is not None:
            stderr_tail = ""
            if proc.stderr:
                try:
                    stderr_tail = proc.stderr.read().decode(
                        "utf-8", errors="replace"
                    )[-1500:]
                except Exception:
                    pass
            raise RuntimeError(
                f"llama-server exited prematurely with code {proc.returncode}.\n"
                f"Recent server output:\n{stderr_tail}"
            )

        for url in health_urls:
            try:
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                pass

        time.sleep(0.5)

    raise TimeoutError(
        f"Timed out after {timeout_s}s waiting for llama-server at {base_url}."
    )


def is_server_healthy(backend_info: dict[str, Any]) -> bool:
    """Check whether the managed llama-server process and HTTP endpoint are healthy."""
    proc = backend_info.get("process")
    base_url = backend_info.get("base_url")
    if proc is None or proc.poll() is not None or not base_url:
        return False

    try:
        req = urllib.request.Request(f"{base_url}/health", method="GET")
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def load_model(
    resolved_artifacts: tuple[Path, Path, Path] | None = None,
) -> tuple[dict[str, Any], None]:
    """Start llama-server once and reuse resolved binary/GGUF paths across restarts."""
    global _ACTIVE_SERVER_PROC

    tqdm.write("\nStarting llama.cpp server...")
    start = time.time()

    if resolved_artifacts is not None:
        server_exe, model_gguf, mmproj_gguf = resolved_artifacts
    else:
        server_exe = find_llama_server_exe(LLAMA_CPP_DIR)
        model_gguf, mmproj_gguf = resolve_gguf_files(MODELS_DIR)

    base_url = f"http://{LLAMA_SERVER_HOST}:{LLAMA_SERVER_PORT}"

    cmd = [
        str(server_exe),
        "-m",
        str(model_gguf),
        "--mmproj",
        str(mmproj_gguf),
        "--host",
        LLAMA_SERVER_HOST,
        "--port",
        str(LLAMA_SERVER_PORT),
        "-ngl",
        str(LLAMA_GPU_LAYERS),
        "-c",
        str(LLAMA_CTX_SIZE),
        "-np",
        "1",
        "--cache-ram",
        "0",
    ]

    tqdm.write(f"Server binary: {server_exe}")
    tqdm.write(f"Model GGUF:    {model_gguf}")
    tqdm.write(f"mmproj GGUF:   {mmproj_gguf}")

    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
    )
    _ACTIVE_SERVER_PROC = proc

    try:
        _wait_for_server(base_url=base_url, proc=proc, timeout_s=180.0)
    except Exception:
        cleanup_server()
        raise

    tqdm.write(f"llama-server ready in {time.time() - start:.1f}s ({base_url})")

    backend_info: dict[str, Any] = {
        "base_url": base_url,
        "process": proc,
        "model_path": model_gguf,
        "mmproj_path": mmproj_gguf,
        "artifacts": (server_exe, model_gguf, mmproj_gguf),
    }
    return backend_info, None


def restart_server(
    backend_info: dict[str, Any], reason: str
) -> tuple[dict[str, Any], None]:
    """Restart llama-server only when a stall, error, or crash requires recovery."""
    tqdm.write(f"\n[RECOVERY] Restarting llama-server ({reason})...")
    cleanup_server()
    return load_model(resolved_artifacts=backend_info.get("artifacts"))


# ============================================================
# SCIENTIFIC DESCRIPTION PROMPT
# ============================================================

def create_prompt(context: str, doi: str, image_name: str) -> str:
    return f"""
You are an expert scientific figure analyst and research
scientist with extensive knowledge of scientific visualization,
experimental methods, microscopy, spectroscopy, materials
science, biology, chemistry, physics, engineering and
quantitative data analysis.

Your task is to produce an exceptionally detailed,
scientifically precise description of the supplied image.

The description must be comprehensive enough that a researcher
can reconstruct the figure's essential visual information,
understand its scientific content, and interpret its findings
without seeing the original image.

IMPORTANT SCIENTIFIC PRINCIPLES:

1. Describe what is actually visible. Never invent labels,
   measurements, experimental conditions, data points,
   structures, or scientific findings.

2. Distinguish between:
- Directly observable visual information.
  - Information supplied by the surrounding paper text.
  - Scientific interpretations supported by the evidence.

3. If text, labels, numbers, or symbols are illegible,
   explicitly state that they cannot be read reliably.
   Never guess exact values.

4. Describe relationships, comparisons, distributions,
   and patterns rather than merely listing objects.

5. Be exhaustive and precise. Avoid vague statements.

6. Do not confuse visual resemblance with confirmed identity.
   For example, do not identify a microscopic structure,
   material, organism, or chemical phase unless supported
   by visible labels or the supplied scientific context.

7. Preserve scientific terminology, units, symbols,
   abbreviations, and notation wherever legible.

ANALYSIS STRUCTURE:

# 1. Overall figure description

Explain the general subject, purpose, scientific domain,
composition, and apparent type of figure.

Describe what the figure is intended to communicate
within the research context.

# 2. Figure layout and organization

Describe the overall arrangement of the figure.

Identify:
- Individual panels and their labels (a), (b), (c), etc.
- Rows, columns, insets, and subfigures.
- Connections between panels.
- Shared legends, annotations, and scale information.
- The logical sequence in which the panels should be read.

# 3. Detailed visual description

Describe every scientifically relevant visual element.

Depending on the figure, include:
- Objects, structures, samples, organisms, and materials.
- Shapes, dimensions, morphology, and textures.
- Colors, gradients, and contrast.
- Spatial distributions and arrangements.
- Boundaries, interfaces, and transitions.
- Arrows, symbols, annotations, and markers.
- Visible irregularities, defects, and patterns.
- Relative positions, orientations, and relationships.

For microscopy and scientific imaging, describe:
- Morphology and visible structures.
- Spatial organization and distributions.
- Grain boundaries, pores, particles, domains,
  cells, membranes, or other visible features.
- Scale bars and magnification information if legible.

For technical diagrams, explain:
- Components and their functions where supported.
- Connections and interfaces.
- Direction of flows, signals, or processes.
- Sequential steps and causal relationships
  only where explicitly represented.

# 4. Quantitative data and graphical elements

For every chart, plot, or quantitative visualization,
describe:

- Chart type.
- X-axis and Y-axis labels.
- Variables and units.
- Axis scales and ranges, if legible.
- Linear or logarithmic scaling, if identifiable.
- Legends, colors, markers, and line styles.
- Number and identity of data series.
- Trends, peaks, minima, plateaus, and transitions.
- Clusters, outliers, and distributions.
- Error bars, confidence intervals, and uncertainty.
- Comparisons between conditions or groups.

Explain the relationships between plotted variables
and what the visible data patterns demonstrate.

Only report approximate numerical values when
they can be reasonably inferred from the image.
Never fabricate exact values.

# 5. Text, labels, and annotations

Transcribe all legible text, including:
- Panel labels.
- Axis labels.
- Units.
- Legends.
- Figure annotations.
- Equations and formulas.
- Sample identifiers.
- Experimental conditions.
- Abbreviations and symbols.

Preserve original scientific notation wherever possible.

# 6. Panel-by-panel analysis

Analyze each individual panel separately.

For each panel:
- Identify its visual content.
- Explain its scientific purpose.
- Describe its relevant features.
- Explain any quantitative information.
- Identify its relationship to other panels.

Do not combine distinct panels into one vague description.

# 7. Scientific interpretation

Explain the scientific meaning of the visible observations.

Discuss:
- The patterns and relationships demonstrated.
- Comparisons between experimental conditions.
- Potential mechanisms where supported by context.
- The significance of the observations.
- How the figure supports or illustrates the paper's claims.

Clearly distinguish direct observations from interpretations.
Do not claim causation based only on correlation.

# 8. Relationship to the surrounding paper

Use the supplied text to explain:
- The scientific question being investigated.
- The experimental context.
- Relevant methods and conditions.
- The reason this figure is included.
- How it relates to the surrounding discussion.
- Which conclusions are supported by the text.

Do not assume that every statement in the context
is directly demonstrated by the image.

# 9. Key scientific findings

Summarize the most important findings conveyed
by the figure in precise scientific language.

Include the relationships and comparisons that matter
for understanding the research.

# 10. Limitations and uncertainties

Identify:
- Illegible labels or values.
- Ambiguous visual elements.
- Uncertain measurements.
- Missing experimental information.
- Interpretations that cannot be established
  from the image and context alone.

FINAL REQUIREMENTS:

- Write in precise technical scientific English.
- Be exhaustive rather than concise.
- Use descriptive Markdown headings.
- Explain scientific relationships in detail.
- Preserve numerical values and units when readable.
- Never fabricate information.
- Avoid generic introductory and concluding statements.
- Do not repeat the same observation unnecessarily.
- Stop cleanly once all visible information is covered

PAPER INFORMATION:

DOI / PAPER FOLDER:
{doi}

IMAGE FILE:
{image_name}

SURROUNDING PAPER TEXT:

The following text provides context from before and/or
after the figure in the original scientific paper.
Use it to interpret the image, but do not treat every
statement as something directly visible.

<context>
{context}
</context>
"""


# ============================================================
# READ CONTEXT FILE
# ============================================================

def read_context(image_path: Path) -> tuple[str, Path | None]:
    context_path = image_path.with_suffix(".txt")

    if not context_path.exists():
        tqdm.write(f"WARNING: Missing context file: {context_path.name}")
        return (
            "No surrounding paper text was provided.",
            None,
        )

    context = context_path.read_text(
        encoding="utf-8",
        errors="replace",
    )

    original_length = len(context)

    if original_length > MAX_CONTEXT_CHARS:
        tqdm.write(
            f"WARNING: Context truncated from "
            f"{original_length} to {MAX_CONTEXT_CHARS} characters."
        )
        context = context[:MAX_CONTEXT_CHARS]

    return context, context_path


# ============================================================
# READ IMAGE OVER REMOTE DRIVE
# ============================================================

def _normalize_image_for_vision(image: Image.Image) -> Image.Image:
    """Convert to RGB and cap oversized dimensions to prevent vision stalls."""
    rgb = image.convert("RGB")
    if MAX_IMAGE_LONG_EDGE and MAX_IMAGE_LONG_EDGE > 0:
        w, h = rgb.size
        longest = max(w, h)
        if longest > MAX_IMAGE_LONG_EDGE:
            scale = MAX_IMAGE_LONG_EDGE / float(longest)
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            rgb = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
    return rgb


def read_image_with_progress(
    image_path: Path, position: int = 2
) -> tuple[Image.Image, float]:
    file_size_mb = (
        image_path.stat().st_size / (1024 * 1024) if image_path.exists() else 0.0
    )

    read_bar = tqdm(
        total=2,
        desc=f"    Reading {image_path.name}",
        unit="stage",
        position=position,
        leave=False,
        dynamic_ncols=True,
    )

    start = time.time()

    try:
        read_bar.set_postfix_str(f"opening ({file_size_mb:.2f} MB)")
        with Image.open(image_path) as img:
            read_bar.update(1)
            read_bar.set_postfix_str("decoding RGB")
            image = _normalize_image_for_vision(img)
            read_bar.update(1)
    finally:
        read_bar.close()

    read_time = time.time() - start
    tqdm.write(
        f"Image read ({file_size_mb:.2f} MB) in {read_time:.2f}s: "
        f"{image.width} x {image.height}"
    )

    return image, read_time


# ============================================================
# STREAMING VISION COMPLETION AGAINST LLAMA-SERVER
# ============================================================

def _stream_llama_chat_completion(
    base_url: str,
    prompt: str,
    image: Image.Image,
    speed_bar: tqdm | None = None,
    parent_bar: tqdm | None = None,
) -> tuple[str, int, float]:
    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=False)
    b64_png = base64.b64encode(buf.getvalue()).decode("ascii")
    data_uri = f"data:image/png;base64,{b64_png}"

    payload = {
        "model": MODEL_ID,
        "stream": True,
        "max_tokens": MAX_NEW_TOKENS,
        "temperature": 0.0,
        "repeat_penalty": 1.15,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": data_uri},
                    },
                    {
                        "type": "text",
                        "text": prompt,
                    },
                ],
            }
        ],
    }

    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or LLAMA_SERVER_HOST
    port = parsed.port or LLAMA_SERVER_PORT
    body_bytes = json.dumps(payload).encode("utf-8")

    conn = http.client.HTTPConnection(
        host, port, timeout=REQUEST_CONNECT_TIMEOUT_S
    )
    chunks: list[str] = []
    start_time = time.time()
    last_activity = start_time
    chunk_count = 0
    done = False

    try:
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=body_bytes,
            headers={
                "Content-Type": "application/json",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        if resp.status != 200:
            err_body = resp.read(2000).decode("utf-8", errors="replace")
            raise RuntimeError(f"llama-server HTTP {resp.status}: {err_body}")

        # Set per-read socket timeout so a silent stall never blocks forever.
        if conn.sock is not None:
            conn.sock.settimeout(min(STREAM_IDLE_TIMEOUT_S, 15.0))

        line_buf = bytearray()
        while not done:
            now = time.time()
            if now - start_time > REQUEST_MAX_TOTAL_S:
                raise TimeoutError(
                    f"Request exceeded total max runtime ({REQUEST_MAX_TOTAL_S:.0f}s)."
                )
            if now - last_activity > STREAM_IDLE_TIMEOUT_S:
                raise TimeoutError(
                    f"llama-server stalled with no output for {STREAM_IDLE_TIMEOUT_S:.0f}s."
                )

            try:
                raw_chunk = resp.read(256)
            except (socket.timeout, TimeoutError):
                continue

            if not raw_chunk:
                break

            line_buf.extend(raw_chunk)
            while b"\n" in line_buf:
                raw_line, _, rest = line_buf.partition(b"\n")
                line_buf = bytearray(rest)
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue

                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    done = True
                    break

                obj = json.loads(data_str)
                choices = obj.get("choices") or []
                if not choices:
                    continue

                delta = choices[0].get("delta") or {}
                piece = delta.get("content") or ""
                if piece:
                    chunks.append(piece)
                    chunk_count += 1
                    last_activity = time.time()
                    elapsed = max(last_activity - start_time, 1e-6)
                    tps = chunk_count / elapsed

                    if speed_bar is not None:
                        speed_bar.n = min(chunk_count, MAX_NEW_TOKENS)
                        speed_bar.set_postfix_str(
                            f"{tps:.2f} tok/s | {chunk_count} chunks | {elapsed:.1f}s"
                        )
                        speed_bar.refresh()

                    if parent_bar is not None:
                        parent_bar.set_postfix(tps=f"{tps:.2f}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

    elapsed = max(time.time() - start_time, 1e-6)
    full_text = "".join(chunks)
    if not full_text.strip():
        raise RuntimeError("llama-server returned an empty response.")

    approx_tokens = max(chunk_count, int(len(full_text.split()) * 1.3))
    return full_text, approx_tokens, elapsed


# ============================================================
# PROCESS ONE IMAGE
# ============================================================

def process_image(
    image_path: Path,
    model: dict[str, Any],
    processor: Any,
    position: int = 1,
    parent_bar: tqdm | None = None,
) -> tuple[str, float]:
    image_path = Path(image_path)

    # Corresponding output:
    # figure_1.png -> figure_1.description.md
    output_path = image_path.with_name(image_path.stem + OUTPUT_SUFFIX)

    # Skip already processed images.
    if SKIP_EXISTING and output_path.exists():
        tqdm.write(f"SKIPPED (already exists): {image_path.name}")
        return "skipped", 0.0

    tqdm.write("\n" + "=" * 70)
    tqdm.write(f"IMAGE: {image_path}")

    step_bar = tqdm(
        total=4,
        desc=f"  {image_path.name}",
        unit="step",
        position=position,
        leave=False,
        dynamic_ncols=True,
    )

    speed_bar = tqdm(
        total=MAX_NEW_TOKENS,
        desc="    Speed",
        unit="tok",
        position=position + 2,
        leave=False,
        dynamic_ncols=True,
    )

    try:
        # ----------------------------------------------------
        # Step 1: Read paper context
        # ----------------------------------------------------
        step_bar.set_postfix_str("loading context")
        context, context_path = read_context(image_path)
        doi = image_path.parent.name
        step_bar.update(1)

        # ----------------------------------------------------
        # Step 2: Read remote PNG file
        # ----------------------------------------------------
        step_bar.set_postfix_str("reading PNG")
        image, _ = read_image_with_progress(
            image_path=image_path,
            position=position + 1,
        )
        step_bar.update(1)

        # ----------------------------------------------------
        # Step 3: Prepare model inputs
        # ----------------------------------------------------
        step_bar.set_postfix_str("preparing inputs")

        start = time.time()
        prompt = create_prompt(
            context=context,
            doi=doi,
            image_name=image_path.name,
        )
        preparation_time = time.time() - start

        tqdm.write(f"Input preparation: {preparation_time:.1f}s")
        step_bar.update(1)

        # ----------------------------------------------------
        # Step 4: Generate & save description
        # ----------------------------------------------------
        step_bar.set_postfix_str("generating description")
        speed_bar.set_postfix_str("starting...")

        description, output_tokens, generation_time = _stream_llama_chat_completion(
            base_url=model["base_url"],
            prompt=prompt,
            image=image,
            speed_bar=speed_bar,
            parent_bar=parent_bar,
        )

        tokens_per_sec = output_tokens / max(generation_time, 1e-6)

        output_content = f"""# Scientific Figure Description

**Paper DOI / Folder:** {doi}

**Image:** {image_path.name}

**Context file:** {
    context_path.name if context_path else "Not available"
}

**Model:** {MODEL_ID} ({model["model_path"].name})

**Image dimensions:** {image.width} x {image.height}

**Input preparation time:** {preparation_time:.1f} seconds

**Generation time:** {generation_time:.1f} seconds

**Generated tokens:** ~{output_tokens} ({tokens_per_sec:.2f} tokens/sec)

---

{description}
"""

        output_path.write_text(
            output_content,
            encoding="utf-8",
        )

        tqdm.write(f"\nSAVED: {output_path}")
        tqdm.write(
            f"Generation time: {generation_time:.1f}s | "
            f"Tokens: ~{output_tokens} | "
            f"Speed: {tokens_per_sec:.2f} tok/s"
        )
        tqdm.write(f"Description length: {len(description)} characters")

        step_bar.set_postfix_str("done")
        step_bar.update(1)

        return "success", tokens_per_sec

    finally:
        speed_bar.close()
        step_bar.close()


# ============================================================
# FIND ALL IMAGES IN "images" FOLDERS ONLY
# ============================================================

def find_images(root_dir: Path) -> list[Path]:
    image_files: list[Path] = []
    target_name = TARGET_FOLDER_NAME.lower()

    scan_bar = tqdm(
        desc=f"Scanning '{TARGET_FOLDER_NAME}' folders for .png files",
        unit="item",
        dynamic_ncols=True,
    )

    try:
        for current_root, dirnames, filenames in os.walk(
            root_dir,
            topdown=True,
        ):
            current_path = Path(current_root)
            in_target_folder = current_path.name.lower() == target_name

            if not in_target_folder:
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d.lower() == target_name
                    or (current_path / d).parent == root_dir
                ]
                continue

            dirnames[:] = []

            for filename in filenames:
                scan_bar.update(1)
                path = current_path / filename

                if path.suffix.lower() in IMAGE_EXTENSIONS:
                    if path.name.endswith(".description.png"):
                        continue

                    image_files.append(path)
                    scan_bar.set_postfix(pngs=len(image_files))
    finally:
        scan_bar.close()

    return sorted(image_files)


# ============================================================
# MAIN BATCH PROCESSING
# ============================================================

def main() -> None:
    if not ROOT_DIR.exists():
        raise FileNotFoundError(f"Root directory does not exist: {ROOT_DIR}")

    tqdm.write("\n" + "=" * 70)
    tqdm.write("SCIENTIFIC FIGURE DESCRIPTION PIPELINE")
    tqdm.write("=" * 70)
    tqdm.write(f"Python version: {sys.version.split()[0]}")
    tqdm.write(f"Root directory: {ROOT_DIR}")

    image_files = find_images(ROOT_DIR)
    tqdm.write(f"Images found: {len(image_files)}")

    if not image_files:
        tqdm.write("No PNG images found.")
        return

    model, processor = load_model()

    successful = 0
    skipped = 0
    failed = 0
    speed_samples: list[float] = []

    total_start = time.time()

    image_bar = tqdm(
        enumerate(image_files, start=1),
        total=len(image_files),
        desc="Total images",
        unit="img",
        position=0,
        dynamic_ncols=True,
    )

    try:
        for index, image_path in image_bar:
            image_bar.set_postfix(
                ok=successful,
                skip=skipped,
                fail=failed,
            )

            tqdm.write(f"\n\nIMAGE {index}/{len(image_files)}")

            try:
                if not is_server_healthy(model):
                    model, processor = restart_server(
                        model,
                        reason="server process dead or /health check failed",
                    )

                result, tps = process_image(
                    image_path=image_path,
                    model=model,
                    processor=processor,
                    position=1,
                    parent_bar=image_bar,
                )

                if result == "success":
                    successful += 1
                    speed_samples.append(tps)
                elif result == "skipped":
                    skipped += 1

            except KeyboardInterrupt:
                tqdm.write("\nProcessing interrupted by user.")
                break

            except Exception as error:
                tqdm.write(
                    f"\nTransient/server issue on {image_path.name}: {error}"
                )
                try:
                    model, processor = restart_server(
                        model,
                        reason=f"error during {image_path.name}",
                    )
                    result, tps = process_image(
                        image_path=image_path,
                        model=model,
                        processor=processor,
                        position=1,
                        parent_bar=image_bar,
                    )
                    if result == "success":
                        successful += 1
                        speed_samples.append(tps)
                    elif result == "skipped":
                        skipped += 1
                except KeyboardInterrupt:
                    tqdm.write("\nProcessing interrupted by user.")
                    break
                except Exception as retry_error:
                    failed += 1
                    tqdm.write(
                        f"\nERROR processing {image_path} after restart: {retry_error}"
                    )
                    error_path = image_path.with_name(
                        image_path.stem + ".error.txt"
                    )
                    error_path.write_text(
                        str(retry_error),
                        encoding="utf-8",
                    )

            image_bar.set_postfix(
                ok=successful,
                skip=skipped,
                fail=failed,
                avg_tps=(
                    f"{sum(speed_samples) / len(speed_samples):.2f}"
                    if speed_samples
                    else "n/a"
                ),
            )

    finally:
        image_bar.close()
        cleanup_server()

    # --------------------------------------------------------
    # Final summary
    # --------------------------------------------------------

    total_time = time.time() - total_start

    tqdm.write("\n" + "=" * 70)
    tqdm.write("PROCESSING COMPLETE")
    tqdm.write("=" * 70)

    tqdm.write(f"Total images found: {len(image_files)}")
    tqdm.write(f"Successfully described: {successful}")
    tqdm.write(f"Skipped: {skipped}")
    tqdm.write(f"Failed: {failed}")

    tqdm.write(f"Total runtime: {total_time / 60:.1f} minutes")

    if successful > 0:
        tqdm.write(
            f"Average time per image: {total_time / successful:.1f} seconds"
        )
        if speed_samples:
            tqdm.write(
                f"Average generation speed: "
                f"{sum(speed_samples) / len(speed_samples):.2f} tokens/sec"
            )


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":
    try:
        main()
    finally:
        cleanup_server()