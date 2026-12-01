"""Warehouse handoff for a verified internal shipment act."""
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select

from modules.wms.models import Task

RETURN_TASK = "return-intake"


async def return_task_warehouses(session, core, user, organization_id, names):
    from modules.wms.origin_tracking import lock_warehouse_names
    from modules.wms.warehouse_access import (
        lock_warehouse_access_scope_for_names,
        resolve_warehouse_access_scope,
    )

    scope = await resolve_warehouse_access_scope(
        session, user, organization_id, core=core, required_permission="wms.read",
    )
    if scope is None:
        return set()
    names = sorted(names if scope.warehouse_names is None else names.intersection(scope.warehouse_names))
    if not names:
        return set()
    await lock_warehouse_names(session, names)
    access = await lock_warehouse_access_scope_for_names(
        session, scope, names, "read", require_all=False, include_inactive=True,
    )
    return set(access.warehouse_names or ())


async def tasks_for_shipment(session, org, document, source_key, request_key=None):
    from modules.wms.invoice_shipments import PhysicalShipmentAct, act_result

    if document.kind != "invoice":
        raise HTTPException(404, "Счёт не найден")
    act = await session.scalar(select(PhysicalShipmentAct).where(
        PhysicalShipmentAct.organization_id == org,
        PhysicalShipmentAct.document_id == document.id,
        PhysicalShipmentAct.document_version == document.version,
        PhysicalShipmentAct.content_sha256 == document.content_sha256,
        PhysicalShipmentAct.source_key == source_key,
    ))
    if act is None:
        raise HTTPException(404, "Акт этой версии счёта не найден")
    receipt = await act_result(session, act)
    warehouses = sorted({line["warehouse"] for line in receipt["snapshot"]["lines"]})
    rows = (await session.scalars(select(Task).where(
        Task.organization_id == org, Task.kind == RETURN_TASK, Task.doc_ref == source_key,
    ).order_by(Task.id.desc()))).all()
    # The calling CRM route takes the organization lock, including when no task exists yet.
    latest = {task.warehouse: task for task in reversed(rows) if task.warehouse in warehouses}
    if request_key is not None:
        key = str(request_key)
        same_request = [task for task in rows if task.note.partition("/")[0] == key]
        open_tasks = [task for task in latest.values() if task.status == "open"]
        if same_request or open_tasks:
            return serialize_tasks(same_request or list(latest.values()))
        for warehouse in warehouses:
            task = Task(organization_id=org, kind=RETURN_TASK, sku_code="", warehouse=warehouse,
                        status="open", doc_ref=source_key, note=key)
            session.add(task)
            latest[warehouse] = task
        await session.flush()
    return serialize_tasks(list(latest.values()))


def serialize_tasks(tasks):
    return [{"id": task.id, "warehouse": task.warehouse, "status": task.status} for task in tasks]


async def read_task_lock(session, org, source_key, task_id):
    task = await session.scalar(select(Task).where(
        Task.id == task_id, Task.organization_id == org, Task.kind == RETURN_TASK, Task.doc_ref == source_key,
    ).with_for_update())
    if task is None:
        raise HTTPException(404, "Задача приёмки по этому акту не найдена")
    return task


def finish_task(task, intake_key):
    task.status = "done"
    task.done_at = datetime.now(UTC).replace(tzinfo=None)
    task.note = f"{task.note.partition('/')[0]}/{intake_key}"
