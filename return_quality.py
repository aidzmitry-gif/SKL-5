"""Immutable quality dispositions for physically received client returns.

Quality outcomes are documentary evidence for a later disposition workflow. A
"ready for available stock" quantity is not itself admitted or sellable stock.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BeforeValidator, Field, field_validator, model_validator
from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    event,
    func,
    select,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base
from core.runtime.deps import get_core
from core.services.auth import require_permission
from modules.accounting.schemas import Input
from modules.wms.return_intake import (
    ShipmentReturnIntake,
    ShipmentReturnIntakeLine,
    _access_scope,
    _actor,
    _digest,
    _load_receipt,
    _lock_names,
    _quantity_text,
    _shipment_context,
    _units,
    _units_allow_zero,
    transaction,
)
from modules.wms.return_intake import (
    _require_schema as _require_intake_schema,
)

_QTY_RE = re.compile(r"^[0-9]{1,12}(?:\.[0-9]{1,2})?$")


def _nonnegative_quantity(value):
    if not isinstance(value, str) or not _QTY_RE.fullmatch(value):
        raise ValueError("Use a non-negative decimal with at most two decimal places")
    try:
        quantity = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Invalid quality quantity") from exc
    if not quantity.is_finite() or quantity < 0:
        raise ValueError("Quality quantities must be finite and non-negative")
    return quantity


def _positive_quantity(value):
    quantity = _nonnegative_quantity(value)
    if quantity <= 0:
        raise ValueError("Expected intake quantity must be positive")
    return quantity


NonnegativeQuantity = Annotated[
    Decimal,
    BeforeValidator(_nonnegative_quantity),
    Field(ge=0, max_digits=14, decimal_places=2),
]
PositiveQuantity = Annotated[
    Decimal,
    BeforeValidator(_positive_quantity),
    Field(gt=0, max_digits=14, decimal_places=2),
]


class ReturnQualityLineCommand(Input):
    intake_line_id: int = Field(gt=0, strict=True)
    line_source: str = Field(min_length=1, max_length=200)
    lot: str = Field(min_length=1, max_length=200)
    receipt_line_id: int = Field(gt=0, strict=True)
    source_movement_id: int = Field(gt=0, strict=True)
    expected_quantity: PositiveQuantity
    ready_for_available_stock_quantity: NonnegativeQuantity
    rework_quantity: NonnegativeQuantity
    return_to_supplier_quantity: NonnegativeQuantity
    writeoff_quantity: NonnegativeQuantity


class ReturnQualityDecisionCommand(Input):
    request_key: UUID
    warehouse_id: int = Field(gt=0, strict=True)
    expected_intake_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_state: Literal["pending"]
    decision_reason: str = Field(min_length=1, max_length=1000)
    evidence_refs: list[str] = Field(min_length=1, max_length=50)
    lines: list[ReturnQualityLineCommand] = Field(min_length=1, max_length=10_000)

    @field_validator("decision_reason", mode="before")
    @classmethod
    def normalize_reason(cls, value):
        if not isinstance(value, str):
            raise ValueError("A quality decision reason is required")
        value = value.strip()
        if not value or len(value) > 1000:
            raise ValueError("A nonblank quality decision reason of at most 1000 characters is required")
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
            reference = value.strip()
            if not reference or len(reference) > 500:
                raise ValueError("Evidence references must be nonblank and at most 500 characters")
            normalized.append(reference)
        return normalized

    @model_validator(mode="after")
    def unique_evidence_and_lines(self):
        if len(set(self.evidence_refs)) != len(self.evidence_refs):
            raise ValueError("Evidence references must be unique")
        ids = [line.intake_line_id for line in self.lines]
        if len(ids) != len(set(ids)):
            raise ValueError("An intake line may be decided only once")
        return self


class ShipmentReturnQualityDecision(Base):
    """One immutable final quality decision per native physical intake."""

    __tablename__ = "shipment_return_quality_decision"
    __table_args__ = (
        UniqueConstraint("organization_id", "request_key", name="uq_return_quality_org_request"),
        UniqueConstraint("intake_id", name="uq_return_quality_intake"),
        CheckConstraint("organization_id > 0 AND intake_id > 0 AND warehouse_id > 0",
                        name="return_quality_positive_anchors"),
        CheckConstraint("expected_state = 'pending' AND status = 'final'",
                        name="return_quality_final_state"),
        CheckConstraint("length(intake_digest) = 64 AND length(request_digest) = 64 "
                        "AND length(decision_digest) = 64",
                        name="return_quality_digest_lengths"),
        Index("ix_return_quality_org_intake", "organization_id", "intake_id"),
        {"schema": "wms"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id", ondelete="RESTRICT"))
    intake_id: Mapped[int] = mapped_column(ForeignKey("wms.shipment_return_intake.id", ondelete="RESTRICT"))
    source_key: Mapped[str] = mapped_column(String(36))
    intake_request_key: Mapped[str] = mapped_column(String(36))
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"))
    warehouse: Mapped[str] = mapped_column(String(128))
    request_key: Mapped[str] = mapped_column(String(36))
    request_digest: Mapped[str] = mapped_column(String(64))
    intake_digest: Mapped[str] = mapped_column(String(64))
    expected_state: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="final", server_default="final")
    actor: Mapped[str] = mapped_column(String(256))
    decision_reason: Mapped[str] = mapped_column(String(1000))
    evidence_refs: Mapped[list] = mapped_column(JSON)
    snapshot: Mapped[dict] = mapped_column(JSON)
    decision_digest: Mapped[str] = mapped_column(String(64))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ShipmentReturnQualityDecisionLine(Base):
    """A complete, exact split of one immutable received origin line."""

    __tablename__ = "shipment_return_quality_decision_line"
    __table_args__ = (
        UniqueConstraint("decision_id", "intake_line_id", name="uq_return_quality_decision_line"),
        ForeignKeyConstraint(
            ["intake_id", "intake_line_id"],
            ["wms.shipment_return_intake_line.intake_id", "wms.shipment_return_intake_line.id"],
            name="fk_return_quality_exact_intake_line",
            ondelete="RESTRICT",
        ),
        CheckConstraint("expected_quantity > 0 AND expected_quantity < 1000000000000 "
                        "AND ready_for_available_stock_quantity >= 0 "
                        "AND rework_quantity >= 0 AND return_to_supplier_quantity >= 0 "
                        "AND writeoff_quantity >= 0 "
                        "AND ready_for_available_stock_quantity + rework_quantity "
                        "+ return_to_supplier_quantity + writeoff_quantity = expected_quantity",
                        name="return_quality_line_complete_split"),
        Index("ix_return_quality_decision_line_header", "decision_id", "id"),
        Index("ix_return_quality_decision_line_intake", "intake_id", "intake_line_id"),
        {"schema": "wms"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    decision_id: Mapped[int] = mapped_column(
        ForeignKey("wms.shipment_return_quality_decision.id", ondelete="RESTRICT"),
    )
    intake_id: Mapped[int] = mapped_column(ForeignKey("wms.shipment_return_intake.id", ondelete="RESTRICT"))
    intake_line_id: Mapped[int] = mapped_column()
    line_source: Mapped[str] = mapped_column(String(200))
    lot: Mapped[str] = mapped_column(String(200))
    receipt_line_id: Mapped[int] = mapped_column(ForeignKey("wms.receipt_line.id", ondelete="RESTRICT"))
    source_movement_id: Mapped[int] = mapped_column(ForeignKey("wms.stock_movement.id", ondelete="RESTRICT"))
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"))
    warehouse: Mapped[str] = mapped_column(String(128))
    sku_code: Mapped[str] = mapped_column(String(64))
    unit: Mapped[str] = mapped_column(String(16))
    expected_quantity: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    ready_for_available_stock_quantity: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    rework_quantity: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    return_to_supplier_quantity: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    writeoff_quantity: Mapped[Decimal] = mapped_column(Numeric(14, 2))


def _immutable(*args):
    raise ValueError("Return quality decisions are immutable")


for _model in (ShipmentReturnQualityDecision, ShipmentReturnQualityDecisionLine):
    event.listen(_model, "before_update", _immutable)
    event.listen(_model, "before_delete", _immutable)


router = APIRouter(tags=["Контроль возвратов WMS"])
QUALITY_PATH = "/organizations/{org_id}/shipments/{key}/return-intakes/{intake_key}/quality"


async def _require_quality_schema(session):
    if session.get_bind().dialect.name != "postgresql":
        raise HTTPException(503, "Контроль возвратов доступен после миграции WMS 0233")
    ready = await session.scalar(text(
        "SELECT to_regclass('wms.shipment_return_quality_decision') IS NOT NULL "
        "AND to_regclass('wms.shipment_return_quality_decision_line') IS NOT NULL "
        "AND to_regclass('wms.uq_return_intake_line_intake_id_id') IS NOT NULL"
    ))
    if ready is not True:
        raise HTTPException(503, "Сначала примените миграцию WMS возвратов 0233")


def _command_digest(org_id: int, source_key: str, intake_key: str, actor: str,
                    data: ReturnQualityDecisionCommand) -> str:
    return _digest({
        "organization_id": org_id,
        "source_key": source_key,
        "intake_request_key": intake_key,
        "actor": actor,
        "command": data.model_dump(mode="json"),
    })


def _line_payload(row: ShipmentReturnQualityDecisionLine) -> dict:
    return {
        "intake_line_id": row.intake_line_id,
        "line_source": row.line_source,
        "lot": row.lot,
        "receipt_line_id": row.receipt_line_id,
        "source_movement_id": row.source_movement_id,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse,
        "sku_code": row.sku_code,
        "unit": row.unit,
        "expected_quantity": _quantity_text(_units(row.expected_quantity)),
        "ready_for_available_stock_quantity": _quantity_text(_units_allow_zero(row.ready_for_available_stock_quantity)),
        "rework_quantity": _quantity_text(_units_allow_zero(row.rework_quantity)),
        "return_to_supplier_quantity": _quantity_text(_units_allow_zero(row.return_to_supplier_quantity)),
        "writeoff_quantity": _quantity_text(_units_allow_zero(row.writeoff_quantity)),
    }


async def _quality_record(session, row: ShipmentReturnQualityDecision, intake_lines, unit_by_intake_line_id) -> dict:
    lines = (await session.scalars(select(ShipmentReturnQualityDecisionLine).where(
        ShipmentReturnQualityDecisionLine.decision_id == row.id,
    ).order_by(ShipmentReturnQualityDecisionLine.id))).all()
    payloads = [_line_payload(line) for line in lines]
    expected_by_id = {line.id: line for line in intake_lines}
    if (not isinstance(row.snapshot, dict)
            or row.snapshot.get("lines") != payloads
            or row.snapshot.get("organization_id") != row.organization_id
            or row.snapshot.get("intake_id") != row.intake_id
            or row.snapshot.get("request_key") != row.request_key
            or row.snapshot.get("source_key") != row.source_key
            or row.snapshot.get("intake_request_key") != row.intake_request_key
            or row.snapshot.get("warehouse_id") != row.warehouse_id
            or row.snapshot.get("warehouse") != row.warehouse
            or row.snapshot.get("intake_digest") != row.intake_digest
            or row.snapshot.get("expected_state") != row.expected_state
            or row.snapshot.get("status") != row.status
            or row.snapshot.get("actor") != row.actor
            or row.snapshot.get("decision_reason") != row.decision_reason
            or row.snapshot.get("evidence_refs") != row.evidence_refs
            or set(expected_by_id) != {line.intake_line_id for line in lines}
            or any(
                expected_by_id.get(line.intake_line_id) is None
                or expected_by_id[line.intake_line_id].intake_id != row.intake_id
                or expected_by_id[line.intake_line_id].accepted_quantity != line.expected_quantity
                or expected_by_id[line.intake_line_id].line_source != line.line_source
                or expected_by_id[line.intake_line_id].lot != line.lot
                or expected_by_id[line.intake_line_id].receipt_line_id != line.receipt_line_id
                or expected_by_id[line.intake_line_id].source_movement_id != line.source_movement_id
                or expected_by_id[line.intake_line_id].warehouse_id != line.warehouse_id
                or expected_by_id[line.intake_line_id].warehouse != line.warehouse
                or expected_by_id[line.intake_line_id].sku_code != line.sku_code
                or unit_by_intake_line_id.get(line.intake_line_id) != line.unit
                for line in lines
            )
            or row.decision_digest != _digest({"snapshot": row.snapshot, "request_digest": row.request_digest})):
        raise HTTPException(409, "Сохранённое решение контроля возврата повреждено")
    return {
        "decision_id": row.id,
        "request_key": row.request_key,
        "request_digest": row.request_digest,
        "source_key": row.source_key,
        "intake_request_key": row.intake_request_key,
        "intake_id": row.intake_id,
        "intake_digest": row.intake_digest,
        "expected_state": row.expected_state,
        "status": row.status,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse,
        "actor": row.actor,
        "decision_reason": row.decision_reason,
        "evidence_refs": row.evidence_refs,
        "lines": payloads,
        "decision_digest": row.decision_digest,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
        "posting_enabled": False,
        "stock_effect": False,
        "accounting_effect": False,
        "refund_effect": False,
        "outcome_semantics": (
            "The split records quality disposition evidence only. Ready-for-available-stock, "
            "rework, supplier return, and writeoff quantities do not execute stock or financial posting."
        ),
    }


async def _load_intake_context(session, core, user, organization_id: int, source_key: str,
                               intake_key: str, action: str, *, lock_intake: bool, scope=None):
    if scope is None:
        scope = await _access_scope(session, core, user, organization_id, action)
    intake_query = select(ShipmentReturnIntake).where(
        ShipmentReturnIntake.organization_id == organization_id,
        ShipmentReturnIntake.source_key == source_key,
        ShipmentReturnIntake.request_key == intake_key,
    )
    if lock_intake:
        intake_query = intake_query.with_for_update()
    intake = await session.scalar(intake_query.execution_options(populate_existing=True))
    if intake is None:
        raise HTTPException(404, "Физическая приёмка возврата не найдена")
    narrowed = await _lock_names(session, scope, [intake.warehouse], action)
    if (narrowed.warehouse_ids != (intake.warehouse_id,)
            or narrowed.warehouse_names != (intake.warehouse,)):
        raise HTTPException(409, "Склад приёмки возврата изменился")
    receipt, basis = await _shipment_context(session, organization_id, UUID(source_key), core)
    if receipt.get("act_id") != intake.act_id or receipt.get("digest") != intake.act_digest:
        raise HTTPException(409, "Приёмка относится к другой исходной отгрузке")
    intake_record = await _load_receipt(session, intake)
    lines = (await session.scalars(select(ShipmentReturnIntakeLine).where(
        ShipmentReturnIntakeLine.intake_id == intake.id,
    ).order_by(ShipmentReturnIntakeLine.id))).all()
    if not lines or any(line.warehouse_id != intake.warehouse_id or line.warehouse != intake.warehouse for line in lines):
        raise HTTPException(409, "Строки физической приёмки не совпадают с выбранным складом")
    unit_by_identity = {}
    for basis_line in basis.get("lines", []):
        unit = str(basis_line.get("unit", "")).strip().lower().rstrip(".")
        for lot in basis_line.get("lots", []):
            identity = (lot.get("line_source"), lot.get("lot"), lot.get("receipt_line_id"))
            if identity in unit_by_identity:
                raise HTTPException(409, "Единицы исходных партий неоднозначны")
            unit_by_identity[identity] = unit
    unit_by_intake_line_id = {}
    for line in lines:
        unit = unit_by_identity.get((line.line_source, line.lot, line.receipt_line_id))
        if not isinstance(unit, str) or not unit:
            raise HTTPException(409, "Строка приёмки отсутствует в точной базе исходного акта")
        unit_by_intake_line_id[line.id] = unit
    return intake, intake_record, lines, unit_by_intake_line_id


def _pending_line(row: ShipmentReturnIntakeLine, unit: str) -> dict:
    return {
        "intake_line_id": row.id,
        "line_source": row.line_source,
        "lot": row.lot,
        "receipt_line_id": row.receipt_line_id,
        "source_movement_id": row.source_movement_id,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse,
        "sku_code": row.sku_code,
        "unit": unit,
        "expected_quantity": _quantity_text(_units(row.accepted_quantity)),
        "ready_for_available_stock_quantity": None,
        "rework_quantity": None,
        "return_to_supplier_quantity": None,
        "writeoff_quantity": None,
        "quantity_status": "pending",
    }


def _split_units(command_line: ReturnQualityLineCommand, unit: str) -> tuple[int, int, int, int]:
    pieces = (
        _units_allow_zero(command_line.ready_for_available_stock_quantity),
        _units_allow_zero(command_line.rework_quantity),
        _units_allow_zero(command_line.return_to_supplier_quantity),
        _units_allow_zero(command_line.writeoff_quantity),
    )
    if unit in {"шт", "штука"} and any(quantity % 1_000_000 for quantity in pieces):
        raise HTTPException(422, "Решение контроля для штучной партии должно содержать целые количества")
    return pieces


def _response(status: str, intake_record: dict, lines: list[dict], decision: dict | None):
    return {
        "status": status,
        "intake": intake_record,
        "quality_decision": decision,
        "lines": lines,
        "posting_enabled": False,
        "stock_effect": False,
        "accounting_effect": False,
        "refund_effect": False,
    }


@router.get(QUALITY_PATH)
async def read_return_quality(
    org_id: int, key: UUID, intake_key: UUID, response: Response,
    session=Depends(transaction, scope="function"), core=Depends(get_core),
    user=Depends(require_permission("wms.read")),
):
    """Inspect pending or final quality disposition under current WMS read scope."""
    response.headers["Cache-Control"] = "private, no-store"
    await _require_intake_schema(session)
    await _require_quality_schema(session)
    intake, intake_record, intake_lines, units = await _load_intake_context(
        session, core, user, org_id, str(key), str(intake_key), "read", lock_intake=False,
    )
    decision = await session.scalar(select(ShipmentReturnQualityDecision).where(
        ShipmentReturnQualityDecision.organization_id == org_id,
        ShipmentReturnQualityDecision.intake_id == intake.id,
    ))
    if decision is None:
        return _response("pending", intake_record, [
            _pending_line(line, units[line.id]) for line in intake_lines
        ], None)
    if (decision.intake_id != intake.id or decision.intake_digest != intake.record_digest
            or decision.warehouse_id != intake.warehouse_id or decision.warehouse != intake.warehouse):
        raise HTTPException(409, "Окончательное решение относится к другой версии приёмки")
    record = await _quality_record(session, decision, intake_lines, units)
    return _response("final", intake_record, record["lines"], record)


@router.post(QUALITY_PATH, status_code=201)
async def decide_return_quality(
    org_id: int, key: UUID, intake_key: UUID, data: ReturnQualityDecisionCommand,
    response: Response, session=Depends(transaction, scope="function"), core=Depends(get_core),
    user=Depends(require_permission("wms.count")),
):
    """Finalize a complete line-by-line quality split; no stock or financial posting occurs."""
    response.headers["Cache-Control"] = "private, no-store"
    await _require_intake_schema(session)
    await _require_quality_schema(session)
    source_key = str(key)
    intake_request_key = str(intake_key)
    scope = await _access_scope(session, core, user, org_id, "receive")
    actor = _actor(scope)
    request_digest = _command_digest(org_id, source_key, intake_request_key, actor, data)

    # Request replay is checked before expected state so a lost response can be
    # recovered after the intake has already moved from pending to final.
    existing = await session.scalar(select(ShipmentReturnQualityDecision).where(
        ShipmentReturnQualityDecision.organization_id == org_id,
        ShipmentReturnQualityDecision.request_key == str(data.request_key),
    ).with_for_update())
    if existing is not None:
        if (existing.source_key != source_key or existing.intake_request_key != intake_request_key):
            raise HTTPException(409, "Идентификатор решения уже использован для другой приёмки")
        if existing.actor != actor or existing.request_digest != request_digest:
            raise HTTPException(409, "Идентификатор решения уже использован с другим содержимым")
        intake, intake_record, intake_lines, units = await _load_intake_context(
            session, core, user, org_id, source_key, intake_request_key, "receive",
            lock_intake=True, scope=scope,
        )
        if (intake.id != existing.intake_id or intake.record_digest != existing.intake_digest
                or data.expected_intake_digest != intake.record_digest):
            raise HTTPException(409, "Решение относится к другой версии физической приёмки")
        record = await _quality_record(session, existing, intake_lines, units)
        return _response("final", intake_record, record["lines"], {**record, "replayed": True})

    intake, intake_record, intake_lines, units = await _load_intake_context(
        session, core, user, org_id, source_key, intake_request_key, "receive",
        lock_intake=True, scope=scope,
    )
    if data.warehouse_id != intake.warehouse_id:
        raise HTTPException(409, "Решение должно быть подтверждено на явном исходном складе приёмки")
    if data.expected_intake_digest != intake.record_digest:
        raise HTTPException(409, "Digest физической приёмки изменился; перечитайте карточку контроля")
    if data.expected_state != "pending":
        raise HTTPException(409, "Ожидаемое состояние приёмки должно быть pending")
    prior_decision = await session.scalar(select(ShipmentReturnQualityDecision.id).where(
        ShipmentReturnQualityDecision.organization_id == org_id,
        ShipmentReturnQualityDecision.intake_id == intake.id,
    ).limit(1))
    if prior_decision is not None:
        raise HTTPException(409, "Решение контроля уже окончательно зафиксировано")

    expected_by_id = {line.id: line for line in intake_lines}
    supplied_by_id = {line.intake_line_id: line for line in data.lines}
    if set(supplied_by_id) != set(expected_by_id):
        raise HTTPException(409, "Нужно указать полный набор физических строк приёмки")

    line_payloads = []
    for intake_line in intake_lines:
        command_line = supplied_by_id[intake_line.id]
        exact_identity = (
            command_line.line_source == intake_line.line_source
            and command_line.lot == intake_line.lot
            and command_line.receipt_line_id == intake_line.receipt_line_id
            and command_line.source_movement_id == intake_line.source_movement_id
            and command_line.expected_quantity == intake_line.accepted_quantity
        )
        expected_units = _units(intake_line.accepted_quantity)
        quantities = _split_units(command_line, units[intake_line.id])
        split_units = sum(quantities)
        if not exact_identity or split_units != expected_units:
            raise HTTPException(409, "Происхождение и полный split должны точно совпасть с принятой строкой")
        line_payloads.append({
            "intake_line_id": intake_line.id,
            "line_source": intake_line.line_source,
            "lot": intake_line.lot,
            "receipt_line_id": intake_line.receipt_line_id,
            "source_movement_id": intake_line.source_movement_id,
            "warehouse_id": intake_line.warehouse_id,
            "warehouse": intake_line.warehouse,
            "sku_code": intake_line.sku_code,
            "unit": units[intake_line.id],
            "expected_quantity": _quantity_text(expected_units),
            "ready_for_available_stock_quantity": _quantity_text(quantities[0]),
            "rework_quantity": _quantity_text(quantities[1]),
            "return_to_supplier_quantity": _quantity_text(quantities[2]),
            "writeoff_quantity": _quantity_text(quantities[3]),
        })

    snapshot = {
        "organization_id": org_id,
        "intake_id": intake.id,
        "request_key": str(data.request_key),
        "source_key": source_key,
        "intake_request_key": intake_request_key,
        "intake_digest": intake.record_digest,
        "warehouse_id": intake.warehouse_id,
        "warehouse": intake.warehouse,
        "expected_state": "pending",
        "status": "final",
        "actor": actor,
        "decision_reason": data.decision_reason,
        "evidence_refs": data.evidence_refs,
        "lines": line_payloads,
    }
    decision_digest = _digest({"snapshot": snapshot, "request_digest": request_digest})
    decision = ShipmentReturnQualityDecision(
        organization_id=org_id,
        intake_id=intake.id,
        source_key=source_key,
        intake_request_key=intake_request_key,
        warehouse_id=intake.warehouse_id,
        warehouse=intake.warehouse,
        request_key=str(data.request_key),
        request_digest=request_digest,
        intake_digest=intake.record_digest,
        expected_state="pending",
        status="final",
        actor=actor,
        decision_reason=data.decision_reason,
        evidence_refs=data.evidence_refs,
        snapshot=snapshot,
        decision_digest=decision_digest,
    )
    session.add(decision)
    await session.flush()
    for item in line_payloads:
        session.add(ShipmentReturnQualityDecisionLine(
            decision_id=decision.id,
            intake_id=intake.id,
            intake_line_id=item["intake_line_id"],
            line_source=item["line_source"],
            lot=item["lot"],
            receipt_line_id=item["receipt_line_id"],
            source_movement_id=item["source_movement_id"],
            warehouse_id=item["warehouse_id"],
            warehouse=item["warehouse"],
            sku_code=item["sku_code"],
            unit=item["unit"],
            expected_quantity=Decimal(item["expected_quantity"]),
            ready_for_available_stock_quantity=Decimal(item["ready_for_available_stock_quantity"]),
            rework_quantity=Decimal(item["rework_quantity"]),
            return_to_supplier_quantity=Decimal(item["return_to_supplier_quantity"]),
            writeoff_quantity=Decimal(item["writeoff_quantity"]),
        ))
    await session.flush()
    record = await _quality_record(session, decision, intake_lines, units)
    return _response("final", intake_record, record["lines"], {**record, "replayed": False})
