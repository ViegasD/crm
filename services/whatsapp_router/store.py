"""Transactional inbox deliveries and provider send reservations."""

from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy import (
    JSON, Column, Float, Integer, MetaData, String, Table, create_engine, delete,
    UniqueConstraint, func, or_, select, update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert


metadata = MetaData()
sends = Table(
    "router_sends", metadata,
    Column("id", String(64), primary_key=True),
    Column("callback", String(48), unique=True, nullable=False),
    Column("product", String(8), nullable=False),
    Column("request_id", String(128), nullable=False),
    Column("channel", JSON, nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("payload", JSON),
    Column("response", JSON),
    Column("state", String(16), nullable=False),
    Column("http_status", Integer),
    Column("updated_at", Float, nullable=False, index=True),
)
deliveries = Table(
    "router_deliveries", metadata,
    Column("sequence", Integer, primary_key=True, autoincrement=True),
    Column("id", String(64), unique=True, nullable=False),
    Column("product", String(8), nullable=False),
    Column("envelope", JSON),
    Column("state", String(16), nullable=False),
    Column("attempts", Integer, nullable=False, default=0),
    Column("next_attempt", Float, nullable=False, index=True),
    Column("lease_until", Float),
    Column("lease_token", String(32)),
    Column("last_status", Integer),
)
crm_bindings = Table(
    "router_crm_bindings", metadata,
    Column("app_id", String(32), primary_key=True),
    Column("phone_number_id", String(32), primary_key=True),
    Column("waba_id", String(32), nullable=False),
    Column("workspace_id", String(36), nullable=False),
    Column("connection_id", String(36), nullable=False),
    UniqueConstraint("connection_id"),
)
agencia_bindings = Table(
    "router_agencia_bindings", metadata,
    Column("app_id", String(32), primary_key=True),
    Column("phone_number_id", String(32), primary_key=True),
    Column("waba_id", String(32), nullable=False),
    Column("workspace_id", String(128), nullable=False),
    Column("connection_id", String(128), nullable=False, unique=True),
)


class Store:
    def __init__(self, url: str):
        self.engine = create_engine(url, pool_pre_ping=True)
        if self.engine.dialect.name not in {"postgresql", "sqlite"}:
            raise ValueError("Use PostgreSQL or a local SQLite test database")
        self.insert = pg_insert if self.engine.dialect.name == "postgresql" else sqlite_insert
        metadata.create_all(self.engine)

    def close(self):
        self.engine.dispose()

    @contextmanager
    def transaction(self):
        with self.engine.begin() as db:
            yield db

    def enqueue(self, db, product, envelope, now):
        result = db.execute(self.insert(deliveries).values(
            id=envelope["id"], product=product, envelope=envelope, state="pending", next_attempt=now
        ).on_conflict_do_nothing(index_elements=["id"]))
        return result.rowcount

    def get_crm_binding(self, db, app_id, phone_number_id):
        return db.execute(select(crm_bindings).where(
            crm_bindings.c.app_id == app_id, crm_bindings.c.phone_number_id == phone_number_id,
        )).mappings().one_or_none()

    def find_crm_binding(self, db, workspace_id, connection_id):
        return db.execute(select(crm_bindings).where(
            crm_bindings.c.workspace_id == workspace_id, crm_bindings.c.connection_id == connection_id,
        )).mappings().one_or_none()

    def bind_crm_number(self, **values):
        with self.transaction() as db:
            db.execute(self.insert(crm_bindings).values(**values).on_conflict_do_nothing())
            stored = self.get_crm_binding(db, values["app_id"], values["phone_number_id"])
            return stored is not None and dict(stored) == values

    def get_agencia_binding(self, db, app_id, phone_number_id):
        return db.execute(select(agencia_bindings).where(
            agencia_bindings.c.app_id == app_id, agencia_bindings.c.phone_number_id == phone_number_id,
        )).mappings().one_or_none()

    def bind_agencia_number(self, **values):
        with self.transaction() as db:
            db.execute(self.insert(agencia_bindings).values(**values).on_conflict_do_nothing())
            stored = self.get_agencia_binding(db, values["app_id"], values["phone_number_id"])
            return stored is not None and dict(stored) == values

    def reserve(self, **values):
        with self.transaction() as db:
            created = db.execute(self.insert(sends).values(
                **values, state="submitting", callback="router-" + uuid4().hex
            ).on_conflict_do_nothing(index_elements=["id"])).rowcount
            row = db.execute(select(sends).where(sends.c.id == values["id"])).mappings().one()
            return bool(created), row

    def get_send(self, db, *, id=None, callback=None):
        clause = sends.c.id == id if id is not None else sends.c.callback == callback
        return db.execute(select(sends).where(clause).with_for_update()).mappings().first()

    def finish_send(self, db, send_id, state, status, response, now):
        db.execute(update(sends).where(sends.c.id == send_id).values(
            state=state, http_status=status, response=response, updated_at=now,
            **({"payload": None} if state in {"confirmed", "rejected"} else {}),
        ))

    def claim(self, now):
        available = or_(
            (deliveries.c.state == "pending") & (deliveries.c.next_attempt <= now),
            (deliveries.c.state == "leased") & (deliveries.c.lease_until <= now),
        )
        with self.transaction() as db:
            candidates = select(deliveries.c.sequence).where(available).order_by(deliveries.c.sequence).limit(32)
            if db.dialect.name == "postgresql":
                candidates = candidates.with_for_update(skip_locked=True)
            return db.execute(update(deliveries).where(
                deliveries.c.sequence.in_(candidates.scalar_subquery()), available,
            ).values(
                state="leased", attempts=deliveries.c.attempts + 1,
                lease_until=now + 600, lease_token=uuid4().hex,
            ).returning(*deliveries.c)).mappings().all()

    def finish_delivery(self, row, now, status, *, retry=False, state="done"):
        with self.transaction() as db:
            db.execute(update(deliveries).where(
                deliveries.c.sequence == row["sequence"], deliveries.c.lease_token == row["lease_token"],
            ).values(
                state="pending" if retry else state,
                next_attempt=now + min(1800, 5 * 2**min(row["attempts"], 9)) if retry else now,
                lease_token=None, lease_until=None, last_status=status,
                **({"envelope": None} if not retry and state in {"done", "revoked"} else {}),
            ))

    def maintenance(self, now):
        with self.transaction() as db:
            # Keep the send identity when transport was inconclusive, even after expiring its text.
            db.execute(update(sends).where(
                sends.c.state.in_(["submitting", "uncertain"]), sends.c.updated_at < now - 86400 * 7,
            ).values(state="expired", payload=None))
            db.execute(update(deliveries).where(
                deliveries.c.state.in_(["pending", "failed"]), deliveries.c.next_attempt < now - 86400 * 7,
            ).values(state="expired", envelope=None))
            db.execute(delete(deliveries).where(
                deliveries.c.state.in_(["done", "revoked", "expired"]),
                deliveries.c.next_attempt < now - 86400 * 30,
            ))

    def counts(self, product):
        with self.transaction() as db:
            result = {}
            for name, table in (("deliveries", deliveries), ("sends", sends)):
                result[name] = dict(db.execute(
                    select(table.c.state, func.count()).where(table.c.product == product).group_by(table.c.state)
                ).tuples().all())
            return result
