"""Physical invoice consumption. Caller owns authorization, locks and commit.

An internal stock act is neither a TN/TTN nor a verified external signature.
"""
import hashlib
import json
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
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
from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.domain.installation import PlatformInstallation
from core.runtime.core import Core
from core.runtime.deps import get_core, get_session
from core.services.auth import get_current_user, require_permission
from core.services.logistics import (
    PICKUP_RECEIPT_RECORDED,
    ExactInvoiceIdentity,
    PickupReceiptIn,
    PickupReceiptOut,
)
from core.services.wms import origin_allocation_payload
from modules.accounting.models import Organization
from modules.wms.invoice_reservations import (
    InvoiceReservation,
    _digest,
    _locked_reservation,
    _qty,
    _remaining,
    _reserved_quantity,
    invoice_availability,
)
from modules.wms.models import ReservationVersion, StockMovement, Task
from modules.wms.origin_tracking import (
    OriginSliceIn,
    canonical_slices,
    current_origin_policy,
    frozen_origin_policy,
    lock_warehouse_names,
    origin_policy_payload,
    prove_origin_scopes,
)
from modules.wms.warehouse_modes import frozen_modes


class PhysicalShipmentAct(Base):
    __tablename__ = "physical_shipment_act"
    __table_args__ = (UniqueConstraint("organization_id", "source_key", name="physical_act_request"), {"schema": "wms"})
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column()
    document_id: Mapped[int] = mapped_column(ForeignKey("wms.invoice_reservation.document_id"), index=True)
    document_version: Mapped[int] = mapped_column()
    content_sha256: Mapped[str] = mapped_column(String(64))
    reservation_digest: Mapped[str] = mapped_column(String(64))
    source_key: Mapped[str] = mapped_column(String(36))
    request_hash: Mapped[str] = mapped_column(String(64))
    operation_date: Mapped[date] = mapped_column(Date)
    actor: Mapped[str] = mapped_column(String(200))
    snapshot: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))


class PhysicalShipmentLine(Base):
    __tablename__ = "physical_shipment_line"
    __table_args__ = (
        UniqueConstraint("act_id", "source", name="physical_line_source"),
        UniqueConstraint("before_id", name="physical_line_before"),
        UniqueConstraint("after_id", name="physical_line_after"),
        UniqueConstraint("movement_id", name="physical_line_movement"),
        CheckConstraint("qty > 0 AND qty < 1000000000000 AND line_no > 0", name="physical_line_quantity"),
        {"schema": "wms"},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    act_id: Mapped[int] = mapped_column(ForeignKey("wms.physical_shipment_act.id"))
    source: Mapped[str] = mapped_column(String(128))
    line_no: Mapped[int] = mapped_column()
    sku_code: Mapped[str] = mapped_column(String(64))
    warehouse: Mapped[str] = mapped_column(String(128))
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    before_id: Mapped[int] = mapped_column(ForeignKey("wms.reservation_version.id"))
    after_id: Mapped[int] = mapped_column(ForeignKey("wms.reservation_version.id"))
    movement_id: Mapped[int] = mapped_column(ForeignKey("wms.stock_movement.id"))


class CargoConfirmation(Base):
    __tablename__ = "invoice_cargo_confirmation"
    __table_args__ = (
        UniqueConstraint("organization_id", "request_key", name="cargo_confirmation_request"),
        UniqueConstraint("organization_id", "source_key", "revision", name="cargo_confirmation_revision"),
        CheckConstraint("revision > 0", name="cargo_confirmation_positive_revision"),
        {"schema": "wms"},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id"))
    document_id: Mapped[int] = mapped_column(ForeignKey("wms.invoice_reservation.document_id"))
    source_key: Mapped[str] = mapped_column(String(36))
    revision: Mapped[int]
    request_key: Mapped[str] = mapped_column(String(36))
    request_digest: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(200))
    snapshot: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PaperWaybillRegistration(Base):
    __tablename__ = "paper_waybill_registration"
    __table_args__ = (
        UniqueConstraint("organization_id", "request_key", name="paper_waybill_request"),
        UniqueConstraint("organization_id", "kind", "series", "number", name="paper_waybill_number"),
        {"schema": "wms"},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id"))
    cargo_confirmation_id: Mapped[int] = mapped_column(ForeignKey("wms.invoice_cargo_confirmation.id"), index=True)
    request_key: Mapped[str] = mapped_column(String(36))
    request_digest: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(3))
    series: Mapped[str] = mapped_column(String(32))
    number: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(String(200))
    snapshot: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))


class PaperWaybillCancellation(Base):
    __tablename__ = "paper_waybill_cancellation"
    __table_args__ = (UniqueConstraint("organization_id", "request_key", name="paper_waybill_cancel_request"),
                      {"schema": "wms"})
    registration_id: Mapped[int] = mapped_column(ForeignKey("wms.paper_waybill_registration.id"), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id"))
    registration_digest: Mapped[str] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(36))
    request_digest: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(String(1000))
    digest: Mapped[str] = mapped_column(String(64))
    cancelled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


def immutable(*args):
    raise ValueError("Physical shipment evidence is immutable")


for model in (PhysicalShipmentAct, PhysicalShipmentLine, CargoConfirmation, PaperWaybillRegistration,
              PaperWaybillCancellation):
    event.listen(model, "before_update", immutable)
    event.listen(model, "before_delete", immutable)


class ShipmentIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(gt=0, strict=True)
    expected_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ShipmentExecutionContext(BaseModel):
    """Context copied from preview to prevent accidental cross-session replay."""
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=2, le=2, strict=True)
    expected_principal: str = Field(pattern=r"^app_user:[1-9][0-9]*$")
    installation_revision: int = Field(gt=0, strict=True)
    installation_request_id: str = Field(min_length=1, max_length=36)
    organization_unp: str = Field(min_length=1, max_length=9)


class ShipmentHistoryInput(ShipmentIdentity):
    after_id: int = Field(default=0, ge=0, strict=True)
    limit: int = Field(default=25, ge=1, le=100, strict=True)


class ShipmentQuantity(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    line_no: int = Field(gt=0, strict=True)
    warehouse: str = Field(min_length=1, max_length=128)
    qty: str
    origin_slices: list[OriginSliceIn] | None = None

    @field_validator("qty")
    @classmethod
    def quantity(cls, value):
        result = _qty(value)
        if result >= Decimal("1000000000000"):
            raise ValueError("Quantity outside range")
        return format(result, ".2f")

    @field_validator("origin_slices", mode="before")
    @classmethod
    def explicit_origin_list(cls, value):
        if value is None:
            raise ValueError("Omit origin_slices for legacy shipment lines; strict lines require a list")
        if not isinstance(value, list) or not value:
            raise ValueError("Shipment origin slices must be a nonempty list")
        return value


class PaperWaybillIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    registration_id: int = Field(gt=0, strict=True)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ElectronicWaybillIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    receipt_id: int = Field(gt=0, strict=True)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ShipmentInput(ShipmentIdentity):
    execution_context: ShipmentExecutionContext | None = None
    source_key: UUID
    expected_reservation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_remaining_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_physical_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    operation_date: date
    evidence: str = Field(min_length=1, max_length=1000)
    lines: list[ShipmentQuantity] = Field(min_length=1, max_length=1000)
    paper_waybill: PaperWaybillIdentity | None = None
    electronic_waybill: ElectronicWaybillIdentity | None = None

    @model_validator(mode="after")
    def one_waybill(self):
        if self.paper_waybill is not None and self.electronic_waybill is not None:
            raise ValueError("Передайте одну накладную для выдачи.")
        return self


class CargoLinePackaging(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_no: int = Field(gt=0, strict=True)
    places: int = Field(ge=0, le=1_000_000, strict=True)
    gross_mass_kg: Decimal = Field(gt=0, max_digits=14, decimal_places=3, allow_inf_nan=False)


class CargoConfirmationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    shipment: ShipmentInput
    request_key: UUID
    expected_revision: int = Field(ge=0, strict=True)
    expected_cargo_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    places: int = Field(gt=0, le=1_000_000, strict=True)
    gross_mass_kg: Decimal = Field(gt=0, max_digits=14, decimal_places=3, allow_inf_nan=False)
    correction_reason: str | None = Field(default=None, min_length=1, max_length=1000)
    line_packaging: list[CargoLinePackaging] | None = Field(default=None, min_length=1, max_length=1000)


class PaperWaybillCarriage(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    payer: Literal["no_contract", "consignor", "consignee", "third_party"]
    reference: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")
    name: str | None = Field(default=None, min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")
    address: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")
    unp: str | None = Field(default=None, min_length=1, max_length=32, pattern=r"^[^\x00-\x1f\x7f]+$")

    @model_validator(mode="after")
    def fields_match_payer(self):
        if self.payer != "third_party" and any((self.name, self.address, self.unp)):
            raise ValueError("Отдельные реквизиты указываются только для стороннего плательщика.")
        if self.payer == "no_contract" and self.reference:
            raise ValueError("Без договора не указывайте его реквизиты.")
        return self


class PaperWaybillTransportFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    vehicle: str | None = Field(default=None, min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")
    driver: str | None = Field(default=None, min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")
    carrier: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")
    trip: str | None = Field(default=None, min_length=1, max_length=40, pattern=r"^[^\x00-\x1f\x7f]+$")
    loading: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")
    destination: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")
    carriage: PaperWaybillCarriage | None = None
    trailer: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")


class PaperWaybillTransport(PaperWaybillTransportFields):
    @model_validator(mode="after")
    def require_complete_transport(self):
        if None in self.model_dump(exclude={"carriage", "trailer"}).values():
            raise ValueError("Укажите все фактические реквизиты перевозки.")
        if self.carriage and self.carriage.payer == "third_party" and not (self.carriage.name and self.carriage.address):
            raise ValueError("Укажите наименование и адрес стороннего плательщика из договора перевозки.")
        return self


class PaperWaybillAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["power_of_attorney", "other_document"]
    number: str | None = Field(default=None, min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")
    document_date: date | None = None
    issuer: str | None = Field(default=None, min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")
    name: str | None = Field(default=None, min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")

    @field_validator("document_date", mode="before")
    @classmethod
    def calendar_date(cls, value):
        if value is None or type(value) is date:
            return value
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
        raise ValueError("Укажите календарную дату документа о полномочиях.")

    @model_validator(mode="after")
    def fields_match_kind(self):
        if (self.kind == "power_of_attorney" and self.name) or (self.kind == "other_document" and self.issuer):
            raise ValueError("Используйте реквизиты выбранного вида документа о полномочиях.")
        return self


PAPER_RECIPIENT_CONTACT_NAME = r"^[^\x00-\x1f\x7f]+$"


class PaperWaybillRecipientContact(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: int = Field(gt=0, strict=True)
    full_name: str = Field(min_length=1, max_length=255, pattern=PAPER_RECIPIENT_CONTACT_NAME)


class PaperWaybillHandover(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    authority: PaperWaybillAuthority | None = None
    documents: list[str] | None = Field(default=None, max_length=100)
    recipient_contact: PaperWaybillRecipientContact | None = None

    @field_validator("documents")
    @classmethod
    def meaningful_document_lines(cls, value):
        if value is not None and any(not 1 <= len(line) <= 240 or not line.isprintable() for line in value):
            raise ValueError("Каждый переданный документ укажите одной строкой длиной до 240 символов.")
        return value

    def require_complete_authority(self, on: date | None = None):
        if (authority := self.authority) is None:
            return
        detail = authority.issuer if authority.kind == "power_of_attorney" else authority.name
        if not (authority.number and authority.document_date and detail):
            raise ValueError("Заполните номер, дату и выдающую организацию доверенности или название иного документа.")
        if on is not None and authority.document_date > on:
            raise ValueError("Дата документа о полномочиях позже даты накладной. Сверьте даты с оригиналом.")


class PaperWaybillPrintDraft(PaperWaybillTransportFields):
    handover: PaperWaybillHandover | None = None


class PaperWaybillInput(ShipmentIdentity):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source_key: UUID
    request_key: UUID
    cargo_confirmation_id: int = Field(gt=0, strict=True)
    expected_cargo_confirmation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: Literal["tn", "ttn"]
    series: str = Field(min_length=1, max_length=32, pattern=r"^[A-ZА-ЯЁ0-9-]+$")
    number: str = Field(min_length=1, max_length=32, pattern=r"^[0-9]+$")
    registered_date: date
    signed_original_reference: str = Field(min_length=1, max_length=1000, pattern=r"^[^\x00]+$")
    transport: PaperWaybillTransport | None = None
    handover: PaperWaybillHandover | None = None

    @model_validator(mode="after")
    def transport_only_on_ttn(self):
        if self.transport is not None and self.kind != "ttn":
            raise ValueError("Реквизиты перевозки можно указать только для ТТН-1.")
        if self.handover:
            self.handover.require_complete_authority()
        return self


class PaperWaybillCancelInput(ShipmentIdentity):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_key: UUID
    expected_registration_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=1, max_length=1000, pattern=r"^[^\x00]+$")


def reject(message):
    raise HTTPException(409, message)


def _shipment_request_data(data: ShipmentInput) -> dict:
    # The separate release relationship is verified and persisted by the
    # database independently of the historical physical-act command hash.
    result = data.model_dump(mode="json", exclude={"paper_waybill", "electronic_waybill"})
    # Keep legacy act hashes exact. Missing context can only be replayed for an
    # already stored legacy act; it is never accepted for a fresh issue.
    if data.execution_context is None:
        result.pop("execution_context", None)
    result["lines"] = [origin_allocation_payload(line, mode="json") for line in data.lines]
    return result


def _shipment_command(org, source, data, policy, execution_mode):
    return {
        "organization_id": org,
        "document_id": source["document_id"],
        "document_version": source["version"],
        "content_sha256": source["content_sha256"],
        "execution_mode": execution_mode,
        "origin_policy": origin_policy_payload(policy),
        "data": _shipment_request_data(data),
    }


def _act_execution_mode(act):
    snapshot = act.snapshot if isinstance(act.snapshot, dict) else {}
    mode = snapshot.get("execution_mode", "wms")
    if not isinstance(mode, str) or mode not in {"document", "wms"}:
        reject("physical_act_execution_mode_corrupt")
    return mode


def _batch_execution_mode(reservation, allocations, data):
    try:
        modes = frozen_modes(reservation.execution_modes, {row["warehouse"] for row in allocations})
    except ValueError:
        reject("reservation_execution_mode_corrupt")
    available = {(row["line_no"], row["warehouse"]): row for row in allocations}
    selected = set()
    seen = set()
    for item in data.lines:
        key = (item.line_no, item.warehouse)
        if key in seen or key not in available:
            reject("physical_line_unknown_or_duplicate")
        seen.add(key)
        selected.add(modes[item.warehouse])
    if len(selected) != 1:
        reject("shipment_batch_mixes_execution_modes")
    return "wms" if selected == {True} else "document"


async def no_physical_act(session, document_id):
    if await session.scalar(select(PhysicalShipmentAct.id).where(PhysicalShipmentAct.document_id == document_id).limit(1)):
        reject("physical_act_excludes_no_shipment_release")


async def act_result(session, act):
    """Revalidate original links, not the mutable *latest* balance, for replay."""
    snap = act.snapshot
    if not isinstance(snap, dict) or _digest(snap) != act.digest:
        reject("physical_act_digest_corrupt")
    for key in ("organization_id", "document_id", "document_version", "content_sha256", "reservation_digest", "source_key", "request_hash", "actor"):
        if snap.get(key) != getattr(act, key):
            reject("physical_act_identity_corrupt")
    if snap.get("operation_date") != act.operation_date.isoformat():
        reject("physical_act_date_corrupt")
    original = await session.get(InvoiceReservation, act.document_id, populate_existing=True)
    if (original is None or not isinstance(original.snapshot, dict)
            or original.organization_id != act.organization_id or original.digest != act.reservation_digest):
        reject("physical_act_reservation_corrupt")
    if original.snapshot.get("version") != act.document_version or original.snapshot.get("content_sha256") != act.content_sha256:
        reject("physical_act_original_changed")
    try:
        allocations = {a["source"]: a for a in original.snapshot["allocations"]}
        modes = frozen_modes(original.execution_modes, {a["warehouse"] for a in allocations.values()})
        native_parent = "origin_policy" in original.snapshot
        if native_parent:
            policy = frozen_origin_policy(
                original.snapshot["origin_policy"], {a["warehouse"] for a in allocations.values()},
            )
            command = snap.get("command")
            command_data = command.get("data") if isinstance(command, dict) else None
            if (snap.get("origin_policy") != original.snapshot["origin_policy"]
                    or not isinstance(command, dict)
                    or snap.get("command_digest") != _digest(snap["command"])
                    or act.request_hash != snap.get("command_digest")
                    or command.get("origin_policy") != snap["origin_policy"]
                    or command.get("organization_id") != act.organization_id
                    or command.get("document_id") != act.document_id
                    or command.get("document_version") != act.document_version
                    or command.get("content_sha256") != act.content_sha256
                    or command.get("execution_mode") != snap.get("execution_mode")
                    or not isinstance(command_data, dict)
                    or command_data.get("source_key") != act.source_key
                    or command_data.get("expected_version") != act.document_version
                    or command_data.get("expected_content_sha256") != act.content_sha256
                    or command_data.get("expected_reservation_digest") != act.reservation_digest
                    or command_data.get("expected_remaining_digest") != _digest(snap.get("before"))
                    or command_data.get("expected_physical_digest") != _digest(snap.get("physical"))
                    or command_data.get("operation_date") != snap.get("operation_date")
                    or command_data.get("evidence") != snap.get("evidence")):
                reject("physical_act_origin_command_corrupt")
            command_lines = command_data.get("lines")
            snapshot_lines = snap.get("lines")
            if not isinstance(command_lines, list) or not isinstance(snapshot_lines, list) or len(command_lines) != len(snapshot_lines):
                reject("physical_act_origin_command_corrupt")
            snapshot_by_key = {(row.get("line_no"), row.get("warehouse")): row for row in snapshot_lines
                               if isinstance(row, dict)}
            if len(snapshot_by_key) != len(snapshot_lines) or len(snapshot_by_key) != len(command_lines):
                reject("physical_act_origin_command_corrupt")
            for requested in command_lines:
                if not isinstance(requested, dict):
                    reject("physical_act_origin_command_corrupt")
                line = snapshot_by_key.get((requested.get("line_no"), requested.get("warehouse")))
                if (line is None or requested.get("qty") != line.get("qty")
                        or requested.get("origin_slices") != line.get("origin_slices")):
                    reject("physical_act_origin_command_corrupt")
            from modules.wms.invoice_reservations import _reservation_identity

            totals = defaultdict(lambda: Decimal("0"))
            codes = {}
            for row in original.snapshot["allocations"]:
                totals[row["line_no"]] += Decimal(row["qty"])
                codes[row["line_no"]] = row["sku_code"]
            source_identity = {
                "organization_id": original.organization_id,
                "document_id": original.document_id,
                "version": original.snapshot["version"],
                "content_sha256": original.snapshot["content_sha256"],
                "lines": [{"line_no": n, "sku_code": codes[n], "qty": format(qty, ".2f")}
                          for n, qty in sorted(totals.items())],
            }
            _reservation_identity(original, act.organization_id, source_identity)
        else:
            if "origin_policy" in snap or "command_digest" in snap:
                reject("legacy_physical_act_shape_changed")
            basis = {key: original.snapshot[key] for key in (
                "document_id", "organization_id", "version", "content_sha256", "allocations", "evidence",
            )}
            fingerprint = hashlib.sha256(json.dumps(basis, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if fingerprint != original.digest:
                reject("physical_act_reservation_digest_corrupt")
    except (KeyError, TypeError, ValueError):
        reject("physical_act_reservation_corrupt")
    execution_mode = _act_execution_mode(act)
    if "execution_mode" not in snap and original.execution_modes is not None:
        reject("physical_act_execution_mode_missing")
    lines = (await session.scalars(select(PhysicalShipmentLine).where(PhysicalShipmentLine.act_id == act.id)
        .order_by(PhysicalShipmentLine.source).execution_options(populate_existing=True))).all()
    if not lines or len(lines) != len(snap.get("lines", [])):
        reject("physical_act_lines_corrupt")
    for line, evidence in zip(lines, snap["lines"], strict=True):
        if not isinstance(evidence, dict):
            reject("physical_line_snapshot_corrupt")
        allocation = allocations.get(line.source)
        if not allocation or any(allocation[k] != getattr(line, k) for k in ("line_no", "sku_code", "warehouse")):
            reject("physical_line_allocation_corrupt")
        if (line.warehouse not in modes
                or ("wms" if modes[line.warehouse] else "document") != execution_mode):
            reject("physical_line_execution_mode_mismatch")
        for key in ("source", "line_no", "sku_code", "warehouse", "before_id", "after_id", "movement_id"):
            if evidence.get(key) != getattr(line, key):
                reject("physical_line_snapshot_corrupt")
        if evidence.get("qty") != format(_qty(line.qty), ".2f"):
            reject("physical_line_quantity_corrupt")
        if native_parent:
            origin_mode = policy[line.warehouse]["mode"]
            if origin_mode == "receipt_bound_v1":
                initial = {row["source_movement_id"]: row["receipt_line_id"]
                           for row in allocation["origin_slices"]}
                slices = canonical_slices(evidence.get("origin_slices", []), _qty(line.qty))
                if (evidence.get("warehouse_id") != policy[line.warehouse]["warehouse_id"]
                        or any(initial.get(row["source_movement_id"]) != row["receipt_line_id"] for row in slices)):
                    reject("physical_line_origin_not_in_reservation")
            elif "origin_slices" in evidence or "warehouse_id" in evidence:
                reject("legacy_physical_line_origin_subshape_changed")
        before = await session.get(ReservationVersion, line.before_id, populate_existing=True)
        after = await session.get(ReservationVersion, line.after_id, populate_existing=True)
        movement = await session.get(StockMovement, line.movement_id, populate_existing=True)
        if before is None or after is None or movement is None:
            reject("physical_line_missing_link")
        if any(r.organization_id != act.organization_id or r.source != line.source or r.sku_code != line.sku_code
               or r.warehouse != line.warehouse for r in (before, after)):
            reject("physical_line_foreign_link")
        if after.version != before.version + 1 or _reserved_quantity(before.qty) - line.qty != _reserved_quantity(after.qty):
            reject("physical_line_bad_reduction")
        if (movement.organization_id != act.organization_id or movement.sku_code != line.sku_code
                or movement.warehouse != line.warehouse or movement.kind != "out" or movement.reason != "shipment"
                or movement.qty != line.qty or movement.doc_ref != f"physical-act:{act.id}"):
            reject("physical_movement_corrupt")
    return {"act_id": act.id, "source_key": act.source_key, "request_hash": act.request_hash,
            "digest": act.digest, "execution_mode": execution_mode, "snapshot": snap}


async def proved_chain(session, reservation, allocations, chains, *, verified_acts=None):
    from modules.wms.invoice_remainder import RemainderRelease
    from modules.wms.invoice_remainder import result as remainder_result
    from modules.wms.invoice_reservations import InvoiceReservationRelease, _release_result
    if verified_acts is None:
        acts = (await session.scalars(select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.document_id == reservation.document_id).order_by(PhysicalShipmentAct.id)
            .execution_options(populate_existing=True))).all()
        verified_acts = [await act_result(session, act) for act in acts]
    links = {}
    for result in verified_acts:
        for row in result["snapshot"]["lines"]:
            if row["after_id"] in links:
                reject("physical_chain_duplicate")
            links[row["after_id"]] = row
    releases = (await session.scalars(select(RemainderRelease).where(
        RemainderRelease.document_id == reservation.document_id))).all()
    for receipt in releases:
        for row in (await remainder_result(session, receipt))["snapshot"]["lines"]:
            if row["after_id"] in links:
                reject("physical_chain_duplicate")
            links[row["after_id"]] = row
    full_release = await session.scalar(select(InvoiceReservationRelease).where(
        InvoiceReservationRelease.document_id == reservation.document_id,
    ).execution_options(populate_existing=True))
    if full_release is not None:
        for row in (await _release_result(session, full_release, allocations))["snapshot"]["lines"]:
            if row["after_id"] in links:
                reject("physical_chain_duplicate")
            links[row["after_id"]] = row
    used, latest = set(), []
    for allocation in allocations:
        chain = chains[allocation["source"]]
        if not chain or chain[0].qty != _qty(allocation["qty"]):
            reject("unexplained_reservation_history")
        if any(r.organization_id != reservation.organization_id or r.source != allocation["source"]
               or r.sku_code != allocation["sku_code"] or r.warehouse != allocation["warehouse"] or r.version != n
               for n, r in enumerate(chain, 1)):
            reject("physical_chain_identity_corrupt")
        for before, after in zip(chain, chain[1:]):
            link = links.get(after.id)
            if not link or link["before_id"] != before.id or link["source"] != after.source:
                reject("unexplained_reservation_history")
            used.add(after.id)
        latest.append(chain[-1])
    if used != set(links):
        reject("physical_chain_orphan")
    return latest


async def physical_basis(session, org, reservation, allocations):
    """Require persisted reservation journal evidence; never accept client proof."""
    from modules.wms.routes import _physical_inventory_snapshot

    saved = reservation.snapshot.get("physical_basis")
    if not reservation.snapshot.get("evidence") or not isinstance(saved, dict):
        reject("persisted_physical_basis_missing")
    basis = {}
    for warehouse in sorted({r["warehouse"] for r in allocations}):
        recorded = saved.get(warehouse)
        if not isinstance(recorded, dict) or type(recorded.get("cutoff")) is not int or not isinstance(recorded.get("version"), str):
            reject("persisted_physical_basis_missing")
        historic = (await session.scalars(select(StockMovement).where(StockMovement.organization_id == org,
            StockMovement.warehouse == warehouse, StockMovement.id <= recorded["cutoff"],
            StockMovement.reason.not_in(["reserve", "release"])).order_by(StockMovement.id)
            .execution_options(populate_existing=True))).all()
        identity = [[r.id, r.sku_code, r.kind, format(r.qty, ".2f"), r.reason] for r in historic]
        encoded = json.dumps([org, warehouse, identity], ensure_ascii=False, separators=(",", ":"))
        if not historic or historic[-1].id != recorded["cutoff"] or hashlib.sha256(encoded.encode()).hexdigest() != recorded["version"]:
            reject("persisted_physical_basis_changed")
        qty, version, cutoff = await _physical_inventory_snapshot(session, org, warehouse, allow_negative=True)
        basis[warehouse] = {"quantities": {k: format(v, ".2f") for k, v in sorted(qty.items())},
                            "version": version, "cutoff": cutoff}
    return basis


def snapshot_warehouse_names(snapshot):
    """Return every warehouse name disclosed by a preview or verified act shape."""
    if not isinstance(snapshot, dict):
        reject("physical_snapshot_shape_invalid")
    before = snapshot.get("before")
    if before is None:
        before = snapshot.get("remaining")
    physical = snapshot.get("physical")
    lines = snapshot.get("lines")
    versions = before.get("versions") if isinstance(before, dict) else None
    if not isinstance(versions, list) or not isinstance(physical, dict) or not isinstance(lines, list):
        reject("physical_snapshot_shape_invalid")
    version_names = set()
    for row in versions:
        name = row.get("warehouse") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name.strip() or len(name) > 128:
            reject("physical_snapshot_shape_invalid")
        version_names.add(name)
    physical_names = set(physical)
    line_names = set()
    for row in lines:
        name = row.get("warehouse") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name.strip() or len(name) > 128:
            reject("physical_snapshot_shape_invalid")
        line_names.add(name)
    if not version_names or physical_names != version_names or not line_names.issubset(version_names):
        reject("physical_snapshot_warehouse_identity_invalid")
    return tuple(sorted(version_names))


def snapshot_warehouse_names_for_access(snapshot):
    """Reject malformed snapshots generically before authorization can disclose them."""
    try:
        return snapshot_warehouse_names(snapshot)
    except (HTTPException, KeyError, TypeError, ValueError):
        raise HTTPException(403, "Нет доступа к складским данным") from None


async def lock_warehouse_read_scope(
    session,
    core,
    user,
    organization_id,
    warehouse_names,
    *,
    required_permission=None,
    required_package=None,
    include_inactive=True,
    require_all=True,
):
    """Re-resolve current identity; lock names and exact can_read grants when disclosed."""
    from modules.wms.warehouse_access import (
        lock_warehouse_access_scope_for_names,
        resolve_warehouse_access_scope,
    )

    scope = await resolve_warehouse_access_scope(
        session,
        user,
        organization_id,
        core=core if required_permission is not None else None,
        required_permission=required_permission,
        required_package=required_package,
    )
    if scope is None:
        raise HTTPException(403, "Нет действующего права чтения складских данных")
    if (not isinstance(warehouse_names, (list, tuple))
            or any(not isinstance(name, str) or not name.strip() or len(name) > 128
                   for name in warehouse_names)):
        raise HTTPException(403, "Нет доступа к складским данным")
    names = tuple(warehouse_names)
    # Empty history still checks the current persisted identity and functional
    # permission above; it contains no warehouse rows whose grants need checking.
    if not names:
        return scope
    from modules.wms.origin_tracking import lock_warehouse_names

    await lock_warehouse_names(session, names)
    return await lock_warehouse_access_scope_for_names(
        session,
        scope,
        names,
        "read",
        require_all=require_all,
        include_inactive=include_inactive,
    )


async def _preview_snapshot(
    session, org, source, *, warehouse_access_scope, accounting_read_optional=False,
):
    from modules.wms.invoice_remainder import RemainderRelease
    from modules.wms.invoice_remainder import result as remainder_result
    from modules.wms.invoice_reservations import _reservation_identity
    from modules.wms.origin_tracking import lock_warehouse_names

    reservation_hint = await session.get(
        InvoiceReservation, source["document_id"], populate_existing=True,
    )
    if reservation_hint is None or reservation_hint.organization_id != org:
        reject("addressed_reservation_missing")
    hint_allocations = deepcopy(_reservation_identity(reservation_hint, org, source))
    hint_digest = reservation_hint.digest
    source_names = {row["warehouse"] for row in hint_allocations}
    if not source_names:
        reject("addressed_reservation_missing")
    if any(not isinstance(name, str) or not name.strip() or len(name) > 128 for name in source_names):
        reject("reservation_evidence_corrupt")
    await lock_warehouse_names(session, source_names)
    from modules.wms.warehouse_access import lock_warehouse_access_scope_for_names

    origin_scope = warehouse_access_scope
    if origin_scope is not None:
        narrowed_scope = await lock_warehouse_access_scope_for_names(
            session,
            origin_scope,
            tuple(sorted(source_names)),
            "read",
            require_all=not accounting_read_optional,
            include_inactive=True,
        )
        if accounting_read_optional and set(narrowed_scope.warehouse_names or ()) != source_names:
            origin_scope = None
        else:
            origin_scope = narrowed_scope
    reservation, allocations = await _locked_reservation(session, org, source)
    if reservation.digest != hint_digest or allocations != hint_allocations:
        reject("reservation_evidence_corrupt")
    latest, *_, before = await _remaining(session, reservation, allocations)
    native_parent = isinstance(reservation.snapshot, dict) and "origin_policy" in reservation.snapshot
    saved_policy = (frozen_origin_policy(reservation.snapshot["origin_policy"], source_names)
                    if native_parent else None)
    origin_arrivals, _ = (await _reserved_origin_arrival_dates(
        session, org, allocations, before, saved_policy,
        remaining_by_source={row.source: row.qty for row in latest},
    ) if origin_scope is not None else ({}, {}))
    physical = await physical_basis(session, org, reservation, allocations)
    availability = await invoice_availability(session, org, sorted({row["sku_code"] for row in allocations}))
    balances = {(row["sku_code"], row["warehouse"]): row for row in availability["rows"]}
    versions = {row.source: row for row in latest}
    receipt = await session.scalar(select(RemainderRelease).where(RemainderRelease.document_id == source["document_id"]))
    released = set()
    if receipt:
        released = {row["source"] for row in (await remainder_result(session, receipt))["snapshot"]["lines"]}
    lines = []
    origin_remaining = {
        row["source"]: row["slices"] for row in before.get("origin_remaining", [])
    }
    from modules.wms.stock_policy import policies, shortage
    policy = await policies(session, org, {row["warehouse"] for row in allocations})
    own = defaultdict(lambda: Decimal("0"))
    for allocation in allocations:
        own[(allocation["sku_code"], allocation["warehouse"])] += versions[allocation["source"]].qty
    modes = frozen_modes(reservation.execution_modes, {row["warehouse"] for row in allocations})
    for allocation in sorted(allocations, key=lambda row: (row["line_no"], row["warehouse"])):
        balance = balances.get((allocation["sku_code"], allocation["warehouse"]), {})
        remaining = versions[allocation["source"]].qty
        group_remaining = own[(allocation["sku_code"], allocation["warehouse"])]
        issue = shortage(allocation["sku_code"], allocation["warehouse"], group_remaining,
                         balance.get("physical"), balance.get("reserved", "0"),
                         own_reserved=own[(allocation["sku_code"], allocation["warehouse"])])
        blocked_stock = issue and (policy[allocation["warehouse"]] or balance.get("physical") is None
                                   or issue["reason"] == "reserved_by_other_documents")
        blocker = ("remainder_released" if allocation["source"] in released else
                   "fully_shipped" if remaining == 0 else "stock_shortage" if blocked_stock else None)
        origin_mode = (saved_policy[allocation["warehouse"]]["mode"]
                       if saved_policy is not None else "legacy")
        line = {"line_no": allocation["line_no"], "sku_code": allocation["sku_code"],
                "warehouse": allocation["warehouse"], "original_qty": format(_qty(allocation["qty"]), ".2f"),
                "remaining_qty": format(remaining, ".2f"),
                "execution_mode": "wms" if modes[allocation["warehouse"]] else "document",
                "physical": balance.get("physical"), "reserved": balance.get("reserved"),
                "free": balance.get("free"), "blocking_reason": blocker,
                "stock_issue": issue if blocker == "stock_shortage" else None,
                "prohibit_negative_stock": policy[allocation["warehouse"]]}
        if origin_scope is not None:
            line["origin_mode"] = origin_mode
        if origin_scope is not None and origin_mode == "receipt_bound_v1":
            slices = origin_remaining.get(allocation["source"])
            if not isinstance(slices, list) or (not slices and remaining > 0):
                reject("reservation_origin_allocation_corrupt")
            line["reserved_origin_slices"] = [
                {**item, "arrival_date": origin_arrivals[item["source_movement_id"]]}
                for item in slices
            ]
        lines.append(line)
    result = {"reservation_digest": reservation.digest, "remaining_digest": _digest(before),
              "physical_digest": _digest(physical), "remaining": before, "physical": physical,
              "identity": {"organization_id": org, "document_id": source["document_id"],
                           "document_version": source["version"], "content_sha256": source["content_sha256"]},
              "lines": lines}
    if saved_policy is not None and origin_scope is not None:
        result["origin_policy"] = origin_policy_payload(saved_policy)
    return result


async def _reserved_origin_arrival_dates(
    session, org, allocations, before, saved_policy, *, remaining_by_source=None,
):
    """Read arrival dates and return admissions for source slices still reserved."""
    if saved_policy is None:
        if before.get("origin_remaining"):
            reject("reservation_origin_policy_corrupt")
        return {}, {}

    by_movement = {}
    for allocation in allocations:
        policy = saved_policy.get(allocation["warehouse"])
        if not isinstance(policy, dict):
            reject("reservation_origin_policy_corrupt")
        if policy.get("mode") != "receipt_bound_v1":
            continue
        source = allocation["source"]
        slices = next((row.get("slices") for row in before.get("origin_remaining", [])
                       if row.get("source") == source), None)
        if (not isinstance(slices, list)
                or (not slices and (remaining_by_source or {}).get(source, Decimal("0")) > 0)):
            reject("reservation_origin_allocation_corrupt")
        from modules.wms.origin_tracking import validate_receipt_origin

        for item in slices:
            movement_id = item.get("source_movement_id")
            receipt_line_id = item.get("receipt_line_id")
            if type(movement_id) is not int or type(receipt_line_id) is not int:
                reject("reservation_origin_allocation_corrupt")
            expected = (policy["warehouse_id"], allocation["warehouse"],
                        allocation["sku_code"], receipt_line_id)
            previous = by_movement.get(movement_id)
            if previous is not None and previous != expected:
                reject("reservation_origin_allocation_corrupt")
            by_movement[movement_id] = expected

            await validate_receipt_origin(
                session, organization_id=org, warehouse_id=policy["warehouse_id"],
                warehouse=allocation["warehouse"], sku_code=allocation["sku_code"],
                source_movement_id=movement_id, receipt_line_id=receipt_line_id,
            )

    if not by_movement:
        return {}, {}

    from sqlalchemy import text

    from modules.wms.models import Receipt, ReceiptLine
    from modules.wms.primary_receipts import PrimaryReceiptBinding, PrimaryReceiptCommand

    line_ids = sorted({row[3] for row in by_movement.values()})
    return_admission_schema = False
    if session.get_bind().dialect.name == "postgresql":
        return_admission_schema = await session.scalar(text(
            "SELECT to_regclass('wms.shipment_return_stock_admission') IS NOT NULL "
            "AND to_regclass('wms.shipment_return_stock_admission_line') IS NOT NULL"
        )) is True
    if return_admission_schema:
        from modules.wms.return_admission import (
            ShipmentReturnStockAdmission,
            ShipmentReturnStockAdmissionLine,
        )

        result = (await session.execute(
            select(
                ReceiptLine.id, Receipt.source,
                PrimaryReceiptBinding.organization_id, PrimaryReceiptBinding.command, PrimaryReceiptBinding.line_bindings,
                ShipmentReturnStockAdmission.id, ShipmentReturnStockAdmission.organization_id,
                ShipmentReturnStockAdmission.admitted_on, ShipmentReturnStockAdmission.warehouse_id,
                ShipmentReturnStockAdmission.warehouse,
            )
            .join(Receipt, Receipt.id == ReceiptLine.receipt_id)
            .outerjoin(PrimaryReceiptBinding, PrimaryReceiptBinding.receipt_id == Receipt.id)
            .outerjoin(ShipmentReturnStockAdmissionLine,
                       ShipmentReturnStockAdmissionLine.receipt_line_id == ReceiptLine.id)
            .outerjoin(ShipmentReturnStockAdmission,
                       ShipmentReturnStockAdmission.id == ShipmentReturnStockAdmissionLine.admission_id)
            .where(ReceiptLine.id.in_(line_ids), Receipt.organization_id == org)
            .execution_options(populate_existing=True)
        )).all()
        commands = {line_id: {
            "receipt_source": receipt_source,
            "binding_org": binding_org,
            "command": command,
            "bindings": bindings,
            "admission_id": admission_id,
            "admission_org": admission_org,
            "admitted_on": admitted_on,
            "admission_warehouse_id": admission_warehouse_id,
            "admission_warehouse": admission_warehouse,
        } for (line_id, receipt_source, binding_org, command, bindings, admission_id, admission_org,
               admitted_on, admission_warehouse_id, admission_warehouse) in result}
    else:
        result = (await session.execute(
            select(ReceiptLine.id, Receipt.source, PrimaryReceiptBinding.organization_id,
                   PrimaryReceiptBinding.command, PrimaryReceiptBinding.line_bindings)
            .join(Receipt, Receipt.id == ReceiptLine.receipt_id)
            .join(PrimaryReceiptBinding, PrimaryReceiptBinding.receipt_id == Receipt.id)
            .where(ReceiptLine.id.in_(line_ids), Receipt.organization_id == org,
                   PrimaryReceiptBinding.organization_id == org)
            .execution_options(populate_existing=True)
        )).all()
        commands = {line_id: {
            "receipt_source": receipt_source, "binding_org": binding_org,
            "command": command, "bindings": bindings,
        } for line_id, receipt_source, binding_org, command, bindings in result}
    if len(commands) != len(line_ids):
        reject("receipt_origin_arrival_source_missing")

    arrivals = {}
    return_dates = {}
    for movement_id, row in by_movement.items():
        warehouse_id, warehouse, sku_code, line_id = row
        source_data = commands[line_id]
        if source_data["receipt_source"] == "customer_return":
            admitted_on = source_data["admitted_on"]
            if (type(source_data["admission_id"]) is not int
                    or source_data["admission_org"] != org
                    or not isinstance(admitted_on, date)
                    or source_data["admission_warehouse_id"] != warehouse_id
                    or source_data["admission_warehouse"] != warehouse):
                reject("return_origin_arrival_source_invalid")
            arrivals[movement_id] = admitted_on.isoformat()
            return_dates[movement_id] = admitted_on
            continue
        if source_data["receipt_source"] != "procurement":
            reject("receipt_origin_arrival_source_invalid")
        if source_data["binding_org"] != org:
            reject("receipt_origin_arrival_source_missing")
        command_payload, line_bindings = source_data["command"], source_data["bindings"]
        try:
            command = PrimaryReceiptCommand.model_validate(command_payload)
        except (TypeError, ValueError, ValidationError):
            reject("receipt_origin_arrival_source_invalid")
        if ((command.warehouse_id is not None and command.warehouse_id != warehouse_id)
                or command.warehouse != warehouse):
            reject("receipt_origin_arrival_source_invalid")
        bound_lines = [item for item in line_bindings if isinstance(item, dict)
                       and item.get("receipt_line_id") == line_id and item.get("sku_code") == sku_code]
        if len(bound_lines) != 1 or type(bound_lines[0].get("position")) is not int:
            reject("receipt_origin_arrival_source_invalid")
        command_lines = [item for item in command.lines
                         if item.position == bound_lines[0]["position"] and item.sku_code == sku_code]
        try:
            bound_quantity = Decimal(str(bound_lines[0].get("quantity")))
        except (InvalidOperation, TypeError, ValueError):
            reject("receipt_origin_arrival_source_invalid")
        if (len(command_lines) != 1 or not bound_quantity.is_finite()
                or bound_quantity != command_lines[0].quantity):
            reject("receipt_origin_arrival_source_invalid")
        # The date is optional only for historical accepted receipts. A partial
        # shipment spanning several origins will fail closed if its order is unknown.
        arrivals[movement_id] = command.arrival_date.isoformat() if command.arrival_date else None
    return arrivals, return_dates


def _fifo_origin_slices(slices, quantity, arrival_dates):
    """Allocate a partial quantity over only the currently reserved origins."""
    quantity = _qty(quantity)
    ordered = canonical_slices(slices, sum((Decimal(row["qty"]) for row in slices), Decimal("0")))
    total = sum((Decimal(row["qty"]) for row in ordered), Decimal("0"))
    if quantity <= 0 or quantity > total:
        reject("physical_line_origin_exceeds_reservation")
    if quantity == total:
        return ordered
    if len(ordered) == 1:
        return [{**ordered[0], "qty": format(quantity, ".2f")}]
    if any(arrival_dates.get(row["source_movement_id"]) is None for row in ordered):
        reject("physical_line_origin_arrival_date_ambiguous")

    remaining = quantity
    selected = []
    for row in sorted(ordered, key=lambda item: (
        arrival_dates[item["source_movement_id"]], item["source_movement_id"],
    )):
        take = min(Decimal(row["qty"]), remaining)
        if take > 0:
            selected.append({**row, "qty": format(take, ".2f")})
            remaining -= take
        if remaining == 0:
            break
    if remaining != 0:
        reject("physical_line_origin_exceeds_reservation")
    return canonical_slices(sorted(selected, key=lambda item: item["source_movement_id"]), quantity)


async def preview(session, org, source, *, warehouse_access_scope):
    """WMS preview is scoped to current read access for the complete snapshot."""
    if warehouse_access_scope is None:
        raise HTTPException(403, "Для предпросмотра WMS требуется право чтения склада")
    return await _preview_snapshot(
        session, org, source, warehouse_access_scope=warehouse_access_scope,
    )


async def _lock_shipment_installation(session, org):
    """Caller has established Organization serialization before this lock."""
    organization = await session.scalar(
        select(Organization).where(Organization.id == org).with_for_update()
        .execution_options(populate_existing=True)
    )
    transaction, nested = _transaction_marker(session)
    if transaction is None:
        raise HTTPException(409, "Shipment installation context requires an active transaction")
    installation = await session.scalar(
        select(PlatformInstallation).where(PlatformInstallation.id == 1)
        .with_for_update(read=True).execution_options(populate_existing=True)
    )
    if (installation is None or organization is None or installation.organization_id != org
            or type(installation.revision) is not int or installation.revision <= 0
            or not isinstance(installation.organization_unp, str)
            or installation.organization_unp != organization.unp
            or not isinstance(installation.request_id, str) or not installation.request_id.strip()):
        raise HTTPException(409, "Shipment installation context is unavailable")
    session.info[_INSTALLATION_LOCK_MARKER] = (
        transaction, nested, org, installation.revision, installation.request_id,
        installation.organization_unp, installation.organization_id,
    )
    return installation


def _shipment_execution_context(installation, user_id):
    # The caller resolves an active persisted User after Organization,
    # Installation and source locks. WMS preview additionally requires Employee.
    if type(user_id) is not int or user_id <= 0:
        raise HTTPException(403, "Verified shipment principal is required")
    return ShipmentExecutionContext(
        version=2,
        expected_principal=f"app_user:{user_id}",
        installation_revision=installation.revision,
        installation_request_id=installation.request_id,
        organization_unp=installation.organization_unp,
    )


def _require_current_shipment_context(data, installation, user_id):
    expected = _shipment_execution_context(installation, user_id)
    if data.execution_context is None or data.execution_context != expected:
        reject("physical_shipment_command_context_changed")


def _require_installation_context(data, installation):
    context = data.execution_context
    if context is None:
        reject("physical_shipment_command_context_required")
    if (context.installation_revision != installation.revision
            or context.installation_request_id != installation.request_id
            or context.organization_unp != installation.organization_unp):
        reject("physical_shipment_command_context_changed")


async def _locked_user_id(session, user):
    """Return current persisted principal after invoice/organization locks."""
    from core.domain.models import User

    subject = getattr(user, "keycloak_user_id", None)
    if subject is not None:
        if not isinstance(subject, str) or not subject:
            raise HTTPException(403, "Verified shipment principal is required")
        predicate = User.keycloak_user_id == subject
    else:
        from config.settings import get_settings

        username = getattr(user, "username", None)
        if (get_settings().auth_mode != "dev" or not isinstance(username, str)
                or not username.strip()):
            raise HTTPException(403, "Verified shipment principal is required")
        predicate = User.username == username
    persisted = await session.scalar(
        select(User).where(predicate).with_for_update().execution_options(populate_existing=True)
    )
    if persisted is None or persisted.status != "active":
        raise HTTPException(403, "Verified shipment principal is required")
    return persisted.id


async def preview_document_accounting(session, org, source, *, warehouse_access_scope=None):
    """Document-mode preview for the existing accountant/chief ACL.

    Without complete current WEA read grants, retain the established read-only
    response. A complete read scope may add the reserved-origin projection.
    """
    return await _preview_snapshot(
        session, org, source, warehouse_access_scope=warehouse_access_scope,
        accounting_read_optional=True,
    )


async def lookup(session, org, document_id, key):
    """Return an organization-scoped key hint; callers authorize before checking document identity."""
    return await session.scalar(select(PhysicalShipmentAct).where(PhysicalShipmentAct.organization_id == org,
        PhysicalShipmentAct.source_key == str(key)).execution_options(populate_existing=True))


async def _read_only_source_claim(session, org, document_id, identity):
    """Read-verify the historical invoice claim without Sales lock/DML helpers."""
    from modules.sales.accounting_ownership import DealOwnership
    from modules.sales.documents import digest
    from modules.sales.invoice_issuance import (
        InvoiceIssuanceReceipt,
        effective_reservation_digest,
        receipt_anchor,
        verified_receipt_values,
    )
    from modules.sales.models import DealDocument

    claim = (await session.execute(
        select(DealDocument, DealOwnership.organization_id)
        .join(DealOwnership, DealOwnership.deal_id == DealDocument.deal_id)
        .where(DealDocument.id == document_id)
        .execution_options(populate_existing=True)
    )).one_or_none()
    if claim is None:
        reject("physical_act_original_changed")
    row, owner_org = claim
    if (row.kind != "invoice" or row.version != identity.expected_version
            or owner_org != org
            or not isinstance(row.content_sha256, str)
            or row.content_sha256 != identity.expected_content_sha256
            or not isinstance(row.original_html, str) or not row.original_html
            or digest(row.original_html) != identity.expected_content_sha256
            or not row.issued_at
            or row.status not in {"posted", "paid", "cancelled", "issued"}
            or row.reserve_status not in {"reserved", "released"}):
        reject("physical_act_original_changed")
    receipt = await session.get(
        InvoiceIssuanceReceipt, document_id, populate_existing=True,
    )
    try:
        verified_receipt = verified_receipt_values(row, org, receipt)
        if row.status == "issued" and verified_receipt is None:
            reject("physical_act_original_changed")
        reservation_digest = None
        if receipt is not None:
            reservation_digest = await effective_reservation_digest(session, row, verified_receipt)
            if not reservation_digest:
                reject("physical_act_original_changed")
        source_snapshot = row.snapshot_json
        items = source_snapshot.get("items") if isinstance(source_snapshot, dict) else None
        if not isinstance(items, list) or not items:
            reject("physical_act_original_changed")
        quantities, stock_lines = {}, []
        for line_no, item in enumerate(items, 1):
            if not isinstance(item, dict):
                reject("physical_act_original_changed")
            sku = item.get("sku_code")
            if sku is None:
                continue
            raw = item.get("qty")
            if isinstance(raw, (bool, float)) or not isinstance(sku, str) or not sku.strip() or len(sku) > 64:
                reject("physical_act_original_changed")
            try:
                quantity = Decimal(str(raw))
            except (InvalidOperation, ValueError):
                reject("physical_act_original_changed")
            if (not quantity.is_finite() or quantity <= 0 or quantity >= Decimal("1000000000000")
                    or quantity != quantity.quantize(Decimal("0.01"))):
                reject("physical_act_original_changed")
            quantities[sku] = quantities.get(sku, Decimal("0")) + quantity
            stock_lines.append({"line_no": line_no, "sku_code": sku, "qty": format(quantity, ".2f")})
        if not quantities:
            reject("physical_act_original_changed")
    except HTTPException:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
        reject("physical_act_original_changed")
    return {
        "document_id": row.id,
        "deal_id": row.deal_id,
        "organization_id": org,
        "version": row.version,
        "content_sha256": row.content_sha256,
        "document_status": row.status,
        "reserve_mode": row.reserve_mode,
        "reserve_status": row.reserve_status,
        "superseded_by_id": row.superseded_by_id,
        **({"issuance_receipt": receipt_anchor(verified_receipt),
           "reservation_digest": reservation_digest} if verified_receipt else {}),
        "lines": stock_lines,
        "quantities": {sku: format(quantity, ".2f") for sku, quantity in sorted(quantities.items())},
        "fulfillment_allowed": (
            row.status in {"posted", "paid"}
            or (row.status == "issued" and verified_receipt is not None)
        ) and row.reserve_status == "reserved" and row.superseded_by_id is None,
    }


async def _read_only_original_claim(session, org, act):
    """Validate the immutable invoice source without Sales mutation/locking helpers."""
    identity = ShipmentIdentity(expected_version=act.document_version,
                                expected_content_sha256=act.content_sha256)
    await _read_only_source_claim(session, org, act.document_id, identity)


def _exact_replay_hash(existing, org, source, data, execution_mode):
    if _act_execution_mode(existing) != execution_mode:
        reject("physical_request_endpoint_origin_conflict")
    if not isinstance(existing.snapshot, dict):
        reject("physical_act_digest_corrupt")
    if "origin_policy" in existing.snapshot:
        try:
            saved_policy = frozen_origin_policy(
                existing.snapshot["origin_policy"],
                {row["name"] for row in existing.snapshot["origin_policy"]["warehouses"]},
            )
        except (KeyError, TypeError, ValueError):
            reject("physical_act_origin_command_corrupt")
        return _digest(_shipment_command(org, source, data, saved_policy, execution_mode))
    return _digest({
        "organization_id": org, "document_id": source["document_id"],
        "data": _shipment_request_data(data),
    })


async def _reconcile_request_hash(session, org, source, data, execution_mode):
    """Build the exact would-be act hash from read-only persisted policy facts."""
    from modules.wms.invoice_reservations import _reservation_identity

    reservation = await session.get(
        InvoiceReservation, source["document_id"], populate_existing=True,
    )
    if reservation is None or reservation.organization_id != org:
        reject("addressed_reservation_missing")
    allocations = _reservation_identity(reservation, org, source)
    names = {row["warehouse"] for row in allocations}
    if "origin_policy" in reservation.snapshot:
        try:
            saved_policy = frozen_origin_policy(reservation.snapshot["origin_policy"], names)
        except (KeyError, TypeError, ValueError):
            reject("reservation_origin_policy_corrupt")
        current_policy = await current_origin_policy(session, org, names, lock_rows=False)
        if current_policy != saved_policy:
            reject("reservation_origin_policy_changed")
        return _digest(_shipment_command(org, source, data, saved_policy, execution_mode))
    current_policy = await current_origin_policy(session, org, names, lock_rows=False)
    if any(row["mode"] == "receipt_bound_v1" for row in current_policy.values()):
        reject("legacy_reservation_origin_policy_changed")
    return _digest({
        "organization_id": org, "document_id": source["document_id"],
        "data": _shipment_request_data(data),
    })


@dataclass(slots=True)
class _CargoBasis:
    reservation: InvoiceReservation
    allocations: list[dict]
    origin_policy: dict[str, dict] | None
    tasks: list[Task]
    remaining: dict
    physical: dict
    lines: list[tuple[dict, ReservationVersion, Decimal, list[dict] | None]]


async def _locked_shipment_cargo(
    session, org, source, data, execution_mode, warehouse_access_scope, selected_names,
) -> _CargoBasis:
    """Prove the exact cargo while holding the same locks as physical release."""
    from modules.wms.invoice_reservations import _reservation_identity
    from modules.wms.warehouse_access import lock_warehouse_access_scope_for_names

    reservation_hint = await session.get(InvoiceReservation, source["document_id"], populate_existing=True)
    if reservation_hint is None or reservation_hint.organization_id != org:
        reject("addressed_reservation_missing")
    allocations_hint = _reservation_identity(reservation_hint, org, source)
    native_parent = "origin_policy" in reservation_hint.snapshot
    if native_parent:
        saved_policy = frozen_origin_policy(
            reservation_hint.snapshot["origin_policy"],
            {row["warehouse"] for row in allocations_hint},
        )
        warehouse_names = set(saved_policy)
    else:
        saved_policy = None
        warehouse_names = {row["warehouse"] for row in allocations_hint}
    # New issue can disclose the complete reservation snapshot and consume only
    # the selected warehouses. Require current read for every disclosed warehouse
    # and a separate ship grant for each selected warehouse before stock access.
    await lock_warehouse_names(session, warehouse_names)
    if execution_mode == "wms":
        await lock_warehouse_access_scope_for_names(
            session, warehouse_access_scope, tuple(sorted(warehouse_names)), "read",
            require_all=True, include_inactive=True,
        )
    await lock_warehouse_access_scope_for_names(
        session, warehouse_access_scope, selected_names, "ship", require_all=True,
    )
    if (not source.get("fulfillment_allowed") or source["version"] != data.expected_version
            or source["content_sha256"] != data.expected_content_sha256):
        reject("physical_fulfillment_not_allowed")
    if data.operation_date > datetime.now(ZoneInfo("Europe/Minsk")).date():
        reject("physical_actor_or_date_invalid")
    current_policy = await current_origin_policy(session, org, warehouse_names)
    if native_parent:
        if current_policy != saved_policy:
            reject("reservation_origin_policy_changed")
    elif any(row["mode"] == "receipt_bound_v1" for row in current_policy.values()):
        reject("legacy_reservation_origin_policy_changed")
    reservation, allocations = await _locked_reservation(session, org, source)
    if _batch_execution_mode(reservation, allocations, data) != execution_mode:
        reject("shipment_batch_wrong_execution_mode")
    if native_parent:
        await prove_origin_scopes(session, org, allocations, saved_policy)
    latest, state, tasks, _, before = await _remaining(session, reservation, allocations)
    physical = await physical_basis(session, org, reservation, allocations)
    if (data.expected_reservation_digest != reservation.digest or data.expected_remaining_digest != _digest(before)
            or data.expected_physical_digest != _digest(physical)):
        reject("physical_basis_changed")
    available = {(a["line_no"], a["warehouse"]): (a, r) for a, r in zip(allocations, latest, strict=True)}
    origin_left = {}
    if native_parent:
        origin_left = {
            row["source"]: {
                item["source_movement_id"]: {
                    "receipt_line_id": item["receipt_line_id"], "qty": Decimal(item["qty"]),
                }
                for item in row["slices"]
            }
            for row in before.get("origin_remaining", [])
        }
    origin_remaining_by_source = {
        row["source"]: row["slices"] for row in before.get("origin_remaining", [])
    }
    origin_arrivals, return_dates = await _reserved_origin_arrival_dates(
        session, org, allocations, before, saved_policy,
        remaining_by_source={row.source: row.qty for row in latest},
    )
    chosen, seen, totals = [], set(), defaultdict(lambda: Decimal("0"))
    for item in data.lines:
        key = (item.line_no, item.warehouse)
        if key in seen or key not in available:
            reject("physical_line_unknown_or_duplicate")
        seen.add(key)
        allocation, prior = available[key]
        qty = _qty(item.qty)
        if qty > prior.qty:
            reject("physical_quantity_exceeds_reserve")
        origin_slices = None
        strict_origin = native_parent and saved_policy[item.warehouse]["mode"] == "receipt_bound_v1"
        supplied_origins = "origin_slices" in item.model_fields_set
        if strict_origin:
            if not supplied_origins or item.origin_slices is None:
                reject("physical_line_origin_required")
            origin_slices = canonical_slices(item.origin_slices, qty)
            expected_slices = _fifo_origin_slices(
                origin_remaining_by_source.get(allocation["source"], []), qty, origin_arrivals,
            )
            if origin_slices != expected_slices:
                reject("physical_line_origin_fifo_mismatch")
            remaining_origins = origin_left.get(allocation["source"], {})
            for origin in origin_slices:
                admitted_on = return_dates.get(origin["source_movement_id"])
                if admitted_on is not None and data.operation_date < admitted_on:
                    reject("physical_return_origin_before_admission")
                current = remaining_origins.get(origin["source_movement_id"])
                if (current is None or current["receipt_line_id"] != origin["receipt_line_id"]
                        or Decimal(origin["qty"]) > current["qty"]):
                    reject("physical_line_origin_exceeds_reservation")
                current["qty"] -= Decimal(origin["qty"])
        elif supplied_origins:
            reject("legacy_physical_line_cannot_choose_origins")
        chosen.append((allocation, prior, qty, origin_slices))
        totals[(allocation["sku_code"], item.warehouse)] += qty
    availability = await invoice_availability(session, org, [r[0]["sku_code"] for r in chosen])
    from modules.wms.stock_policy import check, policies
    policy = await policies(session, org, {key[1] for key in totals})
    balances = {(r["sku_code"], r["warehouse"]): r for r in availability["rows"]}
    own = defaultdict(lambda: Decimal("0"))
    for allocation, remaining in zip(allocations, latest, strict=True):
        own[(allocation["sku_code"], allocation["warehouse"])] += remaining.qty
    for (sku, warehouse), qty in totals.items():
        row = balances.get((sku, warehouse), {})
        check(sku, warehouse, qty, row.get("physical"), row.get("reserved", "0"),
              policy[warehouse], own_reserved=own[(sku, warehouse)])
    return _CargoBasis(
        reservation=reservation, allocations=allocations, origin_policy=saved_policy,
        tasks=tasks, remaining=before, physical=physical, lines=chosen,
    )


async def create(
    session, org, source, data, actor, execution_mode="wms", *,
    warehouse_access_scope, installation_context=None, core=None,
):
    """Internal authorized facade; caller supplies a current exact warehouse scope.

    Fresh source_changed is caller's responsibility.
    """
    if execution_mode not in {"wms", "document"}:
        reject("physical_execution_mode_invalid")
    data = ShipmentInput.model_validate(data)
    from modules.wms.warehouse_access import (
        lock_warehouse_access_scope_for_names,
        validate_warehouse_access_scope,
    )

    selected_names = tuple(sorted({line.warehouse for line in data.lines}))
    if not selected_names:
        raise HTTPException(422, "Выберите склад для физической отгрузки")
    existing = await lookup(session, org, source["document_id"], data.source_key)
    if existing:
        # An exact retry returns the immutable historic act. Do not inspect
        # current stock, active warehouse state, or reissue the movement. WMS
        # callers still need current read grants for every disclosed warehouse.
        if warehouse_access_scope is None:
            raise HTTPException(403, "Для чтения складского акта требуется право чтения склада")
        validate_warehouse_access_scope(session, org, warehouse_access_scope)
        names = snapshot_warehouse_names_for_access(existing.snapshot)
        await lock_warehouse_names(session, names)
        await lock_warehouse_access_scope_for_names(
            session,
            warehouse_access_scope,
            names,
            "read",
            require_all=True,
            include_inactive=True,
        )
        if existing.document_id != source["document_id"]:
            reject("physical_request_conflict")
        # Check request identity only after current read grants, so a mismatch
        # cannot reveal whether another warehouse is present in the act.
        await _read_only_original_claim(session, org, existing)
        request_hash = _exact_replay_hash(existing, org, source, data, execution_mode)
        if existing.request_hash != request_hash:
            reject("physical_request_conflict")
        await _check_waybill_replay(session, existing, data)
        result = await act_result(session, existing)
        if snapshot_warehouse_names(result["snapshot"]) != names:
            reject("physical_snapshot_warehouse_identity_invalid")
        return result

    if data.execution_context is None:
        reject("physical_shipment_command_context_required")

    if installation_context is None:
        reject("physical_shipment_installation_context_required")

    _require_prelocked_installation(session, org, installation_context)
    _require_installation_context(data, installation_context)

    if warehouse_access_scope is None:
        raise HTTPException(403, "Для новой отгрузки требуется право на выбранный склад")
    validate_warehouse_access_scope(session, org, warehouse_access_scope)
    _require_current_shipment_context(
        data, installation_context, getattr(warehouse_access_scope, "_user_id", None),
    )

    if not actor or len(actor) > 200:
        reject("physical_actor_or_date_invalid")
    cargo = await _locked_shipment_cargo(
        session, org, source, data, execution_mode, warehouse_access_scope, selected_names,
    )
    from modules.sales.crm_deal_rules import require_shipment_deal_rules

    await require_shipment_deal_rules(session, core, org, source)
    if data.electronic_waybill is not None:
        from modules.wms.electronic_waybills import validate_electronic_issue

        await validate_electronic_issue(session, org, source, data, cargo, execution_mode)
    else:
        await _validate_paper_waybill_for_issue(session, org, source, data, cargo, execution_mode)
    reservation = cargo.reservation
    saved_policy = cargo.origin_policy
    native_parent = saved_policy is not None
    request_hash = (_digest(_shipment_command(org, source, data, saved_policy, execution_mode))
                    if native_parent else _digest({
                        "organization_id": org, "document_id": source["document_id"],
                        "data": _shipment_request_data(data),
                    }))
    act = PhysicalShipmentAct(organization_id=org, document_id=source["document_id"], document_version=source["version"],
        content_sha256=source["content_sha256"], reservation_digest=reservation.digest, source_key=str(data.source_key),
        request_hash=request_hash, operation_date=data.operation_date, actor=actor)
    # Insert a complete immutable header once; allocate IDs for linked rows first.
    rows, snapshot_rows = [], []
    for allocation, prior, qty, origin_slices in sorted(cargo.lines, key=lambda x: x[0]["source"]):
        after = ReservationVersion(organization_id=org, source=prior.source, version=prior.version + 1,
            sku_code=prior.sku_code, warehouse=prior.warehouse, qty=prior.qty-qty, evidence=data.evidence, actor=actor)
        movement = StockMovement(organization_id=org, sku_code=prior.sku_code, warehouse=prior.warehouse,
            kind="out", qty=qty, reason="shipment",
            doc_ref=f"native-origin-pending:{data.source_key}" if native_parent else "")
        session.add_all([after, movement])
        await session.flush()
        row = dict(source=prior.source, line_no=allocation["line_no"], sku_code=prior.sku_code,
            warehouse=prior.warehouse, qty=format(qty, ".2f"), before_id=prior.id, after_id=after.id, movement_id=movement.id)
        rows.append(row)
        snapshot_row = dict(row)
        if native_parent and saved_policy[prior.warehouse]["mode"] == "receipt_bound_v1":
            snapshot_row.update(
                warehouse_id=saved_policy[prior.warehouse]["warehouse_id"],
                origin_slices=origin_slices,
            )
        snapshot_rows.append(snapshot_row)
    act.snapshot = {k: getattr(act, k) for k in ("organization_id", "document_id", "document_version", "content_sha256",
        "reservation_digest", "source_key", "request_hash", "actor")}
    act.snapshot.update(operation_date=data.operation_date.isoformat(), evidence=data.evidence, kind="internal_physical_shipment",
        execution_mode=execution_mode, before=cargo.remaining, physical=cargo.physical, lines=snapshot_rows)
    if native_parent:
        act.snapshot["origin_policy"] = origin_policy_payload(saved_policy)
        act.snapshot["command"] = _shipment_command(org, source, data, saved_policy, execution_mode)
        act.snapshot["command_digest"] = request_hash
    act.digest = _digest(act.snapshot)
    session.add(act)
    await session.flush()
    for row in rows:
        movement = await session.get(StockMovement, row["movement_id"])
        movement.doc_ref = f"physical-act:{act.id}"
        await session.flush([movement])
        session.add(PhysicalShipmentLine(act_id=act.id, **row))
    await session.flush()
    # Original event quantities/pick quantities remain identity, not balances.
    updated = await proved_chain(session, reservation, cargo.allocations, await version_chains(session, cargo.allocations))
    balances = defaultdict(lambda: Decimal("0"))
    for row in updated:
        balances[(row.sku_code, row.warehouse)] += row.qty
    for task in cargo.tasks:
        if balances[(task.sku_code, task.warehouse)] == 0:
            task.status, task.done_at = "done", datetime.now(timezone.utc).replace(tzinfo=None)
    await session.flush()
    result = await act_result(session, act)
    return result


async def version_chains(session, allocations):
    rows = (await session.scalars(select(ReservationVersion).where(ReservationVersion.source.in_([a["source"] for a in allocations]))
        .order_by(ReservationVersion.source, ReservationVersion.version).execution_options(populate_existing=True))).all()
    chains = defaultdict(list)
    for row in rows:
        chains[row.source].append(row)
    return chains


async def guard_free(session, org, decreases, doc_refs=()):
    """Whole-operation NET decreases only, under the caller's organization lock."""
    if any(ref and (ref.startswith(("invoice:", "sales:document:", "physical-act:", "PICK-"))) for ref in doc_refs):
        reject("invoice_stock_requires_physical_workflow")
    needed = {key: qty for key, qty in decreases.items() if qty > 0}
    if not needed:
        return
    result = await invoice_availability(session, org, [key[0] for key in needed])
    rows = {(r["sku_code"], r["warehouse"]): r for r in result["rows"]}
    from modules.wms.stock_policy import check, policies
    policy = await policies(session, org, {key[1] for key in needed})
    for key, qty in needed.items():
        row = rows.get(key, {})
        check(key[0], key[1], _qty(qty), row.get("physical"), row.get("reserved", "0"), policy[key[1]])


router = APIRouter()

_INSTALLATION_LOCK_MARKER = "wms.invoice_shipment.installation_lock"


def _transaction_marker(session):
    return session.get_transaction(), session.get_nested_transaction()


def _locked_installation_marker(session):
    marker = session.info.get(_INSTALLATION_LOCK_MARKER)
    transaction, nested = _transaction_marker(session)
    if (transaction is None or not isinstance(marker, tuple) or len(marker) != 7
            or marker[0] is not transaction or marker[1] is not nested):
        return None
    return marker


def _require_prelocked_installation(session, org, installation):
    if not isinstance(installation, PlatformInstallation) or installation.id != 1:
        reject("physical_shipment_installation_lock_required")
    marker = _locked_installation_marker(session)
    if (marker is None or marker[2] != org or marker[3] != installation.revision
            or marker[4] != installation.request_id or marker[5] != installation.organization_unp
            or marker[6] != installation.organization_id):
        reject("physical_shipment_installation_lock_required")


async def source_facts(session, core, org, document, identity, operation):
    """Read/lock Sales facts for issue; the fulfillment branch may UPDATE Deal to serialize.

    Callers must already hold Organization then shared Installation locks. They
    must finish fresh authorization/context checks before commit and rollback
    the caller-owned transaction on any later failure. HTTP routes below do so
    in their exception handlers; non-route callers own the same rollback duty.
    The historical branch is SELECT-only and does not use the Sales lock helper.
    """
    if operation == "historical_claim":
        await _read_only_source_claim(session, org, document, identity)
        return {"document_id": document, "version": identity.expected_version,
                "content_sha256": identity.expected_content_sha256,
                "fulfillment_allowed": False, "operation": "historical_claim"}
    if operation == "fulfill":
        marker = _locked_installation_marker(session)
        if marker is None or marker[2] != org:
            reject("physical_shipment_installation_lock_required")
    try:
        return await core.services.sales_source.invoice_shipping_source(session, document, organization_id=org,
            expected_version=identity.expected_version, expected_content_sha256=identity.expected_content_sha256, operation=operation)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/organizations/{org}/invoices/{document}/physical-shipments/preview")
async def preview_route(org: int, document: int, data: ShipmentIdentity, session=Depends(get_session),
                        core: Core = Depends(get_core), user=Depends(require_permission("wms.count"))):
    await core.services.accounting.source_member(session, org, user)
    installation = await _lock_shipment_installation(session, org)
    facts = await source_facts(session, core, org, document, data, "fulfill")
    from modules.wms.warehouse_access import resolve_warehouse_access_scope

    scope = await resolve_warehouse_access_scope(
        session, user, org, core=core, required_permission="wms.count",
    )
    if scope is None:
        raise HTTPException(403, "Нет действующего права чтения складских данных")
    result = await preview(session, org, facts, warehouse_access_scope=scope)
    result["execution_context"] = _shipment_execution_context(
        installation, getattr(scope, "_user_id", None),
    ).model_dump(mode="json")
    return result


async def _document_shipment_member(core, session, org, user):
    accounting = getattr(core.services, "accounting", None)
    authorize = getattr(accounting, "document_shipment_member", None)
    if not callable(authorize):
        raise HTTPException(503, "Accounting document shipment access is unavailable")
    return await authorize(session, org, user)


async def _document_shipment_book_role(session, org, user):
    """Lock/authorize the accounting book without resolving User before Installation."""
    from modules.accounting.routes import organization_role, subject

    role = await organization_role(session, org, subject(user))
    if role not in {"accountant", "chief"}:
        raise HTTPException(403, "Accounting write access required")
    return role


async def _lock_read_only_sales_source(session, document_id):
    """Take ordered SHARE locks after Installation without Sales DML helpers."""
    from modules.sales.models import Deal, DealDocument

    deal_id = await session.scalar(
        select(DealDocument.deal_id).where(DealDocument.id == document_id)
    )
    if type(deal_id) is not int or deal_id <= 0:
        reject("physical_act_original_changed")
    deal = await session.scalar(
        select(Deal).where(Deal.id == deal_id).with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    document = await session.scalar(
        select(DealDocument).where(
            DealDocument.id == document_id, DealDocument.deal_id == deal_id,
        ).with_for_update(read=True).execution_options(populate_existing=True)
    )
    if deal is None or document is None:
        reject("physical_act_original_changed")


@router.post("/organizations/{org}/invoices/{document}/document-shipments/preview")
async def document_preview_route(org: int, document: int, data: ShipmentIdentity,
                                 session=Depends(get_session), core: Core = Depends(get_core),
                                 user=Depends(get_current_user)):
    await _document_shipment_book_role(session, org, user)
    installation = await _lock_shipment_installation(session, org)
    facts = await source_facts(session, core, org, document, data, "fulfill")
    await _document_shipment_member(core, session, org, user)
    user_id = await _locked_user_id(session, user)
    from modules.wms.warehouse_access import resolve_warehouse_access_scope

    warehouse_scope = await resolve_warehouse_access_scope(
        session, user, org, required_package="accounting",
    )
    result = await preview_document_accounting(
        session, org, facts, warehouse_access_scope=warehouse_scope,
    )
    result["execution_context"] = _shipment_execution_context(installation, user_id).model_dump(mode="json")
    return result


async def _reconcile_shipment_command(org, document, data, session, core, user,
                                      response, execution_mode):
    """Exact command lookup followed by SELECT-only absence reconciliation.

    The organization lock serializes this observation with both create routes.
    No shipment, source-fact DML, outbox event or commit is performed here.
    """
    try:
        if execution_mode == "wms":
            await core.services.accounting.source_member(session, org, user)
        else:
            await _document_shipment_book_role(session, org, user)

        existing = await lookup(session, org, document, data.source_key)
        if existing is not None:
            if execution_mode == "wms":
                from modules.wms.origin_tracking import lock_warehouse_names
                from modules.wms.warehouse_access import (
                    lock_warehouse_access_scope_for_names,
                    resolve_warehouse_access_scope,
                )

                scope = await resolve_warehouse_access_scope(
                    session, user, org, core=core, required_permission="wms.read",
                )
                if scope is None:
                    raise HTTPException(403, "Нет доступа к складскому акту")
                names = snapshot_warehouse_names_for_access(existing.snapshot)
                await lock_warehouse_names(session, names)
                await lock_warehouse_access_scope_for_names(
                    session, scope, names, "read", require_all=True, include_inactive=True,
                )
            else:
                # Accountant/chief document access is intentionally independent
                # of employee/warehouse-read access and current Installation.
                await _document_shipment_member(core, session, org, user)
                names = snapshot_warehouse_names(existing.snapshot)
            if existing.document_id != document:
                reject("physical_request_conflict")
            await _read_only_original_claim(session, org, existing)
            source = {"document_id": existing.document_id,
                      "version": existing.document_version,
                      "content_sha256": existing.content_sha256}
            expected_hash = _exact_replay_hash(existing, org, source, data, execution_mode)
            if existing.request_hash != expected_hash:
                reject("physical_request_conflict")
            await _check_waybill_replay(session, existing, data)
            result = await act_result(session, existing)
            if execution_mode == "wms" and snapshot_warehouse_names(result["snapshot"]) != names:
                reject("physical_snapshot_warehouse_identity_invalid")
            response.headers["Cache-Control"] = "private, no-store"
            return {"state": "found", "source_key": str(data.source_key),
                    "command_digest": existing.request_hash, "act": result}

        if data.execution_context is None:
            reject("physical_shipment_command_context_required")
        installation = await _lock_shipment_installation(session, org)
        _require_installation_context(data, installation)
        await _lock_read_only_sales_source(session, document)
        facts = await _read_only_source_claim(session, org, document, data)
        if not facts["fulfillment_allowed"]:
            reject("physical_fulfillment_not_allowed")
        from modules.sales.deal_loss import pending as loss_pending

        if await loss_pending(session, facts["deal_id"]):
            reject("physical_fulfillment_not_allowed")

        from modules.wms.origin_tracking import lock_warehouse_names
        from modules.wms.warehouse_access import (
            lock_warehouse_access_scope_for_names,
            resolve_warehouse_access_scope,
        )

        if execution_mode == "wms":
            scope = await resolve_warehouse_access_scope(
                session, user, org, core=core, required_permission="wms.count",
            )
            if scope is None:
                raise HTTPException(403, "Нет действующего права чтения складских данных")
            principal_id = getattr(scope, "_user_id", None)
            basis = await preview(session, org, facts, warehouse_access_scope=scope)
        else:
            await _document_shipment_member(core, session, org, user)
            scope = await resolve_warehouse_access_scope(
                session, user, org, required_package="accounting",
            )
            if scope is None:
                raise HTTPException(403, "Для новой отгрузки нужен сотрудник с доступом к складу")
            principal_id = await _locked_user_id(session, user)
            basis = await _preview_snapshot(session, org, facts, warehouse_access_scope=None)

        _require_current_shipment_context(data, installation, principal_id)
        if (data.expected_reservation_digest != basis["reservation_digest"]
                or data.expected_remaining_digest != basis["remaining_digest"]
                or data.expected_physical_digest != basis["physical_digest"]):
            reject("physical_basis_changed")

        selected_names = tuple(sorted({line.warehouse for line in data.lines}))
        if not selected_names:
            raise HTTPException(422, "Выберите склад для физической отгрузки")
        await lock_warehouse_names(session, selected_names)
        await lock_warehouse_access_scope_for_names(
            session, scope, selected_names, "ship", require_all=True,
        )
        command_digest = await _reconcile_request_hash(
            session, org, facts, data, execution_mode,
        )
        response.headers["Cache-Control"] = "private, no-store"
        return {
            "state": "not_observed",
            "source_key": str(data.source_key),
            "command_digest": command_digest,
            "identity": basis["identity"],
        }
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
    finally:
        # Reconciliation is a read/lock-only observation, never a commit point.
        await session.rollback()


@router.post("/organizations/{org}/invoices/{document}/physical-shipments/reconcile")
async def reconcile_route(org: int, document: int, data: ShipmentInput,
                          response: Response, session=Depends(get_session),
                          core: Core = Depends(get_core), user=Depends(get_current_user)):
    return await _reconcile_shipment_command(
        org, document, data, session, core, user, response, "wms",
    )


async def _cargo_access(session, core, user, org, document, shipment):
    from modules.wms.warehouse_access import resolve_warehouse_access_scope

    actor = await core.services.accounting.source_member(session, org, user)
    installation = await _lock_shipment_installation(session, org)
    _require_installation_context(shipment, installation)
    await _lock_read_only_sales_source(session, document)
    facts = await _read_only_source_claim(session, org, document, shipment)
    scope = await resolve_warehouse_access_scope(
        session, user, org, core=core, required_permission="wms.count",
    )
    if scope is None:
        raise HTTPException(403, "Нет действующего права чтения складских данных")
    _require_current_shipment_context(shipment, installation, getattr(scope, "_user_id", None))
    return actor, facts, scope


async def _cargo_snapshot(session, org, facts, shipment, scope):
    from modules.sales.deal_loss import pending as loss_pending

    if not facts["fulfillment_allowed"] or await loss_pending(session, facts["deal_id"]):
        reject("physical_fulfillment_not_allowed")
    document = facts["document_id"]
    if await lookup(session, org, document, shipment.source_key) is not None:
        reject("physical_request_conflict")
    selected_names = tuple(sorted({line.warehouse for line in shipment.lines}))
    basis = await _locked_shipment_cargo(
        session, org, facts, shipment, "wms", scope, selected_names,
    )
    return _cargo_value(org, facts, shipment, basis)


def _cargo_value(org, facts, shipment, basis):
    lines = []
    for allocation, prior, quantity, slices in sorted(basis.lines, key=lambda row: row[0]["source"]):
        line = dict(source=prior.source, line_no=allocation["line_no"], sku_code=prior.sku_code,
                    warehouse=prior.warehouse, qty=format(quantity, ".2f"))
        if slices is not None:
            line.update(warehouse_id=basis.origin_policy[prior.warehouse]["warehouse_id"], origin_slices=slices)
        lines.append(line)
    return {
        "organization_id": org,
        "deal_id": facts["deal_id"],
        "document_id": facts["document_id"],
        "document_version": facts["version"],
        "content_sha256": facts["content_sha256"],
        "source_key": str(shipment.source_key),
        "operation_date": shipment.operation_date.isoformat(),
        "reservation_digest": basis.reservation.digest,
        "remaining_digest": shipment.expected_remaining_digest,
        "physical_digest": shipment.expected_physical_digest,
        "lines": lines,
    }


@router.post("/organizations/{org}/invoices/{document}/physical-shipments/cargo-preview")
async def cargo_preview_route(org: int, document: int, data: ShipmentInput,
                              response: Response, session=Depends(get_session),
                              core: Core = Depends(get_core), user=Depends(get_current_user)):
    """Check a proposed shipment before a waybill is prepared, without issuing stock."""
    try:
        _, facts, scope = await _cargo_access(session, core, user, org, document, data)
        cargo = await _cargo_snapshot(session, org, facts, data, scope)
        response.headers["Cache-Control"] = "private, no-store"
        return {"state": "cargo_preview", "cargo": cargo, "cargo_digest": _digest(cargo)}
    except Exception as exc:
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
    finally:
        await session.rollback()


async def _require_cargo_confirmation_schema(session):
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
        SELECT count(*)=3 FROM pg_trigger
        WHERE tgrelid=to_regclass('wms.invoice_cargo_confirmation')
          AND tgname IN ('validate_cargo_confirmation', 'keep_cargo_confirmation', 'no_truncate_cargo_confirmation')
          AND tgenabled IN ('O','A')
    """)):
        raise HTTPException(503, "Для подтверждения груза обновите схему склада.")


def _cargo_confirmation_result(row):
    identity = {
        "organization_id": row.organization_id, "document_id": row.document_id,
        "source_key": row.source_key, "revision": row.revision, "request_key": row.request_key,
        "actor": row.actor, "request_digest": row.request_digest, "snapshot": row.snapshot,
    }
    if row.digest != _digest(identity):
        reject("cargo_confirmation_corrupt")
    return {
        "state": "cargo_confirmed", "confirmation_id": row.id, "revision": row.revision,
        "request_key": row.request_key, "actor": row.actor, "digest": row.digest, **row.snapshot,
    }


async def _latest_cargo_confirmation(session, org, key):
    return await session.scalar(select(CargoConfirmation).where(
        CargoConfirmation.organization_id == org, CargoConfirmation.source_key == str(key),
    ).order_by(CargoConfirmation.revision.desc()).limit(1))


@router.post("/organizations/{org}/invoices/{document}/physical-shipments/cargo-confirm", status_code=201)
async def cargo_confirm_route(org: int, document: int, data: CargoConfirmationInput,
                              response: Response, session=Depends(get_session),
                              core: Core = Depends(get_core), user=Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    return await record_cargo_confirmation(session, core, user, org, document, data)


async def record_cargo_confirmation(session, core, user, org, document, data):
    from modules.wms.warehouse_access import lock_warehouse_access_scope_for_names

    shipment = data.shipment
    try:
        if shipment.paper_waybill is not None or shipment.electronic_waybill is not None:
            raise HTTPException(422, "Укажите накладную только в команде выдачи.")
        actor, facts, scope = await _cargo_access(session, core, user, org, document, shipment)
        await _require_cargo_confirmation_schema(session)
        source_key, request_key = str(shipment.source_key), str(data.request_key)
        packaging = {"places": data.places, "gross_mass_kg": format(data.gross_mass_kg, ".3f")}
        if data.line_packaging is not None:
            measured = sorted(data.line_packaging, key=lambda line: line.line_no)
            line_numbers = {line.line_no for line in measured}
            if len(line_numbers) != len(measured) or line_numbers != {line.line_no for line in shipment.lines}:
                raise HTTPException(422, "Укажите массу и места один раз для каждой отгружаемой строки счёта.")
            if sum(line.places for line in measured) != data.places:
                raise HTTPException(422, "Сумма мест по строкам должна совпадать с числом мест груза.")
            if sum(line.gross_mass_kg for line in measured) != data.gross_mass_kg:
                raise HTTPException(422, "Сумма массы по строкам должна совпадать с массой брутто груза.")
            packaging["lines"] = [
                {"line_no": line.line_no, "places": line.places, "gross_mass_kg": format(line.gross_mass_kg, ".3f")}
                for line in measured
            ]
        request_digest = _digest({
            "document_id": document, "shipment": _shipment_request_data(shipment),
            "expected_revision": data.expected_revision, "expected_cargo_digest": data.expected_cargo_digest,
            "packaging": packaging, "correction_reason": data.correction_reason,
        })
        replay = await session.scalar(select(CargoConfirmation).where(
            CargoConfirmation.organization_id == org, CargoConfirmation.request_key == request_key,
        ))
        if replay is not None:
            if replay.document_id != document or replay.request_digest != request_digest or replay.actor != actor:
                reject("cargo_confirmation_request_conflict")
            result = _cargo_confirmation_result(replay)
            names = tuple(sorted({line["warehouse"] for line in result["cargo"]["lines"]}))
            await lock_warehouse_names(session, names)
            await lock_warehouse_access_scope_for_names(
                session, scope, names, "read", require_all=True, include_inactive=True,
            )
            await session.rollback()
            return result

        cargo = await _cargo_snapshot(session, org, facts, shipment, scope)
        cargo_digest = _digest(cargo)
        if cargo_digest != data.expected_cargo_digest:
            reject("cargo_confirmation_basis_changed")
        head = await _latest_cargo_confirmation(session, org, source_key)
        revision = head.revision if head else 0
        if data.expected_revision != revision or (head is not None and head.document_id != document):
            reject("cargo_confirmation_revision_changed")
        if revision > 0 and data.correction_reason is None:
            raise HTTPException(422, "Укажите причину изменения подтверждённого груза.")

        previous_digest = _cargo_confirmation_result(head)["digest"] if head is not None else None
        identity = {
            "organization_id": org, "document_id": document, "source_key": source_key,
            "revision": revision + 1, "request_key": request_key, "actor": actor, "request_digest": request_digest,
            "snapshot": {
                "cargo": cargo, "cargo_digest": cargo_digest, "packaging": packaging,
                "correction_reason": data.correction_reason, "previous_digest": previous_digest,
            },
        }
        row = CargoConfirmation(**identity, digest=_digest(identity))
        session.add(row)
        await session.flush()
        result = _cargo_confirmation_result(row)
        await session.commit()
        return result
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


async def _paper_waybill_schema(session):
    if session.get_bind().dialect.name != "postgresql":
        return False
    return bool(await session.scalar(text("""
        SELECT to_regclass('wms.paper_waybill_registration') IS NOT NULL
           AND to_regclass('wms.paper_waybill_cancellation') IS NOT NULL
           AND EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid=to_regclass('wms.physical_shipment_act')
                        AND tgname='bind_paper_waybill_at_issue' AND tgenabled IN ('O','A'))
    """)))


def _paper_waybill_result(row):
    fields = {key: getattr(row, key) for key in (
        "organization_id", "cargo_confirmation_id", "request_key", "request_digest",
        "kind", "series", "number", "actor", "snapshot",
    )}
    if row.digest != _digest(fields):
        reject("paper_waybill_corrupt")
    return {"registration_id": row.id, "digest": row.digest, **fields}


async def _pending_cargo(session, org, document):
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text(
        "SELECT to_regclass('wms.invoice_cargo_confirmation') IS NOT NULL",
    )):
        return False
    return bool(await session.scalar(select(select(CargoConfirmation.id).where(
        CargoConfirmation.organization_id == org, CargoConfirmation.document_id == document,
        ~select(PhysicalShipmentAct.id).where(
            PhysicalShipmentAct.organization_id == org, PhysicalShipmentAct.source_key == CargoConfirmation.source_key,
        ).exists(),
    ).exists())))


async def _validate_paper_waybill_for_issue(session, org, source, data, basis, execution_mode):
    from modules.wms.paper_waybill_blanks import require_blank_proof

    supplied = data.paper_waybill
    if supplied is None and not await _pending_cargo(session, org, source["document_id"]):
        return
    if not await _paper_waybill_schema(session):
        raise HTTPException(503, "Для выдачи по накладной обновите схему склада.")
    if supplied is None or execution_mode != "wms":
        reject("paper_waybill_required")
    cargo = await _latest_cargo_confirmation(session, org, data.source_key)
    row = await session.get(PaperWaybillRegistration, supplied.registration_id)
    if (cargo is None or row is None or cargo.document_id != source["document_id"]
            or row.organization_id != org or row.cargo_confirmation_id != cargo.id or row.digest != supplied.digest):
        reject("paper_waybill_basis_changed")
    if await session.get(PaperWaybillCancellation, row.id) is not None:
        reject("paper_waybill_cancelled")
    recorded = _cargo_confirmation_result(cargo)
    if (_paper_waybill_result(row)["snapshot"]["cargo_confirmation_digest"] != recorded["digest"]
            or recorded["cargo"] != _cargo_value(org, source, data, basis)):
        reject("paper_waybill_basis_changed")
    await require_blank_proof(session, org, row.kind, row.series, row.number, data.operation_date)
    await session.execute(text("SELECT set_config('wms.paper_waybill_release', :digest, true)"), {"digest": row.digest})


async def _check_paper_waybill_replay(session, act, expected):
    if not await _paper_waybill_schema(session):
        if expected is not None:
            reject("physical_request_conflict")
        return
    saved = (await session.execute(text("""
        SELECT p.id, p.digest FROM wms.physical_shipment_act a
        JOIN wms.paper_waybill_registration p ON p.id=a.paper_waybill_id WHERE a.id=:act_id
    """), {"act_id": act.id})).one_or_none()
    if saved != ((expected.registration_id, expected.digest) if expected else None):
        reject("physical_request_conflict")


async def _check_waybill_replay(session, act, data):
    from modules.wms.electronic_waybills import verify_electronic_replay

    await _check_paper_waybill_replay(session, act, data.paper_waybill)
    await verify_electronic_replay(session, act, data.electronic_waybill)


async def locked_cargo_reservation_digests(session, org, source):
    reservation, allocations = await _locked_reservation(session, org, source)
    *_, before = await _remaining(session, reservation, allocations)
    return reservation.digest, _digest(before)


async def register_paper_waybill(org: int, document: int, data: PaperWaybillInput, response: Response,
                                session=Depends(get_session), core: Core = Depends(get_core),
                                user=Depends(get_current_user)):
    from modules.accounting.shipment_document_drafts import verified_shipment_invoice
    from modules.sales.deal_loss import pending as loss_pending
    from modules.sales.models import DealDocument
    from modules.wms.electronic_waybills import has_active_electronic_waybill
    from modules.wms.paper_waybill_access import paper_book_scope, paper_waybill_member
    from modules.wms.paper_waybill_blanks import require_blank_proof
    from modules.wms.paper_waybill_print_handoff import validate_registration_handoff
    from modules.wms.waybill_document_basis import (
        paper_recipient,
        paper_sender_address,
        paper_shipment_amounts,
        paper_shipment_origins,
        verify_paper_recipient_contact,
    )

    try:
        office = await paper_book_scope(session, org, user)
        await _lock_shipment_installation(session, org)
        await _lock_read_only_sales_source(session, document)
        facts = await _read_only_source_claim(session, org, document, data)
        actor = await paper_waybill_member(core, session, org, user, office=office)
        if not await _paper_waybill_schema(session):
            raise HTTPException(503, "Для регистрации бумажной накладной обновите схему склада.")
        request_key, source_key = str(data.request_key), str(data.source_key)
        request_payload = data.model_dump(mode="json", exclude_none=True)
        request_digest = _digest({"document_id": document, **request_payload})
        response.headers["Cache-Control"] = "private, no-store"
        replay = await session.scalar(select(PaperWaybillRegistration).where(
            PaperWaybillRegistration.organization_id == org, PaperWaybillRegistration.request_key == request_key,
        ))
        if replay is not None:
            if replay.request_digest != request_digest or replay.actor != actor:
                reject("paper_waybill_request_conflict")
            return _paper_waybill_result(replay)

        if data.handover is not None:
            try:
                data.handover.require_complete_authority(data.registered_date)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        if office and data.kind == "ttn" and data.transport is None:
            raise HTTPException(422, "Для ТТН-1 укажите фактические реквизиты перевозки.")

        cargo = await _latest_cargo_confirmation(session, org, source_key)
        if (cargo is None or cargo.document_id != document or cargo.id != data.cargo_confirmation_id
                or cargo.digest != data.expected_cargo_confirmation_digest):
            reject("paper_waybill_basis_changed")
        if (not facts["fulfillment_allowed"] or await loss_pending(session, facts["deal_id"])
                or await lookup(session, org, document, data.source_key) is not None):
            reject("physical_fulfillment_not_allowed")
        confirmed = _cargo_confirmation_result(cargo)
        recorded = confirmed["cargo"]
        if (recorded["document_version"] != facts["version"] or recorded["content_sha256"] != facts["content_sha256"]
                or recorded["operation_date"] != data.registered_date.isoformat()):
            reject("paper_waybill_basis_changed")
        if (recorded["reservation_digest"], recorded["remaining_digest"]) != await locked_cargo_reservation_digests(
            session, org, facts,
        ):
            raise HTTPException(409, "Остаток по счёту изменился. Подготовьте груз заново из резервов по счёту.")
        if await has_active_electronic_waybill(session, cargo.id):
            reject("electronic_waybill_already_pending_or_accepted")
        duplicate = await session.scalar(select(PaperWaybillRegistration.id).where(
            PaperWaybillRegistration.organization_id == org,
            ((PaperWaybillRegistration.cargo_confirmation_id == cargo.id) & ~select(
                PaperWaybillCancellation.registration_id,
            ).where(PaperWaybillCancellation.registration_id == PaperWaybillRegistration.id).exists()) | (
                (PaperWaybillRegistration.kind == data.kind) & (PaperWaybillRegistration.series == data.series)
                & (PaperWaybillRegistration.number == data.number)
            ),
        ).limit(1))
        if duplicate is not None:
            reject("paper_waybill_already_registered")
        blank_proof = await require_blank_proof(
            session, org, data.kind, data.series, data.number, data.registered_date, registering=True,
        )
        if office and blank_proof is None:
            raise HTTPException(503, "Для оформления накладной нужна доступная сверка бумажного бланка.")
        await validate_registration_handoff(session, core, org, document, data, confirmed, blank_proof)
        verified_invoice = await verified_shipment_invoice(session, org, {"snapshot": recorded}, include_contract=True)
        source = await session.get(DealDocument, document)
        sender_address = paper_sender_address(source.snapshot_json["seller"], required=True)
        recipient = paper_recipient(source.snapshot_json["buyer"], require_address=True)
        goods_amounts = await paper_shipment_amounts(session, recorded, verified_invoice)
        goods_origins = await paper_shipment_origins(session, core.services.wms_reservations, recorded)
        fields = {
            "organization_id": org, "cargo_confirmation_id": cargo.id, "request_key": request_key,
            "request_digest": request_digest, "kind": data.kind, "series": data.series, "number": data.number,
            "actor": actor, "snapshot": {
                "cargo_confirmation_digest": cargo.digest, "registered_date": data.registered_date.isoformat(),
                "signed_original_reference": data.signed_original_reference,
                "cargo": recorded, "packaging": cargo.snapshot["packaging"],
                "goods_amounts": goods_amounts, "goods_origins": goods_origins,
                "contract_basis": verified_invoice["source_contract_basis"],
                "sender_address": sender_address,
                "recipient": recipient,
            },
        }
        if data.transport is not None:
            fields["snapshot"]["transport"] = request_payload["transport"]
        if data.handover is not None:
            handover = request_payload["handover"]
            if selected := handover.get("recipient_contact"):
                handover = {**handover, "recipient_contact": await verify_paper_recipient_contact(
                    session, recipient, selected, lock=True,
                )}
            fields["snapshot"]["handover"] = handover
        if blank_proof is not None:
            fields["snapshot"]["blank_check"] = blank_proof
        row = PaperWaybillRegistration(**fields, digest=_digest(fields))
        session.add(row)
        await session.flush()
        result = _paper_waybill_result(row)
        await session.commit()
        return result
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


def _paper_waybill_cancellation_result(row):
    fields = {key: getattr(row, key) for key in (
        "registration_id", "organization_id", "registration_digest", "request_key",
        "request_digest", "actor", "reason",
    )}
    if row.digest != _digest(fields):
        reject("paper_waybill_cancellation_corrupt")
    return {"status": "cancelled", "digest": row.digest, "cancelled_at": row.cancelled_at, **fields}


async def cancel_paper_waybill(org: int, document: int, registration_id: int, data: PaperWaybillCancelInput,
                              response: Response, session=Depends(get_session), core: Core = Depends(get_core),
                              user=Depends(get_current_user)):
    try:
        await _document_shipment_book_role(session, org, user)
        await _lock_shipment_installation(session, org)
        await _lock_read_only_sales_source(session, document)
        await _read_only_source_claim(session, org, document, data)
        actor = await _document_shipment_member(core, session, org, user)
        if not await _paper_waybill_schema(session):
            raise HTTPException(503, "Для отмены бумажной накладной обновите схему склада.")
        registration = await session.get(PaperWaybillRegistration, registration_id)
        cargo = (await session.get(CargoConfirmation, registration.cargo_confirmation_id)
                 if registration and registration.organization_id == org else None)
        if cargo is None or cargo.organization_id != org or cargo.document_id != document:
            raise HTTPException(404, "Регистрация бумажной накладной не найдена.")
        if _paper_waybill_result(registration)["digest"] != data.expected_registration_digest:
            reject("paper_waybill_basis_changed")
        request_key = str(data.request_key)
        request_digest = _digest({
            "document_id": document, "registration_id": registration.id, **data.model_dump(mode="json"),
        })
        replay = await session.scalar(select(PaperWaybillCancellation).where(
            PaperWaybillCancellation.organization_id == org, PaperWaybillCancellation.request_key == request_key,
        ))
        response.headers["Cache-Control"] = "private, no-store"
        if replay is not None:
            if replay.request_digest != request_digest or replay.actor != actor:
                reject("paper_waybill_cancellation_request_conflict")
            return _paper_waybill_cancellation_result(replay)
        if await session.get(PaperWaybillCancellation, registration.id) is not None:
            reject("paper_waybill_cancelled")
        if await lookup(session, org, document, cargo.source_key) is not None:
            reject("paper_waybill_already_issued")
        fields = {
            "registration_id": registration.id, "organization_id": org, "registration_digest": registration.digest,
            "request_key": request_key, "request_digest": request_digest, "actor": actor, "reason": data.reason,
        }
        row = PaperWaybillCancellation(**fields, digest=_digest(fields))
        session.add(row)
        await session.flush()
        result = _paper_waybill_cancellation_result(row)
        await session.commit()
        return result
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


async def document_reconcile_route(org: int, document: int, data: ShipmentInput,
                                   response: Response, session=Depends(get_session),
                                   core: Core = Depends(get_core), user=Depends(get_current_user)):
    return await _reconcile_shipment_command(
        org, document, data, session, core, user, response, "document",
    )


async def _commit_shipment_result(session, core, org, data, user, result):
    source_ids = {part["source_movement_id"] for line in result["snapshot"]["lines"]
                  for part in (line.get("origin_slices") or ())}
    quantity_return = False
    if source_ids and session.get_bind().dialect.name == "postgresql" and await session.scalar(text(
        "SELECT to_regclass('wms.shipment_return_stock_admission_line') IS NOT NULL"
    )):
        from modules.wms.return_admission import ShipmentReturnStockAdmissionLine

        quantity_return = await session.scalar(select(ShipmentReturnStockAdmissionLine.id).where(
            ShipmentReturnStockAdmissionLine.organization_id == org,
            ShipmentReturnStockAdmissionLine.source_movement_id.in_(source_ids),
            ShipmentReturnStockAdmissionLine.accounting_line_id.is_(None),
        ).limit(1)) is not None
    await core.services.accounting.source_changed(
        session, org, user, f"wms:physical-shipment:{org}:{data.source_key}",
        1, data.operation_date.isoformat(),
    )
    core.event_bus.emit(session, "wms.invoice.physical_shipped", {
        "organization_id": org, "document_id": result["snapshot"]["document_id"],
        "act_id": result["act_id"], "digest": result["digest"], "source_key": result["source_key"],
    })
    if quantity_return:
        await core.services.accounting.post_at_confirmed_stock_issue(session, org, result, quantity_return=True)
    elif data.paper_waybill is not None or data.electronic_waybill is not None:
        await core.services.accounting.post_at_confirmed_stock_issue(session, org, result)
    await session.commit()
    return result


async def commit_wms_shipment(session, core, org, facts, data, actor, user, scope, installation):
    result = await create(
        session, org, facts, data, actor, execution_mode="wms",
        warehouse_access_scope=scope, installation_context=installation, core=core,
    )
    return await _commit_shipment_result(session, core, org, data, user, result)


@router.post("/organizations/{org}/invoices/{document}/physical-shipments", status_code=201)
async def create_route(org: int, document: int, data: ShipmentInput, session=Depends(get_session),
                       core: Core = Depends(get_core), user=Depends(get_current_user)):
    try:
        actor = await core.services.accounting.source_member(session, org, user)
        existing = await lookup(session, org, document, data.source_key)
        if existing is not None:
            from modules.wms.warehouse_access import resolve_warehouse_access_scope

            warehouse_scope = await resolve_warehouse_access_scope(
                session, user, org, core=core, required_permission="wms.read",
            )
            if warehouse_scope is None:
                raise HTTPException(403, "Нет доступа к складскому акту")
            names = snapshot_warehouse_names_for_access(existing.snapshot)
            from modules.wms.origin_tracking import lock_warehouse_names
            from modules.wms.warehouse_access import lock_warehouse_access_scope_for_names

            await lock_warehouse_names(session, names)
            await lock_warehouse_access_scope_for_names(
                session, warehouse_scope, names, "read", require_all=True, include_inactive=True,
            )
            if existing.document_id != document:
                reject("physical_request_conflict")
            await _read_only_original_claim(session, org, existing)
            source = {"document_id": existing.document_id, "version": existing.document_version,
                      "content_sha256": existing.content_sha256}
            if existing.request_hash != _exact_replay_hash(existing, org, source, data, "wms"):
                reject("physical_request_conflict")
            await _check_waybill_replay(session, existing, data)
            result = await act_result(session, existing)
            if snapshot_warehouse_names(result["snapshot"]) != names:
                reject("physical_snapshot_warehouse_identity_invalid")
            await session.rollback()
            return result

        if data.execution_context is None:
            reject("physical_shipment_command_context_required")
        installation = await _lock_shipment_installation(session, org)
        _require_installation_context(data, installation)
        facts = await source_facts(session, core, org, document, data, "fulfill")
        from modules.wms.warehouse_access import resolve_warehouse_access_scope

        warehouse_scope = await resolve_warehouse_access_scope(
            session, user, org, core=core, required_permission="wms.count",
        )
        if warehouse_scope is None:
            raise HTTPException(403, "Нет действующего права чтения складских данных")
        _require_current_shipment_context(
            data, installation, getattr(warehouse_scope, "_user_id", None),
        )
        return await commit_wms_shipment(session, core, org, facts, data, actor, user, warehouse_scope, installation)
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


@router.post("/organizations/{org}/invoices/{document}/document-shipments", status_code=201)
async def document_create_route(org: int, document: int, data: ShipmentInput,
                                session=Depends(get_session), core: Core = Depends(get_core),
                                user=Depends(get_current_user)):
    try:
        # First lock only the book role. On fresh commands, Installation and
        # Sales source locks must precede persisted User/Employee locks.
        await _document_shipment_book_role(session, org, user)
        existing = await lookup(session, org, document, data.source_key)
        if existing:
            # Historical replay does not depend on the current Installation,
            # but retains the established accountant/chief gate.
            await _document_shipment_member(core, session, org, user)
            if existing.document_id != document:
                reject("physical_request_conflict")
            await _read_only_original_claim(session, org, existing)
            source = {"document_id": existing.document_id, "version": existing.document_version,
                      "content_sha256": existing.content_sha256}
            if existing.request_hash != _exact_replay_hash(existing, org, source, data, "document"):
                reject("physical_request_conflict")
            await _check_waybill_replay(session, existing, data)
            result = await act_result(session, existing)
            snapshot_warehouse_names(result["snapshot"])
            await session.rollback()
            return result

        if data.execution_context is None:
            reject("physical_shipment_command_context_required")
        installation = await _lock_shipment_installation(session, org)
        _require_installation_context(data, installation)
        facts = await source_facts(session, core, org, document, data, "fulfill")
        actor = await _document_shipment_member(core, session, org, user)
        from modules.wms.warehouse_access import resolve_warehouse_access_scope

        warehouse_scope = await resolve_warehouse_access_scope(
            session, user, org, required_package="accounting",
        )
        if warehouse_scope is None:
            raise HTTPException(403, "Для новой отгрузки нужен сотрудник с доступом к складу")
        _require_current_shipment_context(
            data, installation, getattr(warehouse_scope, "_user_id", None),
        )
        result = await create(
            session, org, facts, data, actor, execution_mode="document",
            warehouse_access_scope=warehouse_scope, installation_context=installation, core=core,
        )
        return await _commit_shipment_result(session, core, org, data, user, result)
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


@router.get("/organizations/{org}/invoices/{document}/document-shipments/by-key/{key}")
async def document_read_route(org: int, document: int, key: UUID, session=Depends(get_session),
                              core: Core = Depends(get_core), user=Depends(get_current_user)):
    try:
        await _document_shipment_member(core, session, org, user)
        act = await lookup(session, org, document, key)
        if act is None:
            raise HTTPException(404, "Document shipment not found")
        if act.document_id != document:
            reject("physical_request_conflict")
        if _act_execution_mode(act) != "document":
            raise HTTPException(404, "Document shipment not found")
        identity = ShipmentIdentity(expected_version=act.document_version,
                                    expected_content_sha256=act.content_sha256)
        await source_facts(session, core, org, document, identity, "historical_claim")
        return await act_result(session, act)
    finally:
        await session.rollback()


@router.post("/organizations/{org}/invoices/{document}/document-shipments/history")
async def document_history_route(org: int, document: int, data: ShipmentHistoryInput,
                                 session=Depends(get_session), core: Core = Depends(get_core),
                                 user=Depends(get_current_user)):
    try:
        await _document_shipment_member(core, session, org, user)
        await source_facts(session, core, org, document, data, "historical_claim")
        rows = (await session.scalars(select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.organization_id == org,
            PhysicalShipmentAct.document_id == document,
            PhysicalShipmentAct.id > data.after_id,
            PhysicalShipmentAct.snapshot["execution_mode"].as_string() == "document",
        ).order_by(PhysicalShipmentAct.id).limit(data.limit + 1)
            .execution_options(populate_existing=True))).all()
        items = []
        for row in rows[:data.limit]:
            if row.document_version != data.expected_version or row.content_sha256 != data.expected_content_sha256:
                reject("physical_act_original_changed")
            items.append(await act_result(session, row))
        return {"identity": {"organization_id": org, "document_id": document,
                             "document_version": data.expected_version,
                             "content_sha256": data.expected_content_sha256},
                "items": items,
                "next_after_id": rows[data.limit - 1].id if len(rows) > data.limit else None}
    finally:
        await session.rollback()


@router.get("/organizations/{org}/invoices/{document}/physical-shipments/by-key/{key}")
async def read_route(org: int, document: int, key: UUID, session=Depends(get_session),
                     core: Core = Depends(get_core), user=Depends(require_permission("wms.read"))):
    await core.services.accounting.source_member(session, org, user)
    act = await lookup(session, org, document, key)
    if act is None:
        raise HTTPException(404, "Physical shipment not found")
    identity = ShipmentIdentity(expected_version=act.document_version, expected_content_sha256=act.content_sha256)
    if act.document_id != document:
        try:
            await source_facts(session, core, org, act.document_id, identity, "historical_claim")
        except HTTPException:
            raise HTTPException(403, "Нет доступа к складскому акту") from None
        await lock_warehouse_read_scope(
            session, core, user, org, snapshot_warehouse_names_for_access(act.snapshot),
            required_permission="wms.read",
        )
        reject("physical_request_conflict")
    await source_facts(session, core, org, document, identity, "historical_claim")
    await lock_warehouse_read_scope(
        session, core, user, org, snapshot_warehouse_names_for_access(act.snapshot),
        required_permission="wms.read",
    )
    return await act_result(session, act)


@router.get("/organizations/{org}/physical-shipments/by-key/{key}")
async def source_snapshot_route(org: int, key: UUID, response: Response, session=Depends(get_session),
                                core: Core = Depends(get_core), user=Depends(require_permission("wms.read"))):
    """Load trusted input for the accountant's mapping form from a source reference."""
    gateway = getattr(core.services, "accounting", None)
    if gateway is None or not callable(getattr(gateway, "source_member", None)):
        raise HTTPException(503, "Organization service is unavailable")
    try:
        await gateway.source_member(session, org, user)
        act = await session.scalar(select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.organization_id == org, PhysicalShipmentAct.source_key == str(key),
        ).execution_options(populate_existing=True))
        if act is None:
            raise HTTPException(404, "Physical shipment not found")
        identity = ShipmentIdentity(expected_version=act.document_version, expected_content_sha256=act.content_sha256)
        await source_facts(session, core, org, act.document_id, identity, "historical_claim")
        await lock_warehouse_read_scope(
            session, core, user, org, snapshot_warehouse_names_for_access(act.snapshot),
            required_permission="wms.read",
        )
        result = await act_result(session, act)
        response.headers["Cache-Control"] = "private, no-store"
        return result
    finally:
        await session.rollback()


async def _authorized_pickup_act(session, core, user, org, document, key, *, read_only):
    from modules.wms.warehouse_access import (
        lock_warehouse_access_scope_for_names,
        resolve_warehouse_access_scope,
    )

    actor = await core.services.accounting.source_member(session, org, user)
    act = await lookup(session, org, document, key)
    if act is None or act.document_id != document:
        raise HTTPException(404, "Складской акт не найден.")
    sales = core.services.sales_source
    if sales is None or core.services.logistics is None:
        raise HTTPException(503, "Подтверждение самовывоза временно недоступно.")
    exact = ExactInvoiceIdentity(
        organization_id=org, document_id=document, expected_version=act.document_version,
        expected_content_sha256=act.content_sha256,
    )
    operation = "historical_claim" if read_only else "pickup_receipt"
    try:
        facts = await sales.invoice_shipping_source(session, **exact.model_dump(), operation=operation, read_only=read_only)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    names = snapshot_warehouse_names_for_access(act.snapshot)
    scope = await resolve_warehouse_access_scope(session, user, org, core=core, required_permission="wms.count")
    if scope is None:
        raise HTTPException(403, "Нет права подтверждать приёмку по складскому акту.")
    await lock_warehouse_names(session, names)
    await lock_warehouse_access_scope_for_names(session, scope, names, "read", require_all=True, include_inactive=True)
    issued_names = tuple(sorted({line["warehouse"] for line in act.snapshot["lines"]}))
    await lock_warehouse_access_scope_for_names(session, scope, issued_names, "ship", require_all=True)
    return exact, facts, await act_result(session, act), actor


@router.put("/organizations/{org}/invoices/{document}/physical-shipments/by-key/{key}/pickup-receipt",
            response_model=PickupReceiptOut)
async def save_pickup_receipt(org: int, document: int, key: UUID, data: PickupReceiptIn, response: Response,
                              session=Depends(get_session), core: Core = Depends(get_core),
                              user=Depends(require_permission("wms.count"))):
    try:
        exact, facts, verified, actor = await _authorized_pickup_act(
            session, core, user, org, document, key, read_only=False,
        )
        result, created = await core.services.logistics.record_pickup_receipt(
            session, exact=exact, deal_id=facts["deal_id"], pickup_revision=facts["pickup_revision"],
            verified_act=verified, data=data, actor=actor,
        )
        if created:
            core.event_bus.emit(session, PICKUP_RECEIPT_RECORDED, {
                "deal_id": facts["deal_id"], "act_id": result["act_id"], "receipt_id": result["receipt_id"],
                "entity_ref": f"physical-act:{result['act_id']}",
            })
            await session.commit()
        else:
            await session.rollback()
        response.headers["Cache-Control"] = "private, no-store"
        return result
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


@router.get("/organizations/{org}/invoices/{document}/physical-shipments/by-key/{key}/pickup-receipt",
            response_model=PickupReceiptOut)
async def get_pickup_receipt(org: int, document: int, key: UUID, response: Response, session=Depends(get_session),
                             core: Core = Depends(get_core), user=Depends(require_permission("wms.count"))):
    try:
        exact, facts, verified, _ = await _authorized_pickup_act(
            session, core, user, org, document, key, read_only=True,
        )
        result = await core.services.logistics.read_pickup_receipt(
            session, exact=exact, deal_id=facts["deal_id"], verified_act=verified,
        )
        if result is None:
            raise HTTPException(404, "Приёмка при самовывозе ещё не записана.")
        response.headers["Cache-Control"] = "private, no-store"
        return result
    finally:
        await session.rollback()


@router.post("/organizations/{org}/physical-shipments/by-key/{key}/accounting-preview")
async def accounting_preview_route(org: int, key: UUID, data: dict, session=Depends(get_session),
                                   core: Core = Depends(get_core), user=Depends(require_permission("wms.read"))):
    gateway = getattr(core.services, "accounting", None)
    if gateway is None or not callable(getattr(gateway, "physical_shipment_preview", None)):
        raise HTTPException(503, "Shipment accounting service is unavailable")
    try:
        await gateway.source_member(session, org, user)
        act = await session.scalar(select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.organization_id == org, PhysicalShipmentAct.source_key == str(key),
        ).execution_options(populate_existing=True))
        if act is None:
            raise HTTPException(404, "Physical shipment not found")
        identity = ShipmentIdentity(expected_version=act.document_version, expected_content_sha256=act.content_sha256)
        await source_facts(session, core, org, act.document_id, identity, "historical_claim")
        await lock_warehouse_read_scope(
            session, core, user, org, snapshot_warehouse_names_for_access(act.snapshot),
            required_permission="wms.read",
        )
        receipt = await act_result(session, act)
        return await gateway.physical_shipment_preview(session, org, user, receipt, data)
    finally:
        await session.rollback()


def render_source_document(result):
    snap = result["snapshot"]
    def safe(value):
        return escape(str(value), quote=True)
    rows = "".join("<tr>" + "".join(f"<td>{safe(line[field])}</td>" for field in
                   ("line_no", "sku_code", "warehouse", "qty")) + "</tr>" for line in snap["lines"])
    html = f'''<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Внутренний акт № {result["act_id"]}</title>
<style>body{{font:16px system-ui;margin:24px;max-width:1000px;overflow-wrap:anywhere}}table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #aaa;padding:8px;text-align:left}}p{{white-space:pre-wrap}}</style>
<h1>Внутренний акт отгрузки № {result["act_id"]}</h1>
<p>Внутренний документ WMS. Не является ТН или ТТН.</p>
<p>Юрлицо № {safe(snap["organization_id"])} · Счёт № {safe(snap["document_id"])} · Версия {safe(snap["document_version"])}</p>
<p>Дата отгрузки: {safe(snap["operation_date"])}<br>Автор: {safe(snap["actor"])}</p>
<p>Основание: {safe(snap["evidence"])}</p>
<table><thead><tr><th>Строка счёта</th><th>Номенклатура</th><th>Склад</th><th>Количество</th></tr></thead><tbody>{rows}</tbody></table>
</html>'''
    return html


@router.get("/organizations/{org}/physical-shipments/by-key/{key}/document", response_class=HTMLResponse)
async def source_document_route(org: int, key: UUID, session=Depends(get_session),
                                core: Core = Depends(get_core), user=Depends(require_permission("wms.read"))):
    """Read an existing verified internal act from its accounting source key."""
    gateway = getattr(core.services, "accounting", None)
    if gateway is None or not callable(getattr(gateway, "source_member", None)):
        raise HTTPException(503, "Organization service is unavailable")
    try:
        await gateway.source_member(session, org, user)
        act = await session.scalar(select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.organization_id == org, PhysicalShipmentAct.source_key == str(key),
        ).execution_options(populate_existing=True))
        if act is None:
            raise HTTPException(404, "Physical shipment not found")
        identity = ShipmentIdentity(expected_version=act.document_version, expected_content_sha256=act.content_sha256)
        await source_facts(session, core, org, act.document_id, identity, "historical_claim")
        await lock_warehouse_read_scope(
            session, core, user, org, snapshot_warehouse_names_for_access(act.snapshot),
            required_permission="wms.read",
        )
        result = await act_result(session, act)
        html = render_source_document(result)
        return HTMLResponse(html, headers={"Cache-Control": "private, no-store",
                                          "X-Content-Type-Options": "nosniff",
                                          "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"})
    finally:
        await session.rollback()


@router.post("/organizations/{org}/invoices/{document}/physical-shipments/history")
async def history_route(org: int, document: int, data: ShipmentHistoryInput, session=Depends(get_session),
                        core: Core = Depends(get_core), user=Depends(require_permission("wms.read"))):
    await core.services.accounting.source_member(session, org, user)
    await source_facts(session, core, org, document, data, "historical_claim")
    rows = (await session.scalars(select(PhysicalShipmentAct).where(
        PhysicalShipmentAct.organization_id == org, PhysicalShipmentAct.document_id == document,
        PhysicalShipmentAct.id > data.after_id,
    ).order_by(PhysicalShipmentAct.id).limit(data.limit + 1)
        .execution_options(populate_existing=True))).all()
    items = []
    page = rows[:data.limit]
    warehouse_names = set()
    for row in page:
        warehouse_names.update(snapshot_warehouse_names_for_access(row.snapshot))
    await lock_warehouse_read_scope(
        session, core, user, org, sorted(warehouse_names),
        required_permission="wms.read",
    )
    for row in page:
        if row.document_version != data.expected_version or row.content_sha256 != data.expected_content_sha256:
            reject("physical_act_original_changed")
        items.append(await act_result(session, row))
    return {"identity": {"organization_id": org, "document_id": document,
                         "document_version": data.expected_version, "content_sha256": data.expected_content_sha256},
            "items": items, "next_after_id": rows[data.limit - 1].id if len(rows) > data.limit else None}
