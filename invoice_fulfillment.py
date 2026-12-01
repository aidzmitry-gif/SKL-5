"""Addressed WMS observations; never a complete no-shipment authorization.

Caller authorizes and holds org -> deal -> document locks until its commit.
Legacy coverage belongs to the encompassing Sales review, not this collector.
"""
from copy import deepcopy
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import or_, select

from modules.wms.invoice_reservations import (
    InvoiceReservation,
    InvoiceReservationRelease,
    _digest,
    _locked_reservation,
    _remaining,
    release_preview,
    reservation_snapshot_digest,
)
from modules.wms.invoice_shipments import PhysicalShipmentAct, act_result, physical_basis
from modules.wms.models import ReservationVersion, StockMovement, Task
from modules.wms.reservation_events import ReservationEventState, ReservationPick


async def expected_conversion_receipt_parts(session, organization_id, payload):
    """Resolve the purchase origin of each reserved lot against the frozen WMS snapshot."""
    from modules.wms.models import Receipt, ReceiptLine
    from modules.wms.origin_tracking import validate_slice_source
    from modules.wms.primary_receipts import PrimaryReceiptBinding

    reservation = await session.get(InvoiceReservation, payload["document_id"], populate_existing=True)
    if (reservation is None or reservation.organization_id != organization_id
            or reservation.digest != payload.get("reservation_digest")
            or reservation_snapshot_digest(reservation.snapshot) != reservation.digest
            or reservation.snapshot.get("version") != payload.get("document_version")
            or reservation.snapshot.get("content_sha256") != payload.get("content_sha256")
            or reservation.snapshot.get("allocations") != payload["items"]):
        raise ValueError("Expected conversion does not match the exact WMS reservation")

    result = []
    for allocation in payload["items"]:
        for origin in allocation.get("origin_slices", []):
            await validate_slice_source(session, organization_id=organization_id,
                warehouse_id=allocation["warehouse_id"], warehouse=allocation["warehouse"],
                sku_code=allocation["sku_code"], row=origin)
            line = await session.get(ReceiptLine, origin["receipt_line_id"])
            receipt = await session.get(Receipt, line.receipt_id)
            if receipt.source != "procurement":
                continue
            binding = await session.get(PrimaryReceiptBinding, receipt.id)
            links = [item for item in binding.line_bindings if item["receipt_line_id"] == line.id]
            if len(links) != 1:
                raise ValueError("Expected conversion requires one exact purchase receipt line")
            position = links[0]["position"]
            result.append((binding.source_receipt_id, binding.source_version, position,
                           allocation["sku_code"], Decimal(origin["qty"])))
    return result


def unreserved_snapshot(connection, organization_id, source):
    """Observe addressed local absence; never certify external completeness.

    Sales supplies an exact verified unreserved original. Caller retains
    org/deal/document locks. Any trace, even foreign or orphaned, requires review.
    """
    document_id = source.get("document_id")
    anchor = source.get("issuance_receipt")
    if (type(document_id) is not int or document_id <= 0
            or source.get("organization_id") != organization_id
            or source.get("reserve_mode") not in ("on_order", "service") or source.get("reserve_status") != "unreserved"
            or source.get("operation") not in ("cancellation", "shipment_progress")
            or source.get("fulfillment_allowed") is not False
            or source.get("allocations") != [] or "reservation_digest" not in source
            or source["reservation_digest"] is not None
            or not isinstance(anchor, dict) or anchor.get("document_id") != document_id):
        raise HTTPException(409, "Unreserved invoice source requires reconciliation")
    reference = f"sales:document:{document_id}"
    checks = (
        ("reservation", InvoiceReservation.document_id, InvoiceReservation.document_id == document_id),
        ("versions", ReservationVersion.id, ReservationVersion.source.startswith(f"invoice:{document_id}:")),
        ("event_state", ReservationEventState.document_id, ReservationEventState.document_id == document_id),
        ("pick_links", ReservationPick.task_id, ReservationPick.document_id == document_id),
        ("picks", Task.id, Task.doc_ref == reference),
        ("acts", PhysicalShipmentAct.id, PhysicalShipmentAct.document_id == document_id),
        ("releases", InvoiceReservationRelease.id, InvoiceReservationRelease.document_id == document_id),
        ("movements", StockMovement.id, or_(StockMovement.doc_ref == reference,
                                          StockMovement.doc_ref.startswith(f"invoice:{document_id}:"))),
    )
    if source["operation"] == "shipment_progress":
        from modules.wms.invoice_remainder import RemainderRelease

        checks += (("remainder_releases", RemainderRelease.id, RemainderRelease.document_id == document_id),)
    for name, key, predicate in checks:
        if connection.execute(select(key).where(predicate).limit(1)).scalar() is not None:
            raise HTTPException(409, {"code": "unreserved_invoice_has_wms_history", "scope": name})
    identity = {"organization_id": organization_id, "document_id": document_id,
                "document_version": source["version"], "content_sha256": source["content_sha256"],
                "reservation_digest": None, "issuance_receipt": anchor}
    result = {"schema_version": 1, "identity": identity, "observed_state": "no_shipment",
        "coverage_complete": False, "snapshot": {
            "reservation": None, "versions": [], "event_state": None, "picks": [],
            "acts": [], "movements": [], "physical_basis": None,
            "remaining": {"reservation_absent": True, "checked_scopes": [name for name, _, _ in checks]},
        }}
    return deepcopy({**result, "digest": _digest(result)})


async def _unreserved_snapshot(session, organization_id, source):
    return await session.run_sync(lambda sync: unreserved_snapshot(sync.connection(), organization_id, source))


async def invoice_fulfillment_snapshot(session, organization_id, source):
    """Return verified local observations or raise on unknown/corrupt history.

    Successful states are no_shipment/shipped, always with incomplete coverage.
    A caller must treat an exception as unresolved, never as an empty scope.
    This function neither commits nor creates evidence registry records.
    """
    if source.get("operation") == "cancellation" and source.get("reserve_status") == "unreserved":
        return await _unreserved_snapshot(session, organization_id, source)
    reservation, allocations = await _locked_reservation(session, organization_id, source)
    *_, tasks, quantities, remaining = await _remaining(session, reservation, allocations)
    basis = await physical_basis(session, organization_id, reservation, allocations)
    acts = (await session.scalars(select(PhysicalShipmentAct).where(
        PhysicalShipmentAct.document_id == reservation.document_id,
    ).order_by(PhysicalShipmentAct.id).execution_options(populate_existing=True))).all()
    verified_acts = [await act_result(session, act) for act in acts]
    if not acts:
        await release_preview(session, organization_id, source)
    versions = (await session.scalars(select(ReservationVersion).where(
        ReservationVersion.source.in_([row["source"] for row in allocations]),
    ).order_by(ReservationVersion.source, ReservationVersion.version)
        .execution_options(populate_existing=True))).all()
    movement_ids = [line["movement_id"] for act in verified_acts for line in act["snapshot"]["lines"]]
    movements = (await session.scalars(select(StockMovement).where(
        StockMovement.id.in_(movement_ids),
    ).order_by(StockMovement.id).execution_options(populate_existing=True))).all()
    result = {
        "schema_version": 1,
        "identity": {"organization_id": organization_id, "document_id": reservation.document_id,
            "document_version": source["version"], "content_sha256": source["content_sha256"],
            "reservation_digest": reservation.digest},
        "observed_state": "shipped" if acts else "no_shipment",
        "coverage_complete": False,
        "snapshot": {
            "reservation": {"digest": reservation.digest, "original_snapshot": reservation.snapshot},
            "versions": [{"id": r.id, "source": r.source, "version": r.version,
                "organization_id": r.organization_id, "sku_code": r.sku_code,
                "warehouse": r.warehouse, "qty": format(r.qty, ".2f")} for r in versions],
            "event_state": remaining["event_state"],
            "picks": [{"id": t.id, "document_id": reservation.document_id,
                "organization_id": t.organization_id, "kind": t.kind, "status": t.status,
                "sku_code": t.sku_code, "warehouse": t.warehouse, "qty": format(t.qty, ".2f"),
                "doc_ref": t.doc_ref, "from_location_id": t.from_location_id,
                "to_location_id": t.to_location_id, "done_at": t.done_at.isoformat() if t.done_at else None}
                for t in tasks],
            "acts": verified_acts,
            "movements": [{"id": m.id, "organization_id": m.organization_id,
                "sku_code": m.sku_code, "warehouse": m.warehouse, "kind": m.kind,
                "reason": m.reason, "qty": format(m.qty, ".2f"), "doc_ref": m.doc_ref,
                "location_id": m.location_id, "batch_ref": m.batch_ref,
                "created_at": m.created_at.isoformat() if m.created_at else None} for m in movements],
            "remaining": remaining,
            "physical_basis": basis,
        },
    }
    # Detach nested ORM JSON so consumers cannot mutate persisted source evidence.
    result = deepcopy(result)
    return {**result, "digest": _digest(result)}
