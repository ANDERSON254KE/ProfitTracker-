"""Shared helpers, constants and sheet-context builders for the views.

Business rules that more than one view needs live here (money coercion,
salary/short sync, category resolution, catalogue repair and the daily
sheet context) so view modules stay thin. Originally part of the single
``tracker/views.py`` module.
"""

import csv

from datetime import timedelta
from decimal import (
    Decimal,
    InvalidOperation,
)
from difflib import SequenceMatcher
from io import StringIO
from django.db import IntegrityError
from django.db.models import (
    Exists,
    OuterRef,
    Q,
    Sum,
)
from django.utils import timezone
from django.utils.dateparse import parse_date

from ..models import (
    CustomUser,
    DAILY_MANAGER_SALARY,
    DailySale,
    MAX_DAILY_SHORT_DEDUCTION,
    ManagerSalaryRecord,
    ManagerShort,
    MasterProduct,
    OwnerNotification,
    ProductCategory,
    Shop,
    ShopBillOut,
    ShopDailyCash,
    ShopDailyProfit,
    ShopExpense,
    ShopProduct,
)
from ..price_list import (
    price_list_order,
    price_list_rank,
)


#: Number of days shown in the owner's "recent days" table.
OWNER_TREND_DAYS = 7
#: Days spanned by the owner's dashboard profit-trend chart.
OWNER_CHART_DAYS = 30
#: Products listed in the owner's "top products" chart.
OWNER_TOP_PRODUCTS = 10

#: How many days back the owner's stock-count alerts look, and how many to show.
OWNER_STOCK_ALERT_DAYS = 7
OWNER_STOCK_ALERTS = 10
#: Categories and balance range shown on the owner's re-order list.
ORDER_CATEGORIES = ("250ml", "750ml")
ORDER_MIN_BALANCE = Decimal("1")
ORDER_MAX_BALANCE = Decimal("5")
#: Number of recent sale lines shown on a manager's dashboard.
MANAGER_HISTORY_ROWS = 15
#: Rows per page in a shop report's dated profit table.
SHOP_DETAIL_PAGE_SIZE = 30
#: Products in a shop's "most sold" report.
SHOP_TOP_PRODUCTS = 10
#: Daily rows rendered in the product report preview before downloading.
REPORT_PREVIEW_ROWS = 20
#: Kenyan shillings symbol used by the ``ksh`` template filter.
CURRENCY = "KSh"


def _money(value) -> Decimal:
    """Coerce an aggregate (``Decimal``, ``None`` or ``int``) to a Decimal."""
    if value is None:
        return Decimal("0.00")
    return Decimal(str(value))


def _sync_shop_manager(shop):
    """Keep the convenience ``Shop.manager`` link on an active worker."""
    if shop is None:
        return
    candidate = (
        CustomUser.objects.filter(
            role=CustomUser.Role.MANAGER, assigned_shop=shop, is_active=True
        )
        .order_by("id")
        .first()
    )
    candidate_id = candidate.pk if candidate else None
    if shop.manager_id != candidate_id:
        shop.manager = candidate
        shop.save(update_fields=["manager"])


def _worker_directory(shops=None):
    """Group managers by shop for the owner's profile area."""
    workers = (
        CustomUser.objects.filter(role=CustomUser.Role.MANAGER)
        .select_related("assigned_shop")
        .order_by("assigned_shop__name", "username")
    )
    grouped = {}
    unassigned = []
    for worker in workers:
        if worker.assigned_shop_id:
            grouped.setdefault(worker.assigned_shop_id, []).append(worker)
        else:
            unassigned.append(worker)

    rows = []
    for shop in shops if shops is not None else Shop.objects.all():
        shop_workers = grouped.get(shop.pk, [])
        active_count = sum(1 for worker in shop_workers if worker.is_active)
        rows.append(
            {
                "shop": shop,
                "workers": shop_workers,
                "active_count": active_count,
            }
        )
    return rows, unassigned


def _manager_short_balance(manager, on_date=None):
    """Return a manager's unpaid short, never below zero."""
    shorts = ManagerShort.objects.filter(manager=manager)
    if on_date is not None:
        shorts = shorts.filter(short_date__lte=on_date)
    short_total = _money(shorts.aggregate(total=Sum("amount"))["total"])
    deducted = _money(
        ManagerSalaryRecord.objects.filter(manager=manager).aggregate(
            total=Sum("short_deduction")
        )["total"]
    )
    return max(short_total - deducted, Decimal("0.00")).quantize(Decimal("0.01"))


def _attach_worker_short_balances(workers):
    ids = [worker.pk for worker in workers]
    if not ids:
        return
    shorts = {
        row["manager_id"]: _money(row["total"])
        for row in ManagerShort.objects.filter(manager_id__in=ids)
        .values("manager_id")
        .annotate(total=Sum("amount"))
    }
    deductions = {
        row["manager_id"]: _money(row["total"])
        for row in ManagerSalaryRecord.objects.filter(manager_id__in=ids)
        .values("manager_id")
        .annotate(total=Sum("short_deduction"))
    }
    for worker in workers:
        worker.short_balance = max(
            shorts.get(worker.pk, Decimal("0.00"))
            - deductions.get(worker.pk, Decimal("0.00")),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))


def _sync_manager_salary(manager, shop, day, recorded_by=None):
    """Create one salary and short recovery for a manager's submitted day.

    ``manager`` is the person who worked the day and gets paid;
    ``recorded_by`` is who submitted the sheet (defaults to the manager) and
    stays on the rows as the audit trail. A shop pays exactly one salary per
    day (``unique_shop_salary_day``): if a second manager covering the same
    shop submits the same day, the first record stands and is returned
    unchanged -- the covering submission saves its sales but earns no
    second salary.
    """
    if manager is None or shop is None or not manager.is_manager():
        return None
    recorder = recorded_by or manager
    existing = ManagerSalaryRecord.objects.filter(shop=shop, salary_date=day).first()
    if existing is not None:
        return existing

    short_total = _money(
        ManagerShort.objects.filter(manager=manager, short_date__lte=day).aggregate(
            total=Sum("amount")
        )["total"]
    )
    already_deducted = _money(
        ManagerSalaryRecord.objects.filter(manager=manager).aggregate(
            total=Sum("short_deduction")
        )["total"]
    )
    balance_before = max(
        short_total - already_deducted, Decimal("0.00")
    ).quantize(Decimal("0.01"))
    deduction = min(balance_before, MAX_DAILY_SHORT_DEDUCTION).quantize(
        Decimal("0.01")
    )
    balance_after = (balance_before - deduction).quantize(Decimal("0.01"))

    try:
        record, created = ManagerSalaryRecord.objects.get_or_create(
            shop=shop,
            salary_date=day,
            defaults={
                "manager": manager,
                "gross_salary": DAILY_MANAGER_SALARY,
                "short_deduction": deduction,
                "net_salary": DAILY_MANAGER_SALARY - deduction,
                "short_balance_before": balance_before,
                "short_balance_after": balance_after,
                "recorded_by": recorder,
            },
        )
    except IntegrityError:
        # Lost a race with a concurrent submission for the same shop-day
        # (or the manager was already paid that day): the record that won
        # stands, and this submission simply earns no salary of its own.
        return (
            ManagerSalaryRecord.objects.filter(shop=shop, salary_date=day).first()
            or ManagerSalaryRecord.objects.filter(manager=manager, salary_date=day).first()
        )
    if not created:
        return record

    name = manager.get_full_name() or manager.username
    ShopExpense.objects.get_or_create(
        salary_record=record,
        source=ShopExpense.Source.SALARY,
        defaults={
            "shop": shop,
            "expense_date": day,
            "description": f"Salary - {name}",
            "amount": DAILY_MANAGER_SALARY,
            "manager": manager,
            "recorded_by": recorder,
        },
    )
    if deduction > 0:
        ShopExpense.objects.get_or_create(
            salary_record=record,
            source=ShopExpense.Source.SHORT_RECOVERY,
            defaults={
                "shop": shop,
                "expense_date": day,
                "description": f"Short recovery - {name}",
                "amount": -deduction,
                "manager": manager,
                "recorded_by": recorder,
            },
        )
    return record


def _notify_owners(shop, actor, title, message="", url=""):
    """Create an in-app notification for owners when a manager submits data."""
    if shop is None or actor is None or not getattr(actor, "is_manager", lambda: False)():
        return
    OwnerNotification.objects.create(
        shop=shop,
        actor=actor,
        kind="manager_submission",
        title=title,
        message=message,
        url=url or "",
    )


def _save_shop_daily_profit(shop, day, user, create=True):
    existing = ShopDailyProfit.objects.filter(shop=shop, profit_date=day).first()
    if existing is None and not create:
        return None

    sales = DailySale.objects.filter(shop=shop, sale_date=day).aggregate(
        revenue=Sum("total_revenue"), cost=Sum("total_cost"), profit=Sum("profit")
    )
    expenses = ShopExpense.objects.filter(shop=shop, expense_date=day).aggregate(
        amount=Sum("amount")
    )
    gross_profit = _money(sales["profit"])
    expense_total = _money(expenses["amount"])
    record, _ = ShopDailyProfit.objects.update_or_create(
        shop=shop,
        profit_date=day,
        defaults={
            "sales_revenue": _money(sales["revenue"]),
            "product_cost": _money(sales["cost"]),
            "gross_profit": gross_profit,
            "expense_total": expense_total,
            "net_profit": gross_profit - expense_total,
            "calculated_by": user,
        },
    )
    return record


def _parse_date(value):
    """Parse an ISO date query value, returning ``None`` for invalid input."""
    try:
        return parse_date(value or "")
    except (TypeError, ValueError):
        return None


def _parse_int_values(values, limit=None):
    """Return unique positive integer ids from repeated query values."""
    ids = []
    for raw in values:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0 and value not in ids:
            ids.append(value)
    return ids[:limit] if limit is not None else ids


def _csv_row(values):
    """Render one CSV line without holding the whole file in memory."""
    buffer = StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerow(values)
    return buffer.getvalue()


def _shop_sales(shop):
    """Return the DailySale queryset for one shop (used by both dashboards)."""
    return DailySale.objects.filter(shop=shop).select_related("product", "recorded_by")


def _latest_sale_rows(filters):
    """Return only the newest ``DailySale`` row per shop and product.

    ``filters`` is applied to both the outer rows and the correlated "is there
    a newer row?" check, so callers get the same semantics as loading the
    history and keeping the first row with ``setdefault``. The database does
    the reduction, which keeps old history out of Python on every page load.
    """
    queryset = DailySale.objects.filter(**filters)
    newer = (
        DailySale.objects.filter(**filters)
        .filter(
            shop_id=OuterRef("shop_id"),
            product_id=OuterRef("product_id"),
        )
        .filter(
            Q(sale_date__gt=OuterRef("sale_date"))
            | Q(sale_date=OuterRef("sale_date"), pk__gt=OuterRef("pk"))
        )
    )
    return queryset.filter(~Exists(newer))


def _display_name(first_name, last_name, username) -> str:
    """Return a person's name for display, falling back to the username."""
    full = f"{first_name or ''} {last_name or ''}".strip()
    return full or username or ""


def _input_value(value) -> str:
    """Render a stock figure for an HTML input: '' when there is no figure yet."""
    if value is None:
        return ""
    return str(value)


def _movement_inputs(entry):
    """Return editable stock in/out lines for one product row."""
    if entry is not None:
        movements = entry.stock_movements or []
        if movements:
            return [
                {
                    "quantity": _input_value(movement.get("quantity")),
                    "party": movement.get("party", ""),
                }
                for movement in movements
            ]
        if entry.additional_stock is not None or entry.stock_note:
            return [
                {
                    "quantity": _input_value(entry.additional_stock),
                    "party": entry.stock_note or "",
                }
            ]
    return [{"quantity": "", "party": ""}]


def _parse_money_input(raw, label):
    """Parse one non-negative money input, returning ``(value, error)``."""
    text = str(raw or "").strip()
    if not text:
        return Decimal("0.00"), None
    try:
        candidate = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        candidate = None
    if (
        candidate is None
        or not candidate.is_finite()
        or candidate < 0
        or candidate > Decimal("999999999999.99")
        or candidate.as_tuple().exponent < -2
    ):
        return None, (
            f"{label}: enter a non-negative amount with up to two decimal places."
        )
    return candidate, None


def _post_list(data, key):
    """Read a repeated form input from a QueryDict or a plain test dict."""
    if hasattr(data, "getlist"):
        return data.getlist(key)
    value = data.get(key)
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _parse_bill_out_input(data):
    """Parse the manager sheet's bill-out list.

    Returns ``(items, total, errors, has_rows)``. ``items`` is a list of
    ``(description, amount)`` pairs. When the item inputs were not posted at
    all, the older single ``bill_out`` figure is accepted as the total.
    """
    descriptions = _post_list(data, "bill_out_description")
    amounts = _post_list(data, "bill_out_amount")
    has_rows = bool(descriptions or amounts)
    items = []
    errors = []
    total = None
    if has_rows:
        for index in range(max(len(descriptions), len(amounts))):
            description = (
                descriptions[index] if index < len(descriptions) else ""
            ).strip()[:200]
            raw_amount = amounts[index] if index < len(amounts) else ""
            if not description and not str(raw_amount).strip():
                continue
            amount, error = _parse_money_input(raw_amount, f"Bill out {index + 1}")
            if error:
                errors.append(error)
            else:
                items.append((description or "Bill out", amount))
        total = sum((amount for _, amount in items), Decimal("0.00"))
    else:
        raw_total = data.get("bill_out")
        if raw_total is not None and str(raw_total).strip() != "":
            total, error = _parse_money_input(raw_total, "Bill out")
            if error:
                errors.append(error)
    return items, total, errors, has_rows


def _managed_categories():
    """Return categories that have items or were created in the manager sheet.

    A category with no items only survives because the owner created it in the
    Categories section; those names live in :class:`~tracker.models.ProductCategory`.
    """
    names = set(
        MasterProduct.objects.exclude(category="")
        .values_list("category", flat=True)
        .distinct()
    )
    names.update(ProductCategory.objects.values_list("name", flat=True))
    return sorted(names, key=str.casefold)


def _category_options(managed=None):
    """Return every category the owner can pick, price-list order first.

    The spreadsheet's categories come first, even when no item currently uses
    them, so typing an old category joins it rather than creating a new one.
    Categories created since then follow alphabetically. ``managed`` may be a
    precomputed :func:`_managed_categories` list so callers that resolve many
    categories in one request (the pricing save) query once, not per row.
    """
    categories = []
    for _, category in price_list_order():
        if category and category not in categories:
            categories.append(category)
    for category in (_managed_categories() if managed is None else managed):
        if category not in categories:
            categories.append(category)
    return categories


def _resolve_category(raw, options=None) -> str:
    """Return the spelling already in use for ``raw``, or ``raw`` when new.

    Matching ignores case (the price list spells categories its own way) and
    allows small spelling slips such as ``Cigarretes`` for ``cigarettes``, so a
    mistyped category joins the existing section instead of silently creating a
    look-alike one that sorts after everything else. ``options`` may be a
    precomputed :func:`_category_options` list (one query set per request).
    """
    name = (raw or "").strip()
    if not name:
        return ""
    options = _category_options() if options is None else options
    folded = name.casefold()
    for category in options:
        if category.casefold() == folded:
            return category

    # Only compare plain words of a similar length: sizes such as 750ml and
    # 350ml are deliberately separate and must never be merged.
    if len(folded) >= 5 and folded.isalpha():
        best = None
        best_ratio = 0.0
        for category in options:
            candidate = category.casefold()
            if (
                len(candidate) < 5
                or not candidate.isalpha()
                or candidate[0] != folded[0]
                or abs(len(candidate) - len(folded)) > 1
            ):
                continue
            ratio = SequenceMatcher(None, folded, candidate).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best = category
        if best is not None and best_ratio >= 0.9:
            return best
    return name


def _ensure_shop_cards(shop) -> int:
    """Give ``shop`` a price card for every catalogue item it is missing.

    Sheets are built from :class:`~tracker.models.ShopProduct` rows, so a
    product without a card for the shop never appears on that shop's daily
    sheet or profit sheet. Products added before the shop existed, or imported
    straight into :class:`~tracker.models.MasterProduct`, would otherwise just
    be invisible. Returns how many cards were created.
    """
    if shop is None:
        return 0
    # One anti-join query for the missing items (the ids subquery runs inline).
    missing = [
        ShopProduct(
            shop=shop,
            product=product,
            cost_price=Decimal("0.00"),
            selling_price=Decimal("0.00"),
        )
        for product in MasterProduct.objects.exclude(
            pk__in=ShopProduct.objects.filter(shop=shop).values("product_id")
        )
    ]
    if not missing:
        return 0
    ShopProduct.objects.bulk_create(missing, ignore_conflicts=True)
    return len(missing)


def _repair_catalogue(shop):
    """Create missing cards and re-enable manually added items for ``shop``.

    Price-list imports switch off cards that are not in the spreadsheet. Manual
    products are exempt, but cards switched off before that rule existed (the
    new cigarette lines were the common case) stay hidden until this runs.
    Returns ``(created, reactivated)``.
    """
    created = _ensure_shop_cards(shop)
    reactivated = 0
    if shop is not None:
        # The pricing page heals on every load, so when nothing is inactive
        # this must stay a read: only UPDATE when there is something to fix.
        inactive_manual = ShopProduct.objects.filter(
            shop=shop, product__is_manual=True, is_active=False
        )
        if inactive_manual.exists():
            reactivated = inactive_manual.update(is_active=True)
    return created, reactivated


def _restore_shop_cards(product) -> tuple[int, int]:
    """Put ``product`` back on every shop's sheets.

    A card that already exists but is inactive is left out of the daily sheet,
    the profit sheet and the priced list, so a product can vanish from every
    page while still being in the catalogue. Reactivating the card is the fix;
    the sheets only read active cards. Returns how many cards were created and
    how many were switched back on.
    """
    existing = {
        card.shop_id: card for card in ShopProduct.objects.filter(product=product)
    }
    to_create = []
    to_activate = []
    for shop in Shop.objects.all():
        card = existing.get(shop.pk)
        if card is None:
            to_create.append(
                ShopProduct(
                    shop=shop,
                    product=product,
                    cost_price=Decimal("0.00"),
                    selling_price=Decimal("0.00"),
                )
            )
        elif not card.is_active:
            card.is_active = True
            to_activate.append(card)
    ShopProduct.objects.bulk_create(to_create, ignore_conflicts=True)
    if to_activate:
        ShopProduct.objects.bulk_update(to_activate, ["is_active"])
    return len(to_create), len(to_activate)


def _hidden_product_ids() -> set[int]:
    """Return the ids of catalogue items that no shop's sheets show."""
    active = set(
        ShopProduct.objects.filter(is_active=True).values_list("product_id", flat=True)
    )
    return set(MasterProduct.objects.values_list("pk", flat=True)) - active


def _daily_sheet_openings(shop, day):
    """Return ``product_id -> last known closing stock`` before ``day``."""
    history = _latest_sale_rows(
        {
            "shop": shop,
            "sale_date__lt": day,
            "closing_stock__isnull": False,
        }
    ).values_list("product_id", "closing_stock")
    return dict(history)


def build_daily_sheet_context(shop, day=None):
    """Build the context for one shop's daily stock sheet on ``day``.

    Shared by the sheet page and the manager's dashboard, where the same form
    is shown first so the manager can fill the day in without navigating away.
    """
    today = timezone.localdate()
    day = day or today

    price_card = list(
        ShopProduct.objects.filter(shop=shop, is_active=True)
        .select_related("product")
        .order_by("product__name", "product__category")
    )

    rank = price_list_rank()
    price_card.sort(
        key=lambda card: (
            rank.get((card.product.name, card.product.category), len(rank)),
            card.product.name,
            card.product.category,
        )
    )

    today_entries = {
        sale.product_id: sale
        for sale in DailySale.objects.filter(
            shop=shop, sale_date=day, total_stock__isnull=False
        )
    }
    openings = _daily_sheet_openings(shop, day)

    rows = []
    for card in price_card:
        entry = today_entries.get(card.product_id)
        rows.append(
            {
                "product": card.product,
                "section": card.product.category.strip() or "Uncategorised",
                "cost": card.cost_price,
                "price": card.selling_price,
                "opening": openings.get(card.product_id, Decimal("0.00")),
                "opening_input": _input_value(
                    entry.opening_stock
                    if entry and entry.opening_stock is not None
                    else openings.get(card.product_id, Decimal("0.00"))
                ),
                "entry": entry,
                "additional_input": _input_value(
                    entry.additional_stock if entry else None
                ),
                "total_input": _input_value(entry.total_stock if entry else None),
                "closing_input": _input_value(
                    entry.closing_stock if entry else None
                ),
                "note_input": entry.stock_note if entry else "",
                "movements_input": _movement_inputs(entry),
                "sold": entry.units_sold if entry else None,
                "amount": entry.total_revenue if entry else None,
            }
        )

    totals = DailySale.objects.filter(shop=shop, sale_date=day).aggregate(
        revenue=Sum("total_revenue"),
        cost=Sum("total_cost"),
        profit=Sum("profit"),
        units=Sum("units_sold"),
    )

    cash_record = ShopDailyCash.objects.filter(shop=shop, cash_date=day).first()
    mpesa = cash_record.mpesa if cash_record else Decimal("0.00")
    bill_out_rows = [
        {
            "description": row.description,
            "amount": _input_value(row.amount),
        }
        for row in ShopBillOut.objects.filter(shop=shop, bill_date=day).order_by("pk")
    ]
    bill_out_total_from_rows = sum(
        (Decimal(row["amount"]) for row in bill_out_rows), Decimal("0.00")
    )
    bill_out = (
        cash_record.bill_out
        if cash_record
        else bill_out_total_from_rows.quantize(Decimal("0.01"))
    )
    bill_paid = cash_record.bill_paid if cash_record else Decimal("0.00")
    total_sales = _money(totals["revenue"])

    expense_queryset = (
        ShopExpense.objects.filter(shop=shop, expense_date=day)
        .order_by("pk")
        .values("description", "amount", "source")
    )
    manual_expense_rows = [
        {
            "description": row["description"],
            "amount": _input_value(row["amount"]),
            "source": row["source"],
        }
        for row in expense_queryset
        if row["source"] == ShopExpense.Source.MANUAL
    ]
    auto_expense_rows = [
        {
            "description": row["description"],
            "amount": _money(row["amount"]),
            "source": row["source"],
        }
        for row in expense_queryset
        if row["source"] != ShopExpense.Source.MANUAL
    ]
    manual_expense_total = sum(
        (Decimal(str(row["amount"])) for row in manual_expense_rows), Decimal("0.00")
    )
    auto_expense_total = sum(
        (row["amount"] for row in auto_expense_rows), Decimal("0.00")
    )
    expense_total = manual_expense_total + auto_expense_total
    expense_rows = manual_expense_rows
    cash = total_sales - mpesa
    balance = cash - expense_total - bill_out + bill_paid

    section_counts = {}
    for row in rows:
        section_counts[row["section"]] = section_counts.get(row["section"], 0) + 1

    return {
        "shop": shop,
        # Managers who may have worked this shop's day (several logins share
        # a shop on alternating days). The sheet's "Who worked today?"
        # picker offers these; salary follows the declared worker.
        "shop_managers": [
            {"pk": user.pk, "name": user.get_full_name() or user.username}
            for user in CustomUser.objects.filter(
                role=CustomUser.Role.MANAGER, assigned_shop=shop, is_active=True
            ).order_by("id")
        ],
        "today": today,
        "day": day,
        "previous_day": day - timedelta(days=1),
        "next_day": day + timedelta(days=1),
        "is_today": day == today,
        "openings": openings,
        "rows": rows,
        "sections": [
            {"name": name, "count": count}
            for name, count in section_counts.items()
        ],
        "has_products": bool(rows),
        "day_revenue": _money(totals["revenue"]),
        "day_cost": _money(totals["cost"]),
        "day_profit": _money(totals["profit"]),
        "day_units": _money(totals["units"]),
        "recorded_count": DailySale.objects.filter(shop=shop, sale_date=day).count(),
        "cash_record": cash_record,
        "cash_mpesa": str(mpesa) if cash_record else "",
        "cash_bill_out": (
            str(bill_out) if (cash_record or bill_out_rows) else ""
        ),
        "bill_out_rows": bill_out_rows,
        "cash_bill_paid": str(bill_paid) if cash_record else "",
        "cash_deposit_message": cash_record.deposit_message if cash_record else "",
        "cash_after_business_message": (
            cash_record.after_business_message if cash_record else ""
        ),
        "cash_expenses": (
            format(expense_total.normalize(), "f") if expense_total else ""
        ),
        "cash_manual_expenses": (
            format(manual_expense_total.normalize(), "f")
            if manual_expense_total
            else ""
        ),
        "expense_rows": expense_rows,
        "auto_expense_rows": auto_expense_rows,
        "auto_expense_total": auto_expense_total,
        "cash_total_sales": total_sales,
        "cash_cash": cash,
        "cash_expense_total": expense_total,
        "cash_balance": balance.quantize(Decimal("0.01")),
    }
