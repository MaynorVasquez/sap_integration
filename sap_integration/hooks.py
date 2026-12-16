app_name = "sap_integration"
app_title = "Sap Integration"
app_publisher = "maynor"
app_description = "conexion a sap"
app_email = "informatica@yaesta.com.gt"
app_license = "mit"


override_doctype_class = {
    "Sales Invoice" : "sap_integration.utils.validate_expired_date.CustomSalesInvoice"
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
        #job que se actualiza a las 00:00 todos los días para sincronizar el BOM de SAP a ERPNext
        "0 0 * * *": [
            "sap_integration.api.sap_bom.sincronizar_bom_sap"
        ],
    }
}

override_doctype_class = {
    "Delivery Note": "sap_integration.overrides.delivery_note.CustomDeliveryNote"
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
    "Property Setter",
    {
        "dt": "Custom Field",
        "filters": [
            ["name", "in", [
                "Customer-custom_cardcode",
                "Customer-custom_company",
                "Supplier-custom_cardcode",
                "Supplier-custom_company",
                "Address-custom_cardcode",
                "Address-custom_rownum",
                "Address-custom_company",
                "Sales Order-custom_docnum",
                "Sales Order-custom_docentry",
                "Sales Order-custom_comentarios",
                "Sales Order Item-custom_linenum",
                "Sales Order-custom_docduedate",
                "Sales Order-custom_hora_sap",
                "Item-custom_ean",
                "Item-custom_itemcode",
                "Item-custom_registro_sanitario",
                "Item-custom_fecha_vencimiento_registro",
                "Warehouse-custom_warehousecode",
                "Item Group-custom_number",
                "Item Group-custom_company",
                "UOM Category-custom_absentry",
                "UOM Category-custom_company",
                "UOM-custom_absentry",
                "UOM-custom_company",
                "Customer Group-custom_code",
                "Price List-custom_pricelistno",
                "Sales Person-custom_salesemployeecode",
                "Sales Person-custom_company",
                "POS Profile-custom_establecimiento_fel",
                "POS Profile-custom_serie_sap",
                "Sales Invoice-custom_docnum",
                "Sales Invoice-custom_docentry",
                "Sales Invoice-custom_comments",
                "Sales Invoice-custom_hora_sap",
                "Sales Invoice Item-custom_linenum",
                "Batch-custom_batchnum",
                "Price List-custom_company",
                "Sales Taxes and Charges Template-custom_taxcode",
                "Delivery Note Item-custom_linenum",
                "Delivery Note-custom_docnum",
                "Delivery Note-custom_docentry",
                "Delivery Note-custom_comments",
                "Delivery Note-custom_hora_sap",
                "Delivery Note Item-custom_linenum",
                "Work Order-custom_docnum",
                "Work Order-custom_docentry",
                "Work Order-custom_docnum",
                "Work Order Item-custom_linenumber",
                "Work Order-custom_sap_wo_hash",
                "Stock Entry-custom_docobjectcode",
                "Stock Entry-custom_docentry",
                "Stock Entry-custom_docnum",
                "Stock Entry Detail-custom_linenum",
                "Stock Entry Detail-custom_baseline",
                "Stock Entry Detail-custom_baseentry",
                "Stock Entry Detail-custom_basetype",
                "Stock Entry Detail-custom_warehousecode",
            ]]
        ]
    },
    {
        "dt": "Mapeo Almacenes SAP"
    },
    {
        "dt": "Mapeo Articulo SAP"
    },
    {
        "dt": "Mapeo Articulos Grupo SAP"
    },
    {
        "dt": "Mapeo Categoria UOM"
    },
    {
        "dt": "Mapeo Cliente"
    },
    {
        "dt": "Mapeo Cliente Direcciones"
    },
    {
        "dt": "Mapeo Clientes Grupo SAP"
    },
    {
        "dt": "Mapeo Factura SAP"
    },
    {
        "dt": "Mapeo Inventario SAP"
    },
    {
        "dt": "Mapeo Lista De Precios SAP"
    },
    {
        "dt": "Mapeo UOM"
    },
    {
        "dt": "Mapeo UOM factores conversion SAP"
    },
    {
        "dt": "Mapeo Vendedores SAP"
    },
    {
        "dt": "Mapeo Orden De Venta SAP"
    },
    {
        "dt": "Mapeo Precios Especiales SN SAP"
    },
    {
        "dt": "Mapeo Numero de Catalogo Interno"
    },
    {
        "dt": "Clientes validad SAP"
    },
    {
        "dt": "Mapeo Nota de Entrega SAP"
    },
    {
        "dt": "Workspace",
        "filters": [
            ["name", "in", ["SAP Integration"]]
        ]
    }
]
