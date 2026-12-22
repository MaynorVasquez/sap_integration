import frappe
from frappe import _

from sap_integration.api.sap_auth import get_credentials


def url_endpoint_post(doctype_mapeo, company, docname=None, *, required=True):
    mapping = frappe.get_doc(doctype_mapeo, docname)
    for row in mapping.company_detalle:
        if row.company == company:
            if not row.endpoint:
                frappe.throw(_("Configura el endpoint SAP para {0} en {1}.").format(company, doctype_mapeo))
            _, base_url, _ = get_credentials(company)
            return f"{base_url.rstrip('/')}/{row.endpoint.lstrip('/')}"

    if required:
        frappe.throw(_("Agrega la compañía {0} al mapeo {1} para enviar datos a SAP.").format(company, doctype_mapeo))
