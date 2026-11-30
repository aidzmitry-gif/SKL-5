"""Accountant's record of signed changes after a paper TTN-1 was issued."""

from datetime import date, datetime
from html import escape
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    ForeignKey,
    String,
    UniqueConstraint,
    select,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base
from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.runtime.deps import get_core, get_session
from core.services.auth import get_current_user
from modules.wms.invoice_reservations import _digest
from modules.wms.invoice_shipments import (
    PaperWaybillRegistration,
    PhysicalShipmentAct,
    _document_shipment_book_role,
    _document_shipment_member,
    _paper_waybill_result,
    reject,
)
from modules.wms.paper_waybill_carrier import CarrierReport, EvidenceLine, carrier_sections_html
from modules.wms.paper_waybill_register import paper_waybills
from modules.wms.waybill_print_preview import PREVIEW_CSP


class PaperWaybillRouteEvent(Base):
    __tablename__ = "paper_waybill_route_event"
    __table_args__ = (
        UniqueConstraint("act_id", "request_key", name="paper_route_event_request"),
        CheckConstraint("kind IN ('redirect', 'transshipment', 'carrier_report')", name="paper_route_event_kind_v2"),
        {"schema": "wms"},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    act_id: Mapped[int] = mapped_column(ForeignKey("wms.physical_shipment_act.id"))
    kind: Mapped[str] = mapped_column(String(16))
    occurred_on: Mapped[date] = mapped_column(Date)
    request_key: Mapped[str] = mapped_column(String(36))
    actor: Mapped[str] = mapped_column(String(200))
    snapshot: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))


class Redirect(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["redirect"]
    consignee: EvidenceLine
    address: EvidenceLine
    unloading_point: EvidenceLine


class Transshipment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["transshipment"]
    vehicle: EvidenceLine
    driver: EvidenceLine
    trailer: EvidenceLine | None = None
    trip: EvidenceLine
    evidence_form: Literal["waybill_note", "attachment", "act"]


class RouteEventInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_registration_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_key: UUID
    occurred_on: date
    decided_by: EvidenceLine
    signed_reference: EvidenceLine
    details: Annotated[Redirect | Transshipment | CarrierReport, Field(discriminator="kind")]

    @model_validator(mode="after")
    def confirm_operations_by_report_date(self):
        if isinstance(self.details, CarrierReport):
            dates = [datetime.fromisoformat(operation.departed_at).date() for operation in (
                self.details.loading, self.details.unloading,
            ) if operation]
            dates.extend(act.date for act in self.details.acts)
            if any(operation_date > self.occurred_on for operation_date in dates):
                raise ValueError("Подтверждение должно быть датировано не раньше операций и указанных актов.")
        return self


_DETAILS = {
    "redirect": ("Переадресовка", (
        ("consignee", "Новый грузополучатель"), ("address", "Адрес грузополучателя"),
        ("unloading_point", "Новый пункт разгрузки"),
    )),
    "transshipment": ("Перегрузка", (
        ("vehicle", "Новый автомобиль и регистрационный знак"), ("driver", "Новый водитель"),
        ("trailer", "Прицеп"), ("trip", "Путевой лист"),
    )),
}
_EVIDENCE_FORMS = {"waybill_note": "Запись на оригинале ТТН-1", "attachment": "Приложение", "act": "Акт перегрузки"}
_MINSK = ZoneInfo("Europe/Minsk")


async def _route_event_schema(session):
    return session.get_bind().dialect.name == "postgresql" and await session.scalar(
        text("SELECT to_regclass('wms.paper_waybill_route_event') IS NOT NULL"),
    )


async def _issued_waybill(session, core, org, document, registration_id, user, *, lock=False):
    await _document_shipment_book_role(session, org, user)
    actor = await _document_shipment_member(core, session, org, user)
    if not await _route_event_schema(session):
        raise HTTPException(503, "Для событий перевозки обновите схему тестового контура.")
    query = select(PaperWaybillRegistration).where(
        PaperWaybillRegistration.organization_id == org, PaperWaybillRegistration.id == registration_id,
    )
    registration = await session.scalar(query.with_for_update() if lock else query)
    if registration is None:
        raise HTTPException(404, "Регистрация накладной не найдена.")
    entries = await paper_waybills(session, org, [document], registration_id=registration_id)
    if not entries:
        raise HTTPException(404, "Регистрация накладной не найдена.")
    summary = entries[0]
    if summary["kind"] != "ttn" or summary["status"] != "issued":
        reject("paper_route_event_requires_issued_ttn")
    return _paper_waybill_result(registration), summary["act_id"], actor


def _receipt(row):
    fields = {
        "act_id": row.act_id, "request_key": row.request_key, "actor": row.actor,
        "kind": row.kind, "occurred_on": row.occurred_on.isoformat(), "snapshot": row.snapshot,
    }
    if row.digest != _digest(fields):
        reject("paper_route_event_corrupt")
    return {"id": row.id, "digest": row.digest, **fields}


async def current_transport_changes(session, act_id, registration_digest):
    """Final operational values for an authorized act, without exposing event history."""
    if not await _route_event_schema(session):
        return {}
    rows = await session.scalars(select(PaperWaybillRouteEvent).where(
        PaperWaybillRouteEvent.act_id == act_id,
        PaperWaybillRouteEvent.kind.in_(("redirect", "transshipment")),
    ).order_by(PaperWaybillRouteEvent.occurred_on, PaperWaybillRouteEvent.id))
    changes = {}
    for row in rows:
        event = _receipt(row)
        snapshot = event["snapshot"]
        if snapshot.get("registration_digest") != registration_digest:
            reject("paper_route_event_registration_mismatch")
        fields = snapshot["details"]
        if row.kind == "redirect":
            changes["destination"] = fields["unloading_point"]
        else:
            changes.update(vehicle=fields["vehicle"], driver=fields["driver"])
    return changes


async def add_route_event(org: int, document: int, registration_id: int, data: RouteEventInput, response: Response,
                          session=Depends(get_session), core=Depends(get_core), user=Depends(get_current_user)):
    try:
        waybill, act_id, actor = await _issued_waybill(session, core, org, document, registration_id, user, lock=True)
        if waybill["digest"] != data.expected_registration_digest:
            reject("paper_waybill_basis_changed")
        if isinstance(data.details, CarrierReport) and not await session.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conrelid = 'wms.paper_waybill_route_event'::regclass
                AND contype = 'c' AND position('carrier_report' IN pg_get_constraintdef(oid)) > 0
            )
        """)):
            raise HTTPException(503, "Для разделов перевозчика обновите схему.")
        payload = {
            "act_id": act_id, "kind": data.details.kind, "occurred_on": data.occurred_on.isoformat(),
            "request_key": str(data.request_key), "actor": actor,
            "snapshot": {
                "registration_digest": waybill["digest"], "decided_by": data.decided_by,
                "signed_reference": data.signed_reference,
                "details": data.details.model_dump(mode="json", exclude={"kind"}, exclude_none=True, exclude_defaults=True),
            },
        }
        response.headers["Cache-Control"] = "private, no-store"
        digest = _digest(payload)
        existing = await session.scalar(select(PaperWaybillRouteEvent).where(
            PaperWaybillRouteEvent.act_id == act_id, PaperWaybillRouteEvent.request_key == str(data.request_key),
        ))
        if existing is not None:
            if existing.digest != digest:
                reject("paper_route_event_request_conflict")
            return _receipt(existing)
        act = await session.get(PhysicalShipmentAct, act_id)
        if not act.operation_date <= data.occurred_on <= datetime.now(_MINSK).date():
            raise HTTPException(422, "Укажите фактическую дату события между датой отгрузки и сегодняшним днём.")
        row = PaperWaybillRouteEvent(**{**payload, "occurred_on": data.occurred_on}, digest=digest)
        session.add(row)
        await session.flush()
        result = _receipt(row)
        await session.commit()
        return result
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


async def list_route_events(org: int, document: int, registration_id: int, response: Response,
                            session=Depends(get_session), core=Depends(get_core), user=Depends(get_current_user)):
    waybill, act_id, _ = await _issued_waybill(session, core, org, document, registration_id, user)
    rows = await session.scalars(select(PaperWaybillRouteEvent).where(
        PaperWaybillRouteEvent.act_id == act_id,
    ).order_by(PaperWaybillRouteEvent.occurred_on, PaperWaybillRouteEvent.id))
    response.headers["Cache-Control"] = "private, no-store"
    return {"registration_id": registration_id, "registration_digest": waybill["digest"], "events": [_receipt(r) for r in rows]}


async def print_route_event(org: int, document: int, registration_id: int, event_id: int,
                            session=Depends(get_session), core=Depends(get_core), user=Depends(get_current_user)):
    waybill, act_id, _ = await _issued_waybill(session, core, org, document, registration_id, user)
    row = await session.get(PaperWaybillRouteEvent, event_id)
    if row is None or row.act_id != act_id:
        raise HTTPException(404, "Событие перевозки не найдено.")
    event = _receipt(row)
    snapshot = event["snapshot"]
    details = snapshot["details"]
    carrier = row.kind == "carrier_report"
    title, labels = ("Разделы перевозчика", ()) if carrier else _DETAILS[row.kind]
    values = [("Дата подтверждения" if carrier else "Дата события", row.occurred_on.strftime("%d.%m.%Y"))]
    if row.kind == "transshipment":
        values.append(("Где оформлено", _EVIDENCE_FORMS[details["evidence_form"]]))
    values.extend((label, details[key]) for key, label in labels if key in details)
    values.extend((
        ("Сведения подтвердил" if carrier else "Решение принял", snapshot["decided_by"]),
        ("Подписанный оригинал", snapshot["signed_reference"]),
    ))
    fields = "".join(f"<dt>{escape(label)}</dt><dd>{escape(value)}</dd>" for label, value in values)
    sections = carrier_sections_html(details) if carrier else ""
    style_class = ' class="carrier-report"' if carrier else ""
    number = escape(f"{waybill['series']} {waybill['number']}")
    return HTMLResponse(f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · ТТН-1 {number}</title>
<style>
  @page {{ size: A4; margin: 16mm; }}
  body {{ max-width: 720px; margin: 1rem auto; padding: 0 1rem; color: #162436;
          font: 16px/1.5 system-ui, sans-serif; overflow-wrap: anywhere; }}
  dt {{ font-weight: 650; }} dd {{ margin: 0 0 .7em; }}
  .carrier-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .5em 1em; }}
  .carrier-grid h3 {{ margin: 0; }}
  @media screen and (max-width: 600px) {{ .carrier-grid {{ display: block; }} }}
  @media print {{
    body {{ padding: 0; }}
    .carrier-report {{ font-size: 10.5pt; }}
    h2, h3, dt {{ break-after: avoid; }}
    .carrier-report dd {{ margin-bottom: .35em; }}
  }}
</style>
<main{style_class}><p>Печатная сверка по подписанному оригиналу</p>
<h1>{title} · ТТН-1 {number}</h1><dl>{fields}</dl>{sections}</main></html>""", headers={
        "Cache-Control": "private, no-store", "Content-Security-Policy": PREVIEW_CSP,
    })
