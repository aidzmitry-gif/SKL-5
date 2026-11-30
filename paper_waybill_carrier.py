"""Validation and printable reconciliation of signed TTN-1 carrier sections."""

from datetime import date, datetime
from decimal import Decimal
from html import escape
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

EvidenceLine = Annotated[str, StringConstraints(
    strip_whitespace=True, min_length=1, max_length=240, pattern=r"^[^\x00-\x1f\x7f]+$",
)]
LocalMinute = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")]
Metric = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=4)]
Amount = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]


class HandlingOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    performer: EvidenceLine
    method: Literal["manual", "mechanized"]
    operation_code: EvidenceLine | None = None
    arrived_at: LocalMinute
    departed_at: LocalMinute
    idle_minutes: int | None = Field(default=None, ge=0, strict=True)
    extra_operation: EvidenceLine | None = None
    extra_minutes: int | None = Field(default=None, ge=0, strict=True)

    @field_validator("arrived_at", "departed_at")
    @classmethod
    def calendar_minute(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def confirmed_interval(self):
        available = (datetime.fromisoformat(self.departed_at) - datetime.fromisoformat(self.arrived_at))
        minutes = available.total_seconds() // 60
        if minutes < 0 or any(value is not None and value > minutes for value in (self.idle_minutes, self.extra_minutes)):
            raise ValueError("Сверьте время прибытия, убытия и длительность операций.")
        if (self.extra_operation is None) != (self.extra_minutes is None):
            raise ValueError("Укажите название и длительность дополнительной операции.")
        return self


class TransportFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    distance_total_km: Metric | None = None
    distance_city_km: Metric | None = None
    distance_i_km: Metric | None = None
    distance_ii_km: Metric | None = None
    distance_iii_km: Metric | None = None
    forwarding_code: EvidenceLine | None = None
    service_code_or_charge: EvidenceLine | None = None
    driver_rate: Metric | None = None
    base_tariff: Metric | None = None
    adjustment_factor: Metric | None = None
    penalty: Amount | None = None
    rating_note: EvidenceLine | None = None

    @model_validator(mode="after")
    def reconciled_distance(self):
        lengths = (self.distance_city_km, self.distance_i_km, self.distance_ii_km, self.distance_iii_km)
        if self.distance_total_km is not None:
            stated = sum((value for value in lengths if value is not None), Decimal(0))
            if stated > self.distance_total_km or (None not in lengths and stated != self.distance_total_km):
                raise ValueError("Проверьте общее расстояние и разбивку по группам дорог.")
        if not self.model_dump(exclude_none=True):
            raise ValueError("Укажите подтверждённые сведения о перевозке.")
        return self


class CarrierCostRow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tonnage: Metric | None = None
    distance: Metric | None = None
    special_transport: Metric | None = None
    transport_services: Metric | None = None
    loading: Metric | None = None
    unloading: Metric | None = None
    excess_idle: Metric | None = None
    other_charges: Metric | None = None
    forwarding: Metric | None = None
    total: Metric | None = None
    forwarder_share: Metric | None = None

    @model_validator(mode="after")
    def supply_some_values(self):
        if not self.model_dump(exclude_none=True):
            raise ValueError("Заполните хотя бы одну известную сумму или величину в строке расчёта.")
        return self


class CarrierCost(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
    ordered: CarrierCostRow | None = None
    performed: CarrierCostRow | None = None
    rate: CarrierCostRow | None = None
    payable: CarrierCostRow | None = None

    @model_validator(mode="after")
    def confirmed_cost(self):
        if not any((self.ordered, self.performed, self.rate, self.payable)):
            raise ValueError("Укажите строку расчёта из подписанного источника.")
        if self.payable:
            amounts = self.payable.model_dump(exclude_none=True)
            if any(amount != amount.quantize(Decimal(".01")) for amount in amounts.values()):
                raise ValueError("В строке «К оплате» укажите суммы с точностью до двух знаков.")
            share, total = self.payable.forwarder_share, self.payable.total
            if share is not None and (total is None or share > total):
                raise ValueError("Доля экспедитора требует итога к оплате и не может его превышать.")
        return self


class RelatedCarrierAct(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: date
    number: EvidenceLine


class CarrierReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["carrier_report"]
    loading: HandlingOperation | None = None
    unloading: HandlingOperation | None = None
    transport: TransportFacts | None = None
    cost: CarrierCost | None = None
    services: list[EvidenceLine] = Field(default_factory=list, max_length=20)
    acts: list[RelatedCarrierAct] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def confirm_data_present(self):
        if not any((self.loading, self.unloading, self.transport, self.cost, self.services, self.acts)):
            raise ValueError("Укажите сведения хотя бы одного раздела.")
        if self.loading and self.unloading and self.unloading.arrived_at < self.loading.departed_at:
            raise ValueError("Разгрузка не может начаться до окончания погрузки.")
        return self


_TRANSPORT_LABELS = {
    "distance_total_km": "Расстояние всего, км", "distance_city_km": "В городе, км",
    "distance_i_km": "Группа I, км", "distance_ii_km": "Группа II, км", "distance_iii_km": "Группа III, км",
    "forwarding_code": "Код экспедирования", "service_code_or_charge": "За транспортные услуги",
    "driver_rate": "Расценка водителю", "base_tariff": "Основной тариф",
    "adjustment_factor": "Поправочный коэффициент", "penalty": "Штраф", "rating_note": "Таксировка",
}
_COST_LABELS = {
    "tonnage": "За тонны", "distance": "За расстояние", "special_transport": "Спецтранспорт",
    "transport_services": "Транспортные услуги", "loading": "Погрузка", "unloading": "Разгрузка",
    "excess_idle": "Сверхнормативный простой", "other_charges": "Прочие доплаты", "forwarding": "Экспедирование",
    "total": "Итого к оплате", "forwarder_share": "В том числе экспедитору",
}
_COST_ROWS = {"ordered": "По заказу", "performed": "Выполнено", "rate": "Расценка", "payable": "К оплате"}


def _definition_list(items):
    return "<dl>" + "".join(f"<dt>{escape(label)}</dt><dd>{escape(str(value))}</dd>" for label, value in items) + "</dl>"


def carrier_sections_html(details: dict) -> str:
    sections = []
    for key, label in (("loading", "Погрузка"), ("unloading", "Разгрузка")):
        if operation := details.get(key):
            arrived, departed = (datetime.fromisoformat(operation[field]) for field in ("arrived_at", "departed_at"))
            rows = [
                ("Исполнитель", operation["performer"]),
                ("Способ", {"manual": "Ручной", "mechanized": "Механизированный"}[operation["method"]]),
                ("Прибытие", arrived.strftime("%d.%m.%Y %H:%M")),
                ("Убытие", departed.strftime("%d.%m.%Y %H:%M")),
            ]
            if "operation_code" in operation:
                rows.append(("Код операции", operation["operation_code"]))
            if "idle_minutes" in operation:
                rows.append(("Простой, мин", operation["idle_minutes"]))
            if "extra_operation" in operation:
                rows.append(("Дополнительная операция", f"{operation['extra_operation']} · {operation['extra_minutes']} мин"))
            sections.append(f"<section><h3>{label}</h3>{_definition_list(rows)}</section>")

    result = '<h2>Погрузка и разгрузка</h2><div class="carrier-grid">' + "".join(sections) + "</div>" if sections else ""
    if transport := details.get("transport"):
        result += "<h2>Сведения перевозчика</h2>" + _definition_list(
            (label, transport[key]) for key, label in _TRANSPORT_LABELS.items() if key in transport
        )
    if cost := details.get("cost"):
        result += f"<h2>Расчёт стоимости · {escape(cost['currency'])}</h2><div class=\"carrier-grid\">"
        for mode, title in _COST_ROWS.items():
            if row := cost.get(mode):
                fields = _definition_list((label, row[key]) for key, label in _COST_LABELS.items() if key in row)
                result += f"<section><h3>{title}</h3>{fields}</section>"
        result += "</div>"
    if services := details.get("services"):
        result += "<h2>Дополнительные транспортные услуги</h2><ul>" + "".join(
            f"<li>{escape(service)}</li>" for service in services
        ) + "</ul>"
    if acts := details.get("acts"):
        result += "<h2>Составленные акты</h2><ul>" + "".join(
            f"<li>№ {escape(act['number'])} от {date.fromisoformat(act['date']).strftime('%d.%m.%Y')}</li>" for act in acts
        ) + "</ul>"
    return result
