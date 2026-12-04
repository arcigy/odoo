{
    "name": "Arcigy klienti",
    "version": "19.0.1.3.0",
    "summary": "Client-focused CRM on res.partner: contract, MRR and receivables per client",
    "category": "Sales/CRM",
    "license": "LGPL-3",
    "author": "Arcigy",
    "depends": ["contacts", "account", "mail", "product", "web"],
    "data": [
        "security/security.xml",
        "security/ir.model.access.csv",
        "data/crm_data.xml",
        "data/product_data.xml",
        "views/client_metric_views.xml",
        "views/res_partner_views.xml",
        "views/client_invoice_views.xml",
        "views/report_invoice_arcigy.xml",
    ],
    "assets": {
        "web.report_assets_common": ["arcigy_client_crm/static/src/scss/report_arcigy.scss"],
    },
    "application": False,
    "installable": True,
}
