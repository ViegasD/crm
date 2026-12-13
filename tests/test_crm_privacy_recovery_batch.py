"""Restore two synthetic CRM workspaces into one staging database and S3 bucket."""

import asyncio
import base64
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

import test_crm_privacy as fixture


@unittest.skipUnless(os.getenv("RUN_CRM_PRIVACY_PG") == "1", "requires disposable loopback PostgreSQL")
class BatchRecoveryTests(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixture.PrivacyTests.setUpClass.__func__)
    asyncSetUp = fixture.PrivacyTests.asyncSetUp

    async def test_captures_once_and_restores_each_workspace_atomically(self):
        from sqlalchemy import func, select
        from sqlalchemy.engine import make_url
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        from app.models.audit import SecurityAuditLog
        from app.models.contact import Contact
        from app.models.conversation import CannedResponse
        from app.models.privacy import PrivacyRestoreFileBlock, PrivacySubject
        from app.models.workspace import Workspace
        from app.privacy_recovery import CAPTURE_INDEX, read_pack
        from app.services.privacy_recovery import RECEIPT_ACTION, STORAGE_RECEIPT_ACTION, seal_pack

        source = make_url(self.url)
        self.assertEqual(source.host, "127.0.0.1")
        staging = source.set(database="crm_restore_batch_" + uuid4().hex)
        pg_bin = Path(os.getenv("PG_TEST_BIN", r"C:\Program Files\PostgreSQL\16\bin"))

        def tool(name):
            candidate = shutil.which(name) or str(pg_bin / (name + ".exe"))
            if not Path(candidate).is_file():
                self.skipTest(f"Disposable batch recovery requires {name}")
            return candidate

        pg_dump, pg_restore, createdb, dropdb = map(tool, ("pg_dump", "pg_restore", "createdb", "dropdb"))
        address = ("-h", source.host, "-p", str(source.port), "-U", source.username)
        temp = TemporaryDirectory(prefix="crm-restore-all-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        dump, manifests, inventories, proof = (
            root / "snapshot.dump", root / "manifests", root / "inventories", root / "proof.json",
        )
        inventories.mkdir()
        workspaces = sorted([self.org, self.other])
        keys = {workspace: f"{workspace}/uploads/{uuid4()}/guide.pdf" for workspace in workspaces}
        removed = {workspace: f"{workspace}/uploads/{uuid4()}/withdrawn.pdf" for workspace in workspaces}
        template_ids = {workspace: uuid4() for workspace in workspaces}
        async with self.sessions.begin() as db:
            db.add_all([
                CannedResponse(id=template_ids[workspace], workspace_id=workspace, title="Fixture", shortcut="help",
                               content="Informações do serviço", attachments=[{
                                   "key": keys[workspace], "bucket": "crm-media", "url": "https://old.example.invalid",
                               }]) for workspace in workspaces
            ])

        async def run(*params, env=None):
            result = await asyncio.to_thread(
                subprocess.run, params, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            return result

        snap = await run(pg_dump, *address, "-Fc", "-d", source.database, "-f", str(dump))
        self.assertEqual(snap.returncode, 0, snap.stderr)
        created = await run(createdb, *address, staging.database)
        self.assertEqual(created.returncode, 0, created.stderr)
        self.addCleanup(subprocess.run, [dropdb, *address, "--if-exists", "--force", staging.database],
                        check=True, capture_output=True)
        restored = await run(pg_restore, *address, "-d", staging.database, str(dump))
        self.assertEqual(restored.returncode, 0, restored.stderr)

        new_workspace = uuid4()
        now = datetime.now(timezone.utc)
        async with self.sessions.begin() as db:
            db.add(Workspace(id=new_workspace, slug=new_workspace.hex, name="Created after backup"))
            db.add_all([
                PrivacySubject(workspace_id=workspace, contact_id=contact, consent="withdrawn", anonymized_at=now)
                for workspace, contact in ((self.org, self.contact), (self.other, self.foreign_contact))
            ])
            db.add_all([
                PrivacyRestoreFileBlock(workspace_id=workspace, fingerprint=sha256(removed[workspace].encode()).hexdigest())
                for workspace in workspaces
            ])

        key = os.urandom(32)
        required = now - timedelta(seconds=1)
        env = {
            **os.environ,
            "CRM_PRIVACY_RECOVERY_KEY": base64.b64encode(key).decode(),
            "CRM_PRIVACY_SOURCE_DATABASE_URL": self.url,
            "CRM_PRIVACY_RESTORE_DATABASE_URL": staging.render_as_string(hide_password=False),
        }
        cli = (sys.executable, "-B", "-m", "app.privacy_recovery")
        capture = await run(*cli, "capture-all", "--output", str(manifests), env=env)
        self.assertEqual(capture.returncode, 0, capture.stderr)
        self.assertEqual(json.loads(capture.stdout)["workspaces"], 3)
        packs = [read_pack(manifests / f"{workspace}.bundle", key, workspace, required)
                 for workspace in [*workspaces, new_workspace]]
        self.assertEqual(len({pack.batch_id for pack in packs}), 1)
        self.assertEqual(len({pack.captured_at for pack in packs}), 1)
        self.assertEqual(len({pack.capture_id for pack in packs}), 3)
        restore = (*cli, "restore-all", "--manifests", str(manifests), "--inventories", str(inventories),
                   "--required-through", required.isoformat(), "--output", str(proof))
        index = manifests / CAPTURE_INDEX
        original_index = index.read_bytes()
        index.unlink()
        incomplete_index = await run(*restore, env=env)
        self.assertNotEqual(incomplete_index.returncode, 0)
        self.assertIn("captura em lote está incompleta", incomplete_index.stderr)
        index.write_bytes(original_index)
        extra_manifest = manifests / f"{new_workspace}.bundle"
        original = extra_manifest.read_bytes()
        extra_manifest.unlink()
        missing = await run(*restore, env=env)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("Falta o manifesto", missing.stderr)
        mixed_pack = packs[-1].model_copy(update={"batch_id": uuid4()})
        extra_manifest.write_bytes(seal_pack(mixed_pack, key))
        mixed = await run(*restore, env=env)
        self.assertNotEqual(mixed.returncode, 0)
        self.assertIn("mesmo snapshot", mixed.stderr)
        extra_manifest.write_bytes(original)
        incomplete_inventory = await run(*restore, env=env)
        self.assertNotEqual(incomplete_inventory.returncode, 0)
        self.assertIn("Falta o inventário", incomplete_inventory.stderr)
        self.assertFalse(proof.exists())

        engine = create_async_engine(staging, poolclass=NullPool)
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def assert_rolled_back():
            async with sessions() as db:
                self.assertEqual((await db.get(Contact, self.contact)).name, "Synthetic Person")
                self.assertEqual((await db.get(Contact, self.foreign_contact)).name, "Foreign synthetic contact")
                self.assertEqual(await db.scalar(select(func.count()).select_from(SecurityAuditLog).where(
                    SecurityAuditLog.action.in_((RECEIPT_ACTION, STORAGE_RECEIPT_ACTION)),
                )), 0)

        await assert_rolled_back()
        port = os.getenv("CRM_PRIVACY_TEST_S3_PORT")
        if not port:
            return
        import boto3

        endpoint = f"http://127.0.0.1:{int(port)}"
        backup, target = "batch-backup-" + uuid4().hex, "crm-restore-batch-" + uuid4().hex
        client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                              aws_access_key_id="fixture-admin", aws_secret_access_key="fixture-secret")
        self.addCleanup(client.close)
        for bucket in (backup, target):
            client.create_bucket(Bucket=bucket)
        env.update({
            "CRM_PRIVACY_BACKUP_S3_BUCKET": backup, "CRM_PRIVACY_RESTORE_S3_BUCKET": target,
            "CRM_PRIVACY_BACKUP_S3_ENDPOINT": endpoint, "CRM_PRIVACY_RESTORE_S3_ENDPOINT": endpoint,
            "CRM_PRIVACY_BACKUP_S3_ACCESS_KEY": "fixture-read", "CRM_PRIVACY_BACKUP_S3_SECRET_KEY": "fixture-secret",
            "CRM_PRIVACY_RESTORE_S3_ACCESS_KEY": "fixture-write", "CRM_PRIVACY_RESTORE_S3_SECRET_KEY": "fixture-secret",
        })
        payloads = {workspace: f"Authorized file {workspace}".encode() for workspace in workspaces}
        for workspace in workspaces:
            data = [
                {"key": keys[workspace], "sha256": sha256(payloads[workspace]).hexdigest()},
                {"key": removed[workspace], "version_id": "withdrawn"},
            ]
            (inventories / f"{workspace}.jsonl").write_text("\n".join(json.dumps(row) for row in data), encoding="utf-8")

        client.put_object(Bucket=backup, Key=keys[workspaces[0]], Body=payloads[workspaces[0]])
        output_error = await run(*restore[:-1], str(root / "absent-directory" / "proof.json"), env=env)
        self.assertNotEqual(output_error.returncode, 0)
        self.assertEqual(client.list_objects_v2(Bucket=target)["KeyCount"], 0)
        await assert_rolled_back()
        partial = await run(*restore, env=env)
        self.assertNotEqual(partial.returncode, 0, partial.stdout)
        self.assertIn("item 2 de 2", partial.stderr)
        self.assertFalse(proof.exists())
        self.assertEqual(client.list_objects_v2(Bucket=target)["KeyCount"], 1)
        await assert_rolled_back()

        client.put_object(Bucket=backup, Key=keys[workspaces[1]], Body=payloads[workspaces[1]])
        complete = await run(*restore, "--resume", env=env)
        self.assertEqual(complete.returncode, 0, complete.stderr)
        result = json.loads(proof.read_text(encoding="utf-8"))
        self.assertEqual(result, json.loads(complete.stdout))
        self.assertEqual((result["verified"], result["excluded"], result["attachments_relinked"]), (2, 2, 2))
        self.assertEqual((result["source_only_workspaces"], result["resumed_objects"]), (1, 1))
        self.assertEqual({row["workspace_id"] for row in result["workspaces"]}, {str(item) for item in workspaces})
        self.assertTrue(all(row["selected_objects"] == 1 for row in result["workspaces"]))
        self.assertEqual({entry["Key"] for entry in client.list_objects_v2(Bucket=target)["Contents"]}, set(keys.values()))
        async with sessions() as db:
            for workspace, contact_id in ((self.org, self.contact), (self.other, self.foreign_contact)):
                self.assertEqual((await db.get(Contact, contact_id)).name, "Contato anonimizado")
                self.assertEqual((await db.get(CannedResponse, template_ids[workspace])).attachments,
                                 [{"key": keys[workspace], "bucket": target}])
            self.assertEqual(await db.scalar(select(func.count()).select_from(SecurityAuditLog).where(
                SecurityAuditLog.action == RECEIPT_ACTION,
            )), 2)
            receipts = (await db.scalars(select(SecurityAuditLog).where(
                SecurityAuditLog.action == STORAGE_RECEIPT_ACTION,
            ))).all()
            self.assertEqual({log.workspace_id for log in receipts}, set(workspaces))
            self.assertEqual({log.new_value["verified_sha256"] for log in receipts}, {result["verified_sha256"]})
