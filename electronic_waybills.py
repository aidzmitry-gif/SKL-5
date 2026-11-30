"""Exact electronic TTN submission and reply tracking for an injected operator."""

import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    String,
    UniqueConstraint,
    event,
    func,
    literal_column,
    select,
    text,
)
from sqlalchemy.orm import Mapped, aliased, mapped_column

from config.settings import get_settings
from core.db.base import Base
from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.runtime.deps import get_core, get_session
from core.services.auth import get_current_user
from core.services.gs1 import is_gln
from modules.wms.invoice_reservations import _digest
from modules.wms.invoice_shipments import (
    CargoConfirmation,
    PaperWaybillCancellation,
    PaperWaybillRegistration,
    PhysicalShipmentAct,
    ShipmentIdentity,
    _cargo_confirmation_result,
    _cargo_value,
    _document_shipment_book_role,
    _document_shipment_member,
    _latest_cargo_confirmation,
    _lock_read_only_sales_source,
    _lock_shipment_installation,
    _read_only_source_claim,
    immutable,
    locked_cargo_reservation_digests,
    lookup,
    reject,
)
from modules.wms.waybill_document_basis import (
    blrwbl_header_fields,
    blrwbl_party_fields,
    blrwbl_product_fields,
    blrwbl_route_fields,
    blrwbl_total_fields,
    electronic_batch_basis,
    electronic_document_basis,
)


class ElectronicWaybillSubmission(Base):
    __tablename__ = "electronic_waybill_submission"
    __table_args__ = (
        UniqueConstraint("organization_id", "request_key", name="electronic_waybill_submission_request"),
        {"schema": "wms"},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id"))
    cargo_confirmation_id: Mapped[int] = mapped_column(ForeignKey("wms.invoice_cargo_confirmation.id"), index=True)
    request_key: Mapped[str] = mapped_column(String(36))
    request_digest: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(200))
    operator: Mapped[str] = mapped_column(String(80))
    snapshot: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))


class ElectronicWaybillReceipt(Base):
    __tablename__ = "electronic_waybill_receipt"
    __table_args__ = (
        UniqueConstraint("organization_id", "operator", "reference", name="electronic_waybill_operator_reference"),
        {"schema": "wms"},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id"))
    submission_id: Mapped[int] = mapped_column(ForeignKey("wms.electronic_waybill_submission.id"), unique=True)
    operator: Mapped[str] = mapped_column(String(80))
    reference: Mapped[str] = mapped_column(String(160))
    decision: Mapped[str] = mapped_column(String(10))
    snapshot: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


for model in (ElectronicWaybillSubmission, ElectronicWaybillReceipt):
    event.listen(model, "before_update", immutable)
    event.listen(model, "before_delete", immutable)


class ElectronicWaybillLocation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    gln: str
    address: str = Field(min_length=1, max_length=140, pattern=r"^[^\x00-\x1f\x7f]+$")
    evidence: str = Field(min_length=1, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")

    @field_validator("gln")
    @classmethod
    def valid_gln(cls, value):
        if not is_gln(value):
            raise ValueError("GLN должен содержать 13 цифр и корректную контрольную цифру")
        return value


class ElectronicWaybillRoute(BaseModel):
    model_config = ConfigDict(extra="forbid")
    loading: ElectronicWaybillLocation
    unloading: ElectronicWaybillLocation


class ElectronicWaybillInput(ShipmentIdentity):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source_key: UUID
    request_key: UUID
    cargo_confirmation_id: int = Field(gt=0, strict=True)
    expected_cargo_confirmation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    document_number: str | None = Field(default=None, min_length=1, max_length=80, pattern=r"^[^\x00]+$")
    route: ElectronicWaybillRoute | None = None


class ElectronicCheckInput(ShipmentIdentity):
    expected_attempt_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ProviderReceiptEvidence(BaseModel):
    """Facts extracted by the adapter after checking the operator signature."""

    model_config = ConfigDict(extra="forbid")
    message_type: Literal["BLRAPN"]
    code: Literal["2550"]
    subject_type: Literal["BLRWBL"]
    subject_document_id: str = Field(min_length=1, max_length=35)
    message_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class OperatorReply(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    organization_id: int = Field(gt=0, strict=True)
    attempt_key: UUID
    attempt_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    reference: str = Field(min_length=1, max_length=160, pattern=r"^[^\x00]+$")
    decision: Literal["accepted", "rejected"]
    reason: str | None = Field(default=None, min_length=1, max_length=1000, pattern=r"^[^\x00]+$")
    evidence: ProviderReceiptEvidence | None = None


async def electronic_schema(session):
    if session.get_bind().dialect.name != "postgresql":
        return False
    return bool(await session.scalar(text("""
        SELECT to_regclass('wms.electronic_waybill_submission') IS NOT NULL
           AND to_regclass('wms.electronic_waybill_receipt') IS NOT NULL
           AND EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid=to_regclass('wms.physical_shipment_act')
                      AND tgname='a_bind_electronic_waybill_at_issue' AND tgenabled IN ('O','A'))
    """)))


def _operator(core):
    # The adapter reads verified inbound evidence from its own store. Transport
    # and signature verification take place outside the accounting transaction.
    adapter = getattr(core.services, "electronic_waybill_operator", None)
    if (adapter is None or not callable(getattr(adapter, "verified_reply", None))
            or not isinstance(getattr(adapter, "name", None), str) or not 1 <= len(adapter.name) <= 80):
        raise HTTPException(503, "Оператор электронной ТТН‑1 не подключён.")
    return adapter


def _training_operator(adapter):
    return getattr(adapter, "training_only", False) is True


_WAYBILL_NUMBER = re.compile(r"([A-Za-z0-9]{3})-([0-9]{13})-([0-9]{1,25})")
_MAX_ORDINAL = 10**25 - 1


class ProviderNumberingCutover(BaseModel):
    """Confirmed by the adapter's installation; never taken from the request."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    last_external_ordinal: int = Field(ge=0, le=_MAX_ORDINAL)
    exclusive_erp_issuing: bool
    evidence: str = Field(min_length=1, max_length=500)


def _numbering_problem(message):
    return HTTPException(409, {
        "code": "electronic_waybill_header_fields_incomplete",
        "message": message,
        "fields": ["DeliveryNoteID.Numbering"],
    })


async def _reserve_waybill_number(session, adapter, number, shipper_gln):
    provider_code = getattr(adapter, "edi_provider_code", None)
    if not isinstance(provider_code, str) or not re.fullmatch(r"[A-Za-z0-9]{3}", provider_code):
        raise HTTPException(503, "Не настроен код аттестованного оператора ЭДО.")
    automatic = number is None
    ordinal = None
    if not automatic:
        parsed = _WAYBILL_NUMBER.fullmatch(number)
        if parsed is None or parsed[1] != provider_code or parsed[2] != shipper_gln or not parsed[3].lstrip("0"):
            raise _numbering_problem(
                "Проверьте номер ТТН‑1: код оператора, GLN отправителя из счёта и порядковый номер до 25 цифр."
            )
        ordinal = parsed[3].lstrip("0")
    by_sender = getattr(adapter, "edi_numbering_cutover", {})
    if not isinstance(by_sender, Mapping):
        raise HTTPException(503, "Некорректная настройка начала нумерации ТТН‑1.")
    raw_cutover = by_sender.get(shipper_gln)
    try:
        cutover = ProviderNumberingCutover.model_validate(raw_cutover) if raw_cutover is not None else None
    except ValidationError as exc:
        raise HTTPException(503, "Некорректная настройка начала нумерации ТТН‑1.") from exc
    if automatic and (cutover is None or not cutover.exclusive_erp_issuing):
        raise _numbering_problem("Для автонумерации подтвердите последний внешний номер и переход на выдачу номеров в ERP.")
    # Manual and automatic claims share the sender lock through the commit.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
        "key": f"wms.electronic-waybill-number.v2:{shipper_gln}",
    })
    latest, used, saved_floor = (await session.execute(text("""
        SELECT max(CAST(saved.ordinal AS numeric)),
               bool_or(ltrim(saved.ordinal, '0') = :ordinal),
               max(CASE WHEN saved.external_floor ~ '^[0-9]{1,25}$' THEN CAST(saved.external_floor AS numeric) END)
        FROM (
          SELECT split_part(snapshot ->> 'document_number', '-', 3) AS ordinal,
                 snapshot #>> '{number_identity,cutover,last_external_ordinal}' AS external_floor
          FROM wms.electronic_waybill_submission
          WHERE snapshot ->> 'training_only' = 'false'
            AND snapshot ->> 'document_number' ~ '^[A-Za-z0-9]{3}-[0-9]{13}-[0-9]{1,25}$'
            AND split_part(snapshot ->> 'document_number', '-', 2) = :gln
        ) saved
    """), {"gln": shipper_gln, "ordinal": ordinal})).one()
    if used:
        raise _numbering_problem("Этот порядковый номер уже использован отправителем. Укажите следующий номер.")
    floor = max(int(saved_floor or 0), cutover.last_external_ordinal if cutover is not None else 0)
    if ordinal is not None and int(ordinal) <= floor:
        raise _numbering_problem("Укажите порядковый номер выше последнего номера, учтённого при переходе в ERP.")
    facts = {"provider_code": provider_code, "shipper_gln": shipper_gln, "ordinal": ordinal}
    if cutover is not None:
        facts["cutover"] = cutover.model_dump(mode="json")
    if automatic:
        next_ordinal = max(int(latest or 0), floor) + 1
        if next_ordinal > _MAX_ORDINAL:
            raise _numbering_problem("Достигнут предел порядковых номеров ТТН‑1 для этого GLN.")
        number = f"{provider_code}-{shipper_gln}-{next_ordinal}"
        facts["ordinal"] = str(next_ordinal)
    return number, facts


class ElectronicReleaseBlocked(HTTPException):
    """A business reason that an electronic receipt cannot authorize issue."""


def _saved_operator_mode(snapshot):
    training = snapshot.get("training_only")
    if type(training) is not bool:
        raise ElectronicReleaseBlocked(409, "В сохранённой попытке не указан режим обмена. Проверьте её происхождение.")
    return training


def _require_product_fields(snapshot, *, training):
    if training:
        if not get_settings().environment.lower().startswith("dev"):
            raise ElectronicReleaseBlocked(403, "Учебная ТТН‑1 доступна только в тестовом контуре.")
        return
    products = snapshot.get("blrwbl_product_fields", [])
    incomplete = [row["invoice_line_no"] for row in products if row["missing_required"]]
    if incomplete or not products:
        customs_unresolved = any("ItemCustomCode" in row["missing_required"] for row in products)
        message = ("Сверьте коды ТН ВЭД отгружаемых партий. Партии с разными кодами оформите отдельно."
                   if customs_unresolved else "Для обмена проверьте обязательные товарные данные электронной ТТН‑1.")
        raise ElectronicReleaseBlocked(409, {
            "code": "electronic_waybill_product_fields_incomplete",
            "message": message,
            "invoice_lines": incomplete,
        })


async def require_electronic_release_basis(session, snapshot, cargo):
    _require_product_fields(snapshot, training=_saved_operator_mode(snapshot))
    saved_basis = snapshot.get("document_basis")
    try:
        current_basis = await electronic_document_basis(session, cargo)
    except HTTPException as exc:
        if exc.status_code not in {403, 404, 409}:
            raise
        raise ElectronicReleaseBlocked(409, "Не удалось сверить реквизиты отгрузки. Проверьте счёт и договор.") from exc
    if saved_basis != current_basis:
        raise ElectronicReleaseBlocked(409, "Суммы или реквизиты отгрузки изменились. Сверьте и оформите электронную ТТН‑1 заново.")


async def _access(session, core, user, org, document, identity):
    await _document_shipment_book_role(session, org, user)
    await _lock_shipment_installation(session, org)
    await _lock_read_only_sales_source(session, document)
    facts = await _read_only_source_claim(session, org, document, identity)
    actor = await _document_shipment_member(core, session, org, user)
    if not await electronic_schema(session):
        raise HTTPException(503, "Для электронной ТТН‑1 обновите схему склада.")
    return actor, facts


def _result(row, keys, id_key):
    fields = {key: getattr(row, key) for key in keys}
    if _digest(fields) != row.digest:
        reject("electronic_waybill_evidence_corrupt")
    return {id_key: row.id, "digest": row.digest, **fields}


def _submission(row):
    return _result(row, ("organization_id", "cargo_confirmation_id", "request_key", "request_digest",
                         "actor", "operator", "snapshot"), "submission_id")


def _receipt(row):
    return _result(row, ("organization_id", "submission_id", "operator", "reference", "decision", "snapshot"),
                   "receipt_id")


async def electronic_waybills(session, organization_id, invoice_ids, *, submission_id=None):
    """Project saved results for invoices already authorized by the sales register."""
    if not invoice_ids or not await electronic_schema(session):
        return []
    newest = aliased(CargoConfirmation)
    latest = (select(newest.id).where(newest.organization_id == CargoConfirmation.organization_id,
                                     newest.source_key == CargoConfirmation.source_key)
              .order_by(newest.revision.desc()).limit(1).scalar_subquery())
    query = (select(ElectronicWaybillSubmission, CargoConfirmation, ElectronicWaybillReceipt,
                    PhysicalShipmentAct, latest)
             .select_from(ElectronicWaybillSubmission)
             .join(CargoConfirmation, CargoConfirmation.id == ElectronicWaybillSubmission.cargo_confirmation_id)
             .outerjoin(ElectronicWaybillReceipt,
                        ElectronicWaybillReceipt.submission_id == ElectronicWaybillSubmission.id)
             .outerjoin(PhysicalShipmentAct, literal_column("wms.physical_shipment_act.electronic_waybill_receipt_id")
                        == ElectronicWaybillReceipt.id)
             .where(ElectronicWaybillSubmission.organization_id == organization_id,
                    CargoConfirmation.organization_id == organization_id,
                    CargoConfirmation.document_id.in_(invoice_ids))
             .order_by(CargoConfirmation.document_id, ElectronicWaybillSubmission.id.desc()))
    if submission_id is not None:
        query = query.where(ElectronicWaybillSubmission.id == submission_id)
    results = []
    for attempt, cargo, receipt, act, latest_id in (await session.execute(query)).all():
        saved = _submission(attempt)["snapshot"]
        confirmation = _cargo_confirmation_result(cargo)
        if (saved["cargo_confirmation_digest"] != confirmation["digest"]
                or saved["packaging"] != confirmation["packaging"] or saved["cargo"] != confirmation["cargo"]):
            reject("electronic_waybill_cargo_mismatch")
        decision = "pending"
        if receipt is not None:
            reply = _receipt(receipt)["snapshot"]
            if (receipt.organization_id != organization_id or receipt.operator != attempt.operator
                    or reply["attempt_digest"] != attempt.digest or reply["attempt_key"] != attempt.request_key
                    or reply["decision"] != receipt.decision):
                reject("electronic_waybill_operator_receipt_mismatch")
            decision = receipt.decision
        if act is not None:
            if decision != "accepted" or (act.organization_id, act.document_id, act.source_key) != (
                organization_id, cargo.document_id, cargo.source_key,
            ):
                reject("electronic_waybill_act_mismatch")
            status = "issued"
        else:
            status = "superseded" if cargo.id != latest_id and decision != "rejected" else decision
        result = {
            "id": attempt.id, "document_id": cargo.document_id, "number": saved["document_number"],
            "date": saved["cargo"]["operation_date"], "status": status, "cargo_revision": cargo.revision,
            "act_id": act.id if act is not None else None,
        }
        if submission_id is not None:
            result.update(
                document_version=saved["cargo"]["document_version"], packaging=saved["packaging"],
                lines=[{key: line[key] for key in ("line_no", "sku_code", "qty")} for line in saved["cargo"]["lines"]],
            )
            route = saved.get("route_basis")
            if route:
                result["document_transport"] = {"destination": route["unloading"]["address"]}
        results.append(result)
    return results


async def _active_cargo(session, org, document, source_key, confirmation_id, digest, facts):
    from modules.sales.deal_loss import pending as loss_pending

    cargo = await _latest_cargo_confirmation(session, org, source_key)
    if (cargo is None or cargo.document_id != document or cargo.id != confirmation_id or cargo.digest != digest
            or not facts["fulfillment_allowed"] or await loss_pending(session, facts["deal_id"])
            or await lookup(session, org, document, source_key) is not None):
        reject("electronic_waybill_basis_changed")
    return cargo


async def _active_paper(session, cargo_id):
    return await session.scalar(select(PaperWaybillRegistration.id).where(
        PaperWaybillRegistration.cargo_confirmation_id == cargo_id,
        ~select(PaperWaybillCancellation.registration_id).where(
            PaperWaybillCancellation.registration_id == PaperWaybillRegistration.id,
        ).exists(),
    ).limit(1))


async def has_active_electronic_waybill(session, cargo_id):
    if not await electronic_schema(session):
        return False
    return bool(await session.scalar(text("SELECT wms.has_active_electronic_waybill(:id)"), {"id": cargo_id}))


async def submit_electronic_waybill(org: int, document: int, data: ElectronicWaybillInput, response: Response,
                                   session=Depends(get_session), core=Depends(get_core),
                                   user=Depends(get_current_user)):
    try:
        actor, facts = await _access(session, core, user, org, document, data)
        request_key = str(data.request_key)
        request_digest = _digest({"document_id": document, **data.model_dump(mode="json", exclude_none=True)})
        response.headers["Cache-Control"] = "private, no-store"
        replay = await session.scalar(select(ElectronicWaybillSubmission).where(
            ElectronicWaybillSubmission.organization_id == org, ElectronicWaybillSubmission.request_key == request_key,
        ))
        if replay is not None:
            if replay.request_digest != request_digest or replay.actor != actor:
                reject("electronic_waybill_request_conflict")
            return _submission(replay)
        adapter = _operator(core)
        cargo = await _active_cargo(session, org, document, data.source_key, data.cargo_confirmation_id,
                                    data.expected_cargo_confirmation_digest, facts)
        if await _active_paper(session, cargo.id):
            reject("electronic_waybill_paper_registered")
        if await has_active_electronic_waybill(session, cargo.id):
            reject("electronic_waybill_already_pending_or_accepted")
        confirmed = _cargo_confirmation_result(cargo)
        confirmed_cargo = confirmed["cargo"]
        current_digests = await locked_cargo_reservation_digests(session, org, facts)
        if current_digests != (confirmed_cargo["reservation_digest"], confirmed_cargo["remaining_digest"]):
            raise HTTPException(409, {
                "code": "electronic_waybill_stale_cargo",
                "message": "Из-за изменения резерва номер электронной ТТН‑1 не присвоен.",
            })
        basis = await electronic_document_basis(session, confirmed_cargo)
        batches = await electronic_batch_basis(session, core.services.wms_reservations, confirmed_cargo)
        training = _training_operator(adapter)
        if training and data.document_number is None:
            raise HTTPException(422, "Укажите номер учебной ТТН‑1.")
        message_id = data.request_key.hex
        header = blrwbl_header_fields(message_id, data.document_number, confirmed_cargo, basis, datetime.now(UTC))
        parties = blrwbl_party_fields(basis)
        route = data.route.model_dump(mode="json") if data.route is not None else None
        route_fields = blrwbl_route_fields(route)
        fields = {
            "organization_id": org, "cargo_confirmation_id": cargo.id, "request_key": request_key,
            "request_digest": request_digest, "actor": actor, "operator": adapter.name,
            "snapshot": {
                "kind": "ttn", "document_number": data.document_number, "cargo_confirmation_digest": cargo.digest,
                "training_only": training,
                "message_identity": {"type": "BLRWBL", "document_id": message_id},
                "blrwbl_header_fields": header,
                "blrwbl_party_fields": parties,
                "blrwbl_route_fields": route_fields,
                "cargo": confirmed_cargo, "packaging": confirmed["packaging"],
                "document_basis": basis,
                "blrwbl_product_fields": blrwbl_product_fields(basis["lines"], confirmed["packaging"], batches),
                "blrwbl_batch_basis": batches,
                "blrwbl_total_fields": blrwbl_total_fields(basis, confirmed["packaging"]),
            },
        }
        if route is not None:
            fields["snapshot"]["route_basis"] = route
        _require_product_fields(fields["snapshot"], training=training)
        if data.document_number is None:
            header["missing_required"].remove("DeliveryNoteID")
        missing = header["missing_required"] + parties["missing_required"] + route_fields["missing_required"]
        if not training and missing:
            party_labels = {"Shipper.GLN": "отправителя", "Receiver.GLN": "получателя"}
            missing_parties = [party_labels[field] for field in parties["missing_required"]]
            messages = []
            if header["missing_required"]:
                messages.append("Для обмена проверьте номер накладной и основание отпуска.")
            if missing_parties:
                messages.append("В выпущенном счёте нет подтверждённого GLN " + " и ".join(missing_parties) + ".")
            if route_fields["missing_required"]:
                messages.append("Укажите подтверждённые GLN и адреса пунктов погрузки и разгрузки.")
            raise HTTPException(409, {
                "code": "electronic_waybill_header_fields_incomplete",
                "message": " ".join(messages),
                "fields": missing,
            })
        if not training:
            document_number, number_identity = await _reserve_waybill_number(
                session, adapter, data.document_number, basis["consignor"]["gln"],
            )
            # 25 decimal digits fit in 21 hexadecimal digits. The reserved sender
            # ordinal is independent of the request key and of the provider.
            message_id = f"W{number_identity['shipper_gln']}{int(number_identity['ordinal']):021X}"
            fields["snapshot"]["document_number"] = document_number
            fields["snapshot"]["number_identity"] = number_identity
            fields["snapshot"]["message_identity"]["document_id"] = message_id
            header["fields"]["DeliveryNoteID"] = document_number
            header["fields"]["DocumentID"] = message_id
        row = ElectronicWaybillSubmission(**fields, digest=_digest(fields))
        session.add(row)
        await session.flush()
        result = _submission(row)
        await session.commit()
        return result
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


async def check_electronic_waybill(org: int, document: int, submission_id: int, data: ElectronicCheckInput,
                                  response: Response, session=Depends(get_session), core=Depends(get_core),
                                  user=Depends(get_current_user)):
    try:
        _, facts = await _access(session, core, user, org, document, data)
        row = await session.get(ElectronicWaybillSubmission, submission_id)
        cargo = (await session.get(CargoConfirmation, row.cargo_confirmation_id)
                 if row is not None and row.organization_id == org else None)
        if cargo is None or cargo.organization_id != org or cargo.document_id != document:
            raise HTTPException(404, "Отправка электронной ТТН‑1 не найдена.")
        latest = _submission(row)
        if row.digest != data.expected_attempt_digest:
            reject("electronic_waybill_basis_changed")
        response.headers["Cache-Control"] = "private, no-store"
        saved = await session.scalar(select(ElectronicWaybillReceipt).where(
            ElectronicWaybillReceipt.submission_id == row.id,
        ))
        if saved is not None:
            return _receipt(saved)
        await _active_cargo(session, org, document, cargo.source_key, cargo.id, cargo.digest, facts)
        adapter = _operator(core)
        training = _training_operator(adapter)
        snapshot = latest["snapshot"]
        if adapter.name != row.operator or _saved_operator_mode(snapshot) != training:
            reject("electronic_waybill_operator_changed")
        number_identity = snapshot.get("number_identity")
        if number_identity is not None and getattr(adapter, "edi_provider_code", None) != number_identity["provider_code"]:
            reject("electronic_waybill_operator_changed")
        _require_product_fields(snapshot, training=training)
        raw = await adapter.verified_reply(deepcopy(latest))
        if raw is None:
            return {"decision": "pending", "submission_id": row.id}
        try:
            reply = OperatorReply.model_validate(raw)
        except ValidationError as exc:
            raise HTTPException(502, "Оператор вернул некорректную квитанцию.") from exc
        if (reply.organization_id != org or str(reply.attempt_key) != row.request_key
                or reply.attempt_digest != row.digest
                or (reply.decision == "rejected" and (not reply.reason or reply.evidence is not None))):
            reject("electronic_waybill_operator_receipt_mismatch")
        identity = latest["snapshot"].get("message_identity")
        if reply.decision == "accepted" and identity is not None:
            if (reply.evidence is None or reply.evidence.subject_type != identity["type"]
                    or reply.evidence.subject_document_id != identity["document_id"]):
                raise HTTPException(409, "Квитанция оператора не подтверждает получение этой электронной ТТН‑1.")
        existing_reference = await session.scalar(select(ElectronicWaybillReceipt.id).where(
            ElectronicWaybillReceipt.organization_id == org, ElectronicWaybillReceipt.operator == adapter.name,
            ElectronicWaybillReceipt.reference == reply.reference,
        ))
        if existing_reference is not None:
            reject("electronic_waybill_operator_receipt_conflict")
        fields = {
            "organization_id": org, "submission_id": row.id, "operator": adapter.name, "reference": reply.reference,
            "decision": reply.decision,
            "snapshot": reply.model_dump(mode="json", exclude={"evidence"} if reply.evidence is None else None),
        }
        receipt = ElectronicWaybillReceipt(**fields, digest=_digest(fields))
        session.add(receipt)
        await session.flush()
        result = _receipt(receipt)
        await session.commit()
        return result
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


async def validate_electronic_issue(session, org, source, data, basis, mode):
    if not await electronic_schema(session):
        raise HTTPException(503, "Для выдачи по электронной ТТН‑1 обновите схему склада.")
    expected = data.electronic_waybill
    reply = await session.get(ElectronicWaybillReceipt, expected.receipt_id)
    attempt = (await session.get(ElectronicWaybillSubmission, reply.submission_id)
               if reply is not None and reply.organization_id == org else None)
    cargo = await _latest_cargo_confirmation(session, org, data.source_key)
    if (mode != "wms" or attempt is None or cargo is None or attempt.organization_id != org
            or attempt.cargo_confirmation_id != cargo.id or reply.digest != expected.digest
            or reply.decision != "accepted"):
        reject("electronic_waybill_acceptance_required")
    confirmed = _cargo_confirmation_result(cargo)
    if (_receipt(reply)["snapshot"]["attempt_digest"] != _submission(attempt)["digest"]
            or attempt.snapshot["cargo_confirmation_digest"] != cargo.digest
            or attempt.snapshot["cargo"] != confirmed["cargo"]
            or confirmed["cargo"] != _cargo_value(org, source, data, basis)):
        reject("electronic_waybill_basis_changed")
    await require_electronic_release_basis(session, attempt.snapshot, confirmed["cargo"])
    await session.execute(text("SELECT set_config('wms.electronic_waybill_release', :digest, true)"),
                          {"digest": reply.digest})


async def verify_electronic_replay(session, act, expected):
    if not await electronic_schema(session):
        if expected is not None:
            reject("physical_request_conflict")
        return
    saved = (await session.execute(text("""
        SELECT r.id, r.digest FROM wms.physical_shipment_act a
        JOIN wms.electronic_waybill_receipt r ON r.id=a.electronic_waybill_receipt_id WHERE a.id=:act_id
    """), {"act_id": act.id})).one_or_none()
    if saved != ((expected.receipt_id, expected.digest) if expected else None):
        reject("physical_request_conflict")
