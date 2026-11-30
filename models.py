"""ORM-модели модуля WMS (схема ``wms.*``)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    String,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base
from modules.hr.models import Employee as _HrEmployee  # noqa: F401 — WMS access references HR employees.


class StockMovement(Base):
    """Движение по складу: приход/расход SKU (операционный журнал WMS).

    🔴 WMS НЕ источник истины остатка (1С — истина, фаза 1). Журнал ДУБЛИРУЕТ факт
    движения (своя теневая книга): наполняется и напрямую (операции), и реактивно —
    событиями (приёмка/резерв/снятие). Оперативный остаток = знаковая сумма движений
    (in +, out −), его положено СВЕРЯТЬ с 1С, а не считать истиной.

    ``reason`` — бизнес-причина (receipt|shipment|reserve|release|transfer|adjustment);
    ``location_id`` — ячейка (адресное хранение); ``batch_ref`` — партия; ``doc_ref`` —
    ссылка на документ-источник / связка пары перемещения.
    """

    __tablename__ = "stock_movement"
    __table_args__ = {"schema": "wms"}

    organization_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    id: Mapped[int] = mapped_column(primary_key=True)
    receipt_line_id: Mapped[int | None] = mapped_column(
        ForeignKey("wms.receipt_line.id"), nullable=True, unique=True,
    )
    sku_code: Mapped[str] = mapped_column(String(64))
    warehouse: Mapped[str] = mapped_column(String(128), default="Главный", server_default="Главный")
    kind: Mapped[str] = mapped_column(String(8), default="in", server_default="in")  # in|out
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"), server_default="0")
    reason: Mapped[str] = mapped_column(String(32), default="", server_default="")
    location_id: Mapped[int | None] = mapped_column(ForeignKey("wms.location.id"), nullable=True)
    batch_ref: Mapped[str] = mapped_column(String(64), default="", server_default="")
    doc_ref: Mapped[str] = mapped_column(String(64), default="", server_default="")
    note: Mapped[str] = mapped_column(String(255), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class WarehouseDirectory(Base):
    """Company-owned physical warehouse identity; legacy names need adoption."""

    __tablename__ = "warehouse_directory"
    __table_args__ = (
        CheckConstraint("organization_id > 0", name="wms_warehouse_directory_org_positive"),
        UniqueConstraint("organization_id", "name", name="uq_wms_warehouse_directory_name"),
        {"schema": "wms"},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    title: Mapped[str] = mapped_column(String(255))
    wms_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    origin_tracking_required: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    prohibit_negative_stock: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_by: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WarehouseEmployeeAccess(Base):
    """Explicit per-employee warehouse capabilities; no organization is duplicated here."""

    __tablename__ = "warehouse_employee_access"
    __table_args__ = (
        ForeignKeyConstraint(
            ["warehouse_id"],
            ["wms.warehouse_directory.id"],
            name="fk_wms_warehouse_employee_access_wh",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["employee_id"],
            ["hr.employee.id"],
            name="fk_wms_warehouse_employee_access_emp",
            ondelete="RESTRICT",
        ),
        PrimaryKeyConstraint(
            "warehouse_id", "employee_id", name="pk_wms_warehouse_employee_access"
        ),
        {"schema": "wms"},
    )

    warehouse_id: Mapped[int] = mapped_column(Integer, nullable=False)
    employee_id: Mapped[int] = mapped_column(Integer, nullable=False)
    can_read: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    can_select: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    can_reserve: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    can_ship: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    can_receive: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)


class WarehouseOp(Base):
    """Складская операция в воронке: от ожидания поступления до отгрузки.

    Стадия (`stage`) ведёт операцию по логистическому циклу (см. ``stages.py``):
    приёмка → контроль → размещение → подготовка → отгрузка.
    """

    __tablename__ = "warehouse_op"
    __table_args__ = {"schema": "wms"}

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(64), default="", server_default="")
    counterparty: Mapped[str] = mapped_column(String(255), default="", server_default="")
    title: Mapped[str] = mapped_column(String(255), default="", server_default="")
    items_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"), server_default="0")
    zone: Mapped[str] = mapped_column(String(64), default="", server_default="")
    priority: Mapped[str] = mapped_column(String(32), default="Средний", server_default="Средний")
    owner: Mapped[str] = mapped_column(String(128), default="", server_default="")
    stage: Mapped[str] = mapped_column(String(32), default="inbound", server_default="inbound")
    op_date: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class InventoryCount(Base):
    """Документ инвентаризации (пересчёт склада): ожидаемое из 1С vs факт.

    WMS НЕ источник истины остатка (1С — истина склада, фаза 1). Документ читает
    ожидаемое через шлюз ``core.services.stock`` и фиксирует факт пересчёта + расхождение;
    в 1С НЕ пишет — корректировка остатков 1С заморожена до фазы 2 (решение владельца).
    """

    __tablename__ = "inventory_count"
    __table_args__ = (
        CheckConstraint("organization_id > 0", name="wms_inventory_count_org_positive"),
        {"schema": "wms"},
    )

    # NULL legacy rows require a separate, reviewed ownership decision.
    organization_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    expected_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_evidence: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    journal_confirmed_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
    journal_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    snapshot_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    snapshot_cutoff: Mapped[int | None] = mapped_column(Integer, nullable=True)
    snapshot_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(64), default="", server_default="")
    warehouse: Mapped[str] = mapped_column(
        String(128), default="Главный", server_default="Главный"
    )
    # open → идёт пересчёт; done → проведён (заморожен); canceled → отменён
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    note: Mapped[str] = mapped_column(String(512), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class InventoryLine(Base):
    """Строка инвентаризации: SKU, ожидаемое (снимок 1С), факт, расхождение.

    ``expected_qty``/``unit_cost`` — снимок из 1С на момент добавления строки (документ
    точечен во времени). ``counted_qty`` пуст, пока не пересчитали. Расхождение и его
    денежная оценка считаются на чтение: ``(counted − expected)`` и ``× unit_cost``.
    """

    __tablename__ = "inventory_line"
    __table_args__ = {"schema": "wms"}

    id: Mapped[int] = mapped_column(primary_key=True)
    count_id: Mapped[int] = mapped_column(ForeignKey("wms.inventory_count.id"))
    sku_code: Mapped[str] = mapped_column(String(64))
    sku_title: Mapped[str] = mapped_column(String(255), default="", server_default="")
    unit: Mapped[str] = mapped_column(String(16), default="шт", server_default="шт")
    expected_qty: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0"), server_default="0"
    )
    counted_qty: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    unit_cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    note: Mapped[str] = mapped_column(String(512), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Location(Base):
    """Топология склада: зона/ячейка (адресное хранение). Операционные данные WMS.

    Не мастер-данные и не остатки — лишь адреса хранения для привязки движений.
    """

    __tablename__ = "location"
    __table_args__ = (
        CheckConstraint("organization_id > 0", name="wms_location_org_positive"),
        ForeignKeyConstraint(["organization_id", "warehouse"],
                             ["wms.warehouse_directory.organization_id", "wms.warehouse_directory.name"],
                             name="fk_wms_location_warehouse"),
        Index("ix_wms_location_organization_id", "organization_id"),
        {"schema": "wms"},
    )

    # Unowned legacy rows stay unowned until their provenance is verified.
    organization_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    id: Mapped[int] = mapped_column(primary_key=True)
    warehouse: Mapped[str] = mapped_column(
        String(128), default="Главный", server_default="Главный"
    )
    zone: Mapped[str] = mapped_column(String(64), default="", server_default="")
    code: Mapped[str] = mapped_column(String(64))  # ячейка, напр. «A-01-02»
    title: Mapped[str] = mapped_column(String(255), default="", server_default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")


class Receipt(Base):
    """Документ приёмки: вход товара (закупка/производство/вручную) с QC-гейтом.

    Событие ``procurement.received``/``production.completed`` рождает приёмку в статусе
    ``pending_qc`` — приходного движения ещё НЕТ. Приход пишется только после ``accept``
    по фактически принятому кол-ву (брак на свободный остаток не попадает). 1С не трогаем.
    """

    __tablename__ = "receipt"
    __table_args__ = {"schema": "wms"}

    organization_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True, unique=True)
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(64), default="", server_default="")
    source: Mapped[str] = mapped_column(String(16), default="manual", server_default="manual")
    entity_ref: Mapped[str] = mapped_column(String(128), default="", server_default="")
    warehouse: Mapped[str] = mapped_column(
        String(128), default="Главный", server_default="Главный"
    )
    # pending_qc → accepted | rejected; после размещения → putaway_done
    status: Mapped[str] = mapped_column(String(16), default="pending_qc", server_default="pending_qc")
    counterparty: Mapped[str] = mapped_column(String(255), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decided_by: Mapped[str] = mapped_column(String(128), default="", server_default="")


class ReceiptLine(Base):
    """Строка приёмки: SKU, ожидаемое, принято/брак (QC), целевая ячейка/партия."""

    __tablename__ = "receipt_line"
    __table_args__ = {"schema": "wms"}

    id: Mapped[int] = mapped_column(primary_key=True)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("wms.receipt.id"))
    sku_code: Mapped[str] = mapped_column(String(64))
    sku_title: Mapped[str] = mapped_column(String(255), default="", server_default="")
    expected_qty: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0"), server_default="0"
    )
    accepted_qty: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    rejected_qty: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    reject_reason: Mapped[str] = mapped_column(String(255), default="", server_default="")
    location_id: Mapped[int | None] = mapped_column(ForeignKey("wms.location.id"), nullable=True)
    batch_ref: Mapped[str] = mapped_column(String(64), default="", server_default="")


class Task(Base):
    """Складская задача: размещение, подбор или приёмка возврата.

    put-away авто-создаётся после accept приёмки (из приёмной зоны в постоянную ячейку);
    pick — по резерву под заказ (sales.stock.reserved). Завершение пишет движение:
    put-away → transfer приёмная→постоянная, pick → out reason=pick.
    return-intake завершается при сохранении приёмки по исходному акту.
    """

    __tablename__ = "task"
    __table_args__ = {"schema": "wms"}

    organization_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # putaway | pick | return-intake
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    sku_code: Mapped[str] = mapped_column(String(64))
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"), server_default="0")
    warehouse: Mapped[str] = mapped_column(
        String(128), default="Главный", server_default="Главный"
    )
    from_location_id: Mapped[int | None] = mapped_column(
        ForeignKey("wms.location.id"), nullable=True
    )
    to_location_id: Mapped[int | None] = mapped_column(
        ForeignKey("wms.location.id"), nullable=True
    )
    doc_ref: Mapped[str] = mapped_column(String(64), default="", server_default="")
    assignee: Mapped[str] = mapped_column(String(128), default="", server_default="")
    priority: Mapped[str] = mapped_column(String(16), default="normal", server_default="normal")
    note: Mapped[str] = mapped_column(String(255), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    done_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class StockThreshold(Base):
    """Порог дефицита по (SKU, склад): min_qty — минимум, reorder_qty — рекомендуемый дозаказ.

    Сигнал считается на ЧТЕНИЕ против зеркала 1С (свободный остаток): WMS не пишет в 1С.
    """

    __tablename__ = "stock_threshold"
    __table_args__ = {"schema": "wms"}

    id: Mapped[int] = mapped_column(primary_key=True)
    sku_code: Mapped[str] = mapped_column(String(64))
    warehouse: Mapped[str] = mapped_column(
        String(128), default="Главный", server_default="Главный"
    )
    min_qty: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"), server_default="0")
    reorder_qty: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0"), server_default="0"
    )
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")


class CycleCountPlan(Base):
    """План циклического пересчёта (cycle count): периодическая инвентаризация зоны/склада.

    ``run`` создаёт документ ``InventoryCount`` по складу плана, заполняет из 1С и сдвигает
    ``next_due_date`` на ``cadence_days``. WMS в 1С не пишет.
    """

    __tablename__ = "cycle_count_plan"
    __table_args__ = (
        CheckConstraint("organization_id > 0", name="wms_cycle_count_plan_org_positive"),
        {"schema": "wms"},
    )

    # NULL legacy rows require a separate, reviewed ownership decision.
    organization_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    expected_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_evidence: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    journal_confirmed_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
    journal_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    id: Mapped[int] = mapped_column(primary_key=True)
    warehouse: Mapped[str] = mapped_column(
        String(128), default="Главный", server_default="Главный"
    )
    zone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cadence_days: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    next_due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    abc_class: Mapped[str | None] = mapped_column(String(1), nullable=True)


class ReservationVersion(Base):
    """Immutable remaining reservation snapshot; never a physical stock movement."""
    __tablename__ = "reservation_version"
    __table_args__ = (
        UniqueConstraint("organization_id", "source", "version", name="wms_reservation_source_version"),
        CheckConstraint("organization_id > 0 AND version > 0 AND qty >= 0 AND qty < 1000000000000", name="wms_reservation_valid"),
        {"schema": "wms"},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(200), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    sku_code: Mapped[str] = mapped_column(String(64), nullable=False)
    warehouse: Mapped[str] = mapped_column(String(128), nullable=False)
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    evidence: Mapped[str] = mapped_column(String(1000), nullable=False)
    actor: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
