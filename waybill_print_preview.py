"""Printable reference for the fields backed by a confirmed warehouse cargo."""

from base64 import b64encode
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from html import escape

from fastapi.responses import HTMLResponse

from modules.accounting.shipment_document_drafts import verified_shipment_invoice
from modules.sales._money_words import money_words, number_words, quantity_words
from modules.sales.models import DealDocument
from modules.wms.waybill_document_basis import (
    paper_recipient,
    paper_sender_address,
    paper_shipment_amounts,
    paper_shipment_origins,
    verify_paper_recipient_contact,
)
from modules.wms.waybill_paper_layout import PAPER_SCRIPT, PAPER_STYLE, goods_row, render_paper

_TRANSPORT_LABELS = (
    ("carrier", "Перевозчик"), ("vehicle", "Автомобиль и регистрационный знак"), ("driver", "Водитель"),
    ("trip", "Путевой лист"), ("loading", "Пункт погрузки"), ("destination", "Пункт разгрузки"),
)
_CSP_HASH = b64encode(sha256(PAPER_SCRIPT.encode()).digest()).decode()
_DOCUMENT_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
    f"script-src 'sha256-{_CSP_HASH}'"
)
PREVIEW_CSP = f"{_DOCUMENT_CSP}; frame-ancestors 'none'"


def paper_preview_response(body):
    return HTMLResponse(body, headers={
        "Cache-Control": "private, no-store",
        "Content-Security-Policy": PREVIEW_CSP,
        "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
    })


def _text(value):
    return escape(value.strip()) if isinstance(value, str) and value.strip() else "Требуется заполнить"


def _carriage_customer(carriage):
    label = "Заказчик автомобильной перевозки (плательщик)"
    payer = carriage.get("payer")
    if payer == "no_contract":
        return ""
    if payer == "third_party":
        unp = f'<br>УНП {_text(carriage["unp"])}' if carriage.get("unp") else ""
        return f'<p><strong>{label}</strong><br>{_text(carriage.get("name"))}{unp}<br>{_text(carriage.get("address"))}</p>'
    payer_name = {"consignor": "Грузоотправитель", "consignee": "Грузополучатель"}.get(payer)
    return f'<p><strong>{label}</strong><br>{payer_name or "Сверьте по договору перевозки"}</p>'


def _handover_details(handover):
    lines = []
    if contact := handover.get("recipient_contact"):
        lines.append(f'<div><strong>Представитель грузополучателя</strong> {_text(contact["full_name"])}</div>')
    if authority := handover.get("authority"):
        date = authority.get("document_date")
        printed_date = ".".join(reversed(date.split("-"))) if date else "Требуется заполнить"
        is_proxy = authority["kind"] == "power_of_attorney"
        title = "Доверенность" if is_proxy else "Документ о полномочиях"
        name = "" if is_proxy else f'{_text(authority.get("name"))}, '
        issuer = f' · выдала организация {_text(authority.get("issuer"))}' if is_proxy else ""
        lines.append(
            f'<div><strong>{title}:</strong> {name}№ {_text(authority.get("number"))} от {printed_date}{issuer}</div>'
        )
    if documents := handover.get("documents"):
        lines.append('<div><strong>С товаром переданы документы:</strong></div>')
        lines.extend(f'<div>{_text(document)}</div>' for document in documents)
    return f'<div class="handover">{"".join(lines)}</div>' if lines else ""


def _ru(value):
    return escape(str(value).replace(".", ","))


def _catalog_unit_price(gross_unit, vat_rate):
    gross_scaled = Decimal(gross_unit) * 100
    vat_factor = 100 + Decimal(vat_rate)
    net_unit = (gross_scaled / vat_factor).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    approximation = "≈ " if net_unit * vat_factor != gross_scaled else ""
    return f'{approximation}{_ru(net_unit)}<br><small>С НДС {_ru(gross_unit)}</small>'


def _amount_words(value, currency):
    amount = Decimal(value)
    if currency == "BYN":
        return money_words(amount)
    whole, minor = divmod(int(amount * 100), 100)
    return f"{number_words(whole).capitalize()} {minor:02d}/100 {currency}"


def _cargo_mass_words(value):
    kilos, grams = divmod(int(Decimal(value) * 1000), 1000)
    parts = []
    if kilos:
        parts.append(quantity_words(kilos, ("килограмм", "килограмма", "килограммов")))
    if grams:
        parts.append(quantity_words(grams, ("грамм", "грамма", "граммов")))
    return " ".join(parts)


def _party(title, snapshot, address):
    return f'<p><strong>{title}</strong><br>{_text(snapshot.get("name"))}<br>УНП {_text(snapshot.get("unp"))}<br>{_text(address)}</p>'


def _item_name(name, unit, origins):
    countries = defaultdict(Decimal)
    domestic = unknown = Decimal(0)
    for origin in origins:
        qty = Decimal(origin["qty"])
        country = origin["country_of_origin"]
        country = country.strip() if isinstance(country, str) else ""
        if country:
            countries[country] += qty
        elif origin["is_imported"] is False:
            domestic += qty
        else:
            unknown += qty

    mixed = len(countries) + bool(domestic) + bool(unknown) > 1
    unit_suffix = f" {unit.strip()}" if isinstance(unit, str) and unit.strip() else ""

    def breakdown(qty):
        return f" — {qty:.2f}".replace(".", ",") + unit_suffix if mixed else ""

    notes = []
    for country, qty in sorted(countries.items()):
        notes.append(f"Страна происхождения: {country}{breakdown(qty)}")
    if domestic and mixed:
        notes.append("Без импорта по данным партии" + breakdown(domestic))
    if unknown:
        notes.append("Происхождение требует проверки" + breakdown(unknown))
    label = _text(name)
    if notes:
        label += "<br><small>" + "<br>".join(escape(note) for note in notes) + "</small>"
    return label


async def build_print_preview(
    session, core, confirmed, state, kind, *, draft_transport=None, draft_handover=None, checked_number=None,
    locked_layout=None,
):
    cargo = confirmed["cargo"]
    organization = cargo["organization_id"]
    receipt = {"snapshot": cargo}
    paper = state["paper"]
    registered = paper is not None and paper["state"] == "registered"
    saved_basis = paper.get("contract_basis") if registered else None
    verified = await verified_shipment_invoice(session, organization, receipt, include_contract=saved_basis is None)
    source = await session.get(DealDocument, cargo["document_id"])
    snapshot = source.snapshot_json
    products = verified["source_invoice_lines"]
    saved_amounts = paper.get("goods_amounts") if registered else None
    values = saved_amounts
    if values is None:
        values = await paper_shipment_amounts(session, cargo, verified, act_id=state["act_id"])

    origins = paper.get("goods_origins") if registered else None
    if origins is None:
        origins = await paper_shipment_origins(
            session, core.services.wms_reservations, cargo, resolve_returns=not registered,
        )

    seller = snapshot["seller"]
    buyer = paper.get("recipient") if registered else None
    if buyer is None:
        buyer = paper_recipient(
            snapshot["buyer"], legacy_registered=registered, require_address=checked_number is not None,
        )
    if buyer.get("branch_name"):
        buyer = {**buyer, "name": f'{buyer["name"]} · {buyer["branch_name"]}'}
    sender_address = paper.get("sender_address") if registered else None
    if sender_address is None:
        sender_address = paper_sender_address(
            seller, required=checked_number is not None, legacy_registered=registered,
        )
    receiver_address = buyer["address"]
    parties = _party("Грузоотправитель", seller, sender_address)
    parties += _party("Грузополучатель", buyer, receiver_address)
    party_numbers = [("Грузоотправитель", _text(seller.get("unp"))), ("Грузополучатель", _text(buyer.get("unp")))]
    party_details = [("Грузоотправитель", f'{_text(seller.get("name"))}, {_text(sender_address)}'),
                     ("Грузополучатель", f'{_text(buyer.get("name"))}, {_text(receiver_address)}')]
    contract = saved_basis if saved_basis is not None else verified["source_contract_basis"]
    basis = ("Документ-основание не был подтверждён при регистрации" if saved_basis is not None
             else "Требуется подтвердить документ-основание")
    historical_basis_missing = registered and saved_basis is None
    current_contract_note = ""
    if historical_basis_missing:
        basis = "Основание не сохранено при регистрации. Сверьте с бумажным оригиналом."
    if contract.get("status") == "verified":
        number = _text(contract["contract_number"])
        if contract_date := contract.get("contract_date"):
            number += " от " + ".".join(reversed(contract_date.split("-")))
        date_warning = "" if contract_date else " · Дата договора требует сверки с оригиналом"
        verified_basis = f'Договор продажи № {number}, версия {contract["contract_version"]}{date_warning}'
        if historical_basis_missing:
            current_contract_note = (
                f'<span class="current-contract"> · Текущая связь со счётом для сверки: {verified_basis}</span>'
            )
        else:
            basis = verified_basis
    is_ttn = kind == "ttn"
    title = "ТТН‑1" if is_ttn else "ТН‑2"
    saved_handover = paper.get("handover") if registered else None
    handover_data = draft_handover if draft_handover is not None else saved_handover or {}
    if not registered and (selected := handover_data.get("recipient_contact")):
        handover_data = {**handover_data, "recipient_contact": await verify_paper_recipient_contact(
            session, buyer, selected,
        )}
    handover = _handover_details(handover_data)
    number = f'{_text(paper["series"])} {_text(paper["number"])}' if registered else _text(checked_number or "Укажите на бланке")
    currency = escape(values["currency"])
    packaging = confirmed["packaging"]
    measured_lines = {line["line_no"]: line for line in packaging.get("lines", [])}
    rows = []
    paper_rows = []
    one_line = len(values["lines"]) == 1
    for line in values["lines"]:
        row = products[line["line_no"]]
        price = _ru(row["price"]) if row["price"] is not None else "Уточнить"
        if row["gross_unit"] is not None:
            price = _catalog_unit_price(row["gross_unit"], row["vat_rate"])
        cells = (_item_name(row["name"], row["unit"], origins[str(line["line_no"])]),
                 _text(row["unit"]), _ru(line["quantity"]), price, _ru(line["net"]), _ru(row["vat_rate"]),
                 _ru(line["tax"]), _ru(line["gross"]))
        paper_physical = physical = ()
        if is_ttn:
            measured = packaging if one_line else measured_lines.get(line["line_no"])
            paper_physical = (_ru(measured["places"]), _ru(measured["gross_mass_kg"])) if measured is not None else ("", "")
            physical = paper_physical if measured is not None else ("Уточнить", "Уточнить")
        rows.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in (*cells, *physical, "")) + "</tr>")
        paper_rows.append(goods_row((*cells, *paper_physical, ""), line))
    transport = ""
    physical_totals = ""
    carriage_fields = cargo_fields = cargo_cells = ()
    if is_ttn:
        saved_transport = paper.get("transport") if registered else None
        actual_transport = draft_transport if draft_transport is not None else saved_transport
        actual = actual_transport or {}
        carriage = actual.get("carriage") or {}
        parties += _carriage_customer(carriage)
        payer = carriage.get("payer")
        customer = {"consignor": seller, "consignee": buyer, "third_party": carriage}.get(payer, {})
        party_numbers.append(("Заказчик перевозки (плательщик)", escape(customer.get("unp") or "")))
        customer_details = escape(customer.get("name") or "")
        if payer == "third_party" and customer.get("address"):
            customer_details += "<br>" + escape(customer["address"])
        carriage_fields = (
            ("Автомобиль", escape(actual.get("vehicle") or "")), ("Прицеп", escape(actual.get("trailer") or "")),
            ("К путевому листу №", escape(actual.get("trip") or "")), ("Водитель", escape(actual.get("driver") or "")),
            ("Перевозчик", escape(actual.get("carrier") or "")),
            ("Заказчик перевозки", customer_details),
            ("Пункт погрузки", escape(actual.get("loading") or "")), ("Пункт разгрузки", escape(actual.get("destination") or "")),
            ("Переадресовка", ""),
        )
        cargo_cells = _ru(packaging["places"]), _ru(packaging["gross_mass_kg"])
        cargo_fields = ("Всего масса груза, кг", cargo_cells[1]), ("Всего грузовых мест", cargo_cells[0])
        details = (
            "".join(f"<span>{label}: {_text(actual_transport.get(key))}</span>" for key, label in _TRANSPORT_LABELS)
            if actual_transport is not None else
            "<span>Уточнить перевозчика, автомобиль, водителя, путевой лист и пункты погрузки и разгрузки.</span>"
        )
        if actual_transport and actual_transport.get("trailer"):
            details += f'<span>Прицеп: {_text(actual_transport["trailer"])}</span>'
        transport = (
            f'<p><strong>Груз</strong> · мест {_ru(packaging["places"])} · масса брутто {_ru(packaging["gross_mass_kg"])} кг</p>'
            f'<p>Всего грузовых мест: {quantity_words(packaging["places"], ("место", "места", "мест"), neuter=True)}<br>'
            f'Всего масса груза: {_cargo_mass_words(packaging["gross_mass_kg"])}</p>'
            f'<div class="transport-details"><strong>Перевозка</strong><div class="transport-lines">{details}</div></div>'
        )
        if not one_line and measured_lines:
            physical_totals = (
                '<tfoot><tr><th colspan="8" scope="row">Итого мест и массы</th>'
                f'<td>{_ru(packaging["places"])}</td><td>{_ru(packaging["gross_mass_kg"])}</td><td></td></tr></tfoot>'
            )
        elif not one_line:
            transport += '<p>Подтверждены только итоги груза. Места и массу по товарным строкам нужно сверить отдельно.</p>'
    totals = values["totals"]
    date = ".".join(reversed(cargo["operation_date"].split("-")))
    extra_headers = "<th>Мест</th><th>Брутто, кг</th>" if is_ttn else ""
    balance_notice = ""
    print_notice = "" if registered else "Черновик до регистрации"
    if registered and saved_amounts is None:
        print_notice = "Суммы ранней регистрации восстановлены по счёту и истории выдач. Сверьте их с бумажным оригиналом."
        balance_notice = f"<p>{print_notice}</p>"
    elif not registered:
        balance_notice = "<p>Если по счёту сначала выдадут другой груз, обновите сверку. Это может изменить округление частичной отгрузки.</p>"
    notice = "Печатная сверка · для заполнения бланка"
    if state.get("state") == "blocked":
        notice = "Копия для сверки. Выдача по накладной заблокирована."
        print_notice = f"{notice} {print_notice}".strip()
    elif checked_number is not None:
        notice = "Бланк проверен · накладная ещё не зарегистрирована"
    elif draft_transport is not None or draft_handover is not None:
        notice += " · черновик до регистрации"
    quantity = sum(Decimal(line["quantity"]) for line in values["lines"])
    grand_cells = ("Итого", "×", _ru(quantity), "×", _ru(totals["net"]), "×", _ru(totals["tax"]),
                   _ru(totals["gross"]), *cargo_cells, "")
    totals_words = (
        (label, f'{_ru(totals[key])} {currency} · {escape(_amount_words(totals[key], values["currency"]))}')
        for label, key in (("Всего сумма НДС", "tax"), ("Всего стоимость с НДС", "gross"))
    )
    paper_html = render_paper(
        is_ttn=is_ttn, show_number=registered or checked_number is not None, print_notice=print_notice,
        number=number, date=date, party_numbers=party_numbers, party_details=party_details, basis=basis,
        rows=paper_rows, grand_cells=grand_cells, totals_words=totals_words, carriage_fields=carriage_fields,
        cargo_fields=cargo_fields, handover_html=handover, handover=handover_data,
    )
    return f"""<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{_DOCUMENT_CSP}">
<title>{title} · Печатная сверка</title>
<style>
  @page {{
    size: A4 portrait;
    margin: 11mm 12mm 12mm;
    /* Keep browser-generated headers and footers off all printed sheets. */
    @top-left {{ content: ""; }}
    @top-center {{ content: ""; }}
    @top-right {{ content: ""; }}
    @bottom-left {{ content: ""; }}
    @bottom-center {{ content: ""; }}
    @bottom-right {{ content: ""; }}
  }}
  body {{ font: 15px system-ui, sans-serif; color: #162436; margin: 24px auto; padding: 0 16px; max-width: 1050px; }}
  h1 {{ margin: 8px 0; font-size: 25px; }}
  .notice {{ border-block: 2px solid; padding: 8px 0; font-weight: bold; }}
  .parties {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 16px; margin: 22px 0 14px; }}
  .parties p {{ margin: 0; }}
  .transport-details, .release-basis-line, .handover {{ overflow-wrap: anywhere; }}
  .transport-details {{ margin: 1em 0; }}
  .transport-lines>span {{ display: block; break-inside: avoid; }}
  .handover>div {{ break-inside: avoid; }}
  .table {{ overflow: auto; }}
  .table-help {{ display: none; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{ padding: 5px; border: 1px solid #8290a2; text-align: left; vertical-align: top; }}
  th {{ background: #eef1f5; }}
  td {{ overflow-wrap: anywhere; }}
  .screen-review td:not(:first-child):not(:last-child) {{ white-space: nowrap; }}
  tr {{ break-inside: avoid; }}
  @media screen and (max-width: 600px) {{
    .table-help {{ display: block; font-size: .85rem; }}
    .table table {{ min-width: 620px; }}
  }}
  .print-help button {{ cursor: pointer; background: #234ad8; color: white; padding: 8px 13px; border: 0; border-radius: 6px; font: inherit; font-weight: bold; }}
  .print-help button:focus-visible {{ outline: 2px solid #162436; outline-offset: 3px; }}
  {PAPER_STYLE}
</style>
<main>
  <div class="printed-screen-heading"><p class="notice">{notice}</p>
  <h1>{title} · подтверждённый груз</h1></div>
  <div class="print-tools print-help">
    <label>Товарные строки <select id="paper-layout"{' disabled' if locked_layout else ''}>
      <option value="inline">В накладной</option><option value="appendix"{' selected' if locked_layout == 'appendix' else ''}>В приложении</option>
    </select></label>
    <button type="button" id="print">Печать</button>
  </div>
  <div class="screen-review">
  <p>Серия и номер: {number} · {date} · груз, редакция {state["revision"]}</p>
  <p class="release-basis-line">Счёт № {_text(source.number)}, версия {source.version} ·
    <span class="release-basis"><strong>Основание отпуска:</strong> {basis}</span>{current_contract_note}</p>
  <section class="parties" aria-label="Стороны">{parties}</section>
  <p class="table-help">Прокрутите таблицу вправо, чтобы увидеть все колонки.</p>
  <div class="table" tabindex="0" role="region" aria-label="Товары">
    <table>
      <thead><tr><th>Наименование</th><th>Ед.</th><th>Количество</th><th>Цена без НДС</th><th>Стоимость</th>
      <th>НДС, %</th><th>Сумма НДС</th><th>С НДС</th>{extra_headers}<th>Примечание</th></tr></thead>
      <tbody>{"".join(rows)}</tbody>
      {physical_totals}
    </table>
  </div>
  <p><strong>Итого</strong> · без НДС {_ru(totals["net"])} · НДС {_ru(totals["tax"])} · с НДС {_ru(totals["gross"])} {currency}</p>
  <p>Всего сумма НДС: {escape(_amount_words(totals["tax"], values["currency"]))}<br>
    Всего стоимость с НДС: {escape(_amount_words(totals["gross"], values["currency"]))}</p>
  {transport}
  {handover}
  <p>Подписи и полномочия проверяются по оригиналу.</p>
  {balance_notice}
  </div>
  {paper_html}
  <script>{PAPER_SCRIPT}</script>
</main>
</html>"""
