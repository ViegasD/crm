"""Reconcile privacy in an isolated PostgreSQL restore and recover allowed S3 objects."""

import argparse
import asyncio
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import sys
from tempfile import mkstemp
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.services import privacy_recovery as recovery
from app.services import privacy_storage_recovery as storage


CAPTURE_INDEX = "capture.complete.json"


class CaptureIndex(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch_id: UUID
    captured_at: AwareDatetime
    workspaces: list[UUID] = Field(min_length=1, max_length=recovery.MAX_ROWS)


@dataclass
class RestoreScope:
    pack: recovery.RecoveryPack
    blocks: set[str]
    entries: dict[str, storage.StorageEntry]
    excluded: int


def aware_time(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Informe uma data ISO 8601 com fuso horário.")


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture", help="Capturar os marcadores de privacidade da origem.")
    capture.add_argument("--workspace", type=UUID, required=True)
    capture.add_argument("--output", type=Path, required=True)
    capture_all = commands.add_parser("capture-all", help="Capturar todos os workspaces no mesmo snapshot.")
    capture_all.add_argument("--output", type=Path, required=True, help="Diretório novo para os manifestos criptografados.")
    restore_all = commands.add_parser("restore-all", help="Recuperar todos os workspaces do backup em um bucket isolado.")
    restore_all.add_argument("--manifests", type=Path, required=True)
    restore_all.add_argument("--inventories", type=Path, required=True)
    restore_all.add_argument("--required-through", type=aware_time, required=True)
    restore_all.add_argument("--output", type=Path, required=True)
    restore_all.add_argument("--resume", action="store_true", help="Conferir os objetos já copiados antes de retomar.")
    for name, label in (
        ("replay", "Reaplicar o manifesto em uma base crm_restore_* desconectada."),
        ("filter-storage", "Filtrar o inventário do armazenamento do backup."),
        ("restore-storage", "Copiar e conferir os objetos em um bucket de restauração isolado."),
    ):
        command = commands.add_parser(name, help=label)
        command.add_argument("--workspace", type=UUID, required=True)
        command.add_argument("--manifest", type=Path, required=True)
        command.add_argument("--required-through", type=aware_time, required=True)
        if name != "replay":
            command.add_argument("--inventory", type=Path, required=True)
            command.add_argument("--output", type=Path, required=True)
        if name == "restore-storage":
            command.add_argument("--resume", action="store_true", help="Conferir os objetos já copiados antes de retomar.")
    return parser.parse_args()


def engine_for(var):
    dsn = os.environ.get(var)
    if not dsn:
        raise recovery.RecoveryError(f"Configure {var} para a operação selecionada.")
    try:
        url = make_url(dsn)
    except (ValueError, SQLAlchemyError):
        raise recovery.RecoveryError("Verifique o endereço PostgreSQL da operação.") from None
    if url.get_backend_name() != "postgresql":
        raise recovery.RecoveryError("Use PostgreSQL para a recuperação.")
    return create_async_engine(url.set(drivername="postgresql+asyncpg"), echo=False, hide_parameters=True)


def write_private(path: Path, data: bytes):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


@contextmanager
def prepared_receipt(path: Path):
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)
    fd, temporary = mkstemp(prefix=".crm-receipt-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            yield file
        os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_pack(path, key, workspace_id, required_through):
    try:
        with path.open("rb") as file:
            return recovery.open_pack(file.read(recovery.MAX_PACK_BYTES + 1), key, workspace_id, required_through)
    except FileNotFoundError:
        raise recovery.RecoveryError(f"Falta o manifesto do workspace {workspace_id}.") from None


async def capture_all(db, output, key):
    captured = await recovery.begin_capture(db)
    workspaces = await recovery.workspace_ids(db)
    if not workspaces:
        raise recovery.RecoveryError("A base de origem não contém workspaces para capturar.")
    batch = CaptureIndex(batch_id=uuid4(), captured_at=captured, workspaces=workspaces)
    output.mkdir(mode=0o700)
    for workspace_id in workspaces:
        pack = await recovery.capture_workspace(db, workspace_id, captured, batch_id=batch.batch_id)
        write_private(output / f"{workspace_id}.bundle", recovery.seal_pack(pack, key))
    return batch


def read_capture_index(directory):
    try:
        with (directory / CAPTURE_INDEX).open("rb") as file:
            data = file.read(recovery.MAX_PACK_BYTES + 1)
        if len(data) > recovery.MAX_PACK_BYTES:
            raise ValueError("oversized index")
        index = CaptureIndex.model_validate_json(data)
    except (FileNotFoundError, ValueError):
        raise recovery.RecoveryError("A captura em lote está incompleta ou possui índice inválido.") from None
    if len(set(index.workspaces)) != len(index.workspaces):
        raise recovery.RecoveryError("O índice da captura repete um workspace.")
    return index


def inventory_records(path: Path):
    if path.stat().st_size > recovery.MAX_PACK_BYTES:
        raise recovery.RecoveryError("Revise o tamanho do inventário antes de recuperar os objetos.")
    total = 0
    with path.open(encoding="utf-8") as records:
        for line in records:
            if not line.strip():
                continue
            if len(line.encode()) > 8192 or total >= recovery.MAX_ROWS:
                raise recovery.RecoveryError("Há entradas demais ou entradas inválidas no inventário.")
            total += 1
            try:
                yield storage.StorageEntry.model_validate_json(line)
            except ValidationError:
                raise recovery.RecoveryError("Use um objeto JSON por linha com chave, versão e SHA-256 quando aplicável.") from None


def inventory_output(path: Path, workspace_id: UUID, blocks: set[str]):
    total = 0
    output = bytearray()
    for item in inventory_records(path):
        total += 1
        if next(recovery.allowed_entries([item.key], workspace_id, blocks), None) is not None:
            output.extend(item.model_dump_json(exclude_none=True).encode() + b"\n")
    return bytes(output), {"entries": total, "allowed": output.count(b"\n"), "excluded": total - output.count(b"\n")}


def selected_inventory(path, workspace_id, blocks):
    selected = {}
    excluded = 0
    for item in inventory_records(path):
        if next(recovery.allowed_entries([item.key], workspace_id, blocks), None) is None:
            excluded += 1
            continue
        if item.version_id in (None, "null") and item.sha256 is None:
            raise recovery.RecoveryError("Informe o SHA-256 do backup para cada chave sem versão imutável.")
        if item.key in selected and selected[item.key] != item:
            raise recovery.RecoveryError("Selecione uma única versão e impressão digital por chave.")
        selected[item.key] = item
    return selected, excluded


async def transfer_storage(db, scopes, *, resume):
    target = os.environ.get("CRM_PRIVACY_RESTORE_S3_BUCKET")
    entries = {}
    for scope in scopes:
        await recovery.reconcile_storage_references(db, scope.pack.workspace_id, scope.entries.keys(), target)
        entries.update(scope.entries)
    # Keep the advisory lock until the storage client finishes, including on interruption.
    result = storage.copy_inventory(entries, resume=resume)
    reports = []
    for scope in scopes:
        pack = scope.pack
        if await recovery.verified_storage_blocks(db, pack) != scope.blocks:
            raise recovery.RecoveryError("As retiradas de arquivos mudaram durante a cópia.")
        relinked = await recovery.reconcile_storage_references(
            db, pack.workspace_id, scope.entries.keys(), result["destination_bucket"], relink=True,
        )
        reports.append({
            "excluded": scope.excluded, "attachments_relinked": relinked, "workspace_id": str(pack.workspace_id),
            "capture_id": str(pack.capture_id), "captured_at": pack.captured_at.isoformat(),
            "selected_objects": len(scope.entries),
        })
        await recovery.record_storage_verification(db, pack, {
            "destination_bucket": result["destination_bucket"], "verified_sha256": result["verified_sha256"],
            "selected_objects": len(scope.entries), "excluded": scope.excluded,
        })
    return result, reports


async def restore_all(db, args, key):
    await recovery.require_staging(db)
    batch = read_capture_index(args.manifests)
    workspaces = await recovery.workspace_ids(db)
    source_workspaces = set(batch.workspaces)
    if not workspaces or not source_workspaces.issuperset(workspaces):
        raise recovery.RecoveryError("A captura precisa cobrir todos os workspaces presentes no banco restaurado.")

    packs = {}
    required_workspaces = set(workspaces)
    for workspace_id in batch.workspaces:
        pack = read_pack(args.manifests / f"{workspace_id}.bundle", key, workspace_id, args.required_through)
        if pack.batch_id != batch.batch_id or pack.captured_at != batch.captured_at:
            raise recovery.RecoveryError("Os manifestos precisam pertencer ao mesmo snapshot da captura em lote.")
        if workspace_id in required_workspaces:
            packs[workspace_id] = pack

    scopes = []
    for workspace_id in workspaces:
        pack = packs[workspace_id]
        await recovery.replay(db, pack)
        blocks = await recovery.verified_storage_blocks(db, pack)
        try:
            entries, excluded = selected_inventory(args.inventories / f"{workspace_id}.jsonl", workspace_id, blocks)
        except FileNotFoundError:
            raise recovery.RecoveryError(f"Falta o inventário do workspace {workspace_id}.") from None
        scopes.append(RestoreScope(pack, blocks, entries, excluded))
    result, reports = await transfer_storage(db, scopes, resume=args.resume)
    if await recovery.workspace_ids(db) != workspaces:
        raise recovery.RecoveryError("Os workspaces da base restaurada mudaram durante a operação.")
    return {
        **result, "batch_id": str(batch.batch_id), "workspaces": reports,
        "excluded": sum(scope.excluded for scope in scopes), "source_only_workspaces": len(source_workspaces) - len(scopes),
        "attachments_relinked": sum(report["attachments_relinked"] for report in reports),
    }


async def execute(args):
    key = recovery.decode_key(os.environ.get("CRM_PRIVACY_RECOVERY_KEY", ""))
    if args.command in ("capture", "capture-all"):
        engine = engine_for("CRM_PRIVACY_SOURCE_DATABASE_URL")
        try:
            async with AsyncSession(engine) as db:
                async with db.begin():
                    if args.command == "capture-all":
                        batch = await capture_all(db, args.output, key)
                    else:
                        pack = await recovery.capture(db, args.workspace)
        finally:
            await engine.dispose()
        if args.command == "capture-all":
            write_private(args.output / CAPTURE_INDEX, batch.model_dump_json().encode() + b"\n")
            return {"batch_id": str(batch.batch_id), "captured_at": batch.captured_at.isoformat(),
                    "workspaces": len(batch.workspaces)}
        write_private(args.output, recovery.seal_pack(pack, key))
        return {"subjects": len(pack.subjects), "group_messages": len(pack.group_messages),
                "attachment_blocks": len(pack.fingerprints), "captured_at": pack.captured_at.isoformat()}

    copy = args.command in ("restore-storage", "restore-all")
    result = None
    with (prepared_receipt(args.output) if copy else nullcontext()) as proof:
        engine = engine_for("CRM_PRIVACY_RESTORE_DATABASE_URL")
        try:
            async with AsyncSession(engine, expire_on_commit=False) as db:
                async with db.begin():
                    if args.command == "restore-all":
                        result = await restore_all(db, args, key)
                    else:
                        pack = read_pack(args.manifest, key, args.workspace, args.required_through)
                        if args.command == "replay":
                            return await recovery.replay(db, pack)
                        blocks = await recovery.verified_storage_blocks(db, pack)
                        if copy:
                            entries, excluded = selected_inventory(args.inventory, pack.workspace_id, blocks)
                            copied, (report,) = await transfer_storage(
                                db, [RestoreScope(pack, blocks, entries, excluded)], resume=args.resume,
                            )
                            result = {**copied, **report}
                    if proof is not None:
                        proof.write((json.dumps(result, ensure_ascii=False) + "\n").encode())
                        proof.flush()
                        os.fsync(proof.fileno())
        finally:
            await engine.dispose()
    if result is not None:
        return result
    output, counts = inventory_output(args.inventory, args.workspace, blocks)
    write_private(args.output, output)
    return counts


def main():
    try:
        result = asyncio.run(execute(arguments()))
    except recovery.RecoveryError as error:
        print(str(error), file=sys.stderr)
        return 1
    except HTTPException as error:
        print(f"Recuperação interrompida sem liberação. {error.detail}", file=sys.stderr)
        return 1
    except FileExistsError:
        print("O destino de saída já existe. Use outro nome.", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, SQLAlchemyError):
        print("A operação não foi concluída. Revise a base ou o arquivo em um ambiente privado.", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
