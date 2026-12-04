from odoo import fields, models


class ResCompany(models.Model):
    _inherit = "res.company"

    arcigy_invoice_archive = fields.Boolean(
        string="Ukladať faktúry na Storage Box",
        help="Každá zaúčtovaná faktúra a dobropis tejto firmy sa do pár minút uloží ako PDF na Storage Box "
        "(priečinok rok/číslo.pdf). Pripojenie je v premenných prostredia ARCIGY_INVOICE_ARCHIVE_*.",
    )
