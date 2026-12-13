"""Customer billing queries are isolated from the platform subscription."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from cryptography.exceptions import InvalidTag
from fastapi import HTTPException

from app.core.encryption import decrypt_payload


PROVIDER_URLS = {"sandbox": "https://api-sandbox.asaas.com/v3", "production": "https://api.asaas.com/v3"}
ASAAS_DOMAINS = {"asaas.com", "asaas.com.br"}
ACTIVE_INVOICES = {"PENDING", "OVERDUE"}
PAYMENT_STATUSES = {"CONFIRMED", "RECEIVED", "RECEIVED_IN_CASH"}
FINANCE_ROLES = ("admin", "supervisor")
ZONE = ZoneInfo("America/Sao_Paulo")


async def asaas_query(connection, path):
    try:
        credential = decrypt_payload(connection.encrypted_credential)["token"]
        async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
            response = await client.get(PROVIDER_URLS[connection.mode] + path, headers={"access_token": credential})
            if response.status_code == 404:
                raise HTTPException(404, "Registro não encontrado no Asaas.")
            response.raise_for_status()
        parsed = response.json(parse_float=Decimal)
        if not isinstance(parsed, dict):
            raise ValueError
        return parsed
    except (httpx.HTTPError, InvalidTag, ValueError, KeyError, TypeError, ArithmeticError):
        raise HTTPException(502, "O Asaas não confirmou a consulta.") from None


def digits(value):
    return re.sub(r"\D", "", value or "")


def verify_customer(payload, customer_id, document):
    identity = digits(document)
    candidate = payload.get("cpfCnpj")
    if (payload.get("id") != customer_id or len(identity) not in (11, 14)
            or not isinstance(candidate, str) or digits(candidate) != identity):
        raise HTTPException(409, "O documento do cliente no Asaas precisa coincidir com o cadastro do contato.")


def allowed_payment_url(value):
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if parts.scheme == "https" and any(host == domain or host.endswith("." + domain) for domain in ASAAS_DOMAINS):
            if not parts.username and not parts.password and parts.port in (None, 443):
                return value
    except ValueError:
        pass
    return None


def asaas_amount_cents(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and 0 < amount < 10**12 and amount == amount.quantize(Decimal("0.01")):
            return int(amount * 100)
    except ArithmeticError:
        pass
    return None


def payment_fields(data, status):
    if status not in PAYMENT_STATUSES:
        return {}
    # For boleto, the customer's payment day can precede the Asaas processing day.
    value = data.get("clientPaymentDate")
    if value is None and (data.get("billingType") == "PIX" or status == "RECEIVED_IN_CASH"):
        value = data.get("paymentDate")
    paid_on, paid_at = None, None
    if isinstance(value, str):
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                paid_on = date.fromisoformat(value)
            elif re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value):
                paid_at = datetime.fromisoformat(value)
                paid_on = paid_at.astimezone(ZONE).date()
        except (ValueError, OverflowError):
            paid_on, paid_at = None, None
    return {"paid_on": paid_on, "paid_at": paid_at, "paid_amount_cents": asaas_amount_cents(data.get("value"))}


def record_payment_fields(invoice, fields, *, from_lookup=False):
    """Merge paid snapshots without replacing a known instant with date-only evidence."""
    changes = {}
    paid_on, paid_at = fields.get("paid_on"), fields.get("paid_at")
    if fields.get("paid_amount_cents") is not None:
        changes["paid_amount_cents"] = fields["paid_amount_cents"]
    if paid_on is not None and (from_lookup or not invoice.payment_time_conflict):
        conflict = (
            invoice.paid_on is not None and invoice.paid_on != paid_on
            or paid_at is not None and invoice.paid_at is not None and invoice.paid_at != paid_at
        )
        if conflict and not from_lookup:
            changes.update(paid_on=None, paid_at=None, payment_time_conflict=True)
        else:
            changes.update(paid_on=paid_on, payment_time_conflict=False)
            if paid_at is not None or invoice.paid_on != paid_on:
                changes["paid_at"] = paid_at
    for key, value in changes.items():
        if getattr(invoice, key) != value:
            setattr(invoice, key, value)


def invoice_fields(data, provider_id, customer_id):
    if data.get("id") != provider_id or data.get("customer") != customer_id:
        raise HTTPException(409, "A cobrança não corresponde ao cliente verificado.")
    try:
        status, method = data["status"], data["billingType"]
        if not isinstance(status, str) or not re.fullmatch(r"[A-Z_]{1,32}", status):
            raise ValueError
        if not isinstance(method, str) or not re.fullmatch(r"[A-Z_]{1,16}", method):
            raise ValueError
        amount = asaas_amount_cents(data["value"])
        if amount is None:
            raise ValueError
        if data.get("deleted") is True:
            status = "DELETED"
        return {"status": status, "method": method, "amount_cents": amount,
                "due_on": date.fromisoformat(data["dueDate"]),
                "invoice_url": allowed_payment_url(data.get("invoiceUrl")),
                "boleto_url": allowed_payment_url(data.get("bankSlipUrl")),
                **payment_fields(data, status)}
    except (ValueError, KeyError, TypeError, InvalidOperation):
        raise HTTPException(502, "A cobrança retornou dados incompletos.") from None
