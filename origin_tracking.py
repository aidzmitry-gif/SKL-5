"""Receipt-bound stock origins for newly enabled, empty warehouses."""

from __future__ import annotations

from decimal import Decimal
from typing import Iterable

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.services.wms import OriginSliceIn
from modules.wms.models import Receipt, ReceiptLine, StockMovement, WarehouseDirectory


def canonical_slices(rows: Iterable[OriginSliceIn | dict], expected_qty: Decimal) -> list[dict]:
    normalized = [
        row.model_dump() if isinstance(row, OriginSliceIn) else OriginSliceIn.model_validate(row).model_dump()
        for row in rows
    ]
    ids = [row["source_movement_id"] for row in normalized]
    line_ids = [row["receipt_line_id"] for row in normalized]
    if (not normalized or ids != sorted(ids) or len(ids) != len(set(ids))
            or len(line_ids) != len(set(line_ids))):
        raise HTTPException(422, "Origin slices must be nonempty, sorted, and unique")
    total = sum((Decimal(row["qty"]) for row in normalized), Decimal("0"))
    if total != expected_qty:
        raise HTTPException(409, "Origin quantities must exactly match the allocated quantity")
    return normalized


async def lock_warehouse_names(session: AsyncSession, names: Iterable[str]) -> None:
    """Acquire the name-scoped lock before reading origin policy or stock history."""
    supplied = list(names)
    if (not supplied or any(not isinstance(name, str) or len(name) > 128 for name in supplied)):
        raise HTTPException(409, "Exact warehouse names are required for origin tracking")
    ordered = sorted(set(supplied))
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        return
    try:
        isolation = await session.scalar(text("SHOW transaction_isolation"))
        if isolation != "read committed":
            raise HTTPException(409, "Origin-tracked warehouse commands require READ COMMITTED")
        for name in ordered:
            await session.execute(text(
                "SELECT pg_advisory_xact_lock(hashtextextended('wms.origin-name.v1:' || :name, 0))"
            ), {"name": name})
    except DBAPIError as exc:
        if is_retryable_transaction_error(exc):
            await session.rollback()
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


async def lock_movement_names(
    session: AsyncSession, old_name: str | None, new_name: str | None,
) -> None:
    """Lock exact OLD/NEW movement names in deterministic order."""
    supplied = [name for name in (old_name, new_name) if name is not None]
    if any(not isinstance(name, str) or len(name) > 128 for name in supplied):
        raise HTTPException(409, "Warehouse name is invalid for stock movement")
    names = set(supplied)
    if not names:
        raise HTTPException(409, "Warehouse name is required for stock movement")
    await lock_warehouse_names(session, names)


async def current_origin_policy(
    session: AsyncSession,
    organization_id: int,
    names: Iterable[str],
    *,
    lock_rows: bool = True,
) -> dict[str, dict]:
    """Read current policy by exact org/name, without an activity filter."""
    supplied = list(names)
    if (type(organization_id) is not int or organization_id <= 0 or not supplied
            or any(not isinstance(name, str) or not name.strip() or len(name) > 128 for name in supplied)):
        raise HTTPException(409, "Exact organization and warehouse names are required")
    wanted = sorted(set(supplied))
    statement = select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == organization_id,
        WarehouseDirectory.name.in_(wanted),
    ).order_by(WarehouseDirectory.id).execution_options(populate_existing=True)
    if lock_rows:
        statement = statement.with_for_update()
    rows = (await session.scalars(statement)).all()
    policy: dict[str, dict] = {}
    for row in rows:
        if type(row.origin_tracking_required) is not bool or row.name in policy:
            raise HTTPException(409, "Warehouse origin policy requires reconciliation")
        policy[row.name] = {
            "warehouse_id": row.id,
            "name": row.name,
            "mode": "receipt_bound_v1" if row.origin_tracking_required else "legacy",
        }
    if set(policy) != set(wanted):
        raise HTTPException(409, "Warehouse origin policy is unavailable")
    return policy


def frozen_origin_policy(value: object, names: Iterable[str]) -> dict[str, dict]:
    supplied_names = list(names)
    if any(not isinstance(name, str) or not name.strip() or len(name) > 128 for name in supplied_names):
        raise HTTPException(409, "Stored origin policy requires reconciliation")
    wanted = set(supplied_names)
    if (not isinstance(value, dict) or type(value.get("version")) is not int
            or value["version"] != 1 or not isinstance(value.get("warehouses"), list)):
        raise HTTPException(409, "Stored origin policy requires reconciliation")
    rows = value["warehouses"]
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"warehouse_id", "name", "mode"}
                or type(row["warehouse_id"]) is not int or row["warehouse_id"] <= 0
                or row["warehouse_id"] > 2_147_483_647
                or not isinstance(row["name"], str) or not row["name"].strip()
                or len(row["name"]) > 128
                or not isinstance(row["mode"], str)
                or row["mode"] not in {"legacy", "receipt_bound_v1"}):
            raise HTTPException(409, "Stored origin policy requires reconciliation")
    sort_keys = [(row.get("warehouse_id"), row.get("name"), row.get("mode")) for row in rows]
    names_in_order = [row["name"] for row in rows]
    if (sort_keys != sorted(sort_keys) or set(names_in_order) != wanted
            or len(set(names_in_order)) != len(rows)):
        raise HTTPException(409, "Stored origin policy requires reconciliation")
    result = {}
    for row in rows:
        result[row["name"]] = row
    return result


def origin_policy_payload(policy: dict[str, dict]) -> dict:
    return {"version": 1, "warehouses": sorted(
        policy.values(), key=lambda row: (row["warehouse_id"], row["name"], row["mode"]),
    )}


async def prove_origin_scopes(
    session: AsyncSession, organization_id: int, allocations: Iterable[dict], policy: dict[str, dict],
) -> None:
    """Prove whole strict scopes before a NEW mutation; replay never calls this.

    Free capacity may be zero because this command owns the existing reservation.
    The proof rejects unknown history; it does not compare issued/released qty to free.
    """
    scopes = sorted({(row["warehouse"], row["sku_code"]) for row in allocations})
    for warehouse, sku_code in scopes:
        entry = policy.get(warehouse)
        if (not isinstance(entry, dict) or entry.get("name") != warehouse
                or type(entry.get("warehouse_id")) is not int or entry["warehouse_id"] <= 0
                or entry.get("mode") not in {"legacy", "receipt_bound_v1"}):
            raise HTTPException(409, "Stored origin scope policy requires reconciliation")
        if entry["mode"] == "receipt_bound_v1":
            await available_origin_quantities(
                session, organization_id=organization_id, warehouse_id=entry["warehouse_id"],
                warehouse=warehouse, sku_code=sku_code,
            )


async def verify_current_policy(
    session: AsyncSession,
    organization_id: int,
    saved: object,
    names: Iterable[str],
) -> dict[str, dict]:
    frozen = frozen_origin_policy(saved, names)
    current = await current_origin_policy(session, organization_id, names)
    if current != frozen:
        raise HTTPException(409, "Warehouse origin policy or identity changed")
    return frozen


async def require_legacy_origin_mode(
    session: AsyncSession,
    organization_id: int,
    warehouses: Iterable[str],
) -> None:
    """Reject legacy movement workflows only where a catalogued warehouse is strict."""
    names = list(warehouses)
    await lock_warehouse_names(session, names)
    rows = (await session.scalars(select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == organization_id,
        WarehouseDirectory.name.in_(sorted(set(names))),
    ).order_by(WarehouseDirectory.id).with_for_update()
        .execution_options(populate_existing=True))).all()
    for row in rows:
        if type(row.origin_tracking_required) is not bool:
            raise HTTPException(409, "Warehouse origin policy requires reconciliation")
        if row.origin_tracking_required:
            raise HTTPException(409, "Receipt-bound warehouses require origin-tracked procurement workflows")


async def validate_receipt_origin(
    session: AsyncSession,
    *,
    organization_id: int,
    warehouse_id: int,
    warehouse: str,
    sku_code: str,
    source_movement_id: int,
    receipt_line_id: int,
) -> Decimal:
    """Verify a positive accepted procurement QC line and its immutable movement."""
    movement = await session.scalar(select(StockMovement).where(
        StockMovement.id == source_movement_id,
    ).execution_options(populate_existing=True))
    line = await session.scalar(select(ReceiptLine).where(
        ReceiptLine.id == receipt_line_id,
    ).execution_options(populate_existing=True))
    if movement is None or line is None or movement.receipt_line_id != line.id:
        raise HTTPException(409, "Receipt origin movement and line do not match")
    receipt = await session.scalar(select(Receipt).where(
        Receipt.id == line.receipt_id,
    ).execution_options(populate_existing=True))
    if receipt is None:
        raise HTTPException(409, "Receipt origin has no source document")
    policy_row = await session.scalar(select(WarehouseDirectory).where(
        WarehouseDirectory.id == warehouse_id,
        WarehouseDirectory.organization_id == organization_id,
        WarehouseDirectory.name == warehouse,
        WarehouseDirectory.origin_tracking_required.is_(True),
    ).execution_options(populate_existing=True))
    if receipt.source == "procurement":
        from modules.wms.primary_receipts import PrimaryReceiptBinding

        binding = await session.scalar(select(PrimaryReceiptBinding).where(
            PrimaryReceiptBinding.receipt_id == receipt.id,
            PrimaryReceiptBinding.organization_id == organization_id,
        ).execution_options(populate_existing=True))
        bindings = binding.line_bindings if binding is not None and isinstance(binding.line_bindings, list) else []
        line_bound = any(
            isinstance(item, dict) and item.get("receipt_line_id") == line.id
            and item.get("sku_code") == line.sku_code
            for item in bindings
        )
        source_valid = (
            line_bound and receipt.status in {"accepted", "putaway_done"}
        )
    elif receipt.source == "customer_return":
        from modules.accounting.shipment_return_posting import ShipmentReturnAccountingLine
        from modules.wms.return_admission import (
            ShipmentReturnStockAdmission,
            ShipmentReturnStockAdmissionLine,
        )
        from modules.wms.return_quality import ShipmentReturnQualityDecisionLine

        admission_line = (await session.execute(
            select(ShipmentReturnStockAdmissionLine, ShipmentReturnStockAdmission,
                   ShipmentReturnQualityDecisionLine, ShipmentReturnAccountingLine)
            .join(ShipmentReturnStockAdmission,
                  ShipmentReturnStockAdmission.id == ShipmentReturnStockAdmissionLine.admission_id)
            .join(ShipmentReturnQualityDecisionLine,
                  ShipmentReturnQualityDecisionLine.id == ShipmentReturnStockAdmissionLine.quality_line_id)
            .join(ShipmentReturnAccountingLine,
                  (ShipmentReturnAccountingLine.receipt_id == ShipmentReturnStockAdmission.accounting_receipt_id)
                  & (ShipmentReturnAccountingLine.quality_line_id == ShipmentReturnQualityDecisionLine.id)
                  & ShipmentReturnAccountingLine.accounting_line_id.is_not_distinct_from(
                      ShipmentReturnStockAdmissionLine.accounting_line_id))
            .where(ShipmentReturnStockAdmission.receipt_id == receipt.id,
                   ShipmentReturnStockAdmissionLine.receipt_line_id == line.id,
                   ShipmentReturnStockAdmissionLine.source_movement_id == movement.id)
            .execution_options(populate_existing=True)
        )).one_or_none()
        if admission_line is None:
            source_valid = False
        else:
            admitted, header, quality_line, accounting_line = admission_line
            source_valid = (
                header.organization_id == organization_id and header.status == "admitted"
                and header.warehouse_id == warehouse_id and header.warehouse == warehouse
                and header.admitted_on is not None
                and receipt.entity_ref == f"customer-return-admission:{header.request_key}"
                and receipt.status == "accepted"
                and admitted.organization_id == organization_id
                and admitted.warehouse_id == warehouse_id and admitted.warehouse == warehouse
                and admitted.sku_code == sku_code and admitted.quantity == line.accepted_qty
                and admitted.internal_lot_id == line.batch_ref == movement.batch_ref
                and admitted.quality_line_id == quality_line.id
                and quality_line.ready_for_available_stock_quantity == quality_line.expected_quantity
                and quality_line.rework_quantity == 0 and quality_line.return_to_supplier_quantity == 0
                and quality_line.writeoff_quantity == 0
                and accounting_line.receipt_id == header.accounting_receipt_id
                and accounting_line.quality_line_id == quality_line.id
                and accounting_line.quantity == admitted.quantity
                and accounting_line.internal_lot_id == admitted.internal_lot_id
                and (admitted.accounting_line_id is not None or accounting_line.restored_cost_byn == 0)
            )
    else:
        source_valid = False
    if (
        policy_row is None or not source_valid
        or receipt.organization_id != organization_id
        or receipt.warehouse != warehouse or line.sku_code != sku_code
        or line.accepted_qty is None or line.accepted_qty <= 0
        or movement.organization_id != organization_id or movement.sku_code != sku_code
        or movement.warehouse != warehouse or movement.kind != "in" or movement.reason != "receipt"
        or movement.qty != line.accepted_qty or movement.receipt_line_id != line.id
    ):
        raise HTTPException(409, "Receipt origin is not an accepted procurement QC movement")
    return Decimal(movement.qty)


async def validate_slice_source(
    session: AsyncSession,
    *,
    organization_id: int,
    warehouse_id: int,
    warehouse: str,
    sku_code: str,
    row: dict,
) -> Decimal:
    accepted = await validate_receipt_origin(
        session,
        organization_id=organization_id,
        warehouse_id=warehouse_id,
        warehouse=warehouse,
        sku_code=sku_code,
        source_movement_id=row["source_movement_id"],
        receipt_line_id=row["receipt_line_id"],
    )
    quantity = Decimal(row["qty"])
    if quantity > accepted:
        raise HTTPException(409, "Origin slice exceeds accepted receipt quantity")
    return accepted


async def available_origin_quantities(
    session: AsyncSession,
    *,
    organization_id: int,
    warehouse_id: int,
    warehouse: str,
    sku_code: str,
) -> dict[int, Decimal]:
    """Return accepted origins minus proved live reservations and physical issues."""
    from collections import defaultdict

    from modules.wms.invoice_remainder import RemainderRelease
    from modules.wms.invoice_remainder import result as remainder_result
    from modules.wms.invoice_reservations import (
        InvoiceReservation,
        InvoiceReservationRelease,
        _qty,
        _release_result,
        _reservation_identity,
    )
    from modules.wms.invoice_shipments import (
        PhysicalShipmentAct,
        act_result,
        proved_chain,
    )
    from modules.wms.models import ReservationVersion

    await lock_warehouse_names(session, [warehouse])
    directory = await session.scalar(select(WarehouseDirectory).where(
        WarehouseDirectory.id == warehouse_id,
        WarehouseDirectory.organization_id == organization_id,
        WarehouseDirectory.name == warehouse,
        WarehouseDirectory.origin_tracking_required.is_(True),
    ).execution_options(populate_existing=True))
    if directory is None:
        raise HTTPException(409, "Strict origin warehouse identity is unavailable")

    movement_rows = (await session.scalars(select(StockMovement).where(
        StockMovement.warehouse == warehouse,
        StockMovement.sku_code == sku_code,
        (StockMovement.organization_id == organization_id) | StockMovement.organization_id.is_(None),
    ).order_by(StockMovement.id).execution_options(populate_existing=True))).all()
    if any(row.organization_id is None for row in movement_rows):
        raise HTTPException(409, "Unowned movement makes receipt-origin capacity unknown")

    accepted: dict[int, Decimal] = {}
    for movement in movement_rows:
        if movement.kind == "in" and movement.reason == "receipt" and movement.receipt_line_id is not None:
            accepted[movement.id] = await validate_receipt_origin(
                session, organization_id=organization_id, warehouse_id=warehouse_id,
                warehouse=warehouse, sku_code=sku_code,
                source_movement_id=movement.id, receipt_line_id=movement.receipt_line_id,
            )
        elif movement.kind == "out" and movement.reason == "shipment":
            continue
        else:
            raise HTTPException(409, "Unattributed movement makes receipt-origin capacity unknown")

    scoped_versions = (await session.scalars(select(ReservationVersion).where(
        ReservationVersion.organization_id == organization_id,
        ReservationVersion.warehouse == warehouse,
        ReservationVersion.sku_code == sku_code,
    ).order_by(ReservationVersion.source, ReservationVersion.version)
        .execution_options(populate_existing=True))).all()
    versions_by_source: dict[str, list[ReservationVersion]] = defaultdict(list)
    for version in scoped_versions:
        versions_by_source[version.source].append(version)
    scope_sources = set(versions_by_source)
    reserved: dict[int, Decimal] = defaultdict(lambda: Decimal("0"))
    issued: dict[int, Decimal] = defaultdict(lambda: Decimal("0"))
    covered_sources: set[str] = set()
    proved_shipment_movement_ids: set[int] = set()

    reservations = (await session.scalars(select(InvoiceReservation).where(
        InvoiceReservation.organization_id == organization_id,
    ).order_by(InvoiceReservation.document_id).execution_options(populate_existing=True))).all()
    for reservation in reservations:
        snapshot = reservation.snapshot
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("allocations"), list):
            if any(row.organization_id == organization_id and row.warehouse == warehouse
                   and row.sku_code == sku_code for row in scoped_versions):
                raise HTTPException(409, "Reservation history makes receipt-origin capacity unknown")
            continue
        allocation_rows = snapshot["allocations"]
        if any(not isinstance(row, dict) for row in allocation_rows):
            raise HTTPException(409, "Reservation allocation identity is corrupt")
        relevant = [row for row in allocation_rows
                    if row.get("warehouse") == warehouse and row.get("sku_code") == sku_code]
        if not relevant:
            continue
        policy_value = snapshot.get("origin_policy")
        if policy_value is None:
            raise HTTPException(409, "Legacy reservation history makes receipt-origin capacity unknown")
        if any(not isinstance(row.get("warehouse"), str) or not row["warehouse"].strip()
               or len(row["warehouse"]) > 128 for row in allocation_rows):
            raise HTTPException(409, "Reservation warehouse identity is corrupt")
        names = {row["warehouse"] for row in allocation_rows}
        policy = frozen_origin_policy(policy_value, names)
        entry = policy.get(warehouse)
        if (entry is None or entry["warehouse_id"] != warehouse_id
                or entry["mode"] != "receipt_bound_v1"):
            raise HTTPException(409, "Relevant reservation has a mismatched origin warehouse policy")

        source_lines: dict[int, dict] = {}
        for row in allocation_rows:
            line_no = row.get("line_no")
            if type(line_no) is not int or line_no <= 0:
                raise HTTPException(409, "Reservation allocation identity is corrupt")
            if not isinstance(row.get("sku_code"), str) or not row["sku_code"].strip():
                raise HTTPException(409, "Reservation SKU identity is corrupt")
            line = source_lines.setdefault(line_no, {
                "line_no": line_no, "sku_code": row.get("sku_code"), "qty": Decimal("0"),
            })
            if line["sku_code"] != row.get("sku_code"):
                raise HTTPException(409, "Reservation invoice-line identity is corrupt")
            line["qty"] += _qty(row.get("qty"))
        identity_source = {
            "organization_id": reservation.organization_id,
            "document_id": reservation.document_id,
            "version": snapshot.get("version"),
            "content_sha256": snapshot.get("content_sha256"),
            "lines": [{**line, "qty": format(line["qty"], ".2f")} for line in source_lines.values()],
        }
        allocations = _reservation_identity(reservation, organization_id, identity_source)
        relevant_sources = {row["source"] for row in allocations
                            if row["warehouse"] == warehouse and row["sku_code"] == sku_code}
        if not relevant_sources:
            raise HTTPException(409, "Relevant reservation has no validated origin allocation")
        if not relevant_sources <= scope_sources:
            raise HTTPException(409, "Reservation origin allocation has an incomplete version chain")
        if covered_sources.intersection(row["source"] for row in allocations if row["source"] in scope_sources):
            raise HTTPException(409, "Reservation version chain is linked to multiple headers")
        covered_sources.update(row["source"] for row in allocations if row["source"] in scope_sources)

        all_sources = {row["source"] for row in allocations}
        chain_rows = (await session.scalars(select(ReservationVersion).where(
            ReservationVersion.organization_id == organization_id,
            ReservationVersion.source.in_(all_sources),
        ).order_by(ReservationVersion.source, ReservationVersion.version)
            .execution_options(populate_existing=True))).all()
        chains: dict[str, list[ReservationVersion]] = defaultdict(list)
        for row in chain_rows:
            chains[row.source].append(row)
        latest_rows = await proved_chain(session, reservation, allocations, chains)
        latest_by_source = {row.source: row for row in latest_rows}

        initial_by_source: dict[str, dict[int, Decimal]] = {}
        receipt_line_by_source: dict[str, dict[int, int]] = {}
        for allocation in allocations:
            if allocation["warehouse"] != warehouse or allocation["sku_code"] != sku_code:
                continue
            stored = next(row for row in snapshot["allocations"] if row.get("source") == allocation["source"])
            if (stored.get("warehouse_id") != warehouse_id
                    or not isinstance(stored.get("origin_slices"), list)):
                raise HTTPException(409, "Strict reservation origin allocation is corrupt")
            slices = canonical_slices(stored["origin_slices"], Decimal(allocation["qty"]))
            values: dict[int, Decimal] = defaultdict(lambda: Decimal("0"))
            receipt_lines: dict[int, int] = {}
            for item in slices:
                source_id = item["source_movement_id"]
                receipt_qty = await validate_slice_source(
                    session, organization_id=organization_id, warehouse_id=warehouse_id,
                    warehouse=warehouse, sku_code=sku_code, row=item,
                )
                accepted[source_id] = receipt_qty
                values[source_id] += Decimal(item["qty"])
                receipt_lines[source_id] = item["receipt_line_id"]
            initial_by_source[allocation["source"]] = dict(values)
            receipt_line_by_source[allocation["source"]] = receipt_lines

        consumed_by_source: dict[str, dict[int, Decimal]] = {
            source: defaultdict(lambda: Decimal("0")) for source in initial_by_source
        }
        acts = (await session.scalars(select(PhysicalShipmentAct).where(
            PhysicalShipmentAct.document_id == reservation.document_id,
        ).order_by(PhysicalShipmentAct.id).execution_options(populate_existing=True))).all()
        for act in acts:
            act_value = await act_result(session, act)
            act_snapshot = act_value["snapshot"]
            if act_snapshot.get("origin_policy") != policy_value:
                raise HTTPException(409, "Physical shipment changed the frozen origin policy")
            for line in act_snapshot.get("lines", []):
                source = line.get("source")
                if source not in initial_by_source:
                    continue
                slices = canonical_slices(line.get("origin_slices", []), Decimal(line["qty"]))
                for item in slices:
                    source_id = item["source_movement_id"]
                    if receipt_line_by_source[source].get(source_id) != item["receipt_line_id"]:
                        raise HTTPException(409, "Shipment origin is not part of its reserved allocation")
                    consumed_by_source[source][source_id] += Decimal(item["qty"])
                    issued[source_id] += Decimal(item["qty"])
                    proved_shipment_movement_ids.add(line["movement_id"])

        released_by_source: dict[str, dict[int, Decimal]] = {
            source: defaultdict(lambda: Decimal("0")) for source in initial_by_source
        }
        full_release = await session.scalar(select(InvoiceReservationRelease).where(
            InvoiceReservationRelease.document_id == reservation.document_id,
        ).execution_options(populate_existing=True))
        if full_release is not None:
            base_allocations = [{key: row[key] for key in ("line_no", "sku_code", "warehouse", "qty", "source")}
                                for row in allocations]
            await _release_result(session, full_release, base_allocations)
            if full_release.snapshot.get("origin_policy") != policy_value:
                raise HTTPException(409, "Cancellation changed the frozen origin policy")
            for line in full_release.snapshot.get("lines", []):
                source = line.get("source")
                if source not in initial_by_source:
                    continue
                slices = canonical_slices(line.get("origin_slices", []), Decimal(line["released_qty"]))
                for item in slices:
                    if receipt_line_by_source[line["source"]].get(item["source_movement_id"]) != item["receipt_line_id"]:
                        raise HTTPException(409, "Cancellation origin is not part of its reserved allocation")
                    released_by_source[source][item["source_movement_id"]] += Decimal(item["qty"])

        remainder = await session.scalar(select(RemainderRelease).where(
            RemainderRelease.document_id == reservation.document_id,
        ).execution_options(populate_existing=True))
        if remainder is not None:
            remainder_value = await remainder_result(session, remainder)
            remainder_snapshot = remainder_value["snapshot"]
            if remainder_snapshot.get("origin_policy") != policy_value:
                raise HTTPException(409, "Remainder release changed the frozen origin policy")
            for line in remainder_snapshot.get("lines", []):
                source = line.get("source")
                if source not in initial_by_source:
                    continue
                slices = canonical_slices(line.get("origin_slices", []), Decimal(line["qty"]))
                for item in slices:
                    if receipt_line_by_source[line["source"]].get(item["source_movement_id"]) != item["receipt_line_id"]:
                        raise HTTPException(409, "Remainder origin is not part of its reserved allocation")
                    released_by_source[source][item["source_movement_id"]] += Decimal(item["qty"])

        for source, initial in initial_by_source.items():
            remaining: dict[int, Decimal] = {}
            for source_id, quantity in initial.items():
                qty = quantity - consumed_by_source[source].get(source_id, Decimal("0")) \
                    - released_by_source[source].get(source_id, Decimal("0"))
                if qty < 0:
                    raise HTTPException(409, "Origin history over-consumes an accepted receipt")
                if qty:
                    remaining[source_id] = qty
                    reserved[source_id] += qty
            latest = latest_by_source.get(source)
            if latest is None or sum(remaining.values(), Decimal("0")) != Decimal(latest.qty):
                raise HTTPException(409, "Remaining origin slices differ from the latest reservation version")

    if covered_sources != scope_sources:
        raise HTTPException(409, "Orphan reservation history makes receipt-origin capacity unknown")

    for movement in movement_rows:
        if movement.id in accepted or movement.id in proved_shipment_movement_ids:
            continue
        raise HTTPException(409, "Unattributed movement makes receipt-origin capacity unknown")

    result = {}
    all_sources = set(accepted) | set(reserved) | set(issued)
    for source_id in all_sources:
        if source_id not in accepted:
            raise HTTPException(409, "Reservation references an unknown receipt origin")
        free = accepted[source_id] - reserved[source_id] - issued[source_id]
        if free < 0:
            raise HTTPException(409, "Receipt-origin capacity is overcommitted")
        result[source_id] = free
    return result
