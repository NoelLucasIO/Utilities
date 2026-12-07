"""S3 client for the data profile: botocore (Signature V4 done properly), path-style, signing
region = the VSP One Object region name. botocore is synchronous, so calls run in a thread.

InvalidAccessKeyId / SignatureDoesNotMatch trip the latch: a revoked or wrong key never starts
working by retrying, and a stream of failures only fills the audit log.
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

import botocore.session
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .config import ClusterConfig
from .latch import Latch

_AUTH_CODES = {"InvalidAccessKeyId", "SignatureDoesNotMatch", "InvalidToken", "AccessDenied:credentials"}


class S3Error(Exception):
    def __init__(self, op: str, code: str, message: str, status: Optional[int] = None):
        self.op, self.code, self.message, self.status = op, code, message, status
        super().__init__(f"S3 {op}: {code}" + (f" (HTTP {status})" if status else "") + (f": {message}" if message else ""))


class S3Client:
    def __init__(self, cluster: ClusterConfig, *, state_dir: Optional[str] = None, client: Any = None):
        self.cluster = cluster
        self.latch = Latch(f"s3-{cluster.name}", (cluster.name, cluster.access_domain,
                                                 cluster.s3_access_key, cluster.s3_secret_key), state_dir)
        if client is None:
            session = botocore.session.get_session()
            verify: Any = cluster.ca_file if cluster.ca_file else cluster.verify_tls
            cfg = Config(signature_version="s3v4", s3={"addressing_style": "path"},
                         retries={"max_attempts": 3, "mode": "standard"}, connect_timeout=10, max_pool_connections=20,
                         read_timeout=60, region_name=cluster.region)
            client = session.create_client(
                "s3", region_name=cluster.region, endpoint_url=cluster.s3_endpoint,
                aws_access_key_id=cluster.s3_access_key, aws_secret_access_key=cluster.s3_secret_key,
                config=cfg, verify=verify)
        self._client = client
        self._tables: Any = None

    async def call(self, op: str, **kwargs: Any) -> dict:
        self.latch.check()

        def run() -> dict:
            return getattr(self._client, op)(**kwargs)
        try:
            resp = await asyncio.get_running_loop().run_in_executor(None, run)
        except ClientError as exc:
            err = exc.response.get("Error", {})
            code = err.get("Code", "Unknown")
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in _AUTH_CODES:
                raise self.latch.trip(f"S3 rejected the access key ({code})") from None
            raise S3Error(op, code, err.get("Message", ""), status) from None
        except BotoCoreError as exc:
            raise S3Error(op, type(exc).__name__, str(exc)[:300]) from None
        if isinstance(resp, dict):
            resp.pop("ResponseMetadata", None)
        return resp

    def presign(self, bucket: str, key: str, expires: int) -> str:
        self.latch.check()
        return self._client.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key},
                                                   ExpiresIn=expires)

    def reset_latch(self) -> None:
        self.latch.reset()
