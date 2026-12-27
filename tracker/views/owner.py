"""Owner-only views: dashboard, orders, worker profiles and notifications."""

from datetime import timedelta
from decimal import Decimal
from django.contrib import messages
from django.db.models import (
    Count,
    Max,
    ProtectedError,
    Q,
    Sum,
    Window,
)
from django.http import JsonResponse
from django.shortcuts import (
    get_object_or_404,
    redirect,
    render,
)
from django.urls import reverse
from django.utils import timezone
from django.views.generic import (
    TemplateView,
    View,
)

from ..forms import (
    ManagerShortForm,
    WorkerProfileForm,
)
from ..mixins import OwnerRequiredMixin
from ..models import (
    CustomUser,
    DAILY_MANAGER_SALARY,
    DailySale,
    MAX_DAILY_SHORT_DEDUCTION,
    ManagerSalaryRecord,
    ManagerShort,
    OwnerNotification,
    Shop,
    ShopDailyCash,
    ShopExpense,
)

from .alerts import (
    _low_stock_orders,
    _opening_stock_alerts,
)
from .helpers import (
    ORDER_MAX_BALANCE,
    ORDER_MIN_BALANCE,
    OWNER_STOCK_ALERTS,
    OWNER_TREND_DAYS,
    _attach_worker_short_balances,
    _manager_short_balance,
    _money,
    _parse_date,
    _sync_shop_manager,
    _worker_directory,
)


class OwnerDashboardView(OwnerRequiredMixin, TemplateView):
    """Cross-shop performance for the owner: totals, per-shop profit, 7-day trend.

    :class:`~tracker.mixins.OwnerRequiredMixin` already applies
    ``LoginRequiredMixin``, so anonymous users are sent to the login page and
    managers get a 403.
    """

    template_name = "tracker/owner_dashboard.html"

    def get_context_data(self, **kwargs):
        """Aggregate profit and units for all shops and the last 7 days."""
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        window_start = today - timedelta(days=OWNER_TREND_DAYS - 1)
        days = [window_start + timedelta(days=i) for i in range(OWNER_TREND_DAYS)]

        sales = DailySale.objects.select_related("product", "shop")
        shops = list(Shop.objects.all())
        context["shops"] = shops
        worker_rows, unassigned_workers = _worker_directory(shops)
        context["worker_rows"] = worker_rows
        context["unassigned_workers"] = unassigned_workers

        # Per-shop profit, units and amount sold, one row per shop (zero-sold shops included).
        per_shop = {
            row["shop"]: row
            for row in sales.values("shop")
            .annotate(
                profit=Sum("profit"), units=Sum("units_sold"), revenue=Sum("total_revenue")
            )
        }
        expense_totals = {
            row["shop_id"]: _money(row["amount"])
            for row in ShopExpense.objects.values("shop_id").annotate(amount=Sum("amount"))
        }
        # One 7-day trend query feeds the 7-day table and each shop's
        trend_map = {}
        for row in (
            sales.filter(sale_date__gte=window_start)
            .values("sale_date", "shop")
            .annotate(profit=Sum("profit"))
        ):
            trend_map.setdefault(row["sale_date"], {})[row["shop"]] = _money(
                row["profit"]
            )
        for row in (
            ShopExpense.objects.filter(expense_date__gte=window_start)
            .values("expense_date", "shop_id")
            .annotate(amount=Sum("amount"))
        ):
            day_map = trend_map.setdefault(row["expense_date"], {})
            day_map[row["shop_id"]] = (
                _money(day_map.get(row["shop_id"])) - _money(row["amount"])
            ).quantize(Decimal("0.01"))

        shop_rows = []
        for shop in shops:
            row = per_shop.get(shop.pk, {})
            gross_profit = _money(row.get("profit"))
            today_profit = trend_map.get(today, {}).get(
                shop.pk, Decimal("0.00")
            )
            week_profit = sum(
                (
                    trend_map.get(day, {}).get(shop.pk, Decimal("0.00"))
                    for day in days
                ),
                Decimal("0.00"),
            ).quantize(Decimal("0.01"))
            shop_rows.append(
                {
                    "shop": shop,
                    "profit": (gross_profit - expense_totals.get(shop.pk, Decimal("0.00"))).quantize(Decimal("0.01")),
                    "units": _money(row.get("units")),
                    "revenue": _money(row.get("revenue")),
                    "today_profit": today_profit,
                    "week_profit": week_profit,
                }
            )
        shop_rows.sort(key=lambda r: r["profit"], reverse=True)
        context["shop_rows"] = shop_rows

        # Cells are built in `shops` order so they line up with the table
        # header, which is rendered from the same list.
        trend_rows = []
        for day in days:
            cells = trend_map.get(day, {})
            values = [cells.get(shop.pk, Decimal("0.00")) for shop in shops]
            trend_rows.append(
                {
                    "date": day,
                    "cells": values,
                    "day_total": sum(values, Decimal("0.00")),
                    "is_today": day == today,
                }
            )
        context["trend_rows"] = trend_rows
        context["stock_alerts"] = _opening_stock_alerts(limit=OWNER_STOCK_ALERTS)
        context["stock_alert_count"] = len(context["stock_alerts"])
        alert_shop_ids = {alert["shop"].pk for alert in context["stock_alerts"]}
        context["today"] = today

        # "Latest trading day" snapshot across shops: use each shop's most
        # recent sale date, then fetch every shop's snapshot in three queries
        # instead of three queries per shop.
        sale_dates = list(
            sales.values_list("sale_date", flat=True)
            .distinct()
            .order_by("-sale_date")
        )
        selected_sales_date = _parse_date(self.request.GET.get("sales_date"))
        if selected_sales_date is not None:
            latest_by_shop = {
                shop_id: selected_sales_date
                for shop_id in sales.filter(sale_date=selected_sales_date)
                .values_list("shop_id", flat=True)
                .distinct()
            }
            latest_day_label = selected_sales_date
        else:
            latest_by_shop = {
                row["shop_id"]: row["latest"]
                for row in sales.values("shop_id").annotate(latest=Max("sale_date"))
            }
            latest_day_label = max(latest_by_shop.values(), default=None)
        latest_sale_aggs = {}
        latest_expense_aggs = {}
        latest_cash_rows = {}
        if latest_by_shop:
            sale_filter = Q()
            expense_filter = Q()
            cash_filter = Q()
            for shop_id, latest in latest_by_shop.items():
                sale_filter |= Q(shop_id=shop_id, sale_date=latest)
                expense_filter |= Q(shop_id=shop_id, expense_date=latest)
                cash_filter |= Q(shop_id=shop_id, cash_date=latest)
            latest_sale_aggs = {
                (row["shop_id"], row["sale_date"]): row
                for row in sales.filter(sale_filter)
                .values("shop_id", "sale_date")
                .annotate(
                    revenue=Sum("total_revenue"),
                    profit=Sum("profit"),
                )
            }
            latest_expense_aggs = {
                (row["shop_id"], row["expense_date"]): _money(row["amount"])
                for row in ShopExpense.objects.filter(expense_filter)
                .values("shop_id", "expense_date")
                .annotate(amount=Sum("amount"))
            }
            latest_cash_rows = {
                (row.shop_id, row.cash_date): row
                for row in ShopDailyCash.objects.filter(cash_filter)
            }
        latest_rows = []
        snapshot_totals = {
            "sales": Decimal("0.00"),
            "profit": Decimal("0.00"),
            "expenses": Decimal("0.00"),
            "mpesa": Decimal("0.00"),
            "cash": Decimal("0.00"),
            "balance": Decimal("0.00"),
        }
        for shop in shops:
            latest = latest_by_shop.get(shop.pk)
            if latest is None:
                continue
            day_agg = latest_sale_aggs.get((shop.pk, latest), {})
            revenue = _money(day_agg.get("revenue"))
            profit = _money(day_agg.get("profit"))
            expenses = latest_expense_aggs.get((shop.pk, latest), Decimal("0.00"))
            cash_row = latest_cash_rows.get((shop.pk, latest))
            mpesa = _money(cash_row.mpesa) if cash_row else Decimal("0.00")
            bill_out = _money(cash_row.bill_out) if cash_row else Decimal("0.00")
            bill_paid = _money(cash_row.bill_paid) if cash_row else Decimal("0.00")
            cash = (revenue - mpesa).quantize(Decimal("0.01"))
            balance = (cash + bill_paid - expenses - bill_out).quantize(Decimal("0.01"))
            net_profit = (profit - expenses).quantize(Decimal("0.01"))
            problem_reasons = []
            if shop.pk in alert_shop_ids:
                problem_reasons.append("stock count alert")
            if net_profit < 0:
                problem_reasons.append("negative profit")
            if balance < 0:
                problem_reasons.append("negative balance")
            latest_rows.append(
                {
                    "shop": shop,
                    "date": latest,
                    "sales": revenue,
                    "profit": net_profit,
                    "expenses": expenses,
                    "mpesa": mpesa,
                    "cash": cash,
                    "balance": balance,
                    "deposit_message": (cash_row.deposit_message if cash_row else "").strip(),
                    "after_business_message": (
                        cash_row.after_business_message if cash_row else ""
                    ).strip(),
                    "problem": bool(problem_reasons),
                    "problem_reason": ", ".join(problem_reasons),
                }
            )
            snapshot_totals["sales"] += revenue
            snapshot_totals["profit"] += net_profit
            snapshot_totals["expenses"] += expenses
            snapshot_totals["mpesa"] += mpesa
            snapshot_totals["cash"] += cash
            snapshot_totals["balance"] += balance
        context["latest_day_rows"] = latest_rows
        context["latest_day_totals"] = snapshot_totals
        context["latest_day_label"] = latest_day_label
        if latest_day_label and sale_dates:
            older_sale_date = next(
                (day for day in sale_dates if day < latest_day_label), None
            )
            newer_sale_date = next(
                (day for day in sale_dates if day > latest_day_label), None
            )
        else:
            older_sale_date = None
            newer_sale_date = None
        context["latest_day_older"] = older_sale_date
        context["latest_day_newer"] = newer_sale_date
        context["latest_day_min"] = sale_dates[-1] if sale_dates else None
        context["latest_day_max"] = sale_dates[0] if sale_dates else None

        message_dates = list(
            ShopDailyCash.objects.exclude(
                deposit_message="", after_business_message=""
            )
            .values_list("cash_date", flat=True)
            .distinct()
            .order_by("-cash_date")
        )
        selected_message_date = _parse_date(self.request.GET.get("messages_date"))
        if selected_message_date is None and message_dates:
            selected_message_date = message_dates[0]
        if selected_message_date and message_dates:
            deposits = list(
                ShopDailyCash.objects.filter(cash_date=selected_message_date)
                .exclude(deposit_message="", after_business_message="")
                .select_related("shop", "recorded_by")
                .order_by("shop__name")
            )
            older_message_date = next(
                (day for day in message_dates if day < selected_message_date), None
            )
            newer_message_date = next(
                (day for day in message_dates if day > selected_message_date), None
            )
        else:
            deposits = []
            older_message_date = None
            newer_message_date = None
        context["recent_deposits"] = deposits
        context["message_dates"] = message_dates
        context["latest_message_date"] = message_dates[0] if message_dates else None
        context["oldest_message_date"] = message_dates[-1] if message_dates else None
        context["selected_message_date"] = selected_message_date
        context["older_message_date"] = older_message_date
        context["newer_message_date"] = newer_message_date

        given_out_today = []
        for sale in DailySale.objects.filter(sale_date=today).select_related(
            "shop", "product"
        ):
            lines = sale.movement_lines
            if (
                not lines
                and sale.additional_stock is not None
                and sale.additional_stock < 0
            ):
                lines = [
                    {
                        "quantity": sale.additional_stock,
                        "direction": "out",
                        "party": sale.stock_note,
                    }
                ]
            for line in lines:
                if line["direction"] == "out":
                    given_out_today.append(
                        {
                            "shop": sale.shop,
                            "product": sale.product,
                            "quantity": abs(line["quantity"]),
                            "party": line["party"] or sale.stock_note,
                        }
                    )
        context["given_out_today"] = given_out_today

        # Lifetime totals and the profit charts moved to the Product
        # Report page (see _all_time_summary in views/reports.py); the
        # dashboard keeps only today's snapshot, shop cards and the
        # 7-day table, so it loads fewer aggregates.
        return context


class OrderListView(OwnerRequiredMixin, TemplateView):
    """Owner-only re-order list for 250ml and 750ml products.

    Shows the latest recorded closing stock per shop and product, keeping only
    balances between 1 and 5 so the owner knows what each shop needs to buy.
    """

    template_name = "tracker/orders.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        groups = _low_stock_orders()
        context["order_groups"] = groups
        context["order_item_count"] = sum(group["count"] for group in groups)
        context["order_shop_count"] = len(groups)
        context["order_min_balance"] = ORDER_MIN_BALANCE
        context["order_max_balance"] = ORDER_MAX_BALANCE
        return context


class WorkerProfileView(OwnerRequiredMixin, TemplateView):
    """Owner-only directory for adding shop managers."""

    template_name = "tracker/worker_profiles.html"

    def _selected_shop(self):
        raw = self.request.GET.get("shop")
        if not raw:
            return None
        try:
            return Shop.objects.get(pk=raw)
        except (Shop.DoesNotExist, TypeError, ValueError):
            return None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        worker_rows, unassigned_workers = _worker_directory()
        workers = [
            worker
            for row in worker_rows
            for worker in row["workers"]
        ] + unassigned_workers
        _attach_worker_short_balances(workers)
        selected_shop = self._selected_shop()
        initial = {"assigned_shop": selected_shop.pk} if selected_shop else None
        context["worker_rows"] = worker_rows
        context["unassigned_workers"] = unassigned_workers
        context["selected_shop"] = selected_shop
        context.setdefault("form", WorkerProfileForm(initial=initial))
        return context

    def post(self, request, *args, **kwargs):
        form = WorkerProfileForm(request.POST)
        if form.is_valid():
            worker = form.save()
            _sync_shop_manager(worker.assigned_shop)
            messages.success(
                request,
                f"Added {worker.get_full_name() or worker.username} "
                f"to {worker.assigned_shop.name}.",
            )
            return redirect("worker_profiles")
        return self.render_to_response(self.get_context_data(form=form))


class WorkerProfileUpdateView(OwnerRequiredMixin, TemplateView):
    """Owner-only editor for one existing shop manager."""

    template_name = "tracker/worker_profile_form.html"

    def get_worker(self):
        return get_object_or_404(
            CustomUser, pk=self.kwargs["pk"], role=CustomUser.Role.MANAGER
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        worker = kwargs.get("worker") or self.get_worker()
        context["worker"] = worker
        context.setdefault("form", WorkerProfileForm(instance=worker))
        context.setdefault(
            "short_form",
            ManagerShortForm(initial={"short_date": timezone.localdate()}),
        )
        context["shorts"] = ManagerShort.objects.filter(manager=worker).order_by(
            "-short_date", "-created_at"
        )[:20]
        context["salary_records"] = ManagerSalaryRecord.objects.filter(
            manager=worker
        ).order_by("-salary_date", "-created_at")[:20]
        context["short_balance"] = _manager_short_balance(worker)
        context["daily_salary"] = DAILY_MANAGER_SALARY
        context["max_short_deduction"] = MAX_DAILY_SHORT_DEDUCTION
        return context

    def post(self, request, *args, **kwargs):
        worker = self.get_worker()
        old_shop = worker.assigned_shop
        form = WorkerProfileForm(request.POST, instance=worker)
        if form.is_valid():
            worker = form.save()
            _sync_shop_manager(old_shop)
            _sync_shop_manager(worker.assigned_shop)
            messages.success(
                request,
                f"Saved {worker.get_full_name() or worker.username}'s profile.",
            )
            return redirect("worker_profiles")
        return self.render_to_response(
            self.get_context_data(form=form, worker=worker)
        )


class ManagerShortCreateView(OwnerRequiredMixin, View):
    def post(self, request, pk, *args, **kwargs):
        worker = get_object_or_404(
            CustomUser, pk=pk, role=CustomUser.Role.MANAGER
        )
        form = ManagerShortForm(request.POST)
        if form.is_valid():
            if worker.assigned_shop_id is None:
                messages.error(
                    request,
                    "Assign a shop to this manager before recording a short.",
                )
                return redirect("worker_profile_edit", pk=worker.pk)
            short = form.save(commit=False)
            short.manager = worker
            short.shop = worker.assigned_shop
            short.recorded_by = request.user
            short.save()
            messages.success(
                request,
                f"Recorded a KSh {short.amount:,.2f} short for "
                f"{worker.get_full_name() or worker.username}.",
            )
            return redirect("worker_profile_edit", pk=worker.pk)
        context = WorkerProfileUpdateView(
            request=request,
            kwargs={"pk": worker.pk},
        ).get_context_data(short_form=form)
        return render(request, "tracker/worker_profile_form.html", context, status=400)


class ManagerShortDeleteView(OwnerRequiredMixin, View):
    def post(self, request, pk, short_pk, *args, **kwargs):
        short = get_object_or_404(
            ManagerShort, pk=short_pk, manager_id=pk
        )
        label = short.manager.get_full_name() or short.manager.username
        short.delete()
        messages.success(request, f"Deleted the short entry for {label}.")
        return redirect("worker_profile_edit", pk=pk)


class WorkerProfileDeleteView(OwnerRequiredMixin, View):
    """Delete a shop manager when no recorded activity still references them."""

    def post(self, request, *args, **kwargs):
        worker = get_object_or_404(
            CustomUser, pk=kwargs["pk"], role=CustomUser.Role.MANAGER
        )
        label = worker.get_full_name() or worker.username
        old_shop = worker.assigned_shop
        try:
            worker.delete()
        except ProtectedError:
            messages.error(
                request,
                f"Could not delete {label}: sales, expenses or stock entries are "
                "linked to this account. Deactivate them instead.",
            )
        else:
            _sync_shop_manager(old_shop)
            messages.success(request, f"Deleted {label}'s profile.")
        return redirect("worker_profiles")


class OwnerNotificationsReadView(OwnerRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        OwnerNotification.objects.filter(is_read=False).update(is_read=True)
        messages.success(request, "Notifications marked as read.")
        return redirect(request.POST.get("next") or reverse("owner_dashboard"))


class OwnerNotificationsCountView(OwnerRequiredMixin, View):
    def get(self, request, *args, **kwargs):
        latest = (
            OwnerNotification.objects.filter(is_read=False)
            .annotate(unread_total=Window(expression=Count("pk")))
            .order_by("-created_at", "-pk")
            .values(
                "id",
                "title",
                "message",
                "url",
                "unread_total",
            )
            .first()
        )
        return JsonResponse(
            {
                "unread": latest["unread_total"] if latest else 0,
                "latest_id": latest["id"] if latest else None,
                "latest_title": latest["title"] if latest else "",
                "latest_message": latest["message"] if latest else "",
                "latest_url": latest["url"] if latest else "",
            }
        )
