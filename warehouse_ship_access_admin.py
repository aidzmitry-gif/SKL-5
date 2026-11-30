"""Scoped administration of physical shipment and its delegated administrators."""

import hashlib
import json
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError
from sqlalchemy import or_, select, text

from core.domain.models import User
from core.services.config import get_settings
from modules.accounting.gateway import AccountingService
from modules.accounting.models import Audit
from modules.accounting.routes import organization_role
from modules.hr.models import Employee
from modules.wms.invoice_shipments import _lock_shipment_installation
from modules.wms.models import WarehouseDirectory, WarehouseEmployeeAccess
from modules.wms.origin_tracking import lock_warehouse_names
from modules.wms.warehouse_access import resolve_warehouse_access_scope

ACTION = "wms.warehouse.ship_access.v1"
SPECIALIST_ACTION = "wms.warehouse.access_specialist.v1"


class AccessUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: UUID
    expected_revision: StrictInt = Field(ge=0)


class ShipAccessUpdate(AccessUpdate):
    can_ship: StrictBool


class RecordedShipAccess(ShipAccessUpdate):
    warehouse_id: StrictInt = Field(gt=0)
    employee_id: StrictInt = Field(gt=0)
    actor_user_id: StrictInt = Field(gt=0)
    previous_can_ship: StrictBool


class SpecialistAccessUpdate(AccessUpdate):
    appointed: StrictBool
    expected_binding: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class RecordedSpecialistAccess(SpecialistAccessUpdate):
    employee_id: StrictInt = Field(gt=0)
    actor_user_id: StrictInt = Field(gt=0)
    user_id: StrictInt = Field(gt=0)
    identity_kind: Literal["dev", "oidc"]
    identity_subject: str = Field(min_length=1, max_length=200)


async def _locked_people(session, user, org_id, employee_id, *, director_only):
    if session.get_bind().dialect.name != "postgresql":
        raise HTTPException(503, "Управление правом отгрузки требует PostgreSQL")
    if await session.scalar(text("SHOW transaction_isolation")) != "read committed":
        raise HTTPException(409, "Управление складскими правами требует READ COMMITTED")
    if director_only and "director" not in user.roles:
        raise HTTPException(403, "Назначать технического специалиста может только директор")
    await AccountingService().source_member(session, org_id, user)
    await _lock_shipment_installation(session, org_id)
    auth_mode = get_settings().auth_mode
    if user.keycloak_user_id:
        identity = User.keycloak_user_id == user.keycloak_user_id
    elif auth_mode == "dev":
        identity = User.username == user.username
    else:
        raise HTTPException(403, "Действующая учётная запись сотрудника не найдена")

    # Lock both identities in a consistent order even when the users belong to
    # two organizations. The native scope then refreshes the actor's roles.
    users = (await session.scalars(select(User).where(or_(identity, User.employee_id == employee_id))
                                  .order_by(User.id).with_for_update()
                                  .execution_options(populate_existing=True))).all()
    employee_ids = {employee_id, *(row.employee_id for row in users if row.employee_id is not None)}
    employees = (await session.scalars(select(Employee).where(Employee.id.in_(employee_ids))
                                      .order_by(Employee.id).with_for_update()
                                      .execution_options(populate_existing=True))).all()
    scope = await resolve_warehouse_access_scope(session, user, org_id, required_package="wms")
    if scope is None:
        raise HTTPException(403, "Не подтверждён доступ действующего сотрудника организации")
    director = "director" in scope._roles and any(row.id == scope._user_id and row.role == "director" for row in users)
    if not director:
        if director_only:
            raise HTTPException(403, "Назначать технического специалиста может только директор")
        _, appointment = await _latest_specialist(session, org_id, scope.employee_id)
        if (appointment is None or not appointment.appointed or appointment.user_id != scope._user_id
                or (appointment.identity_kind, appointment.identity_subject) != scope._identity):
            raise HTTPException(403, "Требуется назначение технического специалиста по складским правам")

    target = next((row for row in users if row.employee_id == employee_id), None)
    employee = next((row for row in employees if row.id == employee_id), None)
    target_identity = None
    if target is not None and target.status == "active" and employee is not None and employee.status == "active":
        identity_kind = "oidc" if target.keycloak_user_id else "dev"
        subject = target.keycloak_user_id or (target.username if auth_mode == "dev" else None)
        if subject:
            try:
                await organization_role(session, org_id, subject)
                target_identity = (target.id, identity_kind, subject)
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise
    return scope, target_identity


async def _locked_warehouse_access(session, org_id, warehouse_id, employee_id):
    # Obtain the same name lock as shipment before locking the directory or access row.
    warehouse_query = select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == org_id,
        WarehouseDirectory.id == warehouse_id,
    )
    name = await session.scalar(warehouse_query.with_only_columns(WarehouseDirectory.name))
    if name is None:
        raise HTTPException(404, "Склад не найден в этой организации")
    await lock_warehouse_names(session, [name])
    warehouse = await session.scalar(warehouse_query.where(WarehouseDirectory.name == name).with_for_update()
                                     .execution_options(populate_existing=True))
    if warehouse is None:
        raise HTTPException(409, "Склад изменился. Обновите данные и повторите действие")

    access = await session.scalar(select(WarehouseEmployeeAccess).where(
        WarehouseEmployeeAccess.warehouse_id == warehouse_id,
        WarehouseEmployeeAccess.employee_id == employee_id,
    ).with_for_update().execution_options(populate_existing=True))
    return access, warehouse.is_active is True


def _recorded(row, record_type):
    try:
        return record_type.model_validate(row.detail)
    except ValidationError as exc:
        raise HTTPException(409, "Журнал складских прав содержит некорректную запись") from exc


def _history(org_id, action):
    return select(Audit).where(Audit.organization_id == org_id, Audit.action == action)


async def _replay(session, history, scope, detail, record_type, recorded_only):
    entries = (await session.scalars(history.where(Audit.detail["request_key"].as_string() == detail["request_key"])
                                     .order_by(Audit.id).limit(2))).all()
    if not entries:
        return None
    row = entries[0]
    record = _recorded(row, record_type)
    if (len(entries) != 1 or row.actor != scope._identity[1]
            or record.model_dump(mode="json", exclude=recorded_only) != detail):
        raise HTTPException(409, "Ключ команды уже использован для другого изменения")
    return row, record


async def _latest_specialist(session, org_id, employee_id):
    row = await session.scalar(_history(org_id, SPECIALIST_ACTION).where(
        Audit.detail["employee_id"].as_string() == str(employee_id),
    ).order_by(Audit.id.desc()).limit(1))
    return row, _recorded(row, RecordedSpecialistAccess) if row is not None else None


def _specialist_identity(record):
    return record.user_id, record.identity_kind, record.identity_subject


def _binding(identity):
    if identity is None:
        return None
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def _specialist_receipt(row, record):
    return {"employee_id": record.employee_id, "revision": row.id, "appointed": record.appointed,
            "binding": _binding(_specialist_identity(record))}


async def specialist_access(session, user, org_id, employee_id, command=None):
    scope, target = await _locked_people(session, user, org_id, employee_id, director_only=True)
    latest, recorded = await _latest_specialist(session, org_id, employee_id)
    if latest is None and target is None:
        raise HTTPException(404, "Сотрудник не найден в этой организации")
    revision = latest.id if latest is not None else 0
    binding = _binding(target)
    if command is None:
        return {"employee_id": employee_id, "revision": revision, "binding": binding,
                "appointed": recorded is not None and recorded.appointed and _specialist_identity(recorded) == target}

    detail = {**command.model_dump(mode="json"), "employee_id": employee_id, "actor_user_id": scope._user_id}
    existing = await _replay(session, _history(org_id, SPECIALIST_ACTION), scope, detail, RecordedSpecialistAccess,
                             {"user_id", "identity_kind", "identity_subject"})
    if existing is not None:
        return _specialist_receipt(*existing)
    if command.expected_revision != revision:
        raise HTTPException(409, "Назначение уже изменилось. Обновите данные и повторите действие")
    if command.appointed and target is None:
        raise HTTPException(403, "Назначить можно только действующего сотрудника организации")
    if command.appointed and command.expected_binding != binding:
        raise HTTPException(409, "Учётная запись сотрудника изменилась. Перечитайте назначение")

    # A departed or relinked employee can still have the old appointment revoked.
    user_id, identity_kind, subject = _specialist_identity(recorded) if not command.appointed and recorded else target
    record = RecordedSpecialistAccess(**detail, user_id=user_id, identity_kind=identity_kind, identity_subject=subject)
    row = Audit(organization_id=org_id, actor=scope._identity[1], action=SPECIALIST_ACTION,
                detail=record.model_dump(mode="json"))
    session.add(row)
    await session.flush()
    return _specialist_receipt(row, record)


def _receipt(row, record):
    return {"warehouse_id": record.warehouse_id, "employee_id": record.employee_id,
            "can_ship": record.can_ship, "revision": row.id}


async def ship_access(session, user, org_id, warehouse_id, employee_id, command=None):
    scope, target = await _locked_people(session, user, org_id, employee_id, director_only=False)
    access, active = await _locked_warehouse_access(session, org_id, warehouse_id, employee_id)
    if access is None and target is None:
        raise HTTPException(404, "Сотрудник не найден в этой организации")
    history = _history(org_id, ACTION)
    key = {"warehouse_id": warehouse_id, "employee_id": employee_id}
    if command is not None:
        detail = {**key, **command.model_dump(mode="json"), "actor_user_id": scope._user_id}
        existing = await _replay(session, history, scope, detail, RecordedShipAccess, {"previous_can_ship"})
        if existing is not None:
            return _receipt(*existing)

    latest = await session.scalar(history.where(
        Audit.detail["warehouse_id"].as_string() == str(warehouse_id),
        Audit.detail["employee_id"].as_string() == str(employee_id),
    ).order_by(Audit.id.desc()).limit(1))
    previous = access is not None and access.can_ship is True
    revision = latest.id if latest is not None else 0
    if latest is not None:
        recorded = _recorded(latest, RecordedShipAccess)
        if recorded.can_ship is not previous:
            raise HTTPException(409, "Состояние права отгрузки расходится с журналом")
    if command is None:
        return {**key, "can_ship": previous, "revision": revision}
    if command.expected_revision != revision:
        raise HTTPException(409, "Право уже изменилось. Обновите данные и повторите действие")
    if command.can_ship and not active:
        raise HTTPException(409, "На неактивном складе можно только отозвать право")
    if command.can_ship and target is None:
        raise HTTPException(403, "Выдать право можно только действующему сотруднику организации")
    if command.can_ship and (access is None or access.can_read is not True):
        raise HTTPException(409, "Сначала выдайте сотруднику право «Просмотр» на этом складе")
    if access is not None:
        access.can_ship = command.can_ship
    record = RecordedShipAccess(**detail, previous_can_ship=previous)
    row = Audit(organization_id=org_id, actor=scope._identity[1], action=ACTION, detail=record.model_dump(mode="json"))
    session.add(row)
    await session.flush()
    return _receipt(row, record)
