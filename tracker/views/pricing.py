"""Owner pricing editor and the manager price-lookup API."""

import re
from decimal import Decimal
from django.contrib import messages
from django.db import (
    IntegrityError,
    transaction,
)
from django.http import JsonResponse
from django.shortcuts import (
    get_object_or_404,
    redirect,
    render,
)
from django.urls import reverse
from django.views.generic import View

from ..forms import ShopPricingForm
from ..mixins import (
    LoginRequiredMixin,
    ManagerShopAccessMixin,
    OwnerRequiredMixin,
)
from ..models import (
    MasterProduct,
    ProductCategory,
    Shop,
    ShopProduct,
)

from .helpers import (
    _category_options,
    _hidden_product_ids,
    _managed_categories,
    _repair_catalogue,
    _resolve_category,
    _restore_shop_cards,
)


class ShopPricingView(OwnerRequiredMixin, View):
    """Owner-only inline editor for every shop's price card.

    Each shop prices its products independently, so ``GET ?shop=<pk>``
    narrows the page to a single shop's card; without the parameter every
    shop is shown. ``POST`` accepts ``shop_product-<pk>-<field>`` inputs and
    updates each row, so the owner can correct many prices in one submit.

    The other buttons on the page post their own ``action`` instead, so one
    submit never does two jobs at once:

    * ``add_product`` -- the common sheet's add form (name + category).
    * ``edit_master:<pk>`` -- one item's edit button: rename it or move it to
      another category.
    * ``rename_category:<old>`` -- rename a whole category.
    * ``delete_category:<old>`` -- delete a category, moving its items onto
      the chosen category (or leaving them uncategorised).
    * ``sync_catalogue`` -- give every shop a price card for every item, so
      nothing is missing from the daily and profit sheets.
    * ``restore_product:<pk>`` -- switch one item's hidden card back on for
      every shop, so it shows on the sheets again.
    * ``restore_hidden`` -- do the same for every item that no shop shows.
    """

    template_name = "tracker/shop_pricing.html"

    def _current_shop(self, request):
        """Return the shop the editor is scoped to, or ``None`` for all."""
        raw = request.GET.get("shop") or request.POST.get("shop")
        if not raw:
            return None
        return get_object_or_404(Shop, pk=raw)

    def _redirect_url(self, shop):
        """Return the pricing page URL, keeping the shop scope when there is one."""
        url = reverse("shop_pricing")
        if shop is not None:
            url += f"?shop={shop.pk}"
        return url

    def get(self, request, *args, **kwargs):
        """Render the price editor, one card per shop (or a single shop)."""
        shop = self._current_shop(request)
        if shop is not None:
            # A card the owner ticked but an earlier import switched off leaves
            # the item invisible on the shop's daily and profit sheets, so heal
            # the shop being edited before listing it.
            created, reactivated = _repair_catalogue(shop)
            if created or reactivated:
                messages.success(
                    request,
                    f"Restored {created + reactivated} item(s) for {shop.name} "
                    "so they show on its sheets again.",
                )
        grouped = {}
        shop_products = ShopProduct.objects.select_related("shop", "product").order_by(
            "shop__name", "product__name"
        )
        if shop is not None:
            shop_products = shop_products.filter(shop=shop)
        for sp in shop_products:
            grouped.setdefault(sp.shop, []).append(sp)

        products = list(MasterProduct.objects.all().order_by("name", "category"))
        hidden_ids = _hidden_product_ids()
        # One managed-categories query feeds both the pickers and the counts.
        managed_categories = _managed_categories()
        categories = _category_options(managed_categories)

        # Representative card per product for the common sheet, taken from
        # the grouped query above instead of fetching every card a second
        # time. Grouped rows are in shop-name order, so the first shop's
        # card wins, exactly as the old separate ordered query behaved.
        price_map = {}
        for shop_rows in grouped.values():
            for sp in shop_rows:
                price_map.setdefault(sp.product_id, sp)

        counts = {}
        for product in products:
            counts[product.category] = counts.get(product.category, 0) + 1
            product.shop_card = price_map.get(product.pk)
        order = {name: index for index, name in enumerate(categories)}
        category_rows = [
            {"name": category, "count": counts.get(category, 0)}
            for category in managed_categories
        ]
        category_rows.sort(
            key=lambda row: (order.get(row["name"], len(order)), row["name"].casefold())
        )

        return render(
            request,
            self.template_name,
            {
                "grouped_products": grouped,
                "shops": Shop.objects.all(),
                "current_shop": shop,
                "products": products,
                "hidden_ids": hidden_ids,
                "hidden_count": len(hidden_ids),
                "categories": categories,
                "category_rows": category_rows,
                "uncategorised_count": counts.get("", 0),
            },
        )

    def _add_category(self, request, shop):
        """Create an empty category so items can be filed into it later."""
        raw = (request.POST.get("add_category_name") or "").strip()
        if not raw:
            messages.error(request, "Enter a category name.")
            return redirect(self._redirect_url(shop))

        name = _resolve_category(raw)
        if name in _managed_categories():
            messages.warning(request, f"'{name}' already exists.")
            return redirect(self._redirect_url(shop))

        try:
            ProductCategory.objects.create(name=name)
        except IntegrityError:
            messages.warning(request, f"'{name}' already exists.")
        else:
            messages.success(
                request,
                f"Added category '{name}'. Add items to it from the common sheet.",
            )
        return redirect(self._redirect_url(shop))

    def _rename_category(self, request, old, shop):
        """Move every item in ``old`` onto the submitted category name."""
        new = _resolve_category(request.POST.get(f"cat_new_{old}"))
        products = list(MasterProduct.objects.filter(category=old).order_by("name"))
        registered = ProductCategory.objects.filter(name=old).first()
        if not products and registered is None:
            messages.warning(request, f"'{old}' has no items to rename.")
        elif not new:
            messages.error(request, "Enter the new category name.")
        elif new == old:
            messages.warning(request, "No category change was submitted.")
        else:
            changed = 0
            clashes = 0
            for product in products:
                try:
                    with transaction.atomic():
                        product.category = new
                        product.save(update_fields=["category"])
                except IntegrityError:
                    clashes += 1
                else:
                    changed += 1
            if registered is not None:
                try:
                    with transaction.atomic():
                        registered.name = new
                        registered.save(update_fields=["name"])
                except IntegrityError:
                    registered.delete()
                else:
                    changed += 1
            label = new if new else "Uncategorised"
            if changed:
                messages.success(
                    request, f"Renamed '{old}' to '{label}' for {changed} item(s)."
                )
            if clashes:
                messages.warning(
                    request,
                    f"{clashes} item(s) were left on '{old}': a product with the "
                    f"same name already exists in '{label}'.",
                )
        return redirect(self._redirect_url(shop))

    def _delete_category(self, request, old, shop):
        """Remove a category, moving its items onto the chosen target."""
        target = _resolve_category(request.POST.get(f"cat_move_{old}"))
        products = list(MasterProduct.objects.filter(category=old).order_by("name"))
        registered = ProductCategory.objects.filter(name=old).first()
        changed = 0
        clashes = 0
        for product in products:
            try:
                with transaction.atomic():
                    product.category = target
                    product.save(update_fields=["category"])
            except IntegrityError:
                clashes += 1
            else:
                changed += 1
        if registered is not None:
            registered.delete()
        label = target if target else "Uncategorised"
        if changed:
            messages.success(
                request,
                f"Deleted '{old}': moved {changed} item(s) to '{label}'.",
            )
        elif registered is not None:
            messages.success(request, f"Deleted category '{old}'.")
        if clashes:
            messages.warning(
                request,
                f"{clashes} item(s) stayed on '{old}': a product with the same "
                f"name already exists in '{label}'.",
            )
        if not products and registered is None:
            messages.warning(request, f"'{old}' has no items.")
        return redirect(self._redirect_url(shop))

    def _edit_master(self, request, pk, shop):
        """Save one item's name/category/pricing from its row's edit button."""
        product = MasterProduct.objects.filter(pk=pk).first()
        if product is None:
            messages.error(request, "That item no longer exists.")
            return redirect(self._redirect_url(shop))

        name = (request.POST.get(f"master-{pk}-name") or "").strip()
        category = _resolve_category(request.POST.get(f"master-{pk}-category"))
        cost = ShopPricingForm.to_decimal(request.POST.get(f"master-{pk}-cost_price"))
        sell = ShopPricingForm.to_decimal(request.POST.get(f"master-{pk}-selling_price"))
        if not name:
            messages.error(request, f"Product #{pk}: name cannot be empty.")
            return redirect(self._redirect_url(shop))

        label = product.name
        changed = False
        if name != product.name or category != product.category:
            product.name = name
            product.category = category
            try:
                product.save(update_fields=["name", "category"])
                changed = True
            except IntegrityError:
                messages.error(
                    request,
                    f"Could not save '{label}' as '{name}': a product with the "
                    "same name already exists in that category.",
                )
                return redirect(self._redirect_url(shop))

        cards = ShopProduct.objects.filter(product=product)
        if shop is not None:
            cards = cards.filter(shop=shop)
        for card in cards:
            card_changed = False
            if cost is not None and cost >= Decimal("0.00"):
                new_cost = cost.quantize(Decimal("0.01"))
                if card.cost_price != new_cost:
                    card.cost_price = new_cost
                    card_changed = True
            if sell is not None and sell >= Decimal("0.00"):
                new_sell = sell.quantize(Decimal("0.01"))
                if card.selling_price != new_sell:
                    card.selling_price = new_sell
                    card_changed = True
            if card_changed:
                card.save(update_fields=["cost_price", "selling_price"])
                changed = True

        if changed:
            scope = shop.name if shop is not None else "all shops"
            messages.success(request, f"Saved '{label}' ({scope}).")
        else:
            messages.warning(request, f"'{name}' was not changed.")
        return redirect(self._redirect_url(shop))

    def post(self, request, *args, **kwargs):
        """Apply the submitted prices, then redirect back with a summary."""
        shop = self._current_shop(request)
        action = (request.POST.get("action") or "").strip()

        if action == "sync_catalogue":
            created = reactivated = 0
            for target_shop in Shop.objects.all():
                made, switched_on = _repair_catalogue(target_shop)
                created += made
                reactivated += switched_on
            if created or reactivated:
                messages.success(
                    request,
                    f"Fixed {created + reactivated} card(s): {created} created and "
                    f"{reactivated} switched back on, so every item appears on its "
                    "shop's sheets. Set the prices that are 0.00.",
                )
            else:
                messages.success(
                    request, "Every shop already has a card for every item."
                )
            return redirect(self._redirect_url(shop))

        if action == "add_category":
            return self._add_category(request, shop)

        kind, _, value = action.partition(":")
        if kind == "restore_product" and value.isdigit():
            product = MasterProduct.objects.filter(pk=int(value)).first()
            if product is None:
                messages.error(request, "That item no longer exists.")
                return redirect(self._redirect_url(shop))
            created, reactivated = _restore_shop_cards(product)
            messages.success(
                request,
                f"'{product.name}' is back on every shop's sheets"
                f"{f' ({created} new card(s), {reactivated} switched back on)' if created or reactivated else ' (already shown)'}.",
            )
            return redirect(self._redirect_url(shop))
        if kind == "restore_hidden":
            hidden = list(MasterProduct.objects.filter(pk__in=_hidden_product_ids()))
            if not hidden:
                messages.success(request, "Every item is already on the sheets.")
            else:
                for product in hidden:
                    _restore_shop_cards(product)
                names = ", ".join(product.name for product in hidden)
                messages.success(
                    request,
                    f"Showed {len(hidden)} hidden item(s) on every shop's sheets: {names}.",
                )
            return redirect(self._redirect_url(shop))
        if kind == "rename_category" and value:
            return self._rename_category(request, value, shop)
        if kind == "delete_category" and value:
            return self._delete_category(request, value, shop)
        if kind == "edit_master" and value.isdigit():
            return self._edit_master(request, int(value), shop)

        # --- Product catalog edits (common sheet): add / rename items ---
        # The browser posts every row of these sheets, so parse the submitted
        # keys first and touch the database once per kind of row instead of
        # per product: categories resolve against one precomputed option
        # list, cards come back in a single query, and only rows whose values
        # actually changed are written (one bulk UPDATE). The old per-row
        # queries and unconditional saves cost hundreds of round-trips to the
        # hosted database on every submit.
        product_updates = 0
        category_options = _category_options()
        # Add a new item
        new_name = (request.POST.get("new_product_name") or "").strip()
        new_category = (request.POST.get("new_product_category") or "").strip()
        if new_category == "__new__":
            new_category = (request.POST.get("new_category_name") or "").strip()
            if new_name and not new_category:
                messages.error(request, "Enter a name for the new category.")
                new_name = ""
        new_category = _resolve_category(new_category, category_options)
        new_cost = ShopPricingForm.to_decimal(request.POST.get("new_product_cost_price"))
        new_sell = ShopPricingForm.to_decimal(request.POST.get("new_product_selling_price"))
        if new_cost is None or new_cost < Decimal("0.00"):
            new_cost = Decimal("0.00")
        if new_sell is None or new_sell < Decimal("0.00"):
            new_sell = Decimal("0.00")
        new_cost = new_cost.quantize(Decimal("0.01"))
        new_sell = new_sell.quantize(Decimal("0.01"))
        if new_name:
            try:
                with transaction.atomic():
                    product = MasterProduct.objects.create(
                        name=new_name, category=new_category, is_manual=True
                    )
                    cards = []
                    for target_shop in Shop.objects.all():
                        use_prices = shop is None or target_shop.pk == shop.pk
                        cards.append(
                            ShopProduct(
                                shop=target_shop,
                                product=product,
                                cost_price=new_cost if use_prices else Decimal("0.00"),
                                selling_price=new_sell if use_prices else Decimal("0.00"),
                                is_active=True,
                            )
                        )
                    ShopProduct.objects.bulk_create(cards)
                if shop is None:
                    if new_cost == 0 and new_sell == 0:
                        messages.success(
                            request,
                            f"Added '{new_name}' to every shop. Set its prices "
                            "on each shop card.",
                        )
                    else:
                        messages.success(
                            request, f"Added '{new_name}' with prices for all shops."
                        )
                else:
                    messages.success(request, f"Added '{new_name}' and set its prices for {shop.name} (other shops set to 0.00).")
                product_updates += 1
            except Exception:
                messages.error(
                    request,
                    f"Could not add '{new_name}' (maybe a duplicate name+category).",
                )

        # Rename / reprice existing items submitted from the common sheet.
        submitted_master_ids = {
            int(match.group(1))
            for key in request.POST.keys()
            if (match := re.match(r"master-(\d+)-name$", key))
        }
        if submitted_master_ids:
            products = {
                product.pk: product
                for product in MasterProduct.objects.filter(pk__in=submitted_master_ids)
            }
            card_query = ShopProduct.objects.filter(product_id__in=submitted_master_ids)
            if shop is not None:
                card_query = card_query.filter(shop=shop)
            cards_by_product = {}
            for card in card_query:
                cards_by_product.setdefault(card.product_id, []).append(card)

            changed_cards = []
            for pk in submitted_master_ids:
                product = products.get(pk)
                if product is None:
                    continue
                prefix = f"master-{pk}-"
                name_raw = (request.POST.get(prefix + "name") or "").strip()
                if not name_raw:
                    messages.error(request, f"Product #{pk}: name cannot be empty.")
                    continue
                cat_raw = _resolve_category(
                    request.POST.get(prefix + "category"), category_options
                )
                cost_raw = request.POST.get(prefix + "cost_price")
                sell_raw = request.POST.get(prefix + "selling_price")

                changed = False
                if name_raw != product.name or cat_raw != product.category:
                    old_name = product.name
                    product.name = name_raw
                    product.category = cat_raw
                    try:
                        product.save(update_fields=["name", "category"])
                    except Exception:
                        messages.error(
                            request,
                            f"Could not update '{old_name}' (maybe a duplicate name+category).",
                        )
                        continue
                    changed = True

                if cost_raw is not None or sell_raw is not None:
                    cost = ShopPricingForm.to_decimal(cost_raw)
                    sell = ShopPricingForm.to_decimal(sell_raw)
                    for card in cards_by_product.get(pk, []):
                        card_changed = False
                        if cost is not None and cost >= Decimal("0.00"):
                            new_cost = cost.quantize(Decimal("0.01"))
                            if card.cost_price != new_cost:
                                card.cost_price = new_cost
                                card_changed = True
                        if sell is not None and sell >= Decimal("0.00"):
                            new_sell = sell.quantize(Decimal("0.01"))
                            if card.selling_price != new_sell:
                                card.selling_price = new_sell
                                card_changed = True
                        if card_changed:
                            changed_cards.append(card)
                            changed = True
                if changed:
                    product_updates += 1
            if changed_cards:
                ShopProduct.objects.bulk_update(
                    changed_cards, ["cost_price", "selling_price"]
                )
        if product_updates:
            messages.success(request, f"Saved {product_updates} product change(s).")

        # Per-shop price cards: only the submitted rows that actually changed.
        updates = 0
        submitted_card_ids = {
            int(match.group(1))
            for key in request.POST.keys()
            if (
                match := re.match(
                    r"shop_product-(\d+)-(?:cost_price|selling_price|is_active)$", key
                )
            )
        }
        if submitted_card_ids:
            card_query = ShopProduct.objects.select_related("shop", "product").filter(
                pk__in=submitted_card_ids
            )
            if shop is not None:
                card_query = card_query.filter(shop=shop)
            changed_cards = []
            for sp in card_query:
                prefix = f"shop_product-{sp.pk}-"
                cost = ShopPricingForm.to_decimal(request.POST.get(prefix + "cost_price"))
                sell = ShopPricingForm.to_decimal(request.POST.get(prefix + "selling_price"))
                active = request.POST.get(prefix + "is_active") == "on"

                problems = []
                if cost is None or cost < Decimal("0.00"):
                    problems.append(f"{sp.product} @ {sp.shop.name}: invalid cost price.")
                if sell is None or sell < Decimal("0.00"):
                    problems.append(f"{sp.product} @ {sp.shop.name}: invalid selling price.")
                if problems:
                    for problem in problems:
                        messages.error(request, problem)
                    continue

                new_cost = cost.quantize(Decimal("0.01"))
                new_sell = sell.quantize(Decimal("0.01"))
                if (
                    sp.cost_price != new_cost
                    or sp.selling_price != new_sell
                    or sp.is_active != active
                ):
                    sp.cost_price = new_cost
                    sp.selling_price = new_sell
                    sp.is_active = active
                    changed_cards.append(sp)
            if changed_cards:
                ShopProduct.objects.bulk_update(
                    changed_cards, ["cost_price", "selling_price", "is_active"]
                )
                updates = len(changed_cards)

        if updates:
            messages.success(request, f"Saved prices for {updates} product(s).")
        else:
            messages.warning(request, "No price changes were submitted.")
        return redirect(self._redirect_url(shop))


class ShopProductPriceAPIView(LoginRequiredMixin, ManagerShopAccessMixin, View):
    """Return the selling price of a product for the requesting shop."""

    def get(self, request, product_id, *args, **kwargs):
        """Return ``{selling_price}`` as JSON."""
        shop_product = (
            ShopProduct.objects.filter(shop=self.shop, product_id=product_id)
            .select_related("product")
            .first()
        )
        if shop_product is None or not shop_product.is_active:
            return JsonResponse(
                {"error": "Product is not available for this shop."}, status=404
            )

        return JsonResponse(
            {
                "product": str(shop_product.product),
                "selling_price": str(shop_product.selling_price),
            }
        )
