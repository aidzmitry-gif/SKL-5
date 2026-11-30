"""Read-only paper registrations for invoice IDs already authorized by CRM."""

from sqlalchemy import literal_column, select
from sqlalchemy.orm import aliased

from modules.wms.invoice_shipments import (
    CargoConfirmation,
    PaperWaybillCancellation,
    PaperWaybillRegistration,
    PhysicalShipmentAct,
    _cargo_confirmation_result,
    _paper_waybill_cancellation_result,
    _paper_waybill_result,
    _paper_waybill_schema,
    reject,
)


async def paper_waybills(session, organization_id, invoice_ids, *, registration_id=None, include_route_changes=False):
    if not invoice_ids or not await _paper_waybill_schema(session):
        return []
    newest = aliased(CargoConfirmation)
    latest = (select(newest.id).where(newest.organization_id == CargoConfirmation.organization_id,
                                    newest.source_key == CargoConfirmation.source_key)
              .order_by(newest.revision.desc()).limit(1).scalar_subquery())
    query = (select(PaperWaybillRegistration, CargoConfirmation, PaperWaybillCancellation,
                    PhysicalShipmentAct, latest)
             .select_from(PaperWaybillRegistration)
             .join(CargoConfirmation, CargoConfirmation.id == PaperWaybillRegistration.cargo_confirmation_id)
             .outerjoin(PaperWaybillCancellation, PaperWaybillCancellation.registration_id == PaperWaybillRegistration.id)
             .outerjoin(PhysicalShipmentAct, literal_column("wms.physical_shipment_act.paper_waybill_id")
                        == PaperWaybillRegistration.id)
             .where(PaperWaybillRegistration.organization_id == organization_id,
                    CargoConfirmation.organization_id == organization_id,
                    CargoConfirmation.document_id.in_(invoice_ids))
             .order_by(CargoConfirmation.document_id, PaperWaybillRegistration.id.desc()))
    if registration_id is not None:
        query = query.where(PaperWaybillRegistration.id == registration_id)
    results = []
    for row, cargo, cancelled, act, latest_id in (await session.execute(query)).all():
        receipt = _paper_waybill_result(row)["snapshot"]
        confirmation = _cargo_confirmation_result(cargo)
        if (receipt["cargo_confirmation_digest"] != confirmation["digest"]
                or receipt["cargo"] != confirmation["cargo"] or receipt["packaging"] != confirmation["packaging"]):
            reject("paper_waybill_cargo_mismatch")
        if cancelled is not None:
            _paper_waybill_cancellation_result(cancelled)
            if act is not None or cancelled.organization_id != organization_id or cancelled.registration_digest != row.digest:
                reject("paper_waybill_cancellation_corrupt")
            status = "cancelled"
        elif act is not None:
            if (act.organization_id, act.document_id, act.source_key) != (
                organization_id, cargo.document_id, cargo.source_key,
            ):
                reject("paper_waybill_act_mismatch")
            status = "issued"
        else:
            status = "registered" if cargo.id == latest_id else "superseded"
        result = {
            "id": row.id, "document_id": cargo.document_id, "number": row.number, "series": row.series,
            "kind": row.kind, "date": receipt["registered_date"], "status": status,
            "cargo_revision": cargo.revision, "act_id": act.id if act is not None else None,
        }
        if registration_id is not None:
            result.update(
                document_version=confirmation["cargo"]["document_version"],
                packaging=confirmation["packaging"],
                lines=[{key: line[key] for key in ("line_no", "sku_code", "qty")}
                       for line in confirmation["cargo"]["lines"]],
            )
            transport = receipt.get("transport") if row.kind == "ttn" else None
            if transport:
                result["document_transport"] = {
                    field: transport[field] for field in ("vehicle", "driver", "destination") if transport.get(field)
                }
            if include_route_changes and row.kind == "ttn" and act is not None:
                from modules.wms.paper_waybill_route_events import current_transport_changes

                changes = await current_transport_changes(session, act.id, row.digest)
                if changes:
                    result["transport_update"] = changes
        results.append(result)
    return results
