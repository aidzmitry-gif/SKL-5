"""Admit intact, QC-approved customer returns as verified WMS origins."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import Field
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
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
from modules.wms.models import Receipt, ReceiptLine, StockMovement
from modules.wms.return_intake import (
    ShipmentReturnIntake,
    _access_scope,
    _actor,
    _digest,
    _lock_names,
    transaction,
)
from modules.wms.return_quality import (
    ShipmentReturnQualityDecision,
    ShipmentReturnQualityDecisionLine,
    _load_intake_context,
    _quality_record,
)

_MINSK = ZoneInfo("Europe/Minsk")


class ReturnStockAdmissionCommand(Input):
    request_key: UUID
    warehouse_id: int = Field(gt=0, strict=True)
    expected_quality_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_accounting_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_state: Literal["quality_final"]


class ShipmentReturnStockAdmission(Base):
    """One immutable warehouse admission command per final quality decision."""

    __tablename__ = "shipment_return_stock_admission"
    __table_args__ = (
        UniqueConstraint("organization_id", "request_key", name="uq_return_stock_admission_org_request"),
        UniqueConstraint("id", "organization_id", name="uq_return_stock_admission_id_org"),
        UniqueConstraint("quality_decision_id", name="uq_return_stock_admission_quality"),
        UniqueConstraint("receipt_id", name="uq_return_stock_admission_receipt"),
        CheckConstraint("organization_id > 0 AND quality_decision_id > 0 AND accounting_receipt_id > 0 "
                        "AND receipt_id > 0 AND warehouse_id > 0", name="return_stock_admission_anchors"),
        CheckConstraint("status = 'admitted' AND expected_state = 'quality_final'",
                        name="return_stock_admission_state"),
        CheckConstraint("length(quality_digest) = 64 AND length(accounting_digest) = 64 "
                        "AND length(request_digest) = 64 AND length(record_digest) = 64",
                        name="return_stock_admission_digests"),
        Index("ix_return_stock_admission_org_intake", "organization_id", "intake_id"),
        {"schema": "wms"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id", ondelete="RESTRICT"))
    source_key: Mapped[str] = mapped_column(String(36))
    intake_id: Mapped[int] = mapped_column(ForeignKey("wms.shipment_return_intake.id", ondelete="RESTRICT"))
    intake_request_key: Mapped[str] = mapped_column(String(36))
    quality_decision_id: Mapped[int] = mapped_column(
        ForeignKey("wms.shipment_return_quality_decision.id", ondelete="RESTRICT"),
    )
    accounting_receipt_id: Mapped[int] = mapped_column(
        ForeignKey("accounting.shipment_return_accounting_receipt.id", ondelete="RESTRICT"),
    )
    receipt_id: Mapped[int] = mapped_column(ForeignKey("wms.receipt.id", ondelete="RESTRICT"))
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"))
    warehouse: Mapped[str] = mapped_column(String(128))
    request_key: Mapped[str] = mapped_column(String(36))
    expected_state: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(16), default="admitted", server_default="admitted")
    quality_digest: Mapped[str] = mapped_column(String(64))
    accounting_digest: Mapped[str] = mapped_column(String(64))
    request_digest: Mapped[str] = mapped_column(String(64))
    record_digest: Mapped[str] = mapped_column(String(64))
    admitted_on: Mapped[date] = mapped_column(Date)
    actor: Mapped[str] = mapped_column(String(256))
    snapshot: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ShipmentReturnStockAdmissionLine(Base):
    """Immutable binding from a physical return origin to its restored ledger layer."""

    __tablename__ = "shipment_return_stock_admission_line"
    __table_args__ = (
        UniqueConstraint("quality_line_id", name="uq_return_stock_admission_line_quality"),
        UniqueConstraint("accounting_line_id", name="uq_return_stock_admission_line_accounting"),
        UniqueConstraint("receipt_line_id", name="uq_return_stock_admission_line_receipt"),
        UniqueConstraint("source_movement_id", name="uq_return_stock_admission_line_movement"),
        ForeignKeyConstraint(
            ["admission_id", "organization_id"],
            ["wms.shipment_return_stock_admission.id", "wms.shipment_return_stock_admission.organization_id"],
            name="fk_return_stock_admission_line_org",
            ondelete="RESTRICT",
        ),
        CheckConstraint("organization_id > 0 AND quality_line_id > 0 "
                        "AND (accounting_line_id IS NULL OR accounting_line_id > 0) "
                        "AND receipt_line_id > 0 AND source_movement_id > 0 AND warehouse_id > 0",
                        name="return_stock_admission_line_anchors"),
        CheckConstraint("quantity > 0 AND quantity < 1000000000000",
                        name="return_stock_admission_line_quantity"),
        Index("ix_return_stock_admission_line_header", "admission_id", "id"),
        {"schema": "wms"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    admission_id: Mapped[int] = mapped_column()
    organization_id: Mapped[int] = mapped_column()
    quality_line_id: Mapped[int] = mapped_column(
        ForeignKey("wms.shipment_return_quality_decision_line.id", ondelete="RESTRICT"),
    )
    accounting_line_id: Mapped[int | None] = mapped_column(ForeignKey("accounting.line.id", ondelete="RESTRICT"))
    receipt_line_id: Mapped[int] = mapped_column(ForeignKey("wms.receipt_line.id", ondelete="RESTRICT"))
    source_movement_id: Mapped[int] = mapped_column(ForeignKey("wms.stock_movement.id", ondelete="RESTRICT"))
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"))
    warehouse: Mapped[str] = mapped_column(String(128))
    sku_code: Mapped[str] = mapped_column(String(64))
    unit: Mapped[str] = mapped_column(String(16))
    internal_lot_id: Mapped[str] = mapped_column(String(64))
    quantity: Mapped[Decimal] = mapped_column(Numeric(14, 2))


def _immutable(*args):
    raise ValueError("Customer return stock admission is immutable")


for _model in (ShipmentReturnStockAdmission, ShipmentReturnStockAdmissionLine):
    event.listen(_model, "before_update", _immutable)
    event.listen(_model, "before_delete", _immutable)


router = APIRouter(tags=["Приёмка возвратов WMS"])
ADMISSION_PATH = "/organizations/{org_id}/shipments/{key}/return-intakes/{intake_key}/admission"


async def _require_schema(session):
    if session.get_bind().dialect.name != "postgresql":
        raise HTTPException(503, "Зачисление возврата в доступный склад выполняется после миграции 0235")
    ready = await session.scalar(text(
        "SELECT to_regclass('wms.shipment_return_stock_admission') IS NOT NULL "
        "AND to_regclass('wms.shipment_return_stock_admission_line') IS NOT NULL"
    ))
    if ready is not True:
        raise HTTPException(503, "Сначала примените миграцию зачисления возврата WMS 0235")


def _request_digest(org_id: int, source_key: str, intake_key: str, actor: str,
                    data: ReturnStockAdmissionCommand) -> str:
    return _digest({
        "organization_id": org_id,
        "source_key": source_key,
        "intake_request_key": intake_key,
        "actor": actor,
        "command": data.model_dump(mode="json"),
    })


def _line_payload(row: ShipmentReturnStockAdmissionLine) -> dict:
    return {
        "quality_line_id": row.quality_line_id,
        "accounting_line_id": row.accounting_line_id,
        "receipt_line_id": row.receipt_line_id,
        "source_movement_id": row.source_movement_id,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse,
        "sku_code": row.sku_code,
        "unit": row.unit,
        "lot": row.internal_lot_id,
        "quantity": format(Decimal(row.quantity), ".2f"),
    }


def _same_quantity(value, expected: Decimal) -> bool:
    try:
        actual = Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError):
        return False
    return actual.is_finite() and actual == expected


async def _record(session, row: ShipmentReturnStockAdmission) -> dict:
    from modules.accounting.shipment_return_posting import (
        ShipmentReturnAccountingReceipt,
    )
    from modules.accounting.shipment_return_posting import (
        _saved_record as _accounting_record,
    )

    accounting = await session.get(ShipmentReturnAccountingReceipt, row.accounting_receipt_id)
    if accounting is None or accounting.digest != row.accounting_digest:
        raise HTTPException(409, "Бухгалтерская квитанция возврата требует сверки")
    try:
        verified_accounting = await _accounting_record(session, accounting)
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(409, "Бухгалтерская квитанция возврата требует сверки") from exc
    if (verified_accounting.get("source_key") != row.source_key
            or verified_accounting.get("intake_id") != row.intake_id
            or verified_accounting.get("intake_request_key") != row.intake_request_key
            or verified_accounting.get("quality_decision_id") != row.quality_decision_id
            or verified_accounting.get("quality_digest") != row.quality_digest):
        raise HTTPException(409, "Складское зачисление не совпадает с квитанцией проведения 0234")
    receipt = await session.get(Receipt, row.receipt_id)
    if (receipt is None or receipt.organization_id != row.organization_id
            or receipt.source != "customer_return" or receipt.status != "accepted"
            or receipt.warehouse != row.warehouse or receipt.entity_ref != f"customer-return-admission:{row.request_key}"):
        raise HTTPException(409, "Складская приёмка возврата требует сверки")
    lines = (await session.scalars(select(ShipmentReturnStockAdmissionLine).where(
        ShipmentReturnStockAdmissionLine.admission_id == row.id,
    ).order_by(ShipmentReturnStockAdmissionLine.id))).all()
    payloads = [_line_payload(line) for line in lines]
    snapshot_lines = [{key: item[key] for key in (
        "quality_line_id", "accounting_line_id", "warehouse_id", "warehouse",
        "sku_code", "unit", "lot", "quantity",
    )} for item in payloads]
    expected_accounting = {line["quality_line_id"]: line for line in verified_accounting["lines"]}
    if (not lines or not isinstance(row.snapshot, dict)
            or row.snapshot.get("organization_id") != row.organization_id
            or row.snapshot.get("source_key") != row.source_key
            or row.snapshot.get("intake_id") != row.intake_id
            or row.snapshot.get("intake_request_key") != row.intake_request_key
            or row.snapshot.get("quality_decision_id") != row.quality_decision_id
            or row.snapshot.get("accounting_receipt_id") != row.accounting_receipt_id
            or row.snapshot.get("receipt_id") != row.receipt_id
            or row.snapshot.get("warehouse_id") != row.warehouse_id
            or row.snapshot.get("warehouse") != row.warehouse
            or row.snapshot.get("request_key") != row.request_key
            or row.snapshot.get("expected_state") != row.expected_state
            or row.snapshot.get("status") != row.status
            or row.snapshot.get("quality_digest") != row.quality_digest
            or row.snapshot.get("accounting_digest") != row.accounting_digest
            or row.snapshot.get("request_digest") != row.request_digest
            or row.snapshot.get("admitted_on") != row.admitted_on.isoformat()
            or row.snapshot.get("actor") != row.actor
            or row.snapshot.get("lines") != snapshot_lines
            or row.record_digest != _digest({"snapshot": row.snapshot, "request_digest": row.request_digest})):
        raise HTTPException(409, "Сохранённая приёмка возврата повреждена")
    if set(expected_accounting) != {line.quality_line_id for line in lines}:
        raise HTTPException(409, "Строки складской приёмки не покрывают бухгалтерское основание")
    for line in lines:
        acct_line = expected_accounting.get(line.quality_line_id)
        if (acct_line is None or acct_line.get("accounting_line_id") != line.accounting_line_id
                or not _same_quantity(acct_line.get("quantity"), Decimal(line.quantity))
                or acct_line.get("internal_lot_id") != line.internal_lot_id
                or acct_line.get("warehouse_id") != line.warehouse_id
                or acct_line.get("warehouse") != line.warehouse
                or acct_line.get("sku_code") != line.sku_code):
            raise HTTPException(409, "Складская партия не совпадает с точной бухгалтерской строкой")
        movement = await session.get(StockMovement, line.source_movement_id)
        receipt_line = await session.get(ReceiptLine, line.receipt_line_id)
        if (movement is None or receipt_line is None or movement.receipt_line_id != receipt_line.id
                or receipt_line.receipt_id != receipt.id or receipt_line.sku_code != line.sku_code
                or receipt_line.accepted_qty != line.quantity or receipt_line.batch_ref != line.internal_lot_id
                or movement.organization_id != row.organization_id or movement.kind != "in"
                or movement.reason != "receipt" or movement.qty != line.quantity
                or movement.warehouse != row.warehouse or movement.batch_ref != line.internal_lot_id):
            raise HTTPException(409, "Движение склада не совпадает с подтверждённой приёмкой")
    return {
        "admission_id": row.id,
        "request_key": row.request_key,
        "source_key": row.source_key,
        "intake_id": row.intake_id,
        "quality_decision_id": row.quality_decision_id,
        "accounting_receipt_id": row.accounting_receipt_id,
        "receipt_id": row.receipt_id,
        "warehouse_id": row.warehouse_id,
        "warehouse": row.warehouse,
        "admitted_on": row.admitted_on.isoformat(),
        "actor": row.actor,
        "lines": payloads,
        "record_digest": row.record_digest,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "stock_origin_registered": True,
        "accounting_effect": False,
        "cash_effect": False,
        "admission_semantics": (
            "Each line is a warehouse origin that can be selected for a later reservation. "
            "Admission does not itself reserve, ship, invoice, or change the ledger."
        ),
    }


async def _verified_sources(session, org_id: int, source_key: str, intake_key: str,
                            intake, intake_record, intake_lines, units):
    from modules.accounting.shipment_return_posting import (
        ShipmentReturnAccountingReceipt,
    )
    from modules.accounting.shipment_return_posting import (
        _saved_record as _accounting_record,
    )

    quality = await session.scalar(select(ShipmentReturnQualityDecision).where(
        ShipmentReturnQualityDecision.organization_id == org_id,
        ShipmentReturnQualityDecision.intake_id == intake.id,
    ).with_for_update())
    if quality is None:
        raise HTTPException(409, "Для физической приёмки требуется завершённое решение контроля")
    quality_record = await _quality_record(session, quality, intake_lines, units)
    accounting = await session.scalar(select(ShipmentReturnAccountingReceipt).where(
        ShipmentReturnAccountingReceipt.organization_id == org_id,
        ShipmentReturnAccountingReceipt.quality_decision_id == quality.id,
    ).with_for_update())
    if accounting is None:
        raise HTTPException(409, "Для приёмки требуется бухгалтерская квитанция возврата 0234")
    try:
        accounting_record = await _accounting_record(session, accounting)
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(409, "Бухгалтерская квитанция возврата требует сверки") from exc
    if (quality_record.get("status") != "final" or accounting_record.get("quality_decision_id") != quality.id
            or accounting_record.get("intake_id") != intake.id
            or accounting_record.get("source_key") != source_key
            or accounting_record.get("intake_request_key") != intake_key
            or accounting_record.get("quality_digest") != quality.decision_digest
            or accounting_record.get("intake_digest") != intake.record_digest):
        raise HTTPException(409, "QC и бухгалтерские основания относятся к другой версии возврата")
    if quality.warehouse_id != intake.warehouse_id or quality.warehouse != intake.warehouse:
        raise HTTPException(409, "Решение контроля выбрано для другого склада")
    quality_lines = {line.intake_line_id: line for line in await session.scalars(select(
        ShipmentReturnQualityDecisionLine
    ).where(ShipmentReturnQualityDecisionLine.decision_id == quality.id).order_by(
        ShipmentReturnQualityDecisionLine.id
    ))}
    intake_by_id = {line.id: line for line in intake_lines}
    accounting_by_quality = {line["quality_line_id"]: line for line in accounting_record["lines"]}
    if len(quality_lines) != len(intake_lines) or set(accounting_by_quality) != {
        line.id for line in quality_lines.values()
    }:
        raise HTTPException(409, "Возвратные документы не покрывают все точные исходные строки")
    result = []
    if accounting_record.get("quantity_origins") and not await session.scalar(text(
        "SELECT to_regprocedure('wms.verify_quantity_return_admission(integer,numeric)') IS NOT NULL"
    )):
        raise HTTPException(409, "Для приёмки возврата с нулевой себестоимостью требуется обновление 0351")
    for qline in quality_lines.values():
        source_line = intake_by_id.get(qline.intake_line_id)
        financial = accounting_by_quality.get(qline.id)
        qty = Decimal(qline.ready_for_available_stock_quantity)
        if (source_line is None or financial is None or qty <= 0
                or qty != qline.expected_quantity
                or qline.rework_quantity != 0 or qline.return_to_supplier_quantity != 0 or qline.writeoff_quantity != 0
                or financial.get("intake_line_id") != source_line.id
                or not _same_quantity(financial.get("quantity"), qty)
                or financial.get("receipt_line_id") != source_line.receipt_line_id
                or financial.get("source_movement_id") != source_line.source_movement_id
                or financial.get("warehouse_id") != intake.warehouse_id
                or financial.get("warehouse") != intake.warehouse
                or financial.get("sku_code") != source_line.sku_code
                or financial.get("unit") != units[source_line.id]):
            raise HTTPException(409, "Допускается зачисление только полной нетронутой QC-строки с точным учётом 0234")
        result.append((qline, source_line, financial))
    return quality, quality_record, accounting, accounting_record, result


@router.get(ADMISSION_PATH)
async def read_return_stock_admission(
    org_id: int, key: UUID, intake_key: UUID, response: Response,
    session=Depends(transaction, scope="function"), core=Depends(get_core),
    user=Depends(require_permission("wms.read")),
):
    response.headers["Cache-Control"] = "private, no-store"
    await _require_schema(session)
    intake, intake_record, intake_lines, units = await _load_intake_context(
        session, core, user, org_id, str(key), str(intake_key), "read", lock_intake=False,
    )
    row = await session.scalar(select(ShipmentReturnStockAdmission).where(
        ShipmentReturnStockAdmission.organization_id == org_id,
        ShipmentReturnStockAdmission.intake_id == intake.id,
    ))
    if row is None:
        quality = await session.scalar(select(ShipmentReturnQualityDecision).where(
            ShipmentReturnQualityDecision.organization_id == org_id,
            ShipmentReturnQualityDecision.intake_id == intake.id,
        ))
        quality_digest = quality.decision_digest if quality is not None else None
        accounting_digest = None
        can_admit = False
        basis_status = "quality_pending" if quality is None else "accounting_pending"
        if quality is not None:
            from modules.accounting.shipment_return_posting import ShipmentReturnAccountingReceipt

            accounting = await session.scalar(select(ShipmentReturnAccountingReceipt).where(
                ShipmentReturnAccountingReceipt.organization_id == org_id,
                ShipmentReturnAccountingReceipt.quality_decision_id == quality.id,
            ))
            if accounting is not None:
                accounting_digest = accounting.digest
                try:
                    await _verified_sources(
                        session, org_id, str(key), str(intake_key), intake,
                        intake_record, intake_lines, units,
                    )
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
                    basis_status = "reconciliation_required"
                except (ValueError, KeyError, TypeError, ArithmeticError):
                    basis_status = "reconciliation_required"
                else:
                    try:
                        receive_scope = await _access_scope(session, core, user, org_id, "receive")
                    except HTTPException as exc:
                        if exc.status_code != 403:
                            raise
                    else:
                        receivable = await _lock_names(
                            session, receive_scope, [intake.warehouse], "receive", require_all=False,
                        )
                        can_admit = receivable.warehouse_ids == (intake.warehouse_id,)
                    basis_status = "ready" if can_admit else "read_only"
        return {"status": "not_admitted", "intake": intake_record,
                "quality_decision_id": quality.id if quality else None,
                "quality_digest": quality_digest,
                "accounting_digest": accounting_digest,
                "eligibility_status": basis_status,
                "admission_eligible": can_admit,
                "admission": None, "available_origin": False}
    if row.warehouse_id != intake.warehouse_id or row.warehouse != intake.warehouse:
        raise HTTPException(409, "Зачисление возврата относится к другому складу")
    return {"status": "admitted", "intake": intake_record,
            "admission": await _record(session, row)}


@router.post(ADMISSION_PATH, status_code=201)
async def admit_return_to_available_stock(
    org_id: int, key: UUID, intake_key: UUID, data: ReturnStockAdmissionCommand,
    response: Response, session=Depends(transaction, scope="function"), core=Depends(get_core),
    user=Depends(require_permission("wms.count")),
):
    """Create one receipt-bound WMS origin per complete, intact 0234 QC line."""
    response.headers["Cache-Control"] = "private, no-store"
    await _require_schema(session)
    source_key, intake_request_key = str(key), str(intake_key)
    scope = await _access_scope(session, core, user, org_id, "receive")
    actor = _actor(scope)
    from modules.accounting import service as accounting_service

    await accounting_service.lock_organization(session, org_id)
    request_digest = _request_digest(org_id, source_key, intake_request_key, actor, data)
    preliminary = await session.scalar(select(ShipmentReturnIntake).where(
        ShipmentReturnIntake.organization_id == org_id,
        ShipmentReturnIntake.source_key == source_key,
        ShipmentReturnIntake.request_key == intake_request_key,
    ).execution_options(populate_existing=True))
    if preliminary is None:
        raise HTTPException(404, "Физическая приёмка возврата не найдена")
    intake, intake_record, intake_lines, units = await _load_intake_context(
        session, core, user, org_id, source_key, intake_request_key, "receive",
        lock_intake=True, scope=scope,
    )
    if (preliminary.id != intake.id or preliminary.record_digest != intake.record_digest):
        raise HTTPException(409, "Физическая приёмка возврата изменилась")
    if data.warehouse_id != intake.warehouse_id:
        raise HTTPException(409, "Выбранный склад должен совпадать с исходной физической приёмкой")
    from modules.wms.models import WarehouseDirectory

    directory = await session.scalar(select(WarehouseDirectory).where(
        WarehouseDirectory.id == intake.warehouse_id,
        WarehouseDirectory.organization_id == org_id,
        WarehouseDirectory.name == intake.warehouse,
        WarehouseDirectory.is_active.is_(True),
        WarehouseDirectory.origin_tracking_required.is_(True),
    ).execution_options(populate_existing=True))
    if directory is None:
        raise HTTPException(409, "Склад приёмки не включён для точного происхождения товара")

    # Resolve and authorize the actual intake warehouse before looking up/replaying
    # an organization-scoped key; a changed warehouse can never replay another scope.
    existing = await session.scalar(select(ShipmentReturnStockAdmission).where(
        ShipmentReturnStockAdmission.organization_id == org_id,
        ShipmentReturnStockAdmission.request_key == str(data.request_key),
    ).with_for_update())
    if existing is not None:
        if existing.source_key != source_key or existing.intake_request_key != intake_request_key:
            raise HTTPException(409, "Идентификатор команды уже использован для другого возврата")
        if (existing.actor != actor or existing.request_digest != request_digest
                or existing.warehouse_id != data.warehouse_id):
            raise HTTPException(409, "Идентификатор команды уже использован с другим содержимым")
        if intake.id != existing.intake_id:
            raise HTTPException(409, "Команда возврата относится к другой физической приёмке")
        return {"status": "admitted", "admission": await _record(session, existing), "replayed": True,
                "stock_effect": True, "accounting_effect": False, "cash_effect": False}

    (quality, quality_record, accounting, accounting_record,
     source_lines) = await _verified_sources(
        session, org_id, source_key, intake_request_key, intake, intake_record, intake_lines, units,
    )
    if data.expected_quality_digest != quality.decision_digest or data.expected_accounting_digest != accounting.digest:
        raise HTTPException(409, "QC или бухгалтерское основание изменилось; перечитайте возврат")
    competing = await session.scalar(select(ShipmentReturnStockAdmission).where(
        ShipmentReturnStockAdmission.quality_decision_id == quality.id,
    ).with_for_update())
    if competing is not None:
        raise HTTPException(409, "Это решение контроля уже зачислено в склад")

    admitted_on = datetime.now(_MINSK).date()
    now = datetime.now(_MINSK).replace(tzinfo=None)
    receipt_number = f"RMA-{org_id}-{data.request_key}"
    receipt = Receipt(
        organization_id=org_id,
        number=receipt_number,
        source="customer_return",
        entity_ref=f"customer-return-admission:{data.request_key}",
        warehouse=directory.name,
        status="accepted",
        counterparty="Клиентский возврат",
        decided_at=now,
        decided_by=actor,
    )
    session.add(receipt)
    await session.flush()
    snapshot_lines = [{
        "quality_line_id": qline.id,
        "accounting_line_id": financial["accounting_line_id"],
        "warehouse_id": directory.id,
        "warehouse": directory.name,
        "sku_code": intake_line.sku_code,
        "unit": units[intake_line.id],
        "lot": financial["internal_lot_id"],
        "quantity": format(Decimal(qline.ready_for_available_stock_quantity), ".2f"),
    } for qline, intake_line, financial in source_lines]

    snapshot = {
        "organization_id": org_id,
        "source_key": source_key,
        "intake_id": intake.id,
        "intake_request_key": intake_request_key,
        "quality_decision_id": quality.id,
        "accounting_receipt_id": accounting.id,
        "receipt_id": receipt.id,
        "warehouse_id": directory.id,
        "warehouse": directory.name,
        "request_key": str(data.request_key),
        "expected_state": data.expected_state,
        "status": "admitted",
        "quality_digest": quality_record["decision_digest"],
        "accounting_digest": accounting.digest,
        "request_digest": request_digest,
        "admitted_on": admitted_on.isoformat(),
        "actor": actor,
        "lines": snapshot_lines,
        "stock_effect": True,
        "accounting_effect": False,
        "cash_effect": False,
    }
    provisional = ShipmentReturnStockAdmission(
        organization_id=org_id,
        source_key=source_key,
        intake_id=intake.id,
        intake_request_key=intake_request_key,
        quality_decision_id=quality.id,
        accounting_receipt_id=accounting.id,
        receipt_id=receipt.id,
        warehouse_id=directory.id,
        warehouse=directory.name,
        request_key=str(data.request_key),
        expected_state=data.expected_state,
        status="admitted",
        quality_digest=quality.decision_digest,
        accounting_digest=accounting.digest,
        request_digest=request_digest,
        record_digest=_digest({"snapshot": snapshot, "request_digest": request_digest}),
        admitted_on=admitted_on,
        actor=actor,
        snapshot=snapshot,
    )
    session.add(provisional)
    await session.flush()
    for qline, intake_line, financial in source_lines:
        qty = Decimal(qline.ready_for_available_stock_quantity)
        receipt_line = ReceiptLine(
            receipt_id=receipt.id,
            sku_code=intake_line.sku_code,
            sku_title=intake_line.sku_code,
            expected_qty=qty,
            accepted_qty=qty,
            rejected_qty=Decimal("0"),
            reject_reason="",
            location_id=None,
            batch_ref=financial["internal_lot_id"],
        )
        session.add(receipt_line)
        await session.flush()
        movement = StockMovement(
            organization_id=org_id,
            sku_code=intake_line.sku_code,
            warehouse=directory.name,
            kind="in",
            qty=qty,
            reason="receipt",
            batch_ref=financial["internal_lot_id"],
            doc_ref=receipt_number,
            note=f"Customer return admission {data.request_key}",
            receipt_line_id=receipt_line.id,
        )
        session.add(movement)
        await session.flush()
        session.add(ShipmentReturnStockAdmissionLine(
            admission_id=provisional.id,
            organization_id=org_id,
            quality_line_id=qline.id,
            accounting_line_id=financial["accounting_line_id"],
            receipt_line_id=receipt_line.id,
            source_movement_id=movement.id,
            warehouse_id=directory.id,
            warehouse=directory.name,
            sku_code=intake_line.sku_code,
            unit=units[intake_line.id],
            internal_lot_id=financial["internal_lot_id"],
            quantity=qty,
        ))
    await session.flush()
    saved = await _record(session, provisional)
    return {"status": "admitted", "admission": saved, "replayed": False,
            "stock_effect": True, "accounting_effect": False, "cash_effect": False}
