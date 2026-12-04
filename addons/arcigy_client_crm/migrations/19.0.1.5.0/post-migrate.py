from odoo import SUPERUSER_ID, api

from odoo.addons.arcigy_client_crm.hooks import enable_auto_invoicing


def migrate(cr, version):
    enable_auto_invoicing(api.Environment(cr, SUPERUSER_ID, {}))
