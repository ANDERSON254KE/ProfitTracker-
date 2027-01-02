"""Owner reporting: product comparison/report, shop detail and exports."""

import csv

from datetime import timedelta
from decimal import Decimal
from io import (
    BytesIO,
    StringIO,
)
from urllib.parse import urlencode
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import (
    F,
    Q,
    Sum,
)
from django.http import (
    HttpResponse,
    StreamingHttpResponse,
)
from django.shortcuts import (
    get_object_or_404,
    redirect,
)
from django.urls import reverse
from django.utils import timezone
from django.views.generic import (
    DetailView,
    TemplateView,
    View,
)
from openpyxl import Workbook

from ..forms import (
    ShopDailyCashForm,
)
from ..mixins import OwnerRequiredMixin
from ..models import (
    DailySale,
    MasterProduct,
    Shop,
    ShopBillOut,
    ShopDailyCash,
    ShopExpense,
    ShopProduct,
)
from ..price_list import price_list_rank

from .helpers import (
    OWNER_CHART_DAYS,
    OWNER_TOP_PRODUCTS,
    OWNER_TREND_DAYS,
    SHOP_DETAIL_PAGE_SIZE,
    SHOP_TOP_PRODUCTS,
    _csv_row,
    _display_name,
    _money,
    _parse_date,
    _parse_int_values,
    _shop_sales,
)


class ProductComparisonView(OwnerRequiredMixin, TemplateView):
    """Compare two products side by side across all shops or one shop.

    The owner can search for Product A and Product B, optionally scope the
    comparison to one shop, and view totals plus a daily profit chart and
    per-shop breakdown. The legacy ``product_ids`` list is still supported so
    older links and CSV exports keep working.
    """

    template_name = "tracker/product_comparison.html"

    def _product_ids_from_request(self):
        """Return the selected product ids, preferring A/B selectors."""
        raw_ids = []
        for name in ("product_a", "product_b"):
            value = self.request.GET.get(name)
            if not value:
                continue
            value = value.strip()
            try:
                raw_ids.append(int(value))
                continue
            except ValueError:
                pass

            match = MasterProduct.objects.filter(name__iexact=value).first()
            if match is None and " — " in value:
                product_name, category = value.rsplit(" — ", 1)
                match = MasterProduct.objects.filter(
                    name__iexact=product_name,
                    category__iexact=category,
                ).first()
                if match is None:
                    match = MasterProduct.objects.filter(name__iexact=product_name).first()
            if match is None:
                match = MasterProduct.objects.filter(name__icontains=value).order_by("name").first()
            if match is not None:
                raw_ids.append(match.pk)
        if raw_ids:
            unique = []
            seen = set()
            for pid in raw_ids:
                if pid not in seen:
                    unique.append(pid)
                    seen.add(pid)
            return unique[:2]

        product_ids = self.request.GET.getlist("product_ids")
        try:
            ids = [int(pid) for pid in product_ids]
        except ValueError:
            return []
        return ids[:5]

    def _selected_shop(self):
        shop_id = self.request.GET.get("shop")
        if not shop_id:
            return None
        try:
            return Shop.objects.get(pk=int(shop_id))
        except (Shop.DoesNotExist, ValueError):
            return None

    def _selected_date_range(self, today):
        end_date = _parse_date(self.request.GET.get("end_date")) or today
        start_date = _parse_date(self.request.GET.get("start_date"))
        if start_date is None:
            start_date = end_date - timedelta(days=OWNER_TREND_DAYS - 1)
        if start_date > end_date:
            start_date = end_date - timedelta(days=OWNER_TREND_DAYS - 1)
        return start_date, end_date

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        start_date, end_date = self._selected_date_range(today)

        all_shops = list(Shop.objects.all().order_by("name"))
        selected_shop = self._selected_shop()
        shops_in_scope = [selected_shop] if selected_shop else all_shops

        context["shops"] = all_shops
        context["products"] = MasterProduct.objects.all().order_by("name", "category")
        context["selected_product_ids"] = []
        context["selected_product_a"] = ""
        context["selected_product_b"] = ""
        context["selected_product_a_name"] = ""
        context["selected_product_b_name"] = ""
        context["selected_shop"] = selected_shop
        context["scope_name"] = selected_shop.name if selected_shop else "All shops"
        context["start_date"] = start_date.isoformat()
        context["end_date"] = end_date.isoformat()
        context["comparison_data"] = []
        context["chart_data"] = None
        context["today"] = today
        context["max_products"] = 2

        product_ids = self._product_ids_from_request()
        if product_ids:
            valid = [
                pid for pid in product_ids
                if MasterProduct.objects.filter(pk=pid).exists()
            ]
            product_ids = valid[:2]
            context["selected_product_ids"] = product_ids
            if len(product_ids) > 0:
                product_a = MasterProduct.objects.filter(pk=product_ids[0]).first()
                context["selected_product_a"] = product_ids[0]
                context["selected_product_a_name"] = product_a.name if product_a else ""
            if len(product_ids) > 1:
                product_b = MasterProduct.objects.filter(pk=product_ids[1]).first()
                context["selected_product_b"] = product_ids[1]
                context["selected_product_b_name"] = product_b.name if product_b else ""

        if not product_ids:
            context["csv_export_url"] = ""
            return context

        sales = DailySale.objects.filter(product_id__in=product_ids).select_related("product", "shop")
        sales = sales.filter(sale_date__range=(start_date, end_date))
        if selected_shop is not None:
            sales = sales.filter(shop=selected_shop)

        shop_profit_data = sales.values(
            "product_id",
            "product__name",
            "product__category",
            "shop_id",
            "shop__name",
        ).annotate(
            profit=Sum("profit"),
            units=Sum("units_sold"),
            revenue=Sum("total_revenue"),
        )

        products_data = {}
        for row in shop_profit_data:
            pid = row["product_id"]
            if pid not in products_data:
                products_data[pid] = {
                    "product_id": pid,
                    "product_name": row["product__name"],
                    "product_category": row["product__category"],
                    "shop_cells": [],
                    "total_profit": Decimal("0.00"),
                    "total_units": Decimal("0.00"),
                    "total_revenue": Decimal("0.00"),
                }
            products_data[pid]["shop_cells"].append(
                {
                    "shop": Shop.objects.get(pk=row["shop_id"]),
                    "profit": _money(row["profit"]),
                    "units": _money(row["units"]),
                    "revenue": _money(row["revenue"]),
                }
            )

        for pid in product_ids:
            product = products_data.get(
                pid,
                {
                    "product_id": pid,
                    "product_name": MasterProduct.objects.get(pk=pid).name,
                    "product_category": MasterProduct.objects.get(pk=pid).category,
                    "shop_cells": [],
                    "total_profit": Decimal("0.00"),
                    "total_units": Decimal("0.00"),
                    "total_revenue": Decimal("0.00"),
                },
            )
            if not product["shop_cells"]:
                product["shop_cells"] = [
                    {"shop": shop, "profit": Decimal("0.00"), "units": Decimal("0.00"), "revenue": Decimal("0.00")}
                    for shop in shops_in_scope
                ]
            else:
                by_shop = {cell["shop"].pk: cell for cell in product["shop_cells"]}
                product["shop_cells"] = [
                    {
                        "shop": shop,
                        "profit": by_shop.get(shop.pk, {}).get("profit", Decimal("0.00")),
                        "units": by_shop.get(shop.pk, {}).get("units", Decimal("0.00")),
                        "revenue": by_shop.get(shop.pk, {}).get("revenue", Decimal("0.00")),
                    }
                    for shop in shops_in_scope
                ]
            product["total_profit"] = sum((cell["profit"] for cell in product["shop_cells"]), Decimal("0.00"))
            product["total_units"] = sum((cell["units"] for cell in product["shop_cells"]), Decimal("0.00"))
            product["total_revenue"] = sum((cell["revenue"] for cell in product["shop_cells"]), Decimal("0.00"))
            product["avg_profit_per_shop"] = (
                product["total_profit"] / len(product["shop_cells"])
                if product["shop_cells"]
                else Decimal("0.00")
            )
            products_data[pid] = product

        ordered_products = [products_data[pid] for pid in product_ids if pid in products_data]
        context["comparison_data"] = ordered_products
        context["totals"] = {
            "profit": sum((p["total_profit"] for p in ordered_products), Decimal("0.00")),
            "units": sum((p["total_units"] for p in ordered_products), Decimal("0.00")),
            "revenue": sum((p["total_revenue"] for p in ordered_products), Decimal("0.00")),
        }

        date_count = (end_date - start_date).days + 1
        trend_days = [start_date + timedelta(days=i) for i in range(date_count)]
        daily_profit = {
            (row["product_id"], row["sale_date"]): _money(row["profit"])
            for row in sales.values("product_id", "sale_date").annotate(profit=Sum("profit"))
        }
        datasets = []
        for product in ordered_products:
            datasets.append(
                {
                    "label": f"{product['product_name']} ({product['product_category'] or 'No category'})",
                    "data": [
                        float(daily_profit.get((product["product_id"], day), Decimal("0.00")))
                        for day in trend_days
                    ],
                }
            )
        context["chart_data"] = {
            "labels": [day.strftime("%d %b %Y") for day in trend_days],
            "datasets": datasets,
        }

        export_url = reverse("product_comparison_csv")
        params = urlencode(
            {
                "product_a": context["selected_product_a"],
                "product_b": context["selected_product_b"],
                "shop": selected_shop.pk if selected_shop else "",
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            },
            doseq=True,
        )
        if params:
            context["csv_export_url"] = f"{export_url}?{params}"
        else:
            context["csv_export_url"] = export_url
        return context


class ProductComparisonCSVView(OwnerRequiredMixin, View):
    """Download the comparison table for the selected products as a CSV."""

    def get(self, request, *args, **kwargs):
        from django.http import HttpResponseBadRequest

        product_ids = []
        for name in ("product_a", "product_b"):
            raw = request.GET.get(name)
            if not raw:
                continue
            try:
                product_ids.append(int(raw))
            except ValueError:
                return HttpResponseBadRequest("Invalid product id")

        if not product_ids:
            try:
                product_ids = [int(pid) for pid in request.GET.getlist("product_ids")][:5]
            except ValueError:
                return HttpResponseBadRequest("Invalid product id")

        if not product_ids:
            return HttpResponseBadRequest("Select at least one product")

        selected_shop_id = request.GET.get("shop")
        if selected_shop_id:
            try:
                selected_shop = Shop.objects.get(pk=int(selected_shop_id))
            except (Shop.DoesNotExist, ValueError):
                selected_shop = None
        else:
            selected_shop = None

        if selected_shop is not None:
            product_ids = list(dict.fromkeys(product_ids))[:2]

        today = timezone.localdate()
        end_date = _parse_date(request.GET.get("end_date")) or today
        start_date = _parse_date(request.GET.get("start_date"))
        if start_date is None:
            start_date = end_date - timedelta(days=OWNER_TREND_DAYS - 1)
        if start_date > end_date:
            start_date = end_date - timedelta(days=OWNER_TREND_DAYS - 1)

        shops = [selected_shop] if selected_shop else list(Shop.objects.all().order_by("name"))
        totals = {
            (row["product_id"], row["shop_id"]): row
            for row in DailySale.objects.filter(
                product_id__in=product_ids,
                shop_id__in=[shop.pk for shop in shops],
                sale_date__range=(start_date, end_date),
            ).values("product_id", "shop_id").annotate(
                units=Sum("units_sold"),
                revenue=Sum("total_revenue"),
                profit=Sum("profit"),
            )
        }

        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (
            f'attachment; filename="product-comparison-{start_date:%Y%m%d}-{end_date:%Y%m%d}.csv"'
        )
        writer = csv.writer(response)
        writer.writerow(["Product", "Category", "Shop", "From", "To", "Units", "Revenue", "Profit"])
        products = {
            product.pk: product
            for product in MasterProduct.objects.filter(pk__in=product_ids)
        }
        for product_id in product_ids:
            product = products.get(product_id)
            if product is None:
                continue
            for shop in shops:
                row = totals.get((product_id, shop.pk), {})
                writer.writerow([
                    product.name,
                    product.category,
                    shop.name,
                    start_date.isoformat(),
                    end_date.isoformat(),
                    f"{_money(row.get('units')):.2f}",
                    f"{_money(row.get('revenue')):.2f}",
                    f"{_money(row.get('profit')):.2f}",
                ])
        return response


def _product_report_rows(
    start_date=None, end_date=None, shop_ids=None, product_query=None,
    product_ids=None, shops=None,
):
    """Return ``(shops, rows)`` for products-by-shop within an optional date range."""
    shops = list(Shop.objects.all().order_by("name")) if shops is None else list(shops)
    if shop_ids is not None:
        shops = [shop for shop in shops if shop.pk in shop_ids]
    sales = DailySale.objects.order_by()
    if shops:
        sales = sales.filter(shop_id__in=[shop.pk for shop in shops])
    elif shop_ids:
        sales = sales.none()
    if start_date is not None and end_date is not None:
        sales = sales.filter(sale_date__range=(start_date, end_date))
    if product_ids:
        sales = sales.filter(product_id__in=product_ids)
    aggregated = {
        (row["product_id"], row["shop_id"]): row
        for row in sales.values("product_id", "shop_id").annotate(
            profit=Sum("profit"), units=Sum("units_sold"), revenue=Sum("total_revenue")
        )
    }

    products = MasterProduct.objects.all().order_by("name", "category")
    if product_ids:
        products = products.filter(pk__in=product_ids)
    if product_query:
        products = products.filter(
            Q(name__icontains=product_query) | Q(category__icontains=product_query)
        )

    rows = []
    for product in products:
        shop_cells = []
        for shop in shops:
            row = aggregated.get((product.pk, shop.pk))
            shop_cells.append(
                {
                    "shop": shop,
                    "profit": _money(row["profit"]) if row else Decimal("0.00"),
                    "units": _money(row["units"]) if row else Decimal("0.00"),
                    "revenue": _money(row["revenue"]) if row else Decimal("0.00"),
                }
            )
        rows.append(
            {
                "product": product,
                "shop_cells": shop_cells,
                "total_profit": sum(
                    (cell["profit"] for cell in shop_cells), Decimal("0.00")
                ),
                "total_units": sum(
                    (cell["units"] for cell in shop_cells), Decimal("0.00")
                ),
                "total_revenue": sum(
                    (cell["revenue"] for cell in shop_cells), Decimal("0.00")
                ),
            }
        )
    rows.sort(key=lambda row: row["total_profit"], reverse=True)
    return shops, rows


def _all_shops_profit_date_range(request):
    """Return a valid date range, defaulting to all recorded history through today."""
    today = timezone.localdate()
    start_date = _parse_date(request.GET.get("start_date"))
    end_date = _parse_date(request.GET.get("end_date"))
    if start_date and end_date:
        if start_date > end_date:
            start_date, end_date = end_date, start_date
        return start_date, end_date
    first_sale = DailySale.objects.order_by("sale_date").values_list("sale_date", flat=True).first()
    first_expense = ShopExpense.objects.order_by("expense_date").values_list("expense_date", flat=True).first()
    earliest = min((day for day in (first_sale, first_expense) if day), default=today)
    start_date = start_date or earliest
    end_date = end_date or today
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    return start_date, end_date


def _report_request_filters(request):
    """Resolve the shared filters used by the report page and its downloads."""
    start_date, end_date = _all_shops_profit_date_range(request)
    all_shops = list(Shop.objects.all().order_by("name"))
    selected_shop_ids = _parse_int_values(request.GET.getlist("report_shops"))
    if not selected_shop_ids:
        selected_shop_ids = _parse_int_values([request.GET.get("report_shop")])
    selected_shop_ids = set(selected_shop_ids)
    shops = [shop for shop in all_shops if shop.pk in selected_shop_ids]
    product_ids = _parse_int_values(request.GET.getlist("products"))
    product_query = (request.GET.get("product") or "").strip()
    return {
        "start_date": start_date,
        "end_date": end_date,
        "all_shops": all_shops,
        "shops": shops,
        "shop_ids": {shop.pk for shop in shops},
        "product_ids": product_ids,
        "product_query": product_query,
    }


def _daily_sales_queryset(filters):
    """Return the filtered DailySale rows behind the daily sales report."""
    sales = DailySale.objects.order_by()
    if filters["start_date"] and filters["end_date"]:
        sales = sales.filter(
            sale_date__range=(filters["start_date"], filters["end_date"])
        )
    if filters["shop_ids"]:
        sales = sales.filter(shop_id__in=filters["shop_ids"])
    if filters["product_ids"]:
        sales = sales.filter(product_id__in=filters["product_ids"])
    if filters["product_query"]:
        sales = sales.filter(
            Q(product__name__icontains=filters["product_query"])
            | Q(product__category__icontains=filters["product_query"])
        )
    return sales


def _daily_sales_rows(sales):
    """Group filtered sales into one row per day, shop and product."""
    return (
        sales.annotate(
            shop_name=F("shop__name"),
            product_name=F("product__name"),
            product_category=F("product__category"),
        )
        .values(
            "sale_date",
            "shop_id",
            "shop_name",
            "product_id",
            "product_name",
            "product_category",
        )
        .annotate(
            units=Sum("units_sold"),
            revenue=Sum("total_revenue"),
            profit=Sum("profit"),
        )
        .order_by("-sale_date", "shop_name", "product_name", "product_category")
    )


def _daily_sales_csv_response(filters):
    """Stream the full filtered daily report as CSV."""
    rows = _daily_sales_rows(_daily_sales_queryset(filters))

    def lines():
        yield _csv_row([
            "From", filters["start_date"].isoformat(),
            "To", filters["end_date"].isoformat(),
        ])
        yield _csv_row([
            "Date", "Shop", "Product", "Category",
            "Units Sold", "Revenue (KSh)", "Profit (KSh)",
        ])
        for row in rows.iterator(chunk_size=2000):
            yield _csv_row([
                row["sale_date"].isoformat(),
                row["shop_name"],
                row["product_name"],
                row["product_category"],
                f"{_money(row['units']):.2f}",
                f"{_money(row['revenue']):.2f}",
                f"{_money(row['profit']):.2f}",
            ])

    response = StreamingHttpResponse(lines(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="daily_sales_{filters["start_date"]:%Y%m%d}_{filters["end_date"]:%Y%m%d}.csv"'
    )
    return response


def _daily_sales_workbook_response(filters):
    """Build one worksheet per date in the filtered range."""
    rows_by_date = {}
    for row in _daily_sales_rows(_daily_sales_queryset(filters)):
        rows_by_date.setdefault(row["sale_date"], []).append(row)

    workbook = Workbook(write_only=True)
    day = filters["start_date"]
    while day <= filters["end_date"]:
        sheet = workbook.create_sheet(day.isoformat())
        day_rows = rows_by_date.get(day, [])
        sheet.append([f"Date {day.isoformat()}"])
        sheet.append([
            "Product", "Category", "Shop",
            "Units Sold", "Revenue (KSh)", "Profit (KSh)",
        ])
        for row in day_rows:
            sheet.append([
                row["product_name"],
                row["product_category"],
                row["shop_name"],
                _money(row["units"]),
                _money(row["revenue"]),
                _money(row["profit"]),
            ])
        if day_rows:
            sheet.append([
                "Total", "", "",
                sum((_money(row["units"]) for row in day_rows), Decimal("0.00")),
                sum((_money(row["revenue"]) for row in day_rows), Decimal("0.00")),
                sum((_money(row["profit"]) for row in day_rows), Decimal("0.00")),
            ])
        else:
            sheet.append(["No sales recorded.", "", "", "", "", ""])
        day += timedelta(days=1)

    output = BytesIO()
    workbook.save(output)
    response = HttpResponse(
        output.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="daily_sales_{filters["start_date"]:%Y%m%d}_{filters["end_date"]:%Y%m%d}.xlsx"'
    )
    return response


def _all_time_summary():
    """Lifetime totals and chart payloads for the report page header.

    These lived on the owner dashboard until they moved to this page so the
    dashboard loads fewer full-history aggregates. Definitions are unchanged
    from the dashboard: per-shop profit is net (gross sale profit minus all
    expenses), the 7-day/30-day figures are net of each day's expenses, and
    top products rank by gross product profit (expenses are not per-product).
    """
    today = timezone.localdate()
    chart_start = today - timedelta(days=OWNER_CHART_DAYS - 1)
    chart_days = [chart_start + timedelta(days=i) for i in range(OWNER_CHART_DAYS)]
    week_days = [today - timedelta(days=OWNER_TREND_DAYS - 1 - i) for i in range(OWNER_TREND_DAYS)]
    shops = list(Shop.objects.all())

    per_shop = {
        row["shop"]: row
        for row in DailySale.objects.values("shop").annotate(
            profit=Sum("profit"), units=Sum("units_sold"), revenue=Sum("total_revenue")
        )
    }
    expense_totals = {
        row["shop_id"]: _money(row["amount"])
        for row in ShopExpense.objects.values("shop_id").annotate(amount=Sum("amount"))
    }
    shop_rows = []
    for shop in shops:
        row = per_shop.get(shop.pk, {})
        shop_rows.append({
            "shop": shop,
            "profit": (_money(row.get("profit")) - expense_totals.get(shop.pk, Decimal("0.00"))).quantize(Decimal("0.01")),
            "units": _money(row.get("units")),
            "revenue": _money(row.get("revenue")),
        })
    shop_rows.sort(key=lambda r: r["profit"], reverse=True)

    trend_map = {}
    for row in (
        DailySale.objects.filter(sale_date__gte=chart_start)
        .values("sale_date", "shop")
        .annotate(profit=Sum("profit"))
    ):
        trend_map.setdefault(row["sale_date"], {})[row["shop"]] = _money(row["profit"])
    for row in (
        ShopExpense.objects.filter(expense_date__gte=chart_start)
        .values("expense_date", "shop_id")
        .annotate(amount=Sum("amount"))
    ):
        day_map = trend_map.setdefault(row["expense_date"], {})
        day_map[row["shop_id"]] = (
            _money(day_map.get(row["shop_id"])) - _money(row["amount"])
        ).quantize(Decimal("0.01"))

    # Group by product_id (not name/category) so the scan stays on the
    # covering product index; names come from the small catalogue dict.
    product_names = {p.pk: (p.name, p.category) for p in MasterProduct.objects.all()}
    top_labels, top_values = [], []
    for row in (
        DailySale.objects.values("product_id")
        .annotate(profit=Sum("profit"))
        .order_by("-profit")[:OWNER_TOP_PRODUCTS]
    ):
        name, category = product_names.get(row["product_id"], ("?", ""))
        top_labels.append(f"{name} · {category}" if category else name)
        top_values.append(float(_money(row["profit"])))

    return {
        "total_profit": sum((r["profit"] for r in shop_rows), Decimal("0.00")).quantize(Decimal("0.01")),
        "total_units": sum((r["units"] for r in shop_rows), Decimal("0.00")),
        "total_revenue": sum((r["revenue"] for r in shop_rows), Decimal("0.00")),
        "week_profit": sum(
            (v for day in week_days for v in trend_map.get(day, {}).values()),
            Decimal("0.00"),
        ).quantize(Decimal("0.01")),
        "analytics": {
            "shop_profits": {
                "labels": [r["shop"].name for r in shop_rows],
                "values": [float(r["profit"]) for r in shop_rows],
            },
            "trend": {
                "labels": [day.strftime("%d %b") for day in chart_days],
                "datasets": [
                    {
                        "label": shop.name,
                        "data": [
                            float(trend_map.get(day, {}).get(shop.pk, Decimal("0.00")))
                            for day in chart_days
                        ],
                    }
                    for shop in shops
                ],
            },
            "top_products": {"labels": top_labels, "values": top_values},
        },
    }


class ProductReportView(OwnerRequiredMixin, TemplateView):
    """Date-filtered report: every product, one profit column per shop.

    Complements :class:`ProductComparisonView`, which compares up to five
    products the owner picks. This page shows the whole catalogue at once,
    with per-shop profit cells, product totals and a shop totals footer, and
    a CSV export for the spreadsheet workflow.
    """

    template_name = "tracker/product_report.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        filters = _report_request_filters(self.request)
        start_date = filters["start_date"]
        end_date = filters["end_date"]
        shops, rows = _product_report_rows(
            start_date,
            end_date,
            product_query=filters["product_query"],
            product_ids=filters["product_ids"] or None,
            shops=filters["shops"] or None,
        )
        all_products = list(MasterProduct.objects.all().order_by("name", "category"))
        selected_products = [
            product for product in all_products
            if product.pk in filters["product_ids"]
        ]
        context["all_shops"] = filters["all_shops"]
        context["product_catalog"] = [
            {
                "id": product.pk,
                "name": product.name,
                "category": product.category or "",
                "search": f"{product.name} {product.category or ''}".lower(),
            }
            for product in all_products
        ]
        context["selected_shop_ids"] = filters["shop_ids"]
        context["selected_report_shops"] = filters["shops"]
        context["selected_product_ids"] = filters["product_ids"]
        context["selected_products"] = selected_products
        context["shops"] = shops
        context["rows"] = rows
        context["product_query"] = filters["product_query"]

        shop_totals = []
        grand_total = Decimal("0.00")
        for index, shop in enumerate(shops):
            profit = sum(
                (row["shop_cells"][index]["profit"] for row in rows), Decimal("0.00")
            )
            shop_totals.append({"shop": shop, "profit": profit})
            grand_total += profit
        context["shop_totals"] = shop_totals
        context["grand_total"] = grand_total
        context["profit_start_date"] = start_date.isoformat()
        context["profit_end_date"] = end_date.isoformat()

        # Lifetime totals + charts, moved here from the owner dashboard
        # so the dashboard only loads today's snapshot.
        context.update(_all_time_summary())
        return context


class ShopProfitCSVView(OwnerRequiredMixin, View):
    """Download a slim profit sheet: one row per shop with its net profit.

    Covers the selected date range and only the shops chosen in the report.
    """

    def get(self, request, *args, **kwargs):
        filters = _report_request_filters(request)
        start_date = filters["start_date"]
        end_date = filters["end_date"]
        sales_by_shop = {
            row["shop_id"]: _money(row["profit"])
            for row in DailySale.objects.order_by()
            .filter(sale_date__range=(start_date, end_date))
            .values("shop_id")
            .annotate(profit=Sum("profit"))
        }
        expenses_by_shop = {
            row["shop_id"]: _money(row["amount"])
            for row in ShopExpense.objects.order_by()
            .filter(expense_date__range=(start_date, end_date))
            .values("shop_id")
            .annotate(amount=Sum("amount"))
        }

        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(["From", start_date.isoformat(), "To", end_date.isoformat()])
        writer.writerow(["Shop", "Profit"])
        total = Decimal("0.00")
        for shop in filters["shops"]:
            net = (
                sales_by_shop.get(shop.pk, Decimal("0.00"))
                - expenses_by_shop.get(shop.pk, Decimal("0.00"))
            )
            writer.writerow([shop.name, f"{net:.2f}"])
            total += net
        writer.writerow(["Shops", f"{total:.2f}"])

        response = HttpResponse(output.getvalue(), content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="profit_sheet_{start_date:%Y%m%d}_{end_date:%Y%m%d}.csv"'
        )
        return response


class ProductReportCSVView(OwnerRequiredMixin, View):
    """Stream the previewed daily sales and profits as CSV."""

    def get(self, request, *args, **kwargs):
        return _daily_sales_csv_response(_report_request_filters(request))


class AllShopsProfitWorkbookView(OwnerRequiredMixin, View):
    """Download the previewed daily sales and profits as an XLSX workbook."""

    def get(self, request, *args, **kwargs):
        return _daily_sales_workbook_response(_report_request_filters(request))


def _shop_report_data(shop):
    """Return per-day and per-product aggregates for one shop's report.

    Returns ``(day_rows, top_products, totals)``:

    * ``day_rows`` -- one row per trading day, newest first: profit, units,
      revenue, that day's expenses and net profit, plus the people who
      recorded something at the shop that day (``staff``).
    * ``top_products`` -- the shop's best sellers ordered by units sold.
    * ``totals`` -- the shop's all-time profit, units and revenue.
    """
    sales = DailySale.objects.filter(shop=shop).order_by()

    day_rows = list(
        sales.values("sale_date")
        .annotate(profit=Sum("profit"), units=Sum("units_sold"), revenue=Sum("total_revenue"))
        .order_by("-sale_date")
    )

    # Who was at work each day: everyone who recorded a sale at the shop.
    # There is no attendance log, so the recorder on each row is the proxy.
    staff_by_day = {}
    for person in sales.values(
        "sale_date",
        "recorded_by__first_name",
        "recorded_by__last_name",
        "recorded_by__username",
    ).distinct():
        staff_by_day.setdefault(person["sale_date"], set()).add(
            _display_name(
                person["recorded_by__first_name"],
                person["recorded_by__last_name"],
                person["recorded_by__username"],
            )
        )

    expenses_by_day = {
        row["expense_date"]: _money(row["total"])
        for row in ShopExpense.objects.filter(shop=shop)
        .order_by()
        .values("expense_date")
        .annotate(total=Sum("amount"))
    }
    for row in day_rows:
        row["profit"] = _money(row["profit"])
        row["units"] = _money(row["units"])
        row["revenue"] = _money(row["revenue"])
        row["expenses"] = expenses_by_day.get(row["sale_date"], Decimal("0.00"))
        row["net"] = (row["profit"] - row["expenses"]).quantize(Decimal("0.01"))
        row["staff"] = ", ".join(sorted(staff_by_day.get(row["sale_date"], ())))

    top_products = list(
        sales.values("product_id", "product__name", "product__category")
        .annotate(
            units=Sum("units_sold"),
            revenue=Sum("total_revenue"),
            profit=Sum("profit"),
        )
        .order_by("-units")[:SHOP_TOP_PRODUCTS]
    )
    for row in top_products:
        row["units"] = _money(row["units"])
        row["revenue"] = _money(row["revenue"])
        row["profit"] = _money(row["profit"])

    totals = {
        "profit": sum((row["profit"] for row in day_rows), Decimal("0.00")).quantize(
            Decimal("0.01")
        ),
        "units": sum((row["units"] for row in day_rows), Decimal("0.00")),
        "revenue": sum((row["revenue"] for row in day_rows), Decimal("0.00")),
    }
    return day_rows, top_products, totals


class ShopDetailView(OwnerRequiredMixin, DetailView):
    """One shop's full report: KPIs, a dated daily sheet, dated profits.

    Reached from the owner dashboard's shop cards. ``?date=YYYY-MM-DD`` picks
    the day whose sheet is shown (today by default); that day's products,
    staff, expenses and cash figures are all scoped to it. The page also
    carries an in-shop comparison: ``?compare=<pk>&compare=<pk>`` (up to four
    products the owner picks) shows those products side by side -- all-time
    totals plus a daily profit chart -- within this shop only.
    """

    model = Shop
    template_name = "tracker/shop_detail.html"
    context_object_name = "shop"

    #: Upper bound on products the in-shop comparison accepts.
    MAX_COMPARE = 5

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        shop = self.object
        today = timezone.localdate()
        week_start = today - timedelta(days=OWNER_TREND_DAYS - 1)
        sales = _shop_sales(shop)

        context["today"] = today
        context["week_start"] = week_start

        today_row = sales.filter(sale_date=today).aggregate(
            profit=Sum("profit"), units=Sum("units_sold"), revenue=Sum("total_revenue")
        )
        context["today_profit"] = (_money(today_row["profit"]) - ShopExpense.total_for_day(shop, today)).quantize(Decimal("0.01"))
        context["today_units"] = _money(today_row["units"])
        context["today_revenue"] = _money(today_row["revenue"])

        week_row = sales.filter(sale_date__gte=week_start).aggregate(
            profit=Sum("profit"), units=Sum("units_sold"), revenue=Sum("total_revenue")
        )
        week_expenses = _money(ShopExpense.objects.filter(shop=shop, expense_date__gte=week_start).aggregate(amount=Sum("amount"))["amount"])
        context["week_profit"] = (_money(week_row["profit"]) - week_expenses).quantize(Decimal("0.01"))
        context["week_units"] = _money(week_row["units"])
        context["week_revenue"] = _money(week_row["revenue"])

        day_rows, top_products, totals = _shop_report_data(shop)
        all_time_expenses = _money(ShopExpense.objects.filter(shop=shop).aggregate(amount=Sum("amount"))["amount"])
        context["total_profit"] = (totals["profit"] - all_time_expenses).quantize(Decimal("0.01"))
        context["total_units"] = totals["units"]
        context["total_revenue"] = totals["revenue"]
        context["top_products"] = top_products
        context["day_count"] = len(day_rows)

        # Dated profit table, paginated so years of history stay usable.
        paginator = Paginator(day_rows, SHOP_DETAIL_PAGE_SIZE)
        page_number = self.request.GET.get("page", 1)
        page = paginator.get_page(page_number)
        context["page_obj"] = page
        context["day_rows"] = page.object_list
        context["is_paginated"] = paginator.num_pages > 1

        # --- The shop's daily sheet for one date (today unless ?date= given) ---
        selected_date = _parse_date(self.request.GET.get("date")) or today
        day_sales = list(sales.filter(sale_date=selected_date).select_related("product"))
        rank = price_list_rank()
        day_sales.sort(
            key=lambda sale: (
                rank.get((sale.product.name, sale.product.category), len(rank)),
                sale.product.name,
            )
        )
        day_totals = sales.filter(sale_date=selected_date).aggregate(
            units=Sum("units_sold"), revenue=Sum("total_revenue"), profit=Sum("profit")
        )
        context["selected_date"] = selected_date
        context["is_today"] = selected_date == today
        context["day_sales"] = day_sales
        context["day_totals"] = {
            "units": _money(day_totals["units"]),
            "revenue": _money(day_totals["revenue"]),
            "profit": _money(day_totals["profit"]),
        }
        context["prev_date"] = selected_date - timedelta(days=1)
        context["next_date"] = (
            selected_date + timedelta(days=1) if selected_date < today else None
        )

        # The shop's price card feeds the comparison picker.
        context["shop_products"] = list(
            ShopProduct.objects.filter(shop=shop, is_active=True)
            .select_related("product")
            .order_by("product__name", "product__category")
        )

        # --- In-shop product comparison (up to 5 products, on one chosen day) ---
        compare_date = _parse_date(self.request.GET.get("compare_date")) or today
        context["compare_date"] = compare_date
        compare_ids = []
        for raw in self.request.GET.getlist("compare"):
            try:
                compare_ids.append(int(raw))
            except ValueError:
                continue
        compare_ids = compare_ids[: self.MAX_COMPARE]
        context["max_compare"] = self.MAX_COMPARE
        context["compare_ids"] = compare_ids

        if compare_ids:
            available = {sp.product_id for sp in context["shop_products"]}
            compare_ids = [pk for pk in compare_ids if pk in available]
            context["compare_ids"] = compare_ids
        if compare_ids:
            # Figures are for the chosen day, not all time, so the owner can
            # compare products on today or any past date.
            compare_rows = list(
                sales.filter(product_id__in=compare_ids, sale_date=compare_date)
                .values("product_id", "product__name", "product__category")
                .annotate(
                    units=Sum("units_sold"),
                    revenue=Sum("total_revenue"),
                    profit=Sum("profit"),
                )
            )
            by_id = {row["product_id"]: row for row in compare_rows}

            chart_start = compare_date - timedelta(days=OWNER_CHART_DAYS - 1)
            chart_days = [chart_start + timedelta(days=i) for i in range(OWNER_CHART_DAYS)]
            per_day = {
                (row["product_id"], row["sale_date"]): _money(row["profit"])
                for row in sales.filter(
                    product_id__in=compare_ids,
                    sale_date__gte=chart_start,
                    sale_date__lte=compare_date,
                )
                .values("product_id", "sale_date")
                .annotate(profit=Sum("profit"))
            }

            # Look up the product's name/category from the shop's price card, so
            # a date with no sales still lists the product with zero figures.
            name_by_id = {
                sp.product_id: (sp.product.name, sp.product.category)
                for sp in context["shop_products"]
            }
            products = []
            for pk in compare_ids:
                row = by_id.get(pk, {})
                name, category = name_by_id.get(pk, ("", ""))
                products.append(
                    {
                        "product_id": pk,
                        "name": name,
                        "category": category,
                        "units": _money(row.get("units")),
                        "revenue": _money(row.get("revenue")),
                        "profit": _money(row.get("profit")),
                    }
                )
            context["comparison_data"] = products
            context["comparison_chart"] = {
                "labels": [day.strftime("%d %b") for day in chart_days],
                "datasets": [
                    {
                        "label": (
                            f"{p['name']} · {p['category']}" if p["category"] else p["name"]
                        ),
                        "data": [
                            float(per_day.get((p["product_id"], day), Decimal("0.00")))
                            for day in chart_days
                        ],
                    }
                    for p in products
                ],
            }
        else:
            context["comparison_data"] = []
            context["comparison_chart"] = None

        # --- The cash sheet for the selected day: M-Pesa, bills, balance ---
        cash_record = ShopDailyCash.objects.filter(
            shop=shop, cash_date=selected_date
        ).first()
        day_expenses = list(
            ShopExpense.objects.filter(shop=shop, expense_date=selected_date).order_by(
                "created_at"
            )
        )
        expense_today = sum(
            (expense.amount for expense in day_expenses), Decimal("0.00")
        )
        mpesa = cash_record.mpesa if cash_record else Decimal("0.00")
        bill_out = cash_record.bill_out if cash_record else Decimal("0.00")
        bill_paid = cash_record.bill_paid if cash_record else Decimal("0.00")

        # Total sales come from the products recorded on the sheet that day. The
        # M-Pesa figure splits off its share, the rest is cash, and the day's
        # expenses and bills come out of what is left.
        total_sales = context["day_totals"]["revenue"]
        cash = total_sales - mpesa
        context["cash_form"] = ShopDailyCashForm(instance=cash_record)
        context["today_expenses"] = day_expenses
        context["today_bill_outs"] = list(
            ShopBillOut.objects.filter(shop=shop, bill_date=selected_date).order_by(
                "created_at", "pk"
            )
        )
        selected_day_net_profit = (context["day_totals"]["profit"] - expense_today).quantize(Decimal("0.01"))
        context["daily_cards"] = {
            "sales": total_sales,
            "expenses": expense_today,
            "profit": selected_day_net_profit,
        }
        context["today_profit"] = selected_day_net_profit
        context["today_units"] = context["day_totals"]["units"]
        context["today_revenue"] = total_sales
        context["cash_summary"] = {
            "total_sales": total_sales,
            "mpesa": mpesa,
            "cash": cash,
            "expenses": expense_today,
            "bill_out": bill_out,
            "bill_paid": bill_paid,
            "balance": (cash + bill_paid - expense_today - bill_out).quantize(
                Decimal("0.01")
            ),
        }

        context["csv_export_url"] = reverse("shop_report_csv", args=[shop.pk])
        context["pricing_url"] = f"{reverse('shop_pricing')}?shop={shop.pk}"
        return context

    def post(self, request, *args, **kwargs):
        """Save the M-Pesa and bill figures for the named day (today if none)."""
        self.object = self.get_object()
        day = _parse_date(request.POST.get("date")) or timezone.localdate()
        form = ShopDailyCashForm(request.POST)
        if form.is_valid():
            bill_out_amount = form.cleaned_data["bill_out"] or Decimal("0.00")
            ShopDailyCash.objects.update_or_create(
                shop=self.object,
                cash_date=day,
                defaults={
                    "mpesa": form.cleaned_data["mpesa"] or Decimal("0.00"),
                    "bill_out": bill_out_amount,
                    "bill_paid": form.cleaned_data["bill_paid"] or Decimal("0.00"),
                    "recorded_by": request.user,
                },
            )
            ShopBillOut.objects.filter(shop=self.object, bill_date=day).delete()
            if bill_out_amount > 0:
                ShopBillOut.objects.create(
                    shop=self.object,
                    bill_date=day,
                    description="Bill out",
                    amount=bill_out_amount,
                    recorded_by=request.user,
                )
            messages.success(
                request, f"Cash sheet saved for {self.object.name} on {day}."
            )
        else:
            errors = " ".join(
                f"{field}: {error}"
                for field, field_errors in form.errors.items()
                for error in field_errors
            )
            messages.error(request, f"Cash sheet not saved. {errors}")
        return redirect(
            f"{reverse('shop_detail', args=[self.object.pk])}?date={day.isoformat()}"
        )


class ShopReportCSVView(OwnerRequiredMixin, View):
    """Download one shop's dated profit report and product totals as CSV."""

    def get(self, request, pk=None, *args, **kwargs):
        shop_pk = kwargs.get("shop_pk", pk)
        if shop_pk is None:
            raise Http404("Shop not found.")
        shop = get_object_or_404(Shop, pk=shop_pk)
        day_rows, top_products, totals = _shop_report_data(shop)

        output = StringIO()
        writer = csv.writer(output)
        writer.writerow([f"{shop.name} — profit report"])
        writer.writerow(["Section", "Product", "Category", "Date", "Units", "Revenue", "Profit"])
        for row in top_products:
            writer.writerow(
                [
                    "Most sold",
                    row["product__name"],
                    row["product__category"],
                    "",
                    f"{row['units']:.2f}",
                    f"{row['revenue']:.2f}",
                    f"{row['profit']:.2f}",
                ]
            )
        for row in day_rows:
            writer.writerow(
                [
                    "Daily totals",
                    "",
                    "",
                    row["sale_date"],
                    f"{row['units']:.2f}",
                    f"{row['revenue']:.2f}",
                    f"{row['profit']:.2f}",
                ]
            )
        writer.writerow(
            ["Shop totals", "", "", "", f"{totals['units']:.2f}",
             f"{totals['revenue']:.2f}", f"{totals['profit']:.2f}"]
        )

        response = HttpResponse(output.getvalue(), content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="shop_report_{shop.name.lower().replace(" ", "_")}.csv"'
        )
        return response


# ---------------------------------------------------------------------------
# PWA: manifest, service worker, icons
# ---------------------------------------------------------------------------
