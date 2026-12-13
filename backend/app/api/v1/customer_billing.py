"""Look up Asaas invoices after confirming the customer identity in the CRM."""

import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import hmac
import json
import re
from secrets import token_urlsafe
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import require_roles
from app.core.encryption import decrypt_payload, encrypt_payload
from app.models.audit import SecurityAuditLog
from app.models.channel import ChannelAccount
from app.models.contact import Contact
from app.models.conversation import Message
from app.models.customer_billing import (
    BillingCustomer, CustomerBillingConnection, CustomerInvoice, InvoiceCadence, InvoiceFlowPermission, InvoiceNotice,
    InvoiceProviderEvent,
)
from app.models.workspace import User, Workspace
from app.schemas.message import WhatsAppTemplateRequest
from app.services.conversation_service import get_visible_conversation_or_404
from app.services.customer_billing import (
    ACTIVE_INVOICES, FINANCE_ROLES, PAYMENT_STATUSES, asaas_query, invoice_fields, payment_fields,
    record_payment_fields, verify_customer,
)
from app.services.cadence_payment_report import payments_by_stage
from app.services.invoice_cadence import (
    CLOSES, INVOICE_TEMPLATE_FIELDS, ZONE, InvoiceTemplateBinding, apply_observed_payment, apply_verified_invoice,
    next_day, reconcile_invoices, stop,
    stale_status, verified_destination, verified_invoice,
)
from app.services.shared_whatsapp import inbound_peer
from app.services.whatsapp_templates import list_approved_templates


router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["customer-billing"])
webhook_router = APIRouter(tags=["customer-billing"])
DB = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[User, Depends(require_roles("admin"))]
FinanceUser = Annotated[User, Depends(require_roles(*FINANCE_ROLES))]


class ConnectionInput(BaseModel):
    mode: Literal["sandbox", "production"]
    token: SecretStr


class CustomerInput(BaseModel):
    id: str = Field(pattern=r"^cus_[A-Za-z0-9_-]{1,70}$")


class InvoiceInput(BaseModel):
    id: str = Field(pattern=r"^pay_[A-Za-z0-9_-]{1,70}$")


class FlowPaymentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_id: UUID
    permission_confirmed: Literal[True]


class CadenceInput(BaseModel):
    recipient: str = Field(pattern=r"^[1-9][0-9]{9,14}$")
    permission_confirmed: Literal[True]
    days: list[Annotated[int, Field(strict=True, ge=-14, le=30)]] = Field(min_length=1, max_length=6)
    template: WhatsAppTemplateRequest
    bindings: list[InvoiceTemplateBinding] = Field(default_factory=list, max_length=3)


BILLING_THREAD = "/conversations/{conversation_id}/customer-billing/invoices/{invoice_id}"
PAYMENT_EVENTS = {
    "PAYMENT_CONFIRMED": "CONFIRMED", "PAYMENT_RECEIVED": "RECEIVED", "PAYMENT_DELETED": "DELETED",
    "PAYMENT_REFUNDED": "REFUNDED",
}
RECHECK_EVENTS = {"PAYMENT_UPDATED", "PAYMENT_OVERDUE", "PAYMENT_CHARGEBACK_REQUESTED"}


def invoice_public(row):
    return {"id": row.id, "status": row.status, "method": row.method, "amount_cents": row.amount_cents,
            "due_on": row.due_on, "checked_at": row.updated_at}


async def billing_context(db, workspace_id, conversation_id, actor, *, require_customer=True):
    conversation = await get_visible_conversation_or_404(db, workspace_id, conversation_id, actor)
    contact = await db.get(Contact, conversation.contact_id)
    if not contact or contact.workspace_id != workspace_id or (conversation.channel_meta or {}).get("is_group"):
        raise HTTPException(404, "Contato individual não encontrado.")
    connection = await db.get(CustomerBillingConnection, workspace_id)
    if not connection:
        raise HTTPException(409, "Conecte o Asaas de cobrança de clientes nas configurações.")
    customer = await db.get(BillingCustomer, contact.id)
    if require_customer and (not customer or customer.workspace_id != workspace_id or customer.mode != connection.mode):
        raise HTTPException(409, "Vincule o cliente do Asaas usando o documento deste contato.")
    return connection, contact, customer


def audit(db, workspace, user, action, target=None):
    db.add(SecurityAuditLog(workspace_id=workspace, user_id=user, action=action,
                            target_id=target, target_type="customer_billing"))


@router.get("/customer-billing")
async def get_connection(workspace_id: UUID, db: DB, actor: FinanceUser):
    connection = await db.get(CustomerBillingConnection, workspace_id)
    return {
        "configured": connection is not None, "mode": connection.mode if connection else None,
        "webhook_path": f"/api/v1/public/asaas/{workspace_id}/{connection.mode}" if connection else None,
    }


@router.put("/customer-billing")
async def configure(workspace_id: UUID, body: ConnectionInput, db: DB, actor: Admin):
    try:
        key = base64.b64decode(settings.credential_encryption_key, validate=True)
        token = body.token.get_secret_value().strip()
        if not 12 <= len(token) <= 1024 or not token.isascii() or not token.isprintable():
            raise HTTPException(422, "Informe uma chave de API válida.")
    except ValueError:
        key = b""
    if len(key) != 32 or key == bytes(32):
        raise HTTPException(503, "O armazenamento criptografado precisa ser configurado.")
    # Lock the workspace for first setup and key changes.
    await db.get(Workspace, workspace_id, with_for_update=True)
    connection = await db.get(CustomerBillingConnection, workspace_id)
    if connection is None:
        connection = CustomerBillingConnection(workspace_id=workspace_id)
        db.add(connection)
    credentials = decrypt_payload(connection.encrypted_credential) if connection.encrypted_credential else {}
    if credentials.get("token") != token or connection.mode != body.mode:
        credentials = {"token": token}
    connection.mode, connection.encrypted_credential = body.mode, encrypt_payload(credentials)
    await asaas_query(connection, "/customers?limit=1")
    audit(db, workspace_id, actor.id, "customer_billing_connected")
    return {"configured": True, "mode": connection.mode}


@router.post("/customer-billing/reconcile")
async def reconcile(workspace_id: UUID, db: DB, actor: FinanceUser, response: Response, after: UUID | None = None):
    connection = await db.get(CustomerBillingConnection, workspace_id)
    if not connection:
        raise HTTPException(409, "Conecte o Asaas antes de conciliar as cobranças.")
    response.headers["Cache-Control"] = "no-store"
    return await reconcile_invoices(db, workspace_id, actor.id, connection.mode, after)


@router.get("/customer-billing/cadence-payment-report")
async def cadence_payment_report(workspace_id: UUID, db: DB, actor: FinanceUser, response: Response):
    connection = await db.get(CustomerBillingConnection, workspace_id)
    if not connection:
        raise HTTPException(409, "Conecte o Asaas antes de consultar o relatório.")
    response.headers["Cache-Control"] = "no-store"
    return await payments_by_stage(db, workspace_id, actor.id, connection.mode)


@router.get("/conversations/{conversation_id}/customer-billing")
async def invoices(workspace_id: UUID, conversation_id: UUID, db: DB, actor: FinanceUser, response: Response):
    connection, contact, customer = await billing_context(db, workspace_id, conversation_id, actor.id, require_customer=False)
    response.headers["Cache-Control"] = "no-store"
    if not customer or customer.mode != connection.mode or customer.workspace_id != workspace_id:
        return {"linked": False, "items": [], "flow_payment_invoice_id": None}
    rows = await db.scalars(select(CustomerInvoice).where(
        CustomerInvoice.contact_id == contact.id, CustomerInvoice.workspace_id == workspace_id,
        CustomerInvoice.mode == connection.mode,
    ).order_by(CustomerInvoice.due_on.desc(), CustomerInvoice.id).limit(100))
    grant = await db.get(InvoiceFlowPermission, conversation_id)
    return {"linked": True, "items": [invoice_public(row) for row in rows],
            "flow_payment_invoice_id": grant.invoice_id if grant and grant.workspace_id == workspace_id else None}


@router.put("/conversations/{conversation_id}/customer-billing/customer")
async def link_customer(workspace_id: UUID, conversation_id: UUID, body: CustomerInput, db: DB, actor: FinanceUser):
    connection, contact, _ = await billing_context(db, workspace_id, conversation_id, actor.id, require_customer=False)
    contact = await db.get(Contact, contact.id, with_for_update=True, populate_existing=True)
    customer = await db.get(BillingCustomer, contact.id, populate_existing=True)
    if customer and (customer.mode, customer.provider_id) != (connection.mode, body.id):
        raise HTTPException(409, "Este contato já tem um cliente verificado. Revise o vínculo existente.")
    bound = await db.scalar(select(BillingCustomer.contact_id).where(
        BillingCustomer.workspace_id == workspace_id, BillingCustomer.mode == connection.mode,
        BillingCustomer.provider_id == body.id, BillingCustomer.contact_id != contact.id,
    ))
    if bound:
        raise HTTPException(409, "O cliente do Asaas já está vinculado a outro contato.")
    verify_customer(await asaas_query(connection, f"/customers/{body.id}"), body.id, contact.document)
    if not customer:
        db.add(BillingCustomer(contact_id=contact.id, workspace_id=workspace_id, mode=connection.mode,
                               provider_id=body.id, verified_by=actor.id))
    audit(db, workspace_id, actor.id, "billing_customer_verified", contact.id)
    return {"linked": True}


@router.put("/conversations/{conversation_id}/customer-billing/invoices")
async def import_invoice(workspace_id: UUID, conversation_id: UUID, body: InvoiceInput, db: DB, actor: FinanceUser):
    connection, contact, customer = await billing_context(db, workspace_id, conversation_id, actor.id)
    await db.get(BillingCustomer, contact.id, with_for_update=True)
    row = await db.scalar(select(CustomerInvoice).where(
        CustomerInvoice.workspace_id == workspace_id, CustomerInvoice.mode == connection.mode, CustomerInvoice.provider_id == body.id,
    ).with_for_update().execution_options(populate_existing=True))
    verify_customer(await asaas_query(connection, f"/customers/{customer.provider_id}"), customer.provider_id, contact.document)
    data = await asaas_query(connection, f"/payments/{body.id}")
    fields = invoice_fields(data, body.id, customer.provider_id)
    if row and row.contact_id != contact.id:
        raise HTTPException(409, "A cobrança já está vinculada a outro contato.")
    if row is None:
        row = CustomerInvoice(workspace_id=workspace_id, contact_id=contact.id, mode=connection.mode,
                              provider_id=body.id, **fields)
        db.add(row)
    else:
        await apply_verified_invoice(db, row, fields)
    await db.flush()
    await db.refresh(row)
    audit(db, workspace_id, actor.id, "billing_invoice_confirmed", row.id)
    return invoice_public(row)



@router.put("/conversations/{conversation_id}/customer-billing/flow-payment")
async def authorize_flow_payment(workspace_id: UUID, conversation_id: UUID, body: FlowPaymentInput,
                                 response: Response, db: DB, actor: FinanceUser):
    from app.services.billing_flow import permission_binding

    conversation = await get_visible_conversation_or_404(db, workspace_id, conversation_id, actor.id)
    # Serialize changes with consent withdrawal for this contact.
    await db.scalar(select(Contact.id).where(
        Contact.id == conversation.contact_id, Contact.workspace_id == workspace_id,
    ).with_for_update())
    connection, contact, _ = await billing_context(db, workspace_id, conversation_id, actor.id)
    invoice = await db.scalar(select(CustomerInvoice).where(
        CustomerInvoice.id == body.invoice_id, CustomerInvoice.workspace_id == workspace_id,
        CustomerInvoice.contact_id == contact.id, CustomerInvoice.mode == connection.mode,
    ))
    if not invoice:
        raise HTTPException(404, "Cobrança não encontrada neste atendimento.")
    if connection.mode != "production":
        raise HTTPException(409, "O Asaas de teste não autoriza respostas de cobrança ao cliente.")
    channel = await db.get(ChannelAccount, conversation.channel_account_id)
    peer, _ = inbound_peer(conversation)
    binding = await permission_binding(db, conversation, channel, invoice, peer) if channel else None
    if binding is None:
        raise HTTPException(409, "A autorização exige uma conversa individual no WhatsApp oficial com número principal confirmado.")
    grant = await db.get(InvoiceFlowPermission, conversation_id, with_for_update=True)
    if not grant:
        db.add(InvoiceFlowPermission(
            conversation_id=conversation.id, workspace_id=workspace_id, invoice_id=invoice.id,
            approved_by=actor.id, binding=binding,
        ))
        audit(db, workspace_id, actor.id, "invoice_flow_enabled", invoice.id)
    elif grant.workspace_id != workspace_id:
        raise HTTPException(409, "A autorização da cobrança precisa ser revista.")
    elif grant.invoice_id != invoice.id or grant.binding != binding:
        grant.invoice_id, grant.binding, grant.revision, grant.approved_by = invoice.id, binding, uuid4(), actor.id
        audit(db, workspace_id, actor.id, "invoice_flow_enabled", invoice.id)
    response.headers["Cache-Control"] = "no-store"
    return {"invoice_id": invoice.id}


@router.delete("/conversations/{conversation_id}/customer-billing/flow-payment", status_code=204)
async def revoke_flow_payment(workspace_id: UUID, conversation_id: UUID, db: DB, actor: FinanceUser):
    await get_visible_conversation_or_404(db, workspace_id, conversation_id, actor.id)
    grant = await db.get(InvoiceFlowPermission, conversation_id, with_for_update=True)
    if grant and grant.workspace_id == workspace_id:
        audit(db, workspace_id, actor.id, "invoice_flow_revoked", grant.invoice_id)
        await db.delete(grant)


@router.get("/conversations/{conversation_id}/customer-billing/invoices/{invoice_id}/payment")
async def payment_options(workspace_id: UUID, conversation_id: UUID, invoice_id: UUID, response: Response, db: DB, actor: FinanceUser):
    connection, contact, customer = await billing_context(db, workspace_id, conversation_id, actor.id)
    row = await db.scalar(select(CustomerInvoice).where(
        CustomerInvoice.id == invoice_id, CustomerInvoice.workspace_id == workspace_id,
        CustomerInvoice.contact_id == contact.id, CustomerInvoice.mode == connection.mode,
    ).with_for_update())
    if row is None:
        raise HTTPException(404, "Cobrança não encontrada nesta conversa.")
    verify_customer(await asaas_query(connection, f"/customers/{customer.provider_id}"), customer.provider_id, contact.document)
    data = await asaas_query(connection, f"/payments/{row.provider_id}")
    fields = invoice_fields(data, row.provider_id, customer.provider_id)
    await apply_verified_invoice(db, row, fields)
    await db.flush()
    await db.refresh(row)
    result = {**invoice_public(row), "pix": None, "boleto_line": None, "invoice_url": None, "boleto_url": None}
    if row.status in ACTIVE_INVOICES:
        result.update(invoice_url=row.invoice_url, boleto_url=row.boleto_url)
        if row.method in {"PIX", "BOLETO", "UNDEFINED"}:
            try:
                pix = await asaas_query(connection, f"/payments/{row.provider_id}/pixQrCode")
                if isinstance(pix.get("payload"), str) and len(pix["payload"]) <= 4096:
                    result["pix"] = pix["payload"]
            except HTTPException:
                pass
        if row.method == "BOLETO":
            try:
                boleto = await asaas_query(connection, f"/payments/{row.provider_id}/identificationField")
                line = boleto.get("identificationField")
                if isinstance(line, str) and line.isascii() and line.isdecimal() and 44 <= len(line) <= 48:
                    result["boleto_line"] = line
            except HTTPException:
                pass
    audit(db, workspace_id, actor.id, "billing_second_copy_requested", row.id)
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post("/customer-billing/webhook-token")
async def rotate_webhook_token(workspace_id: UUID, db: DB, actor: Admin, response: Response):
    connection = await db.get(CustomerBillingConnection, workspace_id, with_for_update=True)
    if not connection:
        raise HTTPException(409, "Conecte o Asaas antes de configurar o webhook.")
    raw = token_urlsafe(32)
    credentials = decrypt_payload(connection.encrypted_credential)
    credentials["webhook_hash"] = sha256(raw.encode()).hexdigest()
    connection.encrypted_credential = encrypt_payload(credentials)
    response.headers["Cache-Control"] = "no-store"
    audit(db, workspace_id, actor.id, "billing_webhook_token_rotated")
    return {"token": raw, "path": f"/api/v1/public/asaas/{workspace_id}/{connection.mode}"}


@webhook_router.post("/public/asaas/{workspace_id}/{mode}")
async def receive_event(workspace_id: UUID, mode: Literal["sandbox", "production"], request: Request, db: DB,
                        asaas_access_token: Annotated[str, Header(max_length=255)] = ""):
    connection = await db.get(CustomerBillingConnection, workspace_id)
    if not connection or connection.mode != mode:
        raise HTTPException(404, "Integração indisponível.")
    expected = decrypt_payload(connection.encrypted_credential).get("webhook_hash")
    if not expected or not asaas_access_token or not hmac.compare_digest(expected, sha256(asaas_access_token.encode()).hexdigest()):
        raise HTTPException(403, "Evento sem autorização.")
    buffer = bytearray()
    async for chunk in request.stream():
        if len(buffer) + len(chunk) > 192_000:
            raise HTTPException(413, "Evento muito grande.")
        buffer.extend(chunk)
    try:
        payload = json.loads(buffer, parse_float=Decimal)
        event_id, event_type, payment = payload["id"], payload["event"], payload["payment"]
        if (not isinstance(event_id, str) or len(event_id) > 128
                or not re.fullmatch(r"[A-Za-z0-9_-]+(?:&[A-Za-z0-9_-]+)?", event_id)):
            raise ValueError
        if not isinstance(event_type, str) or not isinstance(payment, dict):
            raise ValueError
        provider_id, provider_customer = payment["id"], payment["customer"]
        if not isinstance(provider_id, str) or not re.fullmatch(r"pay_[A-Za-z0-9_-]{1,70}", provider_id):
            raise ValueError
        if not isinstance(provider_customer, str) or not re.fullmatch(r"cus_[A-Za-z0-9_-]{1,70}", provider_customer):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError, ArithmeticError):
        raise HTTPException(400, "Evento inválido.") from None
    if event_type not in PAYMENT_EVENTS and event_type not in RECHECK_EVENTS:
        return {"received": True}
    invoice = await db.scalar(select(CustomerInvoice).join(BillingCustomer, and_(
        BillingCustomer.contact_id == CustomerInvoice.contact_id,
        BillingCustomer.workspace_id == CustomerInvoice.workspace_id,
        BillingCustomer.mode == CustomerInvoice.mode,
    )).where(
        CustomerInvoice.workspace_id == workspace_id, CustomerInvoice.mode == mode,
        CustomerInvoice.provider_id == provider_id, BillingCustomer.provider_id == provider_customer,
    ).with_for_update(of=CustomerInvoice).execution_options(populate_existing=True))
    if invoice:
        accepted = await db.scalar(insert(InvoiceProviderEvent).values(
            workspace_id=workspace_id, invoice_id=invoice.id, mode=mode, event_id=event_id, event_type=event_type,
        ).on_conflict_do_nothing(constraint="uq_invoice_provider_event").returning(InvoiceProviderEvent.id))
        if accepted:
            if event_type in PAYMENT_EVENTS:
                status = PAYMENT_EVENTS[event_type]
                if status == "RECEIVED" and (payment.get("status") == "RECEIVED_IN_CASH"
                                              or payment.get("billingType") == "RECEIVED_IN_CASH"):
                    status = "RECEIVED_IN_CASH"
                if status in PAYMENT_STATUSES and payment.get("status", status) != status:
                    return {"received": True}
                if not stale_status(invoice.status, status):
                    record_payment_fields(invoice, payment_fields(payment, status))
                await apply_observed_payment(db, invoice, status)
            else:
                cadence = await db.get(InvoiceCadence, invoice.id)
                if cadence and not cadence.stop_reason:
                    cadence.next_on = datetime.now(ZONE).date()
                    cadence.attempt_after = None
    return {"received": True}


async def cadence_context(db, workspace_id, conversation_id, invoice_id, actor, *, lock=False):
    connection, contact, _ = await billing_context(db, workspace_id, conversation_id, actor)
    query = select(CustomerInvoice).where(
        CustomerInvoice.id == invoice_id, CustomerInvoice.contact_id == contact.id,
        CustomerInvoice.workspace_id == workspace_id,
        CustomerInvoice.mode == connection.mode,
    )
    invoice = await db.scalar(query.with_for_update() if lock else query)
    if not invoice:
        raise HTTPException(404, "Cobrança não encontrada.")
    cadence = await db.get(InvoiceCadence, invoice_id)
    if cadence and cadence.conversation_id != conversation_id:
        raise HTTPException(409, "Esta cobrança tem lembretes vinculados a outra conversa.")
    return invoice, cadence


def cadence_out(cadence):
    if not cadence:
        return None
    return {
        "scheduled": cadence.stop_reason is None and cadence.next_on is not None,
        "next_on": cadence.next_on, "days": cadence.days, "stop_reason": cadence.stop_reason,
        "recipient_last_four": cadence.recipient[-4:],
        "template_id": cadence.template.get("id"), "bindings": cadence.template.get("bindings", []),
    }


@router.get(BILLING_THREAD + "/cadence")
async def get_cadence(workspace_id: UUID, conversation_id: UUID, invoice_id: UUID, db: DB, actor: FinanceUser):
    invoice, cadence = await cadence_context(db, workspace_id, conversation_id, invoice_id, actor.id)
    rows = await db.execute(select(InvoiceNotice, Message).outerjoin(
        Message, (Message.id == InvoiceNotice.message_id) & (Message.workspace_id == workspace_id),
    ).where(InvoiceNotice.invoice_id == invoice.id, InvoiceNotice.workspace_id == workspace_id)
        .order_by(InvoiceNotice.scheduled_on.desc()).limit(60))
    return {"cadence": cadence_out(cadence), "notices": [notice_out(notice, message) for notice, message in rows]}


@router.put(BILLING_THREAD + "/cadence")
async def schedule_cadence(workspace_id: UUID, conversation_id: UUID, invoice_id: UUID,
                           body: CadenceInput, db: DB, actor: FinanceUser):
    invoice, cadence = await cadence_context(db, workspace_id, conversation_id, invoice_id, actor.id, lock=True)
    if invoice.mode != "production":
        raise HTTPException(409, "O ambiente de teste do Asaas não envia lembretes a clientes.")
    if body.template.parameters or body.template.named_parameters:
        raise HTTPException(422, "As variáveis do lembrete são preenchidas pela cobrança.")
    if invoice.status not in ACTIVE_INVOICES:
        raise HTTPException(409, "A cobrança precisa estar em aberto para programar lembretes.")
    await verified_invoice(db, invoice)
    if invoice.status not in ACTIVE_INVOICES or not invoice.invoice_url:
        raise HTTPException(409, "A cobrança precisa estar em aberto e ter um link válido.")
    candidate = cadence or InvoiceCadence(invoice_id=invoice.id, workspace_id=workspace_id, conversation_id=conversation_id)
    candidate.recipient = body.recipient
    _, channel = await verified_destination(db, invoice, candidate)
    templates = await list_approved_templates(db, channel, name=body.template.name)
    chosen = next((item for item in templates["items"] if
        (item["id"], item["name"], item["language"], item["category"], item["parameters"])
        == (body.template.id, body.template.name, body.template.language, "UTILITY", 3)
        and item.get("automation_eligible") is not False), None)
    if chosen is None:
        raise HTTPException(422, "Escolha um modelo de utilidade aprovado com três variáveis.")
    if chosen.get("parameter_format") == "NAMED":
        if ({(item.component, item.name) for item in body.bindings}
                != {(item["component"], item["name"]) for item in chosen["named_variables"]}
                or {item.field for item in body.bindings} != set(INVOICE_TEMPLATE_FIELDS)):
            raise HTTPException(422, "Vincule valor, vencimento e link a três variáveis distintas no corpo do modelo.")
    elif body.bindings:
        raise HTTPException(422, "O modelo posicional usa a ordem valor, vencimento e link.")
    local = datetime.now(timezone.utc).astimezone(ZONE)
    earliest = local.date() + timedelta(days=int(local.time() >= CLOSES))
    schedule = sorted(set(body.days))
    due = next_day(invoice.due_on, schedule, earliest)
    if due is None:
        raise HTTPException(422, "Todos os dias escolhidos já passaram.")
    candidate.approved_by, candidate.stop_reason = actor.id, None
    candidate.days, candidate.next_on, candidate.revision = schedule, due, uuid4()
    candidate.attempt_after = None
    candidate.template = body.template.model_dump(exclude={"parameters", "named_parameters"})
    if body.bindings:
        candidate.template["bindings"] = [item.model_dump() for item in body.bindings]
    if not cadence:
        db.add(candidate)
    audit(db, workspace_id, actor.id, "billing_cadence_enabled", invoice.id)
    return cadence_out(candidate)


@router.delete(BILLING_THREAD + "/cadence", status_code=204)
async def pause_cadence(workspace_id: UUID, conversation_id: UUID, invoice_id: UUID, db: DB, actor: FinanceUser):
    invoice, cadence = await cadence_context(db, workspace_id, conversation_id, invoice_id, actor.id, lock=True)
    if cadence:
        stop(cadence, "paused")
        audit(db, workspace_id, actor.id, "billing_cadence_paused", invoice.id)


def notice_out(notice, message):
    delivery = message.provider_status if message else None
    return {
        "id": notice.id, "invoice_id": notice.invoice_id, "scheduled_on": notice.scheduled_on,
        "status": notice.status if notice.status != "queued" or not delivery else delivery,
        "reason": notice.reason,
    }


@router.get("/customer-billing/notices")
async def list_notices(workspace_id: UUID, db: DB, actor: FinanceUser,
                       offset: Annotated[int, Query(ge=0, le=100000)] = 0):
    rows = await db.execute(select(InvoiceNotice, Message).outerjoin(
        Message, (Message.id == InvoiceNotice.message_id) & (Message.workspace_id == workspace_id),
    ).where(InvoiceNotice.workspace_id == workspace_id)
        .order_by(InvoiceNotice.scheduled_on.desc(), InvoiceNotice.id).offset(offset).limit(100))
    return [notice_out(notice, message) for notice, message in rows]
