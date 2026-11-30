"""WMS-owned implementation of the core invoice reservation facade."""
from fastapi import HTTPException

from modules.wms.invoice_reservations import (
    ReleaseInput,
    ReserveInput,
    _digest,
    invoice_availability,
    release,
    release_preview,
    reserve,
)


async def _readable_shipment_originals(session, core, user, organization_id, acts):
    from modules.wms.invoice_shipments import (
        lock_warehouse_read_scope,
        snapshot_warehouse_names_for_access,
    )

    act_warehouses = {}
    for act in acts:
        try:
            act_warehouses[act.id] = set(snapshot_warehouse_names_for_access(act.snapshot))
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
    if not act_warehouses:
        return set()
    try:
        scope = await lock_warehouse_read_scope(
            session, core, user, organization_id, sorted(set().union(*act_warehouses.values())),
            required_permission="wms.read", require_all=False,
        )
    except HTTPException as exc:
        if exc.status_code in {403, 409}:
            return set()
        raise
    available = set(scope.warehouse_names)
    return {act_id for act_id, names in act_warehouses.items() if names <= available}


def _shipment_batch_metadata(organization_id, binding, line, *, include_purchase_basis=False):
    try:
        source = binding.source_snapshot
        if (binding.organization_id != organization_id or source["organization_id"] != organization_id
                or source["receipt_id"] != binding.source_receipt_id or source["version"] != binding.source_version):
            raise ValueError
        link, = (item for item in binding.line_bindings if item["receipt_line_id"] == line.id)
        position = link["position"]
        if type(position) is not int or position < 1:
            raise ValueError
        source_line = f"procurement:receipt:{binding.source_receipt_id}:{binding.source_version}:{position}"
        primary_line = source["lines"][position - 1]
        document = source["document"]
        item = document["items"][position - 1]
        if (link["source_line"] != source_line or link["sku_code"] != line.sku_code
                or primary_line["source_line"] != source_line or primary_line["position"] != position
                or primary_line["sku"] != item["sku"] or primary_line["unit"] != item["unit"]
                or primary_line["lot"] != line.batch_ref or item["lot"] != line.batch_ref):
            raise ValueError
        metadata = item.get("lot_metadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError
        result = {"primary_source_line": source_line, "metadata": metadata, "unit": item["unit"]}
        if include_purchase_basis:
            result["purchase_basis"] = {
                "receipt_id": binding.source_receipt_id, "version": binding.source_version, "position": position,
                "reference": document.get("invoice_reference"), "document_date": document.get("document_date"),
            }
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(409, "Shipment batch does not match the frozen purchase receipt") from exc
    return result


async def _shipment_return_link(session, organization_id, receipt, line, movement_id):
    from sqlalchemy import select

    from modules.accounting.shipment_return_posting import ShipmentReturnAccountingLine
    from modules.wms.return_admission import (
        ShipmentReturnStockAdmission,
        ShipmentReturnStockAdmissionLine,
    )

    linked = (await session.execute(select(
        ShipmentReturnStockAdmissionLine, ShipmentReturnStockAdmission, ShipmentReturnAccountingLine,
    ).join(
        ShipmentReturnStockAdmission,
        ShipmentReturnStockAdmission.id == ShipmentReturnStockAdmissionLine.admission_id,
    ).join(
        ShipmentReturnAccountingLine,
        (ShipmentReturnAccountingLine.receipt_id == ShipmentReturnStockAdmission.accounting_receipt_id)
        & (ShipmentReturnAccountingLine.quality_line_id == ShipmentReturnStockAdmissionLine.quality_line_id)
        & ShipmentReturnAccountingLine.accounting_line_id.is_not_distinct_from(
            ShipmentReturnStockAdmissionLine.accounting_line_id),
    ).where(
        ShipmentReturnStockAdmissionLine.receipt_line_id == line.id,
        ShipmentReturnStockAdmission.organization_id == organization_id,
    ).execution_options(populate_existing=True))).one_or_none()
    if linked is None:
        raise HTTPException(409, "Shipment batch has no exact customer return accounting source")
    admission_line, admission, accounting_line = linked
    if (admission.receipt_id != receipt.id or admission.status != "admitted"
            or admission_line.source_movement_id != movement_id or admission_line.internal_lot_id != line.batch_ref
            or accounting_line.receipt_id != admission.accounting_receipt_id
            or accounting_line.quality_line_id != admission_line.quality_line_id
            or accounting_line.sku_code != line.sku_code):
        raise HTTPException(409, "Customer return shipment batch lineage changed")
    return admission_line, admission, accounting_line


async def _return_purchase_basis(session, organization_id, returned_line, source):
    """Read the original immutable purchase without checking its current warehouse policy."""
    from sqlalchemy import select

    from modules.wms.models import Receipt, ReceiptLine, StockMovement
    from modules.wms.primary_receipts import PrimaryReceiptBinding

    seen = {returned_line.id}
    while source.receipt_line_id not in seen:
        seen.add(source.receipt_line_id)
        original = (await session.execute(select(ReceiptLine, Receipt).join(
            Receipt, Receipt.id == ReceiptLine.receipt_id,
        ).join(
            StockMovement, StockMovement.receipt_line_id == ReceiptLine.id,
        ).where(
            ReceiptLine.id == source.receipt_line_id,
            ReceiptLine.sku_code == returned_line.sku_code,
            ReceiptLine.batch_ref == source.original_lot,
            Receipt.organization_id == organization_id,
            Receipt.warehouse == source.warehouse,
            Receipt.status.in_(("accepted", "putaway_done")),
            StockMovement.id == source.source_movement_id,
            StockMovement.organization_id == organization_id,
            StockMovement.warehouse == source.warehouse,
            StockMovement.sku_code == returned_line.sku_code,
            StockMovement.kind == "in",
            StockMovement.reason == "receipt",
            StockMovement.qty == ReceiptLine.accepted_qty,
            StockMovement.qty > 0,
        ).execution_options(populate_existing=True))).one_or_none()
        if original is None:
            break
        line, receipt = original
        if receipt.source == "procurement":
            binding = await session.get(PrimaryReceiptBinding, receipt.id)
            if binding is None:
                break
            return _shipment_batch_metadata(organization_id, binding, line, include_purchase_basis=True)
        if receipt.source != "customer_return":
            break
        _, _, source = await _shipment_return_link(session, organization_id, receipt, line, source.source_movement_id)
    return None


class WmsReservationService:
    def __init__(self, core=None):
        self.core = core

    async def invoice_remainder_preview(self, session, organization_id, source, *, warehouse_access_scope):
        from modules.wms.invoice_remainder import preview
        return await preview(session, organization_id, source, warehouse_access_scope=warehouse_access_scope)

    async def release_invoice_remainder(self, session, organization_id, source, request, actor, *,
                                        warehouse_access_scope):
        from modules.wms.invoice_remainder import release
        return await release(session, organization_id, source, request, actor,
                             warehouse_access_scope=warehouse_access_scope)

    async def production_receipt_status(self, session, organization_id, event_id, source):
        from decimal import Decimal

        from sqlalchemy import select

        from modules.wms.models import Receipt, ReceiptLine, StockMovement
        from modules.wms.production_arrivals import ProductionArrival

        receipt = await session.scalar(select(Receipt).where(Receipt.source_event_id == event_id)
            .with_for_update().execution_options(populate_existing=True))
        if receipt is None:
            return {"state": "awaiting_delivery", "receipt_id": None, "accepted_quantity": None, "rejected_quantity": None}
        if (receipt.organization_id != organization_id or receipt.source != "production"
                or receipt.entity_ref != source["entity_ref"] or receipt.warehouse != source["warehouse"]):
            raise ValueError("Production receipt identity differs from the confirmed source")
        lines = (await session.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id == receipt.id)
            .execution_options(populate_existing=True))).all()
        if len(lines) != 1:
            raise ValueError("Production receipt line set differs from its source")
        line = lines[0]
        if (line.sku_code != source["sku_code"] or line.expected_qty != Decimal(source["qty"])
                or line.location_id != source["location_id"] or line.batch_ref != source["lot"]):
            raise ValueError("Production receipt quantities or dimensions differ from its source")
        accepted = rejected = None
        movements = (await session.scalars(select(StockMovement).where(
            StockMovement.organization_id == organization_id, StockMovement.doc_ref == receipt.number,
            StockMovement.reason == "receipt").order_by(StockMovement.id))).all()
        if receipt.status == "accepted":
            if (line.accepted_qty is None or line.rejected_qty is None or line.accepted_qty < 0
                    or line.rejected_qty < 0 or line.accepted_qty + line.rejected_qty != line.expected_qty):
                raise ValueError("Accepted production receipt has inconsistent QC quantities")
            accepted, rejected = format(line.accepted_qty, ".2f"), format(line.rejected_qty, ".2f")
            expected = [] if line.accepted_qty == 0 else [(line.sku_code, receipt.warehouse, "in",
                line.accepted_qty, line.location_id, line.batch_ref)]
            actual = [(m.sku_code, m.warehouse, m.kind, m.qty, m.location_id, m.batch_ref) for m in movements]
            if actual != expected:
                raise ValueError("Production receipt arrival movements differ from accepted QC")
            binding = await session.get(ProductionArrival, receipt.id)
            if (binding is None or binding.line_id != line.id or binding.event_id != event_id
                    or binding.organization_id != organization_id
                    or binding.accepted_quantity != line.accepted_qty or binding.rejected_quantity != line.rejected_qty
                    or binding.movement_id != (movements[0].id if movements else None)):
                raise ValueError("Production arrival binding does not match receipt and movement")
        elif receipt.status != "pending_qc":
            raise ValueError("Production receipt status requires reconciliation")
        elif movements:
            raise ValueError("Pending production receipt already has arrival movements")
        return {"state": receipt.status, "receipt_id": receipt.id, "accepted_quantity": accepted,
            "rejected_quantity": rejected, "movement_ids": [m.id for m in movements]}

    async def receiving_places(self, session, organization_id, query):
        from fastapi import HTTPException
        from sqlalchemy import or_, select

        from modules.wms.models import Location, WarehouseDirectory

        if type(organization_id) is not int or organization_id <= 0:
            raise HTTPException(422, "Укажите юрлицо для поиска ячейки")
        rows = (await session.scalars(select(Location).join(WarehouseDirectory, (
            (WarehouseDirectory.organization_id == Location.organization_id)
            & (WarehouseDirectory.name == Location.warehouse)
        )).where(Location.organization_id == organization_id,
            WarehouseDirectory.is_active.is_(True), Location.is_active.is_(True), or_(
                Location.code.icontains(query, autoescape=True), Location.warehouse.icontains(query, autoescape=True),
                Location.title.icontains(query, autoescape=True)))
            .order_by(Location.warehouse, Location.code, Location.id).limit(50))).all()
        return [{"location_id": row.id, "organization_id": row.organization_id, "warehouse": row.warehouse,
                 "code": row.code, "zone": row.zone, "title": row.title} for row in rows]

    async def receiving_place(self, session, organization_id, warehouse, location_id):
        from fastapi import HTTPException

        from modules.wms.location_scope import validate_location_ids

        if type(location_id) is not int or location_id <= 0:
            raise HTTPException(409, "Укажите подтверждённую ячейку приёмки")
        try:
            rows = await validate_location_ids(session, organization_id, warehouse, location_id)
        except HTTPException as exc:
            if exc.status_code != 422:
                raise
            raise HTTPException(409, exc.detail) from exc
        location = rows[0]
        return {"location_id": location.id, "warehouse": location.warehouse,
                "code": location.code, "zone": location.zone, "title": location.title}

    async def receipt_reconciliation(self, session, organization_id, source):
        from modules.wms.primary_receipt_reconciliation import reconcile

        return await reconcile(session, organization_id, source)

    async def invoice_fulfillment_snapshot(self, session, organization_id, source):
        from modules.wms.invoice_fulfillment import invoice_fulfillment_snapshot

        return await invoice_fulfillment_snapshot(session, organization_id, source)

    async def invoice_availability(self, session, organization_id, sku_codes, warehouse_scope=None):
        return await invoice_availability(
            session, organization_id, sku_codes, warehouse_scope=warehouse_scope,
        )

    async def resolve_warehouse_access_scope(self, session, organization_id, user):
        from modules.wms.warehouse_access import resolve_warehouse_access_scope

        return await resolve_warehouse_access_scope(session, user, organization_id)

    async def restrict_warehouse_access_scope(self, session, scope, warehouse_ids, action):
        from modules.wms.warehouse_access import restrict_warehouse_access_scope

        return await restrict_warehouse_access_scope(session, scope, warehouse_ids, action)

    async def invoice_warehouse_access_scope(
        self, session, organization_id, base_scope, *, warehouse_names=None, action="read",
    ):
        """Lock and narrow a pre-resolved invoice scope after item/SKU locks."""
        from fastapi import HTTPException
        from sqlalchemy import select

        from modules.wms.models import WarehouseDirectory
        from modules.wms.origin_tracking import lock_warehouse_names
        from modules.wms.warehouse_access import (
            lock_warehouse_access_scope_for_names,
            restrict_warehouse_access_scope,
            validate_warehouse_access_scope,
        )

        if action not in {"read", "reserve"}:
            raise HTTPException(403, "Недопустимая складская capability")
        if base_scope is None:
            return None
        validate_warehouse_access_scope(session, organization_id, base_scope)
        if warehouse_names is None:
            active_ids = (await session.scalars(
                select(WarehouseDirectory.id)
                .where(
                    WarehouseDirectory.organization_id == organization_id,
                    WarehouseDirectory.is_active.is_(True),
                )
                .order_by(WarehouseDirectory.id)
            )).all()
            discovered = await restrict_warehouse_access_scope(
                session, base_scope, active_ids, "read",
            )
            base_scope = discovered
            names = list(discovered.warehouse_names or ())
            require_all = False
        else:
            if (
                not isinstance(warehouse_names, (list, tuple))
                or any(not isinstance(name, str) or not name.strip() for name in warehouse_names)
            ):
                raise HTTPException(403, "Складской доступ требует точный список складов")
            names = sorted(set(warehouse_names))
            require_all = True
        if names:
            await lock_warehouse_names(session, names)
        return await lock_warehouse_access_scope_for_names(
            session, base_scope, names, action, require_all=require_all,
        )

    async def catalog_origin_choices(self, session, organization_id, warehouse_id,
                                    warehouse, sku_id, sku_code, include_origin_metadata=False,
                                    *, selected_scope=None, access_action="select", metadata_version=1):
        from datetime import date, datetime
        from decimal import Decimal

        from fastapi import HTTPException
        from sqlalchemy import and_, or_, select, text

        from modules.wms.models import Receipt, ReceiptLine, StockMovement
        from modules.wms.origin_tracking import (
            available_origin_quantities,
            current_origin_policy,
            lock_warehouse_names,
        )
        from modules.wms.primary_receipts import PrimaryReceiptBinding
        from modules.wms.return_admission import (
            ShipmentReturnStockAdmission,
            ShipmentReturnStockAdmissionLine,
        )

        if type(metadata_version) is not int or metadata_version not in (1, 2) or (metadata_version == 2 and not include_origin_metadata):
            raise HTTPException(422, "Недопустимая версия сведений о партиях")
        if any(type(value) is not int or not 0 < value <= 2_147_483_647
               for value in (organization_id, warehouse_id, sku_id)):
            raise HTTPException(422, "Укажите выбранные организацию, склад и товар")
        if (not isinstance(warehouse, str) or not warehouse.strip() or len(warehouse) > 128
                or not isinstance(sku_code, str) or not sku_code.strip() or len(sku_code) > 64):
            raise HTTPException(409, "Выбранные склад и товар требуют повторной проверки")

        await lock_warehouse_names(session, [warehouse])
        if selected_scope is not None:
            from modules.wms.models import WarehouseEmployeeAccess
            from modules.wms.warehouse_access import validate_warehouse_access_scope

            if access_action not in {"read", "select"}:
                raise HTTPException(403, "Недопустимая складская capability")
            validate_warehouse_access_scope(session, organization_id, selected_scope)
            if (selected_scope.warehouse_ids != (warehouse_id,)
                    or selected_scope.warehouse_names != (warehouse,)):
                raise HTTPException(403, "Нет доступа к выбранному складу")
            access_row = (await session.execute(select(
                WarehouseEmployeeAccess.can_read,
                WarehouseEmployeeAccess.can_select,
            ).where(
                WarehouseEmployeeAccess.employee_id == selected_scope.employee_id,
                WarehouseEmployeeAccess.warehouse_id == warehouse_id,
            ).with_for_update(
                read=True, of=WarehouseEmployeeAccess,
            ).execution_options(populate_existing=True))).one_or_none()
            if (access_row is None or access_row.can_read is not True
                    or (access_action == "select" and access_row.can_select is not True)):
                raise HTTPException(403, "Нет доступа к выбранному складу")

        policy = await current_origin_policy(
            session, organization_id, [warehouse], lock_rows=False,
        )
        selected = policy.get(warehouse)
        if selected is None or selected["warehouse_id"] != warehouse_id:
            raise HTTPException(409, "Выбранный склад изменился. Обновите подбор")

        certified = selected["mode"] == "receipt_bound_v1"
        choices = []
        metadata_by_source = {}
        if certified:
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
            free_by_source = await available_origin_quantities(
                session, organization_id=organization_id, warehouse_id=warehouse_id,
                warehouse=warehouse, sku_code=sku_code,
            )
            source_ids = sorted(free_by_source)
            if any(type(source_id) is not int or not 0 < source_id <= 2_147_483_647
                   for source_id in source_ids):
                raise HTTPException(409, "Источники остатка требуют сверки")
            if source_ids:
                if include_origin_metadata:
                    columns = [
                        StockMovement.id, StockMovement.receipt_line_id,
                        ReceiptLine.receipt_id, Receipt.number,
                        StockMovement.batch_ref, ReceiptLine.batch_ref, Receipt.decided_at,
                        Receipt.source,
                    ]
                    if metadata_version == 2:
                        columns.extend((
                            PrimaryReceiptBinding.organization_id, PrimaryReceiptBinding.command,
                        ))
                        if return_admission_schema:
                            columns.extend((
                                ShipmentReturnStockAdmission.id, ShipmentReturnStockAdmission.organization_id,
                                ShipmentReturnStockAdmission.admitted_on, ShipmentReturnStockAdmission.warehouse_id,
                                ShipmentReturnStockAdmission.warehouse,
                            ))
                    query = (select(*columns).select_from(StockMovement)
                        .join(ReceiptLine, StockMovement.receipt_line_id == ReceiptLine.id)
                        .join(Receipt, ReceiptLine.receipt_id == Receipt.id))
                    if return_admission_schema:
                        query = query.outerjoin(
                            ShipmentReturnStockAdmissionLine,
                            ShipmentReturnStockAdmissionLine.receipt_line_id == ReceiptLine.id,
                        ).outerjoin(
                            ShipmentReturnStockAdmission,
                            ShipmentReturnStockAdmission.id == ShipmentReturnStockAdmissionLine.admission_id,
                        )
                    if metadata_version == 2:
                        query = query.outerjoin(
                        PrimaryReceiptBinding,
                        PrimaryReceiptBinding.receipt_id == Receipt.id,
                        )
                    source_filter = and_(Receipt.source == "procurement",
                                         Receipt.status.in_(("accepted", "putaway_done")))
                    if return_admission_schema:
                        source_filter = or_(
                            source_filter,
                            and_(Receipt.source == "customer_return",
                                 ShipmentReturnStockAdmission.id.is_not(None),
                                 ShipmentReturnStockAdmission.organization_id == organization_id,
                                 ShipmentReturnStockAdmission.warehouse_id == warehouse_id,
                                 ShipmentReturnStockAdmission.warehouse == warehouse),
                        )
                    movement_rows = (await session.execute(query.where(
                            StockMovement.id.in_(source_ids),
                            StockMovement.organization_id == organization_id,
                            StockMovement.sku_code == sku_code,
                            StockMovement.warehouse == warehouse,
                            StockMovement.kind == "in",
                            StockMovement.reason == "receipt",
                            ReceiptLine.sku_code == sku_code,
                            Receipt.organization_id == organization_id,
                            source_filter,
                            Receipt.warehouse == warehouse,
                            Receipt.status.in_(("accepted", "putaway_done")),
                        ).order_by(StockMovement.id)
                        .execution_options(populate_existing=True))).all()
                else:
                    movement_rows = (await session.execute(select(
                        StockMovement.id, StockMovement.receipt_line_id,
                    ).where(StockMovement.id.in_(source_ids))
                        .execution_options(populate_existing=True))).all()
            else:
                movement_rows = []
            receipt_lines = {}
            if include_origin_metadata and len(movement_rows) != len(source_ids):
                raise HTTPException(409, "Связь источника и приёмки требует сверки")
            for row in movement_rows:
                movement_id, receipt_line_id = row[0], row[1]
                if movement_id in receipt_lines:
                    raise HTTPException(409, "Связь источника и приёмки неоднозначна")
                receipt_lines[movement_id] = receipt_line_id
                if include_origin_metadata:
                    (_, _, receipt_id, receipt_number, movement_batch_ref, line_batch_ref,
                     qc_decided_at, receipt_source) = row[:8]
                    if (type(movement_id) is not int or not 0 < movement_id <= 2_147_483_647
                            or type(receipt_line_id) is not int or not 0 < receipt_line_id <= 2_147_483_647
                            or type(receipt_id) is not int or not 0 < receipt_id <= 2_147_483_647
                            or not isinstance(receipt_number, str) or not receipt_number.strip()
                            or movement_batch_ref != line_batch_ref
                            or (movement_batch_ref is not None and not isinstance(movement_batch_ref, str))
                            or (isinstance(movement_batch_ref, str) and len(movement_batch_ref) > 64)
                            or (qc_decided_at is not None and not isinstance(qc_decided_at, datetime))):
                        raise HTTPException(409, "Метаданные приёмки требуют сверки")
                    metadata_by_source[movement_id] = {
                        "receipt_id": receipt_id,
                        "receipt_number": receipt_number,
                        "batch_ref": movement_batch_ref if movement_batch_ref and movement_batch_ref.strip() else None,
                        "qc_decided_at": qc_decided_at.isoformat() if qc_decided_at is not None else None,
                    }
                    if metadata_version == 2:
                        binding_org, command = row[8:10]
                        if receipt_source == "procurement":
                            if (binding_org != organization_id or not isinstance(command, dict)
                                    or command.get("warehouse") != warehouse):
                                raise HTTPException(409, "Связь даты поступления с приёмкой требует сверки")
                            arrival = command.get("arrival_date")
                        elif receipt_source == "customer_return":
                            if not return_admission_schema:
                                raise HTTPException(409, "Миграция зачисления возврата WMS не установлена")
                            admission_id, admission_org, admitted_on, admission_warehouse_id, admission_warehouse = row[10:15]
                            if (type(admission_id) is not int or admission_org != organization_id
                                    or not isinstance(admitted_on, date) or admission_warehouse_id != warehouse_id
                                    or admission_warehouse != warehouse):
                                raise HTTPException(409, "Дата зачисления возврата требует сверки")
                            arrival = admitted_on.isoformat()
                        else:
                            raise HTTPException(409, "Неизвестный источник даты поступления требует сверки")
                        if arrival is not None:
                            try:
                                if not isinstance(arrival, str) or len(arrival) != 10 or date.fromisoformat(arrival).isoformat() != arrival:
                                    raise ValueError("invalid arrival date")
                            except ValueError as exc:
                                raise HTTPException(409, "Дата поступления требует сверки") from exc
                        metadata_by_source[movement_id]["arrival_date"] = arrival
            if set(receipt_lines) != set(source_ids):
                raise HTTPException(409, "Связь источника и приёмки требует сверки")
            for source_id in source_ids:
                receipt_line_id = receipt_lines[source_id]
                quantity = free_by_source[source_id]
                if (type(receipt_line_id) is not int or not 0 < receipt_line_id <= 2_147_483_647
                        or not isinstance(quantity, Decimal) or not quantity.is_finite()
                        or quantity < 0 or quantity >= Decimal("1000000000000")
                        or quantity != quantity.quantize(Decimal("0.01"))):
                    raise HTTPException(409, "Свободное количество источника требует сверки")
                choices.append({
                    "source_movement_id": source_id,
                    "receipt_line_id": receipt_line_id,
                    "free": format(quantity, ".2f"),
                })
                if include_origin_metadata:
                    metadata = metadata_by_source.get(source_id)
                    if metadata is None:
                        raise HTTPException(409, "Метаданные приёмки отсутствуют")
                    metadata_by_source[source_id] = {
                        "source_movement_id": source_id,
                        "receipt_line_id": receipt_line_id,
                        **metadata,
                    }

        payload = {
            "schema_version": 1,
            "organization_id": organization_id,
            "warehouse_id": warehouse_id,
            "warehouse": warehouse,
            "sku_id": sku_id,
            "sku_code": sku_code,
            "policy": selected["mode"],
            "certified": certified,
            "choices": choices,
        }
        result = {**payload, "digest": _digest(payload)}
        if include_origin_metadata:
            rows = [metadata_by_source[source_id] for source_id in sorted(metadata_by_source)]
            return {
                "origin_choices": result,
                "origin_metadata": {
                    "schema_version": metadata_version,
                    "origin_choices_digest": result["digest"],
                    "rows": rows,
                },
            }
        return result

    async def reserve_invoice(
        self, session, organization_id, source, request, actor, *, warehouse_scope=None,
    ):
        return await reserve(session, organization_id, source,
                             ReserveInput.model_validate(request), actor,
                             warehouse_scope=warehouse_scope)

    async def invoice_release_preview(self, session, organization_id, source):
        return await release_preview(session, organization_id, source)

    async def release_invoice(self, session, organization_id, source, request, actor,
                              fulfillment_verifier):
        return await release(session, organization_id, source,
                             ReleaseInput.model_validate(request), actor, fulfillment_verifier)

    async def accounting_shipment_source(self, session, organization_id, key, sales_source):
        from sqlalchemy import select

        from modules.wms.invoice_shipments import (
            PhysicalShipmentAct,
            _read_only_original_claim,
            act_result,
            render_source_document,
        )

        act = await session.scalar(select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.organization_id == organization_id,
            PhysicalShipmentAct.source_key == str(key),
        ).execution_options(populate_existing=True))
        if act is None:
            return None
        await _read_only_original_claim(session, organization_id, act)
        result = await act_result(session, act)
        return {"receipt": result, "document_html": render_source_document(result)}

    async def delivery_issue_acts(self, session, exact_invoice, act_ids, *, issued_through=None):
        from sqlalchemy import select

        from modules.wms.invoice_shipments import PhysicalShipmentAct, act_result

        statement = select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.organization_id == exact_invoice.organization_id,
            PhysicalShipmentAct.document_id == exact_invoice.document_id,
            PhysicalShipmentAct.document_version == exact_invoice.expected_version,
            PhysicalShipmentAct.content_sha256 == exact_invoice.expected_content_sha256,
        )
        if act_ids is not None:
            statement = statement.where(PhysicalShipmentAct.id.in_(act_ids))
        if issued_through is not None:
            statement = statement.where(PhysicalShipmentAct.operation_date <= issued_through)
        order = (PhysicalShipmentAct.operation_date, PhysicalShipmentAct.id) if act_ids is None else (PhysicalShipmentAct.id,)
        rows = (await session.scalars(statement.order_by(*order).execution_options(populate_existing=True))).all()
        result = []
        for row in rows:
            verified = await act_result(session, row)
            result.append({
                "act_id": row.id,
                "digest": verified["digest"],
                "issued_on": row.operation_date,
                "lines": [{key: line[key] for key in ("line_no", "sku_code", "qty")}
                          for line in verified["snapshot"]["lines"]],
            })
        return result

    async def accounting_shipment_prior_lines(self, session, organization_id, receipt):
        """Read verified earlier quantities from this exact issued invoice."""
        earlier = await self.accounting_shipment_prior_acts(session, organization_id, receipt)
        return [line for act in earlier for line in act["snapshot"]["lines"]]

    async def accounting_shipment_prior_acts(self, session, organization_id, receipt):
        from sqlalchemy import select

        from modules.wms.invoice_shipments import PhysicalShipmentAct, act_result

        snapshot = receipt["snapshot"]
        if snapshot["organization_id"] != organization_id:
            raise ValueError("Shipment valuation organization mismatch")
        earlier = await session.scalars(select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.organization_id == organization_id,
            PhysicalShipmentAct.document_id == snapshot["document_id"],
            PhysicalShipmentAct.id < receipt["act_id"],
        ).order_by(PhysicalShipmentAct.id))
        acts = []
        for act in earlier:
            if (act.document_version != snapshot["document_version"]
                    or act.content_sha256 != snapshot["content_sha256"]):
                raise ValueError("Shipment history refers to another version of the invoice")
            acts.append(await act_result(session, act))
        return acts

    async def accounting_shipment_valuation_facts(self, session, organization_id, receipt):
        from datetime import date

        from sqlalchemy import select

        from modules.wms.models import Receipt, ReceiptLine, StockMovement
        from modules.wms.origin_tracking import validate_slice_source
        from modules.wms.primary_receipts import PrimaryReceiptBinding

        previous_lines = await self.accounting_shipment_prior_lines(session, organization_id, receipt)
        snapshot = receipt["snapshot"]
        allocations = []
        for row in snapshot["lines"]:
            if not row.get("origin_slices"):
                raise ValueError("Для расчёта нужна точная связь акта с партиями приёмки.")
            for origin in row["origin_slices"]:
                await validate_slice_source(session, organization_id=organization_id,
                    warehouse_id=row["warehouse_id"], warehouse=row["warehouse"], sku_code=row["sku_code"], row=origin)
                line = await session.get(ReceiptLine, origin["receipt_line_id"])
                movement = await session.get(StockMovement, origin["source_movement_id"])
                if not line.batch_ref or movement.batch_ref != line.batch_ref:
                    raise ValueError("Номер партии расходится с исходным движением приёмки.")
                wms_receipt = await session.get(Receipt, line.receipt_id)
                if wms_receipt is None or wms_receipt.organization_id != organization_id:
                    raise ValueError("Приёмка не принадлежит организации акта отгрузки.")
                if wms_receipt.source == "customer_return":
                    from modules.wms.return_admission import (
                        ShipmentReturnStockAdmission,
                        ShipmentReturnStockAdmissionLine,
                    )

                    admission_link = (await session.execute(select(
                        ShipmentReturnStockAdmissionLine, ShipmentReturnStockAdmission,
                    ).join(
                        ShipmentReturnStockAdmission,
                        ShipmentReturnStockAdmission.id == ShipmentReturnStockAdmissionLine.admission_id,
                    ).where(
                        ShipmentReturnStockAdmissionLine.receipt_line_id == line.id,
                        ShipmentReturnStockAdmissionLine.source_movement_id == movement.id,
                        ShipmentReturnStockAdmission.organization_id == organization_id,
                    ).execution_options(populate_existing=True))).one_or_none()
                    if admission_link is None:
                        raise ValueError("Возвратная партия не имеет точной квитанции зачисления.")
                    admission_line, admission = admission_link
                    if (admission.receipt_id != wms_receipt.id or admission.warehouse != row["warehouse"]
                            or admission.warehouse_id != row["warehouse_id"]
                            or admission_line.sku_code != row["sku_code"]
                            or admission_line.internal_lot_id != line.batch_ref
                            or admission_line.organization_id != organization_id
                            or admission.admitted_on > date.fromisoformat(snapshot["operation_date"])):
                        raise ValueError("Возвратная партия выбрана до даты зачисления или из другой области.")
                    acquisition = {
                        "kind": "customer_return",
                        "admission_id": admission.id,
                        "admission_line_id": admission_line.id,
                        "quality_line_id": admission_line.quality_line_id,
                        "accounting_receipt_id": admission.accounting_receipt_id,
                        "accounting_line_id": admission_line.accounting_line_id,
                    }
                    allocations.append({"line_source": row["source"], "line_no": row["line_no"],
                        "warehouse_id": row["warehouse_id"], "warehouse": row["warehouse"],
                        "sku_code": row["sku_code"],
                        "lot": line.batch_ref, "acquisition": acquisition, **origin})
                    continue
                if wms_receipt.source != "procurement":
                    raise ValueError("Неизвестная приёмка источника партии отгрузки.")
                binding = await session.get(PrimaryReceiptBinding, line.receipt_id)
                if binding is None or binding.organization_id != organization_id or not isinstance(binding.line_bindings, list):
                    raise ValueError("Нет подтверждённой связи приёмки с документом поставщика.")
                links = [item for item in binding.line_bindings
                         if isinstance(item, dict) and item.get("receipt_line_id") == line.id]
                if len(links) != 1:
                    raise ValueError("Строка приёмки не связана однозначно с документом поставщика.")
                position = links[0].get("position")
                source_line = f"procurement:receipt:{binding.source_receipt_id}:{binding.source_version}:{position}"
                if type(position) is not int or position <= 0 or links[0].get("source_line") != source_line:
                    raise ValueError("Не подтверждена точная строка документа поставщика.")
                acquisition = {"receipt_id": binding.source_receipt_id, "version": binding.source_version,
                               "line_number": position, "source_line": source_line}
                allocations.append({"line_source": row["source"], "line_no": row["line_no"],
                    "warehouse_id": row["warehouse_id"], "warehouse": row["warehouse"],
                    "sku_code": row["sku_code"],
                    "lot": line.batch_ref, "acquisition": acquisition, **origin})
        return {"previous_lines": previous_lines, "allocations": allocations}

    async def accounting_shipment_document_batches(
        self, session, organization_id, receipt, *, include_purchase_basis=False, include_return_country=False,
    ):
        from modules.wms.models import Receipt, ReceiptLine
        from modules.wms.origin_tracking import validate_slice_source
        from modules.wms.primary_receipts import PrimaryReceiptBinding

        snapshot = receipt["snapshot"]
        if snapshot["organization_id"] != organization_id:
            raise HTTPException(409, "Shipment batch organization mismatch")
        result = {}
        for row in snapshot["lines"]:
            batches = []
            for origin in row.get("origin_slices", []):
                await validate_slice_source(
                    session, organization_id=organization_id, warehouse_id=row["warehouse_id"],
                    warehouse=row["warehouse"], sku_code=row["sku_code"], row=origin,
                )
                line = await session.get(ReceiptLine, origin["receipt_line_id"])
                source_receipt = await session.get(Receipt, line.receipt_id)
                batch = {**origin, "lot": line.batch_ref, "primary_source_line": None, "metadata": None}
                if source_receipt is not None and source_receipt.source == "procurement":
                    binding = await session.get(PrimaryReceiptBinding, line.receipt_id)
                    if binding is None:
                        raise HTTPException(409, "Shipment batch has no exact procurement source binding")
                    batch.update(_shipment_batch_metadata(
                        organization_id, binding, line, include_purchase_basis=include_purchase_basis,
                    ))
                elif source_receipt is not None and source_receipt.source == "customer_return":
                    admission_line, admission, accounting_line = await _shipment_return_link(
                        session, organization_id, source_receipt, line, origin["source_movement_id"],
                    )
                    batch["customer_return_origin"] = {
                        "admission_id": admission.id,
                        "quality_line_id": admission_line.quality_line_id,
                        "accounting_receipt_id": admission.accounting_receipt_id,
                        "accounting_line_id": admission_line.accounting_line_id,
                        "original_lot": accounting_line.original_lot,
                        "restored_cost_byn": format(accounting_line.restored_cost_byn, ".2f"),
                        "unit": admission_line.unit,
                    }
                    batch["unit"] = admission_line.unit
                    batch["metadata"] = {
                        "origin": "verified_customer_return",
                        "admission_id": admission.id,
                        "quality_line_id": admission_line.quality_line_id,
                        "accounting_line_id": admission_line.accounting_line_id,
                        "original_lot": accounting_line.original_lot,
                        "unit": admission_line.unit,
                    }
                    if include_purchase_basis or include_return_country:
                        purchase = await _return_purchase_basis(session, organization_id, line, accounting_line)
                        if purchase is not None:
                            original_metadata = purchase["metadata"] or {}
                            for field in ("country_of_origin", "is_imported"):
                                if field in original_metadata:
                                    batch["metadata"][field] = original_metadata[field]
                            if include_purchase_basis and original_metadata.get("tnved_code") is not None:
                                batch["metadata"]["tnved_code"] = original_metadata["tnved_code"]
                                batch["tnved_purchase_basis"] = purchase["purchase_basis"]
                        elif include_purchase_basis:
                            raise HTTPException(
                                409, "Не удалось подтвердить исходное поступление партии возврата для электронной ТТН‑1.",
                            )
                else:
                    raise HTTPException(409, "Shipment batch source type requires reconciliation")
                batches.append(batch)
            result[row["source"]] = batches
        return result

    async def accounting_shipment_lot_predecessors(self, session, organization_id, receipt, allocations):
        """Find earlier acts sharing the exact procurement or admitted-return origin."""
        import json
        from datetime import date

        from sqlalchemy import text

        from modules.wms.invoice_shipments import PhysicalShipmentAct, act_result

        if receipt["snapshot"]["organization_id"] != organization_id:
            raise ValueError("Shipment valuation organization mismatch")
        targets = [{
            "warehouse": row["warehouse"], "sku": row["sku_code"], "lot": row["lot"],
            "kind": row["acquisition"].get("kind", "procurement"),
            "source_movement_id": row.get("source_movement_id"),
            "receipt_line_id": row.get("receipt_line_id"),
            **row["acquisition"],
        } for row in allocations]
        has_return = any(target["kind"] == "customer_return" for target in targets)
        if not has_return:
            # Preserve the complete pre-0235 procurement path: the SQL parser
            # never resolves a relation that does not exist on older schemas.
            procurement_targets = [{
                "warehouse": row["warehouse"], "sku": row["sku_code"], "lot": row["lot"],
                **row["acquisition"],
            } for row in allocations]
            predecessor_sql = text("""
                WITH targets AS (
                    SELECT DISTINCT warehouse,sku,lot,receipt_id,version,line_number,source_line
                    FROM jsonb_to_recordset(CAST(:targets AS jsonb)) AS wanted(
                        warehouse text,sku text,lot text,receipt_id int,version int,line_number int,source_line text)
                )
                SELECT a.id
                FROM wms.physical_shipment_act a
                WHERE a.organization_id = :org AND (a.operation_date,a.id) < (:on,:act_id)
                  AND EXISTS (
                    SELECT 1 FROM wms.physical_shipment_line l
                    JOIN targets t ON t.warehouse=l.warehouse AND t.sku=l.sku_code
                    CROSS JOIN LATERAL jsonb_array_elements(a.snapshot::jsonb->'lines') j(line)
                    CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(j.line->'origin_slices')='array'
                         THEN j.line->'origin_slices' ELSE '[]'::jsonb END) s(slice)
                    JOIN wms.receipt_line r ON r.id = CAST(s.slice->>'receipt_line_id' AS int)
                    JOIN wms.primary_receipt_binding b ON b.receipt_id=r.receipt_id
                    WHERE l.act_id=a.id AND j.line->>'source'=l.source
                      AND r.sku_code=t.sku AND r.batch_ref=t.lot AND b.organization_id=:org
                      AND b.source_receipt_id=t.receipt_id AND b.source_version=t.version
                      AND b.line_bindings::jsonb @> jsonb_build_array(jsonb_build_object(
                          'receipt_line_id',r.id,'position',t.line_number,'source_line',t.source_line))
                  )
                ORDER BY a.operation_date,a.id
            """)
            bind_targets = procurement_targets
        else:
            if session.get_bind().dialect.name != "postgresql" or await session.scalar(text(
                "SELECT to_regclass('wms.shipment_return_stock_admission') IS NOT NULL "
                "AND to_regclass('wms.shipment_return_stock_admission_line') IS NOT NULL"
            )) is not True:
                raise ValueError("Return origin predecessor proof requires WMS migration 0235.")
            predecessor_sql = text("""
            WITH targets AS (
                SELECT DISTINCT warehouse,sku,lot,kind,receipt_id,version,line_number,source_line,
                       source_movement_id,receipt_line_id,admission_id,admission_line_id,quality_line_id,
                       accounting_receipt_id,accounting_line_id
                FROM jsonb_to_recordset(CAST(:targets AS jsonb)) AS wanted(
                    warehouse text,sku text,lot text,kind text,receipt_id int,version int,line_number int,
                    source_line text,source_movement_id int,receipt_line_id int,admission_id int,
                    admission_line_id int,quality_line_id int,accounting_receipt_id int,accounting_line_id int)
            )
            SELECT a.id
            FROM wms.physical_shipment_act a
            WHERE a.organization_id = :org AND (a.operation_date,a.id) < (:on,:act_id)
              AND EXISTS (
                SELECT 1 FROM wms.physical_shipment_line l
                JOIN targets t ON t.warehouse=l.warehouse AND t.sku=l.sku_code
                CROSS JOIN LATERAL jsonb_array_elements(a.snapshot::jsonb->'lines') j(line)
                CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(j.line->'origin_slices')='array'
                     THEN j.line->'origin_slices' ELSE '[]'::jsonb END) s(slice)
                JOIN wms.receipt_line r ON r.id = CAST(s.slice->>'receipt_line_id' AS int)
                JOIN wms.receipt rr ON rr.id=r.receipt_id
                LEFT JOIN wms.primary_receipt_binding b ON b.receipt_id=r.receipt_id
                WHERE l.act_id=a.id AND j.line->>'source'=l.source
                  AND r.sku_code=t.sku AND r.batch_ref=t.lot
                  AND (
                    (t.kind='procurement' AND b.organization_id=:org
                      AND b.source_receipt_id=t.receipt_id AND b.source_version=t.version
                      AND b.line_bindings::jsonb @> jsonb_build_array(jsonb_build_object(
                          'receipt_line_id',r.id,'position',t.line_number,'source_line',t.source_line)))
                    OR
                    (t.kind='customer_return' AND rr.organization_id=:org AND rr.source='customer_return'
                      AND r.id=t.receipt_line_id
                      AND CAST(s.slice->>'source_movement_id' AS int)=t.source_movement_id
                      AND EXISTS(
                        SELECT 1 FROM wms.shipment_return_stock_admission_line al
                        JOIN wms.shipment_return_stock_admission admission ON admission.id=al.admission_id
                        WHERE al.id=t.admission_line_id AND admission.id=t.admission_id
                          AND admission.organization_id=:org
                          AND admission.accounting_receipt_id=t.accounting_receipt_id
                          AND al.quality_line_id=t.quality_line_id
                          AND al.accounting_line_id IS NOT DISTINCT FROM t.accounting_line_id
                          AND al.source_movement_id=t.source_movement_id
                          AND al.receipt_line_id=t.receipt_line_id
                          AND al.sku_code=t.sku AND al.internal_lot_id=t.lot))
                  )
              )
            ORDER BY a.operation_date,a.id
            """)
            bind_targets = targets
        ids = (await session.scalars(predecessor_sql, {"targets": json.dumps(bind_targets),
                "org": organization_id, "act_id": receipt["act_id"],
                "on": date.fromisoformat(receipt["snapshot"]["operation_date"])})).all()
        results = []
        for identity in ids:
            act = await session.get(PhysicalShipmentAct, identity)
            prior = await act_result(session, act)
            results.append({"act_id": prior["act_id"], "source_key": prior["source_key"], "digest": prior["digest"]})
        return results

    async def invoice_shipment_preview(self, session, organization_id, source, *, warehouse_access_scope):
        from modules.wms.invoice_shipments import preview
        return await preview(
            session, organization_id, source, warehouse_access_scope=warehouse_access_scope,
        )

    async def create_invoice_shipment(
        self, session, organization_id, source, request, actor, *,
        warehouse_access_scope, installation_context=None,
    ):
        """Create inside the caller-owned transaction; errors require caller rollback.

        Fresh issuance requires Organization→Installation→Sales→User/Employee
        prelocks and a current server-minted warehouse scope. This facade never
        commits; a caller that catches any failure must rollback before reuse.
        """
        from modules.wms.invoice_shipments import (
            ShipmentInput,
            _require_current_shipment_context,
            _require_prelocked_installation,
            create,
            lookup,
        )
        from modules.wms.warehouse_access import validate_warehouse_access_scope

        validate_warehouse_access_scope(session, organization_id, warehouse_access_scope)
        data = ShipmentInput.model_validate(request)
        existing = await lookup(session, organization_id, source["document_id"], data.source_key)
        if existing is None:
            _require_prelocked_installation(session, organization_id, installation_context)
            _require_current_shipment_context(
                data, installation_context, getattr(warehouse_access_scope, "_user_id", None),
            )
        return await create(
            session, organization_id, source, data, actor,
            warehouse_access_scope=warehouse_access_scope,
            installation_context=installation_context if existing is None else None,
            core=self.core,
        )

    async def invoice_shipment_by_key(self, session, organization_id, document_id, key, *, warehouse_access_scope):
        from modules.wms.invoice_shipments import (
            _read_only_original_claim,
            act_result,
            lookup,
            reject,
        )
        from modules.wms.warehouse_access import validate_warehouse_access_scope

        validate_warehouse_access_scope(session, organization_id, warehouse_access_scope)
        act = await lookup(session, organization_id, document_id, key)
        if act is None:
            return None
        from modules.wms.invoice_shipments import snapshot_warehouse_names_for_access
        from modules.wms.origin_tracking import lock_warehouse_names
        from modules.wms.warehouse_access import lock_warehouse_access_scope_for_names

        warehouse_names = snapshot_warehouse_names_for_access(act.snapshot)
        await lock_warehouse_names(session, warehouse_names)
        await lock_warehouse_access_scope_for_names(
            session, warehouse_access_scope, warehouse_names, "read",
            require_all=True, include_inactive=True,
        )
        if act.document_id != document_id:
            reject("physical_request_conflict")
        await _read_only_original_claim(session, organization_id, act)
        return await act_result(session, act)

    async def invoice_shipments_register(
        self, session, organization_id, document_ids, *, original_reader=None, invoice_source=None,
    ):
        """Read verified internal shipment acts for a sales document register.

        This projection is intentionally labelled as internal WMS evidence. It
        does not assert that a TN/TTN exists or replace the statutory document
        source that will be connected separately.
        """
        from collections import defaultdict

        from sqlalchemy import select

        from modules.wms.invoice_reservations import InvoiceReservation, _reservation_identity
        from modules.wms.invoice_shipments import (
            PhysicalShipmentAct,
            act_result,
            proved_chain,
            reject,
        )
        from modules.wms.models import ReservationVersion

        ids = sorted({int(document_id) for document_id in document_ids if int(document_id) > 0})
        if invoice_source is not None:
            if ids != [invoice_source["document_id"]]:
                reject("reservation_identity_mismatch")
            if invoice_source["reserve_status"] == "unreserved":
                from modules.wms.invoice_fulfillment import _unreserved_snapshot

                await _unreserved_snapshot(session, organization_id, invoice_source)
                return {"status": "internal_acts_only", "tn_ttn_status": "not_certified", "items": [], "reserves": []}
        if not ids:
            return {"status": "internal_acts_only", "tn_ttn_status": "not_certified", "items": []}
        rows = (await session.scalars(select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.organization_id == organization_id,
            PhysicalShipmentAct.document_id.in_(ids),
        ).order_by(PhysicalShipmentAct.document_id, PhysicalShipmentAct.id)
            .execution_options(populate_existing=True))).all()
        readable_acts = set()
        if original_reader is not None and rows:
            core, user = original_reader
            readable_acts = await _readable_shipment_originals(session, core, user, organization_id, rows)
        items, verified_acts = [], []
        for row in rows:
            result = await act_result(session, row)
            verified_acts.append(result)
            snapshot = result["snapshot"]
            items.append({
                "act_id": result["act_id"],
                "document_id": row.document_id,
                "document_version": row.document_version,
                "content_sha256": row.content_sha256,
                "source_key": result["source_key"],
                "operation_date": snapshot["operation_date"],
                "actor": snapshot["actor"],
                "evidence": snapshot["evidence"],
                "line_count": len(snapshot["lines"]),
                **({"lines": [
                    {key: line[key] for key in ("line_no", "sku_code", "warehouse", "qty")}
                    for line in snapshot["lines"]
                ]} if invoice_source is not None else {}),
                "status": "verified_internal_act",
                "tn_ttn_status": "not_certified",
                "document_url": f"/api/wms/organizations/{organization_id}/physical-shipments/by-key/{result['source_key']}/document",
                **({"can_open_wms_original": row.id in readable_acts} if original_reader is not None else {}),
            })
        if invoice_source is not None:
            reservation = await session.get(InvoiceReservation, ids[0], populate_existing=True)
            if reservation is None or invoice_source.get("reservation_digest") not in (None, reservation.digest):
                reject("addressed_reservation_missing")
            allocations = _reservation_identity(reservation, organization_id, invoice_source)
            keys = [row["source"] for row in allocations]
            versions = await session.scalars(select(ReservationVersion).where(
                ReservationVersion.organization_id == organization_id, ReservationVersion.source.in_(keys),
            ).order_by(ReservationVersion.source, ReservationVersion.version).execution_options(populate_existing=True))
            chains = defaultdict(list)
            for version in versions:
                chains[version.source].append(version)
            latest = await proved_chain(session, reservation, allocations, chains, verified_acts=verified_acts)
            reserves = [{
                "line_no": allocation["line_no"], "warehouse": current.warehouse, "sku_code": current.sku_code,
                "initial": allocation["qty"], "reserved": format(current.qty, ".2f"),
            } for allocation, current in zip(allocations, latest, strict=True)]
        else:
            reserves = None
        return {"status": "internal_acts_only", "tn_ttn_status": "not_certified", "items": items,
                **({"reserves": reserves} if reserves is not None else {})}

    async def invoice_open_cargo(self, session, core, exact, deal_id):
        from modules.wms.waybill_workflow import open_cargo_for_sales

        return await open_cargo_for_sales(session, core, exact, deal_id)

    async def invoice_paper_waybills(self, session, organization_id, document_ids, *, registration_id=None):
        from modules.wms.paper_waybill_register import paper_waybills

        return await paper_waybills(session, organization_id, document_ids,
                                    registration_id=registration_id, include_route_changes=registration_id is not None)

    async def invoice_electronic_waybills(self, session, organization_id, document_ids, *, submission_id=None):
        from modules.wms.electronic_waybills import electronic_waybills

        return await electronic_waybills(session, organization_id, document_ids, submission_id=submission_id)
