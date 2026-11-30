{
    "name": "Arcigy používanie appky",
    "version": "19.0.1.0.0",
    "summary": "Weekly and monthly usage reports from Arcigy Kitchen: hours, projects, tools, AI, retention",
    "category": "Sales/CRM",
    "license": "LGPL-3",
    "author": "Arcigy",
    "depends": ["arcigy_client_crm", "mail"],
    "data": [
        "security/ir.model.access.csv",
        "data/usage_report_data.xml",
        "views/usage_report_views.xml",
    ],
    "application": False,
    "installable": True,
}
