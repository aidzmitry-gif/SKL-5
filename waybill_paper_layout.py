"""Compose the approved portrait format from an already verified WMS preview."""

from decimal import Decimal
from html import escape
from pathlib import Path

PAPER_SCRIPT = Path(__file__).with_name("waybill_paper.js").read_text(encoding="utf-8").strip()
PAPER_STYLE = Path(__file__).with_name("waybill_paper.css").read_text(encoding="utf-8")


def _cells(values, tag="td"):
    return "".join(f"<{tag}>{value}</{tag}>" for value in values)


def goods_row(cells, line):
    # Page subtotals use the frozen, rounded line amounts, in hundredths.
    units = " ".join(f'data-{key}="{int(Decimal(line[key]) * 100)}"'
                     for key in ("quantity", "net", "tax", "gross"))
    return f"<tr {units}>{_cells(cells)}</tr>"


def _fields(items, css=""):
    return f'<dl class="paper-fields {css}">' + "".join(
        f"<dt>{label}</dt><dd>{value}</dd>" if value else f'<dt>{label}</dt><dd class="blank-value"></dd>'
        for label, value in items
    ) + "</dl>"


def _numbered_table(headers, numbers, rows, widths=(), css=""):
    columns = "<colgroup>" + "".join(f'<col style="width:{width}%">' for width in widths) + "</colgroup>" if widths else ""
    return (f'<table class="{css}">{columns}<thead><tr>{_cells(headers, "th")}</tr>'
            f'<tr class="paper-column-numbers">{_cells(numbers)}</tr></thead>{rows}</table>')


def _transport_table(headers, start, labels, *, first_numbered=True):
    numbers = range(start, start + len(headers) - int(not first_numbered))
    if not first_numbered:
        numbers = ("", *numbers)
    rows = "".join(f"<tr>{_cells((label, *([''] * (len(headers) - 1))))}</tr>" for label in labels)
    return _numbered_table(headers, numbers, f"<tbody>{rows}</tbody>")


def _transport_sections():
    handling = _transport_table(
        ("Операция", "Исполнитель", "Способ, ручной или механизированный", "Код",
         "Прибытие", "Убытие", "Простой", "Время доп. операций", "Наименование доп. операций", "Подпись"),
        12, ("Погрузка", "Разгрузка"), first_numbered=False,
    )
    distance = _transport_table(
        ("Всего км", "В городе", "I", "II", "III", "Код экспедирования", "Транспортные услуги",
         "Расценки водителю", "Основной тариф", "Штраф", ""), 21, ("",),
    )
    carrier = _transport_table(
        ("Расчёт стоимости", "За тонны", "За расстояние перевозки", "За специальный транспорт",
         "За транспортные услуги", "Погрузочно-разгрузочные работы, т", "Простой при погрузке",
         "Простой при разгрузке", "Прочие доплаты", "Доп. услуги", "Итого", "Транспортно-экспедиционному предприятию"),
        32, ("По заказу", "Выполнено", "Расценка", "К оплате"), first_numbered=False,
    )
    return ('<section class="paper-operations"><h2>II. Погрузочно-разгрузочные операции</h2>'
            + handling + _fields((("Транспортные услуги", ""), ("Составленные акты (дата, номер)", ""),
                                  ("Таксировка", "")), "paper-paired")
            + '<h2>III. Прочие сведения (заполняются перевозчиком)</h2>' + distance + carrier + '</section>')


def render_paper(*, is_ttn, show_number, print_notice, number, date, party_numbers, party_details, basis, rows, grand_cells,
                 totals_words, carriage_fields=(), cargo_fields=(), handover_html="", handover=None):
    kind = "ТТН‑1" if is_ttn else "ТН‑2"
    document_name = "Товарно-транспортная накладная" if is_ttn else "Товарная накладная"
    reference_name = "товарно-транспортной накладной" if is_ttn else "товарной накладной"
    number_text = f" · {number}" if show_number else ""
    reference = f"Приложение к {reference_name} {kind}{number_text} от {date}"
    headers = ("Наименование товара", "Ед.", "Количество", "Цена без НДС", "Стоимость без НДС",
               "Ставка НДС, %", "Сумма НДС", "Стоимость с НДС")
    headers += ("Мест", "Масса, кг", "Примечание") if is_ttn else ("Примечание",)
    widths = (22, 5, 9, 9, 10, 6, 8, 9, 6, 8, 8) if is_ttn else (25, 8, 10, 10, 11, 7, 10, 10, 9)

    inline = f'<tbody class="paper-inline-rows">{"".join(rows)}</tbody>'
    notice = ('<tbody class="paper-appendix-notice"><tr><td>Товар согласно приложению на '
              f'<span class="paper-appendix-count"></span> стр.</td>{"<td></td>" * (len(headers) - 1)}</tr></tbody>')
    grand = f'<tr class="paper-total paper-grand">{_cells(grand_cells)}</tr>'
    arguments = headers, range(1, len(headers) + 1)
    main_table = _numbered_table(*arguments, inline + notice + f"<tbody>{grand}</tbody>", widths, "paper-goods")
    page_total = f'<tr class="paper-total paper-subtotal">{_cells(["Итого по странице", *([""] * (len(headers) - 1))])}</tr>'
    appendix_table = _numbered_table(*arguments, f"<tbody>{page_total}{grand}</tbody>", widths, "paper-goods")

    parties = ('<div class="paper-parties"><span>УНП</span><table><thead><tr>'
               + _cells([label for label, _ in party_numbers], "th")
               + '</tr></thead><tbody><tr>' + _cells([value for _, value in party_numbers])
               + '</tr></tbody></table></div>')
    note = f'<p class="paper-date">{escape(print_notice)}</p>' if print_notice else ""
    transport = _transport_sections() if is_ttn else ""
    received = "Товар к перевозке принял" if is_ttn else "Товар к доставке принял"
    signatures = [("Отпуск разрешил", ""), ("Сдал грузоотправитель", ""), (received, "")]
    if not (handover or {}).get("authority"):
        signatures.append(("По доверенности", ""))
    signatures.append(("Принял грузополучатель", ""))
    accompanying = _fields((("С товаром переданы документы", reference),), "paper-appendix-reference")
    if not (handover or {}).get("documents"):
        accompanying += _fields((("С товаром переданы документы", ""),), "paper-inline-reference")
    appendix_signatures = ('<div class="paper-signatures">' + _fields((("Сдал грузоотправитель", ""),))
                           + _fields((("Принял грузополучатель", ""),)) + '</div>')
    mode = " paper-ttn" if is_ttn else ""
    summary = f'<div class="paper-final">{_fields(totals_words)}</div>'
    return (
        f'<section class="paper-document{mode}" aria-label="Печатная форма"><section class="paper-main">'
        f'<h1>{document_name} {kind}{number_text}</h1>{note}{parties}<p class="paper-date">{date}</p>'
        f'{_fields(carriage_fields, "paper-paired") if carriage_fields else ""}'
        f'{_fields((*party_details, ("Основание отпуска", basis)))}<h2>I. Товарный раздел</h2>'
        f'{main_table}{summary}{_fields(cargo_fields, "paper-paired") if cargo_fields else ""}'
        f'{_fields(signatures)}{handover_html}{transport}{accompanying}'
        '</section><div class="paper-appendices"></div></section>'
        f'<template id="paper-appendix-template"><section class="paper-appendix{mode}">'
        f'<div class="paper-appendix-heading"><h2>{reference}</h2><p class="paper-page-number"></p></div>'
        f'{note}<h2>I. Товарный раздел</h2>{appendix_table}{summary}{appendix_signatures}'
        f'{_fields((("С товаром переданы документы", kind + number_text),))}</section></template>'
    )
