"""Owner stock alerts: opening-stock mismatches, dismissals and re-orders."""

from datetime import timedelta
from decimal import Decimal
from django.contrib import messages
from django.db.models import Q
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.generic import (
    TemplateView,
    View,
)

from ..mixins import OwnerRequiredMixin
from ..models import (
    DailySale,
    DismissedStockAlert,
    SheetEditRequest,
    Shop,
)

from .helpers import (
    ORDER_CATEGORIES,
    ORDER_MAX_BALANCE,
    ORDER_MIN_BALANCE,
    OWNER_STOCK_ALERTS,
    OWNER_STOCK_ALERT_DAYS,
    _latest_sale_rows,
)


def _opening_stock_alerts(days_back=OWNER_STOCK_ALERT_DAYS, include_dismissed=False, limit=OWNER_STOCK_ALERTS):
    """Return stock rows whose opening count differs from the last closing.

    The daily sheet pre-fills opening stock from the previous closing stock, so
    a typed opening that differs is either a recount or a typing mistake. The
    owner should see both, with the numbers side by side, because the sheet
    derives units sold from the opening count.
    """
    today = timezone.localdate()
    start = today - timedelta(days=days_back - 1)
    dismissed = set()
    if not include_dismissed:
        dismissed = set(
            DismissedStockAlert.objects.filter(sale_date__gte=start).values_list(
                "shop_id", "product_id", "sale_date", "previous_date", "opening_stock", "previous_closing_stock"
            )
        )
    previous = {}
    prior_rows = _latest_sale_rows(
        {"total_stock__isnull": False, "sale_date__lt": start}
    ).values_list("shop_id", "product_id", "closing_stock", "sale_date")
    for shop_id, product_id, closing, previous_date in prior_rows:
        previous[(shop_id, product_id)] = (closing, previous_date)

    alerts = []
    rows = (
        DailySale.objects.filter(
            total_stock__isnull=False,
            sale_date__gte=start,
        )
        .select_related("shop", "product")
        .order_by("shop_id", "product_id", "sale_date", "pk")
    )
    for sale in rows:
        key = (sale.shop_id, sale.product_id)
        last = previous.get(key)
        if (
            last is not None
            and sale.sale_date >= start
            and sale.opening_stock != last[0]
        ):
            ident = (
                sale.shop_id,
                sale.product_id,
                sale.sale_date,
                last[1],
                sale.opening_stock,
                last[0],
            )
            if ident not in dismissed:
                alerts.append(
                    {
                        "shop": sale.shop,
                        "product": sale.product,
                        "date": sale.sale_date,
                        "opening": sale.opening_stock,
                        "previous": last[0],
                        "previous_date": last[1],
                    }
                )
        previous[key] = (sale.closing_stock, sale.sale_date)
    alerts.sort(key=lambda alert: (alert["date"], alert["shop"].name, alert["product"].name), reverse=True)
    return alerts if limit is None else alerts[:limit]


def _low_stock_orders():
    """Return per-shop 250ml/750ml items whose latest balance is 1 to 5.

    The balance is the closing stock from the most recent daily stock entry,
    so the owner can see at a glance what each shop needs to buy next.
    """
    category_filter = Q(product__category__iexact=ORDER_CATEGORIES[0])
    for category in ORDER_CATEGORIES[1:]:
        category_filter |= Q(product__category__iexact=category)

    latest = list(
        _latest_sale_rows(
            {"total_stock__isnull": False, "closing_stock__isnull": False}
        )
        .filter(
            category_filter,
            closing_stock__gte=ORDER_MIN_BALANCE,
            closing_stock__lte=ORDER_MAX_BALANCE,
        )
        .select_related("shop", "product")
        .order_by("shop_id", "product_id")
    )

    groups = {}
    for sale in latest:
        balance = sale.closing_stock
        if balance is None or not (ORDER_MIN_BALANCE <= balance <= ORDER_MAX_BALANCE):
            continue
        group = groups.setdefault(
            sale.shop_id,
            {"shop": sale.shop, "items": [], "sort_key": sale.shop.name.lower()},
        )
        group["items"].append({"product": sale.product})

    result = []
    for group in groups.values():
        group["items"].sort(
            key=lambda item: (
                item["product"].category.lower(),
                item["product"].name.lower(),
            )
        )
        group["count"] = len(group["items"])
        result.append(group)
    result.sort(key=lambda group: group["sort_key"])
    return result


class StockAlertsView(OwnerRequiredMixin, TemplateView):
    template_name = "tracker/stock_alerts.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        selected_shop = None
        try:
            selected_shop_id = int(self.request.GET.get("shop"))
        except (TypeError, ValueError):
            selected_shop_id = None
        if selected_shop_id:
            selected_shop = Shop.objects.filter(pk=selected_shop_id).first()
        alerts = _opening_stock_alerts(limit=500)
        if selected_shop_id:
            alerts = [alert for alert in alerts if alert["shop"].pk == selected_shop_id]
        grouped = {}
        for alert in alerts:
            shop = alert["shop"]
            grouped.setdefault(shop.pk, {"shop": shop, "alerts": []})["alerts"].append(alert)
        context["alert_groups"] = sorted(grouped.values(), key=lambda g: g["shop"].name.lower())
        context["alert_count"] = len(alerts)
        context["selected_shop"] = selected_shop
        context["pending_sheet_requests"] = SheetEditRequest.objects.select_related(
            "shop", "requested_by", "previous_recorded_by"
        ).filter(status=SheetEditRequest.Status.PENDING)
        context["recent_sheet_requests"] = SheetEditRequest.objects.select_related(
            "shop", "requested_by", "previous_recorded_by", "reviewed_by"
        ).exclude(status=SheetEditRequest.Status.PENDING)[:30]
        return context


class DismissStockAlertView(OwnerRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        try:
            DismissedStockAlert.objects.get_or_create(
                shop_id=int(request.POST.get("shop_id")),
                product_id=int(request.POST.get("product_id")),
                sale_date=request.POST.get("sale_date"),
                previous_date=request.POST.get("previous_date"),
                opening_stock=Decimal(str(request.POST.get("opening_stock")).strip()),
                previous_closing_stock=Decimal(str(request.POST.get("previous_closing_stock")).strip()),
                defaults={"dismissed_by": request.user},
            )
            messages.success(request, "Alert dismissed.")
        except Exception:
            messages.error(request, "Could not dismiss that alert.")
        return redirect(request.POST.get("next") or reverse("stock_alerts"))


class DismissAllStockAlertsView(OwnerRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        try:
            selected_shop_id = int(request.POST.get("shop_id"))
        except (TypeError, ValueError):
            selected_shop_id = None
        alerts = _opening_stock_alerts(limit=None)
        if selected_shop_id:
            alerts = [alert for alert in alerts if alert["shop"].pk == selected_shop_id]
        records = [
            DismissedStockAlert(
                shop=alert["shop"],
                product=alert["product"],
                sale_date=alert["date"],
                previous_date=alert["previous_date"],
                opening_stock=alert["opening"],
                previous_closing_stock=alert["previous"],
                dismissed_by=request.user,
            )
            for alert in alerts
        ]
        if records:
            DismissedStockAlert.objects.bulk_create(records, ignore_conflicts=True)
            messages.success(
                request,
                f"{len(records)} stock alert{'' if len(records) == 1 else 's'} dismissed.",
            )
        else:
            messages.info(request, "There are no stock alerts to dismiss.")
        return redirect(request.POST.get("next") or reverse("stock_alerts"))
