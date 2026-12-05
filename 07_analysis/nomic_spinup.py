
import os
import sys
import time
import socket
import shutil
import subprocess
import threading
import json
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

# ============================================================
# NOMIC EMBEDDING - i5-14400F OPTIMIZED
# ============================================================

MODEL = "nomic-embed-text"

HOST = "127.0.0.1"
PORT = 11434
URL = f"http://{HOST}:{PORT}"

# LOCKED BENCHMARK CONFIGURATION
CPU_THREADS = 8
BATCH_SIZE = 64

# One model runner; batch requests instead of duplicating models
PARALLEL_REQUESTS = 1

# Keep model loaded indefinitely
KEEP_ALIVE = -1

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(SCRIPT_DIR, "ollama_cpu.log")

# ============================================================
# LOCATE OLLAMA
# ============================================================

def find_ollama():

    executable = shutil.which("ollama")

    if executable:
        return executable

    candidates = [
        os.path.expandvars(
            r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"
        ),
        r"C:\Program Files\Ollama\ollama.exe",
    ]

    for path in candidates:
        if os.path.isfile(path):
            return path

    raise FileNotFoundError(
        "Ollama executable not found."
    )


OLLAMA_EXE = find_ollama()

# ============================================================
# SERVER UTILITIES
# ============================================================

def port_open():

    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex((HOST, PORT)) == 0


def wait_for_server(process, timeout=60):

    for _ in range(timeout):

        if port_open():
            return True

        if process.poll() is not None:
            raise RuntimeError(
                "Ollama terminated. Check ollama_cpu.log."
            )

        time.sleep(1)

    raise TimeoutError("Ollama startup timed out.")


def check_server():

    request = urllib.request.Request(
        URL + "/api/version"
    )

    with urllib.request.urlopen(
        request, timeout=10
    ) as response:

        return json.loads(response.read())


# ============================================================
# EMBEDDING CLIENT
# ============================================================

class NomicEmbedder:

    def __init__(self):

        self.model = MODEL
        self.threads = CPU_THREADS
        self.batch_size = BATCH_SIZE

        self.request_count = 0
        self.total_texts = 0
        self.total_time = 0.0

        self.lock = threading.Lock()

    def embed_batch(self, texts):

        payload = {
            "model": self.model,
            "input": texts,
            "keep_alive": KEEP_ALIVE,
            "options": {
                "num_thread": self.threads,
                "num_gpu": 0
            }
        }

        request = urllib.request.Request(
            URL + "/api/embed",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json"
            },
            method="POST"
        )

        start = time.perf_counter()

        try:

            with urllib.request.urlopen(
                request,
                timeout=300
            ) as response:

                result = json.loads(response.read())

            embeddings = result["embeddings"]

            if len(embeddings) != len(texts):
                raise RuntimeError(
                    "Embedding count does not match input count."
                )

            elapsed = time.perf_counter() - start

            with self.lock:

                self.request_count += 1
                self.total_texts += len(texts)
                self.total_time += elapsed

            return embeddings

        except urllib.error.HTTPError as e:

            details = e.read().decode(
                "utf-8", errors="replace"
            )

            raise RuntimeError(
                f"Ollama HTTP {e.code}: {details}"
            ) from e

    def embed(self, texts, show_progress=True):

        if isinstance(texts, str):
            texts = [texts]

        texts = list(texts)

        if not texts:
            return []

        all_embeddings = []

        total = len(texts)
        start = time.perf_counter()

        for offset in range(0, total, self.batch_size):

            batch = texts[
                offset:offset + self.batch_size
            ]

            vectors = self.embed_batch(batch)

            all_embeddings.extend(vectors)

            processed = min(
                offset + len(batch),
                total
            )

            if show_progress:

                elapsed = time.perf_counter() - start

                throughput = (
                    processed / elapsed
                    if elapsed > 0 else 0
                )

                print(
                    f"\rProcessed {processed}/{total} "
                    f"| {throughput:.2f} texts/sec",
                    end="",
                    flush=True
                )

        if show_progress:
            print()

        return all_embeddings

    def statistics(self):

        with self.lock:

            if self.total_time <= 0:
                return

            throughput = (
                self.total_texts / self.total_time
            )

            print("\n========== PERFORMANCE ==========")
            print("Total texts:", self.total_texts)
            print("Requests:", self.request_count)
            print("Request time:", round(self.total_time, 2), "s")
            print("Throughput:", round(throughput, 2), "texts/sec")
            print("CPU threads:", self.threads)
            print("Batch size:", self.batch_size)
            print("=================================")


# ============================================================
# MAIN
# ============================================================

server = None
log_file = None

try:

    print("=" * 60)
    print("       NOMIC CPU EMBEDDING SERVER")
    print("=" * 60)

    print("CPU threads:", CPU_THREADS)
    print("Batch size:", BATCH_SIZE)
    print("Parallel requests:", PARALLEL_REQUESTS)
    print("Model:", MODEL)
    print("Ollama:", OLLAMA_EXE)

    # --------------------------------------------------------
    # CHECK PORT
    # --------------------------------------------------------

    if port_open():

        raise RuntimeError(
            "Port 11434 is occupied. "
            "Quit Ollama from the Windows system tray."
        )

    # --------------------------------------------------------
    # ENVIRONMENT
    # --------------------------------------------------------

    env = os.environ.copy()

    env["CUDA_VISIBLE_DEVICES"] = "-1"
    env["ROCR_VISIBLE_DEVICES"] = "-1"
    env["HIP_VISIBLE_DEVICES"] = "-1"
    env["GGML_VK_VISIBLE_DEVICES"] = "-1"

    env["OLLAMA_HOST"] = f"{HOST}:{PORT}"
    env["OLLAMA_NUM_PARALLEL"] = str(PARALLEL_REQUESTS)
    env["OLLAMA_MAX_LOADED_MODELS"] = "1"
    env["OLLAMA_KEEP_ALIVE"] = "-1"

    env["OLLAMA_MAX_QUEUE"] = "512"

    # --------------------------------------------------------
    # START SERVER
    # --------------------------------------------------------

    print("\nStarting CPU server...")

    log_file = open(
        LOG_PATH,
        "a",
        encoding="utf-8",
        buffering=1
    )

    server = subprocess.Popen(
        [OLLAMA_EXE, "serve"],
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT
    )

    wait_for_server(server)

    version = check_server()

    print("Ollama version:", version.get("version", "unknown"))
    print("Server online.")

    # --------------------------------------------------------
    # DOWNLOAD MODEL
    # --------------------------------------------------------

    print("\nChecking model availability...")

    subprocess.run(
        [OLLAMA_EXE, "pull", MODEL],
        check=True
    )

    # --------------------------------------------------------
    # LOAD MODEL
    # --------------------------------------------------------

    print("\nLoading Nomic model...")

    embedder = NomicEmbedder()

    warmup = embedder.embed(
        ["CPU embedding initialization test."],
        show_progress=False
    )

    print("Model loaded.")
    print("Embedding dimensions:", len(warmup[0]))

    # --------------------------------------------------------
    # VERIFY PROCESSOR
    # --------------------------------------------------------

    print("\nChecking Ollama allocation...")

    subprocess.run(
        [OLLAMA_EXE, "ps"],
        check=False
    )

    # --------------------------------------------------------
    # READY
    # --------------------------------------------------------

    print("\n" + "=" * 60)
    print("          NOMIC CPU SERVER READY")
    print("=" * 60)

    print("Model:", MODEL)
    print("Threads:", CPU_THREADS)
    print("Batch size:", BATCH_SIZE)
    print("API:", URL + "/api/embed")

    print("\nPython usage:")
    print("embeddings = embedder.embed(your_documents)")
    print("\nPress CTRL+C to stop.")

    # --------------------------------------------------------
    # KEEP SERVER ALIVE
    # --------------------------------------------------------

    while True:
        time.sleep(1)

except KeyboardInterrupt:

    print("\nShutdown requested.")

except Exception as error:

    print("\nERROR:", error)
    raise

finally:

    if server is not None:

        print("\nStopping Ollama...")

        server.terminate()

        try:
            server.wait(timeout=10)

        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()

    if log_file is not None:
        log_file.close()

    print("Ollama stopped.")


# ============================================================
# NOTE:
# The NomicEmbedder class is available above.
# Move your document-processing code into the main section
# before the keep-alive loop when integrating this script.
# ============================================================
