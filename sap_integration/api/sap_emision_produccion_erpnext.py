import frappe
import json
import traceback
from frappe.utils import get_datetime, getdate, today, nowdate, add_days,flt
from sap_integration.utils.procesar_empresa_individual import procesar_empresa_individual
from sap_integration.api.sap_auth import get_credentials, login_sap
from erpnext.stock.doctype.batch.batch import get_batch_qty 
from sap_integration.utils.sync_safety import  calculate_stock_shortfall


@frappe.whitelist()
def sincronizar_emision_produccion(docname=None):
    doctype_logs   = "Sincronizacion emision de produccion SAP"
    doctype_target = "Stock Entry"
    doctype_mapeo  = "Mapeo emision de produccion SAP"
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
                                        incluir_hora=False
        )
        resultados.append({
            "company":   empresa.company,
            "endpoint":  empresa.endpoint,
            "resultado": resultado,
        })

    return resultados

# ---------------------------------------------------------------------------
# Helpers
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


def _resolver_almacen_erpnext(warehouse_sap, company):
    if not warehouse_sap:
        return None
    return frappe.db.get_value(
        "Warehouse",
        filters={"custom_warehousecode": warehouse_sap, "company": company},
        fieldname="name",
    )

def _resolver_item_uom(uom_code, company):
    if not uom_code:
        return None
    uom_erpnext =  frappe.get_value(
                    "UOM",
                    filters={
                        "custom_absentry": uom_code,
                        "custom_company": company,
                    },
                    fieldname="name"
                )
    return uom_erpnext

def _resolver_item_factor_conversion(uom_erpnext, stock_uom):
    if not uom_erpnext:
        return
    factor_conversion = frappe.get_value(
                    "UOM Conversion Factor",
                    filters={
                        "from_uom": uom_erpnext,
                        "to_uom":   stock_uom,
                    },
                    fieldname="value"
                )
    return factor_conversion



def _safe_log(message, title, sap_id=None):
    try:
        safe_title = (title or f"Sync SE {sap_id or ''}").strip()[:140]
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


def _get_work_order(base_entry, company):
    if not base_entry:
        return None
    return frappe.db.get_value(
        "Work Order",
        filters={"custom_docentry": base_entry, "company": company},
        fieldname="name",
    )

def _obtener_documento_completo_sap(docentry, company):
    """
    Bug conocido de SAP B1 Service Layer: el listado con $select omite las
    sub-colecciones (BatchNumbers, SerialNumbers, etc.). Solo el endpoint
    individual por DocEntry las devuelve. Mismo patrón que las facturas.
    """
    session = login_sap(company)
    try:
        _credentials, sap_url, _login_endpoint = get_credentials(company)
        url = f"{sap_url.rstrip('/')}/InventoryGenExits({docentry})"
        response = session.get(url, timeout=(10, 60))
        response.raise_for_status()
        return response.json()
    finally:
        session.close()

def _es_salida_produccion(lineas_sap):
    """
    True si al menos una línea viene de una Work Order / Production Order.
    Falso = salida directa / ajuste de inventario.
    """
    for linea in lineas_sap:
        if linea.get("BaseType") == 202:
            return True
        if linea.get("TreeType") == "iProductionTree":
            return True
    return False

def _mapear_cabecera(lista_mapeo, campos_head):
    dato_lista = {}
    for erp_field, sap_field in campos_head.items():
        valor = lista_mapeo.get(sap_field)
        if erp_field == "posting_date" and valor:
            valor = _parse_sap_datetime(valor)
        dato_lista[erp_field] = valor
    return dato_lista

def _coerce_sap_value(valor, erp_field):
    """Convierte tipos comunes de SAP para campos personalizados de línea."""
    if valor is None:
        return None

    if isinstance(valor, str):
        if valor == "tYES":
            return 1
        if valor == "tNO":
            return 0
        # Heurística para fechas: campo destino con 'date' en el nombre
        # y valor con forma ISO (2026-12-07T00:00:00Z)
        if "date" in erp_field.lower() and ("T" in valor or valor.endswith("Z")):
            try:
                return _parse_sap_datetime(valor)
            except Exception:
                return valor

    return valor



# ---------------------------------------------------------------------------
# Helpers de lotes
# ---------------------------------------------------------------------------

def _asignar_bundles(doc, items_stock_entry, company, sap_id):
    if len(doc.items) != len(items_stock_entry):
        _safe_log(
            f"Descuadre de filas doc.items={len(doc.items)} vs "
            f"items_stock_entry={len(items_stock_entry)}",
            f"Emisión {sap_id}: descuadre filas bundles",
            sap_id=sap_id,
        )

    for idx, item_row in enumerate(doc.items):
        row_data = items_stock_entry[idx] if idx < len(items_stock_entry) else {}
        if not row_data.get("_has_batch"):
            continue

        batch_data = row_data.get("_batch_data") or []
        item_has_batch = frappe.db.get_value("Item", item_row.item_code, "has_batch_no")

        if item_has_batch and not batch_data:
            raise ValueError(
                f"Ítem {item_row.item_code} requiere lote pero no llegó "
                f"BatchNumbers de SAP (emisión {sap_id}, fila {item_row.idx})."
            )
        if not batch_data:
            continue

        type_of_transaction = "Inward" if item_row.get("is_finished_item") else "Outward"
        almacen_lote = (
            item_row.get("t_warehouse") if item_row.get("is_finished_item")
            else item_row.get("s_warehouse")
        )
        qty_esperada = flt(item_row.transfer_qty or item_row.qty or 0)

        bundle_name = crear_paquete_de_lotes(
            item_code=item_row.item_code,
            warehouse=almacen_lote,
            lotes_sap=batch_data,
            voucher_type="Stock Entry",
            voucher_no=doc.name,
            voucher_detail_no=item_row.name,
            company=company,
            type_of_transaction=type_of_transaction,
            qty_esperada=qty_esperada,
        )
        if bundle_name:
            item_row.serial_and_batch_bundle = bundle_name
            item_row.db_update()


def _crear_stock_entry_entrada(item_code, qty, batch_no, warehouse, valuation_rate=1):

    try:
        if not item_code:
            raise ValueError("No se indicó item_code.")

        if not qty or qty <= 0:
            raise ValueError(
                f"Cantidad inválida para {item_code}: {qty}"
            )

        if not warehouse:
            raise ValueError(
                f"No se indicó bodega para {item_code}."
            )

        # ==================================================
        # Crear Stock Entry
        # ==================================================

        se = frappe.new_doc("Stock Entry")

        se.stock_entry_type = "Material Receipt"
        se.purpose = "Material Receipt"

        item_data = {
            "item_code": item_code,
            "qty": qty,
            "basic_rate": valuation_rate,
            "valuation_rate": valuation_rate,
            "t_warehouse": warehouse
        }

        # Asignar lote
        if batch_no:
            item_data["batch_no"] = batch_no
            item_data["use_serial_batch_fields"] = 1

        se.append("items", item_data)

        print(
            f"📦 Material Receipt preparado: "
            f"{item_code} | Lote: {batch_no or 'N/A'} | "
            f"Cantidad: {qty} | Bodega: {warehouse} | "
            f"Costo: {valuation_rate}"
        )

        # ==================================================
        # Insertar y enviar
        # ==================================================

        se.flags.ignore_permissions = True

        se.insert(ignore_permissions=True)
        se.submit()

        mensaje = (
            f"🚚 Stock Entry creado y enviado: {se.name} | "
            f"{item_code} | Lote: {batch_no or 'N/A'} | "
            f"Cantidad: {qty} | Bodega: {warehouse}"
        )

        print(mensaje)

        return se.name

    except Exception as e:
        frappe.db.rollback()
        mensaje = (
            f"Error creando Material Receipt: "
            f"Item={item_code}, "
            f"Lote={batch_no}, "
            f"Cantidad={qty}, "
            f"Bodega={warehouse}: {str(e)}"
        )
        frappe.log_error(
            frappe.get_traceback(),
            mensaje
        )
        raise


def _obtener_stock_lote(item_code, warehouse, batch_no):
    """
    Obtiene el stock disponible de un lote específico
    para un artículo y almacén.

    Retorna float.
    """

    try:
        stock = get_batch_qty(
            batch_no=batch_no,
            warehouse=warehouse,
            item_code=item_code,
            for_stock_levels=True
        )

        return flt(stock or 0)

    except Exception:
        frappe.log_error(
            message=frappe.get_traceback(),
            title=f"Error consultando stock lote {batch_no}"
        )
        raise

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
        if lote.get("BatchNumber"):
            lotes_validos.append(lote)
        else:
            _safe_log(
                message=json.dumps(lote, indent=2, default=str),
                title=f"Bundle {item_code}: lote sin BatchNumber",
            )

    if not lotes_validos:
        return None

    cantidades = [flt(l.get("Quantity") or l.get("qty") or 0) for l in lotes_validos]
    suma_sap = sum(cantidades)
    objetivo = flt(qty_esperada) if qty_esperada is not None else suma_sap

    if objetivo and suma_sap > 0:
        if len(lotes_validos) == 1:
            cantidades_ajustadas = [objetivo]
        else:
            factor = objetivo / suma_sap
            cantidades_ajustadas = [c * factor for c in cantidades]
            diff = objetivo - sum(cantidades_ajustadas)
            cantidades_ajustadas[-1] += diff
    elif objetivo and suma_sap == 0:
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

        # Reposición de stock del lote (ahora con precisión 6 soportada)
        qty_batch_disponible = _obtener_stock_lote(item_code, warehouse, batch_name)
        print(
            f"Stock disponible para lote {batch_name} en almacén {warehouse}: "
            f"{qty_batch_disponible}"
        )

        stock_shortfall = calculate_stock_shortfall(qty_lote, qty_batch_disponible)
        if stock_shortfall > 0:
            print(
                f"⚠️ La cantidad solicitada ({qty_lote}) para el lote "
                f"{batch_name} excede el stock disponible "
                f"({qty_batch_disponible}). Creando entrada solo por el "
                f"faltante ({stock_shortfall})."
            )
            material_receipt = _crear_stock_entry_entrada(
                item_code, stock_shortfall, batch_name, warehouse
            )
            print(f"Material Receipt creado: {material_receipt}")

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

def _requiere_batch(lineas_sap, company):
    """True si al menos un ítem existente en ERPNext maneja lotes."""
    for linea in lineas_sap:
        item_erp = _resolver_item_erpnext(linea.get("ItemCode"), company)
        if item_erp and frappe.db.get_value("Item", item_erp, "has_batch_no"):
            return True
    return False


def _obtener_valuation_rate(item_code, warehouse, batch_no=None):
    """
    Valoración vigente del ítem (o del lote) en una bodega.
    Devuelve 0.0 si no hay valoración.
    """
    if batch_no:
        rows = frappe.db.sql(
            """
            SELECT valuation_rate
            FROM `tabStock Ledger Entry`
            WHERE item_code = %s
              AND warehouse = %s
              AND batch_no = %s
              AND is_cancelled = 0
              AND qty_after_transaction > 0
            ORDER BY posting_date DESC, posting_time DESC, creation DESC
            LIMIT 1
            """,
            (item_code, warehouse, batch_no),
            as_list=True,
        )
        return flt(rows[0][0]) if rows and rows[0][0] else 0.0

    val = frappe.db.get_value(
        "Bin",
        {"item_code": item_code, "warehouse": warehouse},
        "valuation_rate",
    )
    return flt(val or 0)

def _obtener_costo_item(item_code, warehouse=None):
    """
    Devuelve el costo unitario a usar como valuation_rate en la entrada de
    reposición. Prioriza la valoración vigente en ERPNext para la bodega,
    luego la valoración global del ítem, luego la última SLE con costo.
    """
    if not item_code:
        return 0.0

    # 1. Valoración en la bodega específica
    if warehouse:
        val = frappe.db.get_value(
            "Bin",
            {"item_code": item_code, "warehouse": warehouse},
            "valuation_rate",
        )
        if val and flt(val) > 0:
            return flt(val)

    # 2. Valoración global del ítem
    for field in ("valuation_rate", "last_purchase_rate"):
        val = frappe.db.get_value("Item", item_code, field)
        if val and flt(val) > 0:
            return flt(val)

    # 3. Última SLE con costo válido
    rows = frappe.db.sql(
        """
        SELECT valuation_rate
        FROM `tabStock Ledger Entry`
        WHERE item_code = %s
          AND is_cancelled = 0
          AND valuation_rate > 0
        ORDER BY posting_date DESC, posting_time DESC, creation DESC
        LIMIT 1
        """,
        (item_code,),
        as_list=True,
    )
    if rows and rows[0][0]:
        return flt(rows[0][0])

    return 0.0

def _calcular_valuation_rate_sap(item_row, company):
    """
    Devuelve el costo unitario a usar en Material Receipt de reposición.

    SAP entrega 'Price' por UoM de la línea. Como el Stock Entry usa UoM base
    (conversion_factor=1), normalizamos: Price / Factor. Con Factor=1 (caso
    típico en StockTransfers con UseBaseUnits=tYES) queda Price tal cual.
    """
    sap_cost = item_row.get("_sap_cost")
    if sap_cost and flt(sap_cost) > 0:
        factor = flt(item_row.get("_sap_cost_factor") or 1) or 1
        return flt(sap_cost) / factor

    # Fallback: valoración vigente en ERPNext
    return _obtener_costo_item(
        item_row.get("item_code"),
        item_row.get("s_warehouse"),
    ) or 1

def _obtener_stock_item(item_code, warehouse):
    """Stock físico total del ítem en una bodega."""
    return flt(frappe.db.get_value(
        "Bin",
        {"item_code": item_code, "warehouse": warehouse},
        "actual_qty",
    ) or 0)

def _reponer_stock_faltante(items_stock_entry, company, sap_id):
    """
    Ítems SIN lote: repone stock o valoración antes del insert.
    Debe llamarse ANTES de doc.insert().
    """
    for row in items_stock_entry:
        if row.get("_has_batch"):
            continue

        item_code = row.get("item_code")
        warehouse = row.get("s_warehouse")
        qty       = flt(row.get("qty") or 0)

        if not item_code or not warehouse or qty <= 0:
            continue

        disponible = _obtener_stock_item(item_code, warehouse)
        valuacion  = _obtener_valuation_rate(item_code, warehouse)

        qty_a_reponer = 0.0
        if disponible < qty:
            qty_a_reponer = qty - disponible
        elif valuacion <= 0:
            # Hay stock, pero sin valoración: traemos la cantidad requerida
            # a costo SAP para que la valoración deje de ser cero.
            qty_a_reponer = qty

        if qty_a_reponer <= 0:
            continue

        valuation_rate = _calcular_valuation_rate_sap(row, company)
        print(
            f"🔁 Reposición {item_code} en {warehouse}: "
            f"{qty_a_reponer} @ {valuation_rate} "
            f"(disp {disponible}, val {valuacion}, req {qty})"
        )
        _crear_stock_entry_entrada(
            item_code=item_code,
            qty=qty_a_reponer,
            batch_no=None,
            warehouse=warehouse,
            valuation_rate=valuation_rate,
        )

def _reponer_lotes_faltantes(items_stock_entry, company, sap_id):
    """
    Ítems CON lote: repone stock o valoración de cada lote antes del insert.
    Debe llamarse ANTES de doc.insert(). Los bundles se crean después en
    _asignar_bundles.
    """
    for row in items_stock_entry:
        if not row.get("_has_batch"):
            continue

        item_code   = row["item_code"]
        warehouse   = row.get("s_warehouse")
        batch_data  = row.get("_batch_data") or []

        for lote in batch_data:
            sap_batch_number = lote.get("BatchNumber")
            qty_lote = flt(lote.get("Quantity") or 0)
            if not sap_batch_number or qty_lote <= 0:
                continue

            batch_name = obtener_o_crear_batch(
                item_code, lote.get("ExpiryDate"), sap_batch_number,
            )
            if not batch_name:
                raise ValueError(
                    f"No se pudo resolver lote '{sap_batch_number}' (recibo {sap_id})."
                )

            disponible = _obtener_stock_lote(item_code, warehouse, batch_name)
            valuacion  = _obtener_valuation_rate(item_code, warehouse, batch_name)

            qty_a_reponer = 0.0
            if disponible < qty_lote:
                qty_a_reponer = qty_lote - disponible
            elif valuacion <= 0:
                qty_a_reponer = qty_lote

            if qty_a_reponer <= 0:
                continue

            valuation_rate = _calcular_valuation_rate_sap(row, company)
            print(
                f"🔁 Reposición lote {batch_name} ({item_code}) en {warehouse}: "
                f"{qty_a_reponer} @ {valuation_rate} "
                f"(disp {disponible}, val {valuacion}, req {qty_lote})"
            )
            _crear_stock_entry_entrada(
                item_code=item_code,
                qty=qty_a_reponer,
                batch_no=batch_name,
                warehouse=warehouse,
                valuation_rate=valuation_rate,
            )


# ---------------------------------------------------------------------------
# Proceso secundario y realiza una emisión de producción
# ---------------------------------------------------------------------------



def _procesar_salida_produccion(lista_mapeo, lineas_sap, campos_head,campos_lineas,
                                 doctype, company, sap_id):
    # Buscar BaseEntry en la línea que efectivamente viene de WO
    base_entry = None
    for linea in lineas_sap:
        if linea.get("BaseType") == 202 or linea.get("TreeType") == "iProductionTree":
            base_entry = linea.get("BaseEntry")
            break

    if not base_entry:
        _safe_log(
            message=f"No se encontró BaseEntry en líneas de producción (recibo {sap_id})",
            title=f"Emisión {sap_id}: sin BaseEntry",
            sap_id=sap_id,
        )
        return "error"

    work_order = _get_work_order(base_entry, company)
    if not work_order:
        _safe_log(
            message=f"No existe Work Order para BaseEntry {base_entry} en {company}",
            title=f"Emisión {sap_id}: sin Work Order",
            sap_id=sap_id,
        )
        return "error"

    wo_doc = frappe.get_doc("Work Order", work_order)
    # if not wo_doc.bom_no:
    #     _safe_log(
    #         message=f"La Work Order {work_order} no tiene BOM asignado.",
    #         title=f"Emisión {sap_id}: WO sin BOM",
    #         sap_id=sap_id,
    #     )
    #     return "error"

    items_stock_entry = []
    for linea in lineas_sap:
        item_sap    = linea.get("ItemCode")
        uom_sap     = linea.get("UoMEntry")
        item_erp    = _resolver_item_erpnext(item_sap, company)
        almacen_erp = _resolver_almacen_erpnext(linea.get("WarehouseCode"), company)
        uom_erpnext = _resolver_item_uom(uom_sap, company)
        stock_uom         = frappe.db.get_value("Item", item_erp, "stock_uom") or uom_erpnext
        factor_conversion = _resolver_item_factor_conversion(uom_erpnext, stock_uom)
        qty_linea = round(float(linea.get("Quantity", 0) or 0), 6)

        if not item_erp or not almacen_erp:
            _safe_log(
                message=f"Línea {item_sap}: ítem o almacén sin resolver "
                        f"(item={item_erp}, almacén={almacen_erp})",
                title=f"Emisión {sap_id}: línea inválida",
                sap_id=sap_id,
            )
            continue

        # ---- 1. Mapeo personalizado (campos_lineas) ----
        item_row = {}
        for erp_field, sap_field in campos_lineas.items():
            valor = linea.get(sap_field)
            if valor is not None:
                item_row[erp_field] = _coerce_sap_value(valor, erp_field)

        # ---- 2. Campos estándar (pisan lo que haya) ----
        has_batch = frappe.db.get_value("Item", item_erp, "has_batch_no")

        item_row.update({
            "item_code":               item_erp,
            "qty":                     qty_linea,
            "uom":                     uom_erpnext,
            "stock_uom":               uom_erpnext,
            "conversion_factor":       factor_conversion,
            "s_warehouse":             almacen_erp,
            "t_warehouse":             None,
            "is_finished_item":        0,
            "is_scrap_item":           0,
            "use_serial_batch_fields": 1,
        })

        if has_batch:
            item_row["_has_batch"]  = True
            item_row["_batch_data"] = linea.get("BatchNumbers") or []

        # Costo desde SAP: en StockTransfer, Price SIEMPRE trae el costo unitario
        if not item_row.get("valuation_rate"):
            sap_cost = linea.get("Price") or linea.get("UnitPrice")
            if sap_cost and flt(sap_cost) > 0:
                # Price viene por la UoM de SAP; normalizamos a la UoM base del ítem
                factor = flt(linea.get("Factor") or 1) or 1
                item_row["_sap_cost"]          = flt(sap_cost)
                item_row["_sap_cost_currency"] = linea.get("Currency")
                item_row["_sap_cost_factor"]   = factor

        items_stock_entry.append(item_row)

    if not items_stock_entry:
        _safe_log(
            message="No se generó ninguna fila válida para la emisión.",
            title=f"Emisión {sap_id}: sin ítems válidos",
            sap_id=sap_id,
        )
        return "error"

    dato_lista = _mapear_cabecera(lista_mapeo, campos_head)
    dato_lista.update({
        "doctype":                 doctype,
        "company":                 company,
        "stock_entry_type":        "Material Consumption for Manufacture",
        "work_order":              work_order,
        "bom_no":                  wo_doc.bom_no,
        "items":                   items_stock_entry,
        "from_bom":                1,
        "fg_completed_qty":        0.00001,
        "use_multi_level_bom":     1,
    })

    existente = frappe.db.get_value(
        doctype,
        filters={"custom_docentry": sap_id, "company": company, "docstatus": 1},
        fieldname="name",
    )
    if existente:
        print(f"SE Consumo {sap_id} ya existe ({existente}). Se omite.")
        return "omitido"

    # ---------- 7. Reposición ANTES del insert ----------
    _reponer_stock_faltante(items_stock_entry, company, sap_id)     # sin lote
    _reponer_lotes_faltantes(items_stock_entry, company, sap_id)    # con lote

    doc = frappe.get_doc(dato_lista)
    doc.flags.ignore_permissions = True
    doc.flags.ignore_validate    = True
    doc.insert()

    _asignar_bundles(doc, items_stock_entry, company, sap_id)

    doc.reload()
    doc.flags.ignore_permissions = True
    doc.submit()
    frappe.db.commit()
    print(f"Stock Entry {doc.name} creado y enviado para emisión {sap_id}")
    return "procesado"


# ---------------------------------------------------------------------------
# Proceso secundario realiza salida de inventario
# ---------------------------------------------------------------------------

def _procesar_salida_ajuste(lista_mapeo, lineas_sap, campos_head, campos_lineas,
                              doctype, company, sap_id):
    items_stock_entry = []

    for linea in lineas_sap:
        item_sap    = linea.get("ItemCode")
        uom_sap     = linea.get("UoMEntry")
        item_erp    = _resolver_item_erpnext(item_sap, company)
        almacen_erp = _resolver_almacen_erpnext(linea.get("WarehouseCode"), company)
        uom_erpnext = _resolver_item_uom(uom_sap, company)
        stock_uom         = frappe.db.get_value("Item", item_erp, "stock_uom") or uom_erpnext
        factor_conversion = _resolver_item_factor_conversion(uom_erpnext, stock_uom)
        qty_linea = round(float(linea.get("Quantity", 0) or 0), 6)

        if not item_erp or not almacen_erp:
            _safe_log(
                message=f"Línea {item_sap}: ítem o almacén sin resolver "
                        f"(item={item_erp}, almacén={almacen_erp})",
                title=f"Emisión {sap_id}: línea inválida",
                sap_id=sap_id,
            )
            continue

        # ---- 1. Mapeo personalizado (campos_lineas) ----
        item_row = {}
        for erp_field, sap_field in campos_lineas.items():
            valor = linea.get(sap_field)
            if valor is not None:
                item_row[erp_field] = _coerce_sap_value(valor, erp_field)

        # ---- 2. Campos estándar ----
        has_batch = frappe.db.get_value("Item", item_erp, "has_batch_no")

        item_row.update({
            "item_code":               item_erp,
            "qty":                     qty_linea,
            "uom":                     uom_erpnext,
            "stock_uom":               uom_erpnext,
            "conversion_factor":       factor_conversion,
            "s_warehouse":             almacen_erp,
            "is_finished_item":        0,
            "use_serial_batch_fields": 1,
        })

        if has_batch:
            item_row["_has_batch"]  = True
            item_row["_batch_data"] = linea.get("BatchNumbers") or []

        # Costo desde SAP: en StockTransfer, Price SIEMPRE trae el costo unitario
        if not item_row.get("valuation_rate"):
            sap_cost = linea.get("Price") or linea.get("UnitPrice")
            if sap_cost and flt(sap_cost) > 0:
                # Price viene por la UoM de SAP; normalizamos a la UoM base del ítem
                factor = flt(linea.get("Factor") or 1) or 1
                item_row["_sap_cost"]          = flt(sap_cost)
                item_row["_sap_cost_currency"] = linea.get("Currency")
                item_row["_sap_cost_factor"]   = factor

        items_stock_entry.append(item_row)

    if not items_stock_entry:
        _safe_log(
            message="No se generó ninguna fila válida para el ajuste.",
            title=f"Emisión {sap_id}: sin ítems válidos",
            sap_id=sap_id,
        )
        return "error"

    dato_lista = _mapear_cabecera(lista_mapeo, campos_head)
    dato_lista.update({
        "doctype":           doctype,
        "company":           company,
        "stock_entry_type":  "Material Issue",
        "items":             items_stock_entry,
    })

    existente = frappe.db.get_value(
        doctype,
        filters={"custom_docentry": sap_id, "company": company, "docstatus": ("<", 2)},
        fieldname="name",
    )
    if existente:
        print(f"se omite porque ya existe: {existente}")
        return
    # ---------- 7. Reposición ANTES del insert ----------
    _reponer_stock_faltante(items_stock_entry, company, sap_id)     # sin lote
    _reponer_lotes_faltantes(items_stock_entry, company, sap_id)    # con lote

    doc = frappe.get_doc(dato_lista)
    doc.flags.ignore_permissions = True
    doc.flags.ignore_validate    = True
    doc.insert()

    _asignar_bundles(doc, items_stock_entry, company, sap_id)

    doc.reload()
    doc.flags.ignore_permissions = True
    doc.submit()
    frappe.db.commit()
    print(f"Stock Entry {doc.name} creado y enviado para ajuste {sap_id}")
    return "procesado"




# ---------------------------------------------------------------------------
# Proceso principal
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
        try:
            sap_id = lista_mapeo.get(sap_key_field)
            sap_docnum = lista_mapeo.get("DocNum")
            if not sap_id:
                _safe_log(
                    message=json.dumps(lista_mapeo, indent=2, default=str),
                    title="Emisión de producción sin DocEntry SAP",
                )
                errores += 1
                continue

            lineas_sap = lista_mapeo.get("DocumentLines") or []
            if not lineas_sap:
                _safe_log(
                    message=json.dumps(lista_mapeo, indent=2, default=str),
                    title=f"Emisión {sap_id}: sin líneas",
                    sap_id=sap_id,
                )
                errores += 1
                continue

            # Fetch por DocEntry si hay ítems con lote
            if _requiere_batch(lineas_sap, company):
                try:
                    payload = _obtener_documento_completo_sap(sap_id, company)
                    lineas_full = payload.get("DocumentLines") or []
                    if lineas_full:
                        lineas_sap = lineas_full
                except Exception:
                    _safe_log(
                        message=f"Falló el fetch completo de SAP:\n{traceback.format_exc()}",
                        title=f"Emisión {sap_id}: fetch completo falló",
                        sap_id=sap_id,
                    )
                    errores += 1
                    continue

            # Dispatcher
            if _es_salida_produccion(lineas_sap):
                resultado = _procesar_salida_produccion(
                    lista_mapeo, lineas_sap, campos_head, campos_lineas,
                    doctype, company, sap_id,
                )
            else:
                resultado = _procesar_salida_ajuste(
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
                message=f"Error procesando emisión {sap_id}:\n\n{traceback.format_exc()}",
                title=f"Emisión o salida DocEntry {sap_id} - DocNum: {sap_docnum}",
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
