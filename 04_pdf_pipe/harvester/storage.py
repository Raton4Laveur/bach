"""Storage back-ends for finished PDFs.

ACTIVE:    LocalStorage  - PDFs stay on local disk (the only thing used right now).

DISABLED:  S3Storage     - upload to any S3-compatible bucket (AWS S3, Cloudflare R2,
                           Backblaze B2, Wasabi, MinIO, ...). The code below is commented out
                           on purpose for this prototype. See README -> "Remote storage" for
                           the 4 steps that switch it on.
"""
from __future__ import annotations

from typing import Optional


class Storage:
    """Interface: called once per successfully downloaded PDF, from a worker thread."""

    def put(self, local_path: str, rel_key: str) -> Optional[str]:
        """Store the file; return a remote URI (or None if nothing remote happened)."""
        raise NotImplementedError

    def remove_local_after_put(self) -> bool:
        return False


class LocalStorage(Storage):
    def put(self, local_path: str, rel_key: str) -> Optional[str]:
        return None


def get_storage(cfg) -> Storage:
    # --- REMOTE STORAGE (disabled) -------------------------------------------------
    # Step 3: uncomment the next two lines (and the S3Storage class below).
    # if getattr(cfg, "remote_storage", False):
    #     return S3Storage()
    return LocalStorage()


# =====================================================================================
# REMOTE STORAGE - S3-compatible (DISABLED). Uncomment the whole block to enable.
# Requires:  pip install boto3        (Step 1)
# Environment (Step 2) - never hard-code credentials:
#   S3_BUCKET              e.g. my-papers
#   S3_PREFIX              optional, e.g. pdfs/            (default "")
#   S3_ENDPOINT_URL        optional; set for R2 / B2 / Wasabi / MinIO, omit for AWS
#   AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_DEFAULT_REGION (or "auto" for R2)
#   S3_DELETE_LOCAL=1      optional: delete the local copy after a verified upload
# Step 4: add  remote_storage: bool = True  to Config (harvester/config.py) and, in
# download.py, uncomment the two "REMOTE STORAGE" blocks.
# =====================================================================================
# import os
# import threading
#
#
# class S3Storage(Storage):
#     def __init__(self):
#         import boto3
#         from botocore.config import Config as BotoConfig
#         self.bucket = os.environ["S3_BUCKET"]
#         self.prefix = os.environ.get("S3_PREFIX", "")
#         self._delete_local = os.environ.get("S3_DELETE_LOCAL", "") == "1"
#         self._local = threading.local()          # boto3 clients are not guaranteed thread-safe: one per thread
#         self._boto3, self._boto_cfg = boto3, BotoConfig(
#             retries={"max_attempts": 5, "mode": "adaptive"}, max_pool_connections=8)
#         self._endpoint = os.environ.get("S3_ENDPOINT_URL") or None
#
#     def _client(self):
#         c = getattr(self._local, "client", None)
#         if c is None:
#             c = self._local.client = self._boto3.client(
#                 "s3", endpoint_url=self._endpoint, config=self._boto_cfg)
#         return c
#
#     def put(self, local_path: str, rel_key: str) -> Optional[str]:
#         key = f"{self.prefix}{rel_key}"
#         self._client().upload_file(local_path, self.bucket, key,
#                                    ExtraArgs={"ContentType": "application/pdf"})
#         # verify the object really landed with the same size before anyone deletes the local copy
#         head = self._client().head_object(Bucket=self.bucket, Key=key)
#         if head["ContentLength"] != os.path.getsize(local_path):
#             raise IOError("remote size mismatch after upload")
#         return f"s3://{self.bucket}/{key}"
#
#     def remove_local_after_put(self) -> bool:
#         return self._delete_local
