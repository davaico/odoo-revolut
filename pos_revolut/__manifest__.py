{
    "name": "POS Revolut",
    "version": "18.0.1.0.13",
    "category": "Sales/Point of Sale",
    "summary": "Configure a Revolut payment terminal for Point of Sale",
    "description": """
Connect Odoo Point of Sale to a Revolut payment terminal. Supports retail registers and, with the free Restaurant companion, Restaurant
registers. Supports split payments, terminal-selected tips, full and partial
refunds, interrupted-payment recovery and discovery of external refunds.
Checkout completes after payment verification and native Odoo validation.

Requires an administered Odoo server, a Revolut Merchant account, authorized
Merchant API credentials, an online compatible terminal in Pay at Counter mode,
and permissions for terminal operations and payments_report creation, polling
and download. On Odoo.sh, administrators can enter keys in restricted Database
credential authorities; Environment variable credentials remain available for
deployments with persistent worker secret injection. Keys stay on the server.
Database keys are included in backups; masking is not encryption. Live Revolut
access is blocked on Odoo.sh test builds and neutralized database copies.
Retail requires point_of_sale. Restaurant registers also require pos_restaurant
and the matching pos_revolut_restaurant_integration addon. Verified runtime:
Odoo Community 18.0.20261015 and PostgreSQL 16.14. Bounded Odoo.sh Enterprise 18
installation, copy safety and worker recovery were also verified with mocked
provider traffic. Client activation and live acceptance remain separate steps.

External service and data: the server contacts the Revolut Merchant API for
terminal discovery, payments, refunds, status checks and payment reports. It
sends amounts, currency, location and terminal identifiers, fulfilment type,
the integration partner identifier, technical order/payment-line identifiers, provider
transaction references, refund/idempotency references and report filters/options.
Merchant credentials authenticate server-side calls. Card details are handled
by the terminal and Revolut; this addon does not send customer contact details
or product lines. Odoo records payment/refund references, verified amounts and
statuses for recovery and reconciliation.

Use terminal-selected tips; Odoo-entered tips and Restaurant Add tips after
payment are unsupported. This addon provides Dine In/Takeout presets and pickup scheduling on Odoo 18.
Timed Takeout requires a pickup slot before payment.
Retail currently maps fulfilment to Eat In. Internet access is required.

Free and open source under LGPL-3. Developed and maintained by Davai.
This integration has been validated by Revolut. It is not an official Odoo product.
Revolut hardware, account and processing charges are separate from the free addon.
""",
    "author": "Davai",
    "images": ["static/description/revolut-terminal.jpg"],
    "depends": ["point_of_sale"],
    "data": [
        "security/ir.model.access.csv",
        "security/revolut_reconciliation_rules.xml",
        "data/pos_preset_data.xml",
        "data/revolut_reconciliation_cron.xml",
        "views/pos_payment_method_views.xml",
        "views/pos_config_views.xml",
        "views/pos_preset_views.xml",
        "views/product_combo_views.xml",
        "views/revolut_credential_views.xml",
        "views/revolut_reconciliation_views.xml",
        "views/revolut_refund_views.xml",
        "views/external_refund_completion_views.xml",
        "views/revolut_cart_views.xml",
    ],
    "assets": {
        "point_of_sale._assets_pos": [
            "pos_revolut/static/src/app/**/*.js",
            "pos_revolut/static/src/app/**/*.xml",
            "pos_revolut/static/src/app/**/*.scss",
        ],
        "web.assets_tests": [
            "pos_revolut/static/tests/tours/**/*.js",
            ("remove", "pos_revolut/static/tests/tours/pos_revolut_other_terminal.js"),
        ],
        "point_of_sale.assets_debug": [
            "pos_revolut/static/tests/tours/receipt_screen_util.js",
            "pos_revolut/static/tests/tours/pos_revolut_other_terminal.js",
        ],
    },
    "license": "LGPL-3",
    "installable": True,
    "post_init_hook": "post_init_hook",
}
