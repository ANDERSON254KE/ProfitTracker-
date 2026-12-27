"""Views for the multi-shop profit tracker (package).

Split from the former single ``tracker/views.py`` by role/feature:

* :mod:`.helpers` -- shared helpers, constants, sheet context
* :mod:`.auth` -- login/logout/dashboard redirect
* :mod:`.owner` -- owner dashboard, orders, worker profiles
* :mod:`.manager` -- manager dashboard, sale entry, daily sheet
* :mod:`.sheets` -- owner profit sheet and edit-request reviews
* :mod:`.pricing` -- pricing editor and price-lookup API
* :mod:`.reports` -- comparisons, reports and CSV/XLSX exports
* :mod:`.alerts` -- stock alerts and dismissals
* :mod:`.pwa` -- icons, manifest and service worker

This ``__init__`` re-exports every view (and the helpers tests import)
so existing ``from tracker.views import ...`` / ``views.X`` usage in
``tracker/urls.py`` and ``tracker/tests.py`` keeps working unchanged.

Role rules are unchanged: OWNER sees every shop, MANAGER only
``request.user.assigned_shop``. Profit figures are always aggregated
from :class:`~tracker.models.DailySale` rows computed by the model.
"""

from .helpers import (  # noqa: F401
    _attach_worker_short_balances,
    _category_options,
    _csv_row,
    _daily_sheet_openings,
    _display_name,
    _ensure_shop_cards,
    _hidden_product_ids,
    _input_value,
    _latest_sale_rows,
    _managed_categories,
    _manager_short_balance,
    _money,
    _movement_inputs,
    _notify_owners,
    _parse_date,
    _parse_int_values,
    _parse_money_input,
    _repair_catalogue,
    _resolve_category,
    _restore_shop_cards,
    _save_shop_daily_profit,
    _shop_sales,
    _sync_manager_salary,
    _sync_shop_manager,
    _worker_directory,
    build_daily_sheet_context,
)

from .auth import (  # noqa: F401
    DashboardRedirectView,
    LoginView,
    LogoutView,
)

from .owner import (  # noqa: F401
    ManagerShortCreateView,
    ManagerShortDeleteView,
    OrderListView,
    OwnerDashboardView,
    OwnerNotificationsCountView,
    OwnerNotificationsReadView,
    WorkerProfileDeleteView,
    WorkerProfileUpdateView,
    WorkerProfileView,
)

from .manager import (  # noqa: F401
    DailySaleCreateView,
    DailySalesSheetView,
    DepositMessageSubmitView,
    ManagerAccountView,
    ManagerDashboardView,
)

from .sheets import (  # noqa: F401
    ReviewSheetEditRequestView,
    ShopProfitSheetView,
)

from .pricing import (  # noqa: F401
    ShopPricingView,
    ShopProductPriceAPIView,
)

from .reports import (  # noqa: F401
    AllShopsProfitWorkbookView,
    ProductComparisonCSVView,
    ProductComparisonView,
    ProductReportCSVView,
    ProductReportView,
    ShopDetailView,
    ShopProfitCSVView,
    ShopReportCSVView,
    _all_shops_profit_date_range,
    _all_time_summary,
    _daily_sales_csv_response,
    _daily_sales_queryset,
    _daily_sales_rows,
    _daily_sales_workbook_response,
    _product_report_rows,
    _report_request_filters,
    _shop_report_data,
)

from .alerts import (  # noqa: F401
    DismissAllStockAlertsView,
    DismissStockAlertView,
    StockAlertsView,
    _low_stock_orders,
    _opening_stock_alerts,
)

from .pwa import (  # noqa: F401
    _icon_png,
    pwa_icon,
    pwa_manifest,
    pwa_service_worker,
)

__all__ = [
    "_attach_worker_short_balances",
    "_category_options",
    "_csv_row",
    "_daily_sheet_openings",
    "_display_name",
    "_ensure_shop_cards",
    "_hidden_product_ids",
    "_input_value",
    "_latest_sale_rows",
    "_managed_categories",
    "_manager_short_balance",
    "_money",
    "_movement_inputs",
    "_notify_owners",
    "_parse_date",
    "_parse_int_values",
    "_parse_money_input",
    "_repair_catalogue",
    "_resolve_category",
    "_restore_shop_cards",
    "_save_shop_daily_profit",
    "_shop_sales",
    "_sync_manager_salary",
    "_sync_shop_manager",
    "_worker_directory",
    "build_daily_sheet_context",
    "DashboardRedirectView",
    "LoginView",
    "LogoutView",
    "ManagerShortCreateView",
    "ManagerShortDeleteView",
    "OrderListView",
    "OwnerDashboardView",
    "OwnerNotificationsCountView",
    "OwnerNotificationsReadView",
    "WorkerProfileDeleteView",
    "WorkerProfileUpdateView",
    "WorkerProfileView",
    "DailySaleCreateView",
    "DailySalesSheetView",
    "DepositMessageSubmitView",
    "ManagerAccountView",
    "ManagerDashboardView",
    "ReviewSheetEditRequestView",
    "ShopProfitSheetView",
    "ShopPricingView",
    "ShopProductPriceAPIView",
    "AllShopsProfitWorkbookView",
    "ProductComparisonCSVView",
    "ProductComparisonView",
    "ProductReportCSVView",
    "ProductReportView",
    "ShopDetailView",
    "ShopProfitCSVView",
    "ShopReportCSVView",
    "_all_shops_profit_date_range",
    "_all_time_summary",
    "_daily_sales_csv_response",
    "_daily_sales_queryset",
    "_daily_sales_rows",
    "_daily_sales_workbook_response",
    "_product_report_rows",
    "_report_request_filters",
    "_shop_report_data",
    "DismissAllStockAlertsView",
    "DismissStockAlertView",
    "StockAlertsView",
    "_low_stock_orders",
    "_opening_stock_alerts",
    "_icon_png",
    "pwa_icon",
    "pwa_manifest",
    "pwa_service_worker",
]
