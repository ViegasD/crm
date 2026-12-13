"""Exercise Reclame AQUI with the official paths and a synthetic provider transport."""

import asyncio
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
import json
import os
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select

import test_crm_reputation as fixture


COMPANY = "98123"
CLAIM = "81230"
AUTH = {"username": "fixture-hugme", "password": "synthetic-provider-secret", "confirmed": True}


def ticket(company=COMPANY, external_id=CLAIM, *, status=True):
    return {
        "company": {"id": int(company), "name": "Rede Ipê"},
        "id": int(external_id), "source_external_id": "990840",
        "ra_status": {"id": 6, "name": "Respondido"} if status else None,
        "complaint_title": "Instalação atrasada",
        "complaint_content": "Tenho uma instalação marcada que foi adiada.",
        "creation_date": "2026-11-24T13:00:00-03:00", "last_modification_date": "2026-11-25T13:00:00-03:00",
        "customer": {"name": "Cliente fictício", "cpf": ["CPF sintético"], "email": ["privado@example.com"]},
        "rating": "8",
        "interactions": [
            {"ticket_interaction_id": "public-1", "ticket_interaction_type_id": 2, "privacy": False,
             "message": "A equipe confirmou a nova data.", "creation_date": "2026-11-25T09:00:00-03:00"},
            {"ticket_interaction_id": "private-1", "ticket_interaction_type_id": 3, "privacy": True,
             "message": "INFORMAÇÃO PRIVADA"},
            {"ticket_interaction_id": "private-2", "ticket_interaction_type_id": 2,
             "message": "SEM CLASSIFICAÇÃO"},
            {"ticket_interaction_id": "answer-2", "ticket_interaction_type_id": 11, "privacy": False,
             "message": "Foram pontuais no segundo chamado.", "creation_date": "2026-11-25T13:00:00-03:00"},
        ],
    }


@unittest.skipUnless(os.getenv("RUN_CRM_HUGME_PG") == "1", "requires disposable local PostgreSQL")
class HugMeTests(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixture.ReputationTests.setUpClass.__func__)
    google_response = fixture.ReputationTests.google_response
    assist_response = fixture.ReputationTests.assist_response
    set_assist_policy = fixture.ReputationTests.set_assist_policy
    assist_events = fixture.ReputationTests.assist_events

    async def asyncSetUp(self):
        await fixture.ReputationTests.asyncSetUp(self)
        from app.services import reclame_aqui

        self.events = []
        self.companies = {"data": [{"companyId": int(COMPANY), "name": "Rede Ipê"}]}
        self.tickets = [ticket(), ticket(external_id="81231", status=False)]
        self.read_status = 200
        self.moderation_status = 204
        self.moderation_posts = []
        self.moderation_attachments = []
        self.company_matches = []
        self.search_query = None
        self.moderation_entered = asyncio.Event()
        self.moderation_release = asyncio.Event()
        self.moderation_release.set()

        async def provider(request):
            self.assertEqual(request.url.host, "app.hugme.com.br")
            self.events.append((request.method, request.url.path, dict(request.url.params)))
            if request.url.path == "/api/auth/oauth/token":
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.url.params.get("grant_type"), "client_credentials")
                self.assertTrue(request.headers["Authorization"].startswith("Basic "))
                return httpx.Response(200, json={"token_type": "Bearer", "access_token": "fixture-only-token"})
            self.assertEqual(request.headers["Authorization"], "Bearer fixture-only-token")
            if request.url.path == "/api/ticket/v1/tickets/moderation":
                self.assertEqual(request.method, "POST")
                envelope = ("Content-Type: " + request.headers["Content-Type"] + "\r\nMIME-Version: 1.0\r\n\r\n").encode()
                multipart = BytesParser(policy=policy.default).parsebytes(envelope + request.content)
                parts = {}
                for part in multipart.iter_parts():
                    key = part.get_param("name", header="content-disposition")
                    payload = part.get_payload(decode=True)
                    if part.get_filename():
                        self.moderation_attachments.append((key, part.get_filename(), part.get_content_type(), payload))
                    else:
                        parts[key] = payload.decode()
                self.moderation_posts.append(parts)
                self.moderation_entered.set()
                await self.moderation_release.wait()
                if self.moderation_status is None:
                    raise httpx.ReadTimeout("A resposta da operação fictícia não chegou.")
                return httpx.Response(self.moderation_status)
            self.assertEqual(request.method, "GET")
            if request.url.path == "/api/companies/v1/companies/organization":
                return httpx.Response(200, json=self.companies)
            if request.url.path == "/api/ticket/v1/tickets/moderation/companies":
                self.search_query = dict(request.url.params)
                return httpx.Response(200, json={"data": self.company_matches})
            self.assertEqual(request.url.path, "/api/ticket/v1/tickets")
            self.assertEqual(request.url.params.get("company.id[eq]"), COMPANY)
            if self.read_status != 200:
                return httpx.Response(self.read_status, json={"private_reason": "payload never forwarded"})
            rows = self.tickets
            if external_id := request.url.params.get("id[eq]"):
                rows = [row for row in rows if str(row["id"]) == external_id]
            return httpx.Response(200, json={"data": rows})

        mocked = patch.object(reclame_aqui, "http_client", side_effect=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(provider), trust_env=False,
        ))
        mocked.start()
        self.addCleanup(mocked.stop)
        self.route = f"{self.root}/reclame-aqui/companies/{COMPANY}"

    async def connect(self):
        result = await self.client.put(self.route, headers=self.auth["admin"], json=AUTH)
        self.assertEqual(result.status_code, 200, result.text)
        return result

    async def test_official_import_live_history_and_external_workflow(self):
        from app.models.audit import SecurityAuditLog
        from app.models.reputation import ReputationReclameAquiCompany, ReputationReview

        connected = await self.connect()
        self.assertEqual(connected.json(), {"company_id": COMPANY, "name": "Rede Ipê", "connected": True})
        self.assertNotIn(AUTH["password"], connected.text)
        self.assertEqual((await self.client.post(self.route + "/sync", headers=self.auth["agent"], json={})).status_code, 403)
        page = await self.client.post(self.route + "/sync", headers=self.auth["supervisor"], json={
            "page": 1, "page_size": 2, "since": datetime(2026, 11, 24, tzinfo=timezone.utc).isoformat(),
        })
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(page.json()["next_page"], 2)
        (claim,) = page.json()["items"]
        self.assertEqual((claim["provider"], claim["source"], claim["rating"]), ("reclame_aqui", "official_api", 8))
        self.assertEqual(claim["complaint"]["public_id"], "990840")
        self.assertEqual([item["type"] for item in claim["complaint"]["interactions"]], ["company", "evaluation"])
        for confidential in ("INFORMAÇÃO PRIVADA", "SEM CLASSIFICAÇÃO", "CPF sintético", "privado@example.com", "fixture-only-token"):
            self.assertNotIn(confidential, page.text)

        again = await self.client.post(self.route + "/sync", headers=self.auth["supervisor"], json={})
        self.assertEqual(again.json()["items"][0]["id"], claim["id"])
        async with self.sessions() as db:
            stored = await db.get(ReputationReview, UUID(claim["id"]))
            self.assertIsNone(stored.content)
            self.assertIsNone(stored.author_name)
            self.assertIsNone(stored.title)
            secured = await db.scalar(select(ReputationReclameAquiCompany.encrypted_credentials))
            self.assertNotIn(AUTH["password"], secured)

        detail = f"{self.root}/reviews/{claim['id']}"
        self.tickets[0]["ra_status"]["name"] = "Avaliado"
        live = await self.client.get(detail, headers=self.auth["agent"])
        self.assertEqual(live.json()["complaint"]["status"], "Avaliado")
        reply_url = detail + "/reply"
        draft = await self.client.put(reply_url, headers=self.auth["agent"], json={"content": "Resposta revisada"})
        self.assertEqual(draft.status_code, 200, draft.text)
        self.assertEqual(draft.json()["publication_mode"], "manual")
        payload = {"revision": draft.json()["revision"], "confirmed": True}
        approved = await self.client.post(reply_url + "/approve", headers=self.auth["supervisor"], json=payload)
        self.assertEqual(approved.status_code, 200, approved.text)
        prior = len(self.events)
        direct = await self.client.post(reply_url + "/publish", headers=self.auth["supervisor"], json=payload)
        self.assertEqual(direct.status_code, 409)
        self.assertEqual(len(self.events), prior)
        examples = self.tickets[0]["interactions"]
        examples.append({
            "ticket_interaction_id": "old-same-text", "ticket_interaction_type_id": 2, "privacy": False,
            "message": "Resposta revisada", "creation_date": "2026-11-25T13:00:00-03:00",
        })
        examples.append({
            "ticket_interaction_id": "private-same-text", "ticket_interaction_type_id": 2, "privacy": True,
            "message": "Resposta revisada", "creation_date": datetime.now(timezone.utc).isoformat(),
        })
        check = reply_url + "/confirm-external"
        external = await self.client.post(check, headers=self.auth["supervisor"], json=payload)
        self.assertEqual(external.status_code, 409, external.text)
        example = {
            "ticket_interaction_id": "new-public", "ticket_interaction_type_id": 2, "privacy": False,
            "message": "Resposta revisada", "creation_date": datetime.now(timezone.utc).isoformat(),
        }
        examples.extend([example, example | {"ticket_interaction_id": "other-public"}])
        ambiguous = await self.client.post(check, headers=self.auth["supervisor"], json=payload)
        self.assertEqual(ambiguous.status_code, 409, ambiguous.text)
        examples.pop()
        self.tickets[0]["ra_status"] = {"id": 6, "name": "Respondido"}
        external = await self.client.post(check, headers=self.auth["supervisor"], json=payload)
        self.assertEqual(external.status_code, 200, external.text)
        self.assertEqual(external.json()["status"], "published_manually")
        self.assertEqual(external.json()["published_at"], example["creation_date"])
        self.assertEqual(external.json()["verified_complaint"]["status"], "Respondido")
        self.assertNotIn("private-same-text", external.text)
        async with self.sessions() as db:
            audit = await db.scalar(select(SecurityAuditLog).where(
                SecurityAuditLog.workspace_id == self.org, SecurityAuditLog.target_id == UUID(claim["id"]),
                SecurityAuditLog.action == "reputation.external_publication_confirmed",
            ))
            self.assertEqual(audit.new_value["provider_interaction_id"], "new-public")
        self.assertEqual((await self.client.get(self.foreign_root + f"/reviews/{claim['id']}",
                                               headers=self.auth["outsider"])).status_code, 404)

        result = await self.client.delete(self.route, headers=self.auth["admin"])
        self.assertEqual(result.status_code, 204, result.text)
        offline = await self.client.get(detail, headers=self.auth["agent"])
        self.assertEqual(offline.json()["provider_error"], "hugme_disconnected")
        self.assertEqual(offline.json()["content_state"], "unavailable")
        self.assertNotIn("complaint", offline.json())

    async def test_rejects_unlisted_company_wrong_tickets_and_rate_limited_request(self):
        self.companies = {"data": [{"companyId": 333, "name": "Empresa externa"}]}
        rejected = await self.client.put(self.route, headers=self.auth["admin"], json=AUTH)
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual((await self.client.get(self.root + "/reclame-aqui/companies",
                                                headers=self.auth["supervisor"])).json(), [])
        self.companies = [{"companyId": int(COMPANY), "name": "Rede Ipê"}]
        await self.connect()
        crossed = await self.client.put(self.foreign_root + f"/reclame-aqui/companies/{COMPANY}",
                                        headers=self.auth["outsider"], json=AUTH)
        self.assertEqual(crossed.status_code, 409, crossed.text)
        self.tickets.append(ticket(company="444", external_id="81298"))
        mixed = await self.client.post(self.route + "/sync", headers=self.auth["supervisor"], json={})
        self.assertEqual(mixed.status_code, 502, mixed.text)
        listing = await self.client.get(self.root + "/reviews", headers=self.auth["supervisor"])
        self.assertEqual(listing.json()["items"], [])
        self.read_status = 429
        rate = await self.client.post(self.route + "/sync", headers=self.auth["supervisor"], json={})
        self.assertEqual(rate.status_code, 429, rate.text)
        self.assertNotIn("payload never forwarded", rate.text)


    async def moderation_path(self):
        await self.connect()
        self.tickets[0]["request_moderation"] = True
        page = await self.client.post(self.route + "/sync", headers=self.auth["supervisor"], json={})
        self.assertEqual(page.status_code, 200, page.text)
        claim = page.json()["items"][0]
        self.assertTrue(claim["complaint"]["can_request_moderation"])
        return f"{self.root}/reviews/{claim['id']}"

    async def test_moderation_keeps_one_send_and_requires_a_fresh_source_observation(self):
        from app.models.reputation import ReputationModerationRequest

        path = await self.moderation_path()
        body = {"request_id": str(uuid4()), "reason": 1, "migrate_to": "444",
                "message": "O relato descreve um contrato de outra empresa.", "confirmed": True}
        moderator = self.auth["supervisor"]
        self.tickets[0]["moderation"] = {
            "status": "Solicitação anterior", "reason": "Motivo anterior",
            "request_date": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
            "user": {"name": "DADO FORA DA PROJEÇÃO"},
        }
        self.assertEqual((await self.client.post(path + "/moderation", headers=self.auth["agent"], json=body)).status_code, 403)
        self.assertEqual((await self.client.post(path + "/moderation", headers=moderator,
                                                json=body | {"confirmed": "true"})).status_code, 422)
        self.assertEqual((await self.client.post(path + "/moderation", headers=moderator,
                                                json=body | {"reason": 2})).status_code, 422)
        foreign = path.replace(self.root, self.foreign_root)
        self.assertEqual((await self.client.post(foreign + "/moderation", headers=self.auth["outsider"], json=body)).status_code, 404)
        self.tickets[0]["request_moderation"] = False
        refused = await self.client.post(path + "/moderation", headers=moderator, json=body)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(self.moderation_posts, [])

        self.tickets[0]["request_moderation"] = True
        self.moderation_release.clear()
        original = asyncio.create_task(self.client.post(path + "/moderation", headers=moderator, json=body))
        try:
            await asyncio.wait_for(self.moderation_entered.wait(), 3)
            repeated = await self.client.post(path + "/moderation", headers=moderator, json=body)
            self.assertEqual(repeated.json()["status"], "sending")
            conflict = await self.client.post(path + "/moderation", headers=moderator, json=body | {"message": "Outra justificativa"})
            self.assertEqual(conflict.status_code, 409)
            other = await self.client.post(path + "/moderation", headers=moderator, json=body | {"request_id": str(uuid4())})
            self.assertEqual(other.status_code, 409, other.text)
        finally:
            self.moderation_release.set()
        result = await original
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["status"], "submitted")
        self.assertEqual(self.moderation_posts, [{
            "id": CLAIM, "reason": "1", "message": body["message"], "migrateTo": "444",
        }])
        details = await self.client.get(path, headers=self.auth["agent"])
        self.assertEqual(details.json()["moderation_request"]["status"], "submitted")
        self.assertNotIn(body["message"], details.text)
        self.assertNotIn("DADO FORA DA PROJEÇÃO", details.text)
        self.assertNotIn("fingerprint", details.text)
        proof = {"request_id": body["request_id"], "confirmed": True}
        checked = await self.client.post(path + "/moderation/check", headers=moderator, json=proof)
        self.assertEqual(checked.json()["status"], "submitted")
        self.tickets[0]["moderation"]["request_date"] = datetime.now(timezone.utc).isoformat()
        self.tickets[0]["moderation"]["status"] = "Em análise"
        self.tickets[0]["request_moderation"] = False
        checked = await self.client.post(path + "/moderation/check", headers=moderator, json=proof)
        self.assertEqual(checked.json()["status"], "observed")
        self.assertEqual(checked.json()["provider"]["status"], "Em análise")
        self.assertFalse(checked.json()["can_request"])
        async with self.sessions() as db:
            saved = await db.scalar(select(ReputationModerationRequest).where(
                ReputationModerationRequest.request_id == UUID(body["request_id"]),
            ))
            self.assertEqual(saved.status, "observed")
            self.assertEqual(saved.actor_id, self.user_ids["supervisor"])

    async def test_timeout_holds_duplicate_until_explicit_portal_check(self):
        path = await self.moderation_path()
        moderator = self.auth["supervisor"]
        body = {"request_id": str(uuid4()), "reason": 2, "message": "Motivo da licença de demonstração.", "confirmed": True}
        self.moderation_status = None
        result = await self.client.post(path + "/moderation", headers=moderator, json=body)
        self.assertEqual(result.json()["status"], "uncertain")
        next_body = body | {"request_id": str(uuid4())}
        retry = await self.client.post(path + "/moderation", headers=moderator, json=next_body)
        self.assertEqual(retry.status_code, 409, retry.text)
        proof = {"request_id": body["request_id"], "confirmed": True}
        checked = await self.client.post(path + "/moderation/check", headers=moderator, json=proof)
        self.assertEqual(checked.json()["status"], "uncertain")
        self.tickets[0]["request_moderation"] = False
        checked = await self.client.post(path + "/moderation/check", headers=moderator, json=proof | {"confirmed_absent": True})
        self.assertEqual(checked.status_code, 409, checked.text)
        self.tickets[0]["request_moderation"] = True
        checked = await self.client.post(path + "/moderation/check", headers=moderator, json=proof | {"confirmed_absent": True})
        self.assertEqual(checked.json()["status"], "not_seen_confirmed")
        self.moderation_status = 403
        rejected = await self.client.post(path + "/moderation", headers=moderator, json=next_body)
        self.assertEqual(rejected.json()["status"], "rejected")
        self.assertEqual(rejected.json()["failure_code"], "hugme_access_denied")
        self.assertEqual(len(self.moderation_posts), 2)

    async def test_suggest_from_unanswered_complaint_uses_only_public_and_masked_text(self):
        path = await self.moderation_path()
        await self.set_assist_policy()
        self.tickets[0]["ra_status"] = {"id": 5, "name": "Não respondido"}
        self.tickets[0]["complaint_content"] = "Cliente fictício precisa de ajuda. Ligue para (11) 91234-5678."
        self.assist_text = "Recebemos o relato e vamos verificar o atendimento em privado."
        result = await self.client.post(path + "/reply/suggest", headers=self.auth["agent"], json={"confirmed": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"text": self.assist_text})
        (sent,) = self.assist_requests
        self.assertEqual(json.loads(sent["input"])["messages"], [{
            "role": "review", "text": "[nome] precisa de ajuda. Ligue para [dado pessoal].",
        }])
        for hidden in ("INFORMAÇÃO PRIVADA", "privado@example.com", "fixture-only-token", "CPF sintético"):
            self.assertNotIn(hidden, sent["input"])
        self.assertIsNone((await self.client.get(path, headers=self.auth["agent"])).json()["reply"])
        self.tickets[0]["ra_status"] = {"id": 6, "name": "Respondido"}
        denied = await self.client.post(path + "/reply/suggest", headers=self.auth["agent"], json={"confirmed": True})
        self.assertEqual(denied.status_code, 409, denied.text)
        self.assertEqual(len(self.assist_requests), 1)
        self.assertEqual([event.new_value["status"] for event in await self.assist_events()], ["completed", "failed"])


    async def test_moderation_evidence_is_validated_forwarded_and_bound_to_the_request(self):
        path = await self.moderation_path()
        route = path + "/moderation/with-evidence"
        moderator = self.auth["supervisor"]
        body = {"request_id": str(uuid4()), "reason": 1, "migrate_to": "444",
                "message": "O comprovante fictício identifica a operadora.", "confirmed": True}
        pdf = b"%PDF-1.7\nSynthetic test bytes \xff\n%%EOF\n"
        original_name = "arquivo-com-nome-sintetico.pdf"

        async def send(filename, content, *, auth=moderator, selected=body, url=route, duplicate=False):
            files = [("request", (None, json.dumps(selected))),
                     ("file", (filename, content, "application/octet-stream"))]
            if duplicate:
                files.append(files[-1])
            return await self.client.post(url, headers=auth, files=files)

        cases = (
            ("documento.pdf", b"", 422),
            ("documento.pdf", b"%PDF-" + b"x" * 1_000_000, 413),
            ("documento.pdf", b"z" * 1_025_000, 413),
            ("documento.jpg", pdf, 415),
            ("documento.html", pdf, 415),
        )
        for filename, content, expected in cases:
            with self.subTest(filename=filename, expected=expected):
                invalid = await send(filename, content)
                self.assertEqual(invalid.status_code, expected, invalid.text)
        self.assertEqual((await send(original_name, pdf, auth=self.auth["agent"])).status_code, 403)
        self.assertEqual((await send(original_name, pdf, selected=body | {"confirmed": False})).status_code, 422)
        self.assertEqual((await send(original_name, pdf, duplicate=True)).status_code, 422)
        self.assertEqual(self.moderation_posts, [])

        result = await send(original_name, pdf)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["status"], "submitted")
        self.assertTrue(result.json()["has_evidence"])
        self.assertEqual(self.moderation_attachments, [("file", "evidencia-moderacao.pdf", "application/pdf", pdf)])
        self.assertEqual(self.moderation_posts[0]["migrateTo"], "444")
        again = await send("mesmos-bytes.pdf", pdf)
        self.assertEqual(again.json(), result.json())
        changed = await send("mesmos-bytes.pdf", pdf + b"alterado")
        self.assertEqual(changed.status_code, 409, changed.text)
        missing = await self.client.post(path + "/moderation", headers=moderator, json=body)
        self.assertEqual(missing.status_code, 409, missing.text)
        self.assertEqual(len(self.moderation_attachments), 1)
        detail = await self.client.get(path, headers=self.auth["agent"])
        self.assertTrue(detail.json()["moderation_request"]["has_evidence"])
        for hidden in (original_name, "Synthetic test bytes", "fingerprint", "evidencia-moderacao.pdf"):
            self.assertNotIn(hidden, detail.text)

    async def test_company_search_is_scoped_and_returns_explicit_destination_ids(self):
        path = await self.moderation_path()
        route = path + "/moderation/companies"
        self.company_matches = [
            {"id": 444, "name": "Conexão Serra", "internal_note": "fixture to omit"},
            {"companyId": 445, "companyName": "Conexão Serra"},
            {"companyId": 444, "name": "Duplicada"},
            {"id": int(COMPANY), "name": "Empresa atual"},
            {"id": 446, "companyId": 447, "name": "Ambígua"},
        ]
        supervisor = self.auth["supervisor"]
        query = {"query": "  Conexão Se  "}
        self.assertEqual((await self.client.get(route, headers=self.auth["agent"], params=query)).status_code, 403)
        foreign = route.replace(self.root, self.foreign_root)
        self.assertEqual((await self.client.get(foreign, headers=self.auth["outsider"], params=query)).status_code, 404)
        self.assertEqual((await self.client.get(route, headers=supervisor, params={"query": "  "})).status_code, 422)
        result = await self.client.get(route, headers=supervisor, params=query)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), [{"id": "444", "name": "Conexão Serra"}, {"id": "445", "name": "Conexão Serra"}])
        self.assertEqual(self.search_query, {"companyName": "Conexão Se", "page": "1", "limit": "10"})
        self.assertEqual(self.moderation_posts, [])
