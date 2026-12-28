import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice
from erpnext.stock.doctype.delivery_note.delivery_note import DeliveryNote
from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry

from sap_integration.api import (
    sap_articulos,
    sap_auth,
    sap_consumo_materiales,
    sap_facturas_erpnext,
    sap_notas_entregas_erpnext,
    sap_orden_de_venta,
    sap_stock,
)
from sap_integration.overrides.delivery_note import SAPDeliveryNoteMixin
from sap_integration.overrides.stock_entry import SAPStockEntryMixin
from sap_integration.utils import helpers
from sap_integration.utils import procesar_empresa_individual as company_processor
from sap_integration.utils.sync_safety import (
    calculate_stock_shortfall,
    is_cancelled_source_document,
    is_cancellation_document,
)
from sap_integration.utils.validate_expired_date import SAPSalesInvoiceMixin


class CustomSalesInvoice(SAPSalesInvoiceMixin, SalesInvoice):
    pass


class CustomDeliveryNote(SAPDeliveryNoteMixin, DeliveryNote):
    pass


class CustomStockEntry(SAPStockEntryMixin, StockEntry):
    pass


class TestSyncSafety(unittest.TestCase):
    def test_stock_shortfall_uses_only_missing_quantity(self):
        self.assertEqual(calculate_stock_shortfall(10, 6), 4)

    def test_stock_shortfall_is_zero_when_stock_is_sufficient(self):
        self.assertEqual(calculate_stock_shortfall(5, 8), 0)

    def test_negative_available_stock_is_treated_as_zero(self):
        self.assertEqual(calculate_stock_shortfall(5, -2), 5)

    def test_cancellation_statuses_are_distinct(self):
        self.assertTrue(is_cancellation_document("csCancellation"))
        self.assertFalse(is_cancellation_document("csYes"))
        self.assertTrue(is_cancelled_source_document("csYes"))
        self.assertFalse(is_cancelled_source_document("csNo"))

    def test_stock_read_error_is_not_converted_to_zero(self):
        with (
            patch.object(helpers, "get_batch_qty", side_effect=RuntimeError("database unavailable")),
            self.assertRaisesRegex(RuntimeError, "database unavailable"),
        ):
            sap_stock.get_stock_qty_batch("ITEM-1", "WAREHOUSE-1", "BATCH-1")

    def test_failed_inventory_read_stops_cleanup_and_stock_adjustments(self):
        db = Mock()
        with (
            patch.object(sap_stock, "_new_run_id", return_value="TEST"),
            patch.object(sap_stock, "_log"),
            patch.object(sap_stock.frappe, "db", db),
            patch.object(sap_stock, "_preparar_registro", side_effect=RuntimeError("database unavailable")),
            patch.object(sap_stock, "_limpiar_huerfanos") as cleanup,
            patch.object(sap_stock, "_crear_por_grupos") as create_entries,
            self.assertRaises(RuntimeError),
        ):
            sap_stock.procesar_datos([{"ItemCode": "ITEM-1"}], {}, "Stock Entry", "COMPANY-1", [])

        db.rollback.assert_called_once_with()
        cleanup.assert_not_called()
        create_entries.assert_not_called()

    def test_failed_sap_login_closes_session(self):
        session = Mock()
        session.post.side_effect = sap_auth.requests.exceptions.Timeout("timeout")

        with (
            patch.object(
                sap_auth,
                "get_credentials",
                return_value=(
                    {"CompanyDB": "TEST", "UserName": "user", "Password": "secret"},
                    "https://sap.example",
                    "Login",
                ),
            ),
            patch.object(sap_auth.requests, "Session", return_value=session),
            patch.object(sap_auth.frappe, "conf", {}),
            patch.object(sap_auth.frappe, "throw", side_effect=RuntimeError("login failed")),
            self.assertRaises(RuntimeError),
        ):
            sap_auth.login_sap("TEST COMPANY")

        session.close.assert_called_once_with()

    def test_document_stock_receipts_do_not_commit_parent_transaction(self):
        for module in (sap_facturas_erpnext, sap_notas_entregas_erpnext):
            with self.subTest(module=module.__name__):
                stock_entry = Mock()
                stock_entry.name = "STE-TEST"
                database = Mock()

                with (
                    patch.object(module.frappe, "new_doc", return_value=stock_entry),
                    patch.object(module.frappe, "db", database),
                    patch("builtins.print"),
                ):
                    result = module.crear_stock_entry_entrada(
                        "ITEM-1", 2, "BATCH-1", "WAREHOUSE-1"
                    )

                self.assertEqual(result, "STE-TEST")
                database.commit.assert_not_called()
                stock_entry.insert.assert_called_once_with(ignore_permissions=True)
                stock_entry.submit.assert_called_once_with()

    def test_stock_entry_helper_leaves_commit_to_full_reconciliation(self):
        stock_entry = Mock()
        stock_entry.name = "STE-STOCK-TEST"
        stock_entry.items = [Mock()]
        database = Mock()

        with (
            patch.object(sap_stock.frappe, "new_doc", return_value=stock_entry),
            patch.object(sap_stock.frappe, "get_value", return_value=True),
            patch.object(sap_stock.frappe, "db", database),
            patch("builtins.print"),
        ):
            sap_stock.crear_stock_entry_multiple(
                [
                    {
                        "item_code": "ITEM-1",
                        "qty": 2,
                        "batch_no": "BATCH-1",
                        "warehouse": "WAREHOUSE-1",
                        "valuation_rate": 1,
                    }
                ],
                tipo="In",
                run_id="TEST",
            )

        database.commit.assert_not_called()
        stock_entry.insert.assert_called_once_with(ignore_permissions=True)
        stock_entry.submit.assert_called_once_with()

    def test_due_date_override_keeps_standard_validation_for_manual_invoice(self):
        invoice = object.__new__(CustomSalesInvoice)
        invoice.flags = {}
        invoice.name = "SINV-TEST"
        invoice.posting_date = "2026-10-30"
        invoice.due_date = "2026-10-29"

        with patch(
            "erpnext.controllers.accounts_controller.AccountsController.validate_due_date",
            return_value="standard-validation",
        ) as standard_validation:
            result = invoice.validate_due_date()

        self.assertEqual(result, "standard-validation")
        standard_validation.assert_called_once_with()

    def test_due_date_override_is_scoped_to_flagged_sap_invoice(self):
        invoice = object.__new__(CustomSalesInvoice)
        invoice.flags = {"sap_sales_invoice": True}
        invoice.name = "SINV-SAP-TEST"
        invoice.posting_date = "2026-10-30"
        invoice.due_date = "2026-10-29"

        with (
            patch(
                "erpnext.controllers.accounts_controller.AccountsController.validate_due_date"
            ) as standard_validation,
            patch("sap_integration.utils.validate_expired_date.frappe.logger", return_value=Mock()),
        ):
            result = invoice.validate_due_date()

        self.assertIsNone(result)
        standard_validation.assert_not_called()

    def test_order_for_unauthorized_user_does_not_require_sap_configuration(self):
        frappe = sap_orden_de_venta.frappe
        order = frappe._dict(doctype="Sales Order", flags={})
        with (
            patch.object(frappe, "session", SimpleNamespace(user="test@example.com")),
            patch.object(sap_orden_de_venta, "verificar_autorizacion", return_value=False),
            patch.object(sap_orden_de_venta, "url_endpoint_post") as get_url,
            patch.object(sap_orden_de_venta, "login_sap") as login,
        ):
            sap_orden_de_venta.enviar_ov(order, "on_submit")

        get_url.assert_not_called()
        login.assert_not_called()

    def test_manufacture_without_sap_reference_leaves_erpnext_consumption_alone(self):
        frappe = sap_consumo_materiales.frappe
        entry = SimpleNamespace(purpose="Manufacture", work_order="WO-NATIVE")
        work_order = frappe._dict(qty=1)
        with (
            patch.object(frappe, "get_doc", return_value=work_order),
            patch.object(sap_consumo_materiales, "get_transferred_batches") as get_transfers,
        ):
            sap_consumo_materiales.create_proportional_consumption_entry(entry, "on_submit")

        get_transfers.assert_not_called()

    def test_price_list_retry_uses_the_company_sap_identifier(self):
        frappe = sap_articulos.frappe
        filters = {"custom_pricelistno": 4, "custom_company": "COMPANY-TEST"}
        sap_prices = {"InventoryUoMEntry": 1, "ItemPrices": [{"PriceList": 4, "Price": 24}]}
        with (
            patch.object(frappe, "db", Mock()),
            patch.object(frappe, "get_value", side_effect=["Unit", None, "COMPANY-TEST - Retail"]) as get_value,
            patch.object(sap_articulos, "sincronizar_lista_precio") as refresh,
            patch.object(sap_articulos, "insertar_o_actualizar_item_price") as save_price,
        ):
            sap_articulos.sincronizar_articulo_precio("ITEM-1", sap_prices, "COMPANY-TEST")

        self.assertEqual(get_value.call_args_list[1:], [
            call("Price List", filters, "name"),
            call("Price List", filters, "name"),
        ])
        refresh.assert_called_once_with()
        save_price.assert_called_once_with({
            "item_code": "ITEM-1", "price_list": "COMPANY-TEST - Retail", "price_list_rate": 24,
            "uom": "Unit", "currency": "GTQ",
        })

    def test_submit_order_leaves_sap_reference_and_log_in_same_transaction(self):
        order = sap_orden_de_venta.frappe._dict(
            name="SO-TEST", company="TEST COMPANY", doctype="Sales Order",
            customer="CUSTOMER-TEST", custom_docnum=None, flags={},
        )
        session = Mock(spec=sap_orden_de_venta.requests.Session)
        session.post.return_value.status_code = 201
        session.post.return_value.json.return_value = {"DocNum": 1, "DocEntry": 2}
        db = Mock()
        log = Mock()
        log.name = order.name
        with (
            patch.object(sap_orden_de_venta.frappe, "session", SimpleNamespace(user="Administrator")),
            patch.object(sap_orden_de_venta.frappe, "db", db),
            patch.object(sap_orden_de_venta.frappe, "new_doc", return_value=log),
            patch.object(sap_orden_de_venta.frappe, "msgprint"),
            patch.object(sap_orden_de_venta, "url_endpoint_post", return_value="https://sap.example/Orders"),
            patch.object(sap_orden_de_venta, "verificar_autorizacion", return_value=True),
            patch.object(sap_orden_de_venta, "login_sap", return_value=session),
            patch.object(sap_orden_de_venta, "mapping_blueprint1", return_value={"sap_fields": {}}),
            patch.object(sap_orden_de_venta, "obtener_filtros_validacion_sap", return_value=(False, [])),
            patch("builtins.print"),
        ):
            db.exists.return_value = False
            sap_orden_de_venta.enviar_ov(order, "on_submit")

        db.set_value.assert_called_once_with(
            "Sales Order", order.name, {"custom_docnum": 1, "custom_docentry": 2},
        )
        self.assertEqual(log.docnum, order.name)
        log.insert.assert_called_once_with(ignore_permissions=True)
        db.commit.assert_not_called()
        session.close.assert_called_once_with()

    def test_sap_delivery_note_keeps_disabled_batch_validation(self):
        note = object.__new__(CustomDeliveryNote)
        with patch(
            "erpnext.controllers.stock_controller.StockController.validate_batch_is_usable"
        ) as validation:
            note.flags = {"sap_delivery_note_sync": True}
            note.validate_batch_is_usable(1, "BATCH-TEST", "2026-10-29", 1)
            validation.assert_called_once_with(1, "BATCH-TEST", None, 1)

            validation.reset_mock()
            note.flags = {}
            note.validate_batch_is_usable(1, "BATCH-TEST", "2026-10-29", 1)
            validation.assert_called_once_with(1, "BATCH-TEST", "2026-10-29", 1)

    def test_manufacturing_transfer_limit_applies_to_entries_without_sap_reference(self):
        entry = object.__new__(CustomStockEntry)
        with patch.object(StockEntry, "_validate_no_excess_transfer") as validation:
            entry.custom_docentry = 17
            entry._validate_no_excess_transfer()
            validation.assert_not_called()

            entry.custom_docentry = None
            entry._validate_no_excess_transfer()
            validation.assert_called_once_with()

    def test_incomplete_processing_does_not_advance_delta(self):
        session = Mock()
        response = Mock()
        response.json.return_value = {"value": [{"DocNum": 1}]}
        session.get.return_value = response
        database = Mock()
        database.get_value.return_value = SimpleNamespace(
            date_time="2026-10-29 00:00:00",
            name="DELTA-ROW-1",
        )
        company = SimpleNamespace(company="TEST COMPANY", endpoint="Orders")

        with (
            patch.object(company_processor.frappe, "db", database),
            patch.object(company_processor.frappe, "conf", {"sap_block_delta_on_error": True}),
            patch.object(company_processor.frappe, "log_error"),
            patch("builtins.print"),
            patch.object(
                company_processor,
                "now_datetime",
                return_value=datetime(2026, 10, 30, 12, 0, 0),
            ),
            patch.object(company_processor, "login_sap", return_value=session),
            patch.object(
                company_processor,
                "mapping_blueprint1",
                return_value={"sap_fields": {"head": {}}, "url": "Orders"},
            ),
            patch.object(company_processor, "construir_url_sap", return_value="https://sap/Orders"),
            patch.object(company_processor, "construir_filtro_tiempo", return_value=None),
            patch.object(company_processor, "log_sincronizacion"),
        ):
            result = company_processor.procesar_empresa_individual(
                config=object(),
                empresa=company,
                docname=None,
                procesar_datos=lambda *_args: {
                    "processed": 0,
                    "failed": 1,
                    "complete": False,
                },
                doctype_logs="Sync Log",
                doctype_target="Sales Order",
                doctype_mapeo="Mapping",
                key_sap="DocNum",
                key_erpnext="custom_docnum",
                usa_paginacion=False,
            )

        self.assertEqual(result["status"], "error")
        database.set_value.assert_not_called()
        session.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
