"""Release only unshipped reservation quantities; never cancel the invoice.

Caller holds organization -> installation -> deal -> document locks until commit
for new work. Physical acts,
original invoice and money stay unchanged. This is a local warehouse operation.
"""
from copy import deepcopy
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, field_validator
from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    Numeric,
    String,
    UniqueConstraint,
    event,
    select,
)
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base
from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.runtime.deps import get_core, get_session
from core.services.auth import require_permission
from modules.wms.invoice_reservations import (
    InvoiceReservation,
    _digest,
    _locked_reservation,
    _remaining,
    _reservation_identity,
)
from modules.wms.invoice_shipments import (
    PhysicalShipmentAct,
    ShipmentIdentity,
    _lock_shipment_installation,
    _read_only_source_claim,
    act_result,
    immutable,
    reject,
    source_facts,
)
from modules.wms.models import ReservationVersion
from modules.wms.origin_tracking import (
    canonical_slices,
    current_origin_policy,
    frozen_origin_policy,
    lock_warehouse_names,
    origin_policy_payload,
    prove_origin_scopes,
)
from modules.wms.warehouse_access import (
    lock_warehouse_access_scope_for_names,
    resolve_warehouse_access_scope,
    validate_warehouse_access_scope,
)


class RemainderRelease(Base):
    __tablename__ = "invoice_remainder_release"
    __table_args__ = (UniqueConstraint("organization_id", "source_key"),
                     UniqueConstraint("document_id"), {"schema": "wms"})
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column()
    document_id: Mapped[int] = mapped_column(ForeignKey("wms.invoice_reservation.document_id"))
    source_key: Mapped[str] = mapped_column(String(36))
    request_hash: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(200))
    snapshot: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))


class RemainderReleaseLine(Base):
    __tablename__ = "invoice_remainder_release_line"
    __table_args__ = (UniqueConstraint("release_id", "source"), UniqueConstraint("before_id"),
                     UniqueConstraint("after_id"), CheckConstraint("qty > 0 AND line_no > 0", name="remainder_positive"), {"schema": "wms"})
    id: Mapped[int] = mapped_column(primary_key=True)
    release_id: Mapped[int] = mapped_column(ForeignKey("wms.invoice_remainder_release.id"))
    source: Mapped[str] = mapped_column(String(128))
    line_no: Mapped[int] = mapped_column()
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    before_id: Mapped[int] = mapped_column(ForeignKey("wms.reservation_version.id"))
    after_id: Mapped[int] = mapped_column(ForeignKey("wms.reservation_version.id"))


for model in (RemainderRelease, RemainderReleaseLine):
    event.listen(model, "before_update", immutable)
    event.listen(model, "before_delete", immutable)


class ReleaseInput(ShipmentIdentity):
    source_key: UUID
    expected_basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence: str = Field(min_length=1, max_length=1000)

    @field_validator("evidence")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Release reason is required")
        return value


async def lookup(session, org, document, key):
    row = await session.scalar(select(RemainderRelease).where(
        RemainderRelease.organization_id == org, RemainderRelease.source_key == str(key)
    ).execution_options(populate_existing=True))
    if row and row.document_id != document:
        reject("remainder_request_conflict")
    return row


async def result(session, receipt):
    snap = receipt.snapshot
    if not isinstance(snap, dict) or _digest(snap) != receipt.digest:
        reject("remainder_evidence_corrupt")
    for key in ("organization_id", "document_id", "source_key", "request_hash", "actor"):
        if snap.get(key) != getattr(receipt, key):
            reject("remainder_identity_corrupt")
    original = await session.get(InvoiceReservation, receipt.document_id, populate_existing=True)
    if (not original or not isinstance(original.snapshot, dict)
            or original.organization_id != receipt.organization_id or original.digest != snap.get("reservation_digest")):
        reject("remainder_original_changed")
    native_parent = "origin_policy" in original.snapshot
    if native_parent:
        try:
            names = {row["warehouse"] for row in original.snapshot["allocations"]}
            policy = frozen_origin_policy(original.snapshot["origin_policy"], names)
            command = snap["command"]
            command_data = command.get("data") if isinstance(command, dict) else None
            if (snap.get("origin_policy") != original.snapshot["origin_policy"]
                    or not isinstance(command, dict)
                    or snap.get("command_digest") != _digest(command)
                    or receipt.request_hash != snap.get("command_digest")
                    or command.get("organization_id") != receipt.organization_id
                    or command.get("document_id") != receipt.document_id
                    or command.get("document_version") != original.snapshot.get("version")
                    or command.get("content_sha256") != original.snapshot.get("content_sha256")
                    or command.get("origin_policy") != snap.get("origin_policy")
                    or not isinstance(command_data, dict)
                    or command_data.get("source_key") != receipt.source_key
                    or command_data.get("expected_version") != command.get("document_version")
                    or command_data.get("expected_content_sha256") != command.get("content_sha256")
                    or command_data.get("expected_basis_digest") != _digest({
                        "before": snap.get("before"), "acts": snap.get("acts"),
                    })):
                reject("remainder_origin_command_corrupt")
        except (KeyError, TypeError, ValueError, AttributeError):
            reject("remainder_origin_snapshot_corrupt")
    elif "origin_policy" in snap or "command_digest" in snap:
        reject("legacy_remainder_shape_changed")
    acts = (await session.scalars(select(PhysicalShipmentAct).where(
        PhysicalShipmentAct.document_id == receipt.document_id).order_by(PhysicalShipmentAct.id)
        .execution_options(populate_existing=True))).all()
    anchors = [{"id": a.id, "digest": (await act_result(session, a))["digest"]} for a in acts]
    if not anchors or anchors != snap.get("acts"):
        reject("remainder_acts_changed")
    lines = (await session.scalars(select(RemainderReleaseLine).where(
        RemainderReleaseLine.release_id == receipt.id).order_by(RemainderReleaseLine.source)
        .execution_options(populate_existing=True))).all()
    allocations = {a["source"]: a for a in original.snapshot["allocations"]}
    snapshot_lines = snap.get("lines")
    if not isinstance(snapshot_lines, list) or any(not isinstance(row, dict) for row in snapshot_lines):
        reject("remainder_evidence_corrupt")
    snapshot_by_source = {row.get("source"): row for row in snapshot_lines}
    if len(snapshot_by_source) != len(snapshot_lines):
        reject("remainder_evidence_corrupt")
    policy_remaining = {
        row["source"]: row["slices"]
        for row in snap.get("before", {}).get("origin_remaining", [])
    }
    verified = []
    for line in lines:
        before = await session.get(ReservationVersion, line.before_id, populate_existing=True)
        after = await session.get(ReservationVersion, line.after_id, populate_existing=True)
        allocation = allocations.get(line.source)
        if not before or not after or not allocation or allocation["line_no"] != line.line_no:
            reject("remainder_link_corrupt")
        if any(r.organization_id != receipt.organization_id or r.source != line.source
               or r.sku_code != allocation["sku_code"] or r.warehouse != allocation["warehouse"] for r in (before, after)):
            reject("remainder_link_corrupt")
        if before.qty <= 0 or line.qty != before.qty or after.qty != 0 or after.version != before.version + 1:
            reject("remainder_quantity_corrupt")
        verified_line = {"source": line.source, "line_no": line.line_no, "qty": format(line.qty, ".2f"),
                         "before_id": before.id, "after_id": after.id}
        if native_parent and policy[allocation["warehouse"]]["mode"] == "receipt_bound_v1":
            try:
                snapshot_line = snapshot_by_source[line.source]
                origin_slices = canonical_slices(
                    snapshot_line.get("origin_slices", []),
                    Decimal(line.qty),
                )
            except (KeyError, TypeError, ValueError):
                reject("remainder_origin_snapshot_corrupt")
            expected_slices = policy_remaining.get(line.source)
            if (not isinstance(expected_slices, list)
                    or origin_slices != expected_slices
                    or snapshot_line.get("warehouse_id") != policy[allocation["warehouse"]]["warehouse_id"]):
                reject("remainder_origin_allocation_corrupt")
            verified_line.update(
                warehouse_id=policy[allocation["warehouse"]]["warehouse_id"],
                origin_slices=origin_slices,
            )
        elif native_parent:
            snapshot_line = snapshot_by_source.get(line.source, {})
            if "origin_slices" in snapshot_line or "warehouse_id" in snapshot_line:
                reject("legacy_remainder_subshape_changed")
        verified.append(verified_line)
    expected = {v["source"] for v in snap["before"]["versions"] if Decimal(v["qty"]) > 0}
    if not verified or verified != snap.get("lines") or {v["source"] for v in verified} != expected:
        reject("remainder_package_incomplete")
    return deepcopy({"release_id": receipt.id, "digest": receipt.digest, "snapshot": snap})


async def _lock_remainder_read_scope(session, org, source, warehouse_access_scope, *, include_inactive=False):
    validate_warehouse_access_scope(session, org, warehouse_access_scope)
    hint = await session.get(InvoiceReservation, source["document_id"], populate_existing=True)
    if hint is None or hint.organization_id != org:
        reject("addressed_reservation_missing")
    allocations_hint = _reservation_identity(hint, org, source)
    names = tuple(sorted({row["warehouse"] for row in allocations_hint}))
    await lock_warehouse_names(session, names)
    await lock_warehouse_access_scope_for_names(
        session, warehouse_access_scope, names, "read", include_inactive=include_inactive,
    )
    return hint, names


async def basis(session, org, source, *, warehouse_access_scope, require_reserve=False):
    hint, names = await _lock_remainder_read_scope(session, org, source, warehouse_access_scope)
    current_policy = await current_origin_policy(session, org, names)
    if "origin_policy" in hint.snapshot:
        saved_policy = frozen_origin_policy(hint.snapshot["origin_policy"], names)
        if current_policy != saved_policy:
            reject("reservation_origin_policy_changed")
    elif any(row["mode"] == "receipt_bound_v1" for row in current_policy.values()):
        reject("legacy_reservation_origin_policy_changed")
    reservation, allocations = await _locked_reservation(session, org, source)
    latest, state, tasks, _, before = await _remaining(session, reservation, allocations)
    remaining_names = tuple(sorted({row.warehouse for row in latest if row.qty > 0}))
    if require_reserve and remaining_names:
        await lock_warehouse_access_scope_for_names(session, warehouse_access_scope, remaining_names, "reserve")
    acts = (await session.scalars(select(PhysicalShipmentAct).where(
        PhysicalShipmentAct.document_id == source["document_id"]).order_by(PhysicalShipmentAct.id)
        .execution_options(populate_existing=True))).all()
    anchors = [{"id": a.id, "digest": (await act_result(session, a))["digest"]} for a in acts]
    if not anchors:
        reject("remainder_requires_physical_act")
    if not remaining_names:
        reject("remainder_already_exhausted")
    return reservation, allocations, latest, tasks, {"before": before, "acts": anchors}


async def preview(session, org, source, *, warehouse_access_scope):
    reservation, allocations, latest, _, evidence = await basis(
        session, org, source, warehouse_access_scope=warehouse_access_scope,
    )
    addresses = {row["source"]: row for row in allocations}
    return {"reservation_digest": reservation.digest, "basis_digest": _digest(evidence),
            "remaining": [{"source": r.source, "qty": format(r.qty, ".2f"),
                           "line_no": addresses[r.source]["line_no"],
                           "sku_code": addresses[r.source]["sku_code"],
                           "warehouse": addresses[r.source]["warehouse"]} for r in latest],
            "acts": evidence["acts"]}


def _remainder_command(org, source, data, policy):
    return {
        "organization_id": org, "document_id": source["document_id"],
        "document_version": source["version"], "content_sha256": source["content_sha256"],
        "origin_policy": origin_policy_payload(policy), "data": data.model_dump(mode="json"),
    }


async def release(session, org, source, data, actor, *, warehouse_access_scope):
    data = ReleaseInput.model_validate(data)
    saved = await lookup(session, org, source["document_id"], data.source_key)
    if saved:
        hint, names = await _lock_remainder_read_scope(
            session, org, source, warehouse_access_scope, include_inactive=True,
        )
        if "origin_policy" in hint.snapshot:
            policy = frozen_origin_policy(hint.snapshot["origin_policy"], names)
            request_hash = _digest(_remainder_command(org, source, data, policy))
        else:
            request_hash = _digest({"organization_id": org, "document_id": source["document_id"],
                                    "data": data.model_dump(mode="json")})
        if saved.request_hash != request_hash:
            reject("remainder_request_conflict")
        return await result(session, saved)
    if not source.get("fulfillment_allowed") or not actor or len(actor) > 200:
        reject("remainder_not_authorized")
    if source["version"] != data.expected_version or source["content_sha256"] != data.expected_content_sha256:
        reject("remainder_source_changed")
    reservation, allocations, latest, tasks, evidence = await basis(
        session, org, source, warehouse_access_scope=warehouse_access_scope, require_reserve=True,
    )
    native_parent = "origin_policy" in reservation.snapshot
    if native_parent:
        policy = frozen_origin_policy(
            reservation.snapshot["origin_policy"], {row["warehouse"] for row in allocations},
        )
        await prove_origin_scopes(session, org, allocations, policy)
        command = _remainder_command(org, source, data, policy)
        request_hash = _digest(command)
    else:
        request_hash = _digest({"organization_id": org, "document_id": source["document_id"],
                                "data": data.model_dump(mode="json")})
    if _digest(evidence) != data.expected_basis_digest:
        reject("remainder_basis_changed")
    positive = {r.source: r for r in latest if r.qty > 0}
    origin_remaining = {
        row["source"]: row["slices"] for row in evidence["before"].get("origin_remaining", [])
    }
    lines, aggregate_lines = [], []
    for allocation in allocations:
        before = positive.get(allocation["source"])
        if before is None:
            continue
        after = ReservationVersion(organization_id=org, source=before.source, version=before.version + 1,
            sku_code=before.sku_code, warehouse=before.warehouse, qty=0, evidence=data.evidence, actor=actor)
        session.add(after)
        await session.flush()
        line = {"source": before.source, "line_no": allocation["line_no"], "qty": format(before.qty, ".2f"),
                "before_id": before.id, "after_id": after.id}
        aggregate_lines.append(dict(line))
        if native_parent and policy[allocation["warehouse"]]["mode"] == "receipt_bound_v1":
            slices = origin_remaining.get(allocation["source"])
            if not isinstance(slices, list) or sum((Decimal(row["qty"]) for row in slices), Decimal("0")) != before.qty:
                reject("remainder_origin_allocation_corrupt")
            line.update(warehouse_id=policy[allocation["warehouse"]]["warehouse_id"], origin_slices=slices)
        lines.append(line)
    for task in tasks:
        if any(r.sku_code == task.sku_code and r.warehouse == task.warehouse for r in positive.values()):
            task.status = "canceled"
            task.done_at = None
    snapshot = {"organization_id": org, "document_id": source["document_id"], "source_key": str(data.source_key),
                "request_hash": request_hash, "actor": actor, "reservation_digest": reservation.digest,
                "evidence": data.evidence, **evidence, "lines": sorted(lines, key=lambda r: r["source"])}
    if native_parent:
        snapshot["origin_policy"] = origin_policy_payload(policy)
        snapshot["command"] = command
        snapshot["command_digest"] = request_hash
    receipt = RemainderRelease(organization_id=org, document_id=source["document_id"], source_key=str(data.source_key),
        request_hash=request_hash, actor=actor, snapshot=snapshot, digest=_digest(snapshot))
    session.add(receipt)
    await session.flush()
    session.add_all([RemainderReleaseLine(release_id=receipt.id, **line) for line in aggregate_lines])
    await session.flush()
    return await result(session, receipt)


router = APIRouter()


@router.post("/organizations/{org}/invoices/{document}/remainder-release/preview")
async def preview_route(org: int, document: int, data: ShipmentIdentity, session=Depends(get_session),
                        core=Depends(get_core), user=Depends(require_permission("wms.count"))):
    await core.services.accounting.source_member(session, org, user)
    await _lock_shipment_installation(session, org)
    source = await source_facts(session, core, org, document, data, "fulfill")
    scope = await resolve_warehouse_access_scope(session, user, org, core=core, required_permission="wms.count")
    return await preview(session, org, source, warehouse_access_scope=scope)


@router.post("/organizations/{org}/invoices/{document}/remainder-release", status_code=201)
async def release_route(org: int, document: int, data: ReleaseInput, session=Depends(get_session),
                        core=Depends(get_core), user=Depends(require_permission("wms.count"))):
    try:
        actor = await core.services.accounting.source_member(session, org, user)
        existing = await lookup(session, org, document, data.source_key)
        if existing:
            source = await _read_only_source_claim(session, org, document, data)
        else:
            await _lock_shipment_installation(session, org)
            source = await source_facts(session, core, org, document, data, "fulfill")
        scope = await resolve_warehouse_access_scope(session, user, org, core=core, required_permission="wms.count")
        response = await release(session, org, source, data, actor, warehouse_access_scope=scope)
        if not existing:
            core.event_bus.emit(session, "wms.invoice.remainder_released", {"organization_id": org, "document_id": document,
                "release_id": response["release_id"], "digest": response["digest"]})
        await session.commit()
        return response
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
