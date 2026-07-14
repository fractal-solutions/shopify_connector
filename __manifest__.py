{
    "name": "Shopify Connector",
    "summary": "Sync Shopify orders into Odoo and push products, prices, and stock from Odoo",
    "version": "19.0.1.0.0",
    "category": "Connectors",
    "author": "",
    "license": "LGPL-3",
    "depends": ["base", "sale", "stock", "sale_stock", "delivery", "stock_delivery", "mail"],
    "data": [
        "security/ir.model.access.csv",
        "data/sync_cron.xml",
        "views/shopify_instance_views.xml",
        "views/shopify_webhook_views.xml",
        "views/product_views.xml",
        "views/sale_views.xml",
        "views/res_partner_views.xml"
    ],
    "installable": True,
    "application": True
}
