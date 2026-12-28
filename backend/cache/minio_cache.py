import io
from minio import Minio
from backend.cache_local import make_build_key


class MinioCache:

    def __init__(self, endpoint, access, secret, bucket="fester-cache"):
        """Lazily connect: stores config, defers Minio client construction
        until first use so missing/unreachable MinIO doesn't crash imports."""
        self._endpoint = endpoint
        self._access = access
        self._secret = secret
        self._bucket = bucket
        self._client = None

    def _ensure_client(self):
        if self._client is None:
            self._client = Minio(
                self._endpoint,
                access_key=self._access,
                secret_key=self._secret,
                secure=False,
            )
            if not self._client.bucket_exists(self._bucket):
                try:
                    self._client.make_bucket(self._bucket)
                except Exception:
                    pass  # bucket creation may fail; we'll catch on put/get

    def put(self, key, data):
        self._ensure_client()
        stream = io.BytesIO(data.encode() if isinstance(data, str) else data)

        self._client.put_object(
            self._bucket,
            key,
            stream,
            length=len(stream.getvalue())
        )

    def get(self, key):
        self._ensure_client()
        try:
            response = self._client.get_object(self._bucket, key)
            return response.read()
        except Exception:
            return None

    def exists(self, key):
        try:
            self._ensure_client()
            self._client.stat_object(self._bucket, key)
            return True
        except Exception:
            return False
