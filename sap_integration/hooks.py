app_name = "sap_integration"
app_title = "Sap Integration"
app_publisher = "maynor"
app_description = "conexion a sap"
app_email = "informatica@yaesta.com.gt"
app_license = "mit"


required_apps = ["erpnext"]

after_sync = "sap_integration.install.ensure_production_return_type"
after_migrate = "sap_integration.install.ensure_production_return_type"

app_home = "/desk/sap-integration/sap-integration"
add_to_apps_screen = [
    {
        "name": app_name,
        "title": app_title,
        "route": app_home,
        "logo": "",
        "has_permission": "sap_integration.permissions.has_app_permission",
    },
]

extend_doctype_class = {
    "Sales Invoice": "sap_integration.utils.validate_expired_date.SAPSalesInvoiceMixin",
    "Delivery Note": "sap_integration.overrides.delivery_note.SAPDeliveryNoteMixin",
    "Stock Entry": "sap_integration.overrides.stock_entry.SAPStockEntryMixin",
}

scheduler_events = {
    "cron": {
        "0 2 * * *": [
            "sap_integration.job.job_master.job_secuenciales"
        ],
        # Job que corre de lunes a sábado de 07:00 a 19:00, cada hora exacta
        "0 7-19 * * 1-6": [
            "sap_integration.job.sap_procesar_facturas_pendientes.procesar_facturas_pendientes"
        ],
        #job que se ejecuta todos los días para sincronizar los clientes y proveedores todo los días
        "*/30 * * * *": [
            "sap_integration.api.sap_clientes.sincronizar_clientes_desde_sap"
        ],
        #job que sincroniza todos los articulos todos los días
        "*/31 * * * *": [
            "sap_integration.api.sap_articulos.sincronizar_lista_articulos"
        ],
        #Job que se actualiza a cada 5 minutos, para buscar las nuevas ordenes de venta en sap
        "*/5 * * * *": [
            "sap_integration.api.sap_orden_venta_erpnext.sincronizar_orden_venta_erpnext",
            "sap_integration.api.sap_orden_produccion.sincronizar_orden_produccion",

        ],
        #Job que se actualiza a cada 6 minutos, para buscar las nuevas notas de entrega en sap
        "*/6 * * * *": [
            "sap_integration.api.sap_notas_entregas_erpnext.sincronizar_notas_entregas_erpnext"
        ],
        #Job que se actualiza a cada 7 minutos, para buscar las nuevas facturas en sap
        "*/7 * * * *": [
            "sap_integration.api.sap_facturas_erpnext.sincronizar_facturas_erpnext"
        ],
        #Job que se actualiza a cada 10 minutos para buscar los lotes transferidos de LISA WMS a Productión, con esto consume los materiales.
        "*/10 * * * *": [
            "sap_integration.api.sap_transferencia_lotes_produccion_wms.sincronizar_transferencia_lotes_produccion_wms",
            "sap_integration.api.sap_transferencia_stock_erpnext.sincronizar_transferencia_stock"
        ],
        #Job que se actualiza a cada 11 minutos para buscar los recibos de producción en SAP y crear el Stock Entry en ERPNext Adicional crea ajustes de inventario creados en SAP y los sincroniza en ERPNext
        "*/15 * * * *": [
            "sap_integration.api.sap_recibo_produccion.sincronizar_recibo_produccion"
        ],
        #job que se actualiza a cada 12 minutos para buscar las emisiones de producción en SAP y crear el Stock Entry en ERPNext Adicional crea ajustes de inventario creados en SAP y los sincroniza en ERPNext
        "*/20 * * * *": [
            "sap_integration.api.sap_emision_produccion_erpnext.sincronizar_emision_produccion"
        ],
        "0 * * * *": [
            "sap_integration.api.sap_entrada_compras_erpnext.sincronizar_recibo_compra"
        ],
        #job que se actualiza a las 00:00 todos los días para sincronizar el BOM de SAP a ERPNext
        "0 0 * * *": [
            "sap_integration.api.sap_bom.sincronizar_bom_sap"
        ],
    }
}


# scheduler_events = {
#     "all": [
#         "sap_integration.api.scheduler.run_sap_schedulers"
#     ]
# }

doc_events = {
    "Sales Order": {
        "on_submit": "sap_integration.api.sap_orden_de_venta.enviar_ov"
    },
    "Stock Entry": {
        "on_submit": "sap_integration.api.sap_consumo_materiales.create_proportional_consumption_entry"
    }
}

fixtures = [
    {
        "dt": "Custom Field",
        "filters": [
            ["name", "in", [
                "Address-custom_cardcode",
                "Address-custom_company",
                "Address-custom_rownum",
                "BOM-custom_sap_bom_hash",
                "Batch-custom_batchnum",
                "Customer Group-custom_code",
                "Customer-custom_cardcode",
                "Customer-custom_company",
                "Delivery Note Item-custom_linenum",
                "Delivery Note-custom_comments",
                "Delivery Note-custom_docentry",
                "Delivery Note-custom_docnum",
                "Delivery Note-custom_doctime",
                "Item Group-custom_company",
                "Item Group-custom_number",
                "Item-custom_ean",
                "Item-custom_fecha_vencimiento_registro",
                "Item-custom_itemcode",
                "Item-custom_registro_sanitario",
                "POS Profile-custom_establecimiento_fel",
                "POS Profile-custom_serie_sap",
                "Price List-custom_company",
                "Price List-custom_pricelistno",
                "Purchase Receipt Item-custom_linenum",
                "Purchase Receipt-custom_docentry",
                "Purchase Receipt-custom_docnum",
                "Purchase Receipt-custom_docobjectcode",
                "Purchase Taxes and Charges Template-custom_taxcode",
                "Sales Invoice Item-custom_linenum",
                "Sales Invoice-custom_comments",
                "Sales Invoice-custom_docentry",
                "Sales Invoice-custom_docnum",
                "Sales Invoice-custom_doctime",
                "Sales Order Item-custom_linenum",
                "Sales Order-custom_comentarios",
                "Sales Order-custom_docduedate",
                "Sales Order-custom_docentry",
                "Sales Order-custom_docnum",
                "Sales Order-custom_doctime",
                "Sales Person-custom_company",
                "Sales Person-custom_salesemployeecode",
                "Sales Taxes and Charges Template-custom_taxcode",
                "Stock Entry Detail-custom_baseentry",
                "Stock Entry Detail-custom_baseline",
                "Stock Entry Detail-custom_basetype",
                "Stock Entry Detail-custom_linenum",
                "Stock Entry Detail-custom_warehousecode",
                "Stock Entry-custom_docentry",
                "Stock Entry-custom_docnum",
                "Stock Entry-custom_docobjectcode",
                "Supplier-custom_cardcode",
                "Supplier-custom_company",
                "UOM Category-custom_absentry",
                "UOM Category-custom_company",
                "UOM-custom_absentry",
                "UOM-custom_company",
                "Warehouse-custom_warehousecode",
                "Work Order Item-custom_linenumber",
                "Work Order-custom_docentry",
                "Work Order-custom_docnum",
                "Work Order-custom_sap_wo_hash",
            ]]
        ]
    },
]
