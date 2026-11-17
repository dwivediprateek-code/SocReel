"""Content-addressed media object storage.

Two backends:

* LocalObjectStore — files under `objects/<sha-prefix>/<sha256>`, written once
  and hard-linked from `media/` when possible. This reduces the local-path
  dependency and gives a migration path to S3.
* S3ObjectStore — S3-compatible bucket via boto3. It is selected only when
  SOCREEL_S3_BUCKET is set and boto3 is importable.

The store never accepts a caller-supplied path as a key; keys are SHA-256 hex.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path

LOGGER = logging.getLogger("personal-poster")
ROOT = Path(__file__).resolve().parent
DEFAULT_OBJECT_DIR = ROOT / "objects"


class LocalObjectStore:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def key_for(self, data):
        return hashlib.sha256(data).hexdigest()

    def path(self, key):
        key = str(key or "")
        if len(key) != 64 or any(char not in "0123456789abcdef" for char in key):
            raise ValueError("Invalid object key.")
        return self.root / key[:2] / key

    def exists(self, key):
        try:
            return self.path(key).is_file()
        except ValueError:
            return False

    def put_bytes(self, data):
        key = self.key_for(data)
        target = self.path(key)
        if target.is_file():
            return key
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=str(target.parent), prefix=".object-")
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        return key

    def put_path(self, path, key=None):
        source = Path(path)
        if not source.is_file():
            raise FileNotFoundError(source)
        data_key = key or self.sha256_path(source)
        target = self.path(data_key)
        if target.is_file():
            return data_key
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.link(source, target)
        except OSError:
            shutil.copy2(source, target)
            os.chmod(target, 0o600)
        return data_key

    def sha256_path(self, path):
        digest = hashlib.sha256()
        with Path(path).open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def read(self, key):
        return self.path(key).read_bytes()

    def delete(self, key):
        try:
            self.path(key).unlink()
            return True
        except OSError:
            return False

    def verify(self, key):
        path = self.path(key)
        if not path.is_file():
            return False
        return self.sha256_path(path) == key


class S3ObjectStore:
    def __init__(self, bucket, prefix="", endpoint=None, region=None):
        try:
            import boto3
        except ImportError as error:
            raise RuntimeError("S3 object storage needs boto3 installed.") from error
        self.bucket = bucket
        self.prefix = str(prefix or "").strip("/")
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint or None,
            region_name=region or None,
        )

    def key_for(self, data):
        return hashlib.sha256(data).hexdigest()

    def _name(self, key):
        key = str(key or "")
        if len(key) != 64 or any(char not in "0123456789abcdef" for char in key):
            raise ValueError("Invalid object key.")
        return f"{self.prefix}/{key}" if self.prefix else key

    def exists(self, key):
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._name(key))
            return True
        except Exception:
            return False

    def put_bytes(self, data):
        key = self.key_for(data)
        self.client.put_object(Bucket=self.bucket, Key=self._name(key), Body=data)
        return key

    def put_path(self, path, key=None):
        key = key or LocalObjectStore(Path(tempfile.gettempdir())).sha256_path(path)
        self.client.upload_file(str(path), self.bucket, self._name(key))
        return key

    def read(self, key):
        response = self.client.get_object(Bucket=self.bucket, Key=self._name(key))
        return response["Body"].read()

    def delete(self, key):
        self.client.delete_object(Bucket=self.bucket, Key=self._name(key))
        return True

    def verify(self, key):
        return self.exists(key)


STORE = LocalObjectStore(DEFAULT_OBJECT_DIR)
OBJECT_DIR = DEFAULT_OBJECT_DIR
S3_BUCKET = ""
S3_PREFIX = ""
S3_ENDPOINT = ""
S3_REGION = ""


def configure(values=None):
    global STORE, OBJECT_DIR, S3_BUCKET, S3_PREFIX, S3_ENDPOINT, S3_REGION
    values = values or {}
    bucket = str(os.environ.get("SOCREEL_S3_BUCKET") or values.get("SOCREEL_S3_BUCKET") or "").strip()
    OBJECT_DIR = Path(
        os.environ.get("SOCREEL_OBJECT_DIR")
        or values.get("SOCREEL_OBJECT_DIR")
        or DEFAULT_OBJECT_DIR
    ).expanduser()
    if bucket:
        try:
            STORE = S3ObjectStore(
                bucket,
                prefix=os.environ.get("SOCREEL_S3_PREFIX") or values.get("SOCREEL_S3_PREFIX") or "",
                endpoint=os.environ.get("SOCREEL_S3_ENDPOINT") or values.get("SOCREEL_S3_ENDPOINT") or "",
                region=os.environ.get("SOCREEL_S3_REGION") or values.get("SOCREEL_S3_REGION") or "",
            )
            S3_BUCKET = bucket
            S3_PREFIX = str(os.environ.get("SOCREEL_S3_PREFIX") or values.get("SOCREEL_S3_PREFIX") or "")
            S3_ENDPOINT = str(os.environ.get("SOCREEL_S3_ENDPOINT") or values.get("SOCREEL_S3_ENDPOINT") or "")
            S3_REGION = str(os.environ.get("SOCREEL_S3_REGION") or values.get("SOCREEL_S3_REGION") or "")
            LOGGER.info("object storage: s3 bucket=%s", bucket)
            return True
        except Exception as error:
            LOGGER.warning("object storage fell back to local: %s", error)
    STORE = LocalObjectStore(OBJECT_DIR)
    return False


def is_s3():
    return isinstance(STORE, S3ObjectStore)


def object_path(key):
    if isinstance(STORE, LocalObjectStore):
        return STORE.path(key)
    return None
