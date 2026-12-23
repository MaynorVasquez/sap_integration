import frappe
import json
import traceback
from frappe.utils import get_datetime, getdate, today, nowdate, add_days, flt
from sap_integration.utils.procesar_empresa_individual import procesar_empresa_individual
from sap_integration.api.sap_auth import get_credentials, login_sap


# ---------------------------------------------------------------------------
# Entry point (whitelisted)
# ---------------------------------------------------------------------------
@frappe.whitelist()
def sincronizar_recibo_compra(docname=None):
    doctype_logs   = "Sincronizacion entrada compras SAP"
    doctype_target = "Purchase Receipt"
    doctype_mapeo  = "Mapeo entrada de compras SAP"
    key_sap        = "DocEntry"
    key_erpnext    = "custom_docentry"
    campos_delta = {
        "create_date": "CreationDate",
        "create_time": "DocTime",
        "update_date": "UpdateDate",
        "update_time": "UpdateTime",
    }

    config = frappe.get_doc(doctype_mapeo, docname)
    resultados = []

    for empresa in config.company_detalle:
        resultado = procesar_empresa_individual(
                                    config,
                                    empresa,
                                    docname,
                                    procesar_datos,
                                    doctype_logs,
                                    doctype_target,
                                    doctype_mapeo,
                                    key_sap, key_erpnext,
                                    campos_delta=campos_delta,
                                    )
        resultados.append({
            "company":   empresa.company,
            "endpoint":  empresa.endpoint,
            "resultado": resultado,
        })

    return resultados


# ---------------------------------------------------------------------------
# Helpers de resolución (ya existentes en tu demo)
# ---------------------------------------------------------------------------
def _resolver_item_erpnext(item_code_sap, company):
    if not item_code_sap:
        return None
    rows = frappe.db.sql(
        """
        SELECT T0.name
        FROM `tabItem` T0
        INNER JOIN `tabItem Default` T1 ON T0.name = T1.parent
        WHERE T0.custom_itemcode = %s AND T1.company = %s
        LIMIT 1
        """,
        (item_code_sap, company),
        as_list=True,
    )
    return rows[0][0] if rows else None


def _resolver_supplier_erpnext(card_code, company):
    
    if not card_code:
        return None

    supplier = frappe.db.get_value(
        "Supplier",
        filters={
            "custom_cardcode": card_code,
            "custom_company":  company,
        },
        fieldname="name",
    )

    if not supplier:
        _safe_log(
            f"No se encontró Supplier para CardCode='{card_code}' "
            f"en company='{company}'.",
            f"Supplier no resuelto: {card_code}",
        )

    return supplier

def _resolver_item_uom(uom_code, company):
    if not uom_code:
        return None
    return frappe.get_value(
        "UOM",
        filters={"custom_absentry": uom_code, "custom_company": company},
        fieldname="name",
    )


def _resolver_item_factor_conversion(uom_erpnext, stock_uom):
    if not uom_erpnext or not stock_uom:
        return 1
    if uom_erpnext == stock_uom:
        return 1
    factor = frappe.get_value(
        "UOM Conversion Factor",
        filters={"from_uom": uom_erpnext, "to_uom": stock_uom},
        fieldname="value",
    )
    return flt(factor) if factor else 1


def _resolver_almacen_erpnext(warehouse_sap, company):
    if not warehouse_sap:
        return None
    return frappe.db.get_value(
        "Warehouse",
        filters={"custom_warehousecode": warehouse_sap, "company": company},
        fieldname="name",
    )


# ---------------------------------------------------------------------------
# Logging y parseo
# ---------------------------------------------------------------------------
def _safe_log(message, title, sap_id=None):
    safe_title = (title or f"Sync SE {sap_id or ''}").strip()[:140]
    try:
        frappe.log_error(message=message, title=safe_title)
    except Exception as log_exc:
        print(f"[_safe_log FALLÓ] title='{safe_title}': {log_exc}")
        print(f"[_safe_log mensaje] {message}")


def _parse_sap_datetime(valor):
    if not valor:
        return None
    dt = get_datetime(valor)
    if dt is not None and dt.tzinfo is not None:
        dt = dt.replace(tzinfo=None)
    return dt


def _coerce_sap_value(valor, erp_field):
    if valor is None:
        return None
    if isinstance(valor, str):
        if valor == "tYES":
            return 1
        if valor == "tNO":
            return 0
        if "date" in erp_field.lower() and ("T" in valor or valor.endswith("Z")):
            try:
                return _parse_sap_datetime(valor)
            except Exception:
                return valor
    return valor


def _mapear_cabecera(lista_mapeo, campos_head):
    dato_lista = {}
    for erp_field, sap_field in campos_head.items():
        valor = lista_mapeo.get(sap_field)
        if erp_field in ("posting_date", "bill_date", "due_date") and valor:
            valor = _parse_sap_datetime(valor)
        elif erp_field == "currency" and valor == "QTZ":
            valor = "GTQ"
        dato_lista[erp_field] = valor
    return dato_lista


# ---------------------------------------------------------------------------
# Fetch completo SAP (para traer BatchNumbers reales que el listado omite)
# ---------------------------------------------------------------------------
def _obtener_documento_completo_sap(docentry, company):
    """
    SAP B1 Service Layer omite sub-colecciones (BatchNumbers, etc.) en el
    listado con $select. Solo el endpoint individual las trae.
    Para compras usamos PurchaseDeliveryNotes.
    """
    session = login_sap(company)
    try:
        _credentials, sap_url, _login_endpoint = get_credentials(company)
        url = f"{sap_url.rstrip('/')}/PurchaseDeliveryNotes({docentry})"
        response = session.get(url, timeout=(10, 60))
        response.raise_for_status()
        return response.json()
    finally:
        session.close()


def _requiere_batch(lineas_sap, company):
    for linea in lineas_sap:
        item_erp = _resolver_item_erpnext(linea.get("ItemCode"), company)
        if item_erp and frappe.db.get_value("Item", item_erp, "has_batch_no"):
            return True
    return False


# ---------------------------------------------------------------------------
# Serial & Batch Bundles (reutilizable para Purchase Receipt)
# ---------------------------------------------------------------------------
def _asignar_bundles_purchase_receipt(doc, items_purchase, company, sap_id):
    """Crea Serial and Batch Bundles para Purchase Receipt. Empareja por índice."""
    if len(doc.items) != len(items_purchase):
        _safe_log(
            f"Descuadre de filas doc.items={len(doc.items)} vs "
            f"items_purchase={len(items_purchase)}",
            f"Recibo {sap_id}: descuadre filas bundles",
            sap_id=sap_id,
        )

    for idx, item_row in enumerate(doc.items):
        row_data = items_purchase[idx] if idx < len(items_purchase) else {}
        if not row_data.get("_has_batch"):
            continue

        batch_data = row_data.get("_batch_data") or []
        warehouse  = item_row.warehouse
        item_has_batch = frappe.db.get_value("Item", item_row.item_code, "has_batch_no")

        if item_has_batch and not batch_data:
            raise ValueError(
                f"Ítem {item_row.item_code} requiere lote pero no llegó "
                f"BatchNumbers de SAP (recibo {sap_id}, fila {item_row.idx})."
            )
        if not batch_data:
            continue

        qty_esperada = flt(item_row.qty)

        bundle_name = crear_paquete_de_lotes(
            item_code=item_row.item_code,
            warehouse=warehouse,
            lotes_sap=batch_data,
            voucher_type="Purchase Receipt",
            voucher_no=doc.name,
            voucher_detail_no=item_row.name,
            company=company,
            type_of_transaction="Inward",   # en compras siempre es entrada
            qty_esperada=qty_esperada,
        )
        if bundle_name:
            item_row.serial_and_batch_bundle = bundle_name
            item_row.db_update()


def crear_paquete_de_lotes(item_code, warehouse, lotes_sap,
                           voucher_type, voucher_no, voucher_detail_no,
                           company, type_of_transaction, qty_esperada=None):
    if type_of_transaction not in ("Inward", "Outward"):
        frappe.throw(f"type_of_transaction inválido: {type_of_transaction}")

    bundle = frappe.get_doc({
        "doctype":             "Serial and Batch Bundle",
        "voucher_type":        voucher_type,
        "voucher_no":          voucher_no,
        "voucher_detail_no":   voucher_detail_no,
        "item_code":           item_code,
        "warehouse":           warehouse,
        "type_of_transaction": type_of_transaction,
        "company":             company,
        "has_batch_no":        1,
    })

    lotes_validos = []
    for lote in lotes_sap:
        sap_batch_number = lote.get("BatchNumber")
        if not sap_batch_number:
            _safe_log(
                message=json.dumps(lote, indent=2, default=str),
                title=f"Bundle {item_code}: lote sin BatchNumber",
            )
            continue
        lotes_validos.append(lote)

    if not lotes_validos:
        return None

    cantidades = [flt(l.get("Quantity") or l.get("qty") or 0) for l in lotes_validos]
    suma_sap   = sum(cantidades)
    objetivo   = flt(qty_esperada) if qty_esperada is not None else suma_sap

    # Ajustar cantidades para que sumen exactamente la qty del item
    if objetivo and suma_sap > 0:
        if len(lotes_validos) == 1:
            cantidades_ajustadas = [objetivo]
        else:
            factor = objetivo / suma_sap
            cantidades_ajustadas = [c * factor for c in cantidades]
            diff = objetivo - sum(cantidades_ajustadas)
            cantidades_ajustadas[-1] += diff
    elif objetivo and suma_sap == 0:
        if len(lotes_validos) == 1:
            cantidades_ajustadas = [objetivo]
        else:
            cantidades_ajustadas = [objetivo / len(lotes_validos)] * len(lotes_validos)
    else:
        cantidades_ajustadas = cantidades

    for lote, qty_lote in zip(lotes_validos, cantidades_ajustadas):
        sap_batch_number = lote.get("BatchNumber")
        batch_name = obtener_o_crear_batch(
            item_code, lote.get("ExpiryDate"), sap_batch_number,
        )
        if not batch_name:
            frappe.throw(
                f"No se encontró el lote '{sap_batch_number}' "
                f"para el artículo '{item_code}'."
            )
        bundle.append("entries", {
            "batch_no":  batch_name,
            "qty":       qty_lote,
            "warehouse": warehouse,
        })

    bundle.insert(ignore_permissions=True)
    return bundle.name


def obtener_o_crear_batch(item_code, expiry_date=None, custom_batchnum=None):
    if not custom_batchnum:
        return None

    batch_name = frappe.db.get_value(
        "Batch",
        {"custom_batchnum": custom_batchnum, "item": item_code},
        "name",
    )
    if batch_name:
        return batch_name

    batch_no = f"{item_code}-{custom_batchnum}"

    if expiry_date:
        expiry_date = str(expiry_date).strip()
        if "T" in expiry_date:
            expiry_date = expiry_date.split("T")[0]
        if getdate(expiry_date) < getdate(today()):
            expiry_date = add_days(getdate(nowdate()), 5)

    batch_doc = frappe.get_doc({
        "doctype":         "Batch",
        "batch_id":        batch_no,
        "item":            item_code,
        "expiry_date":     expiry_date,
        "custom_batchnum": custom_batchnum,
    })
    batch_doc.insert(ignore_permissions=True)
    return batch_doc.name


# ---------------------------------------------------------------------------
# Creación del Purchase Receipt
# ---------------------------------------------------------------------------
def _procesar_entrada_compra(lista_mapeo, lineas_sap, campos_head, campos_lineas,
                             doctype, company, sap_id):
    # 1) Resolver Supplier (obligatorio)
    card_code = lista_mapeo.get("CardCode")
    supplier_name = lista_mapeo.get("CardName")
    supplier  = _resolver_supplier_erpnext(card_code, company)
    if not supplier:
        _safe_log(
            f"No se pudo resolver Supplier para CardCode='{card_code}' (recibo {sap_id}).",
            f"Recibo {sap_id}: supplier no resuelto",
            sap_id=sap_id,
        )
        return "error"

    # 2) Detectar plantilla de impuestos (ANTES de armar items)
    plantilla_erpnext = None
    taxes_erpnext     = []
    tax_included      = False   # ¿el precio incluye IVA?

    if lineas_sap:
        codigo_impuesto_sap = lineas_sap[0].get("TaxCode")
        if codigo_impuesto_sap:
            plantilla_erpnext = frappe.db.get_value(
                "Purchase Taxes and Charges Template",
                filters={
                    "custom_taxcode": codigo_impuesto_sap,
                    "company":        company,
                },
                fieldname="name",
            )

    if plantilla_erpnext:
        doc_plantilla = frappe.get_doc(
            "Purchase Taxes and Charges Template", plantilla_erpnext
        )
        taxes_list = doc_plantilla.get("taxes") or []

        # Detectar si la plantilla usa precio con IVA incluido
        if taxes_list:
            tax_included = bool(taxes_list[0].included_in_print_rate)

        for tax in taxes_list:
            tax_row = {
                "charge_type":            tax.charge_type,
                "account_head":           tax.account_head,
                "description":            tax.description,
                "rate":                   tax.rate,
                "cost_center":            tax.cost_center,
                "included_in_print_rate": tax.included_in_print_rate,
            }
            # Campos opcionales del child Purchase Taxes and Charges
            for opt in ("category", "add_deduct_tax"):
                if tax.meta.has_field(opt):
                    v = tax.get(opt)
                    if v is not None:
                        tax_row[opt] = v
            taxes_erpnext.append(tax_row)

    # 3) Construir líneas
    items_purchase = []
    for linea in lineas_sap:
        item_sap    = linea.get("ItemCode")
        uom_sap     = linea.get("UoMEntry")
        item_erp    = _resolver_item_erpnext(item_sap, company)
        almacen_erp = _resolver_almacen_erpnext(linea.get("WarehouseCode"), company)
        uom_erpnext = _resolver_item_uom(uom_sap, company)
        stock_uom   = frappe.db.get_value("Item", item_erp, "stock_uom") or uom_erpnext
        factor_conversion = _resolver_item_factor_conversion(uom_erpnext, stock_uom)

        qty_linea = flt(linea.get("Quantity"))

        # Rate según cómo esté configurada la plantilla
        unit_price      = flt(linea.get("UnitPrice") or linea.get("Price") or 0)
        price_after_vat = flt(linea.get("PriceAfterVAT") or unit_price)
        rate            = price_after_vat

        if not item_erp or not almacen_erp:
            _safe_log(
                f"Línea {item_sap}: item o almacén sin resolver "
                f"(item={item_erp}, almacén={almacen_erp})",
                f"Recibo {sap_id}: línea inválida",
                sap_id=sap_id,
            )
            continue

        # Mapeo personalizado de campos de línea
        item_row = {}
        for erp_field, sap_field in campos_lineas.items():
            valor = linea.get(sap_field)
            if valor is not None:
                item_row[erp_field] = _coerce_sap_value(valor, erp_field)

        has_batch = frappe.db.get_value("Item", item_erp, "has_batch_no")

        # Campos mínimos obligatorios del Purchase Receipt Item
        item_row.update({
            "item_code":         item_erp,
            "qty":               qty_linea,
            "rate":              rate,
            "uom":               uom_erpnext or stock_uom,
            "stock_uom":         stock_uom,
            "conversion_factor": factor_conversion,
            "warehouse":         almacen_erp,
        })

        if tax_included:
            item_row["included_in_print_rate"] = 1

        if has_batch:
            item_row["_has_batch"]  = True
            item_row["_batch_data"] = linea.get("BatchNumbers") or []

        items_purchase.append(item_row)

    if not items_purchase:
        _safe_log("No se generó ninguna fila válida para el Purchase Receipt.",
                  f"Recibo {sap_id}: sin ítems válidos", sap_id=sap_id)
        return "error"

    # 4) Cabecera
    dato_lista = _mapear_cabecera(lista_mapeo, campos_head)
    dato_lista.update({
        "doctype":  "Purchase Receipt",
        "company":  company,
        "supplier": supplier,
        "title": supplier_name,
        "items":    items_purchase,
    })

    # 5) Moneda + conversion_rate
    company_currency = frappe.get_value("Company", company, "default_currency")
    doc_currency     = dato_lista.get("currency") or company_currency
    dato_lista["currency"] = doc_currency

    if not dato_lista.get("conversion_rate"):
        if doc_currency == company_currency:
            dato_lista["conversion_rate"] = 1.0
        else:
            exchange_rate = frappe.db.get_value(
                "Currency Exchange",
                filters={
                    "from_currency": doc_currency,
                    "to_currency":   company_currency,
                },
                fieldname="exchange_rate",
                order_by="date desc",
            )
            dato_lista["conversion_rate"] = flt(exchange_rate) or 1.0

    conv_rate = flt(dato_lista["conversion_rate"])

    # 6) Totales base (obligatorios y calculados por ERPNext — pero con
    #    ignore_validate=True no se calculan solos, los seteamos a mano)
    net_total = 0.0
    for item in items_purchase:
        rate_item = flt(item.get("rate", 0))
        qty_item  = flt(item.get("qty", 0))
        desc      = flt(item.get("discount_amount", 0))

        if not item.get("base_rate"):
            item["base_rate"] = rate_item * conv_rate

        net_total += rate_item * qty_item - desc

    dato_lista["net_total"]      = net_total
    dato_lista["base_net_total"] = net_total * conv_rate

    # 7) Plantilla de impuestos
    if plantilla_erpnext:
        dato_lista["taxes_and_charges"] = plantilla_erpnext
        if taxes_erpnext:
            dato_lista["taxes"] = taxes_erpnext

    # 8) Idempotencia
    existente = frappe.db.get_value(
        doctype,
        filters={"custom_docentry": sap_id, "company": company, "docstatus": 1},
        fieldname="name",
    )
    if existente:
        print(f"Purchase Receipt {sap_id} ya existe ({existente}). Se omite.")
        return "omitido"

    # 9) Insert → bundles → submit
    doc = frappe.get_doc(dato_lista)
    doc.flags.ignore_permissions = True
    doc.flags.ignore_validate    = True
    doc.insert()

    _asignar_bundles_purchase_receipt(doc, items_purchase, company, sap_id)

    # doc.reload()
    doc = frappe.get_doc(doctype, doc.name)
    doc.flags.ignore_permissions = True
    doc.save()
    doc.submit()
    frappe.db.commit()
    print(f"Purchase Receipt {sap_id} creado y enviado a SAP.")
    return "procesado"

# ---------------------------------------------------------------------------
# Proceso principal (callback que invoca procesar_empresa_individual)
# ---------------------------------------------------------------------------
def procesar_datos(registros_sap, mapeo_lista, doctype, company, debug_messages):
    sap_key_field = mapeo_lista["key_field"]
    erp_key_field = mapeo_lista["erp_key_field"]
    campos_head   = mapeo_lista.get("sap_fields", {}).get("head", {})
    campos_lineas = mapeo_lista.get("sap_fields", {}).get("DocumentLines", {})

    procesados = 0
    errores    = 0
    omitidos   = 0

    for lista_mapeo in registros_sap:
        sap_id = None
        sap_docnum = None
        try:
            sap_id     = lista_mapeo.get(sap_key_field)
            sap_docnum = lista_mapeo.get("DocNum")

            if not sap_id:
                _safe_log(json.dumps(lista_mapeo, indent=2, default=str),
                          "Recibo compras sin DocEntry SAP")
                errores += 1
                continue

            existente = frappe.db.get_value(
                doctype,
                filters={
                    "company":        company,
                    "custom_docentry": sap_id,
                    "docstatus":      1,
                },
                fieldname="name",
            )
            if existente:
                print(f"Purchase Receipt ya existe: {existente} -- DocEntry={sap_id}")
                omitidos += 1
                continue

            lineas_sap = lista_mapeo.get("DocumentLines") or []
            if not lineas_sap:
                _safe_log(json.dumps(lista_mapeo, indent=2, default=str),
                          f"Recibo {sap_id}: sin líneas", sap_id=sap_id)
                errores += 1
                continue

            # Si hay ítems con lote, traer el documento completo (SAP omite batches en listado)
            if _requiere_batch(lineas_sap, company):
                try:
                    payload = _obtener_documento_completo_sap(sap_id, company)
                    lineas_full = payload.get("DocumentLines") or []
                    if lineas_full:
                        lineas_sap = lineas_full
                        # Actualizar campos de cabecera por si faltaban en el listado
                        lista_mapeo = {**lista_mapeo, **{k: v for k, v in payload.items()
                                                         if k != "DocumentLines"}}
                except Exception:
                    _safe_log(
                        f"Falló el fetch completo de SAP:\n{traceback.format_exc()}",
                        f"Recibo {sap_id}: fetch completo falló",
                        sap_id=sap_id,
                    )
                    errores += 1
                    continue

            resultado = _procesar_entrada_compra(
                lista_mapeo, lineas_sap, campos_head, campos_lineas,
                doctype, company, sap_id,
            )

            if resultado == "procesado":
                procesados += 1
            elif resultado == "omitido":
                omitidos += 1
            else:
                errores += 1

        except Exception:
            try:
                frappe.db.rollback()
            except Exception:
                pass
            _safe_log(
                f"Error procesando recibo {sap_id} - Docnum: {sap_docnum}:\n\n"
                f"{traceback.format_exc()}",
                f"Error Recibo Docentry {sap_id} - Docnum: {sap_docnum}",
                sap_id=sap_id,
            )
            errores += 1
            continue

    return {
        "procesados": procesados,
        "errores":    errores,
        "omitidos":   omitidos,
        "total":      len(registros_sap),
    }