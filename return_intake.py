"""Immutable WMS custody receipts for physical client returns.

These receipts record goods accepted into the existing control/quarantine gate.
They do not create a StockMovement, admit goods for picking, or post/refund money.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BeforeValidator, Field, field_validator, model_validator
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    event,
    func,
    select,
    text,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

import modules.wms.invoice_shipments  # noqa: F401 — registers PhysicalShipmentAct metadata
from core.db.base import Base
from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.runtime.deps import get_core, get_session
from core.services.auth import require_permission
from modules.accounting.schemas import Input
from modules.accounting.shipment_return_reconciliation import ShipmentReturnReconciliation

_MINSK = ZoneInfo("Europe/Minsk")
_QTY_RE = re.compile(r"^[0-9]{1,12}(?:\.[0-9]{1,2})?$")


def _quantity(value):
    if not isinstance(value, str) or not _QTY_RE.fullmatch(value):
        raise ValueError("Use a positive decimal quantity with at most six decimal places")
    try:
        qty = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Invalid return quantity") from exc
    if not qty.is_finite() or qty <= 0:
        raise ValueError("Return quantity must be positive and finite")
    return qty


ReturnQuantity = Annotated[
    Decimal,
    BeforeValidator(_quantity),
    Field(gt=0, max_digits=14, decimal_places=2),
]


class ReturnLot(Input):
    line_source: str = Field(min_length=1, max_length=200)
    lot: str = Field(min_length=1, max_length=200)
    receipt_line_id: int = Field(gt=0, strict=True)
    accepted_quantity: ReturnQuantity


class ReturnIntakeCommand(Input):
    request_key: UUID
    expected_previous_intake_id: int | None = Field(default=None, gt=0, strict=True)
    warehouse_id: int = Field(gt=0, strict=True)
    act_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    custody_reference: str = Field(min_length=1, max_length=255)
    evidence_refs: list[str] = Field(min_length=1, max_length=50)
    lots: list[ReturnLot] = Field(min_length=1, max_length=10_000)
    baseline_record_id: int = Field(gt=0, strict=True)
    baseline_record_digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("custody_reference", mode="before")
    @classmethod
    def normalize_custody_reference(cls, value):
        if not isinstance(value, str):
            raise ValueError("A physical custody/tag reference is required")
        value = value.strip()
        if not value or len(value) > 255:
            raise ValueError("A nonblank custody/tag reference of at most 255 characters is required")
        return value

    @field_validator("evidence_refs", mode="before")
    @classmethod
    def normalize_evidence_refs(cls, values):
        if not isinstance(values, list):
            return values
        normalized = []
        for value in values:
            if not isinstance(value, str):
                raise ValueError("Evidence references must be text")
            value = value.strip()
            if not value or len(value) > 500:
                raise ValueError("Evidence references must be nonblank and at most 500 characters")
            normalized.append(value)
        return normalized

    @model_validator(mode="after")
    def validate_command_shape(self):
        keys = [(row.line_source, row.lot, row.receipt_line_id) for row in self.lots]
        if len(set(keys)) != len(keys):
            raise ValueError("A shipment lot may be received only once per command")
        if len(set(self.evidence_refs)) != len(self.evidence_refs):
            raise ValueError("Evidence references must be unique")
        return self


class ShipmentReturnIntake(Base):
    """Immutable organization-scoped WMS return custody receipt."""

    __tablename__ = "shipment_return_intake"
    __table_args__ = (
        UniqueConstraint("organization_id", "request_key", name="uq_return_intake_org_request"),
        CheckConstraint("organization_id > 0 AND act_id > 0 AND baseline_record_id > 0",
                        name="return_intake_positive_anchors"),
        CheckConstraint("warehouse_id > 0", name="return_intake_warehouse_positive"),
        CheckConstraint("status = 'pending_control'", name="return_intake_pending_control"),
        CheckConstraint("length(act_digest) = 64 AND length(baseline_record_digest) = 64 "
                        "AND length(request_digest) = 64 AND length(record_digest) = 64",
                        name="return_intake_digest_lengths"),
        Index("ix_return_intake_source_id", "organization_id", "source_key", "id"),
        {"schema": "wms"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id", ondelete="RESTRICT"))
    act_id: Mapped[int] = mapped_column(ForeignKey("wms.physical_shipment_act.id", ondelete="RESTRICT"))
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"))
    warehouse: Mapped[str] = mapped_column(String(128))
    source_key: Mapped[str] = mapped_column(String(36))
    request_key: Mapped[str] = mapped_column(String(36))
    request_digest: Mapped[str] = mapped_column(String(64))
    accepted_on: Mapped[date] = mapped_column(Date)
    act_digest: Mapped[str] = mapped_column(String(64))
    baseline_record_id: Mapped[int] = mapped_column(
        ForeignKey("accounting.shipment_return_reconciliation.id", ondelete="RESTRICT"),
    )
    baseline_record_digest: Mapped[str] = mapped_column(String(64))
    baseline_cutoff_date: Mapped[date] = mapped_column(Date)
    actor: Mapped[str] = mapped_column(String(256))
    custody_reference: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(24), default="pending_control", server_default="pending_control")
    evidence_refs: Mapped[list] = mapped_column(JSON)
    snapshot: Mapped[dict] = mapped_column(JSON)
    record_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ShipmentReturnIntakeLine(Base):
    """Exact received lot quantity tied to the original accepted receipt origin."""

    __tablename__ = "shipment_return_intake_line"
    __table_args__ = (
        UniqueConstraint("intake_id", "line_source", "lot", "receipt_line_id", name="uq_return_intake_line_lot"),
        CheckConstraint("accepted_quantity > 0 AND accepted_quantity < 1000000000000",
                        name="return_intake_line_positive_quantity"),
        Index("uq_return_intake_line_intake_id_id", "intake_id", "id", unique=True),
        Index("ix_return_intake_line_intake_id", "intake_id", "id"),
        {"schema": "wms"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    intake_id: Mapped[int] = mapped_column(
        ForeignKey("wms.shipment_return_intake.id", ondelete="RESTRICT"),
    )
    line_source: Mapped[str] = mapped_column(String(200))
    lot: Mapped[str] = mapped_column(String(200))
    receipt_line_id: Mapped[int] = mapped_column(ForeignKey("wms.receipt_line.id", ondelete="RESTRICT"))
    source_movement_id: Mapped[int] = mapped_column(ForeignKey("wms.stock_movement.id", ondelete="RESTRICT"))
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"))
    warehouse: Mapped[str] = mapped_column(String(128))
    sku_code: Mapped[str] = mapped_column(String(64))
    accepted_quantity: Mapped[Decimal] = mapped_column(Numeric(14, 2))


def _immutable(*args):
    raise ValueError("Physical return intake records are immutable")


for _model in (ShipmentReturnIntake, ShipmentReturnIntakeLine):
    event.listen(_model, "before_update", _immutable)
    event.listen(_model, "before_delete", _immutable)


router = APIRouter(tags=["WMS возвраты"])


async def transaction(session=Depends(get_session)):
    try:
        yield session
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(409, "Команда возврата уже обработана или конфликтует; перечитайте реестр") from exc
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


async def _require_schema(session):
    """Report 0232 as unavailable on pre-migration contours; never create schema at runtime."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        ready = await session.scalar(text(
            "SELECT to_regclass('wms.shipment_return_intake') IS NOT NULL "
            "AND to_regclass('wms.shipment_return_intake_line') IS NOT NULL"
        ))
    elif dialect == "sqlite":
        ready = await session.scalar(text(
            "SELECT count(*) = 2 FROM sqlite_master WHERE type='table' "
            "AND name IN ('shipment_return_intake','shipment_return_intake_line')"
        ))
    else:
        ready = False
    if ready is not True:
        raise HTTPException(503, "Сначала примените миграцию WMS возвратов 0232")


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _units(value) -> int:
    try:
        quantity = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(409, "Количество возврата не подтверждено") from exc
    if not quantity.is_finite() or quantity <= 0:
        raise HTTPException(409, "Количество возврата должно быть положительным")
    scaled = quantity * 1_000_000
    if scaled != scaled.to_integral_value():
        raise HTTPException(409, "Точность количества возврата превышает шесть знаков")
    return int(scaled)


def _units_allow_zero(value) -> int:
    try:
        quantity = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(409, "Количество исторической сверки не подтверждено") from exc
    if not quantity.is_finite() or quantity < 0:
        raise HTTPException(409, "Количество исторической сверки не подтверждено")
    scaled = quantity * 1_000_000
    if scaled != scaled.to_integral_value():
        raise HTTPException(409, "Точность исторической сверки превышает шесть знаков")
    return int(scaled)


def _quantity_text(units: int) -> str:
    return (f"{units // 1_000_000}.{units % 1_000_000:06d}").rstrip("0").rstrip(".")


def _source_name(organization_id: int, source_key: str) -> str:
    return f"wms:physical-shipment:{organization_id}:{source_key}"


def _actor(scope) -> str:
    identity = getattr(scope, "_identity", None)
    if (not isinstance(identity, tuple) or len(identity) != 2
            or identity[0] not in {"dev", "oidc"} or not isinstance(identity[1], str)
            or not identity[1].strip()):
        raise HTTPException(403, "Личность приёмщика склада не подтверждена")
    actor = f"{identity[0]}:{identity[1]}"
    if len(actor) > 256:
        raise HTTPException(403, "Личность приёмщика склада не подтверждена")
    return actor


async def _access_scope(session, core, user, organization_id: int, action: str):
    from modules.wms.warehouse_access import resolve_warehouse_access_scope

    permission = "wms.count" if action == "receive" else "wms.read"
    scope = await resolve_warehouse_access_scope(
        session, user, organization_id, core=core, required_permission=permission,
    )
    if scope is None:
        raise HTTPException(403, "Нет действующего права WMS для организации")
    return scope


async def _lock_names(session, scope, names, action: str, *, require_all=True):
    from modules.wms.origin_tracking import lock_warehouse_names
    from modules.wms.warehouse_access import lock_warehouse_access_scope_for_names

    names = tuple(sorted(set(names)))
    if not names:
        raise HTTPException(409, "В акте возврата не подтверждён выбранный склад")
    await lock_warehouse_names(session, names)
    return await lock_warehouse_access_scope_for_names(
        session, scope, names, action, require_all=require_all, include_inactive=(action == "read"),
    )


async def _shipment_context(session, organization_id: int, key: UUID, core):
    from modules.accounting import service as accounting_service
    from modules.accounting import shipment_return_basis
    from modules.accounting.routes import verified_shipment_document_source

    try:
        document = await verified_shipment_document_source(
            session, organization_id, key, core, include_batches=True,
        )
        receipt = document["receipt"]
        basis = await shipment_return_basis.original_basis(session, organization_id, receipt)
    except HTTPException:
        raise
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        detail = (str(exc) if isinstance(exc, accounting_service.AccountingError)
                  else "Не удалось подтвердить исходный акт и бухгалтерское основание возврата.")
        raise HTTPException(409, detail) from exc
    if receipt.get("source_key") != str(key) or basis.get("act_digest") != receipt.get("digest"):
        raise HTTPException(409, "Исходный акт возврата изменился или не прошёл проверку")
    return receipt, basis


def _basis_lots(basis: dict) -> tuple[dict, dict]:
    expected = {}
    units_by_identity = {}
    unit_by_identity = {}
    for line in basis.get("lines", []):
        unit = str(line.get("unit", "")).strip().lower().rstrip(".")
        for lot in line.get("lots", []):
            identity = (lot.get("line_source"), lot.get("lot"), lot.get("receipt_line_id"))
            if (not isinstance(identity[0], str) or not identity[0]
                    or not isinstance(identity[1], str) or not identity[1]
                    or type(identity[2]) is not int or identity[2] <= 0 or identity in expected):
                raise HTTPException(409, "Состав исходных партий отгрузки неоднозначен")
            try:
                shipped_quantity = Decimal(str(lot["shipped_quantity"]))
                shipped_scaled = shipped_quantity * 1_000_000
                if not shipped_quantity.is_finite() or shipped_scaled != shipped_scaled.to_integral_value():
                    raise ValueError("quantity precision")
                shipped_units = int(shipped_scaled)
                warehouse_id = lot["warehouse_id"]
                source_movement_id = lot["source_movement_id"]
                warehouse = lot["warehouse"]
                sku_code = line["sku"]
            except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
                raise HTTPException(409, "Склад, партия или исходное количество не подтверждены") from exc
            if (shipped_units <= 0 or type(warehouse_id) is not int or warehouse_id <= 0
                    or type(source_movement_id) is not int or source_movement_id <= 0
                    or not isinstance(warehouse, str) or not warehouse.strip()
                    or not isinstance(sku_code, str) or not sku_code.strip()):
                raise HTTPException(409, "Склад, партия или исходное количество не подтверждены")
            expected[identity] = {
                **lot,
                "warehouse_id": warehouse_id,
                "source_movement_id": source_movement_id,
                "warehouse": warehouse,
                "sku_code": sku_code,
            }
            units_by_identity[identity] = shipped_units
            unit_by_identity[identity] = unit
    if not expected:
        raise HTTPException(409, "В исходном акте нет подтверждённых партий для возврата")
    return expected, {"shipped": units_by_identity, "unit": unit_by_identity}


def _readable_identities(expected: dict, warehouse_names: set[str]) -> list[tuple[str, str, int]]:
    identities = [
        identity for identity in sorted(expected)
        if expected[identity]["warehouse"] in warehouse_names
    ]
    if not identities:
        raise HTTPException(403, "Нет доступа к исходным складам этой отгрузки")
    return identities


def _command_digest(organization_id: int, source_key: str, actor: str, data: ReturnIntakeCommand) -> str:
    return _digest({
        "organization_id": organization_id,
        "source_key": source_key,
        "actor": actor,
        "command": data.model_dump(mode="json"),
    })


def _line_payload(row: ShipmentReturnIntakeLine) -> dict:
    return {
        "line_source": row.line_source,
        "lot": row.lot,
        "receipt_line_id": row.receipt_line_id,
        "source_movement_id": row.source_movement_id,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse,
        "sku_code": row.sku_code,
        "accepted_quantity": _quantity_text(_units(row.accepted_quantity)),
    }


async def _load_receipt(session, row: ShipmentReturnIntake, *, verify=True) -> dict:
    lines = (await session.scalars(select(ShipmentReturnIntakeLine).where(
        ShipmentReturnIntakeLine.intake_id == row.id,
    ).order_by(ShipmentReturnIntakeLine.id))).all()
    payloads = [_line_payload(line) for line in lines]
    if verify:
        if (not isinstance(row.snapshot, dict)
                or row.snapshot.get("lines") != payloads
                or row.snapshot.get("organization_id") != row.organization_id
                or row.snapshot.get("source_key") != row.source_key
                or row.snapshot.get("act_id") != row.act_id
                or row.snapshot.get("act_digest") != row.act_digest
                or row.snapshot.get("warehouse_id") != row.warehouse_id
                or row.snapshot.get("warehouse") != row.warehouse
                or row.snapshot.get("accepted_on") != row.accepted_on.isoformat()
                or row.snapshot.get("actor") != row.actor
                or row.snapshot.get("warehouse_id") != row.warehouse_id
                or row.snapshot.get("warehouse") != row.warehouse
                or row.snapshot.get("baseline_record_id") != row.baseline_record_id
                or row.snapshot.get("baseline_record_digest") != row.baseline_record_digest
                or row.snapshot.get("custody_reference") != row.custody_reference
                or row.snapshot.get("evidence_refs") != row.evidence_refs
                or row.snapshot.get("status") != row.status
                or any(line.warehouse_id != row.warehouse_id or line.warehouse != row.warehouse for line in lines)
                or row.record_digest != _digest({"snapshot": row.snapshot, "request_digest": row.request_digest})):
            raise HTTPException(409, "Сохранённая приёмка возврата повреждена")
    return {
        "receipt_id": row.id,
        "request_key": row.request_key,
        "request_digest": row.request_digest,
        "source_key": row.source_key,
        "act_id": row.act_id,
        "act_digest": row.act_digest,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse,
        "accepted_on": row.accepted_on.isoformat(),
        "status": row.status,
        "custody_reference": row.custody_reference,
        "baseline": {
            "record_id": row.baseline_record_id,
            "record_digest": row.baseline_record_digest,
            "cutoff_date": row.baseline_cutoff_date.isoformat(),
        },
        "actor": row.actor,
        "evidence_refs": row.evidence_refs,
        "lines": payloads,
        "record_digest": row.record_digest,
        "recorded_at": row.created_at.isoformat() if row.created_at else None,
        "quantity_semantics": (
            "Quantities record physical custody received into control. They are not admitted stock, "
            "sellable availability, an accounting posting, or a refund."
        ),
    }


async def _baseline_row(session, organization_id: int, source_key: str, record_id: int,
                        record_digest: str, *, act_digest: str):
    from modules.accounting import shipment_commands
    from modules.accounting.models import ShipmentAccountingReceipt

    row = await session.get(ShipmentReturnReconciliation, record_id, populate_existing=True)
    source = _source_name(organization_id, source_key)
    if (row is None or row.organization_id != organization_id or row.source != source
            or row.record_digest != record_digest or row.act_digest != act_digest
            or not isinstance(row.snapshot, dict)
            or row.snapshot.get("act_digest") != act_digest
            or row.snapshot.get("source_key") != source_key
            or row.snapshot.get("cutoff_date") != row.cutoff_date.isoformat()
            or row.snapshot.get("ledger_anchor") != {
                "shipment_receipt_id": row.shipment_receipt_id,
                "entry_id": row.anchor_entry_id,
                "basis_digest": row.ledger_basis_digest,
            }
            or row.record_digest != _digest({
                "snapshot": row.snapshot,
                "request_digest": row.request_digest,
                "previous_record_id": row.previous_record_id,
                "previous_record_digest": row.previous_record_digest,
            })):
        raise HTTPException(409, "Закреплённая историческая сверка не подтверждена")
    saved = await session.scalar(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == organization_id,
        ShipmentAccountingReceipt.source == source,
    ).with_for_update())
    if saved is None:
        raise HTTPException(409, "Ledger anchor утверждённой сверки не найден")
    await shipment_commands.verify_saved(session, saved)
    if (saved.id != row.shipment_receipt_id or saved.anchor_entry_id != row.anchor_entry_id
            or saved.basis_digest != row.ledger_basis_digest or saved.act_digest != act_digest):
        raise HTTPException(409, "Закреплённая сверка относится к другому ledger anchor")
    return row


def _baseline_map(row, expected, shipped_units) -> dict:
    coverage = row.snapshot.get("coverage") if isinstance(row.snapshot, dict) else None
    if not isinstance(coverage, list):
        raise HTTPException(409, "Базовая сверка не содержит полного покрытия партий")
    values = {}
    for lot in coverage:
        identity = (lot.get("line_source"), lot.get("lot"), lot.get("receipt_line_id")) if isinstance(lot, dict) else None
        if (identity is None or identity not in expected or identity in values
                or lot.get("quantity_status") != "confirmed"):
            raise HTTPException(409, "Базовая сверка не совпадает с точными партиями акта")
        try:
            shipped = _units_allow_zero(lot["shipped_quantity"])
            confirmed = _units_allow_zero(lot["confirmed_return_quantity"])
            remaining = _units_allow_zero(lot["documentary_remaining_quantity"])
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise HTTPException(409, "Количество в базовой сверке повреждено") from exc
        if (shipped != shipped_units[identity] or confirmed < 0 or confirmed > shipped
                or remaining != shipped - confirmed):
            raise HTTPException(409, "Базовая сверка не совпадает с количеством исходного акта")
        values[identity] = confirmed
    if set(values) != set(expected):
        raise HTTPException(409, "Базовая сверка должна явно покрывать каждую исходную партию")
    return values


async def _latest_intake(session, organization_id: int, source_key: str):
    return await session.scalar(select(ShipmentReturnIntake).where(
        ShipmentReturnIntake.organization_id == organization_id,
        ShipmentReturnIntake.source_key == source_key,
    ).order_by(ShipmentReturnIntake.id.desc()).limit(1).with_for_update())


async def _prior_quantities(session, organization_id: int, source_key: str) -> dict:
    rows = (await session.execute(select(
        ShipmentReturnIntakeLine.line_source,
        ShipmentReturnIntakeLine.lot,
        ShipmentReturnIntakeLine.receipt_line_id,
        ShipmentReturnIntakeLine.accepted_quantity,
    ).join(ShipmentReturnIntake, ShipmentReturnIntake.id == ShipmentReturnIntakeLine.intake_id).where(
        ShipmentReturnIntake.organization_id == organization_id,
        ShipmentReturnIntake.source_key == source_key,
    ))).all()
    totals = {}
    for source, lot, receipt_line_id, quantity in rows:
        identity = (source, lot, receipt_line_id)
        totals[identity] = totals.get(identity, 0) + _units(quantity)
    return totals


@router.post("/organizations/{org_id}/shipments/{key}/return-intakes", status_code=201)
async def receive_client_return(
    org_id: int, key: UUID, data: ReturnIntakeCommand, response: Response,
    session=Depends(transaction, scope="function"), core=Depends(get_core),
    user=Depends(require_permission("wms.count")),
    task_id: int | None = Query(default=None, gt=0),
):
    """Record a same-day physical return into pending WMS control custody."""
    response.headers["Cache-Control"] = "private, no-store"
    scope = await _access_scope(session, core, user, org_id, "receive")
    await _require_schema(session)
    actor = _actor(scope)
    source_key = str(key)
    request_digest = _command_digest(org_id, source_key, actor, data)
    from modules.wms.return_tasks import finish_task, read_task_lock

    task = await read_task_lock(session, org_id, source_key, task_id) if task_id else None
    if task is not None:
        await _lock_names(session, scope, [task.warehouse], "receive")
        if task.status != "open" and (
            task.status != "done" or task.note.partition("/")[2] != str(data.request_key)
        ):
            raise HTTPException(409, "По задаче уже сохранён другой результат приёмки")

    # Request keys are organization-wide. Check the stored command before current
    # date/CAS so exact retries replay without creating another custody receipt.
    existing = await session.scalar(select(ShipmentReturnIntake).where(
        ShipmentReturnIntake.organization_id == org_id,
        ShipmentReturnIntake.request_key == str(data.request_key),
    ).with_for_update())
    if existing is not None:
        if task is not None and (task.status != "done" or task.warehouse != existing.warehouse):
            raise HTTPException(409, "Квитанция относится к другой задаче приёмки")
        if existing.source_key != source_key:
            raise HTTPException(409, "Идентификатор команды уже использован для другой отгрузки")
        lines = (await session.scalars(select(ShipmentReturnIntakeLine).where(
            ShipmentReturnIntakeLine.intake_id == existing.id,
        ))).all()
        if task is None:
            await _lock_names(session, scope, [line.warehouse for line in lines], "receive")
        if existing.actor != actor or existing.request_digest != request_digest:
            raise HTTPException(409, "Идентификатор команды уже использован с другим содержимым")
        current_receipt, _ = await _shipment_context(session, org_id, key, core)
        if current_receipt["act_id"] != existing.act_id or current_receipt["digest"] != existing.act_digest:
            raise HTTPException(409, "Приёмка относится к другой исходной отгрузке")
        record = await _load_receipt(session, existing)
        return {"status": "received", "receipt": record, "replayed": True,
                "stock_effect": False, "accounting_effect": False, "refund_effect": False}

    # Share the same org lock used by accounting attestations. The scope resolver
    # acquired it before identity and warehouse locks, so baseline freeze and a
    # first native receipt are serialized in either arrival order.
    from modules.accounting import service as accounting_service

    # source_member inside _access_scope already holds this row lock; this explicit
    # call documents the serialization dependency and is idempotent under PG.
    await accounting_service.lock_organization(session, org_id)
    receipt, basis = await _shipment_context(session, org_id, key, core)
    if data.act_digest != receipt["digest"]:
        raise HTTPException(409, "Digest физического акта не совпадает")
    expected, facts = _basis_lots(basis)
    selected = {(row.line_source, row.lot, row.receipt_line_id): row for row in data.lots}
    if set(selected) - set(expected):
        raise HTTPException(409, "Указана партия, которой нет в точном исходном акте")
    if any(expected[identity]["warehouse_id"] != data.warehouse_id for identity in selected):
        raise HTTPException(409, "Выбранный склад должен совпадать с исходным складом каждой партии")
    if task is not None and any(expected[identity]["warehouse"] != task.warehouse for identity in selected):
        raise HTTPException(409, "Партии должны относиться к складу этой задачи")
    if not selected:
        raise HTTPException(422, "Добавьте фактически принятые партии возврата")
    if task is None:
        await _lock_names(session, scope, [expected[identity]["warehouse"] for identity in selected], "receive")

    today = datetime.now(_MINSK).date()
    latest = await _latest_intake(session, org_id, source_key)
    latest_id = latest.id if latest is not None else None
    if data.expected_previous_intake_id != latest_id:
        raise HTTPException(409, "История приёмки возврата изменилась; перечитайте её и повторите")

    if latest is None:
        latest_attestation = await session.scalar(select(ShipmentReturnReconciliation).where(
            ShipmentReturnReconciliation.organization_id == org_id,
            ShipmentReturnReconciliation.source == _source_name(org_id, source_key),
        ).order_by(ShipmentReturnReconciliation.id.desc()).limit(1))
        if (latest_attestation is None or latest_attestation.id != data.baseline_record_id
                or latest_attestation.record_digest != data.baseline_record_digest
                or latest_attestation.cutoff_date != today):
            raise HTTPException(409, "Для первой физической приёмки нужна полная текущая сверка срезом на сегодня")
        baseline_record_id = data.baseline_record_id
        baseline_record_digest = data.baseline_record_digest
        baseline_row = await _baseline_row(
            session, org_id, source_key, baseline_record_id, baseline_record_digest,
            act_digest=receipt["digest"],
        )
    else:
        if (data.baseline_record_id != latest.baseline_record_id
                or data.baseline_record_digest != latest.baseline_record_digest):
            raise HTTPException(409, "Базовая сверка возвратов заморожена при первой физической приёмке")
        baseline_record_id = latest.baseline_record_id
        baseline_record_digest = latest.baseline_record_digest
        baseline_row = await _baseline_row(
            session, org_id, source_key, baseline_record_id, baseline_record_digest,
            act_digest=receipt["digest"],
        )
        first_intake = await _first_intake(session, org_id, source_key)
        _validate_cutover(first_intake, latest, baseline_row)

    baseline = _baseline_map(baseline_row, expected, facts["shipped"])
    prior = await _prior_quantities(session, org_id, source_key)
    accepted = {}
    for identity, command_line in selected.items():
        accepted_units = _units(command_line.accepted_quantity)
        if facts["unit"][identity] in {"шт", "штука"} and accepted_units % 1_000_000:
            raise HTTPException(422, "Количество возврата в штуках должно быть целым")
        already = baseline[identity] + prior.get(identity, 0)
        if already + accepted_units > facts["shipped"][identity]:
            raise HTTPException(409, "Базовый и фактически принятый возврат превышает отгруженное количество партии")
        accepted[identity] = accepted_units

    accepted_on = today
    line_payloads = []
    for identity in sorted(selected):
        fact = expected[identity]
        line_payloads.append({
            "line_source": identity[0],
            "lot": identity[1],
            "receipt_line_id": identity[2],
            "source_movement_id": fact["source_movement_id"],
            "warehouse_id": fact["warehouse_id"],
            "warehouse": fact["warehouse"],
            "sku_code": fact["sku_code"],
            "accepted_quantity": _quantity_text(accepted[identity]),
        })
    snapshot = {
        "organization_id": org_id,
        "source_key": source_key,
        "act_id": receipt["act_id"],
        "act_digest": receipt["digest"],
        "warehouse_id": data.warehouse_id,
        "warehouse": expected[next(iter(selected))]["warehouse"],
        "accepted_on": accepted_on.isoformat(),
        "status": "pending_control",
        "custody_reference": data.custody_reference,
        "baseline_record_id": baseline_record_id,
        "baseline_record_digest": baseline_record_digest,
        "actor": actor,
        "evidence_refs": data.evidence_refs,
        "lines": line_payloads,
    }
    record_digest = _digest({"snapshot": snapshot, "request_digest": request_digest})
    intake = ShipmentReturnIntake(
        organization_id=org_id,
        act_id=receipt["act_id"],
        warehouse_id=data.warehouse_id,
        warehouse=expected[next(iter(selected))]["warehouse"],
        source_key=source_key,
        request_key=str(data.request_key),
        request_digest=request_digest,
        accepted_on=accepted_on,
        act_digest=receipt["digest"],
        baseline_record_id=baseline_record_id,
        baseline_record_digest=baseline_record_digest,
        baseline_cutoff_date=baseline_row.cutoff_date,
        actor=actor,
        custody_reference=data.custody_reference,
        status="pending_control",
        evidence_refs=data.evidence_refs,
        snapshot=snapshot,
        record_digest=record_digest,
    )
    session.add(intake)
    await session.flush()
    for item in line_payloads:
        session.add(ShipmentReturnIntakeLine(
            intake_id=intake.id,
            line_source=item["line_source"],
            lot=item["lot"],
            receipt_line_id=item["receipt_line_id"],
            source_movement_id=item["source_movement_id"],
            warehouse_id=item["warehouse_id"],
            warehouse=item["warehouse"],
            sku_code=item["sku_code"],
            accepted_quantity=Decimal(item["accepted_quantity"]),
        ))
    if task is not None:
        finish_task(task, str(data.request_key))
    await session.flush()
    return {"status": "received", "receipt": await _load_receipt(session, intake), "replayed": False,
            "stock_effect": False, "accounting_effect": False, "refund_effect": False}


@router.get("/organizations/{org_id}/shipments/{key}/return-intakes/{request_key}")
async def read_client_return_intake(
    org_id: int, key: UUID, request_key: UUID, response: Response,
    session=Depends(transaction, scope="function"), core=Depends(get_core),
    user=Depends(require_permission("wms.read")),
):
    """Read one custody receipt only for users with current warehouse read access."""
    response.headers["Cache-Control"] = "private, no-store"
    scope = await _access_scope(session, core, user, org_id, "read")
    await _require_schema(session)
    row = await session.scalar(select(ShipmentReturnIntake).where(
        ShipmentReturnIntake.organization_id == org_id,
        ShipmentReturnIntake.source_key == str(key),
        ShipmentReturnIntake.request_key == str(request_key),
    ))
    if row is None:
        raise HTTPException(404, "Приёмка возврата не найдена")
    lines = (await session.scalars(select(ShipmentReturnIntakeLine).where(
        ShipmentReturnIntakeLine.intake_id == row.id,
    ))).all()
    await _lock_names(session, scope, [line.warehouse for line in lines], "read")
    current_receipt, _ = await _shipment_context(session, org_id, key, core)
    if current_receipt["act_id"] != row.act_id or current_receipt["digest"] != row.act_digest:
        raise HTTPException(409, "Приёмка относится к другой исходной отгрузке")
    record = await _load_receipt(session, row)
    baseline = await _baseline_row(
        session, org_id, str(key), row.baseline_record_id, row.baseline_record_digest,
        act_digest=row.act_digest,
    )
    first_intake = await _first_intake(session, org_id, str(key))
    if baseline.cutoff_date != row.baseline_cutoff_date:
        raise HTTPException(409, "Закреплённый базовый срез не совпадает с первой приёмкой")
    _validate_cutover(first_intake, row, baseline)
    return {"status": "found", "receipt": record, "posting_enabled": False,
            "stock_effect": False, "accounting_effect": False, "refund_effect": False}


@router.get("/organizations/{org_id}/shipments/{key}/return-intake-basis")
async def read_client_return_intake_basis(
    org_id: int, key: UUID, response: Response,
    session=Depends(transaction, scope="function"), core=Depends(get_core),
    user=Depends(require_permission("wms.read")),
):
    """Show the WMS-only per-act intake balance for warehouses currently readable by this clerk."""
    response.headers["Cache-Control"] = "private, no-store"
    scope = await _access_scope(session, core, user, org_id, "read")
    await _require_schema(session)
    receipt, basis = await _shipment_context(session, org_id, key, core)
    expected, facts = _basis_lots(basis)
    warehouse_names = [row["warehouse"] for row in expected.values()]
    narrowed = await _lock_names(session, scope, warehouse_names, "read", require_all=False)
    readable_names = set(narrowed.warehouse_names or ())
    visible_identities = _readable_identities(expected, readable_names)
    try:
        receive_scope = await _access_scope(session, core, user, org_id, "receive")
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        receivable_names = set()
    else:
        receivable = await _lock_names(
            session, receive_scope, warehouse_names, "receive", require_all=False,
        )
        receivable_names = set(receivable.warehouse_names or ())

    source_key = str(key)
    latest_intake = await _latest_intake(session, org_id, source_key)
    latest_attestation = await session.scalar(select(ShipmentReturnReconciliation).where(
        ShipmentReturnReconciliation.organization_id == org_id,
        ShipmentReturnReconciliation.source == _source_name(org_id, source_key),
    ).order_by(ShipmentReturnReconciliation.id.desc()).limit(1))
    today = datetime.now(_MINSK).date()
    baseline_row = None
    baseline_status = "unknown"
    baseline_ref = {"record_id": None, "record_digest": None, "cutoff_date": None}
    if latest_intake is not None:
        baseline_record_id = latest_intake.baseline_record_id
        baseline_record_digest = latest_intake.baseline_record_digest
        first_intake = await _first_intake(session, org_id, source_key)
        baseline_row = await _baseline_row(
            session, org_id, source_key, baseline_record_id, baseline_record_digest,
            act_digest=receipt["digest"],
        )
        _validate_cutover(first_intake, latest_intake, baseline_row)
        baseline_status = "pinned"
        baseline_ref = {
            "record_id": baseline_row.id,
            "record_digest": baseline_row.record_digest,
            "cutoff_date": baseline_row.cutoff_date.isoformat(),
        }
    elif latest_attestation is not None:
        baseline_ref = {
            "record_id": latest_attestation.id,
            "record_digest": latest_attestation.record_digest,
            "cutoff_date": latest_attestation.cutoff_date.isoformat(),
        }
        if latest_attestation.cutoff_date == today:
            baseline_row = await _baseline_row(
                session, org_id, source_key, latest_attestation.id,
                latest_attestation.record_digest, act_digest=receipt["digest"],
            )
            baseline_status = "confirmed_today"
        else:
            baseline_status = "needs_today_reconciliation"

    baseline_quantities = None
    if baseline_row is not None:
        baseline_quantities = _baseline_map(baseline_row, expected, facts["shipped"])
    prior = await _prior_quantities(session, org_id, source_key) if latest_intake is not None else {}
    lots = []
    has_remaining = False
    for identity in visible_identities:
        fact = expected[identity]
        lot_row = {
            "line_source": identity[0],
            "lot": identity[1],
            "receipt_line_id": identity[2],
            "source_movement_id": fact["source_movement_id"],
            "warehouse_id": fact["warehouse_id"],
            "warehouse": fact["warehouse"],
            "sku_code": fact["sku_code"],
            "shipped_quantity": _quantity_text(facts["shipped"][identity]),
            "can_receive": fact["warehouse"] in receivable_names,
        }
        if baseline_quantities is None:
            lot_row.update({
                "documentary_legacy_return_quantity": None,
                "previous_native_received_quantity": None,
                "current_eligible_quantity": None,
                "maximum_receivable_quantity": None,
                "subprecision_remainder_quantity": None,
                "quantity_status": "unknown",
            })
        else:
            legacy = baseline_quantities[identity]
            received = prior.get(identity, 0)
            remaining = facts["shipped"][identity] - legacy - received
            if remaining < 0:
                raise HTTPException(409, "Зафиксированный возврат превышает количество исходной партии")
            can_receive = fact["warehouse"] in receivable_names
            maximum_receivable = remaining - (remaining % 10_000) if can_receive else 0
            lot_row.update({
                "documentary_legacy_return_quantity": _quantity_text(legacy),
                "previous_native_received_quantity": _quantity_text(received),
                "current_eligible_quantity": _quantity_text(remaining),
                "maximum_receivable_quantity": _quantity_text(maximum_receivable),
                "subprecision_remainder_quantity": (
                    _quantity_text(remaining - maximum_receivable) if can_receive else None
                ),
                "quantity_status": "confirmed" if can_receive else "not_receivable",
            })
            lot_row["eligible_to_receive"] = can_receive and maximum_receivable > 0
            has_remaining = has_remaining or lot_row["eligible_to_receive"]
        lots.append(lot_row)

    post_eligible = baseline_quantities is not None and has_remaining and bool(lots)
    baseline_eligible = baseline_status in {"pinned", "confirmed_today"}
    return {
        "status": (
            "no_accessible_lots" if not lots else
            "eligible" if post_eligible else
            "unknown" if baseline_quantities is None else
            "subprecision_or_exhausted_or_not_receivable"
        ),
        "organization_id": org_id,
        "source_key": source_key,
        "act_id": receipt["act_id"],
        "act_digest": receipt["digest"],
        "baseline": {**baseline_ref, "status": baseline_status},
        "latest_intake_id": latest_intake.id if latest_intake is not None else None,
        "authorized_warehouses": sorted(readable_names),
        "lots": lots,
        "post_eligible": post_eligible and baseline_eligible,
        "posting_enabled": False,
        "stock_effect": False,
        "accounting_effect": False,
        "refund_effect": False,
        "quantity_semantics": (
            "This is documentary remaining return quantity for the exact shipment lots as of the "
            "pinned baseline plus accepted WMS return receipts. It is not global live stock or sellable availability."
        ),
    }


async def _first_intake(session, organization_id: int, source_key: str):
    return await session.scalar(select(ShipmentReturnIntake).where(
        ShipmentReturnIntake.organization_id == organization_id,
        ShipmentReturnIntake.source_key == source_key,
    ).order_by(ShipmentReturnIntake.id).limit(1))


def _validate_cutover(first_intake, latest_intake, baseline_row) -> date:
    """Pin the baseline cutoff to the first receipt, not a later repeat receipt."""
    cutoff = getattr(first_intake, "accepted_on", None)
    if (first_intake is None or cutoff is None
            or getattr(first_intake, "baseline_cutoff_date", None) != cutoff
            or getattr(latest_intake, "baseline_cutoff_date", None) != cutoff
            or getattr(baseline_row, "cutoff_date", None) != cutoff):
        raise HTTPException(409, "Дата закреплённого базового среза изменилась")
    return cutoff
