"""Tests for the tracker's money maths, price locking and access control.

Run with::

    python manage.py test tracker
"""

import os
import tempfile
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from unittest import mock

import openpyxl

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.models import Sum
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from tracker.forms import DailySalesSheetForm
from tracker.models import (
    DAILY_MANAGER_SALARY,
    MAX_DAILY_SHORT_DEDUCTION,
    DailySale,
    DismissedStockAlert,
    ManagerSalaryRecord,
    ManagerShort,
    MasterProduct,
    Shop,
    ShopBillOut,
    ShopDailyCash,
    ShopDailyProfit,
    ShopExpense,
    ShopProduct,
    SheetEditRequest,
)
from tracker.templatetags.money import ksh, signed_ksh, units
from tracker.views import (
    _manager_short_balance,
    _opening_stock_alerts,
    _sync_manager_salary,
    build_daily_sheet_context,
)

CustomUser = get_user_model()


def streamed_csv(response):
    return b"".join(response.streaming_content).decode()


# Password hashing dominates the runtime of these tests otherwise.
FAST_PASSWORD_HASHER = ["django.contrib.auth.hashers.MD5PasswordHasher"]


class MoneyFilterTests(TestCase):
    """Currency and quantity formatting."""

    def test_formats_as_ksh_with_separators(self):
        self.assertEqual(ksh(Decimal("1234.5")), "KSh 1,234.50")
        self.assertEqual(ksh(Decimal("0")), "KSh 0.00")
        self.assertEqual(ksh(None), "KSh 0.00")

    def test_negative_values_keep_the_minus_sign(self):
        self.assertEqual(ksh(Decimal("-250.00")), "KSh -250.00")

    def test_signed_shows_a_plus_for_gains(self):
        self.assertEqual(signed_ksh(Decimal("40.00")), "+KSh 40.00")

    def test_units_drops_trailing_zeroes(self):
        self.assertEqual(units(Decimal("12.00")), "12")
        self.assertEqual(units(Decimal("1234.50")), "1,234.5")
        self.assertEqual(units(None), "0")


class PageLoaderTests(TestCase):
    """The spinner ships in the shared layout so every page shows it."""

    def test_loader_markup_styles_and_script_are_on_every_page(self):
        response = self.client.get(reverse("login"))
        self.assertContains(response, 'id="page-loader"')
        self.assertContains(response, '<span class="loader"></span>')
        self.assertContains(response, "@keyframes rotationBack")
        self.assertContains(response, "window.addEventListener('load', hide)")


@override_settings(PASSWORD_HASHERS=FAST_PASSWORD_HASHER)
class BaseDataTestCase(TestCase):
    """Shared fixtures: two shops with different prices for the same product."""

    def setUp(self):
        self.fig_tree = Shop.objects.create(name="Fig Tree", location="Nairobi")
        self.empire = Shop.objects.create(name="Empire Shop", location="Nairobi")

        self.gilbeys = MasterProduct.objects.create(name="Gilbeys", category="250ml")
        self.blue_ice = MasterProduct.objects.create(name="Blue Ice", category="250ml")

        # The same product, priced differently in each shop.
        ShopProduct.objects.create(
            shop=self.fig_tree, product=self.gilbeys,
            cost_price=Decimal("450.00"), selling_price=Decimal("550.00"),
        )
        ShopProduct.objects.create(
            shop=self.empire, product=self.gilbeys,
            cost_price=Decimal("450.00"), selling_price=Decimal("600.00"),
        )
        ShopProduct.objects.create(
            shop=self.fig_tree, product=self.blue_ice,
            cost_price=Decimal("150.00"), selling_price=Decimal("200.00"),
        )
        # Empire does not stock Blue Ice.

        self.owner = CustomUser.objects.create_user(
            username="owner", password="pw", role=CustomUser.Role.OWNER
        )
        self.fig_manager = CustomUser.objects.create_user(
            username="figtree", password="pw",
            role=CustomUser.Role.MANAGER, assigned_shop=self.fig_tree,
        )
        self.empire_manager = CustomUser.objects.create_user(
            username="empire", password="pw",
            role=CustomUser.Role.MANAGER, assigned_shop=self.empire,
        )
        self.orphan = CustomUser.objects.create_user(
            username="orphan", password="pw", role=CustomUser.Role.MANAGER
        )


class DailySaleCalculationTests(BaseDataTestCase):
    """Profit is derived server-side and frozen at the time of sale."""

    def test_profit_uses_the_shops_own_price(self):
        empire_sale = DailySale.objects.create(
            shop=self.empire, product=self.gilbeys, units_sold=Decimal("3"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("600.00"),
            recorded_by=self.empire_manager,
        )
        self.assertEqual(empire_sale.total_revenue, Decimal("1800.00"))
        self.assertEqual(empire_sale.total_cost, Decimal("1350.00"))
        self.assertEqual(empire_sale.profit, Decimal("450.00"))

    def test_client_supplied_money_is_overwritten(self):
        """A crafted save() cannot set the totals or profit by hand."""
        sale = DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, units_sold=Decimal("2"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
            total_revenue=Decimal("999999.00"), total_cost=Decimal("0.00"),
            profit=Decimal("999999.00"),
            recorded_by=self.fig_manager,
        )
        sale.refresh_from_db()
        self.assertEqual(sale.total_revenue, Decimal("1100.00"))
        self.assertEqual(sale.total_cost, Decimal("900.00"))
        self.assertEqual(sale.profit, Decimal("200.00"))

    def test_prices_are_locked_in_by_clean(self):
        sale = DailySale(
            shop=self.empire, product=self.gilbeys, units_sold=Decimal("1"),
            recorded_by=self.empire_manager,
        )
        sale.clean()
        self.assertEqual(sale.unit_price_at_sale, Decimal("600.00"))
        self.assertEqual(sale.unit_cost_at_sale, Decimal("450.00"))

    def test_clean_rejects_a_product_the_shop_does_not_stock(self):
        sale = DailySale(
            shop=self.empire, product=self.blue_ice, units_sold=Decimal("1"),
            recorded_by=self.empire_manager,
        )
        with self.assertRaises(ValidationError):
            sale.clean()

    def test_clean_rejects_an_inactive_product(self):
        ShopProduct.objects.filter(
            shop=self.fig_tree, product=self.blue_ice
        ).update(is_active=False)
        sale = DailySale(
            shop=self.fig_tree, product=self.blue_ice, units_sold=Decimal("1"),
            recorded_by=self.fig_manager,
        )
        with self.assertRaises(ValidationError):
            sale.clean()

    def test_later_price_edits_do_not_change_history(self):
        sale = DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, units_sold=Decimal("2"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
            recorded_by=self.fig_manager,
        )
        original_profit = sale.profit

        card = ShopProduct.objects.get(shop=self.fig_tree, product=self.gilbeys)
        card.cost_price = Decimal("400.00")
        card.selling_price = Decimal("700.00")
        card.save()

        sale.refresh_from_db()
        self.assertEqual(sale.profit, original_profit)
        self.assertEqual(sale.unit_price_at_sale, Decimal("550.00"))


class RoleAccessTests(BaseDataTestCase):
    """Owners see everything; managers see only their own shop."""

    def test_manager_cannot_reach_the_owner_dashboard(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(response.status_code, 403)

    def test_owner_cannot_reach_the_manager_dashboard(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("manager_dashboard"))
        self.assertEqual(response.status_code, 403)

    def test_manager_cannot_reach_the_pricing_page(self):
        self.client.force_login(self.empire_manager)
        response = self.client.get(reverse("shop_pricing"))
        self.assertEqual(response.status_code, 403)

    def test_the_dashboard_redirect_also_refuses_the_wrong_role(self):
        """A manager hitting /manager/sale/add/ with no shop gets a 403."""
        self.client.force_login(self.orphan)
        response = self.client.get(reverse("daily_sale_create"))
        self.assertEqual(response.status_code, 403)

    def test_anonymous_users_are_redirected_to_login(self):
        response = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_root_redirects_by_role(self):
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.get("/"), reverse("owner_dashboard"))

        self.client.force_login(self.fig_manager)
        self.assertRedirects(self.client.get("/"), reverse("manager_dashboard"))


class WorkerProfileTests(BaseDataTestCase):
    PASSWORD = "WorkerPass123!x"

    def payload(self, **overrides):
        data = {
            "first_name": "Mary",
            "last_name": "Wanjiku",
            "username": "mary",
            "email": "mary@example.com",
            "assigned_shop": self.fig_tree.pk,
            "is_active": "on",
            "password": self.PASSWORD,
            "confirm_password": self.PASSWORD,
            "id_number": "12345678",
            "residency": "Kilifi",
            "guardian_name": "Jane Wanjiku",
            "guardian_phone": "0712345678",
            "guardian_id_number": "87654321",
        }
        data.update(overrides)
        return data

    def test_only_owner_can_manage_profiles(self):
        response = self.client.get(reverse("worker_profiles"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

        self.client.force_login(self.fig_manager)
        self.assertEqual(
            self.client.get(reverse("worker_profiles")).status_code, 403
        )
        self.assertEqual(
            self.client.get(
                reverse("worker_profile_edit", args=[self.fig_manager.pk])
            ).status_code,
            403,
        )

        self.client.force_login(self.owner)
        self.assertEqual(
            self.client.get(reverse("worker_profiles")).status_code, 200
        )
        self.assertEqual(
            self.client.get(
                reverse("worker_profile_edit", args=[self.fig_manager.pk])
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                reverse("worker_profile_edit", args=[self.owner.pk])
            ).status_code,
            404,
        )

    def test_owner_can_add_worker_who_can_open_their_shop_dashboard(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse("worker_profiles"), self.payload())
        self.assertRedirects(response, reverse("worker_profiles"))

        worker = CustomUser.objects.get(username="mary")
        self.assertEqual(worker.role, CustomUser.Role.MANAGER)
        self.assertEqual(worker.assigned_shop, self.fig_tree)
        self.assertTrue(worker.is_active)
        self.assertTrue(worker.check_password(self.PASSWORD))
        self.fig_tree.refresh_from_db()
        self.assertIsNotNone(self.fig_tree.manager)

        self.client.logout()
        self.assertTrue(self.client.login(username="mary", password=self.PASSWORD))
        self.assertRedirects(self.client.get("/"), reverse("manager_dashboard"))
        self.assertEqual(
            self.client.get(reverse("manager_dashboard")).status_code, 200
        )

    def test_profiles_page_opens_form_with_the_shop_selected(self):
        self.client.force_login(self.owner)
        profiles = self.client.get(
            reverse("worker_profiles"), {"shop": self.fig_tree.pk}
        )
        self.assertEqual(profiles.context["selected_shop"], self.fig_tree)
        self.assertEqual(
            profiles.context["form"].initial["assigned_shop"], self.fig_tree.pk
        )
        self.assertContains(profiles, "Add a worker to Fig Tree")
        self.assertContains(profiles, 'id="add-worker"')

    def test_worker_is_added_to_the_selected_shop(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            f"{reverse('worker_profiles')}?shop={self.empire.pk}",
            self.payload(username="smallcity", assigned_shop=self.empire.pk),
        )
        self.assertRedirects(response, reverse("worker_profiles"))

        worker = CustomUser.objects.get(username="smallcity")
        self.assertEqual(worker.assigned_shop, self.empire)
        self.assertTrue(worker.is_active)

    def test_identity_and_emergency_details_are_saved_and_visible(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse("worker_profiles"), self.payload())
        self.assertRedirects(response, reverse("worker_profiles"))

        worker = CustomUser.objects.get(username="mary")
        self.assertEqual(worker.id_number, "12345678")
        self.assertEqual(worker.residency, "Kilifi")
        self.assertEqual(worker.guardian_name, "Jane Wanjiku")
        self.assertEqual(worker.guardian_phone, "0712345678")
        self.assertEqual(worker.guardian_id_number, "87654321")

        page = self.client.get(reverse("worker_profiles"))
        self.assertContains(page, "Confirm Password")
        self.assertContains(page, "password-toggle")
        self.assertContains(page, "ID Number")
        self.assertContains(page, "Residency")
        self.assertContains(page, "Guardian / Emergency Contact")
        self.assertContains(page, "12345678")
        self.assertContains(page, "Kilifi")
        self.assertContains(page, "Jane Wanjiku")

    def test_confirm_password_must_match(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("worker_profiles"),
            self.payload(confirm_password="different"),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Passwords do not match.")
        self.assertFalse(CustomUser.objects.filter(username="mary").exists())

    def test_owner_can_delete_a_worker_profile(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("worker_profiles"), self.payload())
        worker = CustomUser.objects.get(username="mary")

        response = self.client.post(
            reverse("worker_profile_delete", args=[worker.pk])
        )
        self.assertRedirects(response, reverse("worker_profiles"))
        self.assertFalse(CustomUser.objects.filter(pk=worker.pk).exists())

    def test_worker_with_recorded_sales_cannot_be_deleted(self):
        DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            units_sold=Decimal("1"),
            recorded_by=self.fig_manager,
        )
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("worker_profile_delete", args=[self.fig_manager.pk]),
            follow=True,
        )

        self.assertRedirects(response, reverse("worker_profiles"))
        self.assertTrue(CustomUser.objects.filter(pk=self.fig_manager.pk).exists())
        self.assertContains(response, "Deactivate them instead.")

    def test_a_shop_can_have_more_than_two_active_workers(self):
        self.client.force_login(self.owner)
        self.assertRedirects(
            self.client.post(reverse("worker_profiles"), self.payload()),
            reverse("worker_profiles"),
        )
        response = self.client.post(
            reverse("worker_profiles"),
            self.payload(
                first_name="John", username="john", email="john@example.com"
            ),
        )
        self.assertRedirects(response, reverse("worker_profiles"))
        self.assertTrue(CustomUser.objects.filter(username="john").exists())
        self.assertEqual(
            CustomUser.objects.filter(
                role=CustomUser.Role.MANAGER,
                assigned_shop=self.fig_tree,
                is_active=True,
            ).count(),
            3,
        )

    def test_new_worker_is_active_and_can_sign_in_with_mixed_case_username(self):
        self.client.force_login(self.owner)
        payload = self.payload(username="MARY")
        self.assertRedirects(
            self.client.post(reverse("worker_profiles"), payload),
            reverse("worker_profiles"),
        )
        worker = CustomUser.objects.get(username="mary")
        self.assertTrue(worker.is_active)

        self.client.logout()
        response = self.client.post(
            reverse("login"),
            {"username": "Mary", "password": self.PASSWORD},
        )
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertRedirects(self.client.get("/"), reverse("manager_dashboard"))

    def test_duplicate_username_is_rejected_regardless_of_case(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("worker_profiles"), self.payload(username="FIGTREE")
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "A user with that username already exists.")
        self.assertFalse(CustomUser.objects.filter(username="FIGTREE").exists())

    def test_owner_can_edit_worker_shop_without_changing_password(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("worker_profiles"), self.payload())
        worker = CustomUser.objects.get(username="mary")
        original_hash = worker.password
        self.fig_tree.manager = worker
        self.fig_tree.save(update_fields=["manager"])

        response = self.client.post(
            reverse("worker_profile_edit", args=[worker.pk]),
            self.payload(
                username="mary2",
                assigned_shop=self.empire.pk,
                password="",
                confirm_password="",
            ),
        )
        self.assertRedirects(response, reverse("worker_profiles"))

        worker.refresh_from_db()
        self.assertEqual(worker.username, "mary2")
        self.assertEqual(worker.assigned_shop, self.empire)
        self.assertEqual(worker.role, CustomUser.Role.MANAGER)
        self.assertEqual(worker.password, original_hash)
        self.fig_tree.refresh_from_db()
        self.assertNotEqual(self.fig_tree.manager_id, worker.pk)

    def test_owner_can_disable_worker_access(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("worker_profiles"), self.payload())
        worker = CustomUser.objects.get(username="mary")

        data = self.payload(password="", confirm_password="")
        data.pop("is_active")
        response = self.client.post(
            reverse("worker_profile_edit", args=[worker.pk]), data
        )
        self.assertRedirects(response, reverse("worker_profiles"))

        worker.refresh_from_db()
        self.assertFalse(worker.is_active)

    def test_owner_dashboard_has_no_profiles_section_or_card_figures(self):
        CustomUser.objects.create_user(
            username="clerk",
            first_name="Clerk",
            password=self.PASSWORD,
            role=CustomUser.Role.MANAGER,
            assigned_shop=self.fig_tree,
        )
        self.client.force_login(self.owner)
        response = self.client.get(reverse("owner_dashboard"))

        # The Profiles section (and its per-shop worker cards) is gone from
        # the dashboard; workers are managed from the Profiles page instead.
        self.assertNotIn("worker_rows", response.context)
        self.assertNotContains(response, "Workers with access to each shop's dashboard")
        self.assertNotContains(response, "Manage workers")
        self.assertNotContains(response, "2 active")
        # Shop cards are plain links now: no All time / Today / Units figures.
        self.assertNotContains(response, "All time KSh")
        self.assertEqual(
            response.context["shop_rows"],
            [{"shop": self.empire}, {"shop": self.fig_tree}],
        )
        # The header Profiles button still links to the Profiles page.
        self.assertContains(response, f'href="{reverse("worker_profiles")}"')


class ManagerAccountTests(BaseDataTestCase):
    PASSWORD = "AccountPass123!x"

    def payload(self, **overrides):
        data = {
            "first_name": "Fig",
            "last_name": "Manager",
            "username": "figtree",
            "email": "fig@example.com",
            "id_number": "12345678",
            "residency": "Kilifi",
            "guardian_name": "Jane",
            "guardian_phone": "0712345678",
            "guardian_id_number": "87654321",
            "password": "",
            "confirm_password": "",
        }
        data.update(overrides)
        return data

    def test_manager_has_an_account_profile_in_their_shop_area(self):
        self.client.force_login(self.fig_manager)
        dashboard = self.client.get(reverse("manager_dashboard"))
        self.assertContains(dashboard, reverse("manager_account"))
        page = self.client.get(reverse("manager_account"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "My Account")
        self.assertContains(page, "Fig Tree")

    def test_only_the_manager_can_open_their_account(self):
        response = self.client.get(reverse("manager_account"))
        self.assertRedirects(
            response, f"{reverse('login')}?next={reverse('manager_account')}"
        )
        self.client.force_login(self.owner)
        self.assertEqual(
            self.client.get(reverse("manager_account")).status_code, 403
        )

    def test_manager_can_update_details_and_password(self):
        self.client.force_login(self.fig_manager)
        response = self.client.post(
            reverse("manager_account"),
            self.payload(
                first_name="Updated",
                username="FIGTREE",
                password=self.PASSWORD,
                confirm_password=self.PASSWORD,
            ),
        )
        self.assertRedirects(response, reverse("manager_account"))

        self.fig_manager.refresh_from_db()
        self.assertEqual(self.fig_manager.first_name, "Updated")
        self.assertEqual(self.fig_manager.username, "figtree")
        self.assertEqual(self.fig_manager.assigned_shop, self.fig_tree)
        self.assertTrue(self.fig_manager.check_password(self.PASSWORD))

        self.client.logout()
        response = self.client.post(
            reverse("login"),
            {"username": "FigTree", "password": self.PASSWORD},
        )
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertRedirects(self.client.get("/"), reverse("manager_dashboard"))

    def test_manager_cannot_take_another_users_username(self):
        self.client.force_login(self.fig_manager)
        response = self.client.post(
            reverse("manager_account"), self.payload(username="empire")
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "A user with that username already exists.")


class ManagerDashboardIsolationTests(BaseDataTestCase):
    """A manager's figures must only ever come from their own shop."""

    def setUp(self):
        super().setUp()
        DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, units_sold=Decimal("2"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
            recorded_by=self.fig_manager,
        )
        DailySale.objects.create(
            shop=self.empire, product=self.gilbeys, units_sold=Decimal("10"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("600.00"),
            recorded_by=self.empire_manager,
        )

    def test_fig_tree_manager_sees_only_fig_tree_figures(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("manager_dashboard"))
        self.assertEqual(response.context["shop"], self.fig_tree)
        self.assertEqual(response.context["total_units"], Decimal("2"))
        self.assertEqual(response.context["today_units"], Decimal("2"))
        self.assertEqual(response.context["today_revenue"], Decimal("1100.00"))
        self.assertNotIn("today_profit", response.context)
        self.assertNotIn("total_profit", response.context)
        self.assertNotContains(response, ">Profit</th>")
        self.assertNotContains(response, ">Cost</th>")

    def test_empire_manager_sees_only_empire_figures(self):
        self.client.force_login(self.empire_manager)
        response = self.client.get(reverse("manager_dashboard"))
        self.assertEqual(response.context["shop"], self.empire)
        self.assertEqual(response.context["total_units"], Decimal("10"))
        self.assertEqual(response.context["today_revenue"], Decimal("6000.00"))
        self.assertNotIn("today_profit", response.context)
        self.assertNotIn("total_profit", response.context)

    def test_recent_history_excludes_other_shops(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("manager_dashboard"))
        shops = {sale.shop_id for sale in response.context["recent_sales"]}
        self.assertEqual(shops, {self.fig_tree.pk})

    def test_manager_without_a_shop_is_refused(self):
        self.client.force_login(self.orphan)
        response = self.client.get(reverse("daily_sale_create"))
        self.assertEqual(response.status_code, 403)


class DailySaleCreateTests(BaseDataTestCase):
    """Recording a sale through the form."""

    def test_creates_a_sale_for_the_managers_own_shop(self):
        self.client.force_login(self.fig_manager)
        response = self.client.post(
            reverse("daily_sale_create"),
            {"product": self.gilbeys.pk, "units_sold": "4"},
        )
        self.assertRedirects(response, reverse("manager_dashboard") + "?recorded=1")

        sale = DailySale.objects.get(product=self.gilbeys)
        self.assertEqual(sale.shop, self.fig_tree)
        self.assertEqual(sale.recorded_by, self.fig_manager)
        self.assertEqual(sale.units_sold, Decimal("4"))
        self.assertEqual(sale.profit, Decimal("400.00"))
        self.assertFalse(ManagerSalaryRecord.objects.exists())

    def test_a_shop_in_the_post_cannot_override_the_managers_shop(self):
        self.client.force_login(self.fig_manager)
        self.client.post(
            reverse("daily_sale_create"),
            {
                "product": self.gilbeys.pk,
                "units_sold": "1",
                "shop": self.empire.pk,          # ignored: the form sets the shop
            },
        )
        self.assertEqual(DailySale.objects.get(product=self.gilbeys).shop, self.fig_tree)

    def test_cannot_sell_a_product_the_shop_does_not_stock(self):
        self.client.force_login(self.empire_manager)
        response = self.client.post(
            reverse("daily_sale_create"),
            {"product": self.blue_ice.pk, "units_sold": "1"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(DailySale.objects.filter(product=self.blue_ice).exists())

    def test_zero_quantity_is_rejected(self):
        self.client.force_login(self.fig_manager)
        response = self.client.post(
            reverse("daily_sale_create"),
            {"product": self.gilbeys.pk, "units_sold": "0"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(DailySale.objects.filter(product=self.gilbeys).exists())

    def test_product_choices_are_scoped_to_the_shop(self):
        self.client.force_login(self.empire_manager)
        response = self.client.get(reverse("daily_sale_create"))
        offered = {str(pk) for pk in response.context["form"].fields["product"].queryset.values_list("pk", flat=True)}
        self.assertIn(str(self.gilbeys.pk), offered)
        self.assertNotIn(str(self.blue_ice.pk), offered)


class PriceApiTests(BaseDataTestCase):
    """The shop-scoped selling-price JSON endpoint."""

    def url_for(self, product):
        return reverse("shop_product_price", args=[product.pk])

    def test_returns_only_the_managers_own_shop_selling_price(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(self.url_for(self.gilbeys))
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(set(payload), {"product", "selling_price"})
        self.assertEqual(payload["product"], str(self.gilbeys))
        self.assertEqual(payload["selling_price"], "550.00")

    def test_the_same_product_prices_differ_per_shop(self):
        self.client.force_login(self.empire_manager)
        response = self.client.get(self.url_for(self.gilbeys))
        payload = response.json()
        self.assertEqual(payload["selling_price"], "600.00")
        self.assertNotIn("cost_price", payload)

    def test_product_not_stocked_is_a_404(self):
        self.client.force_login(self.empire_manager)
        response = self.client.get(self.url_for(self.blue_ice))
        self.assertEqual(response.status_code, 404)

    def test_inactive_product_is_a_404(self):
        ShopProduct.objects.filter(shop=self.fig_tree, product=self.gilbeys).update(
            is_active=False
        )
        self.client.force_login(self.fig_manager)
        self.assertEqual(self.client.get(self.url_for(self.gilbeys)).status_code, 404)

    def test_anonymous_access_is_redirected(self):
        response = self.client.get(self.url_for(self.gilbeys))
        self.assertEqual(response.status_code, 302)


class PageRenderTests(BaseDataTestCase):
    """Every page renders, including for a brand new database."""

    def test_login_page_renders(self):
        response = self.client.get(reverse("login"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sign in")
        self.assertContains(response, "Welcome back")
        self.assertContains(response, 'id="togglePassword"')
        self.assertNotContains(response, 'class="bg-slate-900 text-white shadow-lg"')

    def test_logout_requires_post(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("logout")).status_code, 405)
        self.assertEqual(self.client.post(reverse("logout")).status_code, 302)

    def test_owner_dashboard_renders_with_no_sales(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(response.status_code, 200)
        # Lifetime totals/charts live on the Product Report page now.
        self.assertNotIn("total_profit", response.context)
        self.assertNotIn("analytics", response.context)
        self.assertContains(response, "KSh 0.00")

    def test_manager_dashboard_renders(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("manager_dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fig Tree")
        self.assertContains(response, ">Price</th>")
        self.assertContains(response, ">Revenue</th>")
        self.assertNotContains(response, ">Profit</th>")
        self.assertNotContains(response, ">Cost</th>")
        self.assertNotContains(response, "chart-manager-trend")

    def test_manager_dashboard_leads_with_todays_sheet(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("manager_dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Today's daily sheet")
        self.assertContains(response, 'id="sales-sheet"')
        self.assertContains(response, f'name="add_{self.gilbeys.pk}"')
        body = response.content.decode()
        self.assertLess(
            body.index("Today's daily sheet"),
            body.index("Recent sales"),
        )

    def test_sale_form_renders(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("daily_sale_create"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "id_units_sold")

    def test_pricing_page_renders(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_pricing"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Gilbeys")

    def test_pricing_page_uses_responsive_table_wrappers(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_pricing"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "overflow-x-auto")
        self.assertContains(response, "max-w-full")
        self.assertContains(response, "min-h-0 min-w-0 flex-1 overflow-y-auto")

    def test_latest_trading_day_shop_names_link_to_shop_pages(self):
        DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, units_sold=Decimal("2"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
            recorded_by=self.fig_manager,
        )
        self.client.force_login(self.owner)
        response = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(response.status_code, 200)
        fig_link = f'href="{reverse("shop_detail", args=[self.fig_tree.pk])}"'
        empire_link = f'href="{reverse("shop_detail", args=[self.empire.pk])}"'
        body = response.content.decode()
        # Fig Tree appears in its shop card AND as a latest-day row link;
        # Empire has no sales yet, so only its card links to the shop page.
        self.assertEqual(body.count(fig_link), 2)
        self.assertEqual(body.count(empire_link), 1)

    def test_owner_sees_a_shop_with_no_sales_without_erroring(self):
        """Every shop gets a column in the 7-day table, even an empty one."""
        self.client.force_login(self.owner)
        response = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(len(response.context["trend_rows"]), 7)
        self.assertEqual(len(response.context["shop_rows"]), 2)


class AllTimeSummaryTests(BaseDataTestCase):
    """Lifetime totals/charts payloads, now served by the Product Report page."""

    def setUp(self):
        super().setUp()
        DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, units_sold=Decimal("2"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
            recorded_by=self.fig_manager,
        )
        DailySale.objects.create(
            shop=self.empire, product=self.gilbeys, units_sold=Decimal("10"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("600.00"),
            recorded_by=self.empire_manager,
        )

    def test_product_report_carries_the_chart_payload(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("product_report"))
        analytics = response.context["analytics"]

        # Per-shop profit comparison, best shop first.
        self.assertEqual(analytics["shop_profits"]["labels"], ["Empire Shop", "Fig Tree"])
        self.assertEqual(analytics["shop_profits"]["values"], [1500.0, 200.0])

        # One trend dataset per shop, one label per chart day.
        self.assertEqual(len(analytics["trend"]["datasets"]), 2)
        self.assertEqual(len(analytics["trend"]["labels"]), 30)
        self.assertEqual(response.context["week_profit"], Decimal("1700.00"))
        self.assertEqual(response.context["total_profit"], Decimal("1700.00"))
        self.assertContains(response, 'id="chart-shop-profit"')

        # The dashboard no longer renders these sections or payloads.
        dashboard = self.client.get(reverse("owner_dashboard"))
        self.assertNotIn("analytics", dashboard.context)
        self.assertNotIn("total_profit", dashboard.context)
        self.assertNotContains(dashboard, 'id="chart-shop-profit"')
        self.assertNotContains(dashboard, "Profit by shop — all time")

    def test_top_products_chart_lists_the_best_mover(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("product_report"))
        top = response.context["analytics"]["top_products"]
        self.assertEqual(top["labels"], ["Gilbeys · 250ml"])
        self.assertEqual(top["values"], [1700.0])

    def test_manager_dashboard_has_no_profit_or_trend_payload(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("manager_dashboard"))
        self.assertNotIn("trend", response.context)
        self.assertNotIn("today_profit", response.context)
        self.assertNotIn("total_profit", response.context)
        self.assertEqual(response.context["total_units"], Decimal("2"))
        self.assertNotContains(response, 'id="manager-trend"')
        self.assertNotContains(response, "chart-manager-trend")
        self.assertNotContains(response, "Daily profit")


class OrderListViewTests(BaseDataTestCase):
    """The owner's re-order page groups low-stock products into shop cards."""

    def setUp(self):
        super().setUp()
        for shop, product, total, closing in (
            (self.fig_tree, self.gilbeys, Decimal("10"), Decimal("2")),
            (self.fig_tree, self.blue_ice, Decimal("8"), Decimal("4")),
            (self.empire, self.gilbeys, Decimal("9"), Decimal("3")),
        ):
            DailySale.objects.create(
                shop=shop,
                product=product,
                total_stock=total,
                closing_stock=closing,
                recorded_by=(
                    self.fig_manager
                    if shop == self.fig_tree
                    else self.empire_manager
                ),
            )

    def test_shop_cards_expand_to_show_only_the_product_names(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("orders"))

        self.assertEqual(response.status_code, 200)
        groups = {group["shop"]: group for group in response.context["order_groups"]}
        self.assertEqual(
            [item["product"].name for item in groups[self.fig_tree]["items"]],
            ["Blue Ice", "Gilbeys"],
        )
        self.assertEqual(
            [item["product"].name for item in groups[self.empire]["items"]],
            ["Gilbeys"],
        )

        content = response.content.decode()
        self.assertIn("<details", content)
        self.assertIn("Products to buy", content)
        self.assertNotIn("Cost price", content)
        self.assertNotIn("Selling price", content)
        self.assertNotIn("Balance left", content)
        self.assertNotIn("Last stock update", content)


class ShopDetailViewTests(BaseDataTestCase):
    """The per-shop report page behind the owner dashboard's shop cards."""

    def setUp(self):
        super().setUp()
        # A dated sale three days ago and one today, both at Fig Tree.
        old = DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, units_sold=Decimal("1"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
            recorded_by=self.fig_manager,
        )
        DailySale.objects.filter(pk=old.pk).update(
            sale_date=timezone.localdate() - timedelta(days=3)
        )
        self.today_sale = DailySale.objects.create(
            shop=self.fig_tree, product=self.blue_ice, units_sold=Decimal("4"),
            unit_cost_at_sale=Decimal("150.00"), unit_price_at_sale=Decimal("200.00"),
            recorded_by=self.fig_manager,
        )
        # Empire sells a lot of Gilbeys.
        DailySale.objects.create(
            shop=self.empire, product=self.gilbeys, units_sold=Decimal("10"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("600.00"),
            recorded_by=self.empire_manager,
        )

    def test_owner_dashboard_cards_carry_no_figures(self):
        # Shop cards are plain links now; today/week figures live on each
        # shop's own page (see test_shop_report_shows_kpis_and_dated_rows).
        self.client.force_login(self.owner)
        response = self.client.get(reverse("owner_dashboard"))
        cards = {row["shop"].pk: row for row in response.context["shop_rows"]}
        for card in cards.values():
            self.assertEqual(set(card), {"shop"})
        self.assertNotContains(response, "All time KSh")

    def test_cards_link_to_the_shop_report(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("owner_dashboard"))
        self.assertContains(response, reverse("shop_detail", args=[self.fig_tree.pk]))

    def test_shop_report_shows_kpis_and_dated_rows(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_detail", args=[self.fig_tree.pk]))
        self.assertEqual(response.context["shop"], self.fig_tree)
        self.assertEqual(response.context["today_profit"], Decimal("200.00"))
        self.assertEqual(response.context["week_profit"], Decimal("300.00"))
        self.assertEqual(response.context["total_profit"], Decimal("300.00"))
        # One row per trading day, newest first.
        dates = [row["sale_date"] for row in response.context["day_rows"]]
        self.assertEqual(dates, sorted(dates, reverse=True))
        self.assertEqual(len(dates), 2)

    def test_each_day_names_the_staff_and_subtracts_expenses(self):
        """The daily rows carry who recorded sales that day and the net profit."""
        ShopExpense.objects.create(
            shop=self.fig_tree, expense_date=timezone.localdate(),
            description="Water", amount=Decimal("50.00"), recorded_by=self.fig_manager,
        )
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_detail", args=[self.fig_tree.pk]))
        today_row = response.context["day_rows"][0]
        self.assertEqual(today_row["sale_date"], timezone.localdate())
        self.assertEqual(today_row["staff"], "figtree")
        self.assertEqual(today_row["expenses"], Decimal("50.00"))
        self.assertEqual(today_row["net"], Decimal("150.00"))   # 200 profit - 50
        self.assertContains(response, "Balance carried forward")

    def test_today_cash_sheet_saves_and_derives_cash_and_balance(self):
        """M-Pesa is typed; cash and the carried balance are worked out."""
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("shop_detail", args=[self.fig_tree.pk]),
            {"mpesa": "120", "bill_out": "30", "bill_paid": "10"},
        )
        self.assertEqual(response.status_code, 302)
        record = ShopDailyCash.objects.get(
            shop=self.fig_tree, cash_date=timezone.localdate()
        )
        self.assertEqual(record.mpesa, Decimal("120.00"))

        page = self.client.get(reverse("shop_detail", args=[self.fig_tree.pk]))
        summary = page.context["cash_summary"]
        self.assertEqual(summary["total_sales"], Decimal("800.00"))  # 4 x Blue Ice
        self.assertEqual(summary["cash"], Decimal("680.00"))         # 800 - 120
        self.assertEqual(summary["balance"], Decimal("660.00"))      # 680 + 10 - 30

        # Posting again replaces the day instead of adding a second record.
        self.client.post(
            reverse("shop_detail", args=[self.fig_tree.pk]),
            {"mpesa": "100", "bill_out": "0", "bill_paid": "0"},
        )
        self.assertEqual(
            ShopDailyCash.objects.filter(shop=self.fig_tree).count(), 1
        )
        page = self.client.get(reverse("shop_detail", args=[self.fig_tree.pk]))
        self.assertEqual(page.context["cash_summary"]["cash"], Decimal("700.00"))

    def test_today_cash_sheet_rejects_a_negative_figure(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("shop_detail", args=[self.fig_tree.pk]),
            {"mpesa": "-5", "bill_out": "0", "bill_paid": "0"},
        )
        self.assertFalse(ShopDailyCash.objects.exists())

    def test_daily_sheet_shows_the_selected_date_only(self):
        """?date= picks the day whose product lines and totals are shown."""
        old_day = timezone.localdate() - timedelta(days=3)
        self.client.force_login(self.owner)
        page = self.client.get(
            reverse("shop_detail", args=[self.fig_tree.pk]),
            {"date": old_day.isoformat()},
        )
        self.assertEqual(page.context["selected_date"], old_day)
        self.assertFalse(page.context["is_today"])
        lines = page.context["day_sales"]
        self.assertEqual([line.product_id for line in lines], [self.gilbeys.pk])
        self.assertEqual(page.context["day_totals"]["revenue"], Decimal("550.00"))

        today_page = self.client.get(reverse("shop_detail", args=[self.fig_tree.pk]))
        self.assertEqual(
            [line.product_id for line in today_page.context["day_sales"]],
            [self.blue_ice.pk],
        )
        self.assertEqual(today_page.context["day_totals"]["revenue"], Decimal("800.00"))

    def test_daily_cards_cover_sales_expenses_and_net_profit_for_the_selected_date(self):
        """The three money cards follow ?date= and net profit subtracts expenses."""
        self.client.force_login(self.owner)
        today = timezone.localdate()
        ShopExpense.objects.create(
            shop=self.fig_tree, expense_date=today, description="Water",
            amount=Decimal("50.00"), recorded_by=self.fig_manager,
        )
        page = self.client.get(reverse("shop_detail", args=[self.fig_tree.pk]))
        cards = page.context["daily_cards"]
        self.assertEqual(cards["sales"], Decimal("800.00"))
        self.assertEqual(cards["expenses"], Decimal("50.00"))
        self.assertEqual(cards["profit"], Decimal("150.00"))
        self.assertContains(page, "Daily sales")
        self.assertContains(page, "Daily expenses")
        self.assertContains(page, "Daily profit")

        old_day = today - timedelta(days=3)
        old_page = self.client.get(
            reverse("shop_detail", args=[self.fig_tree.pk]),
            {"date": old_day.isoformat()},
        )
        old_cards = old_page.context["daily_cards"]
        self.assertEqual(old_cards["sales"], Decimal("550.00"))
        self.assertEqual(old_cards["expenses"], Decimal("0.00"))
        self.assertEqual(old_cards["profit"], Decimal("100.00"))

    def test_most_sold_products_are_ranked_by_units(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_detail", args=[self.fig_tree.pk]))
        top = response.context["top_products"]
        self.assertEqual(top[0]["product_id"], self.blue_ice.pk)   # 4 units
        self.assertEqual(top[1]["product_id"], self.gilbeys.pk)   # 1 unit

    def test_in_shop_comparison_limits_and_scopes_products(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("shop_detail", args=[self.fig_tree.pk]),
            {"compare": [self.gilbeys.pk, self.blue_ice.pk]},
        )
        compared = [p["product_id"] for p in response.context["comparison_data"]]
        self.assertEqual(compared, [self.gilbeys.pk, self.blue_ice.pk])
        # Blue Ice (second dataset) sold today; Gilbeys sold three days ago.
        self.assertEqual(response.context["comparison_chart"]["datasets"][1]["data"][-1], 200.0)

    def test_comparison_only_offers_the_shop_own_products(self):
        """A product the shop does not stock is quietly dropped."""
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("shop_detail", args=[self.empire.pk]),
            {"compare": [self.gilbeys.pk, self.blue_ice.pk]},  # Blue Ice not stocked
        )
        compared = [p["product_id"] for p in response.context["comparison_data"]]
        self.assertEqual(compared, [self.gilbeys.pk])

    def test_dated_table_is_paginated(self):
        for day in range(2, 45):
            sale = DailySale.objects.create(
                shop=self.fig_tree, product=self.gilbeys, units_sold=Decimal("1"),
                unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
                recorded_by=self.fig_manager,
            )
            DailySale.objects.filter(pk=sale.pk).update(
                sale_date=timezone.localdate() - timedelta(days=day)
            )
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_detail", args=[self.fig_tree.pk]))
        self.assertTrue(response.context["is_paginated"])
        self.assertLessEqual(len(response.context["day_rows"]), 30)

    def test_a_manager_is_refused(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("shop_detail", args=[self.empire.pk]))
        self.assertEqual(response.status_code, 403)

    def test_anonymous_is_redirected(self):
        response = self.client.get(reverse("shop_detail", args=[self.fig_tree.pk]))
        self.assertEqual(response.status_code, 302)

    def test_csv_export_lists_days_and_products(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_report_csv", args=[self.fig_tree.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")

        content = response.content.decode()
        self.assertIn("Fig Tree — profit report", content)
        self.assertIn("Most sold", content)
        self.assertIn("Daily totals", content)
        self.assertIn("Shop totals", content)
        self.assertIn("200.00", content)   # today's Blue Ice profit


class ShopPricingFilterTests(BaseDataTestCase):
    """The per-shop view of the price editor."""

    def test_without_a_filter_every_shop_is_shown(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_pricing"))
        self.assertEqual(
            set(response.context["grouped_products"]), {self.fig_tree, self.empire}
        )
        self.assertIsNone(response.context["current_shop"])

    def test_with_a_shop_only_that_card_is_shown(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_pricing"), {"shop": self.fig_tree.pk})
        self.assertEqual(set(response.context["grouped_products"]), {self.fig_tree})
        self.assertEqual(response.context["current_shop"], self.fig_tree)

    def test_a_manager_is_refused(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("shop_pricing"), {"shop": self.fig_tree.pk})
        self.assertEqual(response.status_code, 403)


class ProductComparisonFeatureTests(BaseDataTestCase):
    """Search-driven product A vs product B comparisons."""

    def setUp(self):
        super().setUp()
        DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, units_sold=Decimal("2"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
            recorded_by=self.fig_manager,
        )
        DailySale.objects.create(
            shop=self.empire, product=self.gilbeys, units_sold=Decimal("10"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("600.00"),
            recorded_by=self.empire_manager,
        )
        DailySale.objects.create(
            shop=self.fig_tree, product=self.blue_ice, units_sold=Decimal("4"),
            unit_cost_at_sale=Decimal("150.00"), unit_price_at_sale=Decimal("200.00"),
            recorded_by=self.fig_manager,
        )

    def test_product_a_and_b_search_fields_compare_two_products(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("product_comparison"),
            {"product_a": self.gilbeys.pk, "product_b": self.blue_ice.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["product_id"] for item in response.context["comparison_data"]],
            [self.gilbeys.pk, self.blue_ice.pk],
        )
        self.assertEqual(response.context["scope_name"], "All shops")

    def test_single_shop_scope_filters_product_pair_comparison(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("product_comparison"),
            {"product_a": self.gilbeys.pk, "product_b": self.blue_ice.pk, "shop": self.fig_tree.pk},
        )
        self.assertEqual(response.context["selected_shop"], self.fig_tree)
        self.assertEqual(response.context["scope_name"], self.fig_tree.name)
        self.assertEqual(
            [cell["shop"].pk for cell in response.context["comparison_data"][0]["shop_cells"]],
            [self.fig_tree.pk],
        )

    def test_category_label_from_product_suggestions_resolves_in_single_shop_scope(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("product_comparison"),
            {
                "product_a": "Gilbeys — 250ml",
                "product_b": "Blue Ice — 250ml",
                "shop": self.empire.pk,
            },
        )
        self.assertEqual(
            [item["product_id"] for item in response.context["comparison_data"]],
            [self.gilbeys.pk, self.blue_ice.pk],
        )
        self.assertEqual(response.context["selected_shop"], self.empire)
        self.assertEqual(response.context["comparison_data"][0]["total_profit"], Decimal("1500.00"))

    def test_selected_date_range_filters_comparison_totals_and_trend(self):
        today = timezone.localdate()
        old_sale = DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, units_sold=Decimal("1"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
            recorded_by=self.fig_manager,
        )
        DailySale.objects.filter(pk=old_sale.pk).update(sale_date=today - timedelta(days=10))

        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("product_comparison"),
            {
                "product_a": self.gilbeys.pk,
                "product_b": self.blue_ice.pk,
                "start_date": (today - timedelta(days=1)).isoformat(),
                "end_date": today.isoformat(),
            },
        )

        gilbeys = response.context["comparison_data"][0]
        self.assertEqual(gilbeys["total_profit"], Decimal("1700.00"))
        self.assertEqual(response.context["chart_data"]["labels"], [
            (today - timedelta(days=1)).strftime("%d %b %Y"),
            today.strftime("%d %b %Y"),
        ])
        self.assertEqual(response.context["chart_data"]["datasets"][0]["data"], [0.0, 1700.0])

    def test_comparison_csv_uses_the_selected_shop_and_dates(self):
        today = timezone.localdate()
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("product_comparison_csv"),
            {
                "product_a": self.gilbeys.pk,
                "shop": self.fig_tree.pk,
                "start_date": today.isoformat(),
                "end_date": today.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        csv_text = response.content.decode()
        self.assertIn("Product,Category,Shop,From,To,Units,Revenue,Profit", csv_text)
        self.assertIn(f"Gilbeys,250ml,Fig Tree,{today.isoformat()},{today.isoformat()},2.00,1100.00,200.00", csv_text)
        self.assertNotIn("Empire Shop", csv_text)


class ProductReportTests(BaseDataTestCase):
    """The all-products cross-shop report page and its CSV export."""

    def setUp(self):
        super().setUp()
        DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, units_sold=Decimal("2"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
            recorded_by=self.fig_manager,
        )
        DailySale.objects.create(
            shop=self.empire, product=self.gilbeys, units_sold=Decimal("10"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("600.00"),
            recorded_by=self.empire_manager,
        )
        # Blue Ice is stocked but has never sold anywhere.

    def test_reports_page_keeps_downloads_and_all_time_summary(self):
        """Downloads stay in the filter form; removed sections stay removed."""
        self.client.force_login(self.owner)
        response = self.client.get(reverse("product_report"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'formaction="{reverse("product_report_csv")}"')
        self.assertContains(response, f'formaction="{reverse("all_shops_profit_workbook")}"')
        self.assertContains(response, 'id="reportFilterForm"')
        self.assertContains(response, "All-time summary")
        self.assertContains(response, 'id="chart-shop-profit"')
        self.assertNotContains(response, 'name="open_sheet_shop"')
        self.assertNotContains(response, "Daily profit sheet")
        self.assertNotContains(response, "Daily sales preview")
        self.assertNotContains(response, "Stock added")

    def test_rows_split_each_product_by_shop(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("product_report"))
        rows = {row["product"].pk: row for row in response.context["rows"]}

        cells = {cell["shop"].pk: cell for cell in rows[self.gilbeys.pk]["shop_cells"]}
        self.assertEqual(cells[self.fig_tree.pk]["profit"], Decimal("200.00"))
        self.assertEqual(cells[self.empire.pk]["profit"], Decimal("1500.00"))
        self.assertEqual(rows[self.gilbeys.pk]["total_profit"], Decimal("1700.00"))

        # Best mover comes first.
        self.assertEqual(response.context["rows"][0]["product"], self.gilbeys)

    def test_selected_period_filters_per_product_profit_table(self):
        today = timezone.localdate()
        earlier = today - timedelta(days=4)
        previous_sale = DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            units_sold=Decimal("1"),
            unit_cost_at_sale=Decimal("450.00"),
            unit_price_at_sale=Decimal("550.00"),
            recorded_by=self.fig_manager,
        )
        DailySale.objects.filter(pk=previous_sale.pk).update(sale_date=earlier)

        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("product_report"),
            {"start_date": today.isoformat(), "end_date": today.isoformat()},
        )
        row = next(item for item in response.context["rows"] if item["product"] == self.gilbeys)
        cells = {cell["shop"].pk: cell for cell in row["shop_cells"]}
        self.assertEqual(cells[self.fig_tree.pk]["profit"], Decimal("200.00"))
        self.assertEqual(cells[self.empire.pk]["profit"], Decimal("1500.00"))
        self.assertEqual(row["total_profit"], Decimal("1700.00"))
        self.assertContains(response, f"{today.isoformat()} to {today.isoformat()}")

        csv_response = self.client.get(
            reverse("product_report_csv"),
            {"start_date": today.isoformat(), "end_date": today.isoformat()},
        )
        csv_rows = streamed_csv(csv_response).splitlines()
        self.assertEqual(csv_rows[0], f"From,{today.isoformat()},To,{today.isoformat()}")
        self.assertEqual(
            csv_rows[1],
            "Date,Shop,Product,Category,Units Sold,Revenue (KSh),Profit (KSh)",
        )
        self.assertIn(",10.00,6000.00,1500.00", ",".join(csv_rows))
        self.assertIn(",2.00,1100.00,200.00", ",".join(csv_rows))

    def test_products_with_no_sales_are_included_with_zero_cells(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("product_report"))
        row = next(
            row for row in response.context["rows"] if row["product"] == self.blue_ice
        )
        self.assertEqual(row["total_profit"], Decimal("0.00"))
        self.assertTrue(all(cell["profit"] == Decimal("0.00") for cell in row["shop_cells"]))

    def test_shop_totals_footer_matches_the_column_sums(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("product_report"))
        totals = {t["shop"].pk: t["profit"] for t in response.context["shop_totals"]}
        self.assertEqual(totals[self.fig_tree.pk], Decimal("200.00"))
        self.assertEqual(totals[self.empire.pk], Decimal("1500.00"))
        self.assertEqual(response.context["grand_total"], Decimal("1700.00"))

    def test_a_manager_cannot_access_product_report(self):
        """The cross-shop report is owner-only."""
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("product_report"))
        self.assertEqual(response.status_code, 403)

    def test_csv_export_streams_daily_sales_by_shop(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("product_report_csv"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")

        csv_text = streamed_csv(response)
        lines = csv_text.splitlines()
        self.assertEqual(
            lines[1],
            "Date,Shop,Product,Category,Units Sold,Revenue (KSh),Profit (KSh)",
        )
        empire_row = next(line for line in lines if ",Empire Shop,Gilbeys," in line)
        fig_tree_row = next(line for line in lines if ",Fig Tree,Gilbeys," in line)
        self.assertIn(",10.00,6000.00,1500.00", empire_row)
        self.assertIn(",2.00,1100.00,200.00", fig_tree_row)
        self.assertNotIn("Blue Ice", csv_text)

    def test_csv_export_refuses_a_manager(self):
        self.client.force_login(self.fig_manager)
        self.assertEqual(self.client.get(reverse("product_report_csv")).status_code, 403)

    def test_daily_sales_workbook_matches_the_filtered_rows(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("all_shops_profit_workbook"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        workbook = openpyxl.load_workbook(BytesIO(response.content), data_only=True)
        today = timezone.localdate()
        self.assertEqual(workbook.sheetnames, [today.isoformat()])

        values = list(workbook[today.isoformat()].values)
        self.assertEqual(values[0], (f"Date {today.isoformat()}", None, None, None, None, None))
        rows = values[2:4]
        self.assertEqual({row[0] for row in rows}, {"Gilbeys"})
        empire_row = next(row for row in rows if row[2] == "Empire Shop")
        fig_tree_row = next(row for row in rows if row[2] == "Fig Tree")
        self.assertEqual(empire_row[3], 10)
        self.assertEqual(empire_row[4], 6000)
        self.assertEqual(empire_row[5], 1500)
        self.assertEqual(fig_tree_row[3], 2)
        self.assertEqual(fig_tree_row[4], 1100)
        self.assertEqual(fig_tree_row[5], 200)
        self.assertEqual(values[4], ("Total", None, None, 12, 7100, 1700))

    def test_all_shops_profit_workbook_refuses_a_manager(self):
        self.client.force_login(self.fig_manager)
        self.assertEqual(
            self.client.get(reverse("all_shops_profit_workbook")).status_code, 403
        )

    def test_selected_date_range_filters_the_workbook(self):
        today = timezone.localdate()
        older_day = today - timedelta(days=3)
        old_sale = DailySale.objects.create(
            shop=self.fig_tree, product=self.blue_ice, units_sold=Decimal("2"),
            unit_cost_at_sale=Decimal("150.00"), unit_price_at_sale=Decimal("200.00"),
            recorded_by=self.fig_manager,
        )
        DailySale.objects.filter(pk=old_sale.pk).update(sale_date=older_day)
        self.client.force_login(self.owner)
        params = {"start_date": today.isoformat(), "end_date": today.isoformat()}

        preview = self.client.get(reverse("product_report"), params)
        self.assertEqual(preview.context["profit_start_date"], today.isoformat())
        self.assertEqual(preview.context["profit_end_date"], today.isoformat())
        self.assertContains(preview, f"{today.isoformat()} to {today.isoformat()}")
        self.assertNotContains(preview, "Daily sales preview")

        response = self.client.get(reverse("all_shops_profit_workbook"), params)
        self.assertIn(today.strftime("%Y%m%d"), response["Content-Disposition"])
        workbook = openpyxl.load_workbook(BytesIO(response.content), data_only=True)
        self.assertEqual(workbook.sheetnames, [today.isoformat()])
        sales_rows = list(workbook[today.isoformat()].values)[2:4]
        self.assertEqual(len(sales_rows), 2)
        self.assertEqual({row[0] for row in sales_rows}, {"Gilbeys"})

    def test_workbook_has_one_sheet_per_filtered_date_and_only_selected_products(self):
        DailySale.objects.create(
            shop=self.fig_tree, product=self.blue_ice, units_sold=Decimal("5"),
            unit_cost_at_sale=Decimal("150.00"), unit_price_at_sale=Decimal("200.00"),
            recorded_by=self.fig_manager,
        )
        self.client.force_login(self.owner)
        today = timezone.localdate()
        start = today - timedelta(days=9)
        params = {
            "start_date": start.isoformat(),
            "end_date": today.isoformat(),
            "products": [self.gilbeys.pk],
        }

        response = self.client.get(reverse("all_shops_profit_workbook"), params)
        workbook = openpyxl.load_workbook(BytesIO(response.content), data_only=True)
        expected_sheets = [(start + timedelta(days=index)).isoformat() for index in range(10)]
        self.assertEqual(workbook.sheetnames, expected_sheets)

        product_cells = []
        for sheet in workbook.worksheets:
            for row in list(sheet.values)[2:]:
                if row[0] not in ("Total", "No sales recorded."):
                    product_cells.append(row[0])
        self.assertEqual(set(product_cells), {"Gilbeys"})

        csv_text = streamed_csv(self.client.get(reverse("product_report_csv"), params))
        self.assertNotIn("Blue Ice", csv_text)


class ShopPricingTests(BaseDataTestCase):
    """The owner's inline price editor."""

    def test_owner_can_update_prices_and_the_profit_column_follows(self):
        self.client.force_login(self.owner)
        card = ShopProduct.objects.get(shop=self.fig_tree, product=self.gilbeys)
        self.client.post(
            reverse("shop_pricing"),
            {
                f"shop_product-{card.pk}-cost_price": "400.00",
                f"shop_product-{card.pk}-selling_price": "700.00",
                f"shop_product-{card.pk}-is_active": "on",
            },
        )
        card.refresh_from_db()
        self.assertEqual(card.cost_price, Decimal("400.00"))
        self.assertEqual(card.selling_price, Decimal("700.00"))
        self.assertEqual(card.unit_profit, Decimal("300.00"))

    def test_prices_are_grouped_by_shop(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_pricing"))
        grouped = response.context["grouped_products"]
        self.assertEqual(set(grouped), {self.fig_tree, self.empire})
        self.assertEqual(len(grouped[self.fig_tree]), 2)

    def test_new_product_is_added_to_every_shop_with_zero_prices(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("shop_pricing"),
            {"new_product_name": "Fanta", "new_product_category": "Soda"},
        )
        self.assertRedirects(
            response, reverse("shop_pricing"), fetch_redirect_response=False
        )

        # Categories are matched case-insensitively against the ones already in
        # use (the price list spells this one "soda"), so typing "Soda" joins
        # that section instead of creating a second one that sorts elsewhere.
        product = MasterProduct.objects.get(name="Fanta", category="soda")
        for shop in (self.fig_tree, self.empire):
            card = ShopProduct.objects.get(shop=shop, product=product)
            self.assertEqual(card.cost_price, Decimal("0.00"))
            self.assertEqual(card.selling_price, Decimal("0.00"))
            self.assertTrue(card.is_active)

        page = self.client.get(reverse("shop_pricing"))
        messages = [str(message) for message in page.context["messages"]]
        self.assertTrue(
            any("Set its prices on each shop card" in message for message in messages),
            messages,
        )

        self.client.force_login(self.fig_manager)
        sheet = self.client.get(reverse("daily_sales_sheet"))
        self.assertIn("Fanta", {row["product"].name for row in sheet.context["rows"]})
        self.assertContains(sheet, "needs pricing")

    def test_products_added_from_the_common_sheet_are_marked_manual(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("shop_pricing"),
            {"new_product_name": "Cigarettes Pack", "new_product_category": "cigarettes"},
        )
        product = MasterProduct.objects.get(name="Cigarettes Pack", category="cigarettes")
        self.assertTrue(product.is_manual)

    def test_a_new_category_can_be_created_with_a_product(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("shop_pricing"),
            {
                "new_product_name": "Juice",
                "new_product_category": "__new__",
                "new_category_name": "Drinks",
            },
        )
        self.assertRedirects(
            response, reverse("shop_pricing"), fetch_redirect_response=False
        )
        product = MasterProduct.objects.get(name="Juice", category="Drinks")
        self.assertEqual(ShopProduct.objects.filter(product=product).count(), 2)

        page = self.client.get(reverse("shop_pricing"))
        self.assertContains(page, "+ New category…")
        self.assertIn("Drinks", page.context["categories"])

    def test_save_with_unchanged_prices_writes_nothing(self):
        self.client.force_login(self.owner)
        card = ShopProduct.objects.get(shop=self.fig_tree, product=self.gilbeys)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(reverse("shop_pricing"), {
                f"shop_product-{card.pk}-cost_price": str(card.cost_price),
                f"shop_product-{card.pk}-selling_price": str(card.selling_price),
                f"shop_product-{card.pk}-is_active": "on",
            })
        self.assertEqual(response.status_code, 302)
        updates = [
            q["sql"] for q in ctx.captured_queries
            if q["sql"].startswith("UPDATE") and "tracker_shopproduct" in q["sql"]
        ]
        self.assertEqual(updates, [])

    def test_save_updates_only_changed_cards_in_one_statement(self):
        self.client.force_login(self.owner)
        changed = ShopProduct.objects.get(shop=self.fig_tree, product=self.gilbeys)
        untouched = ShopProduct.objects.get(shop=self.fig_tree, product=self.blue_ice)
        with CaptureQueriesContext(connection) as ctx:
            self.client.post(reverse("shop_pricing"), {
                f"shop_product-{changed.pk}-cost_price": "400.00",
                f"shop_product-{changed.pk}-selling_price": str(changed.selling_price),
                f"shop_product-{changed.pk}-is_active": "on",
                f"shop_product-{untouched.pk}-cost_price": str(untouched.cost_price),
                f"shop_product-{untouched.pk}-selling_price": str(untouched.selling_price),
                f"shop_product-{untouched.pk}-is_active": "on",
            })
        updates = [
            q["sql"] for q in ctx.captured_queries
            if q["sql"].startswith("UPDATE") and "tracker_shopproduct" in q["sql"]
        ]
        self.assertEqual(len(updates), 1)
        changed.refresh_from_db()
        self.assertEqual(changed.cost_price, Decimal("400.00"))
        untouched.refresh_from_db()
        self.assertEqual(untouched.cost_price, Decimal("150.00"))

    def test_common_sheet_categories_resolve_once_for_all_rows(self):
        self.client.force_login(self.owner)
        payload = {
            "new_product_name": "Bulk Test Soda",
            "new_product_category": "soda",
            "new_product_cost_price": "10",
            "new_product_selling_price": "20",
        }
        for product in (self.gilbeys, self.blue_ice):
            payload[f"master-{product.pk}-name"] = product.name
            payload[f"master-{product.pk}-category"] = product.category
            payload[f"master-{product.pk}-cost_price"] = ""
            payload[f"master-{product.pk}-selling_price"] = ""
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(reverse("shop_pricing"), payload)
        self.assertEqual(response.status_code, 302)
        category_queries = [
            q["sql"] for q in ctx.captured_queries if "tracker_productcategory" in q["sql"]
        ]
        self.assertEqual(len(category_queries), 1)
        self.assertTrue(MasterProduct.objects.filter(name="Bulk Test Soda").exists())

    def test_a_manager_cannot_save_prices(self):
        self.client.force_login(self.fig_manager)
        card = ShopProduct.objects.get(shop=self.fig_tree, product=self.gilbeys)
        response = self.client.post(
            reverse("shop_pricing"),
            {
                f"shop_product-{card.pk}-cost_price": "1.00",
                f"shop_product-{card.pk}-selling_price": "2.00",
            },
        )
        self.assertEqual(response.status_code, 403)
        card.refresh_from_db()
        self.assertEqual(card.cost_price, Decimal("450.00"))


class CommonSheetActionTests(BaseDataTestCase):
    """Searching, editing and deleting items on the Common product sheet."""

    def test_an_items_edit_button_moves_it_to_another_category(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("shop_pricing"),
            {
                "shop": self.fig_tree.pk,
                "action": f"edit_master:{self.gilbeys.pk}",
                f"master-{self.gilbeys.pk}-name": "Gilbeys 250ml",
                f"master-{self.gilbeys.pk}-category": "350ml",
            },
        )
        self.assertRedirects(
            response,
            f"{reverse('shop_pricing')}?shop={self.fig_tree.pk}",
            fetch_redirect_response=False,
        )
        self.gilbeys.refresh_from_db()
        self.assertEqual(self.gilbeys.name, "Gilbeys 250ml")
        self.assertEqual(self.gilbeys.category, "350ml")

    def test_a_category_can_be_renamed_for_every_item(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("shop_pricing"),
            {"action": "rename_category:250ml", "cat_new_250ml": "250 ml"},
        )
        self.assertRedirects(
            response, reverse("shop_pricing"), fetch_redirect_response=False
        )
        self.assertFalse(MasterProduct.objects.filter(category="250ml").exists())
        self.assertEqual(MasterProduct.objects.filter(category="250 ml").count(), 2)

    def test_deleting_a_category_moves_its_items(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("shop_pricing"),
            {"action": "delete_category:250ml", "cat_move_250ml": ""},
        )
        self.assertRedirects(
            response, reverse("shop_pricing"), fetch_redirect_response=False
        )
        self.assertFalse(MasterProduct.objects.filter(category="250ml").exists())
        self.assertEqual(MasterProduct.objects.filter(category="").count(), 2)

    def test_opening_the_sheet_does_not_create_missing_price_cards(self):
        # Reading a sheet must not write to the catalogue on every page load.
        self.assertFalse(
            ShopProduct.objects.filter(shop=self.empire, product=self.blue_ice).exists()
        )
        context = build_daily_sheet_context(self.empire)
        self.assertNotIn("Blue Ice", {row["product"].name for row in context["rows"]})
        self.assertFalse(
            ShopProduct.objects.filter(shop=self.empire, product=self.blue_ice).exists()
        )

    def test_the_missing_items_button_prices_every_shop(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("shop_pricing"), {"action": "sync_catalogue"}
        )
        self.assertRedirects(
            response, reverse("shop_pricing"), fetch_redirect_response=False
        )
        for shop in (self.fig_tree, self.empire):
            self.assertTrue(
                ShopProduct.objects.filter(shop=shop, product=self.blue_ice).exists()
            )

    def _hide_everywhere(self, product):
        """Give every shop an inactive card, the way the price import can."""
        for shop in Shop.objects.all():
            ShopProduct.objects.get_or_create(
                shop=shop,
                product=product,
                defaults={"cost_price": Decimal("0.00"), "selling_price": Decimal("0.00")},
            )
        ShopProduct.objects.filter(product=product).update(is_active=False)

    def test_a_hidden_item_is_flagged_and_can_be_shown_again(self):
        self._hide_everywhere(self.blue_ice)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("shop_pricing"))
        self.assertIn(self.blue_ice.pk, page.context["hidden_ids"])
        self.assertContains(page, f"restore_product:{self.blue_ice.pk}")
        self.assertNotIn(
            "Blue Ice",
            {row["product"].name for row in build_daily_sheet_context(self.fig_tree)["rows"]},
        )

        response = self.client.post(
            reverse("shop_pricing"),
            {"action": f"restore_product:{self.blue_ice.pk}"},
        )
        self.assertRedirects(
            response, reverse("shop_pricing"), fetch_redirect_response=False
        )
        self.assertTrue(
            all(
                card.is_active
                for card in ShopProduct.objects.filter(product=self.blue_ice)
            )
        )
        self.assertIn(
            "Blue Ice",
            {row["product"].name for row in build_daily_sheet_context(self.fig_tree)["rows"]},
        )

    def test_the_hidden_items_button_shows_every_hidden_item(self):
        self._hide_everywhere(self.blue_ice)
        self.client.force_login(self.owner)
        self.assertContains(
            self.client.get(reverse("shop_pricing")), "restore_hidden"
        )
        self.client.post(reverse("shop_pricing"), {"action": "restore_hidden"})
        self.assertTrue(
            all(
                card.is_active
                for card in ShopProduct.objects.filter(product=self.blue_ice)
            )
        )
        self.assertNotContains(
            self.client.get(reverse("shop_pricing")), "restore_hidden"
        )

    def test_the_page_offers_search_and_category_controls(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("shop_pricing"))
        self.assertContains(page, 'id="master-search"')
        self.assertContains(page, "edit_master:")
        self.assertContains(page, "delete_category:")

    def test_the_shop_page_gives_an_item_its_missing_card(self):
        """Opening one shop's page heals its catalogue before listing it."""
        ShopProduct.objects.filter(shop=self.fig_tree, product=self.blue_ice).delete()
        self.client.force_login(self.owner)
        page = self.client.get(
            reverse("shop_pricing"), {"shop": self.fig_tree.pk}
        )
        self.assertEqual(page.status_code, 200)
        self.assertTrue(
            ShopProduct.objects.filter(
                shop=self.fig_tree, product=self.blue_ice
            ).exists()
        )


class ShopProfitSheetTests(BaseDataTestCase):
    """Manual daily quantities and expense deductions stay shop-scoped."""

    def test_owner_records_units_and_expense_for_selected_shop_and_date(self):
        self.client.force_login(self.owner)
        day = timezone.localdate() - timedelta(days=2)
        url = reverse("shop_profit_sheet", args=[self.fig_tree.pk])
        response = self.client.post(
            url,
            {"date": day.isoformat(), "action": "save_sales", f"units_{self.gilbeys.pk}": "4"},
        )
        self.assertRedirects(response, f"{url}?date={day.isoformat()}")

        sale = DailySale.objects.get(
            shop=self.fig_tree, product=self.gilbeys, sale_date=day,
            is_profit_sheet_entry=True,
        )
        self.assertEqual(sale.recorded_by, self.owner)
        self.assertEqual(sale.units_sold, Decimal("4"))
        self.assertEqual(sale.total_revenue, Decimal("2200.00"))
        self.assertEqual(sale.profit, Decimal("400.00"))

        self.client.post(
            url,
            {
                "date": day.isoformat(), "action": "add_expense",
                "description": "Transport", "amount": "75.00",
            },
        )
        response = self.client.get(url, {"date": day.isoformat()})
        self.assertEqual(response.context["gross_profit"], Decimal("400.00"))
        self.assertEqual(response.context["expense_total"], Decimal("75.00"))
        self.assertEqual(response.context["net_profit"], Decimal("325.00"))

    def test_manager_cannot_open_or_write_to_the_profit_sheet(self):
        self.client.force_login(self.fig_manager)
        day = timezone.localdate()
        for shop in (self.fig_tree, self.empire):
            url = reverse("shop_profit_sheet", args=[shop.pk])
            self.assertEqual(self.client.get(url).status_code, 403)
            response = self.client.post(
                url,
                {"date": day.isoformat(), "action": "save_sales",
                 f"units_{self.gilbeys.pk}": "4"},
            )
            self.assertEqual(response.status_code, 403)
        self.assertFalse(DailySale.objects.filter(is_profit_sheet_entry=True).exists())

    def test_manual_quantities_update_instead_of_double_counting(self):
        self.client.force_login(self.owner)
        day = timezone.localdate()
        url = reverse("shop_profit_sheet", args=[self.fig_tree.pk])
        for quantity in ("4", "2"):
            self.client.post(
                url,
                {"date": day.isoformat(), "action": "save_sales", f"units_{self.gilbeys.pk}": quantity},
            )
        self.assertEqual(
            DailySale.objects.filter(shop=self.fig_tree, product=self.gilbeys, sale_date=day,
                                     is_profit_sheet_entry=True).count(),
            1,
        )
        saved = DailySale.objects.get(
            shop=self.fig_tree, product=self.gilbeys, sale_date=day,
            is_profit_sheet_entry=True,
        )
        self.assertEqual(saved.profit, Decimal("200.00"))
        self.assertEqual(saved.recorded_by, self.owner)

    def test_manager_cannot_write_to_any_shop(self):
        self.client.force_login(self.fig_manager)
        day = timezone.localdate()
        for shop in (self.fig_tree, self.empire):
            response = self.client.post(
                reverse("shop_profit_sheet", args=[shop.pk]),
                {"date": day.isoformat(), "action": "save_sales",
                 f"units_{self.gilbeys.pk}": "3"},
            )
            self.assertEqual(response.status_code, 403)
        self.assertFalse(DailySale.objects.filter(is_profit_sheet_entry=True).exists())

    def test_owner_can_open_and_record_for_the_selected_shop(self):
        self.client.force_login(self.owner)
        day = timezone.localdate()
        url = reverse("shop_profit_sheet", args=[self.empire.pk])
        response = self.client.get(url, {"date": day.isoformat()})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["shop"], self.empire)
        self.client.post(
            url,
            {"date": day.isoformat(), "action": "save_sales", f"units_{self.gilbeys.pk}": "2"},
        )
        self.assertTrue(
            DailySale.objects.filter(shop=self.empire, product=self.gilbeys,
                                     is_profit_sheet_entry=True).exists()
        )

    def test_daily_expense_totals_replace_existing_amount_and_calculate_net_profit(self):
        start = timezone.localdate() - timedelta(days=2)
        middle = start + timedelta(days=1)
        end = start + timedelta(days=2)
        ShopExpense.objects.create(
            shop=self.fig_tree,
            expense_date=middle,
            description="Previously recorded",
            amount=Decimal("20.00"),
            recorded_by=self.fig_manager,
        )
        legacy_expense = ShopExpense.objects.create(
            shop=self.fig_tree,
            expense_date=middle,
            description="Legacy expense",
            amount=Decimal("5.00"),
            recorded_by=self.fig_manager,
            legacy_source_id=91001,
        )
        self.client.force_login(self.owner)
        url = reverse("shop_profit_sheet", args=[self.fig_tree.pk])
        response = self.client.get(
            url,
            {"date": end.isoformat()},
        )
        self.assertEqual(len(response.context["expense_range_rows"]), 1)
        self.assertEqual(response.context["expense_range_rows"][0]["existing_total"], Decimal("0.00"))

        response = self.client.post(
            url,
            {
                "date": end.isoformat(),
                "action": "calculate_daily_profit",
                f"expense_total_{end.isoformat()}": "250.00",
                f"units_{self.gilbeys.pk}": "2",
            },
        )
        self.assertRedirects(
            response,
            f"{url}?date={end.isoformat()}",
        )
        totals = dict(
            ShopExpense.objects.filter(shop=self.fig_tree, expense_date__range=(start, end))
            .values_list("expense_date")
            .annotate(total=Sum("amount"))
        )
        self.assertEqual(totals[end], Decimal("250.00"))
        self.assertEqual(totals[middle], Decimal("25.00"))
        self.assertNotIn(start, totals)
        legacy_expense.refresh_from_db()
        self.assertEqual(legacy_expense.legacy_source_id, 91001)

        saved = ShopDailyProfit.objects.get(shop=self.fig_tree, profit_date=end)
        self.assertEqual(saved.sales_revenue, Decimal("1100.00"))
        self.assertEqual(saved.product_cost, Decimal("900.00"))
        self.assertEqual(saved.gross_profit, Decimal("200.00"))
        self.assertEqual(saved.expense_total, Decimal("250.00"))
        self.assertEqual(saved.net_profit, Decimal("-50.00"))
        self.assertEqual(saved.calculated_by, self.owner)

        end_sale = DailySale.objects.get(
            shop=self.fig_tree,
            product=self.gilbeys,
            sale_date=end,
            is_profit_sheet_entry=True,
        )
        self.assertEqual(end_sale.units_sold, Decimal("2"))
        end_summary = ShopDailyProfit.objects.get(shop=self.fig_tree, profit_date=end)
        self.assertEqual(end_summary.sales_revenue, Decimal("1100.00"))
        self.assertEqual(end_summary.expense_total, Decimal("250.00"))
        self.assertEqual(end_summary.net_profit, Decimal("-50.00"))

        refreshed = self.client.get(url, {"date": end.isoformat()})
        self.assertEqual(refreshed.context["net_profit"], Decimal("-50.00"))
        self.assertEqual(refreshed.context["saved_daily_profit"], saved)

    def test_saved_daily_profit_includes_sales_and_persists_historical_snapshot(self):
        day = timezone.localdate() - timedelta(days=4)
        DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            sale_date=day,
            units_sold=Decimal("2"),
            unit_cost_at_sale=Decimal("450.00"),
            unit_price_at_sale=Decimal("550.00"),
            is_profit_sheet_entry=True,
            recorded_by=self.fig_manager,
        )
        self.client.force_login(self.owner)
        url = reverse("shop_profit_sheet", args=[self.fig_tree.pk])
        response = self.client.post(
            url,
            {
                "date": day.isoformat(),
                "action": "calculate_daily_profit",
                "expense_start": day.isoformat(),
                "expense_end": day.isoformat(),
                f"expense_total_{day.isoformat()}": "50.00",
            },
        )
        self.assertEqual(response.status_code, 302)
        record = ShopDailyProfit.objects.get(shop=self.fig_tree, profit_date=day)
        self.assertEqual(record.sales_revenue, Decimal("1100.00"))
        self.assertEqual(record.product_cost, Decimal("900.00"))
        self.assertEqual(record.gross_profit, Decimal("200.00"))
        self.assertEqual(record.expense_total, Decimal("50.00"))
        self.assertEqual(record.net_profit, Decimal("150.00"))

        history = self.client.get(url, {"date": day.isoformat()})
        self.assertEqual(history.context["saved_daily_profit"], record)
        self.assertEqual(history.context["net_profit"], Decimal("150.00"))
        self.assertContains(history, "Saved for")

        self.client.post(
            url,
            {
                "date": day.isoformat(),
                "action": "save_sales",
                f"units_{self.gilbeys.pk}": "3",
            },
        )
        record.refresh_from_db()
        self.assertEqual(record.sales_revenue, Decimal("1650.00"))
        self.assertEqual(record.product_cost, Decimal("1350.00"))
        self.assertEqual(record.gross_profit, Decimal("300.00"))
        self.assertEqual(record.net_profit, Decimal("250.00"))

    def test_expense_range_batch_writes_only_to_the_selected_shop(self):
        self.client.force_login(self.owner)
        day = timezone.localdate()
        url = reverse("shop_profit_sheet", args=[self.empire.pk])
        response = self.client.post(
            url,
            {
                "date": day.isoformat(),
                "action": "calculate_daily_profit",
                "expense_start": day.isoformat(),
                "expense_end": day.isoformat(),
                f"expense_total_{day.isoformat()}": "75.00",
            },
        )
        self.assertRedirects(response, f"{url}?date={day.isoformat()}")
        self.assertTrue(ShopExpense.objects.filter(shop=self.empire, amount=Decimal("75.00")).exists())
        self.assertFalse(ShopExpense.objects.filter(shop=self.fig_tree, amount=Decimal("75.00")).exists())

    def test_profit_sheet_expenses_use_the_selected_trading_date_only(self):
        self.client.force_login(self.owner)
        today = timezone.localdate()
        response = self.client.get(
            reverse("shop_profit_sheet", args=[self.fig_tree.pk]),
            {
                "date": today.isoformat(),
                "expense_start": (today - timedelta(days=10)).isoformat(),
                "expense_end": today.isoformat(),
            },
        )
        self.assertEqual(len(response.context["expense_range_rows"]), 1)
        self.assertEqual(response.context["expense_range_rows"][0]["date"], today)
        self.assertNotContains(response, "Expenses from")
        self.assertNotContains(response, "Load dates")

    def test_manual_entry_is_rejected_if_stock_sheet_already_has_product(self):
        stock_sale = DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            units_sold=Decimal("1"),
            total_stock=Decimal("10"),
            closing_stock=Decimal("9"),
            recorded_by=self.fig_manager,
        )
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("shop_profit_sheet", args=[self.fig_tree.pk]),
            {
                "date": stock_sale.sale_date.isoformat(),
                "action": "save_sales",
                f"units_{self.gilbeys.pk}": "3",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            DailySale.objects.filter(shop=self.fig_tree, product=self.gilbeys,
                                     is_profit_sheet_entry=True).exists()
        )

    def test_profit_sheet_groups_products_by_price_list_category(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_profit_sheet", args=[self.fig_tree.pk]))
        groups = response.context["category_groups"]
        self.assertEqual(groups[0]["category"], "250ml")
        self.assertEqual(
            {row["card"].product.category for row in groups[0]["rows"]},
            {"250ml"},
        )
        self.assertContains(response, ">250ml</h3>")
        self.assertNotContains(response, "Profit / unit")
        self.assertNotContains(response, "Recorded By")
        self.assertContains(response, "sheet-responsive-table")
        self.assertContains(response, "grid-template-columns: repeat(2, minmax(0, 1fr))")
        self.assertContains(response, "border border-slate-400")
        self.assertContains(response, 'value="calculate_daily_profit"')
        self.assertContains(response, "Calculate profits")
        self.assertNotContains(response, "Save quantities")
        self.assertNotContains(response, "Products awaiting shop pricing")

    def test_profit_sheet_has_global_and_per_category_search(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_profit_sheet", args=[self.fig_tree.pk]))
        self.assertContains(response, 'id="allProductSearch"')
        self.assertContains(response, "data-category-search")
        self.assertContains(response, "data-product-search=")

    def test_manager_has_no_profit_sheet_link_or_access(self):
        self.client.force_login(self.fig_manager)
        dashboard = self.client.get(reverse("manager_dashboard"))
        self.assertContains(dashboard, 'aria-label="Mobile navigation"')
        self.assertNotContains(dashboard, "Profit Sheet")
        self.assertNotContains(
            dashboard, reverse("shop_profit_sheet", args=[self.fig_tree.pk])
        )
        self.assertEqual(
            self.client.get(
                reverse("shop_profit_sheet", args=[self.fig_tree.pk])
            ).status_code,
            403,
        )

    def test_owner_has_profit_sheets_navigation_link(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("product_report"))
        self.assertContains(response, "Profit Sheets")
        self.assertContains(response, 'aria-label="Mobile navigation"')


class PriceListCatalogueSyncTests(BaseDataTestCase):
    """New workbook products are added without changing shop price overrides."""

    def test_sync_adds_new_products_and_leaves_existing_shop_prices_untouched(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(["Product", "Cost Price", "Selling Price", "Category"])
        sheet.append(["Brand 350ml", None, None, None])
        sheet.append(["Jameson", None, None, "350ml"])
        sheet.append(["pilsner bottle", None, None, None])
        sheet.append(["Blue Ice", "999", "1200", "250ml"])

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "price list.xlsx")
            workbook.save(path)
            workbook.close()
            call_command("sync_price_list_catalogue", file=path, verbosity=0)

        self.assertTrue(MasterProduct.objects.filter(name="Jameson", category="350ml").exists())
        self.assertTrue(MasterProduct.objects.filter(name="pilsner bottle", category="").exists())
        self.assertFalse(MasterProduct.objects.filter(name="Brand 350ml").exists())
        blue_ice_card = ShopProduct.objects.get(shop=self.fig_tree, product=self.blue_ice)
        self.assertEqual(blue_ice_card.cost_price, Decimal("150.00"))
        self.assertEqual(blue_ice_card.selling_price, Decimal("200.00"))
        for shop in (self.fig_tree, self.empire):
            jameson = MasterProduct.objects.get(name="Jameson", category="350ml")
            self.assertTrue(ShopProduct.objects.filter(
                shop=shop, product=jameson, cost_price=Decimal("0.00"),
                selling_price=Decimal("0.00"),
            ).exists())

    def test_price_list_import_keeps_manually_added_products_active(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("shop_pricing"),
            {"new_product_name": "Cigarettes Pack", "new_product_category": "cigarettes"},
        )
        manual = MasterProduct.objects.get(name="Cigarettes Pack", category="cigarettes")
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "all"
        sheet.append(["Product", "Cost Price", "Selling Price", "Category"])
        sheet.append(["Gilbeys", "450", "550", "250ml"])

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "price list.xlsx")
            workbook.save(path)
            workbook.close()
            call_command("import_price_list", file=path, verbosity=0)

        for shop in (self.fig_tree, self.empire):
            card = ShopProduct.objects.get(shop=shop, product=manual)
            self.assertTrue(card.is_active)
        self.assertFalse(
            ShopProduct.objects.get(shop=self.fig_tree, product=self.blue_ice).is_active
        )


class DailySalesSheetTests(BaseDataTestCase):
    """The one-submit daily stock sheet.

    Opening stock comes from the previous day's closing stock; the manager
    enters additional/total/closing stock and units sold, amount and profit
    are derived server side. Re-submitting the day updates it.
    """

    SHEET = "daily_sales_sheet"

    @staticmethod
    def stock(product, additional="", total="", closing=""):
        """Build the POST fields for one product's stock row."""
        return {
            f"add_{product.pk}": additional,
            f"total_{product.pk}": total,
            f"close_{product.pk}": closing,
        }

    def post_stock(self, *rows):
        """POST stock rows for ``(product, figures)`` pairs."""
        payload = {}
        for product, figures in rows:
            payload.update(self.stock(product, **figures))
        return self.client.post(reverse(self.SHEET), payload)

    def test_sheet_renders_every_active_product(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse(self.SHEET))
        self.assertEqual(response.status_code, 200)
        names = {row["product"].name for row in response.context["rows"]}
        self.assertIn("Gilbeys", names)
        self.assertIn("Blue Ice", names)
        self.assertNotIn("money in the form", response.content.decode())
        # The stock boxes are present for each product. Total stock is derived
        # (opening + additional), so it is not one of the boxes.
        self.assertContains(response, f'name="open_{self.gilbeys.pk}"')
        self.assertContains(response, f'name="add_{self.gilbeys.pk}"')
        self.assertContains(response, f'name="close_{self.gilbeys.pk}"')
        self.assertNotContains(response, f'name="total_{self.gilbeys.pk}"')

    def test_a_ticked_item_appears_on_both_sheets_even_at_zero_price(self):
        """A ticked card that is not priced yet still gets a row somewhere."""
        ShopProduct.objects.filter(shop=self.fig_tree, product=self.blue_ice).update(
            cost_price=Decimal("0.00"),
            selling_price=Decimal("0.00"),
            is_active=True,
        )
        self.client.force_login(self.fig_manager)
        sheet = self.client.get(reverse(self.SHEET))
        self.assertIn("Blue Ice", {row["product"].name for row in sheet.context["rows"]})

        self.client.force_login(self.owner)
        profit = self.client.get(
            reverse("shop_profit_sheet", args=[self.fig_tree.pk])
        )
        self.assertIn(
            "Blue Ice",
            {row["card"].product.name for row in profit.context["rows"]},
        )

    def test_an_opening_count_that_differs_from_yesterdays_close_warns(self):
        """A typed opening that disagrees with the last closing is flagged."""
        yesterday = timezone.localdate() - timedelta(days=1)
        DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            sale_date=yesterday,
            opening_stock=Decimal("0"),
            additional_stock=Decimal("10"),
            total_stock=Decimal("10"),
            closing_stock=Decimal("6"),
            recorded_by=self.fig_manager,
        )

        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="6", closing="2")
        payload[f"open_{self.gilbeys.pk}"] = "4"
        response = self.client.post(reverse(self.SHEET), payload, follow=True)
        self.assertContains(response, "differs from the previous closing stock")

    def test_the_owner_sees_opening_stock_alerts(self):
        """The owner dashboard lists the mismatched opening counts."""
        yesterday = timezone.localdate() - timedelta(days=1)
        DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            sale_date=yesterday,
            opening_stock=Decimal("0"),
            additional_stock=Decimal("10"),
            total_stock=Decimal("10"),
            closing_stock=Decimal("6"),
            recorded_by=self.fig_manager,
        )
        DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            sale_date=timezone.localdate(),
            opening_stock=Decimal("4"),
            additional_stock=Decimal("6"),
            total_stock=Decimal("10"),
            closing_stock=Decimal("2"),
            recorded_by=self.fig_manager,
        )

        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_dashboard"))
        alerts = page.context["stock_alerts"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["shop"], self.fig_tree)
        self.assertEqual(alerts[0]["product"], self.gilbeys)
        self.assertEqual(alerts[0]["opening"], Decimal("4"))
        self.assertEqual(alerts[0]["previous"], Decimal("6"))
        self.assertContains(page, "Stock count alerts")

    def test_owner_can_dismiss_all_stock_alerts_at_once(self):
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        for shop, manager in (
            (self.fig_tree, self.fig_manager),
            (self.empire, self.empire_manager),
        ):
            DailySale.objects.create(
                shop=shop,
                product=self.gilbeys,
                sale_date=yesterday,
                opening_stock=Decimal("0"),
                additional_stock=Decimal("10"),
                total_stock=Decimal("10"),
                closing_stock=Decimal("6"),
                recorded_by=manager,
            )
            DailySale.objects.create(
                shop=shop,
                product=self.gilbeys,
                sale_date=today,
                opening_stock=Decimal("4"),
                additional_stock=Decimal("6"),
                total_stock=Decimal("10"),
                closing_stock=Decimal("2"),
                recorded_by=manager,
            )

        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(len(page.context["stock_alerts"]), 2)
        response = self.client.post(
            reverse("stock_alert_dismiss_all"),
            {"next": reverse("owner_dashboard")},
        )
        self.assertRedirects(response, reverse("owner_dashboard"))
        self.assertEqual(DismissedStockAlert.objects.count(), 2)
        page = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(page.context["stock_alerts"], [])

    def test_a_whole_day_saves_in_one_submit(self):
        self.client.force_login(self.fig_manager)
        response = self.post_stock(
            (self.gilbeys, {"additional": "10", "total": "10", "closing": "6"}),
            (self.blue_ice, {"additional": "10", "total": "10", "closing": "0"}),
        )
        self.assertRedirects(response, reverse(self.SHEET))

        gilbeys = DailySale.objects.get(product=self.gilbeys)
        self.assertEqual(gilbeys.shop, self.fig_tree)
        self.assertEqual(gilbeys.recorded_by, self.fig_manager)
        self.assertTrue(gilbeys.is_stock_entry)
        self.assertEqual(gilbeys.additional_stock, Decimal("10"))
        # Sold = total stock - closing stock = 10 - 6 = 4.
        self.assertEqual(gilbeys.units_sold, Decimal("4.00"))
        # Amount = 4 x 550 selling price, profit = 4 x (550 - 450).
        self.assertEqual(gilbeys.total_revenue, Decimal("2200.00"))
        self.assertEqual(gilbeys.profit, Decimal("400.00"))

        blue_ice = DailySale.objects.get(product=self.blue_ice)
        # 10 x (200 - 150) = 500
        self.assertEqual(blue_ice.units_sold, Decimal("10.00"))
        self.assertEqual(blue_ice.profit, Decimal("500.00"))

    def test_cash_section_saves_mpesa_and_bills(self):
        """One submit also records the day's M-Pesa and bill figures."""
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="10", closing="6")
        payload.update({"mpesa": "300", "bill_out": "100", "bill_paid": "50"})
        self.client.post(reverse(self.SHEET), payload)

        cash = ShopDailyCash.objects.get(shop=self.fig_tree)
        self.assertEqual(cash.mpesa, Decimal("300.00"))
        self.assertEqual(cash.bill_out, Decimal("100.00"))
        self.assertEqual(cash.bill_paid, Decimal("50.00"))

        page = self.client.get(reverse(self.SHEET))
        # Total sales is the day's product revenue; cash is what is left once
        # the M-Pesa share is taken out.
        self.assertEqual(page.context["cash_total_sales"], Decimal("2200.00"))
        self.assertEqual(page.context["cash_cash"], Decimal("1900.00"))
        self.assertEqual(page.context["cash_expense_total"], DAILY_MANAGER_SALARY)
        self.assertEqual(
            page.context["cash_balance"],
            Decimal("1900.00") - DAILY_MANAGER_SALARY - Decimal("50.00"),
        )

    def test_deposit_message_is_saved_on_its_own(self):
        """The deposit note has its own submit and leaves the cash figures alone."""
        self.client.force_login(self.fig_manager)
        ShopDailyCash.objects.create(
            shop=self.fig_tree,
            cash_date=timezone.localdate(),
            mpesa=Decimal("300.00"),
            recorded_by=self.fig_manager,
        )

        response = self.client.post(
            reverse("deposit_message_submit"),
            {
                "day": timezone.localdate().isoformat(),
                "deposit_message": "QGH7 Confirmed. Ksh500.00 sent to Shop.",
            },
        )
        self.assertRedirects(response, reverse(self.SHEET))

        cash = ShopDailyCash.objects.get(
            shop=self.fig_tree, cash_date=timezone.localdate()
        )
        self.assertEqual(
            cash.deposit_message, "QGH7 Confirmed. Ksh500.00 sent to Shop."
        )
        self.assertEqual(cash.mpesa, Decimal("300.00"))

        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_dashboard"))
        self.assertContains(page, "QGH7 Confirmed. Ksh500.00 sent to Shop.")

    def test_message_section_shows_one_day_and_links_back_to_older_days(self):
        today = timezone.localdate()
        older = today - timedelta(days=2)
        ShopDailyCash.objects.create(
            shop=self.fig_tree,
            cash_date=today,
            deposit_message="Today deposit message",
            recorded_by=self.fig_manager,
        )
        ShopDailyCash.objects.create(
            shop=self.empire,
            cash_date=older,
            after_business_message="Older post-biashara message",
            recorded_by=self.empire_manager,
        )

        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(page.context["selected_message_date"], today)
        self.assertContains(page, "Today deposit message")
        self.assertNotContains(page, "Older post-biashara message")
        self.assertContains(page, f"?messages_date={older.isoformat()}")

        older_page = self.client.get(
            reverse("owner_dashboard"), {"messages_date": older.isoformat()}
        )
        self.assertEqual(older_page.context["selected_message_date"], older)
        self.assertContains(older_page, "Older post-biashara message")
        self.assertNotContains(older_page, "Today deposit message")

    def test_latest_day_section_can_show_an_earlier_day(self):
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        for shop, manager in (
            (self.fig_tree, self.fig_manager),
            (self.empire, self.empire_manager),
        ):
            DailySale.objects.create(
                shop=shop,
                product=self.gilbeys,
                sale_date=today,
                opening_stock=Decimal("0"),
                additional_stock=Decimal("10"),
                total_stock=Decimal("10"),
                closing_stock=Decimal("6"),
                recorded_by=manager,
            )
        DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            sale_date=yesterday,
            opening_stock=Decimal("0"),
            additional_stock=Decimal("6"),
            total_stock=Decimal("6"),
            closing_stock=Decimal("4"),
            recorded_by=self.fig_manager,
        )

        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(page.context["latest_day_label"], today)
        self.assertContains(page, f"?sales_date={yesterday.isoformat()}")

        older_page = self.client.get(
            reverse("owner_dashboard"), {"sales_date": yesterday.isoformat()}
        )
        self.assertEqual(older_page.context["latest_day_label"], yesterday)
        rows = {row["shop"].pk: row for row in older_page.context["latest_day_rows"]}
        self.assertEqual(set(rows), {self.fig_tree.pk})
        self.assertEqual(rows[self.fig_tree.pk]["date"], yesterday)
        self.assertEqual(rows[self.fig_tree.pk]["sales"], Decimal("1100.00"))
        self.assertEqual(rows[self.fig_tree.pk]["profit"], Decimal("200.00"))

    def test_saving_the_sheet_keeps_the_deposit_message(self):
        """Re-submitting the daily sheet must not wipe the separate deposit note."""
        ShopDailyCash.objects.create(
            shop=self.fig_tree,
            cash_date=timezone.localdate(),
            deposit_message="Keep me",
            recorded_by=self.fig_manager,
        )
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="10", closing="6")
        payload.update({"mpesa": "300", "bill_out": "100", "bill_paid": "50"})
        self.client.post(reverse(self.SHEET), payload)

        cash = ShopDailyCash.objects.get(shop=self.fig_tree)
        self.assertEqual(cash.deposit_message, "Keep me")
        self.assertEqual(cash.mpesa, Decimal("300.00"))

    def test_expenses_are_saved_and_included_in_the_balance(self):
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="10", closing="6")
        payload.update({
            "mpesa": "300", "bill_out": "100", "bill_paid": "50",
            "expenses": "75.00",
        })
        self.assertRedirects(
            self.client.post(reverse(self.SHEET), payload), reverse(self.SHEET)
        )

        expense = ShopExpense.objects.get(
            shop=self.fig_tree,
            expense_date=timezone.localdate(),
            source=ShopExpense.Source.MANUAL,
        )
        self.assertEqual(expense.amount, Decimal("75.00"))
        self.assertEqual(expense.description, "Daily expenses")
        self.assertEqual(expense.recorded_by, self.fig_manager)

        page = self.client.get(reverse(self.SHEET))
        self.assertEqual(page.context["cash_total_sales"], Decimal("2200.00"))
        self.assertEqual(page.context["cash_cash"], Decimal("1900.00"))
        self.assertEqual(page.context["cash_expense_total"], Decimal("875.00"))
        self.assertEqual(page.context["cash_expenses"], "875")
        self.assertEqual(page.context["cash_balance"], Decimal("975.00"))
        self.assertContains(page, "KSh 975.00")

        payload["expenses"] = "25.00"
        self.client.post(reverse(self.SHEET), payload)
        expense.refresh_from_db()
        self.assertEqual(expense.amount, Decimal("25.00"))
        self.assertEqual(
            ShopExpense.objects.filter(
                shop=self.fig_tree,
                source=ShopExpense.Source.MANUAL,
            ).count(),
            1,
        )
        self.assertEqual(
            self.client.get(reverse(self.SHEET)).context["cash_balance"],
            Decimal("1025.00"),
        )

    def test_multiple_named_expenses_are_saved_and_summed(self):
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="10", closing="6")
        payload.update({
            "mpesa": "300", "bill_out": "100", "bill_paid": "50",
            "expense_description": ["Transport", "Snacks"],
            "expense_amount": ["20.00", "5.50"],
            "expenses": "0.00",
        })
        self.assertRedirects(
            self.client.post(reverse(self.SHEET), payload), reverse(self.SHEET)
        )

        expenses = ShopExpense.objects.filter(
            shop=self.fig_tree,
            expense_date=timezone.localdate(),
            source=ShopExpense.Source.MANUAL,
        ).order_by("description")
        self.assertEqual(expenses.count(), 2)
        self.assertEqual(
            [(e.description, e.amount) for e in expenses],
            [("Snacks", Decimal("5.50")), ("Transport", Decimal("20.00"))],
        )

        page = self.client.get(reverse(self.SHEET))
        self.assertEqual(page.context["cash_expense_total"], Decimal("825.50"))
        self.assertEqual(page.context["cash_balance"], Decimal("1024.50"))
        self.assertContains(page, "Transport")
        self.assertContains(page, "Snacks")

    def test_negative_additional_stock_records_goods_given_out(self):
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="-2", closing="0")
        payload[f"open_{self.gilbeys.pk}"] = "10"
        payload[f"note_{self.gilbeys.pk}"] = "Mary"

        response = self.client.post(reverse(self.SHEET), payload)
        self.assertEqual(response.status_code, 302)

        sale = DailySale.objects.get(product=self.gilbeys)
        self.assertEqual(sale.additional_stock, Decimal("-2.00"))
        self.assertEqual(sale.stock_note, "Mary")
        self.assertEqual(sale.given_out, Decimal("2.00"))
        self.assertEqual(sale.total_stock, Decimal("8.00"))
        self.assertEqual(sale.units_sold, Decimal("8.00"))

        page = self.client.get(reverse(self.SHEET))
        self.assertContains(page, "Mary")

    def test_note_is_ignored_unless_stock_is_given_out(self):
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="2", closing="2")
        payload[f"note_{self.gilbeys.pk}"] = "Mary"

        response = self.client.post(reverse(self.SHEET), payload)
        self.assertEqual(response.status_code, 302)

        sale = DailySale.objects.get(product=self.gilbeys)
        self.assertEqual(sale.additional_stock, Decimal("2.00"))
        self.assertEqual(sale.stock_note, "")

    def test_goods_given_out_appear_on_owner_dashboard(self):
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="-2", closing="8")
        payload[f"open_{self.gilbeys.pk}"] = "10"
        payload[f"note_{self.gilbeys.pk}"] = "Mary"
        self.client.post(reverse(self.SHEET), payload)

        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Today's sales")
        self.assertContains(page, "Given out")
        self.assertContains(page, "Mary")

    def test_invalid_expense_amount_is_rejected(self):
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="10", closing="6")
        payload["expenses"] = "-5"
        response = self.client.post(reverse(self.SHEET), payload)
        self.assertEqual(response.status_code, 400)
        self.assertTrue(
            any(
                "Expenses: enter a non-negative amount" in error
                for error in response.context["form_errors"]
            ),
            response.context["form_errors"],
        )
        self.assertEqual(response.context["cash_expenses"], "-5")
        self.assertFalse(ShopExpense.objects.exists())
        self.assertFalse(DailySale.objects.exists())

    def test_total_stock_is_derived_when_it_is_not_typed(self):
        """The sheet only asks for opening, additional and closing stock."""
        self.client.force_login(self.fig_manager)
        response = self.post_stock(
            (self.gilbeys, {"additional": "10", "closing": "6"}),
        )
        self.assertRedirects(response, reverse(self.SHEET))

        gilbeys = DailySale.objects.get(product=self.gilbeys)
        # Total = opening (0) + additional (10); sold = 10 - closing (6).
        self.assertEqual(gilbeys.total_stock, Decimal("10.00"))
        self.assertEqual(gilbeys.units_sold, Decimal("4.00"))
        self.assertEqual(gilbeys.total_revenue, Decimal("2200.00"))

    def test_opening_stock_comes_from_yesterdays_closing(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        previous = DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            units_sold=Decimal("0"),
            opening_stock=Decimal("0.00"),
            additional_stock=Decimal("20.00"),
            total_stock=Decimal("20.00"),
            closing_stock=Decimal("9.00"),
            recorded_by=self.fig_manager,
        )
        DailySale.objects.filter(pk=previous.pk).update(sale_date=yesterday)

        # The sheet shows yesterday's closing as today's opening.
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse(self.SHEET))
        row = next(r for r in response.context["rows"] if r["product"] == self.gilbeys)
        self.assertEqual(row["opening"], Decimal("9.00"))
        self.assertEqual(response.context["openings"][self.gilbeys.pk], Decimal("9.00"))

        # And it is stored on the new entry: 9 + 1 added = 10 total.
        response = self.post_stock(
            (self.gilbeys, {"additional": "1", "total": "10", "closing": "3"})
        )
        self.assertRedirects(response, reverse(self.SHEET))
        today = DailySale.objects.get(
            product=self.gilbeys, sale_date=timezone.localdate()
        )
        self.assertEqual(today.opening_stock, Decimal("9.00"))
        self.assertEqual(today.units_sold, Decimal("7.00"))

    def test_manager_can_open_yesterdays_sheet(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            sale_date=yesterday,
            units_sold=Decimal("4.00"),
            opening_stock=Decimal("0.00"),
            additional_stock=Decimal("10.00"),
            total_stock=Decimal("10.00"),
            closing_stock=Decimal("6.00"),
            recorded_by=self.fig_manager,
        )
        self.client.force_login(self.fig_manager)
        response = self.client.get(
            reverse(self.SHEET), {"date": yesterday.isoformat()}
        )

        self.assertEqual(response.context["day"], yesterday)
        self.assertEqual(response.context["today"], timezone.localdate())
        self.assertTrue(response.context["is_today"] is False)
        rows = {row["product"]: row for row in response.context["rows"]}
        self.assertEqual(rows[self.gilbeys]["entry"].units_sold, Decimal("4.00"))
        self.assertContains(response, "viewing a past day")
        self.assertContains(response, "Previous day")
        self.assertContains(response, "Today")

    def test_saving_a_past_day_does_not_touch_today(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="10", closing="6")
        payload.update({
            "day": yesterday.isoformat(),
            "mpesa": "300",
            "expenses": "75.00",
        })
        response = self.client.post(reverse(self.SHEET), payload)
        self.assertRedirects(
            response, f"{reverse(self.SHEET)}?date={yesterday.isoformat()}"
        )
        edit_request = SheetEditRequest.objects.get(
            shop=self.fig_tree, sale_date=yesterday
        )
        self.assertEqual(edit_request.status, SheetEditRequest.Status.PENDING)
        self.assertFalse(DailySale.objects.filter(sale_date=yesterday).exists())

        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("sheet_edit_request_review", args=[edit_request.pk, "approve"])
        )
        self.assertRedirects(response, reverse("stock_alerts"))

        sale = DailySale.objects.get(sale_date=yesterday)
        self.assertEqual(sale.units_sold, Decimal("4.00"))
        self.assertFalse(
            DailySale.objects.filter(sale_date=timezone.localdate()).exists()
        )
        cash = ShopDailyCash.objects.get(cash_date=yesterday)
        self.assertEqual(cash.mpesa, Decimal("300.00"))
        expense = ShopExpense.objects.get(
            expense_date=yesterday,
            source=ShopExpense.Source.MANUAL,
        )
        self.assertEqual(expense.amount, Decimal("75.00"))
        salary = ManagerSalaryRecord.objects.get(
            manager=self.fig_manager,
            salary_date=yesterday,
        )
        self.assertEqual(salary.net_salary, DAILY_MANAGER_SALARY)
        self.assertFalse(
            ShopDailyProfit.objects.filter(
                shop=self.fig_tree, profit_date=yesterday
            ).exists()
        )
        self.assertFalse(
            ShopDailyProfit.objects.filter(
                shop=self.fig_tree, profit_date=timezone.localdate()
            ).exists()
        )

    def test_opening_stock_without_a_closing_count_is_rejected(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        DailySale.objects.create(
            shop=self.fig_tree,
            product=self.gilbeys,
            sale_date=yesterday,
            units_sold=Decimal("0"),
            opening_stock=Decimal("0.00"),
            additional_stock=Decimal("20.00"),
            total_stock=Decimal("20.00"),
            closing_stock=Decimal("9.00"),
            recorded_by=self.fig_manager,
        )
        self.client.force_login(self.fig_manager)
        page = self.client.get(reverse(self.SHEET))
        self.assertEqual(page.context["openings"][self.gilbeys.pk], Decimal("9.00"))

        response = self.client.post(
            reverse(self.SHEET),
            {f"open_{self.gilbeys.pk}": "9.00"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(
            any(
                "closing stock is required" in error
                for error in response.context["form_errors"]
            ),
            response.context["form_errors"],
        )

        response = self.client.post(
            reverse(self.SHEET), {f"add_{self.gilbeys.pk}": "1"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            DailySale.objects.filter(sale_date=timezone.localdate()).exists()
        )

        response = self.post_stock((self.gilbeys, {"closing": "9"}))
        self.assertRedirects(response, reverse(self.SHEET))
        today = DailySale.objects.get(
            product=self.gilbeys, sale_date=timezone.localdate()
        )
        self.assertEqual(today.opening_stock, Decimal("9.00"))
        self.assertEqual(today.units_sold, Decimal("0.00"))

    def test_second_submit_replaces_todays_row(self):
        self.client.force_login(self.fig_manager)
        self.post_stock(
            (self.gilbeys, {"additional": "10", "total": "10", "closing": "6"})
        )
        self.post_stock(
            (self.gilbeys, {"additional": "10", "total": "10", "closing": "8"})
        )
        # One row per product per day: the correction replaces, never doubles.
        rows = DailySale.objects.filter(product=self.gilbeys, shop=self.fig_tree)
        self.assertEqual(rows.count(), 1)
        row = rows.get()
        self.assertEqual(row.closing_stock, Decimal("8"))
        self.assertEqual(row.units_sold, Decimal("2.00"))

    def test_rewriting_the_sheet_replaces_the_whole_day(self):
        """A second submit overwrites the day: no second rows, cash replaced."""
        self.client.force_login(self.fig_manager)
        self.post_stock(
            (self.gilbeys, {"additional": "10", "total": "10", "closing": "6"}),
            (self.blue_ice, {"additional": "5", "total": "5", "closing": "1"}),
        )

        payload = {}
        payload.update(self.stock(self.gilbeys, additional="10", closing="9"))
        payload.update(self.stock(self.blue_ice, additional="5", closing="5"))
        payload.update({"mpesa": "1500", "bill_out": "0", "bill_paid": "0"})
        self.client.post(reverse(self.SHEET), payload)

        self.assertEqual(DailySale.objects.filter(shop=self.fig_tree).count(), 2)
        gilbeys = DailySale.objects.get(shop=self.fig_tree, product=self.gilbeys)
        self.assertEqual(gilbeys.units_sold, Decimal("1.00"))
        self.assertEqual(
            DailySale.objects.get(shop=self.fig_tree, product=self.blue_ice).units_sold,
            Decimal("0.00"),
        )
        cash = ShopDailyCash.objects.get(shop=self.fig_tree)
        self.assertEqual(cash.mpesa, Decimal("1500.00"))
        self.assertEqual(ShopDailyCash.objects.filter(shop=self.fig_tree).count(), 1)

    def test_the_database_refuses_a_second_stock_row_for_the_same_day(self):
        """One stock row per product per day, enforced by the database itself."""
        row = {
            "shop": self.fig_tree,
            "product": self.gilbeys,
            "sale_date": timezone.localdate(),
            "recorded_by": self.fig_manager,
            "units_sold": Decimal("1"),
            "opening_stock": Decimal("0"),
            "additional_stock": Decimal("5"),
            "total_stock": Decimal("5"),
            "closing_stock": Decimal("4"),
        }
        DailySale.objects.create(**row)
        with self.assertRaises(IntegrityError), transaction.atomic():
            DailySale.objects.create(**row)

    def test_a_simultaneous_submit_rewrites_instead_of_duplicating(self):
        """A double-tap that slips past the lookup still leaves one row."""
        day = timezone.localdate()
        form = DailySalesSheetForm(
            {
                f"{DailySalesSheetForm.ADDITIONAL_PREFIX}{self.gilbeys.pk}": "10",
                f"{DailySalesSheetForm.CLOSING_PREFIX}{self.gilbeys.pk}": "3",
            },
            shop=self.fig_tree,
            openings={},
            day=day,
        )
        self.assertTrue(form.is_valid(), form.errors)

        # Snapshot the day's rows as empty, then let a competing submit land
        # before this one writes: the insert must not become a second row.
        real_filter = DailySale.objects.filter
        landed = []

        class Snapshot(list):
            """Rows read before the race; ``order_by`` is already applied."""

            def order_by(self, *fields):
                return self

        def filter_then_race(*args, **kwargs):
            rows = Snapshot(real_filter(*args, **kwargs))
            if not landed:
                landed.append(True)
                DailySale.objects.create(
                    shop=self.fig_tree,
                    product=self.gilbeys,
                    sale_date=day,
                    recorded_by=self.fig_manager,
                    units_sold=Decimal("0"),
                    opening_stock=Decimal("0"),
                    additional_stock=Decimal("20"),
                    total_stock=Decimal("20"),
                    closing_stock=Decimal("20"),
                )
            return rows

        with mock.patch.object(DailySale.objects, "filter", filter_then_race):
            saved = form.save(self.fig_manager)

        self.assertEqual(len(saved), 1)
        rows = DailySale.objects.filter(
            shop=self.fig_tree, product=self.gilbeys, sale_date=day
        )
        self.assertEqual(rows.count(), 1)
        row = rows.get()
        self.assertEqual(row.closing_stock, Decimal("3.00"))
        self.assertEqual(row.units_sold, Decimal("7.00"))

    def test_blank_row_means_no_activity(self):
        self.client.force_login(self.fig_manager)
        response = self.post_stock(
            (self.gilbeys, {"additional": "10", "total": "10", "closing": "6"}),
            (self.blue_ice, {}),
        )
        self.assertRedirects(response, reverse(self.SHEET))
        self.assertEqual(DailySale.objects.count(), 1)
        self.assertEqual(
            DailySale.objects.get().product_id, self.gilbeys.pk
        )

    def test_a_product_the_shop_does_not_stock_is_rejected(self):
        self.client.force_login(self.fig_manager)
        # A tampered product id the shop does not stock is refused wholesale.
        response = self.client.post(
            reverse(self.SHEET),
            {"add_999999": "1", "total_999999": "5", "close_999999": "0"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(DailySale.objects.count(), 0)

        # Empire does not stock Blue Ice.
        self.client.force_login(self.empire_manager)
        response = self.post_stock(
            (self.blue_ice, {"additional": "10", "total": "10", "closing": "0"}),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            DailySale.objects.filter(product=self.blue_ice, shop=self.empire).exists()
        )

    def test_partial_rows_are_rejected(self):
        self.client.force_login(self.fig_manager)
        # Total without closing: neither half can be trusted alone.
        response = self.client.post(
            reverse(self.SHEET), {f"total_{self.gilbeys.pk}": "10"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(DailySale.objects.count(), 0)

    def test_closing_greater_than_total_is_rejected(self):
        self.client.force_login(self.fig_manager)
        response = self.post_stock(
            (self.gilbeys, {"total": "5", "closing": "10"}),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(DailySale.objects.count(), 0)

    def test_bad_numbers_are_rejected(self):
        self.client.force_login(self.fig_manager)
        for bad in ("abc",):
            response = self.post_stock(
                (self.gilbeys, {"additional": bad, "total": "10", "closing": "4"}),
            )
            self.assertEqual(response.status_code, 400, bad)
            self.assertEqual(DailySale.objects.count(), 0)

    def test_mismatched_total_saves_with_a_warning(self):
        """opening 0 + additional 2 != total 10: warn, but still save."""
        self.client.force_login(self.fig_manager)
        response = self.post_stock(
            (self.gilbeys, {"additional": "2", "total": "10", "closing": "4"}),
        )
        self.assertEqual(response.status_code, 302)
        row = DailySale.objects.get(product=self.gilbeys)
        # The sale figure still comes from the count: 10 - 4 = 6.
        self.assertEqual(row.units_sold, Decimal("6.00"))
        self.assertEqual(row.profit, Decimal("600.00"))

        page = self.client.get(reverse(self.SHEET))
        warnings = [str(m) for m in page.context["messages"]]
        self.assertTrue(any("does not match" in w for w in warnings), warnings)

    def test_legacy_quantity_fields_are_ignored(self):
        """The old units-only payload no longer writes rows."""
        self.client.force_login(self.fig_manager)
        response = self.client.post(reverse(self.SHEET), {f"qty_{self.gilbeys.pk}": "4"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(DailySale.objects.count(), 0)

    def test_no_filled_rows_does_not_save(self):
        self.client.force_login(self.fig_manager)
        response = self.post_stock((self.gilbeys, {}))
        self.assertRedirects(response, reverse(self.SHEET))
        self.assertEqual(DailySale.objects.count(), 0)

    def test_day_totals_show_after_a_save(self):
        self.client.force_login(self.fig_manager)
        self.post_stock(
            (self.gilbeys, {"additional": "10", "total": "10", "closing": "6"})
        )
        response = self.client.get(reverse(self.SHEET))
        # 4 x (550 - 450) = 400 profit, 4 units, 1 recorded product.
        self.assertEqual(response.context["day_profit"], Decimal("400.00"))
        self.assertEqual(response.context["day_units"], Decimal("4"))
        self.assertEqual(response.context["recorded_count"], 1)

    def test_profit_is_not_shown_on_the_sheet(self):
        """Profit is a dashboard figure -- the sheet never renders it."""
        self.client.force_login(self.fig_manager)
        self.post_stock(
            (self.gilbeys, {"additional": "10", "total": "10", "closing": "6"})
        )

        page = self.client.get(reverse(self.SHEET))
        flash = " ".join(str(m) for m in page.context["messages"])
        self.assertNotIn("profit", flash.lower())

        html = page.content.decode()
        self.assertNotContains(page, "row-profit")          # per-product column
        self.assertNotContains(page, "Profit so far today")  # header card
        self.assertNotContains(page, "new-profit")           # footer running total
        self.assertNotIn("data-cost", html)                  # cost stays on the server

        # It is still computed and stored, but the manager dashboard is an
        # entry point -- the sheet and its links -- not a profit report.
        self.assertEqual(DailySale.objects.get().profit, Decimal("400.00"))
        dash = self.client.get(reverse("manager_dashboard"))
        self.assertNotContains(dash, "Today's Profit")
        self.assertNotContains(dash, "Total Net Profit")

    def test_products_without_a_cost_stay_on_the_sheet(self):
        """A zero cost price is a valid card; the product still gets counted."""
        ShopProduct.objects.filter(shop=self.fig_tree, product=self.blue_ice).update(
            cost_price=Decimal("0.00")
        )
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse(self.SHEET))
        self.assertEqual(response.status_code, 200)
        names = {r["product"].name for r in response.context["rows"]}
        self.assertEqual(names, {"Gilbeys", "Blue Ice"})
        self.assertContains(response, f'name="add_{self.blue_ice.pk}"')

        response = self.post_stock(
            (self.blue_ice, {"additional": "10", "total": "10", "closing": "0"}),
        )
        self.assertRedirects(response, reverse(self.SHEET))
        sale = DailySale.objects.get(product=self.blue_ice)
        self.assertEqual(sale.unit_cost_at_sale, Decimal("0.00"))
        self.assertEqual(sale.total_cost, Decimal("0.00"))
        self.assertEqual(sale.total_revenue, Decimal("2000.00"))
        self.assertEqual(sale.profit, Decimal("2000.00"))

    def test_products_with_a_zero_selling_price_are_marked_needs_pricing(self):
        ShopProduct.objects.filter(shop=self.fig_tree, product=self.blue_ice).update(
            selling_price=Decimal("0.00")
        )
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse(self.SHEET))
        self.assertIn(
            "Blue Ice", {row["product"].name for row in response.context["rows"]}
        )

        rows = response.content.decode().split('class="sheet-row')[1:]
        blue_row = next(row for row in rows if ">Blue Ice</p>" in row)
        gilbeys_row = next(row for row in rows if ">Gilbeys</p>" in row)
        self.assertIn("needs pricing", blue_row)
        self.assertNotIn("needs pricing", gilbeys_row)

    def test_rows_follow_the_price_list_row_order(self):
        """250ml first ... exactly as the owner's spreadsheet reads."""
        with tempfile.TemporaryDirectory() as tmp:
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.title = "all"
            sheet.append(["Product", "Cost Price", "Selling Price", "Category"])
            # Gilbeys deliberately listed first: alphabetically it would be last.
            sheet.append(["Gilbeys", 416, 550, "250ml"])
            sheet.append(["Blue Ice", 95, 200, "250ml"])
            workbook.save(os.path.join(tmp, "price list.xlsx"))

            with override_settings(BASE_DIR=tmp):
                self.client.force_login(self.fig_manager)
                response = self.client.get(reverse(self.SHEET))

        self.assertEqual(response.status_code, 200)
        names = [r["product"].name for r in response.context["rows"]]
        self.assertEqual(names, ["Gilbeys", "Blue Ice"])

    def test_products_missing_from_the_price_list_sort_last(self):
        """A product the file does not know still appears, after the file's rows."""
        extra = MasterProduct.objects.create(name="Zeta", category="350ml")
        ShopProduct.objects.create(
            shop=self.fig_tree,
            product=extra,
            cost_price=Decimal("100.00"),
            selling_price=Decimal("150.00"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.title = "all"
            sheet.append(["Product", "Cost Price", "Selling Price", "Category"])
            sheet.append(["Gilbeys", 416, 550, "250ml"])
            sheet.append(["Blue Ice", 95, 200, "250ml"])
            workbook.save(os.path.join(tmp, "price list.xlsx"))

            with override_settings(BASE_DIR=tmp):
                self.client.force_login(self.fig_manager)
                response = self.client.get(reverse(self.SHEET))

        names = [r["product"].name for r in response.context["rows"]]
        self.assertEqual(names, ["Gilbeys", "Blue Ice", "Zeta"])

    def test_owner_is_refused_when_they_have_no_shop(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse(self.SHEET)).status_code, 403)

    def test_bill_out_rows_are_saved_and_total_the_bill_out(self):
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="10", closing="6")
        payload.update(
            {
                "mpesa": "300",
                "bill_out_description": ["Customer credit", "Damaged stock"],
                "bill_out_amount": ["60", "40"],
                "bill_paid": "50",
            }
        )
        response = self.client.post(reverse(self.SHEET), payload)
        self.assertRedirects(response, reverse(self.SHEET))

        cash = ShopDailyCash.objects.get(shop=self.fig_tree)
        self.assertEqual(cash.bill_out, Decimal("100.00"))
        rows = list(
            ShopBillOut.objects.filter(shop=self.fig_tree).order_by("pk")
        )
        self.assertEqual(
            [(row.description, row.amount) for row in rows],
            [("Customer credit", Decimal("60.00")), ("Damaged stock", Decimal("40.00"))],
        )

        page = self.client.get(reverse(self.SHEET))
        self.assertEqual(page.context["bill_out_rows"][0]["description"], "Customer credit")
        self.assertEqual(page.context["cash_bill_out"], "100.00")
        self.assertContains(page, "Bill outs this day")
        self.assertContains(page, "Customer credit")

    def test_bill_out_rows_are_replaced_on_resubmit(self):
        self.client.force_login(self.fig_manager)
        first = self.stock(self.gilbeys, additional="10", closing="6")
        first.update(
            {
                "bill_out_description": ["Old one", "Old two"],
                "bill_out_amount": ["30", "20"],
            }
        )
        self.client.post(reverse(self.SHEET), first)
        second = self.stock(self.gilbeys, additional="10", closing="6")
        second.update({"bill_out_description": ["New one"], "bill_out_amount": ["15"]})
        self.client.post(reverse(self.SHEET), second)

        rows = list(ShopBillOut.objects.filter(shop=self.fig_tree))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].description, "New one")
        self.assertEqual(rows[0].amount, Decimal("15.00"))
        self.assertEqual(
            ShopDailyCash.objects.get(shop=self.fig_tree).bill_out, Decimal("15.00")
        )

    def test_invalid_bill_out_amount_blocks_the_sheet_save(self):
        self.client.force_login(self.fig_manager)
        payload = self.stock(self.gilbeys, additional="10", closing="6")
        payload.update(
            {
                "bill_out_description": ["Customer credit"],
                "bill_out_amount": ["not-a-number"],
            }
        )
        response = self.client.post(reverse(self.SHEET), payload)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ShopBillOut.objects.filter(shop=self.fig_tree).exists())
        self.assertFalse(ShopDailyCash.objects.filter(shop=self.fig_tree).exists())

    def test_owner_shop_detail_lists_the_days_bill_outs(self):
        ShopBillOut.objects.create(
            shop=self.fig_tree,
            bill_date=timezone.localdate(),
            description="Customer credit",
            amount=Decimal("75.00"),
            recorded_by=self.fig_manager,
        )
        self.client.force_login(self.owner)
        response = self.client.get(reverse("shop_detail", args=[self.fig_tree.pk]))
        self.assertContains(response, "Bill outs this day")
        self.assertContains(response, "Customer credit")


class ManagerSalaryAndShortTests(BaseDataTestCase):
    """Daily manager salary and dated short recovery."""

    def post_sheet(self, day=None, **extra):
        payload = {f"add_{self.gilbeys.pk}": "10", f"close_{self.gilbeys.pk}": "6"}
        if day is not None:
            payload["day"] = day.isoformat()
        payload.update(extra)
        return self.client.post(reverse("daily_sales_sheet"), payload)

    def test_daily_sheet_creates_one_salary_and_stays_idempotent(self):
        self.client.force_login(self.fig_manager)
        self.assertRedirects(self.post_sheet(), reverse("daily_sales_sheet"))

        salary = ManagerSalaryRecord.objects.get(manager=self.fig_manager)
        self.assertEqual(salary.salary_date, timezone.localdate())
        self.assertEqual(salary.gross_salary, DAILY_MANAGER_SALARY)
        self.assertEqual(salary.short_deduction, Decimal("0.00"))
        self.assertEqual(salary.net_salary, DAILY_MANAGER_SALARY)

        self.post_sheet()
        self.assertEqual(
            ManagerSalaryRecord.objects.filter(manager=self.fig_manager).count(), 1
        )
        self.assertEqual(
            ShopExpense.objects.filter(
                source=ShopExpense.Source.SALARY,
                manager=self.fig_manager,
            ).count(),
            1,
        )

    def test_cash_only_save_still_earns_the_salary(self):
        self.client.force_login(self.fig_manager)
        response = self.client.post(
            reverse("daily_sales_sheet"), {"mpesa": "100"}
        )
        self.assertRedirects(response, reverse("daily_sales_sheet"))
        self.assertFalse(DailySale.objects.exists())
        self.assertTrue(
            ManagerSalaryRecord.objects.filter(manager=self.fig_manager).exists()
        )

    def test_short_is_recovered_separately_and_capped_per_day(self):
        start = timezone.localdate() - timedelta(days=6)
        ManagerShort.objects.create(
            manager=self.fig_manager,
            shop=self.fig_tree,
            short_date=start,
            amount=Decimal("1000.00"),
            note="Milk loss",
            recorded_by=self.owner,
        )

        deductions = []
        for offset in range(1, 5):
            record = _sync_manager_salary(
                self.fig_manager, self.fig_tree, start + timedelta(days=offset)
            )
            deductions.append(record.short_deduction)

        self.assertEqual(
            deductions,
            [
                MAX_DAILY_SHORT_DEDUCTION,
                MAX_DAILY_SHORT_DEDUCTION,
                MAX_DAILY_SHORT_DEDUCTION,
                Decimal("100.00"),
            ],
        )
        self.assertEqual(
            ManagerSalaryRecord.objects.get(
                manager=self.fig_manager,
                salary_date=start + timedelta(days=1),
            ).net_salary,
            DAILY_MANAGER_SALARY - MAX_DAILY_SHORT_DEDUCTION,
        )
        self.assertEqual(_manager_short_balance(self.fig_manager), Decimal("0.00"))
        recovery = ShopExpense.objects.filter(
            manager=self.fig_manager,
            source=ShopExpense.Source.SHORT_RECOVERY,
        ).order_by("expense_date").first()
        self.assertEqual(recovery.amount, -MAX_DAILY_SHORT_DEDUCTION)

    def test_a_new_short_does_not_rewrite_an_existing_salary(self):
        today = timezone.localdate()
        salary = _sync_manager_salary(self.fig_manager, self.fig_tree, today)
        self.assertEqual(salary.short_deduction, Decimal("0.00"))

        ManagerShort.objects.create(
            manager=self.fig_manager,
            shop=self.fig_tree,
            short_date=today,
            amount=Decimal("500.00"),
            recorded_by=self.owner,
        )
        same_day = _sync_manager_salary(self.fig_manager, self.fig_tree, today)
        self.assertEqual(same_day.short_deduction, Decimal("0.00"))

        tomorrow = _sync_manager_salary(
            self.fig_manager, self.fig_tree, today + timedelta(days=1)
        )
        self.assertEqual(tomorrow.short_deduction, MAX_DAILY_SHORT_DEDUCTION)
        self.assertEqual(
            _manager_short_balance(self.fig_manager),
            Decimal("500.00") - MAX_DAILY_SHORT_DEDUCTION,
        )

    def test_deleting_a_short_leaves_past_salary_frozen(self):
        day = timezone.localdate() - timedelta(days=1)
        short = ManagerShort.objects.create(
            manager=self.fig_manager,
            shop=self.fig_tree,
            short_date=day - timedelta(days=1),
            amount=Decimal("500.00"),
            recorded_by=self.owner,
        )
        salary = _sync_manager_salary(self.fig_manager, self.fig_tree, day)
        self.assertEqual(salary.short_deduction, MAX_DAILY_SHORT_DEDUCTION)

        short.delete()
        salary.refresh_from_db()
        self.assertEqual(salary.short_deduction, MAX_DAILY_SHORT_DEDUCTION)
        self.assertEqual(_manager_short_balance(self.fig_manager), Decimal("0.00"))
        next_salary = _sync_manager_salary(
            self.fig_manager, self.fig_tree, day + timedelta(days=1)
        )
        self.assertEqual(next_salary.short_deduction, Decimal("0.00"))

    def test_shorts_do_not_cross_between_managers(self):
        ManagerShort.objects.create(
            manager=self.fig_manager,
            shop=self.fig_tree,
            short_date=timezone.localdate(),
            amount=Decimal("900.00"),
            recorded_by=self.owner,
        )
        record = _sync_manager_salary(
            self.empire_manager, self.empire, timezone.localdate()
        )
        self.assertEqual(record.short_deduction, Decimal("0.00"))
        self.assertEqual(
            _manager_short_balance(self.empire_manager), Decimal("0.00")
        )
        self.assertEqual(
            _manager_short_balance(self.fig_manager), Decimal("900.00")
        )

    def test_owner_can_add_and_delete_a_short_from_the_profile(self):
        day = timezone.localdate() - timedelta(days=1)
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("worker_short_add", args=[self.fig_manager.pk]),
            {
                "short_date": day.isoformat(),
                "amount": "450.00",
                "note": "Missing stock",
            },
        )
        self.assertRedirects(
            response, reverse("worker_profile_edit", args=[self.fig_manager.pk])
        )
        short = ManagerShort.objects.get(manager=self.fig_manager)
        self.assertEqual(short.shop, self.fig_tree)
        self.assertEqual(short.recorded_by, self.owner)
        self.assertEqual(short.note, "Missing stock")

        page = self.client.get(
            reverse("worker_profile_edit", args=[self.fig_manager.pk])
        )
        self.assertEqual(page.context["short_balance"], Decimal("450.00"))
        self.assertContains(page, "Missing stock")

        response = self.client.post(
            reverse(
                "worker_short_delete",
                args=[self.fig_manager.pk, short.pk],
            )
        )
        self.assertRedirects(
            response, reverse("worker_profile_edit", args=[self.fig_manager.pk])
        )
        self.assertFalse(ManagerShort.objects.exists())

    def test_future_short_is_rejected(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("worker_short_add", args=[self.fig_manager.pk]),
            {
                "short_date": (timezone.localdate() + timedelta(days=1)).isoformat(),
                "amount": "450.00",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ManagerShort.objects.exists())

    def test_manager_cannot_open_the_short_or_profile_editor(self):
        self.client.force_login(self.fig_manager)
        self.assertEqual(
            self.client.get(
                reverse("worker_profile_edit", args=[self.fig_manager.pk])
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("worker_short_add", args=[self.fig_manager.pk]),
                {"short_date": timezone.localdate().isoformat(), "amount": "10"},
            ).status_code,
            403,
        )


    def _fig_relief(self):
        """A second manager login for Fig Tree (the alternating-day cover)."""
        return CustomUser.objects.create_user(
            username="fig-relief", password="pw",
            role=CustomUser.Role.MANAGER, assigned_shop=self.fig_tree,
        )

    def test_second_manager_same_shop_day_gets_no_second_salary(self):
        relief = self._fig_relief()
        day = timezone.localdate()
        first = _sync_manager_salary(self.fig_manager, self.fig_tree, day)
        second = _sync_manager_salary(relief, self.fig_tree, day)
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(ManagerSalaryRecord.objects.count(), 1)
        self.assertEqual(
            ShopExpense.objects.filter(
                shop=self.fig_tree, expense_date=day,
                source=ShopExpense.Source.SALARY,
            ).count(),
            1,
        )

    def test_shop_day_salary_constraint_blocks_a_second_record(self):
        relief = self._fig_relief()
        _sync_manager_salary(self.fig_manager, self.fig_tree, timezone.localdate())
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ManagerSalaryRecord.objects.create(
                    manager=relief, shop=self.fig_tree,
                    recorded_by=self.fig_manager,
                )

    def test_declared_worker_is_paid_not_the_submitter(self):
        relief = self._fig_relief()
        ManagerShort.objects.create(
            manager=relief, shop=self.fig_tree,
            short_date=timezone.localdate() - timedelta(days=1),
            amount=Decimal("500.00"), recorded_by=self.owner,
        )
        self.client.force_login(self.fig_manager)
        self.assertRedirects(
            self.post_sheet(worked_by=relief.pk),
            reverse("daily_sales_sheet"),
        )
        salary = ManagerSalaryRecord.objects.get(manager=relief)
        self.assertEqual(salary.recorded_by, self.fig_manager)
        self.assertEqual(salary.short_deduction, MAX_DAILY_SHORT_DEDUCTION)
        self.assertEqual(salary.net_salary, DAILY_MANAGER_SALARY - MAX_DAILY_SHORT_DEDUCTION)
        self.assertFalse(ManagerSalaryRecord.objects.filter(manager=self.fig_manager).exists())

        expense = ShopExpense.objects.get(source=ShopExpense.Source.SALARY)
        self.assertEqual(expense.manager, relief)
        self.assertEqual(expense.recorded_by, self.fig_manager)
        # Sales keep the submitter as their audit trail.
        self.assertTrue(
            all(sale.recorded_by == self.fig_manager for sale in DailySale.objects.all())
        )

    def test_worked_by_from_another_shop_is_rejected(self):
        self.client.force_login(self.fig_manager)
        response = self.post_sheet(worked_by=self.empire_manager.pk)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ManagerSalaryRecord.objects.exists())
        self.assertFalse(DailySale.objects.exists())

    def test_worker_picker_shows_only_with_multiple_managers(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("daily_sales_sheet"))
        self.assertNotContains(response, 'name="worked_by"')
        self._fig_relief()
        response = self.client.get(reverse("daily_sales_sheet"))
        self.assertContains(response, 'name="worked_by"')


    def test_opening_count_below_previous_closing_alerts_the_owner(self):
        # Yesterday Fig Tree's manager left 10 Gilbeys closing. Today the
        # relief manager counts what is actually there: 9. The sheet must
        # accept 9 as today's opening (the missing 1 is the previous
        # manager's short, surfaced to the owner as an alert).
        yesterday = timezone.localdate() - timedelta(days=1)
        DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, sale_date=yesterday,
            opening_stock=Decimal("0.00"), additional_stock=Decimal("10.00"),
            total_stock=Decimal("10.00"), closing_stock=Decimal("10.00"),
            units_sold=Decimal("0.00"),
            unit_cost_at_sale=Decimal("450.00"), unit_price_at_sale=Decimal("550.00"),
            recorded_by=self.fig_manager,
        )
        relief = self._fig_relief()
        self.client.force_login(relief)
        self.assertRedirects(
            self.post_sheet(**{
                f"open_{self.gilbeys.pk}": "9",
                f"add_{self.gilbeys.pk}": "",
                f"close_{self.gilbeys.pk}": "9",
            }),
            reverse("daily_sales_sheet"),
        )
        today_sale = DailySale.objects.get(
            shop=self.fig_tree, product=self.gilbeys,
            sale_date=timezone.localdate(),
        )
        self.assertEqual(today_sale.opening_stock, Decimal("9.00"))
        self.assertEqual(today_sale.closing_stock, Decimal("9.00"))
        self.assertEqual(today_sale.units_sold, Decimal("0.00"))

        alerts = _opening_stock_alerts(limit=10)
        match = [
            alert for alert in alerts
            if alert["shop"] == self.fig_tree and alert["product"] == self.gilbeys
        ]
        self.assertEqual(len(match), 1)
        self.assertEqual(match[0]["opening"], Decimal("9.00"))
        self.assertEqual(match[0]["previous"], Decimal("10.00"))

    def test_opening_draft_cache_is_wired_into_the_sheet(self):
        self.client.force_login(self.fig_manager)
        response = self.client.get(reverse("daily_sales_sheet"))
        self.assertContains(response, 'data-shop-pk="')
        self.assertContains(response, "empire:opening-drafts:v1:")
        self.assertContains(response, "openingDrafts")


class ShopPriceSheetCommandTests(BaseDataTestCase):
    """Per-shop price workbooks: make copies, edit them, import them back."""

    @staticmethod
    def path_in(directory, shop_name):
        return os.path.join(directory, f"price list - {shop_name}.xlsx")

    @staticmethod
    def set_price(path, product_name, cost, selling):
        """Edit a generated workbook the way the owner would by hand."""
        workbook = openpyxl.load_workbook(path)
        sheet = workbook.active
        for row in sheet.iter_rows(min_row=2):
            if str(row[0].value or "").strip() == product_name:
                row[1].value = float(cost)
                row[2].value = float(selling)
        workbook.save(path)

    def test_make_writes_one_copy_per_shop_with_own_prices(self):
        with tempfile.TemporaryDirectory() as tmp:
            call_command("make_shop_price_sheets", "--dir", tmp)
            fig = self.path_in(tmp, "Fig Tree")
            empire = self.path_in(tmp, "Empire Shop")
            self.assertTrue(os.path.exists(fig))
            self.assertTrue(os.path.exists(empire))

            # Each copy carries that shop's selling price for the same product.
            sheet = openpyxl.load_workbook(fig).active
            prices = {
                str(r[0]).strip(): (r[1], r[2])
                for r in ((row[0].value, row[1].value, row[2].value)
                          for row in sheet.iter_rows(min_row=2))
            }
            self.assertEqual(prices["Gilbeys"][1], 550.0)   # Fig Tree sells at 550
            sheet = openpyxl.load_workbook(empire).active
            prices = {
                str(r[0]).strip(): (r[1], r[2])
                for r in ((row[0].value, row[1].value, row[2].value)
                          for row in sheet.iter_rows(min_row=2))
            }
            self.assertEqual(prices["Gilbeys"][1], 600.0)   # Empire sells at 600

    def test_existing_copies_are_not_overwritten_without_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            call_command("make_shop_price_sheets", "--shop", "Fig Tree", "--dir", tmp)
            path = self.path_in(tmp, "Fig Tree")
            self.set_price(path, "Gilbeys", "111", "222")

            call_command("make_shop_price_sheets", "--shop", "Fig Tree", "--dir", tmp)
            sheet = openpyxl.load_workbook(path).active
            edited = [
                (row[1].value, row[2].value)
                for row in sheet.iter_rows(min_row=2)
                if str(row[0].value or "").strip() == "Gilbeys"
            ]
            self.assertEqual(edited, [(111.0, 222.0)])  # the hand edits survived

    def test_import_updates_only_the_matching_shop(self):
        with tempfile.TemporaryDirectory() as tmp:
            call_command("make_shop_price_sheets", "--dir", tmp)
            self.set_price(self.path_in(tmp, "Fig Tree"), "Gilbeys", "500", "700")
            call_command("import_shop_price_sheets", "--dir", tmp)

        fig = ShopProduct.objects.get(shop=self.fig_tree, product=self.gilbeys)
        self.assertEqual(fig.cost_price, Decimal("500.00"))
        self.assertEqual(fig.selling_price, Decimal("700.00"))

        empire = ShopProduct.objects.get(shop=self.empire, product=self.gilbeys)
        self.assertEqual(empire.cost_price, Decimal("450.00"))
        self.assertEqual(empire.selling_price, Decimal("600.00"))

    def test_unknown_products_are_reported_and_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            call_command("make_shop_price_sheets", "--shop", "Fig Tree", "--dir", tmp)
            path = self.path_in(tmp, "Fig Tree")
            workbook = openpyxl.load_workbook(path)
            workbook.active.append(["Mystery Item", 100, 150, "250ml"])
            workbook.save(path)

            out = StringIO()
            call_command("import_shop_price_sheets", path, stdout=out)

        self.assertIn("unknown product", out.getvalue())
        self.assertFalse(MasterProduct.objects.filter(name="Mystery Item").exists())


class ProfitSheetResubmitTests(BaseDataTestCase):
    """Re-submitting a day replaces that day's entries instead of leaving stale ones."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.day = timezone.localdate()
        self.url = reverse("shop_profit_sheet", args=[self.fig_tree.pk])

    def _submit(self, value):
        return self.client.post(
            self.url,
            {"date": self.day.isoformat(), "action": "save_sales",
             f"units_{self.gilbeys.pk}": value},
        )

    def _entry(self):
        return DailySale.objects.filter(
            shop=self.fig_tree, product=self.gilbeys, sale_date=self.day,
            is_profit_sheet_entry=True,
        ).first()

    def test_zero_removes_the_entry(self):
        self._submit("4")
        self.assertIsNotNone(self._entry())
        # Snapshot the day's profit, then zero the quantity.
        self.client.post(
            self.url,
            {"date": self.day.isoformat(), "action": "calculate_daily_profit"},
        )
        self.assertEqual(
            ShopDailyProfit.objects.get(shop=self.fig_tree, profit_date=self.day).gross_profit,
            Decimal("400.00"),
        )

        self._submit("0")

        self.assertIsNone(self._entry())
        saved = ShopDailyProfit.objects.get(shop=self.fig_tree, profit_date=self.day)
        self.assertEqual(saved.gross_profit, Decimal("0.00"))

    def test_positive_value_updates_the_same_entry(self):
        self._submit("4")
        self._submit("6")

        self.assertEqual(
            DailySale.objects.filter(
                shop=self.fig_tree, product=self.gilbeys, sale_date=self.day,
                is_profit_sheet_entry=True,
            ).count(),
            1,
        )
        self.assertEqual(self._entry().units_sold, Decimal("6"))
        self.assertEqual(self._entry().recorded_by, self.owner)

    def test_blank_leaves_the_entry_unchanged(self):
        self._submit("4")
        self._submit("")

        self.assertEqual(self._entry().units_sold, Decimal("4"))


class ProductReportFilterTests(BaseDataTestCase):
    """The reports page and its CSV honour the shop and product filters."""

    def setUp(self):
        super().setUp()
        DailySale.objects.create(
            shop=self.empire, product=self.gilbeys, units_sold=Decimal("2"),
            recorded_by=self.empire_manager,
        )
        self.client.force_login(self.owner)

    def test_product_search_narrows_the_table(self):
        response = self.client.get(reverse("product_report"), {"product": "Gilbeys"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row["product"].name for row in response.context["rows"]], ["Gilbeys"]
        )

    def test_filters_reach_the_csv_export(self):
        response = self.client.get(
            reverse("product_report_csv"),
            {"product": "Gilbeys", "report_shops": [self.empire.pk]},
        )

        self.assertEqual(response.status_code, 200)
        csv_text = streamed_csv(response)
        lines = csv_text.splitlines()
        self.assertEqual(
            lines[1],
            "Date,Shop,Product,Category,Units Sold,Revenue (KSh),Profit (KSh)",
        )
        self.assertEqual(len(lines), 3)
        self.assertIn(",Empire Shop,Gilbeys,250ml,", lines[2])
        self.assertNotIn("Fig Tree", csv_text)

    def test_selected_products_are_not_capped_in_the_exports(self):
        extra_products = [
            MasterProduct.objects.create(name=f"Extra {index}", category="250ml")
            for index in range(8)
        ]
        selected_ids = [product.pk for product in extra_products]
        params = {"products": selected_ids}

        page = self.client.get(reverse("product_report"), params)
        self.assertEqual(len(page.context["selected_products"]), 8)
        self.assertEqual(page.context["selected_product_ids"], selected_ids)
        self.assertNotContains(page, "Products (up to 7)")
        self.assertContains(page, 'id="productPickerSearch"')

        csv_lines = streamed_csv(
            self.client.get(reverse("product_report_csv"), params)
        ).splitlines()
        self.assertEqual(len(csv_lines), 2)

    def test_shop_checkboxes_and_instant_product_catalog_are_rendered(self):
        page = self.client.get(reverse("product_report"))

        self.assertContains(page, 'id="reportFilterForm"')
        self.assertContains(page, 'type="checkbox" name="report_shops"')
        self.assertContains(page, 'id="product-catalog"')
        self.assertNotContains(page, "Ctrl/Cmd-click to select shops")
        self.assertContains(page, f'formaction="{reverse("product_report_csv")}"')


class SingleRowPerDayTests(BaseDataTestCase):
    """One sale row per shop, product and day, whatever recorded it."""

    def test_opening_stock_can_be_corrected_by_hand(self):
        self.client.force_login(self.fig_manager)

        self.client.post(
            reverse("daily_sales_sheet"),
            {
                f"open_{self.gilbeys.pk}": "5",
                f"add_{self.gilbeys.pk}": "10",
                f"total_{self.gilbeys.pk}": "15",
                f"close_{self.gilbeys.pk}": "3",
            },
        )

        sale = DailySale.objects.get(
            shop=self.fig_tree, product=self.gilbeys, sale_date=timezone.localdate()
        )
        self.assertEqual(sale.opening_stock, Decimal("5.00"))
        self.assertEqual(sale.units_sold, Decimal("12.00"))

    def test_stock_sheet_rewrites_a_manual_entry_for_the_same_day(self):
        day = timezone.localdate()
        DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, sale_date=day,
            units_sold=Decimal("4"), is_profit_sheet_entry=True,
            recorded_by=self.fig_manager,
        )
        self.client.force_login(self.fig_manager)

        self.client.post(
            reverse("daily_sales_sheet"),
            {
                f"add_{self.gilbeys.pk}": "10",
                f"total_{self.gilbeys.pk}": "10",
                f"close_{self.gilbeys.pk}": "3",
            },
        )

        rows = DailySale.objects.filter(
            shop=self.fig_tree, product=self.gilbeys, sale_date=day
        )
        self.assertEqual(rows.count(), 1)
        sale = rows.get()
        self.assertTrue(sale.is_stock_entry)
        self.assertFalse(sale.is_profit_sheet_entry)
        # Sold comes from the count (10 - 3), not from the replaced manual 4.
        self.assertEqual(sale.units_sold, Decimal("7.00"))

    def test_profit_sheet_units_entered_twice_keep_the_latest(self):
        day = timezone.localdate()
        url = reverse("shop_profit_sheet", args=[self.fig_tree.pk])
        self.client.force_login(self.owner)

        for units in ("5", "7"):
            self.client.post(
                url,
                {
                    "action": "calculate_daily_profit",
                    "date": day.isoformat(),
                    f"units_{self.gilbeys.pk}": units,
                },
            )

        rows = DailySale.objects.filter(
            shop=self.fig_tree, product=self.gilbeys, sale_date=day
        )
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().units_sold, Decimal("7.00"))

    def test_profit_sheet_entry_replaces_an_older_sale_for_the_same_day(self):
        day = timezone.localdate()
        legacy = DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, sale_date=day,
            units_sold=Decimal("3"), recorded_by=self.fig_manager,
        )
        self.client.force_login(self.owner)

        self.client.post(
            reverse("shop_profit_sheet", args=[self.fig_tree.pk]),
            {
                "action": "calculate_daily_profit",
                "date": day.isoformat(),
                f"units_{self.gilbeys.pk}": "8",
            },
        )

        rows = DailySale.objects.filter(
            shop=self.fig_tree, product=self.gilbeys, sale_date=day
        )
        self.assertEqual(rows.count(), 1)
        sale = rows.get()
        self.assertEqual(sale.pk, legacy.pk)
        self.assertEqual(sale.units_sold, Decimal("8.00"))
        self.assertTrue(sale.is_profit_sheet_entry)
        self.assertEqual(sale.recorded_by, self.owner)


class MergeDuplicateSalesCommandTests(BaseDataTestCase):
    """The cleanup command folds an older sale into the day's manual figure."""

    def setUp(self):
        super().setUp()
        self.day = timezone.localdate()
        self.older = DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, sale_date=self.day,
            units_sold=Decimal("3"), recorded_by=self.fig_manager,
        )
        self.manual = DailySale.objects.create(
            shop=self.fig_tree, product=self.gilbeys, sale_date=self.day,
            units_sold=Decimal("8"), is_profit_sheet_entry=True,
            recorded_by=self.fig_manager,
        )
        ShopDailyProfit.objects.create(
            shop=self.fig_tree, profit_date=self.day,
            sales_revenue=Decimal("5500.00"), product_cost=Decimal("3600.00"),
            gross_profit=Decimal("1350.00"), expense_total=Decimal("0.00"),
            net_profit=Decimal("1350.00"), calculated_by=self.fig_manager,
        )

    def test_dry_run_deletes_nothing(self):
        call_command("merge_duplicate_sales", stdout=StringIO())

        self.assertEqual(
            DailySale.objects.filter(
                shop=self.fig_tree, product=self.gilbeys, sale_date=self.day
            ).count(),
            2,
        )

    def test_apply_keeps_the_manual_entry_and_recalculates_the_day(self):
        call_command("merge_duplicate_sales", "--apply", stdout=StringIO())

        rows = DailySale.objects.filter(
            shop=self.fig_tree, product=self.gilbeys, sale_date=self.day
        )
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().pk, self.manual.pk)
        self.assertEqual(rows.get().units_sold, Decimal("8.00"))

        saved = ShopDailyProfit.objects.get(shop=self.fig_tree, profit_date=self.day)
        # 8 units x (550 - 450) = 800, no longer 1350 from 11 units.
        self.assertEqual(saved.gross_profit, Decimal("800.00"))
        self.assertEqual(saved.sales_revenue, Decimal("4400.00"))


class ServiceWorkerTests(TestCase):
    """The service worker caches pages and only shows offline as a last resort."""

    def test_script_is_revalidated_and_cache_version_bumped(self):
        response = self.client.get(reverse("pwa_service_worker"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/javascript")
        # no-cache: browsers revalidate the script on update checks, so a
        # fixed worker reaches phones instead of a day-old cached copy.
        self.assertEqual(response["Cache-Control"], "no-cache")
        script = response.content.decode()
        self.assertIn("const CACHE_NAME = 'empire-v3';", script)
        self.assertNotIn("empire-v2", script)
        self.assertIn("if (req.method !== 'GET') return;", script)
        self.assertIn("url.origin !== self.location.origin", script)
        self.assertIn("url.pathname.startsWith('/api/')", script)

    def test_navigation_is_cached_and_falls_back_to_cache_before_offline(self):
        script = self.client.get(reverse("pwa_service_worker")).content.decode()
        # Successful navigations (HTML included) are cached...
        self.assertIn("if (res.ok) putInCache(req, res);", script)
        self.assertNotIn("!type.includes('text/html')", script)
        # ...and a failed fetch tries the cached page and one retry before
        # giving up with the offline page, instead of showing it at once.
        self.assertIn("const cached = await caches.match(req);", script)
        self.assertLess(
            script.index("await caches.match(req)"),
            script.index("return new Response(OFFLINE_HTML"),
        )
        self.assertIn("new Response(OFFLINE_HTML", script)
        self.assertIn("status: 503", script)
        self.assertIn("'Content-Type': 'text/html'", script)
