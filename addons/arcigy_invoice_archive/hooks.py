# Arcigy s. r. o. (IČ DPH SK2122784257) archives its invoices. The production database holds only that
# company; before the invoicing setup fills in its VAT number it is still called "My Company", so a database
# with a single company enables it too. Any other company is switched on by hand on the company form.
ARCIGY_VAT = "SK2122784257"


def post_init_hook(env):
    companies = env["res.company"].sudo().with_context(active_test=False)
    arcigy = companies.search([("vat", "=", ARCIGY_VAT)])
    if not arcigy:
        everything = companies.search([])
        arcigy = everything if len(everything) == 1 else arcigy
    arcigy.write({"arcigy_invoice_archive": True})
