# Automatic monthly invoices are issued by Arcigy s. r. o. (IČ DPH SK2122784257) only. A database with a single company
# (a fresh or test database before the invoicing setup fills in the VAT number) enables it too; any other company
# stays off.
ARCIGY_VAT = "SK2122784257"


def enable_auto_invoicing(env):
    companies = env["res.company"].sudo().with_context(active_test=False)
    arcigy = companies.search([("vat", "=", ARCIGY_VAT)])
    if not arcigy:
        everything = companies.search([])
        arcigy = everything if len(everything) == 1 else arcigy
    arcigy.write({"arcigy_auto_invoicing": True})


def post_init_hook(env):
    enable_auto_invoicing(env)
