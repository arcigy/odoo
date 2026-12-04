{
    "name": "Arcigy archív faktúr",
    "version": "19.0.1.1.0",
    "summary": "Every posted customer invoice and credit note as PDF on the Hetzner Storage Box (SFTP)",
    "category": "Accounting",
    "license": "LGPL-3",
    "author": "Arcigy",
    "depends": ["account", "mail"],
    "external_dependencies": {"python": ["paramiko"]},
    "data": [
        "security/ir.model.access.csv",
        "data/ir_cron.xml",
        "views/invoice_archive_views.xml",
    ],
    "post_init_hook": "post_init_hook",
    "application": False,
    "installable": True,
}
