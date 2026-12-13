"""Authenticator tests using an isolated local PostgreSQL cluster and in-process HTTP."""

import asyncio
import base64
import hashlib
import hmac
import os
from pathlib import Path
import shutil
import socket
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4


def authenticator_code(secret, at):
    key = base64.b32decode(secret)
    counter = (int(at.timestamp()) // 30).to_bytes(8, "big")
    digest = hmac.digest(key, counter, hashlib.sha1)
    offset = digest[-1] & 15
    number = int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF
    return f"{number % 1000000:06d}"


@unittest.skipUnless(os.getenv("RUN_CRM_TWO_FACTOR_PG") == "1", "requires disposable loopback PostgreSQL")
class TwoFactorTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        pg_bin = Path(os.getenv("PG_TEST_BIN", r"C:\Program Files\PostgreSQL\16\bin"))
        initdb = shutil.which("initdb") or str(pg_bin / "initdb.exe")
        pg_ctl = shutil.which("pg_ctl") or str(pg_bin / "pg_ctl.exe")
        if not Path(initdb).is_file() or not Path(pg_ctl).is_file():
            raise unittest.SkipTest("Local PostgreSQL binaries required")
        temp = TemporaryDirectory(prefix="crm-two-factor-pg-")
        cls.addClassCleanup(temp.cleanup)
        cluster = str(Path(temp.name) / "pgdata")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        subprocess.run([initdb, "-D", cluster, "-U", "fixture", "-A", "trust", "--no-locale", "-E", "UTF8"],
                       check=True, stdout=subprocess.DEVNULL)
        subprocess.run([pg_ctl, "-D", cluster, "-l", str(Path(temp.name) / "pg.log"),
                        "-o", f"-h 127.0.0.1 -p {port}", "-w", "start"], check=True, stdout=subprocess.DEVNULL)
        cls.addClassCleanup(subprocess.run, [pg_ctl, "-D", cluster, "-m", "fast", "-w", "stop"],
                            check=True, stdout=subprocess.DEVNULL)
        cls.url = f"postgresql+asyncpg://fixture@127.0.0.1:{port}/postgres"

    async def asyncSetUp(self):
        import httpx
        from fastapi import FastAPI
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from app.api.v1 import auth, two_factor, users
        from app.core.config import settings
        from app.core.database import get_db
        from app.core.security import hash_password
        from app.models import Base, User

        engine = create_async_engine(self.url)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        for name, value in {
            "secret_key": uuid4().hex + uuid4().hex,
            "credential_encryption_key": base64.b64encode(os.urandom(32)).decode(),
        }.items():
            override = patch.object(settings, name, value)
            override.start()
            self.addCleanup(override.stop)
        self.user_id = uuid4()
        self.password = "synthetic password for test"
        self.email = f"{self.user_id.hex}@example.com"
        async with self.sessions.begin() as db:
            db.add(User(id=self.user_id, name="Synthetic User", email=self.email, password_hash=hash_password(self.password)))

        async def database():
            async with self.sessions.begin() as db:
                yield db

        app = FastAPI()
        app.include_router(auth.router, prefix="/api/v1")
        app.include_router(users.router, prefix="/api/v1")
        app.include_router(two_factor.router, prefix="/api/v1")
        app.dependency_overrides[get_db] = database
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.local/api/v1/")
        self.addAsyncCleanup(self.client.aclose)

    async def login(self):
        return await self.client.post("auth/login", json={"email": self.email, "password": self.password})

    async def enroll(self):
        login = await self.login()
        self.assertEqual(login.status_code, 200)
        original = login.json()
        headers = {"Authorization": f"Bearer {original['access_token']}"}
        setup = await self.client.post("auth/2fa/setup", headers=headers, json={"password": self.password})
        self.assertEqual(setup.status_code, 200, setup.text)
        secret = setup.json()["secret"]
        self.assertTrue(setup.json()["otpauth_uri"].startswith("otpauth://totp/"))
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        from app.services import two_factor

        self.clock = patch.object(two_factor, "utc_now", return_value=now)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        confirmation = await self.client.post("auth/2fa/enable", headers=headers, json={"code": authenticator_code(secret, now)})
        self.assertEqual(confirmation.status_code, 200, confirmation.text)
        self.now.return_value = now + timedelta(seconds=60)
        return original, headers, secret, confirmation.json()["recovery_codes"]

    async def challenge(self, token, code):
        return await self.client.post("auth/2fa/challenge", json={"challenge_token": token, "code": code})

    async def test_password_only_keeps_existing_token_response(self):
        response = await self.login()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {"access_token", "refresh_token", "token_type"})

    async def test_confirmed_totp_consumes_challenge_and_allows_refresh(self):
        original, headers, secret, codes = await self.enroll()
        status = await self.client.get("auth/2fa", headers=headers)
        self.assertEqual(status.json(), {"enabled": True, "recovery_codes_remaining": len(codes)})
        stale = await self.client.post("auth/refresh", json={"refresh_token": original["refresh_token"]})
        self.assertEqual(stale.status_code, 401)
        login = await self.login()
        self.assertEqual(set(login.json()), {"two_factor_required", "challenge_token", "expires_in"})
        self.assertEqual(login.headers["cache-control"], "no-store")
        token = login.json()["challenge_token"]
        blocked = await self.client.get("users/me", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(blocked.status_code, 401)
        code = authenticator_code(secret, self.now.return_value)
        first, second = await asyncio.gather(self.challenge(token, code), self.challenge(token, code))
        self.assertEqual(sorted([first.status_code, second.status_code]), [200, 410])
        verified = first if first.status_code == 200 else second
        self.assertEqual((await self.client.post("auth/refresh", json={
            "refresh_token": verified.json()["refresh_token"],
        })).status_code, 200)
        next_token = (await self.login()).json()["challenge_token"]
        self.assertEqual((await self.challenge(next_token, code)).status_code, 401)

    async def test_recovery_codes_are_hashed_consumed_and_replaceable(self):
        _, headers, secret, codes = await self.enroll()
        from app.models.two_factor import UserTwoFactor

        async with self.sessions() as db:
            state = await db.get(UserTwoFactor, self.user_id)
            self.assertNotIn(secret, state.encrypted_secret)
            self.assertEqual(len(codes), len(state.recovery_hashes))
            self.assertTrue(all(len(digest) == 64 for digest in state.recovery_hashes))
            self.assertTrue(all(code not in state.recovery_hashes for code in codes))
        token = (await self.login()).json()["challenge_token"]
        verified = await self.challenge(token, codes[0])
        self.assertEqual(verified.status_code, 200)
        token = (await self.login()).json()["challenge_token"]
        self.assertEqual((await self.challenge(token, codes[0])).status_code, 401)
        sensitive = {"Authorization": "Bearer " + verified.json()["access_token"]}
        regenerated = await self.client.post("auth/2fa/recovery-codes", headers=sensitive, json={
            "password": self.password, "code": authenticator_code(secret, self.now.return_value),
        })
        self.assertEqual(regenerated.status_code, 200, regenerated.text)
        self.assertTrue(set(regenerated.json()["recovery_codes"]).isdisjoint(codes))
        token = (await self.login()).json()["challenge_token"]
        self.assertEqual((await self.challenge(token, codes[1])).status_code, 401)
        disabled = await self.client.post("auth/2fa/disable", headers=sensitive, json={
            "password": self.password, "code": regenerated.json()["recovery_codes"][0],
        })
        self.assertEqual(disabled.status_code, 204, disabled.text)
        self.assertIn("access_token", (await self.login()).json())

    async def test_challenges_expire_and_retry_budget_survives_new_password_login(self):
        await self.enroll()
        first = (await self.login()).json()
        self.now.return_value += timedelta(seconds=first["expires_in"] + 1)
        self.assertEqual((await self.challenge(first["challenge_token"], "invalid")).status_code, 410)
        for _ in range(2):
            token = (await self.login()).json()["challenge_token"]
            for index in range(5):
                response = await self.challenge(token, "invalid")
                self.assertEqual(response.status_code, 429 if index == 4 else 401)
            self.assertEqual((await self.challenge(token, "invalid")).status_code, 410)
        limited = await self.login()
        self.assertEqual(limited.status_code, 429)
        self.assertGreater(int(limited.headers["retry-after"]), 0)
        self.now.return_value += timedelta(minutes=16)
        self.assertIn("challenge_token", (await self.login()).json())
