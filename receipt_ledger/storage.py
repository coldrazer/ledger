"""Where file bytes live. The Mac app keeps them in the local vault (read-only files named by their SHA-256);
the hosted service keeps them in a private S3 bucket (SSE encryption, presigned uploads and downloads).
Choose with RL_STORAGE=s3 plus RL_S3_BUCKET (and optionally RL_S3_PREFIX, RL_S3_ENDPOINT, AWS_REGION)."""
import os
import tempfile
from pathlib import Path

from .config import paths


class LocalStorage:
    kind = "local"

    def path(self, key: str) -> Path:
        p = (paths.vault / key).resolve()
        if paths.vault.resolve() not in p.parents:
            raise ValueError("Bad storage key")
        return p

    def put(self, key: str, data: bytes, content_type: str | None = None, readonly=True):
        dest = self.path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            return
        fd, tmp = tempfile.mkstemp(dir=dest.parent)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dest)
        if readonly:
            os.chmod(dest, 0o400)

    def get(self, key: str) -> bytes:
        return self.path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self.path(key).exists()

    def delete(self, key: str):
        p = self.path(key)
        if p.exists():
            os.chmod(p, 0o600)
            p.unlink()

    def presign_put(self, key, content_type, max_bytes, expires=600):
        return None  # uploads go through the app

    def presign_get(self, key, filename, expires=300):
        return None


class S3Storage:
    kind = "s3"

    def __init__(self, bucket=None, prefix=None, endpoint=None, region=None, client=None):
        self.bucket = bucket or os.environ["RL_S3_BUCKET"]
        self.prefix = (prefix if prefix is not None else os.environ.get("RL_S3_PREFIX", "")).strip("/")
        if client is None:
            import boto3
            client = boto3.client("s3", endpoint_url=endpoint or os.environ.get("RL_S3_ENDPOINT") or None,
                                  region_name=region or os.environ.get("AWS_REGION") or None)
        self.s3 = client
        self.sse = os.environ.get("RL_S3_SSE", "AES256")  # "aws:kms" with RL_S3_KMS_KEY for a customer key

    def _k(self, key):
        return f"{self.prefix}/{key}" if self.prefix else key

    def put(self, key, data, content_type=None, readonly=True):
        extra = {"ServerSideEncryption": self.sse}
        if self.sse == "aws:kms" and os.environ.get("RL_S3_KMS_KEY"):
            extra["SSEKMSKeyId"] = os.environ["RL_S3_KMS_KEY"]
        self.s3.put_object(Bucket=self.bucket, Key=self._k(key), Body=data,
                           ContentType=content_type or "application/octet-stream", **extra)

    def get(self, key):
        return self.s3.get_object(Bucket=self.bucket, Key=self._k(key))["Body"].read()

    def exists(self, key):
        try:
            self.s3.head_object(Bucket=self.bucket, Key=self._k(key))
            return True
        except Exception:
            return False

    def delete(self, key):
        self.s3.delete_object(Bucket=self.bucket, Key=self._k(key))

    def presign_put(self, key, content_type, max_bytes, expires=600):
        """A browser uploads straight to the bucket; the size cap is enforced by S3 itself."""
        return self.s3.generate_presigned_post(
            Bucket=self.bucket, Key=self._k(key), ExpiresIn=expires,
            Fields={"Content-Type": content_type, "x-amz-server-side-encryption": self.sse},
            Conditions=[{"Content-Type": content_type}, ["content-length-range", 1, max_bytes],
                        {"x-amz-server-side-encryption": self.sse}])

    def presign_get(self, key, filename, expires=300):
        from urllib.parse import quote
        plain = "".join(ch for ch in filename if ch.isprintable() and ch not in '"\\;') or "download"
        return self.s3.generate_presigned_url(
            "get_object", ExpiresIn=expires,
            Params={"Bucket": self.bucket, "Key": self._k(key),
                    "ResponseContentDisposition": f"attachment; filename=\"{plain.encode('ascii', 'replace').decode()}\"; "
                                                  f"filename*=UTF-8''{quote(filename, safe='')}"})


_current = {"s": None}


def get() -> "LocalStorage | S3Storage":
    if _current["s"] is None:
        _current["s"] = S3Storage() if os.environ.get("RL_STORAGE") == "s3" else LocalStorage()
    return _current["s"]


def use(s):
    """Tests and the hosted bootstrap install a backend explicitly."""
    _current["s"] = s
