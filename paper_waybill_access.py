"""Organization-scoped appointment for preparing and registering paper waybills."""
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from sqlalchemy import select

from config.settings import get_settings
from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.domain.models import User
from core.runtime.deps import get_session
from core.services.auth import get_current_user
from modules.accounting.models import Audit
from modules.accounting.routes import current_member
from modules.accounting.service import lock_organization

ACTION = "wms.paper_waybill.operator.v1"
OFFICE_ROLE = "assistant"


class OperatorChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: UUID
    expected_revision: int = Field(ge=0, strict=True)
    appointed: StrictBool


class RecordedOperatorChange(OperatorChange):
    operator_id: int = Field(gt=0, strict=True)
    identity_kind: Literal["dev", "oidc"]
    identity_subject: str = Field(min_length=1, max_length=200)


def _identity(user):
    if user.keycloak_user_id:
        return "oidc", user.keycloak_user_id
    if get_settings().auth_mode == "dev" and user.username and user.username != "anonymous":
        return "dev", user.username
    raise HTTPException(403, "У сотрудника должна быть действующая учётная запись.")


def _principal(identity):
    kind, subject = identity
    field = User.keycloak_user_id if kind == "oidc" else User.username
    return select(User).where(field == subject).execution_options(populate_existing=True)


def _history(org):
    return select(Audit).where(Audit.organization_id == org, Audit.action == ACTION)


async def _latest(session, org, operator_id):
    return await session.scalar(_history(org).where(
        Audit.detail["operator_id"].as_integer() == operator_id,
    ).order_by(Audit.id.desc()).limit(1))


def _record(row):
    try:
        return RecordedOperatorChange.model_validate(row.detail) if row is not None else None
    except ValidationError as exc:
        raise HTTPException(409, "Журнал назначений для накладных содержит некорректную запись.") from exc


def _binding(row):
    if get_settings().auth_mode == "dev":
        return "dev", row.username
    if row.keycloak_user_id:
        return "oidc", row.keycloak_user_id
    raise HTTPException(409, "Сначала привяжите учётную запись сотрудника.")


async def paper_operator_appointment(session, org, user, *, lock=False):
    identity = _identity(user)
    query = _principal(identity)
    principal = await session.scalar(query.with_for_update(read=True) if lock else query)
    if principal is None or principal.role != OFFICE_ROLE or principal.status != "active" or user.crm_restricted:
        raise HTTPException(403, "Нет права оформления накладных этого юрлица.")
    row = await _latest(session, org, principal.id)
    recorded = _record(row)
    if (recorded is None or not recorded.appointed
            or (recorded.identity_kind, recorded.identity_subject) != identity):
        raise HTTPException(403, "Нет права оформления накладных этого юрлица.")
    return identity[1], row.id


async def paper_book_scope(session, org, user):
    from modules.wms.invoice_shipments import _document_shipment_book_role

    if OFFICE_ROLE not in user.roles:
        await _document_shipment_book_role(session, org, user)
        return False
    await paper_operator_appointment(session, org, user)
    await lock_organization(session, org)
    return True


async def paper_waybill_member(core, session, org, user, *, office):
    from modules.wms.invoice_shipments import _document_shipment_member

    if office:
        actor, _ = await paper_operator_appointment(session, org, user, lock=True)
        return actor
    return await _document_shipment_member(core, session, org, user)


async def _director(session, org, user):
    if "director" not in user.roles:
        raise HTTPException(403, "Назначение может менять директор этого юрлица.")
    actor, role = await current_member(session, org, user)
    principal = await session.scalar(_principal(_identity(user)).with_for_update(read=True))
    if role != "chief" or principal is None or principal.role != "director" or principal.status != "active":
        raise HTTPException(403, "Назначение может менять директор этого юрлица.")
    return actor


def _result(operator_id, row, record):
    return {"operator_id": operator_id, "revision": row.id if row is not None else 0,
            "appointed": record.appointed if record is not None else False}


async def read_operator(response: Response, org: int = Path(gt=0), operator_id: int = Path(gt=0),
                        session=Depends(get_session), user=Depends(get_current_user)):
    await _director(session, org, user)
    row = await _latest(session, org, operator_id)
    response.headers["Cache-Control"] = "private, no-store"
    return _result(operator_id, row, _record(row))


async def change_operator(data: OperatorChange, response: Response, org: int = Path(gt=0),
                          operator_id: int = Path(gt=0), session=Depends(get_session), user=Depends(get_current_user)):
    try:
        actor = await _director(session, org, user)
        detail = {**data.model_dump(mode="json"), "operator_id": operator_id}
        response.headers["Cache-Control"] = "private, no-store"
        replay = await session.scalar(_history(org).where(
            Audit.detail["request_key"].as_string() == str(data.request_key),
        ).limit(1))
        if replay is not None:
            recorded = _record(replay)
            if replay.actor != actor or recorded.model_dump(mode="json", exclude={"identity_kind", "identity_subject"}) != detail:
                raise HTTPException(409, "Ключ назначения уже использован для другого изменения.")
            return _result(operator_id, replay, recorded)
        latest = await _latest(session, org, operator_id)
        if data.expected_revision != (latest.id if latest is not None else 0):
            raise HTTPException(409, "Назначение изменилось. Обновите данные.")
        if data.appointed:
            principal = await session.scalar(select(User).where(
                User.id == operator_id,
            ).with_for_update(read=True).execution_options(populate_existing=True))
            if principal is None or principal.role != OFFICE_ROLE or principal.status != "active":
                raise HTTPException(409, "Назначьте действующего сотрудника с ролью офис-менеджера.")
            kind, subject = _binding(principal)
        else:
            recorded = _record(latest)
            if recorded is None:
                raise HTTPException(409, "У сотрудника ещё нет назначения на оформление накладных.")
            kind, subject = recorded.identity_kind, recorded.identity_subject
        record = RecordedOperatorChange(**detail, identity_kind=kind, identity_subject=subject)
        row = Audit(organization_id=org, actor=actor, action=ACTION, detail=record.model_dump(mode="json"))
        session.add(row)
        await session.flush()
        result = _result(operator_id, row, record)
        await session.commit()
        return result
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
