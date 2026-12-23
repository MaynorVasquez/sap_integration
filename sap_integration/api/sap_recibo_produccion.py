import frappe
import json
import hashlib
import traceback
from frappe.utils import get_datetime, getdate, today, nowdate, add_days,flt
from sap_integration.utils.procesar_empresa_individual import procesar_empresa_individual
from sap_integration.api.sap_auth import get_credentials, login_sap
from sap_integration.utils.uom import resolver_factor_conversion


#=============================================
# Nota: Se agrega cambios en el cosumo, ya que el filtro tiene limitante en la hora,
# Por lo tanto se debe de hacer un consumo por fechas y que el sistema omita 
# Todos los documentos por DocEntry, esto se debe a un bug en Service Layer.
#
#=============================================

@frappe.whitelist()
def sincronizar_recibo_produccion(docname=None):
    doctype_logs   = "Sincronizacion recibo de produccion SAP"
    doctype_target = "Stock Entry"
    doctype_mapeo  = "Mapeo recibo de produccion SAP"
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
    """
    Devuelve el factor para convertir `uom_erpnext` -> `stock_uom`.
    - Si son la misma UOM, factor = 1.
    - Si no hay conversión configurada, factor = 1 (evita restar de más).
    """
    if not uom_erpnext or not stock_uom:
        return 1
    if uom_erpnext == stock_uom:
        return 1

    factor = frappe.get_value(
        "UOM Conversion Factor",
        filters={
            "from_uom": uom_erpnext,
            "to_uom":   stock_uom,   # ← FILTRO QUE FALTABA
        },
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
        url = f"{sap_url.rstrip('/')}/InventoryGenEntries({docentry})"
        response = session.get(url, timeout=(10, 60))
        response.raise_for_status()
        return response.json()
    finally:
        session.close()


def _requiere_batch(lineas_sap, company):
    """True si al menos un ítem existente en ERPNext maneja lotes."""
    for linea in lineas_sap:
        item_erp = _resolver_item_erpnext(linea.get("ItemCode"), company)
        if item_erp and frappe.db.get_value("Item", item_erp, "has_batch_no"):
            return True
    return False


def _es_entrada_produccion(lineas_sap):
    """
    True si al menos una línea viene de una Work Order / Production Order.
    Falso = ajuste / ingreso directo de inventario.
    """
    for linea in lineas_sap:
        if linea.get("BaseType") == 202:
            return True
    return False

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

def _mapear_cabecera(lista_mapeo, campos_head):
    dato_lista = {}
    for erp_field, sap_field in campos_head.items():
        valor = lista_mapeo.get(sap_field)
        if erp_field == "posting_date" and valor:
            valor = _parse_sap_datetime(valor)
        dato_lista[erp_field] = valor
    return dato_lista

def _asignar_bundles_material_receipt(doc, items_stock_entry, company, sap_id):
    """Asigna bundles como Inward para todas las filas (Material Receipt).
    Empareja por índice para soportar varias líneas del mismo ítem/almacén."""
    if len(doc.items) != len(items_stock_entry):
        _safe_log(
            f"Descuadre de filas doc.items={len(doc.items)} vs "
            f"items_stock_entry={len(items_stock_entry)}",
            f"Recibo {sap_id}: descuadre filas bundles",
            sap_id=sap_id,
        )

    for idx, item_row in enumerate(doc.items):
        row_data = items_stock_entry[idx] if idx < len(items_stock_entry) else {}
        if not row_data.get("_has_batch"):
            continue

        batch_data = row_data.get("_batch_data") or []
        warehouse = item_row.t_warehouse or item_row.s_warehouse
        item_has_batch = frappe.db.get_value("Item", item_row.item_code, "has_batch_no")

        if item_has_batch and not batch_data:
            raise ValueError(
                f"Ítem {item_row.item_code} requiere lote pero no llegó "
                f"BatchNumbers de SAP (recibo {sap_id}, fila {item_row.idx})."
            )
        if not batch_data:
            continue

        qty_esperada = flt(item_row.transfer_qty or item_row.stock_qty or item_row.qty)

        bundle_name = crear_paquete_de_lotes(
            item_code=item_row.item_code,
            warehouse=warehouse,
            lotes_sap=batch_data,
            voucher_type="Stock Entry",
            voucher_no=doc.name,
            voucher_detail_no=item_row.name,
            company=company,
            type_of_transaction="Inward",
            qty_esperada=qty_esperada,
        )
        if bundle_name:
            item_row.serial_and_batch_bundle = bundle_name
            item_row.db_update()

def _asignar_bundles(doc, items_stock_entry, company, sap_id):
    """Crea los Serial and Batch Bundles para Manufacture emparejando por índice."""
    if len(doc.items) != len(items_stock_entry):
        _safe_log(
            f"Descuadre de filas doc.items={len(doc.items)} vs "
            f"items_stock_entry={len(items_stock_entry)}",
            f"Recibo {sap_id}: descuadre filas bundles",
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
                f"BatchNumbers de SAP (recibo {sap_id}, fila {item_row.idx})."
            )
        if not batch_data:
            continue

        type_of_transaction = "Inward" if item_row.is_finished_item else "Outward"
        almacen_lote = item_row.t_warehouse if item_row.is_finished_item else item_row.s_warehouse
        qty_esperada = flt(item_row.transfer_qty or item_row.stock_qty or item_row.qty)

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
    suma_sap = sum(cantidades)
    objetivo = flt(qty_esperada) if qty_esperada is not None else suma_sap

    # Asegurar que la suma de los lotes coincida exactamente con la fila del SE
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


# =========================================================================
# Devolución de producción (retorno de componentes)
# =========================================================================

def _obtener_work_order_de_lineas(lineas_sap, company):
    """Extrae el BaseEntry (PO de SAP) y devuelve la WO de ERPNext."""
    base_entry = None
    for linea in lineas_sap:
        if linea.get("BaseType") == 202 or linea.get("TreeType") == "iProductionTree":
            base_entry = linea.get("BaseEntry")
            break
    if not base_entry:
        return None
    return _get_work_order(base_entry, company)


def _es_devolucion_produccion(lineas_sap, company, work_order):
    """
    True si el documento SAP es una DEVOLUCIÓN de producción.

    SAP envía cantidades en positivo tanto para recepciones de producto
    terminado como para devoluciones de componentes. La única diferencia
    observable es el ItemCode:

      - Recepción de producción → contiene el ItemCode del producto terminado.
      - Devolución de producción → SOLO contiene materias primas / componentes.

    Regla: si NINGUNA línea corresponde al producto terminado de la WO,
    asumimos devolución.
    """
    if not work_order:
        return False

    wo_production_item      = frappe.db.get_value("Work Order", work_order, "production_item")
    wo_production_item_code = frappe.db.get_value("Item", wo_production_item, "custom_itemcode")

    for linea in lineas_sap:
        item_sap = linea.get("ItemCode")
        item_erp = _resolver_item_erpnext(item_sap, company)

        if item_erp == wo_production_item:
            return False
        if item_sap and wo_production_item_code and item_sap == wo_production_item_code:
            return False

    return True



# ---------------------------------------------------------------------------
# Prceso para devoluciones especiales desde SAP
# ---------------------------------------------------------------------------

def _procesar_entrada_devolucion(lista_mapeo, lineas_sap, campos_head, campos_lineas,
                                 doctype, company, sap_id, work_order):
    """
    Procesa una devolución de producción (retorno de componentes al almacén).

    Estrategia:
      1. Crea un Stock Entry con tipo 'Return of Production' (Material Receipt).
      2. Los ítems entran (t_warehouse) al almacén indicado por SAP.
      3. Asigna Serial and Batch Bundle como Inward.
      4. Submit del Stock Entry.
      5. Actualiza consumed_qty en los required_items de la WO para reflejar
         que esas cantidades ya NO están consumidas.
    """
    if not work_order:
        _safe_log(
            f"No existe Work Order para devolución {sap_id}",
            f"Devolución {sap_id}: sin Work Order", sap_id=sap_id
        )
        return "error"

    items_stock_entry = []
    lineas_para_wo    = []   # (item_code, qty en stock_uom)

    for linea in lineas_sap:
        item_sap          = linea.get("ItemCode")
        uom_sap           = linea.get("UoMEntry")
        item_erp          = _resolver_item_erpnext(item_sap, company)
        almacen_erp       = _resolver_almacen_erpnext(linea.get("WarehouseCode"), company)
        uom_erpnext       = _resolver_item_uom(uom_sap, company)
        stock_uom         = frappe.db.get_value("Item", item_erp, "stock_uom") or uom_erpnext
        factor_conversion = _resolver_item_factor_conversion(uom_erpnext, stock_uom)
        qty_linea         = float(linea.get("Quantity", 0) or 0)

        if not item_erp or not almacen_erp:
            _safe_log(
                f"Línea {item_sap}: ítem o almacén sin resolver "
                f"(item={item_erp}, almacén={almacen_erp})",
                f"Devolución {sap_id}: línea inválida", sap_id=sap_id
            )
            continue

        # --- Mapeo personalizado de campos de línea ---
        item_row = {}
        for erp_field, sap_field in campos_lineas.items():
            valor = linea.get(sap_field)
            if valor is not None:
                item_row[erp_field] = _coerce_sap_value(valor, erp_field)

        has_batch = frappe.db.get_value("Item", item_erp, "has_batch_no")

        item_row.update({
            "item_code":         item_erp,
            "qty":               qty_linea,
            "uom":               uom_erpnext,
            "stock_uom":         stock_uom,
            "conversion_factor": factor_conversion,
            "t_warehouse":       almacen_erp,   # Material Receipt → solo t_warehouse
        })

        if has_batch:
            item_row["_has_batch"]  = True
            item_row["_batch_data"] = linea.get("BatchNumbers") or []

        items_stock_entry.append(item_row)

        lineas_para_wo.append({
            "item_code":      item_erp,
            "qty_stock_uom":  qty_linea * factor_conversion,
        })

    if not items_stock_entry:
        _safe_log("No se generó ninguna fila válida para la devolución.",
                  f"Devolución {sap_id}: sin ítems válidos", sap_id=sap_id)
        return "error"

    # --- Evitar duplicados ---
    existente = frappe.db.get_value(
        doctype,
        filters={"custom_docentry": sap_id, "company": company, "docstatus": 1},
        fieldname="name",
    )
    if existente:
        print(f"SE Return of Production {sap_id} ya existe ({existente}). Se omite.")
        return "omitido"

    dato_lista = _mapear_cabecera(lista_mapeo, campos_head)
    dato_lista.update({
        "doctype":           doctype,
        "company":           company,
        "stock_entry_type":  "Return of Production",
        "work_order":        work_order,
        "items":             items_stock_entry,
    })

    doc = frappe.get_doc(dato_lista)
    doc.flags.ignore_permissions = True
    doc.insert()

    # Material Receipt → todos los bundles son Inward
    _asignar_bundles_material_receipt(doc, items_stock_entry, company, sap_id)

    doc.reload()
    doc.flags.ignore_permissions = True
    doc.submit()
    frappe.db.commit()

    # --- Actualizar consumo en la WO (fuera de la transacción del SE) ---
    _actualizar_consumo_work_order(work_order, lineas_para_wo, sap_id)

    print(f"SE Return of Production {sap_id} creado y enviado. WO {work_order} actualizada.")
    return "procesado"


def _actualizar_consumo_work_order(work_order, lineas_para_wo, sap_id):
    """
    Resta las cantidades devueltas del consumed_qty de los required_items
    de la WO.

    Cambios clave respecto a la versión anterior:
      - Se usa row.db_update() en lugar de frappe.db.set_value(row.name),
        para evitar que un row.name vacío/duplicado pise filas equivocadas.
      - Se distribuye la devolución entre todas las filas que compartan
        item_code (respetando el consumed_qty de cada una), evitando doble
        resta cuando el BOM tiene el mismo componente en varias filas.
      - Se registra log detallado de cada fila tocada para diagnóstico.
    """
    try:
        wo_doc = frappe.get_doc("Work Order", work_order)

        # 1. Agrupar devoluciones por item_code
        devoluciones = {}
        for linea in lineas_para_wo:
            ic = linea["item_code"]
            devoluciones[ic] = devoluciones.get(ic, 0) + flt(linea["qty_stock_uom"])

        # 2. Agrupar filas de required_items por item_code
        filas_por_item = {}
        for row in wo_doc.required_items:
            filas_por_item.setdefault(row.item_code, []).append(row)
            print(f"[DIAG] idx={row.idx} name='{row.name}' "
                f"item={row.item_code} consumed={row.consumed_qty}")

        # 3. Aplicar devolución distribuyendo entre filas del mismo item_code
        log_detalle       = []
        total_actualizados = 0

        for item_code, qty_dev in devoluciones.items():
            filas = filas_por_item.get(item_code, [])
            if not filas:
                _safe_log(
                    f"Item {item_code} devuelto pero no existe en required_items "
                    f"de WO {work_order}",
                    f"Devolución {sap_id}: item no en WO", sap_id=sap_id
                )
                continue

            pendiente = flt(qty_dev)

            for row in filas:
                if pendiente <= 0:
                    break
                if not row.name:
                    ...
                    continue

                consumido_actual = flt(row.consumed_qty)
                if consumido_actual <= 0:
                    log_detalle.append(
                        f"  - {item_code} (row {row.idx}/{row.name}): "
                        f"consumed=0, se omite"
                    )
                    continue

                # --- Salvaguarda: devolución > consumed sugiere factor erróneo ---
                if pendiente > consumido_actual * 1.001:
                    _safe_log(
                        f"Item {item_code} (WO {work_order}): devolución pendiente="
                        f"{pendiente} excede consumed actual={consumido_actual}. "
                        f"Posible conversión de UOM incorrecta. Se clampea a consumed "
                        f"pero revisar UOM Conversion Factor "
                        f"(from_uom , to_uom=stock_uom del item).",
                        f"Devolución {sap_id}: posible factor UOM erróneo",
                        sap_id=sap_id
                    )

                a_restar    = min(consumido_actual, pendiente)
                nuevo_valor = consumido_actual - a_restar

                # Actualizar en memoria + BD usando el propio row
                row.consumed_qty = nuevo_valor
                row.db_update()

                pendiente        -= a_restar
                total_actualizados += 1

                log_detalle.append(
                    f"  - {item_code} (row {row.idx}/{row.name}): "
                    f"{consumido_actual} -> {nuevo_valor} (restado {a_restar})"
                )

            if pendiente > 0:
                _safe_log(
                    f"Item {item_code}: sobró devolución de {pendiente} sin aplicar "
                    f"(WO {work_order} no tenía suficiente consumed_qty)",
                    f"Devolución {sap_id}: devolución excedente", sap_id=sap_id
                )

        if total_actualizados:
            frappe.db.commit()
            print(f"WO {work_order}: {total_actualizados} línea(s) actualizadas "
                  f"tras devolución {sap_id}:")
            for l in log_detalle:
                print(l)

            # Justo al final de _actualizar_consumo_work_order, después del commit:
            wo_check = frappe.get_doc("Work Order", work_order)
            print(f"[DIAG] Post-commit consumed_qty WO {work_order}:")
            for row in wo_check.required_items:
                print(f"  idx={row.idx} name={row.name} item={row.item_code} "
                    f"consumed={row.consumed_qty}")

            # --- Verificación post-actualización ---
            # Releer de BD y comparar; si algo no persistió, se loguea
            for item_code in devoluciones:
                for row in filas_por_item.get(item_code, []):
                    if not row.name:
                        continue
                    valor_bd = frappe.db.get_value(
                        "Work Order Item", row.name, "consumed_qty"
                    )
                    if flt(valor_bd) != flt(row.consumed_qty):
                        _safe_log(
                            f"Discrepancia post-actualización row {row.name} "
                            f"(item {item_code}): esperado={row.consumed_qty} "
                            f"real={valor_bd}",
                            f"Devolución {sap_id}: valor no persistió",
                            sap_id=sap_id
                        )

    except Exception:
        _safe_log(
            f"Error actualizando consumo WO {work_order}:\n{traceback.format_exc()}",
            f"Devolución {sap_id}: error actualizar WO", sap_id=sap_id
        )
        frappe.db.rollback()

# ---------------------------------------------------------------------------
# Proceso secundario, Ingreso de producción
# ---------------------------------------------------------------------------


def _procesar_entrada_produccion(lista_mapeo, lineas_sap, campos_head, campos_lineas,
                                 doctype, company, sap_id):
    base_entry = None
    for linea in lineas_sap:
        if linea.get("BaseType") == 202 or linea.get("TreeType") == "iProductionTree":
            base_entry = linea.get("BaseEntry")
            break
    work_order = _get_work_order(base_entry, company)
    if not work_order:
        _safe_log(f"No existe Work Order para BaseEntry {base_entry} en {company}",
                  f"Recibo {sap_id}: sin Work Order", sap_id=sap_id)
        return "error"

    wo_doc = frappe.get_doc("Work Order", work_order)
    # if not wo_doc.bom_no:
    #     _safe_log(f"La Work Order {work_order} no tiene BOM asignado.",
    #               f"Recibo {sap_id}: WO sin BOM", sap_id=sap_id)
    #     return "error"

    items_stock_entry  = []
    qty_completada     = 0.0
    finished_marcados  = 0

    wo_production_item      = wo_doc.production_item
    wo_production_item_code = frappe.db.get_value(
        "Item", wo_production_item, "custom_itemcode")

    for linea in lineas_sap:
        item_sap    = linea.get("ItemCode")
        uom_sap     = linea.get("UoMEntry")
        item_erp    = _resolver_item_erpnext(item_sap, company)
        almacen_erp = _resolver_almacen_erpnext(linea.get("WarehouseCode"), company)
        uom_erpnext       = _resolver_item_uom(uom_sap, company)
        stock_uom         = frappe.db.get_value("Item", item_erp, "stock_uom") or uom_erpnext
        factor_conversion = _resolver_item_factor_conversion(uom_erpnext, stock_uom)
        qty_linea   = float(linea.get("Quantity", 0) or 0)

        es_finished_item = False
        if item_erp and wo_production_item:
            if item_erp == wo_production_item:
                es_finished_item = True
            elif item_sap and wo_production_item_code and item_sap == wo_production_item_code:
                es_finished_item = True
            elif _resolver_item_erpnext(wo_production_item, company) == item_erp:
                es_finished_item = True

        if not item_erp or not almacen_erp:
            _safe_log(f"Línea {item_sap}: ítem o almacén sin resolver "
                      f"(item={item_erp}, almacén={almacen_erp})",
                      f"Recibo {sap_id}: línea inválida", sap_id=sap_id)
            continue

        if es_finished_item:
            qty_completada    += qty_linea
            finished_marcados += 1

        # ---- 1. Mapeo personalizado (campos_lineas) ----
        item_row = {}
        for erp_field, sap_field in campos_lineas.items():
            valor = linea.get(sap_field)
            if valor is not None:
                item_row[erp_field] = _coerce_sap_value(valor, erp_field)

        has_batch = frappe.db.get_value("Item", item_erp, "has_batch_no")

        item_row.update({
            "item_code":         item_erp,
            "qty":               qty_linea,
            "uom":               uom_erpnext,
            "stock_uom":         stock_uom,
            "conversion_factor": factor_conversion,
            "is_finished_item":  1 if es_finished_item else 0,
        })
        if es_finished_item:
            item_row["t_warehouse"] = almacen_erp
        else:
            item_row["s_warehouse"] = almacen_erp

        if has_batch:
            item_row["_has_batch"]  = True
            item_row["_batch_data"] = linea.get("BatchNumbers") or []

        items_stock_entry.append(item_row)

    # Fallback fg_completed_qty (igual que tu código actual)
    if qty_completada == 0:
        qty_wo = flt(wo_doc.qty)
        if qty_wo > 0:
            qty_completada = qty_wo
        if qty_completada == 0:
            qty_head = flt(lista_mapeo.get("Quantity"))
            if qty_head > 0:
                qty_completada = qty_head
        if qty_completada > 0 and finished_marcados == 0:
            for row in items_stock_entry:
                if not row.get("is_finished_item") and row.get("s_warehouse"):
                    row["t_warehouse"] = row.pop("s_warehouse")
                    row["is_finished_item"] = 1
                    finished_marcados = 1
                    break

    if qty_completada == 0:
        _safe_log(f"No se pudo determinar fg_completed_qty para recibo {sap_id}",
                  f"Recibo {sap_id}: fg_completed_qty indeterminado", sap_id=sap_id)
        return "error"

    dato_lista = _mapear_cabecera(lista_mapeo, campos_head)
    dato_lista.update({
        "doctype":                 doctype,
        "company":                 company,
        "stock_entry_type":        "Manufacture",
        "work_order":              work_order,
        "bom_no":                  wo_doc.bom_no,
        "fg_completed_qty":        qty_completada,
        "items":                   items_stock_entry,
        "from_bom":                1,
        "use_multi_level_bom":     1,
    })

    existente = frappe.db.get_value(
        doctype,
        filters={"custom_docentry": sap_id, "company": company, "docstatus": 1},
        fieldname="name",
    )
    if existente:
        print(f"SE Manufacture {sap_id} ya existe ({existente}). Se omite.")
        return "omitido"

    doc = frappe.get_doc(dato_lista)
    doc.flags.ignore_permissions = True
    doc.insert()

    _asignar_bundles(doc, items_stock_entry, company, sap_id)  # igual que hoy

    doc.reload()
    doc.flags.ignore_permissions = True
    if not flt(doc.fg_completed_qty):
        doc.fg_completed_qty = qty_completada
        doc.db_update()
    doc.submit()
    frappe.db.commit()
    print(f"SE Manufacture {sap_id} creado y enviado a SAP.")
    return "procesado"



# ---------------------------------------------------------------------------
# Proceso secundario ajuste de inventario, hace una entrada de inventario 
# ---------------------------------------------------------------------------

def _procesar_entrada_ajuste(lista_mapeo, lineas_sap, campos_head, campos_lineas,
                             doctype, company, sap_id):
    items_stock_entry = []

    for linea in lineas_sap:
        item_sap    = linea.get("ItemCode")
        uom_sap     = linea.get("UoMEntry")
        item_erp    = _resolver_item_erpnext(item_sap, company)
        almacen_erp = _resolver_almacen_erpnext(linea.get("WarehouseCode"), company)
        uom_erpnext       = _resolver_item_uom(uom_sap, company)
        stock_uom         = frappe.db.get_value("Item", item_erp, "stock_uom") or uom_erpnext
        factor_conversion = _resolver_item_factor_conversion(uom_erpnext, stock_uom)
        qty_linea   = float(linea.get("Quantity", 0) or 0)

        print(f"Codigo encontrado: {item_erp} --- UOM: {uom_erpnext}")
        print(f"Factor de conversion: {factor_conversion} ")

        if not item_erp or not almacen_erp:
            _safe_log(f"Línea {item_sap}: ítem o almacén sin resolver "
                      f"(item={item_erp}, almacén={almacen_erp})",
                      f"Recibo {sap_id}: línea inválida", sap_id=sap_id)
            continue

        # ---- 1. Mapeo personalizado (campos_lineas) ----
        item_row = {}
        for erp_field, sap_field in campos_lineas.items():
            valor = linea.get(sap_field)
            if valor is not None:
                item_row[erp_field] = _coerce_sap_value(valor, erp_field)

        has_batch = frappe.db.get_value("Item", item_erp, "has_batch_no")

        item_row.update({
            "item_code":         item_erp,
            "qty":               qty_linea,
            "uom":               uom_erpnext,
            "stock_uom":         stock_uom,
            "conversion_factor": factor_conversion,
            "t_warehouse":       almacen_erp,   # Material Receipt = destino
        })
        if has_batch:
            item_row["_has_batch"]  = True
            item_row["_batch_data"] = linea.get("BatchNumbers") or []

        items_stock_entry.append(item_row)

    #print(f"Datos: {json.dumps(items_stock_entry, indent=2)}")

    if not items_stock_entry:
        _safe_log("No se generó ninguna fila válida para el ajuste.",
                  f"Recibo {sap_id}: sin ítems válidos", sap_id=sap_id)
        return "error"

    dato_lista = _mapear_cabecera(lista_mapeo, campos_head)
    dato_lista.update({
        "doctype":           doctype,
        "company":           company,
        "stock_entry_type":  "Material Receipt",
        "items":             items_stock_entry,
    })

    #print(f"Datos: {json.dumps(dato_lista, indent=2)}")

    existente = frappe.db.get_value(
        doctype,
        filters={"custom_docentry": sap_id, "company": company, "docstatus": 1},
        fieldname="name",
    )
    if existente:
        print(f"SE Material Receipt {sap_id} ya existe ({existente}). Se omite.")
        return "omitido"

    doc = frappe.get_doc(dato_lista)
    doc.flags.ignore_permissions = True
    doc.insert()

    _asignar_bundles_material_receipt(doc, items_stock_entry, company, sap_id)

    doc.reload()
    doc.flags.ignore_permissions = True
    doc.submit()
    frappe.db.commit()
    print(f"SE Material Receipt {sap_id} creado y enviado a SAP.")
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
                _safe_log(json.dumps(lista_mapeo, indent=2, default=str),
                          "Recibo producción sin DocEntry SAP")
                errores += 1
                continue

            recibo_produccion = frappe.get_value(
                doctype,
                filters={
                    "company": company,
                    "custom_docentry" : sap_id,
                    "docstatus": 1
                },
                fieldname="name"
            )

            if recibo_produccion:
                print(f"El recibo de producción o ajuste ya existe folio: {recibo_produccion} -- DocnEntry: {sap_id} - DocNum: {sap_docnum}")
                continue

            # 1. Líneas del listado
            lineas_sap = lista_mapeo.get("DocumentLines") or []
            if not lineas_sap:
                _safe_log(json.dumps(lista_mapeo, indent=2, default=str),
                          f"Recibo {sap_id}: sin líneas", sap_id=sap_id)
                errores += 1
                continue

            # 2. Fetch por DocEntry si hay ítems con lote (aplica a ambos tipos)
            if _requiere_batch(lineas_sap, company):
                try:
                    payload = _obtener_documento_completo_sap(sap_id, company)
                    lineas_full = payload.get("DocumentLines") or []
                    if lineas_full:
                        lineas_sap = lineas_full
                except Exception:
                    _safe_log(f"Falló el fetch completo de SAP:\n{traceback.format_exc()}",
                              f"Recibo {sap_id}: fetch completo falló", sap_id=sap_id)
                    errores += 1
                    continue

            # 3. Dispatcher por tipo de entrada
            if _es_entrada_produccion(lineas_sap):
                work_order = _obtener_work_order_de_lineas(lineas_sap, company)

                if work_order and _es_devolucion_produccion(lineas_sap, company, work_order):
                    resultado = _procesar_entrada_devolucion(
                        lista_mapeo, lineas_sap, campos_head, campos_lineas,
                        doctype, company, sap_id, work_order,
                    )
                else:
                    resultado = _procesar_entrada_produccion(
                        lista_mapeo, lineas_sap, campos_head, campos_lineas,
                        doctype, company, sap_id,
                    )
            else:
                resultado = _procesar_entrada_ajuste(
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
            _safe_log(f"Error procesando recibo {sap_id} - Docnum: {sap_docnum}:\n\n{traceback.format_exc()}",
                      f"Error Recibo o entrada Docentry {sap_id} - Docnum: {sap_docnum}", sap_id=sap_id)
            errores += 1
            continue

    return {
        "procesados": procesados,
        "errores":    errores,
        "omitidos":   omitidos,
        "total":      len(registros_sap),
    }

