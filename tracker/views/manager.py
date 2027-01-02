"""Manager views: own-shop dashboard, sale entry and the daily stock sheet."""

from decimal import (
    Decimal,
    InvalidOperation,
)
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.generic import (
    CreateView,
    TemplateView,
    View,
)

from ..forms import (
    DailySaleForm,
    DailySalesSheetForm,
    ManagerAccountForm,
    ShopDailyCashForm,
)
from ..mixins import (
    LoginRequiredMixin,
    ManagerRequiredMixin,
    ManagerShopAccessMixin,
)
from ..models import (
    DailySale,
    SheetEditRequest,
    ShopBillOut,
    ShopDailyCash,
    ShopExpense,
)

from .helpers import (
    CURRENCY,
    MANAGER_HISTORY_ROWS,
    _daily_sheet_openings,
    _input_value,
    _money,
    _notify_owners,
    _parse_bill_out_input,
    _parse_date,
    _parse_money_input,
    _save_shop_daily_profit,
    _shop_sales,
    _sync_manager_salary,
    build_daily_sheet_context,
)


class ManagerAccountView(ManagerRequiredMixin, TemplateView):
    """Let a signed-in manager update their own account details."""

    template_name = "tracker/manager_account.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault("form", ManagerAccountForm(instance=self.request.user))
        return context

    def post(self, request, *args, **kwargs):
        form = ManagerAccountForm(request.POST, instance=request.user)
        if form.is_valid():
            changing_password = bool(form.cleaned_data.get("password"))
            user = form.save()
            if changing_password:
                update_session_auth_hash(request, user)
            messages.success(
                request,
                f"Saved {user.get_full_name() or user.username}'s account.",
            )
            return redirect("manager_account")
        return self.render_to_response(self.get_context_data(form=form))


class ManagerDashboardView(ManagerRequiredMixin, TemplateView):
    """Shop-scoped performance for a manager."""

    template_name = "tracker/manager_dashboard.html"

    def get_context_data(self, **kwargs):
        """Build today's, lifetime and recent-sale figures for the user's shop."""
        context = super().get_context_data(**kwargs)
        user = self.request.user
        shop = user.assigned_shop
        today = timezone.localdate()

        if shop is None:
            context["shop"] = None
            context["has_shop"] = False
            return context

        context["shop"] = shop
        context["has_shop"] = True
        context["today"] = today

        sales = _shop_sales(shop)

        today_row = sales.filter(sale_date=today).aggregate(
            units=Sum("units_sold"), revenue=Sum("total_revenue")
        )
        context["today_units"] = _money(today_row["units"])
        context["today_revenue"] = _money(today_row["revenue"])

        lifetime = sales.aggregate(units=Sum("units_sold"))
        context["total_units"] = _money(lifetime["units"])

        context["recent_sales"] = sales.order_by("-sale_date", "-id")[:MANAGER_HISTORY_ROWS]
        context["sale_form_url"] = reverse("daily_sales_sheet")
        context.update(build_daily_sheet_context(shop))
        return context


class DailySaleCreateView(LoginRequiredMixin, ManagerShopAccessMixin, CreateView):
    """Record a new sale for the manager's shop.

    The shop is forced by :class:`ManagerShopAccessMixin`, the prices are
    locked in by ``DailySale.save``, and the user is stamped onto the row.
    """

    model = DailySale
    form_class = DailySaleForm
    template_name = "tracker/daily_sale_form.html"

    def get_form_kwargs(self):
        """Pass the resolved shop into the form so it can scope its choices."""
        kwargs = super().get_form_kwargs()
        kwargs["shop"] = self.shop
        return kwargs

    def form_valid(self, form):
        """Stamp the recorder, save, and confirm the recorded sale."""
        form.instance.recorded_by = self.request.user
        response = super().form_valid(form)
        sale = self.object
        _save_shop_daily_profit(self.shop, sale.sale_date, self.request.user, create=False)
        actor_name = self.request.user.get_full_name() or self.request.user.username
        _notify_owners(
            self.shop,
            self.request.user,
            f"{self.shop.name}: sale recorded",
            f"{actor_name} recorded {sale.units_sold} x {sale.product} for {sale.sale_date:%d %b %Y}.",
            reverse("owner_dashboard"),
        )
        messages.success(
            self.request,
            f"Recorded {sale.units_sold} x {sale.product} at {self.shop.name}.",
        )
        return response

    def get_success_url(self) -> str:
        """Return to the manager's dashboard after saving."""
        return f"{reverse('manager_dashboard')}?recorded=1"


class DailySalesSheetView(ManagerRequiredMixin, ManagerShopAccessMixin, TemplateView):
    """Record a whole trading day for the manager's shop in one submit.

    ``GET`` lists the shop's products in the owner's price-list row order
    (250ml first, down to soda) with their opening stock -- the previous day's
    closing stock --, the selling price and boxes for additional stock and
    closing stock; total stock, sold units and the amount sold are derived
    server side. Products with no cost price are not shown: they cannot produce
    a profit, so the owner must price them first. ``sections`` groups the rows
    by category (250ml, 500ml, soda ...) for the sheet's filter chips.

    ``POST`` upserts one stock row per filled-in product for the selected day:
    submitting again replaces that day's figures instead of double-counting.
    """

    template_name = "tracker/daily_sales_sheet.html"

    def _selected_day(self):
        """Return the requested day, capped at today for invalid/future dates."""
        raw = (
            self.request.POST.get("day")
            if self.request.method == "POST"
            else self.request.GET.get("date")
        )
        today = timezone.localdate()
        day = _parse_date(raw)
        if day is None or day > today:
            return today
        return day

    def _redirect_to_day(self, day):
        """Return to the sheet, keeping a past date in the query string."""
        url = reverse("daily_sales_sheet")
        if day != timezone.localdate():
            url += f"?date={day.isoformat()}"
        return redirect(url)

    def _build_context(self, day):
        """Gather the sheet rows, openings and the day's recorded totals."""
        return build_daily_sheet_context(self.shop, day=day)

    def get(self, request, *args, **kwargs):
        """Render the sheet, pre-filled with what has already been recorded."""
        return self.render_to_response(self._build_context(self._selected_day()))

    def post(self, request, *args, **kwargs):
        """Save every filled-in stock row, then show the day's running totals."""
        day = self._selected_day()
        form = DailySalesSheetForm(
            request.POST,
            shop=self.shop,
            openings=_daily_sheet_openings(self.shop, day),
            day=day,
        )
        cash_form = ShopDailyCashForm(request.POST)

        raw_expenses = request.POST.get("expenses")
        descriptions = request.POST.getlist("expense_description")
        amounts = request.POST.getlist("expense_amount")
        expense_errors = []
        expense_items = []
        if descriptions or amounts:
            for index in range(max(len(descriptions), len(amounts))):
                description = (
                    descriptions[index] if index < len(descriptions) else ""
                ).strip()
                raw_amount = amounts[index] if index < len(amounts) else ""
                if not description and not str(raw_amount).strip():
                    continue
                amount, error = _parse_money_input(raw_amount, f"Expense {index + 1}")
                if error:
                    expense_errors.append(error)
                else:
                    expense_items.append((description or "Expense", amount))
            expense_amount = sum(
                (amount for _, amount in expense_items), Decimal("0.00")
            )
        else:
            expense_amount, error = _parse_money_input(raw_expenses, "Expenses")
            if error:
                expense_errors.append(error)

        raw_bill_out = request.POST.get("bill_out")
        (
            bill_out_items,
            bill_out_total,
            bill_out_errors,
            bill_out_list_posted,
        ) = _parse_bill_out_input(request.POST)
        bill_out_amount = (
            bill_out_total if bill_out_total is not None else Decimal("0.00")
        )

        # Managers need owner approval to edit previous days, or to overwrite another manager's sheet.
        if request.user.is_manager() and not request.user.is_owner():
            existing = DailySale.objects.filter(shop=self.shop, sale_date=day, total_stock__isnull=False).select_related("recorded_by")
            recorders = {s.recorded_by for s in existing if s.recorded_by_id}
            prev_recorder = next((r for r in recorders if r and r.pk != request.user.pk), None)
            needs_approval = day != timezone.localdate() or (
                existing.exists() and any((r is None) or (r.pk != request.user.pk) for r in recorders)
            )
            if needs_approval:
                if (
                    not form.is_valid()
                    or not cash_form.is_valid()
                    or expense_errors
                    or bill_out_errors
                ):
                    context = build_daily_sheet_context(self.shop, day=day)
                else:
                    payload = {
                        "post": {k: request.POST.getlist(k) for k in request.POST.keys() if k != "csrfmiddlewaretoken"},
                    }
                    SheetEditRequest.objects.create(
                        shop=self.shop,
                        sale_date=day,
                        requested_by=request.user,
                        previous_recorded_by=prev_recorder,
                        payload=payload,
                    )
                    if day != timezone.localdate():
                        messages.warning(request, "Previous-day edits need owner approval. Your request was sent to the owner.")
                    else:
                        messages.warning(request, "This sheet was recorded by another manager. Your edit was sent to the owner for approval.")
                    return self._redirect_to_day(day)

        if (
            not form.is_valid()
            or not cash_form.is_valid()
            or expense_errors
            or bill_out_errors
        ):
            # Re-render with what the user typed so nothing has to be retyped.
            context = build_daily_sheet_context(self.shop, day=day)
            for row in context["rows"]:
                key = row["product"].pk
                for name, prefix in (
                    ("opening_input", DailySalesSheetForm.OPENING_PREFIX),
                    ("total_input", DailySalesSheetForm.TOTAL_PREFIX),
                    ("closing_input", DailySalesSheetForm.CLOSING_PREFIX),
                ):
                    raw = request.POST.get(f"{prefix}{key}")
                    if raw is not None and str(raw).strip() != "":
                        row[name] = raw
                add_values = request.POST.getlist(
                    f"{DailySalesSheetForm.ADDITIONAL_PREFIX}{key}"
                )
                if add_values:
                    note_values = request.POST.getlist(
                        f"{DailySalesSheetForm.NOTE_PREFIX}{key}"
                    )
                    row["movements_input"] = [
                        {
                            "quantity": raw,
                            "party": (
                                note_values[index]
                                if index < len(note_values)
                                else ""
                            ),
                        }
                        for index, raw in enumerate(add_values)
                    ]
                    row["additional_input"] = add_values[-1]
            errors = list(form.non_field_errors())
            # The sheet's own errors are non-field; worked_by is the one
            # bound field whose message the manager needs to see.
            errors.extend(
                f"Who worked today? {error}"
                for error in form.errors.get("worked_by", [])
            )
            for field, field_errors in cash_form.errors.items():
                label = field.replace("_", " ").capitalize()
                errors.extend(f"{label}: {error}" for error in field_errors)
            errors.extend(expense_errors)
            errors.extend(bill_out_errors)

            if expense_items:
                context["expense_rows"] = [
                    {
                        "description": description,
                        "amount": _input_value(amount),
                        "source": ShopExpense.Source.MANUAL,
                    }
                    for description, amount in expense_items
                ]
                raw_total = str(expense_amount)
            else:
                raw_total = raw_expenses
            if raw_total is not None:
                context["cash_manual_expenses"] = raw_total
                context["cash_expenses"] = raw_total
                raw = str(raw_total).strip()
                if raw:
                    try:
                        parsed = Decimal(raw)
                        if parsed.is_finite():
                            total_expenses = parsed + context["auto_expense_total"]
                            context["cash_expense_total"] = total_expenses
                            context["cash_expenses"] = (
                                format(total_expenses.normalize(), "f")
                                if total_expenses
                                else ""
                            )
                    except (InvalidOperation, ValueError):
                        pass
            if bill_out_list_posted:
                context["bill_out_rows"] = [
                    {
                        "description": description,
                        "amount": _input_value(amount),
                    }
                    for description, amount in bill_out_items
                ]
            if bill_out_total is not None or bill_out_list_posted:
                context["cash_bill_out"] = str(bill_out_amount)
            bill_paid_value = (
                cash_form.cleaned_data.get("bill_paid")
                if cash_form.is_valid()
                else None
            ) or Decimal("0.00")
            cash_now = (
                context["cash_cash"]
                - context.get("cash_expense_total", Decimal("0.00"))
                - bill_out_amount
                + bill_paid_value
            )
            context["cash_balance"] = cash_now.quantize(Decimal("0.01"))
            context["form_errors"] = errors
            context["form_warnings"] = form.warnings
            return self.render_to_response(context, status=400)

        # One transaction for the whole sheet: cash, every expense and every
        # product row, so a slow submit never leaves a half-written day behind.
        salary_record = None
        with transaction.atomic():
            ShopDailyCash.objects.update_or_create(
                shop=self.shop,
                cash_date=day,
                defaults={
                    "mpesa": cash_form.cleaned_data["mpesa"] or Decimal("0.00"),
                    "bill_out": bill_out_amount,
                    "bill_paid": cash_form.cleaned_data["bill_paid"] or Decimal("0.00"),
                    "recorded_by": request.user,
                },
            )

            if bill_out_list_posted:
                ShopBillOut.objects.filter(shop=self.shop, bill_date=day).delete()
                if bill_out_items:
                    ShopBillOut.objects.bulk_create(
                        [
                            ShopBillOut(
                                shop=self.shop,
                                bill_date=day,
                                description=description,
                                amount=amount,
                                recorded_by=request.user,
                            )
                            for description, amount in bill_out_items
                        ]
                    )
            elif raw_bill_out is not None:
                ShopBillOut.objects.filter(shop=self.shop, bill_date=day).delete()
                if bill_out_amount > 0:
                    ShopBillOut.objects.create(
                        shop=self.shop,
                        bill_date=day,
                        description="Bill out",
                        amount=bill_out_amount,
                        recorded_by=request.user,
                    )

            if expense_items:
                ShopExpense.objects.filter(
                    shop=self.shop,
                    expense_date=day,
                    source=ShopExpense.Source.MANUAL,
                ).delete()
                ShopExpense.objects.bulk_create(
                    [
                        ShopExpense(
                            shop=self.shop,
                            expense_date=day,
                            description=description,
                            amount=amount,
                            source=ShopExpense.Source.MANUAL,
                            recorded_by=request.user,
                        )
                        for description, amount in expense_items
                    ]
                )
            elif raw_expenses is not None:
                existing_expenses = list(
                    ShopExpense.objects.filter(
                        shop=self.shop,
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
                elif expense_amount > 0:
                    ShopExpense.objects.create(
                        shop=self.shop,
                        expense_date=day,
                        description="Daily expenses",
                        amount=expense_amount,
                        source=ShopExpense.Source.MANUAL,
                        recorded_by=request.user,
                    )

            sales = form.save(request.user)
            # Salary follows who worked the day (declared on the sheet when
            # covering for a colleague); the submitter stays the audit trail.
            worker = form.worked_by_user(request.user)
            salary_record = _sync_manager_salary(
                worker, self.shop, day, recorded_by=request.user
            )

        if sales or raw_expenses is not None or expense_items or salary_record:
            _save_shop_daily_profit(self.shop, day, request.user, create=False)
        for warning in form.warnings:
            messages.warning(request, warning)

        actor_name = request.user.get_full_name() or request.user.username
        worker_name = worker.get_full_name() or worker.username
        worked_note = (
            f" Worked by {worker_name}." if worker.pk != request.user.pk else ""
        )
        if not sales:
            if (
                raw_expenses is not None
                or expense_items
                or bill_out_list_posted
                or raw_bill_out is not None
                or cash_form.has_changed()
            ):
                _notify_owners(
                    self.shop,
                    request.user,
                    f"{self.shop.name}: cash details submitted",
                    f"{actor_name} submitted cash details for {day:%d %b %Y}.{worked_note}",
                    reverse("owner_dashboard"),
                )
                messages.success(request, f"Saved cash details for {day:%A, %d %B %Y}.")
            else:
                messages.warning(
                    request,
                    "Cash figures saved, but no product rows were entered. Fill in "
                    "additional stock and closing stock for the products that changed, "
                    "or leave a row blank.",
                )
            return self._redirect_to_day(day)

        units = sum((s.units_sold for s in sales), Decimal("0.00"))
        amount = sum((s.total_revenue for s in sales), Decimal("0.00"))
        _notify_owners(
            self.shop,
            request.user,
            f"{self.shop.name}: daily sheet submitted",
            f"{actor_name} submitted {len(sales)} product(s) for {day:%d %b %Y} ({units.normalize():f} units, {CURRENCY} {amount:,.2f}).{worked_note}",
            reverse("owner_dashboard"),
        )
        messages.success(
            request,
            f"Saved {len(sales)} product(s): {units.normalize():f} unit(s) sold, "
            f"amount {CURRENCY} {amount:,.2f}.",
        )
        return self._redirect_to_day(day)


class DepositMessageSubmitView(ManagerRequiredMixin, ManagerShopAccessMixin, View):
    """Save the day's deposit transaction message on its own submit button.

    The deposit note lives outside the daily sheet form so it can be saved on
    its own, without re-submitting the whole day. It is stored on the same
    :class:`~tracker.models.ShopDailyCash` record so the owner sees it on their
    dashboard with the rest of the day's cash figures.
    """

    def post(self, request, *args, **kwargs):
        today = timezone.localdate()
        day = _parse_date(request.POST.get("day")) or today
        if day > today:
            day = today
        deposit_message = (request.POST.get("deposit_message") or "").strip()
        after_business_message = (
            request.POST.get("after_business_message") or ""
        ).strip()

        cash_record = ShopDailyCash.objects.filter(
            shop=self.shop, cash_date=day
        ).first()
        if cash_record is None:
            ShopDailyCash.objects.create(
                shop=self.shop,
                cash_date=day,
                deposit_message=deposit_message,
                after_business_message=after_business_message,
                recorded_by=request.user,
            )
        else:
            cash_record.deposit_message = deposit_message
            cash_record.after_business_message = after_business_message
            cash_record.save(
                update_fields=[
                    "deposit_message",
                    "after_business_message",
                    "updated_at",
                ]
            )

        actor_name = request.user.get_full_name() or request.user.username
        has_message = bool(deposit_message or after_business_message)
        action = "submitted" if has_message else "cleared"
        _notify_owners(
            self.shop,
            request.user,
            f"{self.shop.name}: deposit message {action}",
            f"{actor_name} {action} the transaction messages for {day:%d %b %Y}.",
            reverse("owner_dashboard"),
        )
        if has_message:
            messages.success(
                request,
                f"Deposit and post-biashara messages saved for {day:%A, %d %B %Y}.",
            )
        else:
            messages.warning(request, "Deposit and post-biashara messages cleared.")

        next_url = request.POST.get("next") or ""
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = reverse("daily_sales_sheet")
            if day != today:
                next_url += f"?date={day.isoformat()}"
        return redirect(next_url)
