"""URL routing for the tracker.

    /                                 -> redirect to the right dashboard
    /login/  /logout/
    /owner/dashboard/                 -> owner, all shops
    /owner/pricing/                   -> owner, inline price editor
    /owner/profiles/                  -> owner, worker profiles
    /manager/dashboard/               -> manager, their shop only
    /manager/sale/add/                -> manager, record a sale
    /api/shop-product-price/<pk>/     -> manager, price lookup for the preview JS
    /product-comparison/              -> owner, compare up to 5 products
    /products/report/                 -> owner, all-products cross-shop report
    /shops/<pk>/                      -> owner, one shop's report (most sold, dated profits)
    /shops/<pk>/export/               -> owner, that shop's report as CSV
"""

from django.urls import path

from . import views

# PWA assets are served from the root scope so the service worker controls the whole app.

# No app_name/namespace: route names stay flat ("login", "owner_dashboard")
# so they can be used directly in settings.LOGIN_URL and template {% url %}.
urlpatterns = [
    path("", views.DashboardRedirectView.as_view(), name="dashboard"),
    path("login/", views.LoginView.as_view(), name="login"),
    path("logout/", views.LogoutView.as_view(), name="logout"),
    # Owner area
    path("owner/dashboard/", views.OwnerDashboardView.as_view(), name="owner_dashboard"),
    path("owner/orders/", views.OrderListView.as_view(), name="orders"),
    path("owner/alerts/", views.StockAlertsView.as_view(), name="stock_alerts"),
    path("owner/alerts/dismiss/", views.DismissStockAlertView.as_view(), name="stock_alert_dismiss"),
    path(
        "owner/alerts/dismiss-all/",
        views.DismissAllStockAlertsView.as_view(),
        name="stock_alert_dismiss_all",
    ),
    path("owner/notifications/read/", views.OwnerNotificationsReadView.as_view(), name="owner_notifications_read"),
    path("owner/notifications/count/", views.OwnerNotificationsCountView.as_view(), name="owner_notifications_count"),
    path("owner/sheet-requests/<int:pk>/<str:decision>/", views.ReviewSheetEditRequestView.as_view(), name="sheet_edit_request_review"),
    path("owner/pricing/", views.ShopPricingView.as_view(), name="shop_pricing"),
    path("owner/profiles/", views.WorkerProfileView.as_view(), name="worker_profiles"),
    path(
        "owner/profiles/<int:pk>/",
        views.WorkerProfileUpdateView.as_view(),
        name="worker_profile_edit",
    ),
    path(
        "owner/profiles/<int:pk>/shorts/",
        views.ManagerShortCreateView.as_view(),
        name="worker_short_add",
    ),
    path(
        "owner/profiles/<int:pk>/shorts/<int:short_pk>/delete/",
        views.ManagerShortDeleteView.as_view(),
        name="worker_short_delete",
    ),
    path(
        "owner/profiles/<int:pk>/delete/",
        views.WorkerProfileDeleteView.as_view(),
        name="worker_profile_delete",
    ),
    # Manager area
    path(
        "manager/dashboard/",
        views.ManagerDashboardView.as_view(),
        name="manager_dashboard",
    ),
    path(
        "manager/account/",
        views.ManagerAccountView.as_view(),
        name="manager_account",
    ),
    path(
        "manager/sale/add/",
        views.DailySaleCreateView.as_view(),
        name="daily_sale_create",
    ),
    path(
        "manager/sheet/",
        views.DailySalesSheetView.as_view(),
        name="daily_sales_sheet",
    ),
    path(
        "manager/sheet/deposit/",
        views.DepositMessageSubmitView.as_view(),
        name="deposit_message_submit",
    ),
    path(
        "shops/<int:shop_pk>/profit-sheet/",
        views.ShopProfitSheetView.as_view(),
        name="shop_profit_sheet",
    ),
    # JSON helper for the live profit preview
    path(
        "api/shop-product-price/<int:product_id>/",
        views.ShopProductPriceAPIView.as_view(),
        name="shop_product_price",
    ),
    # Product comparison page - owner can compare up to 5 products across all shops
    path(
        "product-comparison/",
        views.ProductComparisonView.as_view(),
        name="product_comparison",
    ),
    path(
        "product-comparison/export/",
        views.ProductComparisonCSVView.as_view(),
        name="product_comparison_csv",
    ),
    # All-products cross-shop report with CSV export
    path(
        "products/report/",
        views.ProductReportView.as_view(),
        name="product_report",
    ),
    path(
        "products/report/export/",
        views.ProductReportCSVView.as_view(),
        name="product_report_csv",
    ),
    path(
        "profit-sheets/export/",
        views.ShopProfitCSVView.as_view(),
        name="profit_sheet_csv",
    ),
    path(
        "products/report/profit-sheet.xlsx",
        views.AllShopsProfitWorkbookView.as_view(),
        name="all_shops_profit_workbook",
    ),
    # Per-shop report pages (owner dashboard shop cards link here)
    path(
        "shops/<int:pk>/",
        views.ShopDetailView.as_view(),
        name="shop_detail",
    ),
    path(
        "shops/<int:pk>/export/",
        views.ShopReportCSVView.as_view(),
        name="shop_report_csv",
    ),
    # PWA
    path("manifest.json", views.pwa_manifest, name="pwa_manifest"),
    path("sw.js", views.pwa_service_worker, name="pwa_service_worker"),
    path("icon-<int:size>.png", views.pwa_icon, name="pwa_icon"),
]
