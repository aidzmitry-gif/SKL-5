"""Transfer a checked paper draft to a named employee for warehouse printing."""

from hashlib import sha256
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import func, select

from config.access import is_package_allowed
from config.settings import get_settings
from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.domain.models import User
from core.runtime.deps import get_core, get_session
from core.services.auth import CurrentUser, get_current_user, has_permission, require_permission
from modules.accounting.models import AccessGrant, Audit
from modules.hr.models import Employee
from modules.wms.models import WarehouseDirectory, WarehouseEmployeeAccess
from modules.wms.paper_waybill_access import _binding, paper_operator_appointment
from modules.wms.waybill_print_preview import build_print_preview, paper_preview_response
from modules.wms.waybill_workflow import (
    PaperWaybillPreviewRequest,
    _cargo_reservation_check,
    _current_paper_draft_proof,
    _paper_cargo_context,
    _paper_draft_parts,
    _warehouse_handoff,
)

router = APIRouter(tags=["Передача накладной на печать"])
ACTION = "wms.paper_waybill.print_handoff.v1"
_MEMBER_ROLES = ("reader", "accountant", "chief")
_WAREHOUSE_PRINT = "/organizations/{org}/invoices/{document}/physical-shipments/cargo/{key}/paper-print-handoff"
_NO_STORE = {"Cache-Control": "private, no-store"}


class PrintSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assignee_id: int = Field(gt=0, strict=True)
    layout: Literal["inline", "appendix"]
    draft: PaperWaybillPreviewRequest

    @model_validator(mode="after")
    def exact_blank_required(self):
        if self.draft.blank is None:
            raise ValueError("Выберите проверяемый бумажный бланк.")
        return self


class PrintHandoffCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: UUID
    expected_revision: int = Field(ge=0, strict=True)
    confirmation_id: int = Field(gt=0, strict=True)
    confirmation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    selection: PrintSelection | None


class RecordedPrintHandoff(PrintHandoffCommand):
    document_id: int = Field(gt=0, strict=True)
    source_key: UUID
    identity_kind: Literal["dev", "oidc"] | None = None
    identity_subject: str | None = Field(default=None, min_length=1, max_length=200)
    blank_check_id: int | None = Field(default=None, gt=0, strict=True)
    print_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    office_appointment_revision: int | None = Field(default=None, gt=0, strict=True)


def _history(org):
    return select(Audit).where(Audit.organization_id == org, Audit.action == ACTION)


async def _latest(session, org, document, key):
    return await session.scalar(_history(org).where(
        Audit.detail["document_id"].as_integer() == document,
        Audit.detail["source_key"].as_string() == str(key),
    ).order_by(Audit.id.desc()).limit(1))


def _record(row):
    try:
        return RecordedPrintHandoff.model_validate(row.detail)
    except ValidationError as exc:
        raise HTTPException(409, "Не удалось подтвердить сохранённую версию для печати.") from exc


def _result(row, record):
    return {"revision": row.id, "state": "ready" if record.selection is not None else "revoked"}


async def sales_print_handoff(session, core, org, cargo_record, confirmed, facts, state):
    """Project only the current responsible person, without exposing the draft."""
    latest = await _latest(session, org, cargo_record.document_id, cargo_record.source_key)
    if latest is None:
        return {"state": "office"}
    record = _record(latest)
    if (record.confirmation_id, record.confirmation_digest) != (cargo_record.id, confirmed["digest"]):
        return {"state": "review"}
    if record.selection is None:
        return {"state": "print_revoked"}

    selection = record.selection
    eligible = await _eligible_printers(session, core, org, confirmed["cargo"], assignee_id=selection.assignee_id)
    if len(eligible) != 1:
        return {"state": "review"}
    principal, name = eligible[0]
    if _binding(principal) != (record.identity_kind, record.identity_subject):
        return {"state": "review"}
    body, check_id = await _checked_copy(session, core, org, confirmed, facts, state, selection)
    if (check_id, sha256(body.encode()).hexdigest()) != (record.blank_check_id, record.print_sha256):
        return {"state": "review"}
    return {"state": "printing", "printer": name}


async def validate_registration_handoff(session, core, org, document, data, confirmed, blank_proof):
    """Refuse registration of a different form while a print transfer is active."""
    row = await _latest(session, org, document, data.source_key)
    if row is None:
        return
    record = _record(row)
    selection = record.selection
    if selection is None:
        return
    message = "Переданная форма отличается от накладной. Обновите или отзовите передачу на печать."
    if (record.confirmation_id, record.confirmation_digest, record.blank_check_id) != (
        data.cargo_confirmation_id, data.expected_cargo_confirmation_digest, (blank_proof or {}).get("check_id"),
    ):
        raise HTTPException(409, message)
    cargo = confirmed["cargo"]
    blank = selection.draft.blank
    selected_blank = (blank.kind, blank.series, blank.number, blank.document_date)
    signed_blank = (data.kind, data.series, data.number, data.registered_date)
    if selected_blank != signed_blank:
        raise HTTPException(409, message)
    transport, handover, _ = _paper_draft_parts(selection.draft, data.kind, cargo["operation_date"])
    signed_transport = data.transport.model_dump(mode="json", exclude_none=True) if data.transport else None
    signed_handover = data.handover.model_dump(mode="json", exclude_none=True) if data.handover else None
    if transport != signed_transport or (handover or None) != (signed_handover or None):
        raise HTTPException(409, message)
    state = {"state": "needs_document", "paper": None, "act_id": None, "revision": confirmed["revision"]}
    body = await build_print_preview(
        session, core, confirmed, state, blank.kind, draft_transport=transport, draft_handover=handover,
        checked_number=f"{blank.series} {blank.number}", locked_layout=selection.layout,
    )
    if sha256(body.encode()).hexdigest() != record.print_sha256:
        raise HTTPException(409, message)


async def _eligible_printers(session, core, org, cargo, *, assignee_id=None):
    names = sorted({line["warehouse"] for line in cargo["lines"]})
    rows = (await session.execute(select(WarehouseDirectory.name, WarehouseDirectory.id)
        .where(WarehouseDirectory.organization_id == org, WarehouseDirectory.is_active.is_(True),
               WarehouseDirectory.name.in_(names)))).all()
    by_name = dict(rows)
    if not names or set(by_name) != set(names) or any(
        "warehouse_id" in line and by_name[line["warehouse"]] != line["warehouse_id"] for line in cargo["lines"]
    ):
        return []
    eligible_staff = (
        select(WarehouseEmployeeAccess.employee_id)
        .where(WarehouseEmployeeAccess.warehouse_id.in_(by_name.values()), WarehouseEmployeeAccess.can_read.is_(True))
        .group_by(WarehouseEmployeeAccess.employee_id)
        .having(func.count() == len(names))
    )
    subject = User.username if get_settings().auth_mode == "dev" else User.keycloak_user_id
    query = (
        select(User, Employee.full_name)
        .join(Employee, Employee.id == User.employee_id)
        .join(AccessGrant, AccessGrant.subject == subject)
        .where(User.status == "active", Employee.status == "active", User.employee_id.in_(eligible_staff),
               AccessGrant.organization_id == org, AccessGrant.role.in_(_MEMBER_ROLES))
        .order_by(Employee.full_name, User.id)
        .execution_options(populate_existing=True)
    )
    if assignee_id is not None:
        query = query.where(User.id == assignee_id)
    return [
        (principal, name)
        for principal, name in await session.execute(query)
        if principal.role and is_package_allowed("wms", [principal.role])
        and has_permission(core, CurrentUser(username=principal.username, roles=[principal.role]), "wms.read")
    ]


async def read_print_handoff_options(
    response: Response, org: int = Path(gt=0), document: int = Path(gt=0), key: UUID = Path(),
    confirmation_id: int = Query(gt=0), confirmation_digest: str = Query(pattern=r"^[0-9a-f]{64}$"),
    include_saved_draft: bool = Query(default=False),
    session=Depends(get_session), core=Depends(get_core), user=Depends(get_current_user),
):
    try:
        office, _, confirmed, facts, state = await _paper_cargo_context(
            session, core, user, org, document, key, confirmation_id, confirmation_digest,
        )
        if not office:
            raise HTTPException(403, "Передачу накладной выполняет назначенный офис-менеджер.")
        response.headers["Cache-Control"] = "private, no-store"
        available = state["state"] == "needs_document" and not state.get("cargo_block_reason")
        cargo = confirmed["cargo"]
        if available:
            available = not await _cargo_reservation_check(session, org, facts)(cargo)
        latest = await _latest(session, org, document, key)
        record = _record(latest) if latest is not None else None
        printers = await _eligible_printers(session, core, org, cargo) if available else []
        selection = record.selection if record else None
        matches_cargo = selection is not None and (record.confirmation_id, record.confirmation_digest) == (
            confirmation_id, confirmation_digest,
        )
        result = {
            "revision": latest.id if latest is not None else 0,
            "assignees": [{"id": principal.id, "full_name": name} for principal, name in printers],
            "selection": {
                "assignee_id": selection.assignee_id,
                "layout": selection.layout,
                "matches_cargo": matches_cargo,
            } if selection is not None else None,
        }
        if include_saved_draft:
            result["saved_draft"] = None
            actor, appointment = await paper_operator_appointment(session, org, user)
            if (matches_cargo and latest.actor == actor and record.office_appointment_revision == appointment and any(
                principal.id == selection.assignee_id and _binding(principal) == (record.identity_kind, record.identity_subject)
                for principal, _ in printers
            )):
                body, check_id = await _checked_copy(session, core, org, confirmed, facts, state, selection)
                if (check_id, sha256(body.encode()).hexdigest()) != (record.blank_check_id, record.print_sha256):
                    raise HTTPException(409, "Печатная форма изменилась. Передайте её заново.")
                result["saved_draft"] = selection.draft.model_dump(mode="json", exclude_none=True)
        return result
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **_NO_STORE}
        raise
    except Exception as exc:
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy(), headers=_NO_STORE) from exc
        raise
    finally:
        await session.rollback()


async def _checked_copy(session, core, org, confirmed, facts, state, selection):
    if state["state"] != "needs_document" or state.get("cargo_block_reason"):
        raise HTTPException(409, "Груз изменился или накладная уже оформлена. Запросите актуальную печатную форму.")
    cargo = confirmed["cargo"]
    blank = selection.draft.blank
    transport, handover, _ = _paper_draft_parts(selection.draft, blank.kind, cargo["operation_date"])
    proof = await _current_paper_draft_proof(session, org, facts, cargo, blank)
    body = await build_print_preview(
        session, core, confirmed, state, blank.kind,
        draft_transport=transport, draft_handover=handover, checked_number=f"{blank.series} {blank.number}",
        locked_layout=selection.layout,
    )
    return body, proof["check_id"]


async def change_print_handoff(
    data: PrintHandoffCommand, response: Response, org: int = Path(gt=0), document: int = Path(gt=0),
    key: UUID = Path(), session=Depends(get_session), core=Depends(get_core), user=Depends(get_current_user),
):
    try:
        office, actor, confirmed, facts, state = await _paper_cargo_context(
            session, core, user, org, document, key, data.confirmation_id, data.confirmation_digest,
        )
        if not office:
            raise HTTPException(403, "Передачу накладной выполняет назначенный офис-менеджер.")
        response.headers["Cache-Control"] = "private, no-store"
        detail = {**data.model_dump(mode="json", exclude_none=False), "document_id": document, "source_key": str(key)}
        replay = await session.scalar(_history(org).where(
            Audit.detail["request_key"].as_string() == str(data.request_key),
        ).limit(1))
        if replay is not None:
            original = _record(replay)
            command_fields = set(detail)
            if replay.actor != actor or original.model_dump(mode="json", include=command_fields) != detail:
                raise HTTPException(409, "Ключ уже использован для другой версии передачи на печать.")
            return _result(replay, original)

        latest = await _latest(session, org, document, key)
        if data.expected_revision != (latest.id if latest is not None else 0):
            raise HTTPException(409, "Передача на печать уже изменилась.")
        if data.selection is None and (latest is None or _record(latest).selection is None):
            raise HTTPException(409, "Действующей передачи на печать нет.")
        if data.selection is not None:
            assignees = await _eligible_printers(
                session, core, org, confirmed["cargo"], assignee_id=data.selection.assignee_id,
            )
            if not assignees:
                raise HTTPException(403, "Выберите действующего сотрудника с доступом ко всем складам этого груза.")
            kind, subject = _binding(assignees[0][0])
            body, check_id = await _checked_copy(session, core, org, confirmed, facts, state, data.selection)
            _, appointment = await paper_operator_appointment(session, org, user)
            detail.update(identity_kind=kind, identity_subject=subject, blank_check_id=check_id,
                          print_sha256=sha256(body.encode()).hexdigest(), office_appointment_revision=appointment)
        record = RecordedPrintHandoff.model_validate(detail)
        row = Audit(organization_id=org, actor=actor, action=ACTION, detail=record.model_dump(mode="json"))
        session.add(row)
        await session.flush()
        result = _result(row, record)
        await session.commit()
        return result
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


async def _assigned_print_copy(session, core, user, org, document, key, *, revision=None):
    try:
        _, _, scope, facts, state, _, _ = await _warehouse_handoff(
            session, core, user, org, document, str(key), include_inactive=False,
        )
        row = await _latest(session, org, document, key)
        if row is None or (revision is not None and row.id != revision):
            raise HTTPException(404, "Действующая передача на печать не найдена.")
        record = _record(row)
        selection = record.selection
        if (selection is None or selection.assignee_id != scope._user_id
                or (record.identity_kind, record.identity_subject) != scope._identity):
            raise HTTPException(404, "Действующая передача на печать не найдена.")
        if (record.confirmation_id, record.confirmation_digest) != (state["confirmation_id"], state["digest"]):
            raise HTTPException(409, "Груз изменился. Попросите офис-менеджера передать актуальную версию.")
        confirmed = {"cargo": state["cargo"], "packaging": state["packaging"]}
        body, check_id = await _checked_copy(session, core, org, confirmed, facts, state, selection)
        if (check_id, sha256(body.encode()).hexdigest()) != (record.blank_check_id, record.print_sha256):
            raise HTTPException(409, "Печатная форма изменилась. Попросите офис-менеджера передать её заново.")
        return row.id, selection, body
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **_NO_STORE}
        raise
    except Exception as exc:
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy(), headers=_NO_STORE) from exc
        raise
    finally:
        await session.rollback()


@router.get(_WAREHOUSE_PRINT)
async def find_current_print_handoff(
    response: Response, org: int = Path(gt=0), document: int = Path(gt=0), key: UUID = Path(),
    session=Depends(get_session), core=Depends(get_core), user=Depends(require_permission("wms.read")),
):
    """Find the current checked form after opening the exact cargo."""
    revision, selection, _ = await _assigned_print_copy(session, core, user, org, document, key)
    blank = selection.draft.blank
    response.headers.update(_NO_STORE)
    return {"revision": revision, "layout": selection.layout, "kind": blank.kind,
            "series": blank.series, "number": blank.number}


@router.get(_WAREHOUSE_PRINT + "/{revision}")
async def read_print_handoff(
    org: int = Path(gt=0), document: int = Path(gt=0), key: UUID = Path(), revision: int = Path(gt=0),
    session=Depends(get_session), core=Depends(get_core), user=Depends(require_permission("wms.read")),
):
    _, _, body = await _assigned_print_copy(session, core, user, org, document, key, revision=revision)
    return paper_preview_response(body)
