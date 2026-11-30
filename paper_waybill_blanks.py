"""Retain and read dated reviews of protected blanks."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.runtime.core import Core
from core.runtime.deps import get_core, get_session
from core.services.auth import get_current_user
from modules.wms.invoice_reservations import _digest
from modules.wms.paper_waybill_access import paper_book_scope, paper_waybill_member


class BlankIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["tn", "ttn"]
    series: str = Field(min_length=1, max_length=32, pattern=r"^[A-ZА-ЯЁ0-9-]+$")
    number: str = Field(min_length=1, max_length=32, pattern=r"^[0-9]+$")
    document_date: date


class BlankCheckInput(BlankIdentity):
    request_key: UUID
    result: Literal["confirmed", "not_found", "invalid", "wrong_owner"]
    owner_unp: str | None = Field(default=None, pattern=r"^[0-9]{9}$")
    source_reference: str = Field(min_length=1, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")


class BlankProofUnavailable(HTTPException):
    """The exact registered blank no longer authorizes physical issue."""


async def has_blank_checks(session):
    return session.get_bind().dialect.name == "postgresql" and bool(await session.scalar(text(
        "SELECT to_regclass('wms.paper_waybill_blank_check') IS NOT NULL",
    )))


async def confirmed_unused_blanks(session, org, kind, document_date, number_prefix, limit):
    if not await has_blank_checks(session):
        raise HTTPException(503, "Для выбора бланка нужна доступная сверка бумажных бланков.")
    rows = (await session.execute(text("""
        SELECT c.series, c.number
        FROM (
            SELECT DISTINCT series, number FROM wms.paper_waybill_blank_check
            WHERE organization_id=:org AND kind=:kind AND document_date=:document_date
              AND number LIKE :prefix
        ) c
        WHERE wms.paper_waybill_blank_proof(:org, :kind, c.series, c.number, :document_date) IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM wms.paper_waybill_registration p
              WHERE p.kind=:kind AND p.series=c.series AND p.number=c.number
          )
        ORDER BY c.series, c.number LIMIT :fetch
    """), {"org": org, "kind": kind, "document_date": document_date,
           "prefix": (number_prefix or "") + "%", "fetch": limit + 1})).mappings().all()
    options = [dict(row) for row in rows[:limit]]
    return {
        "kind": kind, "document_date": document_date, "options": options,
        "suggested": options[0] if number_prefix is None and len(rows) == 1 else None,
        "has_more": len(rows) > limit,
    }


async def require_blank_proof(
    session, org, kind, series, number, document_date, *, registering=False, read_only=False, require_unused=False,
):
    # Old databases retain the old contract until the 0289 cutover.
    if not await has_blank_checks(session):
        return None
    if registering or not read_only:
        await session.execute(text("SELECT id FROM accounting.organization WHERE id=:org FOR UPDATE"), {"org": org})
    params = {"org": org, "kind": kind, "series": series, "number": number, "document_date": document_date}
    if registering:
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
            "key": f"paper_blank:{kind}:{series}:{number}",
        })
    proof = await session.scalar(text("SELECT wms.paper_waybill_blank_proof(:org, :kind, :series, :number, :document_date)"), params)
    if proof is None:
        raise BlankProofUnavailable(409, "Бланк не подтверждён для этого юрлица и даты накладной. Сверьте его по реестру.")
    if (registering or require_unused) and await session.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM wms.paper_waybill_registration
                       WHERE kind=:kind AND series=:series AND number=:number)
    """), params):
        raise HTTPException(409, "Этот бланк уже зарегистрирован. Укажите другой бланк.")
    return proof


async def read_blank_check(org: int, identity: Annotated[BlankIdentity, Query()], response: Response,
                           session=Depends(get_session), core: Core = Depends(get_core), user=Depends(get_current_user)):
    from modules.wms.invoice_shipments import _lock_shipment_installation

    office = await paper_book_scope(session, org, user)
    await _lock_shipment_installation(session, org)
    await paper_waybill_member(core, session, org, user, office=office)
    response.headers["Cache-Control"] = "private, no-store"
    result = {"organization_id": org, **identity.model_dump(), "status": "not_required", "check_id": None, "checked_at": None}
    if not await has_blank_checks(session):
        if office:
            raise HTTPException(503, "Для оформления накладной нужна доступная сверка бумажного бланка.")
        return result
    row = (await session.execute(text("""
        SELECT c.id, c.result, c.checked_at, c.owner_unp=o.unp AS matching_owner,
               EXISTS (SELECT 1 FROM wms.paper_waybill_registration p
                       WHERE p.kind=c.kind AND p.series=c.series AND p.number=c.number) AS used
        FROM wms.paper_waybill_blank_check c
        JOIN accounting.organization o ON o.id=c.organization_id
        WHERE c.organization_id=:org AND c.kind=:kind AND c.series=:series
              AND c.number=:number AND c.document_date=:document_date
        ORDER BY c.id DESC LIMIT 1
    """), {"org": org, **identity.model_dump()})).mappings().one_or_none()
    if row is None:
        return {**result, "status": "missing"}
    status = row["result"]
    if status == "confirmed":
        if not row["matching_owner"]:
            status = "owner_changed"
        elif row["used"]:
            status = "used"
    return {**result, "status": status, "check_id": row["id"], "checked_at": row["checked_at"]}


async def record_blank_check(org: int, data: BlankCheckInput, response: Response,
                             session=Depends(get_session), core: Core = Depends(get_core), user=Depends(get_current_user)):
    from modules.wms.invoice_shipments import _lock_shipment_installation

    try:
        office = await paper_book_scope(session, org, user)
        await _lock_shipment_installation(session, org)
        actor = await paper_waybill_member(core, session, org, user, office=office)
        if not await has_blank_checks(session):
            raise HTTPException(503, "Для сверки бланков обновите схему склада.")
        owner = await session.scalar(text("SELECT unp FROM accounting.organization WHERE id=:org FOR UPDATE"), {"org": org})
        params = {**data.model_dump(), "org": org, "actor": actor,
                  "request_key": str(data.request_key), "request_digest": _digest(data.model_dump(mode="json"))}
        response.headers["Cache-Control"] = "private, no-store"
        found = (await session.execute(text("""
            SELECT id, result, checked_at, actor, request_digest FROM wms.paper_waybill_blank_check
            WHERE organization_id=:org AND request_key=:request_key
        """), params)).mappings().one_or_none()
        if found is not None:
            if found["request_digest"] != params["request_digest"] or found["actor"] != actor:
                raise HTTPException(409, "Запрос сверки уже сохранён с другими данными.")
            return {key: found[key] for key in ("id", "result", "checked_at")}
        if data.result == "confirmed" and (not data.owner_unp or data.owner_unp != owner):
            raise HTTPException(422, "УНП владельца бланка должен совпасть с УНП текущего юрлица.")
        if data.result == "wrong_owner" and (not data.owner_unp or data.owner_unp == owner):
            raise HTTPException(422, "Укажите УНП владельца, найденный в реестре.")
        result = (await session.execute(text("""
            INSERT INTO wms.paper_waybill_blank_check
                (organization_id, kind, series, number, document_date, owner_unp, result,
                 source_reference, actor, request_key, request_digest)
            VALUES (:org, :kind, :series, :number, :document_date, :owner_unp, :result,
                    :source_reference, :actor, :request_key, :request_digest)
            RETURNING id, result, checked_at
        """), params)).mappings().one()
        await session.commit()
        return dict(result)
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise
