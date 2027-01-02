"""Sheet views for the owner: profit sheet and edit-request reviews."""

from datetime import timedelta
from decimal import (
    Decimal,
    InvalidOperation,
)
from django.contrib import messages
from django.db import transaction
from django.db.models import Sum
from django.http import QueryDict
from django.shortcuts import (
    get_object_or_404,
    redirect,
)
from django.urls import reverse
from django.utils import timezone
from django.views.generic import (
    TemplateView,
    View,
)

from ..forms import (
    DailySalesSheetForm,
    ShopDailyCashForm,
)
from ..mixins import (
    ManagerShopAccessMixin,
    OwnerRequiredMixin,
)
from ..models import (
    DailySale,
    SheetEditRequest,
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

from .helpers import (
    _daily_sheet_openings,
    _input_value,
    _money,
    _parse_bill_out_input,
    _parse_date,
    _parse_money_input,
    _save_shop_daily_profit,
    _sync_manager_salary,
)


class ShopProfitSheetView(OwnerRequiredMixin, ManagerShopAccessMixin, TemplateView):

    """Record one shop's daily product quantities and expenses."""

    template_name = "tracker/shop_profit_sheet.html"

    def _selected_date(self, raw):
        return _parse_date(raw) or timezone.localdate()

    def _save_daily_profit(self, day, user, create=True):
        return _save_shop_daily_profit(self.shop, day, user, create=create)

    def _expense_range(self, start_raw, end_raw, fallback_day):
        start = _parse_date(start_raw) or fallback_day
        end = _parse_date(end_raw) or fallback_day
        if start > end:
            start, end = end, start
        if (end - start).days + 1 > self.MAX_EXPENSE_RANGE_DAYS:
            return start, end, []
        days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
        return start, end, days

    def _build_context(self, day, posted=None):
        posted = posted or {}
        expense_start = expense_end = day
        expense_dates = [day]
        cards = ShopProduct.objects.filter(
            shop=self.shop, is_active=True
        ).select_related("product").order_by("product__name", "product__category")
        # Every non-stock row for the day is prefilled, not only this sheet's
        # own entries: a legacy single sale for the same product and day would
        # otherwise stay on the books while the units typed here are added as a
        # second row.
        manual_sales = {
            sale.product_id: sale
            for sale in DailySale.objects.filter(
                shop=self.shop, sale_date=day, total_stock__isnull=True
            ).order_by("pk")
        }
        stock_products = set(
            DailySale.objects.filter(
                shop=self.shop, sale_date=day, total_stock__isnull=False
            ).values_list("product_id", flat=True)
        )
        rows = []
        for card in cards:
            entry = manual_sales.get(card.product_id)
            rows.append({
                "card": card,
                "entry": entry,
                "units": posted.get(f"units_{card.product_id}", _input_value(entry.units_sold if entry else None)),
                "stock_entry": card.product_id in stock_products,
            })

        product_order = price_list_rank()
        category_order = {}
        for name, category in price_list_order():
            if category and category not in category_order:
                category_order[category] = len(category_order)
        rows.sort(key=lambda row: (
            category_order.get(row["card"].product.category, len(category_order)),
            product_order.get(
                (row["card"].product.name, row["card"].product.category),
                len(product_order),
            ),
            row["card"].product.name.casefold(),
        ))

        category_groups = []
        for row in rows:
            category = row["card"].product.category or "Other / uncategorized"
            if not category_groups or category_groups[-1]["category"] != category:
                category_groups.append({"category": category, "rows": []})
            category_groups[-1]["rows"].append(row)

        sales_totals = DailySale.objects.filter(shop=self.shop, sale_date=day).aggregate(
            revenue=Sum("total_revenue"), cost=Sum("total_cost"), profit=Sum("profit"), units=Sum("units_sold")
        )
        expenses = list(ShopExpense.objects.filter(shop=self.shop, expense_date=day))
        expense_total = sum((expense.amount for expense in expenses), Decimal("0.00"))
        range_totals = {
            row["expense_date"]: _money(row["amount"])
            for row in ShopExpense.objects.filter(
                shop=self.shop, expense_date__range=(expense_start, expense_end)
            ).values("expense_date").annotate(amount=Sum("amount"))
        }
        range_gross_profits = {
            row["sale_date"]: _money(row["profit"])
            for row in DailySale.objects.filter(
                shop=self.shop, sale_date__range=(expense_start, expense_end)
            ).values("sale_date").annotate(profit=Sum("profit"))
        }
        saved_records = {
            record.profit_date: record
            for record in ShopDailyProfit.objects.filter(
                shop=self.shop, profit_date__range=(expense_start, expense_end)
            )
        }
        expense_range_rows = [
            self._expense_range_row(
                range_day, range_totals, range_gross_profits, saved_records, posted
            )
            for range_day in expense_dates
        ]
        saved_day = ShopDailyProfit.objects.filter(shop=self.shop, profit_date=day).first()
        gross_profit = _money(sales_totals["profit"])
        if saved_day is not None:
            gross_profit = saved_day.gross_profit
            expense_total = saved_day.expense_total
        return {
            "shop": self.shop,
            "selected_date": day.isoformat(),
            "rows": rows,
            "category_groups": category_groups,
            "expenses": expenses,
            "expense_start": expense_start.isoformat(),
            "expense_end": expense_end.isoformat(),
            "expense_range_rows": expense_range_rows,
            "expense_range_too_long": not expense_dates,
            "saved_daily_profit": saved_day,
            "expense_description": posted.get("description", ""),
            "expense_amount": posted.get("amount", ""),
            "day_revenue": saved_day.sales_revenue if saved_day else _money(sales_totals["revenue"]),
            "day_cost": saved_day.product_cost if saved_day else _money(sales_totals["cost"]),
            "day_units": _money(sales_totals["units"]),
            "gross_profit": gross_profit,
            "expense_total": expense_total,
            "net_profit": saved_day.net_profit if saved_day else gross_profit - expense_total,
            "has_products": bool(rows),
        }

    @staticmethod
    def _expense_range_row(day, range_totals, range_gross_profits, saved_records, posted):
        saved = saved_records.get(day)
        gross = saved.gross_profit if saved else range_gross_profits.get(day, Decimal("0.00"))
        expense_total = saved.expense_total if saved else range_totals.get(day, Decimal("0.00"))
        return {
            "date": day,
            "existing_total": expense_total,
            "amount": posted.get(f"expense_total_{day.isoformat()}", _input_value(expense_total)),
            "gross_profit": gross,
            "net_profit": saved.net_profit if saved else gross - expense_total,
            "calculated": saved is not None,
            "calculated_at": saved.calculated_at if saved else None,
        }

    def get(self, request, *args, **kwargs):
        day = self._selected_date(request.GET.get("date"))
        return self.render_to_response(self._build_context(day))

    def post(self, request, *args, **kwargs):
        day = self._selected_date(request.POST.get("date"))
        action = request.POST.get("action")
        redirect_url = f"{reverse('shop_profit_sheet', args=[self.shop.pk])}?date={day.isoformat()}"

        if action == "calculate_daily_profit":
            start = end = day
            dates = [day]
            errors = []

            entries = []
            for expense_day in dates:
                day_key = expense_day.isoformat()
                raw_amount = request.POST.get(f"expense_total_{day_key}", "").strip()
                if not raw_amount:
                    continue
                try:
                    amount = Decimal(raw_amount)
                except (InvalidOperation, TypeError, ValueError):
                    amount = None
                if (
                    amount is None
                    or not amount.is_finite()
                    or amount < 0
                    or amount > Decimal("999999999999.99")
                    or amount.as_tuple().exponent < -2
                ):
                    errors.append(f"Enter a valid non-negative expense total for {day_key}.")
                    continue
                entries.append((expense_day, amount))

            cards = list(ShopProduct.objects.filter(
                shop=self.shop, is_active=True
            ).select_related("product"))
            # Any non-stock row for the day is updated in place, so re-entering
            # units replaces the day's figure instead of adding a second row.
            existing_sales = {
                sale.product_id: sale
                for sale in DailySale.objects.filter(
                    shop=self.shop, sale_date=day, total_stock__isnull=True
                ).order_by("pk")
            }
            stock_products = set(
                DailySale.objects.filter(
                    shop=self.shop, sale_date=day, total_stock__isnull=False
                ).values_list("product_id", flat=True)
            )
            sales_updates = []
            sales_deletes = []
            for card in cards:
                raw_units = request.POST.get(f"units_{card.product_id}")
                if raw_units is None or not raw_units.strip():
                    continue
                try:
                    units = Decimal(raw_units.strip())
                except (InvalidOperation, TypeError, ValueError):
                    units = None
                if (
                    units is None
                    or not units.is_finite()
                    or units < 0
                    or units > Decimal("9999999999.99")
                    or units.as_tuple().exponent < -2
                ):
                    errors.append(f"Enter a valid non-negative quantity for {card.product}.")
                    continue
                if card.product_id in stock_products:
                    errors.append(f"{card.product} already has a stock-sheet entry for this date.")
                    continue
                previous = existing_sales.get(card.product_id)
                if units == 0:
                    if previous is not None:
                        sales_deletes.append(previous)
                    continue
                sales_updates.append((card, previous, units))

            if errors:
                context = self._build_context(day, request.POST)
                context["errors"] = errors
                return self.render_to_response(context, status=400)

            with transaction.atomic():
                for sale in sales_deletes:
                    sale.delete()
                for card, sale, units in sales_updates:
                    if sale is None:
                        sale = DailySale(
                            shop=self.shop,
                            product=card.product,
                            sale_date=day,
                            units_sold=units,
                            unit_cost_at_sale=card.cost_price,
                            unit_price_at_sale=card.selling_price,
                            is_profit_sheet_entry=True,
                            recorded_by=request.user,
                        )
                    else:
                        sale.units_sold = units
                        sale.is_profit_sheet_entry = True
                        sale.recorded_by = request.user
                    sale.save()

                for expense_day, amount in entries:
                    auto_total = _money(
                        ShopExpense.objects.filter(
                            shop=self.shop,
                            expense_date=expense_day,
                        ).exclude(source=ShopExpense.Source.MANUAL)
                        .aggregate(total=Sum("amount"))["total"]
                    )
                    manual_amount = max(amount - auto_total, Decimal("0.00"))
                    existing = list(
                        ShopExpense.objects.select_for_update()
                        .filter(
                            shop=self.shop,
                            expense_date=expense_day,
                            source=ShopExpense.Source.MANUAL,
                        )
                        .order_by("pk")
                    )
                    if existing:
                        existing[0].amount = manual_amount
                        existing[0].description = "Daily expenses"
                        existing[0].save(update_fields=["amount", "description"])
                        for extra in existing[1:]:
                            extra.amount = Decimal("0.00")
                            extra.save(update_fields=["amount"])
                    elif manual_amount > 0:
                        ShopExpense.objects.create(
                            shop=self.shop,
                            expense_date=expense_day,
                            description="Daily expenses",
                            amount=manual_amount,
                            source=ShopExpense.Source.MANUAL,
                            recorded_by=request.user,
                        )
                dates_to_calculate = set(dates)
                dates_to_calculate.add(day)
                for expense_day in dates_to_calculate:
                    self._save_daily_profit(expense_day, request.user)
            if dates:
                messages.success(request, f"Saved sales and calculated profit for {len(dates_to_calculate)} date(s).")
            else:
                messages.warning(request, "No valid dates were available to calculate profit.")
            return redirect(
                redirect_url
            )


        if action == "add_expense":
            description = request.POST.get("description", "").strip()
            try:
                amount = Decimal(request.POST.get("amount", "").strip())
            except (InvalidOperation, AttributeError):
                amount = None
            errors = []
            if not description:
                errors.append("Enter an expense description.")
            if (
                amount is None
                or not amount.is_finite()
                or amount <= 0
                or amount > Decimal("999999999999.99")
                or amount.as_tuple().exponent < -2
            ):
                errors.append("Enter an expense amount greater than zero with up to two decimal places.")
            if errors:
                context = self._build_context(day, request.POST)
                context["errors"] = errors
                return self.render_to_response(context, status=400)
            ShopExpense.objects.create(
                shop=self.shop,
                expense_date=day,
                description=description,
                amount=amount,
                source=ShopExpense.Source.MANUAL,
                recorded_by=request.user,
            )
            self._save_daily_profit(day, request.user)
            messages.success(request, "Expense added to this shop's profit sheet.")
            return redirect(redirect_url)

        if action == "delete_expense":
            try:
                expense_id = int(request.POST.get("expense_id", ""))
            except ValueError:
                expense_id = None
            if expense_id is not None:
                ShopExpense.objects.filter(
                    pk=expense_id,
                    shop=self.shop,
                    expense_date=day,
                    source=ShopExpense.Source.MANUAL,
                ).delete()
                self._save_daily_profit(day, request.user)
            messages.success(request, "Expense removed from this shop's profit sheet.")
            return redirect(redirect_url)

        cards = list(ShopProduct.objects.filter(
            shop=self.shop, is_active=True
        ).select_related("product"))
        # Any non-stock row for the day is updated in place, so re-entering
        # units replaces the day's figure instead of adding a second row.
        existing_sales = {
            sale.product_id: sale
            for sale in DailySale.objects.filter(
                shop=self.shop, sale_date=day, total_stock__isnull=True
            ).order_by("pk")
        }
        stock_products = set(
            DailySale.objects.filter(
                shop=self.shop, sale_date=day, total_stock__isnull=False
            ).values_list("product_id", flat=True)
        )
        updates = []
        deletes = []
        errors = []
        for card in cards:
            key = f"units_{card.product_id}"
            raw = request.POST.get(key)
            if raw is None:
                continue
            raw = raw.strip()
            previous = existing_sales.get(card.product_id)
            if raw == "":
                continue
            try:
                units = Decimal(raw)
            except InvalidOperation:
                errors.append(f"Enter a valid quantity for {card.product}.")
                continue
            if (
                not units.is_finite()
                or units < 0
                or units > Decimal("9999999999.99")
                or units.as_tuple().exponent < -2
            ):
                errors.append(f"Quantity for {card.product} must be non-negative with up to two decimal places.")
                continue
            if card.product_id in stock_products:
                errors.append(f"{card.product} already has a stock-sheet entry for this date.")
                continue
            if units == 0:
                if previous is not None:
                    deletes.append(previous)
                continue
            updates.append((card, previous, units))

        if errors:
            context = self._build_context(day, request.POST)
            context["errors"] = errors
            return self.render_to_response(context, status=400)

        with transaction.atomic():
            for sale in deletes:
                sale.delete()
            for card, sale, units in updates:
                if sale is None:
                    sale = DailySale(
                        shop=self.shop,
                        product=card.product,
                        sale_date=day,
                        units_sold=units,
                        unit_cost_at_sale=card.cost_price,
                        unit_price_at_sale=card.selling_price,
                        is_profit_sheet_entry=True,
                        recorded_by=request.user,
                    )
                else:
                    sale.units_sold = units
                    sale.is_profit_sheet_entry = True
                    sale.recorded_by = request.user
                sale.save()
            self._save_daily_profit(day, request.user, create=False)

        messages.success(request, "Product quantities saved. Profit totals include this shop's recorded expenses.")
        return redirect(redirect_url)


class ReviewSheetEditRequestView(OwnerRequiredMixin, View):
    def post(self, request, pk, decision, *args, **kwargs):
        req_obj = get_object_or_404(SheetEditRequest.objects.select_related("shop", "requested_by"), pk=pk)
        if req_obj.status != SheetEditRequest.Status.PENDING:
            messages.warning(request, "That request was already reviewed.")
            return redirect("stock_alerts")
        if decision == "approve":
            payload = req_obj.payload or {}
            post = QueryDict("", mutable=True)
            for k, vals in (payload.get("post") or {}).items():
                for v in vals:
                    post.appendlist(k, v)
            day = req_obj.sale_date
            form = DailySalesSheetForm(post, shop=req_obj.shop, openings=_daily_sheet_openings(req_obj.shop, day), day=day)
            cash_form = ShopDailyCashForm(post)
            (
                bill_out_items,
                bill_out_total,
                bill_out_errors,
                bill_out_list_posted,
            ) = _parse_bill_out_input(post)
            if (
                not form.is_valid()
                or not cash_form.is_valid()
                or bill_out_errors
            ):
                messages.error(request, "Could not apply the requested edit (data is no longer valid).")
                return redirect("stock_alerts")
            form.save(recorder=req_obj.requested_by)
            cash_obj, _ = ShopDailyCash.objects.get_or_create(
                shop=req_obj.shop, cash_date=day, defaults={"recorded_by": req_obj.requested_by}
            )
            cash_data = cash_form.cleaned_data
            bill_out_amount = (
                bill_out_total if bill_out_total is not None else Decimal("0.00")
            )
            cash_obj.mpesa = cash_data.get("mpesa") or Decimal("0.00")
            cash_obj.bill_out = bill_out_amount
            cash_obj.bill_paid = cash_data.get("bill_paid") or Decimal("0.00")
            cash_obj.deposit_message = (cash_data.get("deposit_message") or "").strip()
            cash_obj.recorded_by = req_obj.requested_by
            cash_obj.save()
            if bill_out_list_posted:
                ShopBillOut.objects.filter(shop=req_obj.shop, bill_date=day).delete()
                if bill_out_items:
                    ShopBillOut.objects.bulk_create(
                        [
                            ShopBillOut(
                                shop=req_obj.shop,
                                bill_date=day,
                                description=description,
                                amount=amount,
                                recorded_by=req_obj.requested_by,
                            )
                            for description, amount in bill_out_items
                        ]
                    )
            elif post.get("bill_out") is not None:
                ShopBillOut.objects.filter(shop=req_obj.shop, bill_date=day).delete()
                if bill_out_amount > 0:
                    ShopBillOut.objects.create(
                        shop=req_obj.shop,
                        bill_date=day,
                        description="Bill out",
                        amount=bill_out_amount,
                        recorded_by=req_obj.requested_by,
                    )
            # apply expenses if present
            descriptions = post.getlist("expense_description")
            amounts = post.getlist("expense_amount")
            raw_expenses = post.get("expenses")
            expense_items = []
            for index in range(max(len(descriptions), len(amounts))):
                description = (descriptions[index] if index < len(descriptions) else "").strip()
                raw_amount = amounts[index] if index < len(amounts) else ""
                if not description and not str(raw_amount).strip():
                    continue
                amount, err = _parse_money_input(raw_amount, f"Expense {index + 1}")
                if not err:
                    expense_items.append((description or "Expense", amount))
            if descriptions or amounts:
                ShopExpense.objects.filter(
                    shop=req_obj.shop,
                    expense_date=day,
                    source=ShopExpense.Source.MANUAL,
                ).delete()
                ShopExpense.objects.bulk_create([
                    ShopExpense(
                        shop=req_obj.shop,
                        expense_date=day,
                        description=desc,
                        amount=amt,
                        source=ShopExpense.Source.MANUAL,
                        recorded_by=req_obj.requested_by,
                    )
                    for desc, amt in expense_items
                ])
            elif raw_expenses is not None:
                expense_amount, expense_error = _parse_money_input(
                    raw_expenses, "Expenses"
                )
                existing_expenses = list(
                    ShopExpense.objects.filter(
                        shop=req_obj.shop,
                        expense_date=day,
                        source=ShopExpense.Source.MANUAL,
                    ).order_by("pk")
                )
                if existing_expenses:
                    first = existing_expenses[0]
                    first.amount = expense_amount
                    first.description = "Daily expenses"
                    first.save(update_fields=["amount", "description"])
                    for extra in existing_expenses[1:]:
                        extra.amount = Decimal("0.00")
                        extra.save(update_fields=["amount"])
                elif not expense_error and expense_amount > 0:
                    ShopExpense.objects.create(
                        shop=req_obj.shop,
                        expense_date=day,
                        description="Daily expenses",
                        amount=expense_amount,
                        source=ShopExpense.Source.MANUAL,
                        recorded_by=req_obj.requested_by,
                    )
            # The approved payload carries the sheet the manager submitted,
            # including any declared worker; salary follows them, and the
            # one-per-shop-day rule stops a second salary for the same day.
            _sync_manager_salary(
                form.worked_by_user(req_obj.requested_by),
                req_obj.shop,
                day,
                recorded_by=req_obj.requested_by,
            )
            _save_shop_daily_profit(req_obj.shop, day, req_obj.requested_by, create=False)
            req_obj.status = SheetEditRequest.Status.APPROVED
            req_obj.reviewed_by = request.user
            req_obj.reviewed_at = timezone.now()
            req_obj.save(update_fields=["status", "reviewed_by", "reviewed_at"])
            messages.success(request, f"Approved edit for {req_obj.shop.name} ({req_obj.sale_date}).")
        else:
            req_obj.status = SheetEditRequest.Status.REJECTED
            req_obj.reviewed_by = request.user
            req_obj.reviewed_at = timezone.now()
            req_obj.save(update_fields=["status", "reviewed_by", "reviewed_at"])
            messages.success(request, "Request rejected.")
        return redirect("stock_alerts")
