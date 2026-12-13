"""Synthetic PostgreSQL backup/restore reconciliation, including CLI guards."""

import asyncio
import base64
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
class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixture.PrivacyTests.setUpClass.__func__)
    asyncSetUp = fixture.PrivacyTests.asyncSetUp
    create = fixture.PrivacyTests.create
    verify = fixture.PrivacyTests.verify

    async def test_replays_proven_privacy_changes_and_filters_all_file_versions(self):
        from datetime import datetime, timedelta, timezone

        from sqlalchemy import delete, select
        from sqlalchemy.engine import make_url
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        from app.models import ChannelAccount, Contact, Conversation, Message
        from app.models.commercial import GroupTask
        from app.models.conversation import CannedResponse
        from app.models.contact import ContactPhone
        from app.models.enums import ChannelType, ConversationStatus, SenderType, WhatsAppProvider
        from app.models.privacy import PrivacyRestoreFileBlock, PrivacySubject
        from app.services import privacy_attachments, privacy_recovery as recovery

        source = make_url(self.url)
        self.assertEqual(source.host, "127.0.0.1")
        staging_name = "crm_restore_fixture_" + uuid4().hex
        staging_url = source.set(database=staging_name)
        pg_bin = Path(os.getenv("PG_TEST_BIN", r"C:\Program Files\PostgreSQL\16\bin"))

        def tool(name):
            candidate = shutil.which(name) or str(pg_bin / (name + ".exe"))
            if not Path(candidate).is_file():
                self.skipTest(f"Disposable backup round trip requires {name}")
            return candidate

        pg_dump, pg_restore, createdb, dropdb = map(tool, ("pg_dump", "pg_restore", "createdb", "dropdb"))
        pg_args = ["-h", source.host, "-p", str(source.port), "-U", source.username]
        temp = TemporaryDirectory(prefix="crm-restore-evidence-")
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        dump = directory / "historical.dump"
        manifest = directory / "privacy.bundle"
        inventory = directory / "storage.jsonl"
        allowlist = directory / "allow.jsonl"

        group_id, group_contact, group_channel = uuid4(), uuid4(), uuid4()
        selected, unrelated, direct, revoked_contact = (uuid4() for _ in range(4))
        group_jid = "120363301212345678@g.us"
        legacy_key = f"{self.org}/{direct}/legacy-sensitive.pdf"
        recent_key = f"{self.org}/{direct}/recent-sensitive.pdf"
        untouched_key = f"{self.org}/{unrelated}/unrelated.pdf"
        original_attachment = {"key": untouched_key, "bucket": "crm-media",
                               "url": "https://old.example.invalid/expired", "ready": True}
        async with self.sessions.begin() as db:
            thread = await db.get(Conversation, self.thread)
            thread.status = ConversationStatus.open
            db.add_all([
                Contact(id=group_contact, workspace_id=self.org, name="Synthetic group"),
                Contact(id=revoked_contact, workspace_id=self.org, name="Synthetic revoked contact"),
                ChannelAccount(id=group_channel, workspace_id=self.org, channel_type=ChannelType.whatsapp,
                               provider=WhatsAppProvider.evolution_baileys, display_name="Fixture"),
            ])
            await db.flush()
            db.add(ContactPhone(contact_id=group_contact, workspace_id=self.org, phone=group_jid, is_primary=True))
            db.add(Conversation(id=group_id, workspace_id=self.org, contact_id=group_contact,
                                channel_account_id=group_channel, channel_meta={"is_group": True, "group_jid": group_jid}))
            await db.flush()
            db.add_all([
                Message(id=direct, workspace_id=self.org, conversation_id=self.thread, sender_id=self.contact,
                        sender_type=SenderType.contact, content="Texto privado original",
                        attachments=[{"key": legacy_key, "name": "legacy-sensitive.pdf"}]),
                Message(id=selected, workspace_id=self.org, conversation_id=group_id, sender_id=group_contact,
                        sender_type=SenderType.contact, content="Mensagem coletiva a anonimizar",
                        metadata_={"is_group": True, "group_jid": group_jid,
                                   "group_participant_id": "15550101000@s.whatsapp.net"}),
                Message(id=unrelated, workspace_id=self.org, conversation_id=group_id, sender_id=group_contact,
                        sender_type=SenderType.contact, content="Mensagem de outro participante",
                        attachments=[original_attachment],
                        metadata_={"is_group": True, "group_jid": group_jid,
                                   "group_participant_id": "15550101099@s.whatsapp.net"}),
            ])
            await db.flush()
            db.add(GroupTask(workspace_id=self.org, conversation_id=group_id, source_message_id=selected,
                             request_id=uuid4(), request_fingerprint="a" * 64,
                             participant_id="15550101000@s.whatsapp.net", participant_name="Nome do titular",
                             title="Tarefa com nome do titular", status="open", owner_id=self.admin))

        def run(*params, env=None):
            return subprocess.run(params, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")

        result = await asyncio.to_thread(run, pg_dump, *pg_args, "-Fc", "-d", source.database, "-f", str(dump))
        self.assertEqual(result.returncode, 0, result.stderr)
        result = await asyncio.to_thread(run, createdb, *pg_args, staging_name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.addCleanup(subprocess.run, [dropdb, *pg_args, "--if-exists", "--force", staging_name],
                        check=True, capture_output=True)
        result = await asyncio.to_thread(run, pg_restore, *pg_args, "-d", staging_name, "--no-owner",
                                         "--exit-on-error", str(dump))
        self.assertEqual(result.returncode, 0, result.stderr)

        auth = self.auth["admin"]
        group = await self.create("group_erase")
        await self.verify(group)
        body = {"confirmed_group_phone": "15550101000"}
        scope = await self.client.post(group + "/group-scope", headers=auth, json=body)
        self.assertEqual(scope.status_code, 200, scope.text)
        self.assertEqual(scope.json()["messages"], 1)
        redacted = await self.client.post(group + "/anonymize-group", headers=auth, json=body | {
            "confirmed": True, "scope": scope.json()["scope"],
        })
        self.assertEqual(redacted.status_code, 200, redacted.text)
        async with self.sessions.begin() as db:
            (await db.get(Conversation, self.thread)).status = ConversationStatus.resolved
            (await db.get(Message, direct)).attachments = [{"key": recent_key}]
        individual = await self.create("anonymize")
        await self.verify(individual)
        erased = await self.client.post(individual + "/anonymize", headers=auth, json={"confirmed": True})
        self.assertEqual(erased.status_code, 200, erased.text)
        self.assertEqual(erased.json()["status"], "erasing")
        revoked = self.root + f"/subjects/{revoked_contact}"
        for consent in ("withdrawn", "granted"):
            state = await self.client.patch(revoked, headers=auth, json={"consent": consent})
            self.assertEqual(state.status_code, 200, state.text)

        key = os.urandom(32)
        env = {**os.environ, "CRM_PRIVACY_RECOVERY_KEY": base64.b64encode(key).decode(),
               "CRM_PRIVACY_SOURCE_DATABASE_URL": self.url,
               "CRM_PRIVACY_RESTORE_DATABASE_URL": staging_url.render_as_string(hide_password=False)}
        before_capture = datetime.now(timezone.utc) - timedelta(seconds=1)
        program = (sys.executable, "-B", "-m", "app.privacy_recovery")
        common = ("--workspace", str(self.org), "--manifest", str(manifest),
                  "--required-through", before_capture.isoformat())
        captured = await asyncio.to_thread(run, *program, "capture", "--workspace", str(self.org),
                                           "--output", str(manifest), env=env)
        self.assertEqual(captured.returncode, 0, captured.stderr)
        self.assertEqual(json.loads(captured.stdout)["group_messages"], 1)
        encrypted = manifest.read_bytes()
        self.assertNotIn(str(self.contact).encode(), encrypted)
        self.assertNotIn(b"Texto privado original", encrypted)
        pack = recovery.open_pack(encrypted, key, self.org, before_capture)
        with self.assertRaises(recovery.RecoveryError):
            recovery.open_pack(encrypted[:-1] + bytes([encrypted[-1] ^ 1]), key, self.org, before_capture)
        with self.assertRaises(recovery.RecoveryError):
            recovery.open_pack(encrypted, key, self.other, before_capture)
        with self.assertRaises(recovery.RecoveryError):
            recovery.open_pack(encrypted, key, self.org, pack.captured_at + timedelta(seconds=1))

        wrong = await asyncio.to_thread(run, *program, "replay", *common, env={
            **env, "CRM_PRIVACY_RESTORE_DATABASE_URL": self.url,
        })
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIn("crm_restore_", wrong.stderr)
        inventory.write_text("\n".join(json.dumps({"key": item, "version_id": version}) for item, version in (
            (legacy_key, "1"), (recent_key, "2"), (legacy_key, "3"), (untouched_key, "4"),
        )), encoding="utf-8")
        check = (*program, "filter-storage", *common, "--inventory", str(inventory), "--output", str(allowlist))
        denied = await asyncio.to_thread(run, *check, env=env)
        self.assertNotEqual(denied.returncode, 0)
        self.assertFalse(allowlist.exists())
        receipt = directory / "storage-receipt.json"
        restore = (*program, "restore-storage", *common, "--inventory", str(inventory), "--output", str(receipt))
        denied = await asyncio.to_thread(run, *restore, env=env)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("Reaplique o manifesto", denied.stderr)
        self.assertFalse(receipt.exists())

        engine = create_async_engine(staging_url, poolclass=NullPool)
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as observer:
            await observer.scalar(select(Contact.name).where(Contact.id == self.contact))
            occupied = await asyncio.to_thread(run, *program, "replay", *common, env=env)
            self.assertNotEqual(occupied.returncode, 0)
            self.assertIn("outros clientes", occupied.stderr)
        async with sessions.begin() as db:
            (await db.get(Conversation, group_id)).channel_meta = {}

        denied = await asyncio.to_thread(run, *program, "replay", *common, env=env)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("protocolo original", denied.stderr)
        async with sessions.begin() as db:
            self.assertEqual((await db.get(Message, direct)).content, "Texto privado original")
            (await db.get(Conversation, group_id)).channel_meta = {"is_group": True, "group_jid": group_jid}
            shared = CannedResponse(workspace_id=self.org, title="Resposta do backup", shortcut="fixture",
                                    content="Exemplo", attachments=[{"key": recent_key}])
            db.add(shared)
            await db.flush()
            shared_id = shared.id

        denied = await asyncio.to_thread(run, *program, "replay", *common, env=env)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("outro atendimento", denied.stderr)
        async with sessions.begin() as db:
            self.assertEqual((await db.get(Message, selected)).content, "Mensagem coletiva a anonimizar")
            await db.delete(await db.get(CannedResponse, shared_id))

        applied = await asyncio.to_thread(run, *program, "replay", *common, env=env)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(json.loads(applied.stdout), {"subjects": 2, "group_messages": 1, "attachment_blocks": 2})
        async with sessions() as db:
            individual = await db.get(Message, direct)
            self.assertIsNone(individual.content)
            self.assertEqual(individual.attachments, [])
            self.assertEqual((await db.get(Conversation, self.thread)).status, ConversationStatus.open)
            self.assertEqual((await db.get(Contact, self.contact)).name, "Contato anonimizado")
            self.assertEqual((await db.get(Contact, self.foreign_contact)).name, "Foreign synthetic contact")
            self.assertEqual((await db.get(PrivacySubject, (self.org, revoked_contact))).consent, "withdrawn")
            group_message = await db.get(Message, selected)
            self.assertIsNone(group_message.content)
            self.assertTrue(group_message.metadata_["privacy_anonymized"])
            self.assertEqual((await db.get(Message, unrelated)).content, "Mensagem de outro participante")
            task = await db.scalar(select(GroupTask).where(GroupTask.source_message_id == selected))
            self.assertIsNone(task.participant_id)
            self.assertTrue(await privacy_attachments.is_withdrawn(db, self.org, legacy_key))
            self.assertFalse(await privacy_attachments.is_withdrawn(db, self.org, untouched_key))

        filtered = await asyncio.to_thread(run, *check, env=env)
        self.assertEqual(filtered.returncode, 0, filtered.stderr)
        self.assertEqual(json.loads(filtered.stdout), {"entries": 4, "allowed": 1, "excluded": 3})
        self.assertEqual([json.loads(line) for line in allowlist.read_text(encoding="utf-8").splitlines()],
                         [{"key": untouched_key, "version_id": "4"}])
        lost_block = privacy_attachments.key_fingerprint(legacy_key)
        async with sessions.begin() as db:
            removed = await db.execute(delete(PrivacyRestoreFileBlock).where(
                PrivacyRestoreFileBlock.workspace_id == self.org, PrivacyRestoreFileBlock.fingerprint == lost_block,
            ))
            self.assertEqual(removed.rowcount, 1)
        tampered = await asyncio.to_thread(run, *restore, env=env)
        self.assertNotEqual(tampered.returncode, 0)
        self.assertIn("divergem do comprovante", tampered.stderr)
        async with sessions.begin() as db:
            db.add(PrivacyRestoreFileBlock(workspace_id=self.org, fingerprint=lost_block))
            (await db.get(Message, unrelated)).attachments = [{"key": f"{self.other}/{unrelated}/foreign.pdf"}]
        foreign = await asyncio.to_thread(run, *restore, env=env)
        self.assertNotEqual(foreign.returncode, 0)
        self.assertIn("outro workspace ou bucket", foreign.stderr)
        async with sessions.begin() as db:
            (await db.get(Message, unrelated)).attachments = [original_attachment]
        inventory.write_text("", encoding="utf-8")
        incomplete = await asyncio.to_thread(run, *restore, env=env)
        self.assertNotEqual(incomplete.returncode, 0)
        self.assertIn("1 objeto(s)", incomplete.stderr)
        self.assertFalse(receipt.exists())
        if port := os.getenv("CRM_PRIVACY_TEST_S3_PORT"):
            target = await asyncio.to_thread(
                self.verify_s3_restore, int(port), env, inventory, receipt, restore,
                run, untouched_key, legacy_key, recent_key,
            )
            async with sessions() as db:
                from unittest.mock import patch
                from app.core.config import settings
                from app.schemas.message import serialize_message_out

                restored = await db.get(Message, unrelated)
                self.assertEqual(restored.attachments, [{"key": untouched_key, "bucket": target, "ready": True}])
                with (patch.object(settings, "minio_bucket", target),
                      patch("app.schemas.message.generate_presigned_url", return_value="https://restore.example.invalid") as sign):
                    shown = serialize_message_out(restored)
                    self.assertTrue(shown.attachments[0]["ready"])
                    sign.assert_called_once_with(target, untouched_key)
        for invalid in (f"{self.other}/legacy.pdf", f"{self.org}/../legacy.pdf"):
            with self.assertRaises(recovery.RecoveryError):
                list(recovery.allowed_entries([invalid], self.org, set()))
        repeated = await asyncio.to_thread(run, *program, "replay", *common, env=env)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(json.loads(repeated.stdout), json.loads(applied.stdout))
        async with sessions() as db:
            self.assertEqual(await recovery.blocked_fingerprints(db, self.org), {
                privacy_attachments.key_fingerprint(legacy_key), privacy_attachments.key_fingerprint(recent_key),
            })

    def verify_s3_restore(self, port, env, inventory, receipt, restore, run, keep, legacy, recent):
        from hashlib import sha256
        from unittest.mock import patch

        import boto3

        from app.services import privacy_storage_recovery as storage

        endpoint = f"http://127.0.0.1:{port}"
        suffix = uuid4().hex
        backup = "crm-backup-" + suffix
        target = "crm-restore-" + suffix
        admin = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                             aws_access_key_id="synthetic-fixture", aws_secret_access_key="synthetic-fixture")
        self.addCleanup(admin.close)
        for bucket in (backup, target):
            admin.create_bucket(Bucket=bucket)
        admin.put_bucket_versioning(Bucket=backup, VersioningConfiguration={"Status": "Enabled"})
        older = b"selected version" * 700_000
        version = admin.put_object(Bucket=backup, Key=keep, Body=older, ContentType="application/pdf")["VersionId"]
        newest = admin.put_object(Bucket=backup, Key=keep, Body=b"unselected current version")["VersionId"]
        entries = [
            {"key": legacy, "version_id": "intentionally absent"},
            {"key": recent, "version_id": "intentionally absent"},
            {"key": legacy, "version_id": "no blocked version should be requested"},
            {"key": keep, "version_id": version, "sha256": sha256(older).hexdigest()},
        ]

        def write_inventory(rows):
            inventory.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")

        env = {
            **env, "CRM_PRIVACY_BACKUP_S3_BUCKET": backup, "CRM_PRIVACY_RESTORE_S3_BUCKET": target,
            "CRM_PRIVACY_BACKUP_S3_ENDPOINT": endpoint, "CRM_PRIVACY_RESTORE_S3_ENDPOINT": endpoint,
            "CRM_PRIVACY_BACKUP_S3_ACCESS_KEY": "synthetic-reader", "CRM_PRIVACY_BACKUP_S3_SECRET_KEY": "fixture",
            "CRM_PRIVACY_RESTORE_S3_ACCESS_KEY": "synthetic-writer", "CRM_PRIVACY_RESTORE_S3_SECRET_KEY": "fixture",
        }
        write_inventory([*entries, {"key": keep, "version_id": newest}])
        ambiguous = run(*restore, env=env)
        self.assertNotEqual(ambiguous.returncode, 0)
        self.assertIn("uma única versão", ambiguous.stderr)
        write_inventory([*entries[:-1], {"key": keep, "version_id": version, "sha256": "0" * 64}])
        mistaken = run(*restore, env=env)
        self.assertNotEqual(mistaken.returncode, 0)
        self.assertIn("SHA-256 da origem", mistaken.stderr)
        self.assertEqual(admin.list_objects_v2(Bucket=target)["KeyCount"], 0)
        self.assertFalse(receipt.exists())
        extra_key = f"{self.org}/zz-extra.pdf"
        write_inventory([*entries, {"key": extra_key, "version_id": "missing"}])
        partial = run(*restore, env=env)
        self.assertNotEqual(partial.returncode, 0)
        self.assertIn("item 2 de 2", partial.stderr)
        self.assertFalse(receipt.exists())
        self.assertEqual(admin.list_objects_v2(Bucket=target)["KeyCount"], 1)

        extra_payload = b"verified with a backup checksum"
        admin.put_object(Bucket=backup, Key=extra_key, Body=extra_payload)
        write_inventory([*entries, {"key": extra_key, "sha256": sha256(extra_payload).hexdigest()}])
        poisoned = "crm-restore-other-" + suffix
        admin.create_bucket(Bucket=poisoned)
        admin.put_object(Bucket=poisoned, Key=keep, Body=b"not the backup")
        rejected = run(*restore, "--resume", env={**env, "CRM_PRIVACY_RESTORE_S3_BUCKET": poisoned})
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("relido no destino difere", rejected.stderr)
        self.assertEqual(admin.list_objects_v2(Bucket=poisoned)["KeyCount"], 1)
        self.assertFalse(receipt.exists())
        copied = run(*restore, "--resume", env=env)
        self.assertEqual(copied.returncode, 0, copied.stderr)
        report = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(report, json.loads(copied.stdout))
        self.assertEqual((report["verified"], report["excluded"], report["bytes_verified"]),
                         (2, 3, len(older) + len(extra_payload)))
        self.assertEqual((report["resumed_objects"], report["attachments_relinked"]), (1, 1))
        self.assertEqual({item["Key"] for item in admin.list_object_versions(Bucket=target)["Versions"]}, {keep, extra_key})
        response = admin.get_object(Bucket=target, Key=keep)
        try:
            self.assertEqual(sha256(response["Body"].read()).hexdigest(), sha256(older).hexdigest())
            self.assertEqual(response["ContentType"], "application/pdf")
            self.assertRegex(response["ETag"], r"-\d+\"$")  # Managed multipart transfer.
        finally:
            response["Body"].close()
        rerun = run(*restore[:-1], str(receipt.with_name("later.json")), env=env)
        self.assertNotEqual(rerun.returncode, 0)
        self.assertIn("precisa estar vazio", rerun.stderr)
        changing = "crm-restore-change-" + suffix
        admin.create_bucket(Bucket=changing)
        selected = {
            keep: storage.StorageEntry.model_validate(entries[-1]),
            extra_key: storage.StorageEntry(key=extra_key, sha256=sha256(extra_payload).hexdigest()),
        }
        original_check = storage.assert_object

        def replace_after_read(client, bucket, key, expected):
            original_check(client, bucket, key, expected)
            if key == keep:
                admin.put_object(Bucket=changing, Key=key, Body=b"unexpected replacement")

        with (patch.dict(os.environ, {**env, "CRM_PRIVACY_RESTORE_S3_BUCKET": changing}),
              patch.object(storage, "assert_object", side_effect=replace_after_read)):
            with self.assertRaisesRegex(storage.RecoveryError, "destino mudou"):
                storage.copy_inventory(selected)
        return target
