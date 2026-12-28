import frappe

PRODUCTION_RETURN_TYPE = "Return of Production"


def ensure_production_return_type():
	if not frappe.db.exists("Stock Entry Type", PRODUCTION_RETURN_TYPE):
		frappe.get_doc({"doctype": "Stock Entry Type", "purpose": "Material Receipt"}).insert(
			ignore_permissions=True, set_name=PRODUCTION_RETURN_TYPE
		)
