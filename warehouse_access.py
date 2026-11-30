"""Read-only foundation for explicit employee-to-warehouse capabilities."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from fastapi import HTTPException
from sqlalchemy import select

from core.domain.models import User
from core.services.auth import CurrentUser
from core.services.config import get_settings
from modules.accounting.gateway import AccountingService
from modules.hr.models import Employee
from modules.wms.models import WarehouseDirectory, WarehouseEmployeeAccess


@dataclass(frozen=True)
class WarehouseAccessScope:
    """Server-minted identity scope bound to one organization and transaction."""

    _session: Any = field(repr=False, compare=False)
    _transaction: Any = field(repr=False, compare=False)
    _nested_transaction: Any = field(repr=False, compare=False)
    _user_id: int = field(repr=False)
    _identity: tuple[str, str] = field(repr=False)
    _roles: tuple[str, ...] = field(repr=False)
    organization_id: int
    employee_id: int
    warehouse_ids: tuple[int, ...] | None = None
    warehouse_names: tuple[str, ...] | None = None


_SCOPE_REGISTRY_KEY = "_wms_warehouse_access_scope_registry_v1"


def _scope_facts(scope: WarehouseAccessScope) -> tuple[Any, ...]:
    return (
        id(scope._session),
        id(scope._transaction),
        id(scope._nested_transaction),
        scope._user_id,
        scope._identity,
        scope._roles,
        scope.organization_id,
        scope.employee_id,
        scope.warehouse_ids,
        scope.warehouse_names,
    )


def _issued_scopes(session, transaction) -> dict[int, tuple[WarehouseAccessScope, tuple[Any, ...]]]:
    registry = session.info.get(_SCOPE_REGISTRY_KEY)
    if not isinstance(registry, dict) or registry.get("transaction") is not transaction:
        registry = {"transaction": transaction, "scopes": {}}
        session.info[_SCOPE_REGISTRY_KEY] = registry
    scopes = registry.get("scopes")
    if not isinstance(scopes, dict):
        scopes = {}
        registry["scopes"] = scopes
    return scopes


def _issue_scope(
    session,
    transaction,
    nested_transaction,
    user_id: int,
    identity: tuple[str, str],
    roles: tuple[str, ...],
    organization_id: int,
    employee_id: int,
    warehouse_ids: tuple[int, ...] | None = None,
    warehouse_names: tuple[str, ...] | None = None,
) -> WarehouseAccessScope:
    scope = WarehouseAccessScope(
        _session=session,
        _transaction=transaction,
        _nested_transaction=nested_transaction,
        _user_id=user_id,
        _identity=identity,
        _roles=roles,
        organization_id=organization_id,
        employee_id=employee_id,
        warehouse_ids=warehouse_ids,
        warehouse_names=warehouse_names,
    )
    _issued_scopes(session, transaction)[id(scope)] = (scope, _scope_facts(scope))
    return scope


async def resolve_warehouse_access_scope(
    session,
    user: CurrentUser,
    organization_id: int,
    *,
    core=None,
    required_permission: str | None = None,
    required_package: str | None = None,
) -> WarehouseAccessScope | None:
    """Resolve a current org member to an active persisted employee, without flushing."""
    root_transaction = session.sync_session.get_transaction()
    nested_transaction = session.sync_session.get_nested_transaction()
    if (
        not session.is_active
        or (root_transaction is not None and not root_transaction.is_active)
        or (nested_transaction is not None and not nested_transaction.is_active)
        or type(organization_id) is not int
        or organization_id <= 0
        or not getattr(user, "roles", None)
        or session.new
        or session.dirty
        or session.deleted
        or (required_permission is not None and (core is None or required_package is not None))
        or (required_package is not None and (not isinstance(required_package, str) or not required_package))
    ):
        return None

    subject = getattr(user, "keycloak_user_id", None)
    if subject is not None:
        if not isinstance(subject, str) or not subject:
            return None
        identity_filter = User.keycloak_user_id == subject
        identity = ("oidc", subject)
    else:
        if get_settings().auth_mode != "dev":
            return None
        username = getattr(user, "username", None)
        if not isinstance(username, str) or not username.strip():
            return None
        identity_filter = User.username == username
        identity = ("dev", username)

    with session.no_autoflush:
        try:
            # This establishes the organization lock before User -> Employee locks.
            await AccountingService().source_member(session, organization_id, user)
        except HTTPException as exc:
            if exc.status_code == 403:
                return None
            raise

        persisted_user = await session.scalar(
            select(User)
            .where(identity_filter)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            persisted_user is None
            or persisted_user.status != "active"
            or type(persisted_user.employee_id) is not int
            or persisted_user.employee_id <= 0
        ):
            return None

        employee = await session.scalar(
            select(Employee)
            .where(Employee.id == persisted_user.employee_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if employee is None or employee.status != "active":
            return None

        # Request roles may predate a wait on the organization/user locks. For
        # shipment writes, derive the functional permission from that locked,
        # persisted identity before minting the warehouse scope.
        if required_permission is not None or required_package is not None:
            from core.services.auth import (
                EffectiveIdentityLookupError,
                has_permission,
                resolve_effective_dev_user,
                resolve_effective_oidc_user,
            )

            try:
                if user.keycloak_user_id:
                    effective_user = await resolve_effective_oidc_user(user, session)
                elif get_settings().auth_mode == "dev":
                    effective_user = await resolve_effective_dev_user(user, session)
                else:
                    return None
            except EffectiveIdentityLookupError:
                return None
            if (effective_user.username != user.username
                    or effective_user.local_status not in {None, "active"}
                    or effective_user.crm_restricted):
                return None
            if required_permission is not None and not has_permission(core, effective_user, required_permission):
                return None
            if required_package is not None:
                from config.access import is_package_allowed
                if not is_package_allowed(required_package, effective_user.roles):
                    return None
            roles = effective_user.roles
        else:
            roles = getattr(user, "roles", None)

    transaction = session.sync_session.get_transaction()
    nested_transaction = session.sync_session.get_nested_transaction()
    if (
        transaction is None
        or not session.in_transaction()
        or not session.is_active
        or not transaction.is_active
        or (nested_transaction is not None and not nested_transaction.is_active)
    ):
        return None
    if not isinstance(roles, (list, tuple)) or any(not isinstance(role, str) for role in roles):
        return None
    return _issue_scope(
        session,
        transaction,
        nested_transaction,
        persisted_user.id,
        identity,
        tuple(sorted(set(roles))),
        organization_id,
        employee.id,
    )


def validate_warehouse_access_scope(session, organization_id: int, scope: WarehouseAccessScope) -> None:
    """Reject a scope reused across sessions, transactions, organizations, or dirty state."""
    transaction = session.sync_session.get_transaction()
    nested_transaction = session.sync_session.get_nested_transaction()
    if (
        not isinstance(scope, WarehouseAccessScope)
        or scope._session is not session
        or scope._transaction is not transaction
        or scope._nested_transaction is not nested_transaction
        or not session.in_transaction()
        or not session.is_active
        or transaction is None
        or not transaction.is_active
        or (nested_transaction is not None and not nested_transaction.is_active)
        or scope.organization_id != organization_id
        or session.new
        or session.dirty
        or session.deleted
    ):
        raise HTTPException(status_code=403, detail="Доступ к складу требует повторной проверки")
    registry = session.info.get(_SCOPE_REGISTRY_KEY)
    if not isinstance(registry, dict) or registry.get("transaction") is not transaction:
        raise HTTPException(status_code=403, detail="Доступ к складу требует повторной проверки")
    issued = registry.get("scopes", {}).get(id(scope))
    if (
        not isinstance(issued, tuple)
        or len(issued) != 2
        or issued[0] is not scope
        or issued[1] != _scope_facts(scope)
    ):
        raise HTTPException(status_code=403, detail="Доступ к складу требует повторной проверки")


async def restrict_warehouse_access_scope(
    session,
    scope: WarehouseAccessScope,
    warehouse_ids: Sequence[int],
    action: str,
) -> WarehouseAccessScope:
    """Narrow a clean server scope to exact active warehouses with the requested grant."""
    validate_warehouse_access_scope(session, scope.organization_id, scope)
    if not isinstance(action, str) or action not in {"read", "select", "reserve", "ship", "receive"}:
        return _issue_scope(
            session, scope._transaction, scope._nested_transaction, scope._user_id,
            scope._identity, scope._roles, scope.organization_id, scope.employee_id, (), (),
        )
    if (
        not isinstance(warehouse_ids, (list, tuple))
        or any(type(warehouse_id) is not int or warehouse_id <= 0 for warehouse_id in warehouse_ids)
        or len(set(warehouse_ids)) != len(warehouse_ids)
    ):
        return _issue_scope(
            session, scope._transaction, scope._nested_transaction, scope._user_id,
            scope._identity, scope._roles, scope.organization_id, scope.employee_id, (), (),
        )
    if scope.warehouse_ids is not None and any(
        warehouse_id not in scope.warehouse_ids for warehouse_id in warehouse_ids
    ):
        raise HTTPException(status_code=403, detail="Нельзя расширить уже ограниченный доступ к складу")
    if not warehouse_ids:
        return _issue_scope(
            session, scope._transaction, scope._nested_transaction, scope._user_id,
            scope._identity, scope._roles, scope.organization_id, scope.employee_id, (), (),
        )

    with session.no_autoflush:
        rows = (
            await session.execute(
                select(
                    WarehouseDirectory.id,
                    WarehouseDirectory.name,
                    WarehouseEmployeeAccess.can_read,
                    WarehouseEmployeeAccess.can_select,
                    WarehouseEmployeeAccess.can_reserve,
                    WarehouseEmployeeAccess.can_ship,
                    WarehouseEmployeeAccess.can_receive,
                )
                .join(
                    WarehouseEmployeeAccess,
                    WarehouseEmployeeAccess.warehouse_id == WarehouseDirectory.id,
                )
                .where(
                    WarehouseDirectory.id.in_(warehouse_ids),
                    WarehouseDirectory.organization_id == scope.organization_id,
                    WarehouseDirectory.is_active.is_(True),
                    WarehouseEmployeeAccess.employee_id == scope.employee_id,
                )
            )
        ).all()

    access_by_id = {row.id: row for row in rows}
    allowed_ids = []
    allowed_names = []
    for warehouse_id in warehouse_ids:
        row = access_by_id.get(warehouse_id)
        if row is None or row.can_read is not True:
            continue
        if action == "select" and row.can_select is not True:
            continue
        if action == "reserve" and row.can_reserve is not True:
            continue
        if action == "ship" and row.can_ship is not True:
            continue
        if action == "receive" and row.can_receive is not True:
            continue
        allowed_ids.append(row.id)
        allowed_names.append(row.name)
    return _issue_scope(
        session, scope._transaction, scope._nested_transaction, scope._user_id,
        scope._identity, scope._roles, scope.organization_id, scope.employee_id,
        tuple(allowed_ids), tuple(allowed_names),
    )


async def lock_warehouse_access_scope_for_names(
    session,
    scope: WarehouseAccessScope,
    warehouse_names: Sequence[str],
    action: str,
    *,
    require_all: bool = True,
    include_inactive: bool = False,
) -> WarehouseAccessScope:
    """Lock exact directory rows, then share-lock current employee grants.

    The caller must acquire all corresponding warehouse-name advisory locks first.
    ``select`` is intentionally not an invoice capability. Reserve requires read
    plus reserve; physical shipment requires read plus the separate ship grant;
    preview/history require read only. Historical reads may include a deactivated
    directory row, but never bypass the employee's current read grant.
    """
    validate_warehouse_access_scope(session, scope.organization_id, scope)
    if action not in {"read", "reserve", "ship", "receive"}:
        raise HTTPException(403, detail="Недопустимая складская capability")
    if not isinstance(require_all, bool) or not isinstance(include_inactive, bool):
        raise HTTPException(403, detail="Складской доступ требует повторной проверки")
    if include_inactive and action != "read":
        raise HTTPException(403, detail="Деактивированный склад доступен только для чтения истории")
    if (
        not isinstance(warehouse_names, (list, tuple))
        or any(not isinstance(name, str) or not name.strip() or len(name) > 128 for name in warehouse_names)
    ):
        raise HTTPException(403, detail="Складской доступ требует повторной проверки")
    names = tuple(sorted(set(warehouse_names)))
    if (scope.warehouse_ids is None) != (scope.warehouse_names is None):
        raise HTTPException(403, detail="Складской доступ требует повторной проверки")
    allowed_pairs = None
    if scope.warehouse_ids is not None:
        if len(scope.warehouse_ids) != len(scope.warehouse_names):
            raise HTTPException(403, detail="Складской доступ требует повторной проверки")
        allowed_pairs = set(zip(scope.warehouse_ids, scope.warehouse_names))
    if scope.warehouse_names is not None and any(name not in scope.warehouse_names for name in names):
        raise HTTPException(403, detail="Нельзя расширить уже ограниченный доступ к складу")
    if not names:
        if require_all:
            raise HTTPException(403, detail="Для операции требуется явный склад")
        return _issue_scope(
            session, scope._transaction, scope._nested_transaction, scope._user_id,
            scope._identity, scope._roles, scope.organization_id, scope.employee_id, (), (),
        )

    with session.no_autoflush:
        directory_statement = select(WarehouseDirectory.id, WarehouseDirectory.name).where(
            WarehouseDirectory.organization_id == scope.organization_id,
            WarehouseDirectory.name.in_(names),
        )
        if not include_inactive:
            directory_statement = directory_statement.where(WarehouseDirectory.is_active.is_(True))
        directory_rows = (await session.execute(
            directory_statement
            .order_by(WarehouseDirectory.id)
            .with_for_update(of=WarehouseDirectory)
            .execution_options(populate_existing=True)
        )).all()
        by_name = {row.name: row.id for row in directory_rows}
        if len(by_name) != len(directory_rows):
            raise HTTPException(409, detail="Название склада неоднозначно; требуется сверка")
        if allowed_pairs is not None:
            by_name = {
                name: warehouse_id
                for name, warehouse_id in by_name.items()
                if (warehouse_id, name) in allowed_pairs
            }
        if require_all and set(by_name) != set(names):
            raise HTTPException(403, detail="Нет доступа к выбранному складу")

        directory_ids = tuple(sorted(by_name.values()))
        access_rows = []
        if directory_ids:
            access_rows = (await session.execute(
                select(
                    WarehouseEmployeeAccess.warehouse_id,
                    WarehouseEmployeeAccess.can_read,
                    WarehouseEmployeeAccess.can_reserve,
                    WarehouseEmployeeAccess.can_ship,
                    WarehouseEmployeeAccess.can_receive,
                )
                .where(
                    WarehouseEmployeeAccess.employee_id == scope.employee_id,
                    WarehouseEmployeeAccess.warehouse_id.in_(directory_ids),
                )
                .order_by(WarehouseEmployeeAccess.warehouse_id)
                .with_for_update(read=True, of=WarehouseEmployeeAccess)
                .execution_options(populate_existing=True)
            )).all()

    grants = {row.warehouse_id: row for row in access_rows}
    allowed_ids = []
    allowed_names = []
    for name in names:
        warehouse_id = by_name.get(name)
        grant = grants.get(warehouse_id)
        allowed = grant is not None and grant.can_read is True
        if action == "reserve":
            allowed = allowed and grant.can_reserve is True
        elif action == "ship":
            allowed = allowed and grant.can_ship is True
        elif action == "receive":
            allowed = allowed and grant.can_receive is True
        if not allowed:
            if require_all:
                raise HTTPException(403, detail="Нет доступа к выбранному складу")
            continue
        allowed_ids.append(warehouse_id)
        allowed_names.append(name)

    if require_all and (set(allowed_names) != set(names) or len(allowed_ids) != len(names)):
        raise HTTPException(403, detail="Нет доступа к выбранному складу")
    return _issue_scope(
        session, scope._transaction, scope._nested_transaction, scope._user_id,
        scope._identity, scope._roles, scope.organization_id, scope.employee_id,
        tuple(allowed_ids), tuple(allowed_names),
    )


async def recheck_warehouse_access_scope(
    session,
    organization_id: int,
    scope: WarehouseAccessScope,
    action: str,
) -> None:
    """Share-lock and recheck a previously narrowed scope after directory locks."""
    validate_warehouse_access_scope(session, organization_id, scope)
    if action not in {"read", "reserve", "ship", "receive"}:
        raise HTTPException(403, detail="Недопустимая складская capability")
    ids = scope.warehouse_ids
    names = scope.warehouse_names
    if (
        ids is None or names is None or len(ids) != len(names)
        or not ids or len(ids) != len(set(ids)) or len(names) != len(set(names))
    ):
        raise HTTPException(403, detail="Складской доступ требует повторной проверки")
    with session.no_autoflush:
        rows = (await session.execute(
            select(
                WarehouseDirectory.id,
                WarehouseDirectory.name,
                WarehouseEmployeeAccess.can_read,
                WarehouseEmployeeAccess.can_reserve,
                WarehouseEmployeeAccess.can_ship,
                WarehouseEmployeeAccess.can_receive,
            )
            .join(
                WarehouseEmployeeAccess,
                WarehouseEmployeeAccess.warehouse_id == WarehouseDirectory.id,
            )
            .where(
                WarehouseDirectory.organization_id == organization_id,
                WarehouseDirectory.id.in_(ids),
                WarehouseDirectory.is_active.is_(True),
                WarehouseEmployeeAccess.employee_id == scope.employee_id,
            )
            .order_by(WarehouseDirectory.id)
            .with_for_update(read=True, of=WarehouseEmployeeAccess)
            .execution_options(populate_existing=True)
        )).all()
    expected_pairs = dict(zip(ids, names))
    grants = {row.id: row for row in rows}
    if set(grants) != set(ids) or any(
        grants[warehouse_id].name != expected_pairs[warehouse_id]
        or grants[warehouse_id].can_read is not True
        or (action == "reserve" and grants[warehouse_id].can_reserve is not True)
        or (action == "ship" and grants[warehouse_id].can_ship is not True)
        or (action == "receive" and grants[warehouse_id].can_receive is not True)
        for warehouse_id in ids
    ):
        raise HTTPException(403, detail="Нет доступа к выбранному складу")


async def can_access_warehouse(
    session,
    user: CurrentUser,
    organization_id: int,
    warehouse_id: int,
    action: str,
) -> bool:
    """Compatibility check backed by the shared resolver; never writes or commits."""
    if not isinstance(action, str) or action not in {"read", "select", "reserve", "ship", "receive"}:
        return False
    if type(warehouse_id) is not int or warehouse_id <= 0:
        return False
    scope = await resolve_warehouse_access_scope(session, user, organization_id)
    if scope is None:
        return False
    narrowed = await restrict_warehouse_access_scope(session, scope, [warehouse_id], action)
    return narrowed.warehouse_ids == (warehouse_id,)
