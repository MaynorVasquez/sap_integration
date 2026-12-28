import json
from pathlib import Path

import frappe
from frappe.model.document import get_controller
from frappe.tests import IntegrationTestCase

from sap_integration.install import PRODUCTION_RETURN_TYPE
from sap_integration.overrides.delivery_note import SAPDeliveryNoteMixin
from sap_integration.overrides.stock_entry import SAPStockEntryMixin
from sap_integration.utils.validate_expired_date import SAPSalesInvoiceMixin


class TestInstallation(IntegrationTestCase):
    def test_custom_fields_exist_and_have_valid_anchors(self):
        fixture = Path(frappe.get_app_path("sap_integration", "fixtures", "custom_field.json"))
        fields = json.loads(fixture.read_text(encoding="utf-8"))
        export_hooks = frappe.get_hooks("fixtures", app_name="sap_integration")
        self.assertEqual(set(export_hooks[0]["filters"][0][2]), {field["name"] for field in fields})

        for field in fields:
            with self.subTest(field=field["name"]):
                self.assertTrue(frappe.db.has_column(field["dt"], field["fieldname"]))
                if field["insert_after"]:
                    self.assertTrue(frappe.get_meta(field["dt"]).has_field(field["insert_after"]))

    def test_workspace_and_controllers_are_registered(self):
        workspace = frappe.get_doc("Workspace", "SAP Integration")
        self.assertEqual(workspace.type, "Workspace")
        for link in workspace.links:
            if link.type == "Link" and link.link_type == "DocType":
                self.assertTrue(frappe.db.exists("DocType", link.link_to), link.link_to)

        for doctype, mixin in (
            ("Sales Invoice", SAPSalesInvoiceMixin),
            ("Delivery Note", SAPDeliveryNoteMixin),
            ("Stock Entry", SAPStockEntryMixin),
        ):
            self.assertTrue(issubclass(get_controller(doctype), mixin), doctype)

    def test_purchase_receipt_and_production_return_are_available(self):
        self.assertTrue(frappe.db.exists("DocType", "Mapeo entrada de compras SAP"))
        self.assertTrue(frappe.db.exists("DocType", "Sincronizacion entrada compras SAP"))
        schedule = frappe.db.get_value(
            "Scheduled Job Type",
            {"method": "sap_integration.api.sap_entrada_compras_erpnext.sincronizar_recibo_compra"},
            "cron_format",
        )
        self.assertEqual(schedule, "0 * * * *")
        self.assertEqual(frappe.db.get_value("Stock Entry Type", PRODUCTION_RETURN_TYPE, "purpose"), "Material Receipt")
