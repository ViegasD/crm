"""Copy the selected versions from an S3 backup into an isolated restore bucket."""

from contextlib import closing, nullcontext
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
import re
from tempfile import TemporaryFile
from urllib.parse import urlsplit

import boto3
from boto3.exceptions import S3UploadFailedError
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, Field

from app.services.privacy_recovery import Fingerprint, RecoveryError


class StorageEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=1024)
    version_id: str | None = Field(default=None, min_length=1, max_length=1024)
    sha256: Fingerprint | None = None


@dataclass
class Storage:
    bucket: str
    endpoint: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    region: str = "us-east-1"

    @classmethod
    def from_env(cls, side):
        prefix = f"CRM_PRIVACY_{side}_S3"
        values = [os.environ.get(f"{prefix}_{name}", "") for name in ("BUCKET", "ENDPOINT", "ACCESS_KEY", "SECRET_KEY")]
        if not all(values):
            raise RecoveryError(f"Configure BUCKET, ENDPOINT, ACCESS_KEY e SECRET_KEY em {prefix}.")
        try:
            endpoint = urlsplit(values[1])
        except ValueError:
            raise RecoveryError(f"Informe um endereço S3 válido em {prefix}_ENDPOINT.") from None
        if (endpoint.scheme not in ("http", "https") or not endpoint.hostname or endpoint.username is not None
                or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment):
            raise RecoveryError(f"Informe um endereço S3 válido e sem credenciais em {prefix}_ENDPOINT.")
        return cls(*values, region=os.environ.get(f"{prefix}_REGION", "us-east-1"))

    def connect(self):
        return boto3.client(
            "s3", endpoint_url=self.endpoint, region_name=self.region,
            aws_access_key_id=self.access_key, aws_secret_access_key=self.secret_key,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                          connect_timeout=10, read_timeout=60, retries={"mode": "standard", "max_attempts": 3}),
        )


def bucket_versions(client, bucket):
    for page in client.get_paginator("list_object_versions").paginate(Bucket=bucket):
        if page.get("DeleteMarkers"):
            raise RecoveryError("O destino contém marcadores de exclusão.")
        yield from page.get("Versions", [])


def check_uploads(client, bucket):
    uploads = client.list_multipart_uploads(Bucket=bucket, MaxUploads=1)
    if uploads.get("Uploads") or uploads.get("IsTruncated"):
        raise RecoveryError("O destino contém uploads incompletos.")


def object_digest(response, output=None):
    size = 0
    digest = sha256()
    with closing(response["Body"]) as body:
        for chunk in body.iter_chunks(chunk_size=1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
            if output is not None:
                output.write(chunk)
    if size != response["ContentLength"]:
        raise RecoveryError("O tamanho recebido difere do tamanho informado pelo armazenamento.")
    return size, digest.hexdigest()


def stage_object(source, source_bucket, target, target_bucket, entry, *, existing):
    version = {"VersionId": entry.version_id} if entry.version_id is not None else {}
    with (nullcontext() if existing else TemporaryFile()) as temporary:
        original = source.get_object(Bucket=source_bucket, Key=entry.key, **version)
        size, digest = object_digest(original, temporary)
        if entry.version_id not in (None, "null") and original.get("VersionId") != entry.version_id:
            raise RecoveryError("A versão recebida difere da versão selecionada.")
        if entry.sha256 is not None and digest != entry.sha256:
            raise RecoveryError("O SHA-256 da origem difere do inventário.")
        if existing:
            assert_object(target, target_bucket, entry.key, (size, digest))
        else:
            options = {field: original[field] for field in ("ContentType", "ContentDisposition", "ContentEncoding")
                       if original.get(field)}
            temporary.seek(0)
            target.upload_fileobj(temporary, target_bucket, entry.key, ExtraArgs=options)
    return size, digest


def assert_object(client, bucket, key, expected):
    if object_digest(client.get_object(Bucket=bucket, Key=key)) != expected:
        raise RecoveryError("O arquivo relido no destino difere do backup.")


def staged_inventory(client, bucket, allowed):
    seen = {}
    for entry in bucket_versions(client, bucket):
        key = entry["Key"]
        if key not in allowed or key in seen:
            raise RecoveryError("O destino contém objetos ou versões fora da cópia verificada.")
        seen[key] = (entry.get("VersionId"), entry.get("ETag"), entry.get("Size"))
    check_uploads(client, bucket)
    return seen


def copy_inventory(entries, *, resume=False):
    source = Storage.from_env("BACKUP")
    destination = Storage.from_env("RESTORE")
    if (source.bucket == destination.bucket or source.access_key == destination.access_key
            or re.fullmatch(r"crm-restore-[a-z0-9][a-z0-9-]{0,50}", destination.bucket) is None):
        raise RecoveryError("Use credenciais distintas e um bucket crm-restore-<identificador> exclusivo.")
    phase = "abertura dos buckets"
    try:
        with closing(source.connect()) as reader, closing(destination.connect()) as writer:
            existing = staged_inventory(writer, destination.bucket, entries)
            if existing and not resume:
                raise RecoveryError("O bucket de destino precisa estar vazio.")
            expected = {}
            keys = sorted(existing) + sorted(entries.keys() - existing.keys())
            for index, key in enumerate(keys, 1):
                phase = f"leitura do item {index} de {len(entries)}"
                expected[key] = stage_object(reader, source.bucket, writer, destination.bucket,
                                             entries[key], existing=key in existing)
            phase = "inventário final do destino"
            final = staged_inventory(writer, destination.bucket, entries)
            if final.keys() != entries.keys():
                raise RecoveryError("O destino está incompleto.")
            receipt = sha256()
            bytes_verified = 0
            for index, key in enumerate(sorted(expected), 1):
                phase = f"releitura do item {index} de {len(entries)} no destino"
                size, digest = expected[key]
                assert_object(writer, destination.bucket, key, (size, digest))
                bytes_verified += size
                receipt.update(json.dumps([key, entries[key].version_id, size, digest], separators=(",", ":")).encode() + b"\n")
            phase = "conferência final do destino"
            if staged_inventory(writer, destination.bucket, entries) != final:
                raise RecoveryError("O destino mudou durante a verificação.")
    except (ClientError, BotoCoreError, S3UploadFailedError):
        raise RecoveryError(f"Falha de armazenamento durante {phase}. Confira o backup e o bucket isolado.") from None
    return {"source_bucket": source.bucket, "destination_bucket": destination.bucket, "verified": len(entries),
            "bytes_verified": bytes_verified, "verified_sha256": receipt.hexdigest(), "resumed_objects": len(existing)}
