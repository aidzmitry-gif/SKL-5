"""Exact sales and shipment facts for waybill preparation."""

import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import func, select

from core.domain.models import Contact, Counterparty, CounterpartyBranch
from core.domain.reference import Country
from core.services.gs1 import is_gln
from core.services.sku_master import normalize_gtin
from modules.accounting.shipment_document_drafts import verified_shipment_invoice
from modules.accounting.shipment_source_valuation import calculate
from modules.sales.catalog_pricing import PriceContractError, calculate_gross_line
from modules.sales.models import DealDocument
from modules.wms.invoice_shipments import (
    PAPER_RECIPIENT_CONTACT_NAME,
    PhysicalShipmentAct,
    act_result,
)

_MINSK = ZoneInfo("Europe/Minsk")


def _paper_address(*candidates):
    return next((value for value in candidates if isinstance(value, str) and value.strip()), None)


def paper_sender_address(seller, *, required=False, legacy_registered=False):
    legal_address, address = seller.get("legal_address"), seller.get("address")
    if legacy_registered:
        return legal_address or address
    address = _paper_address(legal_address, address)
    if required and address is None:
        raise HTTPException(409, "В счёте отсутствует адрес грузоотправителя. Уточните реквизиты счёта.")
    return address


def paper_recipient(buyer, *, legacy_registered=False, require_address=False):
    """Use the legal identity and the branch frozen in the issued invoice."""
    name = buyer["name"]
    legal_address = buyer["requisites"].get("legal_address")
    fallback_address = buyer["requisites"].get("address")
    address = (legal_address or fallback_address) if legacy_registered else _paper_address(legal_address, fallback_address)
    branch = None if legacy_registered else buyer.get("branch")
    if branch is not None:
        if branch["legal_entity_id"] != buyer["counterparty_id"]:
            raise HTTPException(409, "Филиал в счёте не относится к грузополучателю.")
        address = _paper_address(branch["address"])
    if require_address and address is None:
        party = "выбранного филиала" if branch is not None else "грузополучателя"
        raise HTTPException(409, f"В счёте отсутствует адрес {party}. Уточните реквизиты счёта.")
    return {
        "name": name, "unp": buyer.get("unp"), "address": address,
        "counterparty_id": buyer["counterparty_id"],
        "branch_id": branch["id"] if branch is not None else None,
        "branch_name": branch["name"] if branch is not None else None,
    }


async def _recipient_contacts(session, recipient, *, contact_id=None, lock=False):
    branch_id = recipient["branch_id"]
    query = (select(Contact.id, Contact.full_name, Contact.is_primary)
             .join(Counterparty, Counterparty.id == Contact.counterparty_id)
             .where(Contact.counterparty_id == recipient["counterparty_id"], Contact.branch_id == branch_id,
                    Counterparty.is_active.is_(True), Counterparty.merged_into_id.is_(None),
                    func.coalesce(Counterparty.unp, "") == (recipient["unp"] or "")))
    if branch_id is not None:
        query = query.join(CounterpartyBranch, CounterpartyBranch.id == Contact.branch_id).where(
            CounterpartyBranch.is_active.is_(True),
            CounterpartyBranch.legal_entity_id == recipient["counterparty_id"],
        )
    if contact_id is not None:
        query = query.where(Contact.id == contact_id)
    if lock:
        query = query.with_for_update(read=True)
    rows = (await session.execute(query.order_by(Contact.id))).mappings()
    return [
        {**row, "full_name": name}
        for row in rows if re.fullmatch(PAPER_RECIPIENT_CONTACT_NAME, name := row["full_name"].strip())
    ]


async def verify_paper_recipient_contact(session, recipient, selected, *, lock=False):
    contacts = await _recipient_contacts(session, recipient, contact_id=selected["id"], lock=lock)
    if not contacts or contacts[0]["full_name"] != selected["full_name"]:
        raise HTTPException(409, "Контакт получателя изменился или относится к другому филиалу. Выберите его заново.")
    return {"id": contacts[0]["id"], "full_name": contacts[0]["full_name"]}


async def paper_recipient_directory(session, org, cargo):
    await verified_shipment_invoice(session, org, {"snapshot": cargo})
    buyer = (await session.get(DealDocument, cargo["document_id"])).snapshot_json["buyer"]
    recipient = paper_recipient(buyer)
    contacts = await _recipient_contacts(session, recipient)
    primary = [row["id"] for row in contacts if row["is_primary"]]
    suggested = contacts[0]["id"] if len(contacts) == 1 else primary[0] if len(primary) == 1 else None
    return {**recipient, "contacts": contacts, "suggested_contact_id": suggested}


def _text_field(value, max_length):
    if (isinstance(value, str) and value.strip() and len(value) <= max_length
            and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", value)):
        return value
    return None


def blrwbl_header_fields(document_id, number, cargo, basis, created_at: datetime):
    """Project known Table 4.1 header fields for a new original attempt."""
    contract = basis["contract"]
    verified = contract["status"] == "verified"
    contract_date = contract["contract_date"] if verified else None
    note_number = _text_field(number, 43)
    if note_number and re.search(r"[\r\n\t]", note_number):
        note_number = None
    # The shipment is pinned to the date already confirmed by the warehouse.
    required = {
        "DeliveryNoteType": "700",
        "DocumentID": document_id,
        "CreationDateTime": created_at.astimezone(_MINSK).strftime("%Y%m%d%H%M%S"),
        "FunctionCode": "9",
        "DeliveryNoteID": note_number,
        "DeliveryNoteDate": cargo["operation_date"].replace("-", ""),
        "ContractName": "Договор" if verified else None,
        "ContractID": _text_field(contract["contract_number"], 70) if verified else None,
    }
    return {
        "fields": required | {"ContractDate": contract_date.replace("-", "") if contract_date else None},
        "missing_required": [key for key, value in required.items() if value is None],
    }


def blrwbl_party_fields(basis):
    fields = {
        section: {"GLN": basis[party].get("gln")}
        for section, party in (("Shipper", "consignor"), ("Receiver", "consignee"))
    }
    return {
        "fields": fields,
        "missing_required": [f"{section}.GLN" for section, row in fields.items() if row["GLN"] is None],
    }


def blrwbl_route_fields(route):
    fields = {}
    missing = []
    for section, key in (("ShipFrom", "loading"), ("ShipTo", "unloading")):
        location = route[key] if route is not None else {}
        fields[section] = {"GLN": location.get("gln"), "Address": _text_field(location.get("address"), 140)}
        missing.extend(f"{section}.{field}" for field, value in fields[section].items() if value is None)
    return {"fields": fields, "missing_required": missing}


def _mass_tonnes(measurement):
    return format(Decimal(measurement["gross_mass_kg"]).scaleb(-3), ".6f")


def _net_unit_price(line):
    if line["gross_unit"] is None:
        return line["price"]
    try:
        return calculate_gross_line(
            quantity="1.00", gross_unit=line["gross_unit"], vat_rate=line["vat_rate"],
        ).net_line
    except PriceContractError:
        return None


def _customs_code(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]{10}", value) else None


def _line_customs_code(invoice_code, batch_line):
    invoice_code = _customs_code(invoice_code)
    if batch_line is None or not any("tnved_code" in lot for lot in batch_line["batches"]):
        return invoice_code, False

    codes = {lot.get("tnved_code", invoice_code) for lot in batch_line["batches"]}
    if Decimal(batch_line["quantity_without_exact_batch"]):
        codes.add(invoice_code)
    if None in codes or len(codes) != 1:
        return None, True
    return codes.pop(), False


def blrwbl_product_fields(lines, packaging, batches=()):
    """Project the available BLRWBL line values from the immutable invoice and measured cargo."""
    measured = {line["line_no"]: line for line in packaging.get("lines", ())}
    batch_lines = {line["invoice_line_no"]: line for line in batches}
    single_product = len(lines) == 1
    result = []
    for position, line in enumerate(lines, start=1):
        number = line["line_no"]
        measurement = packaging if single_product else measured.get(number)
        unit = line["unit"]
        tnved, unresolved_tnved = _line_customs_code(line["tnved_code"], batch_lines.get(number))
        # Table 4.1, item 66 explicitly identifies the code for a piece.
        unit_code = "H87" if isinstance(unit, str) and unit.strip().casefold() in {"шт", "шт.", "штука"} else None
        # Table 4.1 fields 63, 76–79 carry the frozen commercial terms and exact shipment amounts.
        fields = {
            "LineItemNumber": str(position),
            "LineItemSign": "PROD",
            "LineItemID": normalize_gtin(line.get("edi_gtin")),
            "LineItemName": _text_field(line["name"], 512),
            "GrossWeightValue": _mass_tonnes(measurement) if measurement is not None else None,
            "QuantityDespatched": line["quantity"],
            "LineItemQuantityUOM": unit_code,
            "LineItemAmountWithoutCharges": line["net"],
            "LineItemAmount": line["gross"],
            "LineItemPrice": _net_unit_price(line),
        }
        missing_required = [key for key, value in fields.items() if value is None]
        if unresolved_tnved:
            missing_required.append("ItemCustomCode")
        result.append({
            "invoice_line_no": number,
            "fields": fields | {
                "ItemCustomCode": tnved,
                "DespatchUnitQuantityDespatched": measurement["places"] if measurement is not None else None,
                "LineItemAmountCharges": line["tax"],
            },
            "missing_required": missing_required,
        })
    return result


def blrwbl_total_fields(basis, packaging):
    """Project the shipment currency and the supported Table 4.1 totals."""
    totals = basis["totals"]
    return {
        "Currency": basis["currency"],
        "TotalAmountWithoutCharges": totals["net"],
        "TotalAmountCharges": totals["tax"],
        "TotalAmount": totals["gross"],
        "TotalLineItem": len(basis["lines"]),
        "TotalGrossWeight": _mass_tonnes(packaging),
        "TotalDespatchUnitQuantity": packaging["places"],
    }


def blrwbl_batch_fields(cargo_lines, batches, countries):
    """Keep every shipped quantity tied to its actual lot and immutable receipt basis."""
    country_codes = defaultdict(set)
    for code, title in countries:
        if re.fullmatch(r"[A-Z]{2}", code):
            country_codes[code.casefold()].add(code)
            country_codes[title.strip().casefold()].add(code)
    grouped = defaultdict(list)
    untraced = defaultdict(Decimal)
    for line in cargo_lines:
        number = line["line_no"]
        shipped = grouped[number]
        source = batches[line["source"]]
        if not source:
            untraced[number] += Decimal(line["qty"])
        for batch in source:
            metadata = batch["metadata"] or {}
            raw_country = metadata.get("country_of_origin")
            choices = country_codes[raw_country.strip().casefold()] if isinstance(raw_country, str) else set()
            purchase = batch.get("purchase_basis")
            returned = batch.get("customer_return_origin")
            lot_tnved = metadata.get("tnved_code")
            shipped.append({
                "receipt_line_id": batch["receipt_line_id"],
                "source_movement_id": batch["source_movement_id"],
                "lot": batch["lot"], "quantity": batch["qty"], "country_code": next(iter(choices)) if len(choices) == 1 else None,
                "purchase_basis": purchase,
                "return_admission_id": returned["admission_id"] if returned else None,
                **({"tnved_code": _customs_code(lot_tnved)} if lot_tnved is not None else {}),
                **({"tnved_purchase_basis": batch["tnved_purchase_basis"]} if "tnved_purchase_basis" in batch else {}),
            })
    result = []
    for number, lots in sorted(grouped.items()):
        codes = {lot["country_code"] for lot in lots}
        country = next(iter(codes)) if len(codes) == 1 and not untraced[number] else None
        result.append({
            "invoice_line_no": number, "CountryOfOrigin": country,
            "batches": lots, "quantity_without_exact_batch": format(untraced[number], ".2f"),
        })
    return result


async def electronic_batch_basis(session, gateway, cargo):
    batches = await gateway.accounting_shipment_document_batches(
        session, cargo["organization_id"], {"snapshot": cargo}, include_purchase_basis=True,
    )
    countries = await session.execute(select(Country.code, Country.title).where(Country.is_active.is_(True)))
    return blrwbl_batch_fields(cargo["lines"], batches, countries)


async def earlier_lines(session, cargo, act_id):
    query = select(PhysicalShipmentAct).where(
        PhysicalShipmentAct.organization_id == cargo["organization_id"],
        PhysicalShipmentAct.document_id == cargo["document_id"],
    )
    if act_id is not None:
        query = query.where(PhysicalShipmentAct.id < act_id)
    acts = await session.scalars(query.order_by(PhysicalShipmentAct.id))
    result = []
    for act in acts:
        if (act.document_version, act.content_sha256) != (cargo["document_version"], cargo["content_sha256"]):
            raise HTTPException(409, "История выдачи относится к другой версии счёта.")
        result.extend((await act_result(session, act))["snapshot"]["lines"])
    return result


async def paper_shipment_amounts(session, cargo, verified, *, act_id=None):
    previous = await earlier_lines(session, cargo, act_id)
    try:
        return calculate({
            "lines": verified["source_invoice_lines"].values(),
            "amount": verified["source_invoice_amount"],
            "currency": verified["source_invoice_currency"],
        }, cargo["lines"], previous)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


async def paper_shipment_origins(session, gateway, cargo, *, resolve_returns=True):
    batches = await gateway.accounting_shipment_document_batches(
        session, cargo["organization_id"], {"snapshot": cargo}, include_return_country=resolve_returns,
    )
    origins = defaultdict(list)
    for line in cargo["lines"]:
        line_origins = origins[str(line["line_no"])]
        source_batches = batches[line["source"]]
        if not source_batches:
            line_origins.append({"qty": line["qty"], "country_of_origin": None, "is_imported": None})
        for batch in source_batches:
            metadata = batch["metadata"] or {}
            line_origins.append({
                "qty": batch["qty"],
                "receipt_line_id": batch["receipt_line_id"],
                "source_movement_id": batch["source_movement_id"],
                "country_of_origin": metadata.get("country_of_origin"),
                "is_imported": metadata.get("is_imported"),
            })
    return dict(origins)


async def electronic_document_basis(session, cargo):
    verified = await verified_shipment_invoice(session, cargo["organization_id"], {"snapshot": cargo}, include_contract=True)
    document = await session.get(DealDocument, cargo["document_id"])
    products = verified["source_invoice_lines"]
    previous = await earlier_lines(session, cargo, None)
    try:
        amounts = calculate({
            "lines": products.values(), "amount": verified["source_invoice_amount"],
            "currency": verified["source_invoice_currency"],
        }, cargo["lines"], previous)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc

    seller, buyer = document.snapshot_json["seller"], document.snapshot_json["buyer"]
    contract = verified["source_contract_basis"]
    rows = []
    for row in amounts["lines"]:
        product = products[row["line_no"]]
        item = {
            **{key: row[key] for key in ("line_no", "sku_code", "quantity", "net", "tax", "gross")},
            **{key: product[key] for key in ("name", "unit", "price", "gross_unit", "vat_rate", "vat_basis", "tnved_code")},
        }
        if "edi_gtin" in product:
            item["edi_gtin"] = product["edi_gtin"]
        rows.append(item)
    consignor = {"name": seller.get("name"), "unp": seller.get("unp"),
                 "legal_address": seller.get("legal_address") or seller.get("address")}
    if seller.get("unp") and is_gln(seller.get("edi_gln")):
        consignor["gln"] = seller["edi_gln"]
    buyer_requisites = buyer["requisites"]
    consignee = {"name": buyer.get("name"), "unp": buyer.get("unp"),
                 "legal_address": buyer_requisites.get("legal_address") or buyer_requisites.get("address")}
    branch = buyer.get("branch")
    buyer_gln = buyer_requisites.get("edi_gln")
    if (buyer.get("unp") and isinstance(buyer_gln, dict) and buyer_gln.get("unp") == buyer["unp"]
            and is_gln(buyer_gln.get("gln"))
            and (branch is None or isinstance(branch, dict) and branch.get("tax_mode") == "shared")):
        consignee["gln"] = buyer_gln["gln"]
    return {
        "invoice": {"id": document.id, "number": document.number, "version": document.version,
                    "content_sha256": cargo["content_sha256"]},
        "contract": {key: contract.get(key) for key in ("status", "contract_number", "contract_version", "contract_date")},
        "consignor": consignor,
        "consignee": consignee,
        "currency": amounts["currency"], "lines": rows, "totals": amounts["totals"],
    }
