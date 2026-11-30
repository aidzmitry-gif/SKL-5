"""Read the latest confirmed cargo and saved waybill result under current access."""

from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, text
from sqlalchemy.orm import aliased

from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.runtime.deps import get_core, get_session
from core.services.auth import get_current_user, require_permission
from modules.sales.deal_loss import pending as loss_pending
from modules.wms.electronic_waybills import (
    ElectronicReleaseBlocked,
    ElectronicWaybillReceipt,
    ElectronicWaybillSubmission,
    _receipt,
    _submission,
    electronic_schema,
    require_electronic_release_basis,
)
from modules.wms.invoice_reservations import InvoiceReservation
from modules.wms.invoice_shipments import (
    CargoConfirmation,
    CargoConfirmationInput,
    PaperWaybillCancellation,
    PaperWaybillPrintDraft,
    PaperWaybillRegistration,
    PaperWaybillTransport,
    PhysicalShipmentAct,
    ShipmentExecutionContext,
    ShipmentIdentity,
    ShipmentInput,
    _cargo_confirmation_result,
    _latest_cargo_confirmation,
    _lock_read_only_sales_source,
    _lock_shipment_installation,
    _paper_waybill_cancellation_result,
    _paper_waybill_result,
    _paper_waybill_schema,
    _read_only_original_claim,
    _read_only_source_claim,
    _require_cargo_confirmation_schema,
    _require_current_shipment_context,
    _shipment_execution_context,
    act_result,
    commit_wms_shipment,
    lock_warehouse_read_scope,
    locked_cargo_reservation_digests,
    lookup,
    preview,
    record_cargo_confirmation,
    reject,
    source_facts,
)
from modules.wms.models import WarehouseDirectory
from modules.wms.paper_waybill_access import paper_book_scope, paper_waybill_member
from modules.wms.paper_waybill_blanks import (
    BlankIdentity,
    BlankProofUnavailable,
    confirmed_unused_blanks,
    require_blank_proof,
)
from modules.wms.warehouse_access import (
    lock_warehouse_access_scope_for_names,
    resolve_warehouse_access_scope,
)
from modules.wms.waybill_document_basis import paper_recipient_directory


class PaperWaybillPreviewRequest(PaperWaybillPrintDraft):
    blank: BlankIdentity | None = None

router = APIRouter(tags=["Подтверждённый груз"])
_WAREHOUSE_CARGO = "/organizations/{org}/invoices/{document}/physical-shipments/cargo/{key}"
_WAREHOUSE_PREPARATION = "/organizations/{org}/invoices/{document}/physical-shipments/cargo-preparation"


class CargoIssueInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation_id: int = Field(gt=0, strict=True)
    confirmation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    waybill_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    execution_context: ShipmentExecutionContext


class CargoPackagingCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    confirmation_id: int = Field(gt=0, strict=True)
    confirmation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    execution_context: ShipmentExecutionContext
    request_key: UUID
    places: int = Field(gt=0, le=1_000_000, strict=True)
    gross_mass_kg: Decimal = Field(gt=0, max_digits=14, decimal_places=3, allow_inf_nan=False)
    correction_reason: str = Field(min_length=1, max_length=1000)


def _validate_cargo(record, facts):
    confirmed = _cargo_confirmation_result(record)
    cargo = confirmed["cargo"]
    if (cargo["organization_id"], cargo["deal_id"], cargo["document_id"], cargo["document_version"],
            cargo["content_sha256"], cargo["source_key"]) != (
        facts["organization_id"], facts["deal_id"], facts["document_id"], facts["version"],
        facts["content_sha256"], record.source_key,
    ):
        reject("cargo_confirmation_basis_changed")
    return confirmed


def _validate_snapshot(document, confirmed):
    if (document["cargo_confirmation_digest"] != confirmed["digest"]
            or document["cargo"] != confirmed["cargo"] or document["packaging"] != confirmed["packaging"]):
        reject("waybill_workflow_cargo_changed")


async def _cargo_warehouse_access(session, core, user, org, cargo, permission, *, include_inactive=True):
    lines = cargo["lines"]
    if not isinstance(lines, list) or not lines or any(
        not isinstance(line, dict) or not isinstance(line.get("warehouse"), str)
        or not line["warehouse"].strip() or len(line["warehouse"]) > 128 for line in lines
    ):
        raise HTTPException(403, "Нет доступа к складским данным")
    names = tuple(sorted({line["warehouse"] for line in lines}))
    scope = await lock_warehouse_read_scope(
        session, core, user, org, names, required_permission=permission, include_inactive=include_inactive,
    )
    by_name = dict(zip(scope.warehouse_names, scope.warehouse_ids, strict=True))
    if any("warehouse_id" in line and line["warehouse_id"] != by_name[line["warehouse"]] for line in lines):
        raise HTTPException(403, "Нет доступа к складским данным")
    return scope


async def _paper(session, record, confirmed, *, include_transport=False):
    pair = (await session.execute(
        select(PaperWaybillRegistration, PaperWaybillCancellation)
        .outerjoin(PaperWaybillCancellation, PaperWaybillCancellation.registration_id == PaperWaybillRegistration.id)
        .where(PaperWaybillRegistration.organization_id == record.organization_id,
               PaperWaybillRegistration.cargo_confirmation_id == record.id)
        .order_by(PaperWaybillRegistration.id.desc()).limit(1)
    )).one_or_none()
    if pair is None:
        return None
    row, cancelled = pair
    saved = _paper_waybill_result(row)
    _validate_snapshot(saved["snapshot"], confirmed)
    if cancelled is not None:
        _paper_waybill_cancellation_result(cancelled)
        if cancelled.organization_id != record.organization_id or cancelled.registration_digest != row.digest:
            reject("paper_waybill_cancellation_corrupt")
    result = {
        "kind": row.kind, "series": row.series, "number": row.number, "state": "cancelled" if cancelled else "registered",
        "registration_id": row.id, "digest": saved["digest"],
    }
    if include_transport and cancelled is None:
        result["transport"] = saved["snapshot"].get("transport")
        result["handover"] = saved["snapshot"].get("handover")
        result["goods_amounts"] = saved["snapshot"].get("goods_amounts")
        result["goods_origins"] = saved["snapshot"].get("goods_origins")
        result["contract_basis"] = saved["snapshot"].get("contract_basis")
        result["sender_address"] = saved["snapshot"].get("sender_address")
        result["recipient"] = saved["snapshot"].get("recipient")
    return result


async def _electronic(session, record, confirmed, *, accounting):
    pair = (await session.execute(
        select(ElectronicWaybillSubmission, ElectronicWaybillReceipt)
        .outerjoin(ElectronicWaybillReceipt, ElectronicWaybillReceipt.submission_id == ElectronicWaybillSubmission.id)
        .where(ElectronicWaybillSubmission.organization_id == record.organization_id,
               ElectronicWaybillSubmission.cargo_confirmation_id == record.id)
        .order_by(ElectronicWaybillSubmission.id.desc()).limit(1)
    )).one_or_none()
    if pair is None:
        return None, None
    row, receipt = pair
    saved = _submission(row)
    _validate_snapshot(saved["snapshot"], confirmed)
    result = {
        "number": saved["snapshot"]["document_number"], "state": "pending",
        "submission_id": row.id, "attempt_digest": saved["digest"],
        "receipt_id": None, "digest": None,
    }
    if receipt is not None:
        reply = _receipt(receipt)["snapshot"]
        if (receipt.organization_id != record.organization_id or receipt.operator != row.operator
                or reply["attempt_digest"] != row.digest or reply["attempt_key"] != row.request_key
                or reply["decision"] != receipt.decision):
            reject("electronic_waybill_operator_receipt_mismatch")
        result.update(state=receipt.decision, receipt_id=receipt.id, digest=receipt.digest)
        if accounting:
            result.update(reason=reply["reason"])
    return result, saved["snapshot"]


def _cargo_reservation_check(session, org, source):
    # An Accounting page lists several cargo records for one locked invoice.
    current = None

    async def changed(cargo):
        nonlocal current
        if current is None:
            current = await locked_cargo_reservation_digests(session, org, source)
        return current != (cargo["reservation_digest"], cargo["remaining_digest"])

    return changed


async def _workflow(session, record, confirmed, *, accounting, paper_supported, electronic_supported, active,
                    include_paper_transport=False, verify_release=True, reservation_changed=None):
    paper = await _paper(session, record, confirmed, include_transport=include_paper_transport) if paper_supported else None
    electronic, snapshot = (await _electronic(session, record, confirmed, accounting=accounting)
                            if electronic_supported else (None, None))
    paper_ready = paper is not None and paper["state"] == "registered"
    electronic_ready = electronic is not None and electronic["state"] == "accepted"
    pending = electronic is not None and electronic["state"] == "pending"
    if paper_ready and (electronic_ready or pending):
        reject("waybill_workflow_multiple_channels")
    act = await lookup(session, record.organization_id, record.document_id, record.source_key)
    release = None
    if act is not None:
        if act.document_id != record.document_id:
            reject("waybill_workflow_act_mismatch")
        await _read_only_original_claim(session, record.organization_id, act)
        if electronic_supported or paper_supported:
            links = (await session.execute(text("""
                SELECT to_jsonb(a)->>'paper_waybill_id', to_jsonb(a)->>'electronic_waybill_receipt_id'
                FROM wms.physical_shipment_act a WHERE a.id=:id
            """), {"id": act.id})).one()
            expected = (str(paper["registration_id"]) if paper_ready else None,
                        str(electronic["receipt_id"]) if electronic_ready else None)
            if links != expected or links == (None, None):
                reject("waybill_workflow_act_mismatch")
        state = "issued"
    elif not active:
        state = "blocked"
    elif paper_ready:
        state = "document_confirmed"
        release = {"paper_waybill": {"registration_id": paper["registration_id"], "digest": paper["digest"]}}
        if verify_release:
            try:
                await require_blank_proof(
                    session, record.organization_id, paper["kind"], paper["series"], paper["number"],
                    date.fromisoformat(confirmed["cargo"]["operation_date"]), read_only=True,
                )
            except BlankProofUnavailable as exc:
                paper["release_block_reason"] = exc.detail
                state = "blocked"
                release = None
    elif electronic_ready:
        state = "document_confirmed"
        release = {"electronic_waybill": {"receipt_id": electronic["receipt_id"], "digest": electronic["digest"]}}
        if verify_release:
            try:
                await require_electronic_release_basis(session, snapshot, confirmed["cargo"])
            except ElectronicReleaseBlocked as exc:
                detail = exc.detail
                electronic["release_block_reason"] = detail if isinstance(detail, str) else detail["message"]
                state = "blocked"
                release = None
    else:
        state = "awaiting_operator" if pending else "needs_document"
    cargo_block_reason = None
    if (reservation_changed is not None and state in {"needs_document", "document_confirmed"}
            and await reservation_changed(confirmed["cargo"])):
        if electronic_ready:
            cargo_block_reason = (
                "Резерв по счёту изменился. Бухгалтеру нужно сверить эту ТТН‑1 у оператора перед повторным оформлением."
            )
        else:
            cargo_block_reason = (
                "Остаток по счёту изменился. Отмените регистрацию в бухгалтерии и подготовьте груз заново."
                if paper_ready else "Остаток по счёту изменился. Подготовьте груз заново из резервов по счёту."
            )
        release = None
        state = "blocked"
    return {
        "state": state, "confirmation_id": record.id, "revision": record.revision,
        "digest": confirmed["digest"], "cargo_digest": confirmed["cargo_digest"],
        "cargo": confirmed["cargo"], "packaging": confirmed["packaging"],
        "paper": paper, "electronic": electronic, "release": release, "act_id": act.id if act is not None else None,
        **({"cargo_block_reason": cargo_block_reason} if cargo_block_reason else {}),
    }


def _no_cache(response):
    response.headers["Cache-Control"] = "private, no-store"


async def open_cargo_for_sales(session, core, exact, deal_id):
    """Describe open cargo for an invoice already scoped by the Sales register."""
    from modules.wms.paper_waybill_print_handoff import sales_print_handoff

    try:
        await _require_cargo_confirmation_schema(session)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        return []
    org, document = exact.organization_id, exact.document_id
    later = aliased(CargoConfirmation)
    records = (await session.scalars(select(CargoConfirmation).where(
        CargoConfirmation.organization_id == org, CargoConfirmation.document_id == document,
        ~select(later.id).where(later.organization_id == org, later.source_key == CargoConfirmation.source_key,
                                later.revision > CargoConfirmation.revision).exists(),
        ~select(PhysicalShipmentAct.id).where(PhysicalShipmentAct.organization_id == org,
                                             PhysicalShipmentAct.source_key == CargoConfirmation.source_key).exists(),
    ).order_by(CargoConfirmation.id))).all()
    if not records:
        return []
    try:
        await _lock_shipment_installation(session, org)
        await _lock_read_only_sales_source(session, document)
        facts = await _read_only_source_claim(session, org, document, ShipmentIdentity(
            expected_version=exact.expected_version, expected_content_sha256=exact.expected_content_sha256,
        ))
        if facts["deal_id"] != deal_id:
            reject("cargo_confirmation_basis_changed")
    except HTTPException as exc:
        if exc.status_code not in {403, 404, 409}:
            raise
        return [{"id": record.id, "state": "review"} for record in records]
    active = facts["fulfillment_allowed"] and not await loss_pending(session, deal_id)
    paper_supported = await _paper_waybill_schema(session)
    electronic_supported = await electronic_schema(session)
    reservation_changed = _cargo_reservation_check(session, org, facts)
    result = []
    for record in records:
        item = {"id": record.id, "state": "review"}
        try:
            confirmed = _validate_cargo(record, facts)
            cargo = confirmed["cargo"]
            workflow = await _workflow(session, record, confirmed, accounting=False,
                                       paper_supported=paper_supported, electronic_supported=electronic_supported,
                                       active=active, reservation_changed=reservation_changed)
            item["lines"] = [{key: line[key] for key in ("line_no", "warehouse", "qty")} for line in cargo["lines"]]
            if workflow["state"] == "document_confirmed" and workflow["release"]:
                names = {line["warehouse"] for line in cargo["lines"]}
                warehouses = dict((await session.execute(select(WarehouseDirectory.name, WarehouseDirectory.id).where(
                    WarehouseDirectory.organization_id == org, WarehouseDirectory.name.in_(names),
                    WarehouseDirectory.is_active.is_(True),
                ))).all())
                if names == warehouses.keys() and all(
                    line.get("warehouse_id", warehouses[line["warehouse"]]) == warehouses[line["warehouse"]]
                    for line in cargo["lines"]
                ):
                    item.update(state="ready", waybill=_stored_waybill(workflow)[1])
            elif workflow["state"] == "needs_document":
                item.update(await sales_print_handoff(session, core, org, record, confirmed, facts, workflow))
            elif workflow["state"] == "awaiting_operator":
                item["state"] = "office"
        except HTTPException as exc:
            if exc.status_code not in {403, 404, 409}:
                raise
        result.append(item)
    return result


async def list_cargo_for_accounting(
    response: Response, org: int = Path(gt=0), document: int = Path(gt=0),
    expected_version: int = Query(gt=0), expected_content_sha256: str = Query(pattern=r"^[0-9a-f]{64}$"),
    source_key: UUID | None = None, before_id: int | None = Query(default=None, gt=0),
    limit: int = Query(default=25, ge=1, le=100), include_paper_recipient: bool = Query(default=False),
    session=Depends(get_session), core=Depends(get_core),
    user=Depends(get_current_user),
):
    """Find exact confirmed cargo for the selected immutable invoice."""
    _no_cache(response)
    try:
        office = await paper_book_scope(session, org, user)
        await _lock_shipment_installation(session, org)
        await _lock_read_only_sales_source(session, document)
        facts = await _read_only_source_claim(session, org, document, ShipmentIdentity(
            expected_version=expected_version, expected_content_sha256=expected_content_sha256,
        ))
        await paper_waybill_member(core, session, org, user, office=office)
        await _require_cargo_confirmation_schema(session)
        later = aliased(CargoConfirmation)
        query = select(CargoConfirmation).where(
            CargoConfirmation.organization_id == org, CargoConfirmation.document_id == document,
            ~select(later.id).where(later.organization_id == org, later.source_key == CargoConfirmation.source_key,
                                    later.revision > CargoConfirmation.revision).exists(),
        )
        if source_key is not None:
            query = query.where(CargoConfirmation.source_key == str(source_key))
        if before_id is not None:
            query = query.where(CargoConfirmation.id < before_id)
        rows = (await session.scalars(query.order_by(CargoConfirmation.id.desc()).limit(limit + 1))).all()
        active = facts["fulfillment_allowed"] and not await loss_pending(session, facts["deal_id"])
        paper_supported = await _paper_waybill_schema(session)
        electronic_supported = await electronic_schema(session)
        reservation_changed = _cargo_reservation_check(session, org, facts)
        items = [
            await _workflow(session, row, _validate_cargo(row, facts), accounting=not office,
                            paper_supported=paper_supported, electronic_supported=electronic_supported, active=active,
                            reservation_changed=reservation_changed)
            for row in rows[:limit]
        ]
        result = {"organization_id": org, "document_id": document, "items": items,
                  "next_before_id": rows[limit - 1].id if len(rows) > limit else None}
        if include_paper_recipient:
            result["paper_recipient"] = await paper_recipient_directory(session, org, items[0]["cargo"]) if items else None
        return result
    except Exception as exc:
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
    finally:
        await session.rollback()


async def _paper_cargo_context(session, core, user, org, document, key, confirmation_id, confirmation_digest):
    office = await paper_book_scope(session, org, user)
    await _lock_shipment_installation(session, org)
    await _lock_read_only_sales_source(session, document)
    actor = await paper_waybill_member(core, session, org, user, office=office)
    await _require_cargo_confirmation_schema(session)
    record = await _latest_cargo_confirmation(session, org, str(key))
    if record is None or record.document_id != document:
        raise HTTPException(404, "Подтверждённый груз не найден в выбранном счёте.")
    if (record.id, record.digest) != (confirmation_id, confirmation_digest):
        raise HTTPException(409, "Редакция груза изменилась. Обновите экран оформления.")
    cargo = _cargo_confirmation_result(record)["cargo"]
    facts = await _read_only_source_claim(session, org, document, ShipmentIdentity(
        expected_version=cargo["document_version"], expected_content_sha256=cargo["content_sha256"],
    ))
    confirmed = _validate_cargo(record, facts)
    state = await _workflow(
        session, record, confirmed, accounting=not office,
        paper_supported=await _paper_waybill_schema(session),
        electronic_supported=await electronic_schema(session),
        active=facts["fulfillment_allowed"] and not await loss_pending(session, facts["deal_id"]),
        include_paper_transport=True,
    )
    return office, actor, confirmed, facts, state


def _paper_draft_parts(draft, kind, operation_date):
    blank = draft.blank
    transport = draft.model_dump(mode="json", exclude={"handover", "blank"}, exclude_none=True)
    if kind == "tn" and (transport or (blank is None and draft.handover is None)):
        raise HTTPException(422, "Для ТН-2 указываются только сведения о передаче товара.")
    if blank is not None:
        if blank.kind != kind or blank.document_date.isoformat() != operation_date:
            raise HTTPException(409, "Вид бланка или дата не совпадают с накладной по этому грузу.")
        if kind == "ttn":
            try:
                PaperWaybillTransport.model_validate(transport)
            except ValidationError as exc:
                raise HTTPException(422, "Заполните все требуемые реквизиты перевозки для ТТН-1.") from exc
        if draft.handover is not None:
            try:
                draft.handover.require_complete_authority(blank.document_date)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
    handover = draft.handover.model_dump(mode="json", exclude_none=True) if draft.handover is not None else None
    return transport if kind == "ttn" else None, handover, blank


async def _current_paper_draft_proof(session, org, facts, cargo, blank):
    reservation_changed = _cargo_reservation_check(session, org, facts)
    if await reservation_changed(cargo):
        raise HTTPException(409, "Остаток по счёту изменился. Подготовьте груз заново из резервов по счёту.")
    if blank is None:
        return None
    proof = await require_blank_proof(
        session, org, blank.kind, blank.series, blank.number, blank.document_date,
        read_only=True, require_unused=True,
    )
    if proof is None:
        raise HTTPException(503, "Проверка бланка недоступна для этой версии склада.")
    return proof


async def paper_cargo_blank_options(
    response: Response, org: int = Path(gt=0), document: int = Path(gt=0), key: UUID = Path(),
    kind: Literal["tn", "ttn"] = Query(), confirmation_id: int = Query(gt=0),
    confirmation_digest: str = Query(pattern=r"^[0-9a-f]{64}$"),
    number_prefix: str | None = Query(default=None, pattern=r"^[0-9]{1,32}$"),
    limit: int = Query(default=50, ge=1, le=100),
    session=Depends(get_session), core=Depends(get_core), user=Depends(get_current_user),
):
    """List verified blank candidates for the exact current cargo."""
    _no_cache(response)
    try:
        _, _, confirmed, facts, state = await _paper_cargo_context(
            session, core, user, org, document, key, confirmation_id, confirmation_digest,
        )
        if state["state"] != "needs_document" or state.get("cargo_block_reason"):
            raise HTTPException(409, "Для этого груза нельзя выбрать бланк. Обновите экран оформления.")
        cargo = confirmed["cargo"]
        await _current_paper_draft_proof(session, org, facts, cargo, None)
        return await confirmed_unused_blanks(
            session, org, kind, date.fromisoformat(cargo["operation_date"]), number_prefix, limit,
        )
    except Exception as exc:
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
    finally:
        await session.rollback()


async def paper_cargo_preview(
    request: Request,
    org: int = Path(gt=0), document: int = Path(gt=0), key: UUID = Path(),
    kind: Literal["tn", "ttn"] = Query(),
    confirmation_id: int = Query(gt=0), confirmation_digest: str = Query(pattern=r"^[0-9a-f]{64}$"),
    registration_id: int | None = Query(default=None, gt=0),
    registration_digest: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
    layout: Literal["inline", "appendix"] | None = Query(default=None),
    draft_transport: PaperWaybillPreviewRequest | None = None,
    session=Depends(get_session), core=Depends(get_core), user=Depends(get_current_user),
):
    """Print preparation for an exact confirmed cargo, without registering a blank."""
    from modules.wms.waybill_print_preview import build_print_preview, paper_preview_response

    try:
        _, _, confirmed, facts, state = await _paper_cargo_context(
            session, core, user, org, document, key, confirmation_id, confirmation_digest,
        )
        cargo = confirmed["cargo"]
        paper = state["paper"]
        printed_draft = None
        printed_handover = None
        checked_blank = None
        if request.method == "POST":
            if registration_id is not None or registration_digest is not None or draft_transport is None:
                raise HTTPException(422, "Черновик бумажной накладной доступен до регистрации.")
            if state["state"] != "needs_document":
                raise HTTPException(409, "Состояние груза изменилось. Обновите экран оформления.")
            printed_draft, printed_handover, checked_blank = _paper_draft_parts(draft_transport, kind, cargo["operation_date"])
        if (registration_id is None) != (registration_digest is None):
            raise HTTPException(422, "Укажите номер записи регистрации и её контрольную сумму вместе.")
        registered_form = paper is not None and paper["state"] == "registered" and paper["kind"] == kind
        if registered_form and registration_id is None:
            raise HTTPException(409, "Накладная уже зарегистрирована. Обновите экран оформления.")
        if registration_id is not None and (
            not registered_form
            or (paper["registration_id"], paper["digest"]) != (registration_id, registration_digest)
        ):
            raise HTTPException(409, "Регистрация изменилась или отменена. Откройте актуальный печатный вид.")
        if state["state"] == "needs_document":
            await _current_paper_draft_proof(session, org, facts, cargo, checked_blank)
        elif not registered_form or (
            state["state"] not in {"document_confirmed", "issued"}
            and not (state["state"] == "blocked" and registration_id is not None)
        ):
            raise HTTPException(409, "Этот груз сейчас недоступен для печатной сверки выбранной формы.")
        body = await build_print_preview(
            session, core, confirmed, state, kind,
            draft_transport=printed_draft, draft_handover=printed_handover,
            checked_number=f"{checked_blank.series} {checked_blank.number}" if checked_blank is not None else None,
            locked_layout=layout,
        )
        return paper_preview_response(body)
    except Exception as exc:
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
    finally:
        await session.rollback()


async def _warehouse_handoff(session, core, user, org, document, key, *, for_issue=False, include_inactive=True):
    actor = await core.services.accounting.source_member(session, org, user)
    installation = await _lock_shipment_installation(session, org)
    await _require_cargo_confirmation_schema(session)
    record = await _latest_cargo_confirmation(session, org, key)
    if record is None or record.document_id != document:
        raise HTTPException(404, "Подтверждённый груз не найден в выбранном счёте.")
    cargo = _cargo_confirmation_result(record)["cargo"]
    identity = ShipmentIdentity(expected_version=cargo["document_version"], expected_content_sha256=cargo["content_sha256"])
    existing = await lookup(session, org, document, key)
    if for_issue and existing is None:
        facts = await source_facts(session, core, org, document, identity, "fulfill")
    else:
        await _lock_read_only_sales_source(session, document)
        facts = await _read_only_source_claim(session, org, document, identity)
    confirmed = _validate_cargo(record, facts)
    permission = "wms.count" if for_issue and existing is None else "wms.read"
    scope = await _cargo_warehouse_access(session, core, user, org, cargo, permission, include_inactive=include_inactive)
    workflow = await _workflow(
        session, record, confirmed, accounting=False, paper_supported=await _paper_waybill_schema(session),
        electronic_supported=await electronic_schema(session),
        active=facts["fulfillment_allowed"] and not await loss_pending(session, facts["deal_id"]),
        verify_release=not for_issue,
        reservation_changed=None if for_issue else _cargo_reservation_check(session, org, facts),
    )
    return actor, installation, scope, facts, workflow, existing, record.request_key


def _stored_waybill(workflow):
    paper, electronic = workflow["paper"], workflow["electronic"]
    if paper is not None and paper["state"] == "registered":
        return paper["digest"], f"{'ТН-2' if paper['kind'] == 'tn' else 'ТТН-1'} № {paper['series']} {paper['number']}"
    if electronic is not None and electronic["state"] == "accepted":
        return electronic["digest"], f"Электронная ТТН-1 № {electronic['number']}"
    return None, None


async def _may_change_cargo(session, core, user, org, scope, state):
    if state in {"issued", "blocked"}:
        return False
    permission = await resolve_warehouse_access_scope(session, user, org, core=core, required_permission="wms.count")
    if permission is None:
        return False
    permitted = await lock_warehouse_access_scope_for_names(
        session, permission, scope.warehouse_names, "ship", require_all=False,
    )
    return permitted.warehouse_ids == scope.warehouse_ids


@router.get(_WAREHOUSE_PREPARATION)
async def read_cargo_preparation(
    response: Response, org: int = Path(gt=0), document: int = Path(gt=0),
    before_id: int | None = Query(default=None, gt=0), session=Depends(get_session),
    core=Depends(get_core), user=Depends(require_permission("wms.count")),
):
    """Load the addressed invoice directly from its reservation for the warehouse role."""
    _no_cache(response)
    try:
        await core.services.accounting.source_member(session, org, user)
        installation = await _lock_shipment_installation(session, org)
        scope = await resolve_warehouse_access_scope(session, user, org, core=core, required_permission="wms.count")
        if scope is None:
            raise HTTPException(403, "Нет действующего права чтения складских данных")
        reservation = await session.get(InvoiceReservation, document, populate_existing=True)
        if reservation is None or reservation.organization_id != org:
            raise HTTPException(404, "Резерв этого счёта не найден.")
        saved = reservation.snapshot
        if (not isinstance(saved, dict) or type(saved.get("version")) is not int or saved["version"] < 1
                or not isinstance(saved.get("content_sha256"), str) or len(saved["content_sha256"]) != 64
                or any(c not in "0123456789abcdef" for c in saved["content_sha256"])):
            reject("reservation_identity_mismatch")
        await _lock_read_only_sales_source(session, document)
        facts = await _read_only_source_claim(session, org, document, ShipmentIdentity(
            expected_version=saved["version"], expected_content_sha256=saved["content_sha256"],
        ))
        if not facts["fulfillment_allowed"] or await loss_pending(session, facts["deal_id"]):
            reject("physical_fulfillment_not_allowed")
        result = await preview(session, org, facts, warehouse_access_scope=scope)
        await _require_cargo_confirmation_schema(session)
        result["execution_context"] = _shipment_execution_context(installation, scope._user_id)
        result.pop("remaining")
        result.pop("physical")
        names = tuple(sorted({line["warehouse"] for line in result["lines"] if line["execution_mode"] == "wms"}))
        can_ship = await lock_warehouse_access_scope_for_names(session, scope, names, "ship", require_all=False)

        later = aliased(CargoConfirmation)
        query = select(CargoConfirmation).where(
            CargoConfirmation.organization_id == org, CargoConfirmation.document_id == document,
            ~select(later.id).where(later.organization_id == org, later.source_key == CargoConfirmation.source_key,
                                    later.revision > CargoConfirmation.revision).exists(),
            ~select(PhysicalShipmentAct.id).where(
                PhysicalShipmentAct.organization_id == org,
                PhysicalShipmentAct.source_key == CargoConfirmation.source_key,
            ).exists(),
        )
        if before_id is not None:
            query = query.where(CargoConfirmation.id < before_id)
        records = (await session.scalars(query.order_by(CargoConfirmation.id.desc()).limit(26))).all()
        items = []
        for record in records[:25]:
            confirmed = _validate_cargo(record, facts)
            cargo = confirmed["cargo"]
            if any(line["warehouse"] not in names for line in cargo["lines"]):
                reject("cargo_confirmation_basis_changed")
            items.append({"confirmation_id": record.id, "source_key": record.source_key,
                          "revision": record.revision, "packaging": confirmed["packaging"]})
        return {"deal_id": facts["deal_id"], "preview": result, "shipping_warehouses": can_ship.warehouse_names,
                "open_cargo": items, "next_before_id": records[24].id if len(records) > 25 else None}
    except Exception as exc:
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
    finally:
        await session.rollback()


@router.get(_WAREHOUSE_CARGO)
async def read_cargo_for_warehouse(
    response: Response, org: int = Path(gt=0), document: int = Path(gt=0), key: UUID = Path(),
    session=Depends(get_session), core=Depends(get_core), user=Depends(require_permission("wms.read")),
):
    """Restore the exact warehouse handoff under current read permissions."""
    _no_cache(response)
    try:
        _, installation, scope, _, workflow, _, request_key = await _warehouse_handoff(session, core, user, org, document, key)
        digest, reference = _stored_waybill(workflow)
        document_blocked = any(row and row.get("release_block_reason") for row in (workflow["paper"], workflow["electronic"]))
        cargo_state = "document_confirmed" if document_blocked else workflow["state"]
        allowed = await _may_change_cargo(session, core, user, org, scope, cargo_state)
        return {**workflow, "request_key": request_key, "waybill_digest": digest, "waybill_reference": reference,
                "execution_context": _shipment_execution_context(installation, scope._user_id),
                "may_correct_packaging": allowed,
                "may_issue": allowed and workflow["state"] == "document_confirmed"}
    except Exception as exc:
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
    finally:
        await session.rollback()


def _saved_shipment(cargo, context, *, evidence, release):
    lines = [{field: line[field] for field in ("line_no", "warehouse", "qty", "origin_slices") if field in line}
             for line in cargo["lines"]]
    return ShipmentInput(
        expected_version=cargo["document_version"], expected_content_sha256=cargo["content_sha256"],
        execution_context=context, source_key=cargo["source_key"],
        expected_reservation_digest=cargo["reservation_digest"], expected_remaining_digest=cargo["remaining_digest"],
        expected_physical_digest=cargo["physical_digest"], operation_date=cargo["operation_date"],
        evidence=evidence, lines=lines, **release,
    )


@router.post(_WAREHOUSE_CARGO + "/packaging", status_code=201)
async def correct_cargo_packaging(
    data: CargoPackagingCorrection, response: Response, org: int = Path(gt=0), document: int = Path(gt=0),
    key: UUID = Path(), session=Depends(get_session), core=Depends(get_core),
    user=Depends(require_permission("wms.read")),
):
    """Append packaging to the same cargo, with the native revision and replay checks."""
    _no_cache(response)
    try:
        await _require_cargo_confirmation_schema(session)
        stored = await session.get(CargoConfirmation, data.confirmation_id)
        if (stored is None or stored.organization_id != org or stored.document_id != document
                or stored.source_key != str(key)):
            raise HTTPException(404, "Подтверждённый груз не найден в выбранном счёте.")
        if stored.digest != data.confirmation_digest:
            reject("waybill_workflow_cargo_changed")
        original = _cargo_confirmation_result(stored)
        packaging = {"places": data.places, "gross_mass_kg": format(data.gross_mass_kg, ".3f")}
        if original["packaging"] == packaging:
            raise HTTPException(422, "Измените число мест или массу.")
        shipment = _saved_shipment(original["cargo"], data.execution_context, evidence="Подготовка груза", release={})
        return await record_cargo_confirmation(session, core, user, org, document, CargoConfirmationInput(
            shipment=shipment, request_key=data.request_key, expected_revision=stored.revision,
            expected_cargo_digest=original["cargo_digest"], places=data.places, gross_mass_kg=data.gross_mass_kg,
            correction_reason=data.correction_reason,
        ))
    except Exception as exc:
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
    finally:
        await session.rollback()


@router.post(_WAREHOUSE_CARGO + "/issue")
async def issue_confirmed_cargo(
    data: CargoIssueInput, response: Response, org: int = Path(gt=0), document: int = Path(gt=0), key: UUID = Path(),
    session=Depends(get_session), core=Depends(get_core), user=Depends(require_permission("wms.read")),
):
    """Issue only the displayed cargo and approval, using the existing stock transaction."""
    _no_cache(response)
    try:
        actor, installation, scope, facts, current, existing, _ = await _warehouse_handoff(
            session, core, user, org, document, key, for_issue=True,
        )
        _require_current_shipment_context(data, installation, scope._user_id)
        digest, reference = _stored_waybill(current)
        if (data.confirmation_id, data.confirmation_digest, data.waybill_digest) != (
            current["confirmation_id"], current["digest"], digest,
        ):
            reject("waybill_workflow_cargo_changed")
        if existing is not None:
            receipt = await act_result(session, existing)
        else:
            if current["state"] != "document_confirmed" or current["release"] is None:
                reject("waybill_workflow_release_required")
            shipment = _saved_shipment(
                current["cargo"], data.execution_context, evidence=reference, release=current["release"],
            )
            warehouse_scope = await resolve_warehouse_access_scope(
                session, user, org, core=core, required_permission="wms.count",
            )
            if warehouse_scope is None:
                raise HTTPException(403, "Нет действующего права чтения складских данных")
            receipt = await commit_wms_shipment(
                session, core, org, facts, shipment, actor, user, warehouse_scope, installation,
            )
            response.status_code = 201
        return {"state": "issued", "act_id": receipt["act_id"], "source_key": str(key),
                "confirmation_id": data.confirmation_id}
    except Exception as exc:
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
    finally:
        await session.rollback()
