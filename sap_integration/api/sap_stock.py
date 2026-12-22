import frappe
from frappe import _
from sap_integration.utils.procesar_empresa_individual import procesar_empresa_individual
from frappe.utils import nowdate, getdate, today, add_days, flt


@frappe.whitelist()
def sincronizar_lista_stock(docname=None, doctype_logs=None, almacen=None):
    # (sin cambios — esta parte está correcta)
    if not doctype_logs:
        doctype_logs = "Sincronizacion Inventario SAP"
    usa_paginacion = True
    doctype_target = "Stock Entry"
    doctype_mapeo = "Mapeo Inventario SAP"
    key_erpnext = "custom_itemcode"
    key_sap = "ItemCode"
    sap_whscode = None
    config = frappe.get_doc(doctype_mapeo, docname)
    resultados = []
    empresas_a_procesar = []

    if almacen:
        sap_whscode = frappe.db.get_value("Warehouse", almacen, "custom_warehousecode")
        company = frappe.db.get_value("Warehouse", almacen, "company")
        for empresa in config.company_detalle:
            if empresa.company == company:
                empresas_a_procesar.append(empresa)
                break
    else:
        empresas_a_procesar = config.company_detalle

    for empresa in empresas_a_procesar:
        resultado = procesar_empresa_individual(
            config, empresa, docname, procesar_datos, doctype_logs,
            doctype_target, doctype_mapeo, key_sap, key_erpnext,
            usa_paginacion, sap_whscode
        )
        resultados.append({
            "company": empresa.company,
            "endpoint": empresa.endpoint,
            "resultado": resultado,
        })

    return resultados


# =========================================================================
#  PROCESO PRINCIPAL
# =========================================================================

def procesar_datos(registros_sap, mapeo_lista, doctype, company, debug_messages):
    """
    Conciliación SAP vs ERPNext.
    - Soporta items con lote (has_batch_no=1) y sin lote (has_batch_no=0).
    - Genera como máximo 2 Stock Entry por corrida: 1 In + 1 Out.
    - `mapeo_lista` y `doctype` se conservan por compatibilidad de firma
      con `procesar_empresa_individual` pero no se usan aquí.
    """
    items_in, items_out = [], []
    processing_errors = 0
    claves_unicas = set()
    vistos_en_sap = set()   # (item_code, batch_o_None, warehouse)

    for registro_sap in registros_sap:
        try:
            data = _preparar_registro(registro_sap, company, debug_messages)
            if data is None:
                processing_errors += 1
                continue

            # data: (item_code, batch, warehouse, diferencia, rate, has_batch, seen_key)
            item_code, batch, warehouse, diferencia, rate, has_batch, seen_key = data
            vistos_en_sap.add(seen_key)

            if abs(diferencia) < 0.000001:
                continue

            clave = (item_code, batch, warehouse, diferencia)
            if clave in claves_unicas:
                debug_messages.append(f"🔁 Duplicado ignorado: {clave}")
                continue
            claves_unicas.add(clave)

            movimiento = {
                "item_code": item_code,
                "qty": abs(diferencia),
                "warehouse": warehouse,
                "valuation_rate": rate,
                "has_batch": has_batch,
                "batch_no": batch,
            }

            if diferencia > 0:
                items_in.append(movimiento)
                debug_messages.append(
                    f"✔ Entrada: +{diferencia} | {item_code} | "
                    f"Lote: {batch or 'SIN LOTE'} | {warehouse}"
                )
            else:
                items_out.append(movimiento)
                debug_messages.append(
                    f"✔ Salida: -{abs(diferencia)} | {item_code} | "
                    f"Lote: {batch or 'SIN LOTE'} | {warehouse}"
                )

        except Exception as e:
            processing_errors += 1
            frappe.log_error(frappe.get_traceback(), "Error procesar_datos")
            debug_messages.append(f"✗ Error procesando: {e} | Registro: {registro_sap}")

    if processing_errors:
        debug_messages.append(
            f"❌ Conciliación cancelada: {processing_errors} registro(s) inválido(s)."
        )
        return {"processed": 0, "failed": processing_errors, "complete": False}

    # Limpieza de lotes huérfanos (solo los que SÍ tienen lote)
    try:
        _limpiar_lotes_huerfanos(vistos_en_sap, items_out, debug_messages)
    except Exception as e:
        debug_messages.append(f"⚠ Error limpieza lotes: {e}")
        frappe.log_error(frappe.get_traceback(), "Error limpieza lotes huérfanos")
        return {"processed": 0, "failed": 1, "complete": False}

    # Un solo SE por tipo. Si Out falla tras In, rollback total.
    try:
        if items_in:
            crear_stock_entry_multiple(items_in, tipo="In", debug_messages=debug_messages)
        if items_out:
            crear_stock_entry_multiple(items_out, tipo="Out", debug_messages=debug_messages)
        if items_in or items_out:
            frappe.db.commit()
    except Exception:
        frappe.db.rollback()
        raise

    return {
        "processed": len(items_in) + len(items_out),
        "failed": 0,
        "complete": True,
    }


# =========================================================================
#  HELPERS
# =========================================================================

def _preparar_registro(registro_sap, company, debug_messages):
    """
    Valida y prepara un registro SAP.
    Retorna tupla (item_code, batch, warehouse, diferencia, rate, has_batch, seen_key)
    o None si hay error.
    """
    codigo_sap = registro_sap.get("ItemCode")

    item_data = frappe.db.sql("""
        SELECT T0.name, T0.disabled, T0.has_batch_no
        FROM `tabItem` T0
        INNER JOIN `tabItem Default` T1 ON T0.name = T1.parent
        WHERE T0.custom_itemcode = %s AND T1.company = %s
        LIMIT 1
    """, (codigo_sap, company), as_dict=True)

    if not item_data:
        debug_messages.append(f"❌ Omitido: código SAP {codigo_sap} no existe en ERPNext.")
        return None

    item = item_data[0]
    item_code    = item["name"]
    has_batch    = bool(item["has_batch_no"])
    is_disabled  = bool(item["disabled"])

    whs_code = registro_sap.get("WhsCode")
    warehouse = frappe.get_value(
        "Warehouse",
        filters={"custom_warehousecode": whs_code, "company": company},
        fieldname="name",
    )
    if not warehouse:
        debug_messages.append(f"❌ Almacén no encontrado: WhsCode={whs_code} company={company}")
        return None

    raw_batch = (registro_sap.get("BatchNum") or "").strip()
    batch = f"{item_code}-{raw_batch}" if raw_batch else None

    # El flag has_batch_no del ERP manda sobre lo que diga SAP
    if has_batch and not batch:
        debug_messages.append(
            f"❌ {item_code} requiere lote pero SAP no envió BatchNum. "
            f"Se cancela para evitar Stock Entry inconsistente."
        )
        return None
    if not has_batch and batch:
        debug_messages.append(
            f"⚠ {item_code} no maneja lote en ERPNext; se ignora BatchNum={raw_batch} de SAP."
        )
        batch = None

    seen_key = (item_code, batch, warehouse)

    # Item deshabilitado: SÍ se registra como visto (para no limpiarlo como huérfano)
    # pero no se sincroniza cantidad.
    if is_disabled:
        debug_messages.append(f"🚫 Omitido: {item_code} ({codigo_sap}) deshabilitado.")
        return (item_code, batch, warehouse, 0, 0, has_batch, seen_key)

    cantidad_sap = flt(registro_sap.get("Quantity") or 0)
    valuation_rate = flt(registro_sap.get("AvgPrice") or 0)
    fecha_exp = registro_sap.get("ExpDate")

    if fecha_exp and getdate(fecha_exp) < getdate(today()):
        fecha_exp = add_days(getdate(nowdate()), 5)
        debug_messages.append(
            f"⚠ Lote vencido {batch or item_code}. Fecha ajustada a {fecha_exp}."
        )

    # Fuente de verdad según tipo de item
    if batch:
        cantidad_erp = get_stock_qty_batch(item_code, warehouse, batch)
    else:
        cantidad_erp = get_stock_qty_no_batch(item_code, warehouse)

    cantidad_erp_corregida = max(cantidad_erp, 0)
    diferencia = round(cantidad_sap - cantidad_erp_corregida, 6)

    debug_messages.append(
        f"📦 {item_code} | Lote: {batch or 'SIN LOTE'} | Almacén: {warehouse} | "
        f"SAP: {cantidad_sap} | ERP: {cantidad_erp} | Dif: {diferencia}"
    )

    # Crear/actualizar lote (aunque diferencia sea 0 para mantener fecha)
    if batch:
        _upsert_batch(item_code, batch, fecha_exp, raw_batch, debug_messages)

    return (item_code, batch, warehouse, diferencia, valuation_rate, has_batch, seen_key)


def _upsert_batch(item_code, batch_id, expiry_date, custom_batchnum, debug_messages):
    lote = frappe.get_value("Batch", {"batch_id": batch_id, "item": item_code}, "name")
    if not lote:
        lote_doc = frappe.new_doc("Batch")
        lote_doc.batch_id = batch_id
        lote_doc.item = item_code
        lote_doc.expiry_date = expiry_date
        lote_doc.custom_batchnum = custom_batchnum
        lote_doc.flags.ignore_validate = True
        lote_doc.flags.ignore_mandatory = True
        lote_doc.insert(ignore_permissions=True)
        debug_messages.append(f"✔ Lote creado: {batch_id}")
    else:
        try:
            frappe.db.set_value("Batch", lote, {
                "expiry_date": expiry_date,
                "custom_batchnum": custom_batchnum,
            })
        except Exception as e:
            debug_messages.append(f"⚠ No se pudo actualizar lote {batch_id}: {e}")


def _limpiar_lotes_huerfanos(vistos_en_sap, items_out, debug_messages):
    """
    Da de baja lotes que existen en ERPNext pero ya no vinieron en la respuesta SAP.
    Solo aplica a items con lote (SABB con batch_no no nulo).
    """
    warehouses_lista = list({w for _, _, w in vistos_en_sap})
    if not warehouses_lista:
        return

    placeholders = ", ".join(["%s"] * len(warehouses_lista))
    lotes_erp = frappe.db.sql(f"""
        SELECT T0.item_code, T1.batch_no, T0.warehouse, SUM(T1.qty) AS qty
        FROM `tabSerial and Batch Bundle` T0
        JOIN `tabSerial and Batch Entry` T1 ON T1.parent = T0.name
        WHERE T0.warehouse IN ({placeholders})
          AND T0.docstatus = 1
          AND T1.batch_no IS NOT NULL
          AND T1.batch_no != ''
        GROUP BY T0.item_code, T0.warehouse, T1.batch_no
        HAVING SUM(T1.qty) > 0
    """, tuple(warehouses_lista), as_dict=True)

    for row in lotes_erp:
        clave_erp = (row.item_code, row.batch_no, row.warehouse)
        if clave_erp not in vistos_en_sap:
            items_out.append({
                "item_code": row.item_code,
                "qty": row.qty,
                "warehouse": row.warehouse,
                "valuation_rate": 0,
                "has_batch": True,
                "batch_no": row.batch_no,
            })
            debug_messages.append(
                f"🗑️ Limpieza: {row.item_code} lote {row.batch_no} qty {row.qty} no está en SAP."
            )


def get_stock_qty_batch(item_code, warehouse, batch_no):
    """Cantidad actual de un item con lote (SABB)."""
    result = frappe.db.sql("""
        SELECT SUM(T1.qty) AS qty
        FROM `tabSerial and Batch Bundle` T0
        JOIN `tabSerial and Batch Entry` T1 ON T1.parent = T0.name
        WHERE T0.item_code = %s
          AND T0.warehouse = %s
          AND T1.batch_no = %s
          AND T0.docstatus = 1
    """, (item_code, warehouse, batch_no), as_dict=True)
    return flt(result[0].qty) if result and result[0].qty is not None else 0.0


def get_stock_qty_no_batch(item_code, warehouse):
    """Cantidad actual de un item sin lote (Bin)."""
    qty = frappe.db.get_value(
        "Bin",
        {"item_code": item_code, "warehouse": warehouse},
        "actual_qty",
    )
    return flt(qty) if qty is not None else 0.0


# =========================================================================
#  STOCK ENTRY
# =========================================================================

def crear_stock_entry_multiple(items, tipo="In", debug_messages=None):
    if not items:
        if debug_messages is not None:
            debug_messages.append(f"⚠ Lista {tipo} vacía. No se creó Stock Entry.")
        return None

    tipo_entrada = "Material Receipt" if tipo == "In" else "Material Issue"

    try:
        se = frappe.new_doc("Stock Entry")
        se.stock_entry_type = tipo_entrada
        se.purpose = tipo_entrada

        for idx, item in enumerate(items, start=1):
            try:
                item_code    = item["item_code"]
                qty          = item["qty"]
                batch_no     = item.get("batch_no")
                warehouse    = item["warehouse"]
                rate         = item.get("valuation_rate", 0)
                has_batch    = item.get("has_batch", bool(batch_no))

                row = {
                    "item_code": item_code,
                    "qty": qty,
                    "basic_rate": rate,
                    "valuation_rate": rate,
                }

                # Solo se marca use_serial_batch_fields si realmente va con lote.
                # Esto permite mezclar items con y sin lote en el MISMO Stock Entry.
                if has_batch and batch_no:
                    row["batch_no"] = batch_no
                    row["use_serial_batch_fields"] = 1

                if tipo == "In":
                    row["t_warehouse"] = warehouse
                else:
                    row["s_warehouse"] = warehouse

                se.append("items", row)

                if debug_messages is not None:
                    debug_messages.append(
                        f"✅ {tipo_entrada} #{idx}: {item_code} | "
                        f"Lote: {batch_no or 'SIN LOTE'} | Qty: {qty} | {warehouse}"
                    )

            except Exception as item_error:
                msg = (
                    f"Error en ítem #{idx}\n"
                    f"Item: {item.get('item_code')}\n"
                    f"Lote: {item.get('batch_no')}\n"
                    f"Cantidad: {item.get('qty')}\n"
                    f"Bodega: {item.get('warehouse')}\n"
                    f"Detalle: {str(item_error)}"
                )
                frappe.log_error(frappe.get_traceback(), msg)
                if debug_messages is not None:
                    debug_messages.append("❌ " + msg)
                raise

        if not se.items:
            if debug_messages is not None:
                debug_messages.append(f"✗ No se agregó ningún ítem al SE {tipo_entrada}.")
            return None

        se.flags.ignore_permissions = True
        se.insert(ignore_permissions=True)
        se.submit()

        if debug_messages is not None:
            debug_messages.append(
                f"🚚 Stock Entry creado: {se.name} ({tipo_entrada}) con {len(se.items)} ítems."
            )
        return se

    except Exception as e:
        msg = f"Error creando Stock Entry ({tipo_entrada}): {e}"
        frappe.log_error(frappe.get_traceback(), msg)
        if debug_messages is not None:
            debug_messages.append("❌ " + msg)
        raise