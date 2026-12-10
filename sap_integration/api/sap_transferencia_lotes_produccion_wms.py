import frappe
import json
import traceback
from collections import defaultdict
from frappe.utils import get_datetime, getdate, today, nowdate, add_days, flt
from sap_integration.utils.procesar_empresa_individual import procesar_empresa_individual
from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry
from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict


# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------
TIPOS_VALIDOS         = {"TRPROD", "PRODRETT"}
UBICACION_PRODUCCION  = "PRODUCTION"

USAR_BUNDLES_MANUALES = True


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
@frappe.whitelist()
def sincronizar_transferencia_lotes_produccion_wms(docname=None):
    doctype_logs   = "Sincronizacion Nota de Entrega SAP"
    doctype_target = "Stock Entry"
    doctype_mapeo  = "Mapeo lotes produccion WMS LISA"
    key_sap        = "DocEntry"
    key_erpnext    = "custom_docentry"

    campos_delta = {
        "create_date": "DateTimeTransaction",
        "create_time": "Tiempo",
        "update_date": "DateTimeTransaction",
        "update_time": "Tiempo",
    }

    config = frappe.get_doc(doctype_mapeo, docname)
    resultados = []

    for empresa in config.company_detalle:
        resultado = procesar_empresa_individual(
            config, empresa, docname, procesar_datos,
            doctype_logs, doctype_target, doctype_mapeo,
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
# Helpers generales
# ---------------------------------------------------------------------------

_original_validate_no_excess_transfer = StockEntry._validate_no_excess_transfer

def _custom_validate_no_excess_transfer(self):
    if getattr(self, "custom_docentry", None):
        return
    return _original_validate_no_excess_transfer(self)

StockEntry._validate_no_excess_transfer = _custom_validate_no_excess_transfer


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


def _safe_log(message, title, sap_id=None):
    try:
        safe_title = (title or f"Sync MTF {sap_id or ''}").strip()[:140]
        frappe.log_error(message=message, title=safe_title)
    except Exception as log_exc:
        print(f"[_safe_log FALLÓ] title='{safe_title}': {log_exc}")
        print(f"[_safe_log mensaje] {message}")


def _get_work_order(base_entry, company):
    if not base_entry:
        return None
    return frappe.db.get_value(
        "Work Order",
        filters={"custom_docentry": base_entry, "company": company},
        fieldname="name",
    )


def _get_wip_warehouse(work_order):
    if isinstance(work_order, str):
        wo_doc = frappe.get_doc("Work Order", work_order)
    else:
        wo_doc = work_order

    wip_wh = wo_doc.get("wip_warehouse")
    print(f"Work Order {wo_doc.name} → WIP Warehouse: {wip_wh}")

    if not wip_wh:
        frappe.throw(
            f"""
            La Work Order {wo_doc.name} no tiene configurado
            un almacén WIP (wip_warehouse).

            No se puede validar la devolución de materiales.
            """
        )

    return wip_wh


def _get_source_wh_from_wo(wo_doc, item_code):
    for it in wo_doc.required_items:
        if it.item_code == item_code:
            if it.source_warehouse:
                return it.source_warehouse
            break
    return frappe.db.get_value(
        "Item Default",
        {"parent": item_code, "company": wo_doc.company},
        "default_warehouse",
    )


def _actualizar_disponibilidad_work_order(work_order):
    if not work_order:
        return

    wo_doc = frappe.get_doc("Work Order", work_order)
    wo_doc.set_available_qty()

    bom_items = {}
    if wo_doc.bom_no:
        bom_items = get_bom_items_as_dict(
            bom=wo_doc.bom_no,
            company=wo_doc.company,
            qty=wo_doc.qty,
            fetch_exploded=wo_doc.use_multi_level_bom,
        )

    for row in wo_doc.required_items:
        rate = flt(row.rate)
        if not rate:
            bom_item = bom_items.get(row.item_code)
            if bom_item:
                rate = flt(bom_item.rate)

        amount = flt(rate * flt(row.required_qty), row.precision("amount"))

        frappe.db.set_value(
            "Work Order Item",
            row.name,
            {
                "available_qty_at_source_warehouse": flt(row.available_qty_at_source_warehouse),
                "available_qty_at_wip_warehouse":    flt(row.available_qty_at_wip_warehouse),
                "rate":   rate,
                "amount": amount,
            },
            update_modified=False,
        )


# ---------------------------------------------------------------------------
# Idempotencia
# ---------------------------------------------------------------------------
def _ids_ya_procesados(ids):
    if not ids:
        return set()
    return set(frappe.get_all(
        "SAP Transaction Log Sync",
        filters={"id_transaction_log": ["in", list(ids)], "status": "Procesado"},
        pluck="id_transaction_log",
    ))


def _registrar_ids_procesados(records, doc_entry, se_por_tipo, company,
                              status="Procesado", error=None):
    """
    Registra cada IDTransactionLog en el DocType de tracking.

    records:      lista de dicts crudos de SAP (con IDTransactionLog,
                  InternIDProduct, BatchNumber, TransactionType, DeltaQty).
    se_por_tipo:  dict { "TRPROD": "SE-0001", "PRODRETT": "SE-0002" }.
                  Puede venir vacío o parcial.
    """
    # Cache para no resolver el mismo item dos veces en la misma corrida
    item_cache = {}

    for r in records:
        id_log = r.get("IDTransactionLog")
        if not id_log:
            continue

        if frappe.db.exists("SAP Transaction Log Sync",
                            {"id_transaction_log": id_log}):
            continue

        tipo        = (r.get("TransactionType") or "").strip() or None
        item_sap    = r.get("InternIDProduct")
        batch_sap   = r.get("BatchNumber")

        if item_sap not in item_cache:
            item_cache[item_sap] = _resolver_item_erpnext(item_sap, company)
        item_code = item_cache.get(item_sap)

        frappe.get_doc({
            "doctype":            "SAP Transaction Log Sync",
            "id_transaction_log": id_log,
            "doc_entry_sap":      doc_entry,
            "transaction_type":   tipo,                 # "TRPROD" o "PRODRETT"
            "item_code":          item_code or "",
            "item_code_sap":      item_sap or "",
            "batch":              batch_sap or "",
            "qty":                flt(r.get("DeltaQty")),
            "stock_entry":        se_por_tipo.get(tipo) or "",
            "status":             status,
            "error":              error,
            "synced_on":          frappe.utils.now(),
        }).insert(ignore_permissions=True)


def _get_qty_pendiente_transferencia(wo_doc):
    wo_doc.reload()
    wo_doc.set_available_qty()

    qty_produccion   = flt(wo_doc.qty)
    qty_transferida  = flt(wo_doc.material_transferred_for_manufacturing)

    qty_en_borrador = flt(frappe.db.sql(
        """
        SELECT COALESCE(SUM(fg_completed_qty), 0)
        FROM `tabStock Entry`
        WHERE work_order = %s
          AND purpose = 'Material Transfer for Manufacture'
          AND docstatus = 0
          AND IFNULL(is_return, 0) = 0
        """,
        (wo_doc.name,),
        as_list=True,
    )[0][0])

    precision = wo_doc.precision("qty")
    qty_pendiente = flt(qty_produccion - qty_transferida - qty_en_borrador, precision)
    return max(qty_pendiente, 0)


# ---------------------------------------------------------------------------
# NUEVO: constructor de filas por tipo (sin netear)
# ---------------------------------------------------------------------------
def _build_filas(records, company, wo_doc, wip_wh, doc_entry, tipo):
    """
    Agrupa los registros de un solo TransactionType y arma filas
    por (item_code, source_wh), acumulando cantidades absolutas
    y lotes. NO netea contra el otro tipo.
    """
    if not records:
        return []

    agregado = defaultdict(float)
    for r in records:
        key = (r["InternIDProduct"], r["BatchNumber"])
        agregado[key] += flt(r["DeltaQty"])

    filas_map = {}

    for (item_sap, batch), qty in agregado.items():
        if abs(qty) < 1e-9:
            continue

        item_code = _resolver_item_erpnext(item_sap, company)
        if not item_code:
            _safe_log(
                f"Item SAP {item_sap} no mapeado en {company}",
                f"Item {item_sap}", doc_entry,
            )
            continue

        source_wh = _get_source_wh_from_wo(wo_doc, item_code)
        if not source_wh:
            _safe_log(
                f"Work Order {wo_doc.name} sin source_warehouse "
                f"para {item_code}. Se omite {batch} ({qty}).",
                f"Source WH faltante {item_code}", doc_entry,
            )
            continue

        batch_erp = obtener_o_crear_batch(item_code, None, batch)
        if not batch_erp:
            _safe_log(
                f"No se pudo resolver/crear batch '{batch}' para {item_code}",
                f"Batch {batch}", doc_entry,
            )
            continue

        # Validación de stock WIP solo aplica a devoluciones. En el flujo
        # nuevo el MTF se crea antes, así que el stock disponible al
        # construir esta lista todavía NO incluye lo que va a entrar.
        # Por eso la dejamos desactivada igual que en el código original.
        if tipo == "PRODRETT":
            stock_wip = flt(frappe.db.sql(
                """
                SELECT COALESCE(SUM(actual_qty), 0)
                FROM `tabStock Ledger Entry`
                WHERE item_code=%s
                  AND warehouse=%s
                  AND batch_no=%s
                  AND is_cancelled=0
                """,
                (item_code, wip_wh, batch_erp),
                as_list=True,
            )[0][0]) or 0.0

            # if stock_wip < abs(qty):
            #     _safe_log(
            #         message=(
            #             f"Devolución de {abs(qty)} de {item_code}/{batch} "
            #             f"excede stock WIP ({stock_wip}). Se omite."
            #         ),
            #         title=f"Devolución insuficiente {item_code}",
            #         sap_id=doc_entry,
            #     )
            #     continue

        qty_abs = abs(qty)
        key_fila = (item_code, source_wh)

        if key_fila not in filas_map:
            filas_map[key_fila] = {
                "item_code": item_code,
                "source_wh": source_wh,
                "qty": 0.0,
                "batches": [],
            }

        filas_map[key_fila]["qty"] += qty_abs
        filas_map[key_fila]["batches"].append({
            "BatchNumber": batch,
            "Quantity":    qty_abs,
        })

    return list(filas_map.values())


# ---------------------------------------------------------------------------
# Procesamiento por WO
# ---------------------------------------------------------------------------
def _procesar_wo_mtf(doc_entry, records, company):

    # ---------- 1. Idempotencia ----------
    print(f"Procesando DocEntrySAP {doc_entry} con {len(records)} registros.")
    ids_all    = [r["IDTransactionLog"] for r in records]
    ya_vistos  = _ids_ya_procesados(ids_all)
    pendientes = [r for r in records if r["IDTransactionLog"] not in ya_vistos]

    if not pendientes:
        print(f"Todos los registros de DocEntrySAP {doc_entry} ya fueron procesados. "
              f"Se omiten {len(records)} registros.")
        return {"procesados": 0, "omitidos": len(records)}

    # ---------- 2. Work Order ----------
    work_order = _get_work_order(doc_entry, company)
    if not work_order:
        raise ValueError(
            f"No existe Work Order con custom_docentry={doc_entry} en {company}"
        )
    wo_doc = frappe.get_doc("Work Order", work_order)

    # ---------- 3. WIP warehouse ----------
    wip_wh = _get_wip_warehouse(work_order)
    if not wip_wh:
        raise ValueError(
            f"Work Order {work_order} sin WIP warehouse configurado en {company}"
        )

    # ---------- 4-5. Separar por tipo SIN netear ----------
    # >>> CAMBIO: en lugar de netear TRPROD y PRODRETT en una sola lista,
    # construimos dos listas independientes para dejar trazabilidad.
    trprod_recs   = [r for r in pendientes if r.get("TransactionType") == "TRPROD"]
    prodrett_recs = [r for r in pendientes if r.get("TransactionType") == "PRODRETT"]

    filas_entrada = _build_filas(trprod_recs,   company, wo_doc, wip_wh, doc_entry, "TRPROD")
    filas_salida  = _build_filas(prodrett_recs, company, wo_doc, wip_wh, doc_entry, "PRODRETT")

    # ---------- 6. Crear SEs (MTF primero, devolución después) ----------
    se_creados = []
    se_por_tipo = {}
    print(f"DocEntrySAP {doc_entry}: {len(filas_entrada)} filas de entrada, "
          f"{len(filas_salida)} filas de salida.")

    if filas_entrada:
        nombre = _crear_se_mtf(work_order, wo_doc, company, wip_wh,
                               filas_entrada, doc_entry)
        se_creados.append(nombre)
        se_por_tipo["TRPROD"] = nombre

    if filas_salida:
        nombre = _crear_se_devolucion(company, wip_wh, filas_salida,
                                      doc_entry, work_order=work_order)
        se_creados.append(nombre)
        se_por_tipo["PRODRETT"] = nombre

    # ---------- 7. Registrar IDs y commit final ----------
    _registrar_ids_procesados(records, doc_entry, se_por_tipo, company)
    frappe.db.commit()

    return {"procesados": len(se_creados), "omitidos": len(ya_vistos)}


# ---------------------------------------------------------------------------
# Creación de Stock Entries
# ---------------------------------------------------------------------------
def _crear_se_mtf(work_order, wo_doc, company, wip_wh, filas, sap_id):
    """Stock Entry: Material Transfer for Manufacture."""

    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = "Material Transfer for Manufacture"

    if hasattr(se, "purpose"):
        se.purpose = "Material Transfer for Manufacture"

    se.company          = company
    se.work_order       = work_order
    se.bom_no           = wo_doc.bom_no
    se.from_bom         = 1
    se.use_multi_level_bom = 1
    se.custom_docentry  = sap_id

    qty_pendiente = _get_qty_pendiente_transferencia(wo_doc)
    if qty_pendiente <= 0:
        frappe.throw(
            f"""
            La Work Order {work_order} ya tiene transferida
            toda su cantidad para producción.

            Cantidad para producción: {wo_doc.qty}
            Material transferido: {wo_doc.material_transferred_for_manufacturing}
            Cantidad pendiente: {qty_pendiente}
            """
        )

    se.fg_completed_qty = qty_pendiente

    items_stock_entry = []

    for f in filas:
        stock_uom = frappe.db.get_value("Item", f["item_code"], "stock_uom")

        row = {
            "item_code":              f["item_code"],
            "qty":                    f["qty"],
            "uom":                    stock_uom,
            "stock_uom":              stock_uom,
            "conversion_factor":      1,
            "s_warehouse":            f["source_wh"],
            "t_warehouse":            wip_wh,
            "use_serial_batch_fields": 0,
        }

        if frappe.db.has_column("Stock Entry Detail", "for_quantity"):
            row["for_quantity"] = f["qty"]

        se.append("items", row)

        items_stock_entry.append({
            "item_code":    f["item_code"],
            "s_warehouse":  f["source_wh"],
            "t_warehouse":  wip_wh,
            "_has_batch":   frappe.db.get_value("Item", f["item_code"], "has_batch_no"),
            "_batch_data":  f["batches"],
        })

    se.flags.ignore_permissions = True
    frappe.flags.ignore_excess_transfer = True

    se.insert()

    if USAR_BUNDLES_MANUALES:
        _asignar_bundles_mtf(se, items_stock_entry, company, sap_id)
        se.reload()

    se.flags.ignore_permissions = True
    se.submit()

    _actualizar_disponibilidad_work_order(work_order)

    # >>> CAMBIO: commit eliminado aquí. Se hace una sola vez en _procesar_wo_mtf.
    print(f"Traslado de materiales a producción creado con éxito: {se.name}")
    return se.name


def _crear_se_devolucion(company, wip_wh, filas, sap_id, work_order=None):
    """Stock Entry: Material Transfer (WIP → source)."""
    print(f"Creando SE de devolución (WIP → source) para {len(filas)} ítems.")

    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = "Material Transfer for Manufacture"

    if hasattr(se, "purpose"):
        se.purpose = "Material Transfer for Manufacture"

    se.company             = company
    se.custom_docentry     = sap_id
    se.work_order          = work_order
    se.is_return           = 1
    se.from_bom            = 1
    se.use_multi_level_bom = 1

    items_stock_entry = []

    for f in filas:
        stock_uom = frappe.db.get_value("Item", f["item_code"], "stock_uom")

        se.append("items", {
            "item_code":              f["item_code"],
            "qty":                    f["qty"],
            "uom":                    stock_uom,
            "stock_uom":              stock_uom,
            "conversion_factor":      1,
            "s_warehouse":            wip_wh,
            "t_warehouse":            f["source_wh"],
            "use_serial_batch_fields": 0,
        })

        items_stock_entry.append({
            "item_code":    f["item_code"],
            "s_warehouse":  wip_wh,
            "t_warehouse":  f["source_wh"],
            "_has_batch":   frappe.db.get_value("Item", f["item_code"], "has_batch_no"),
            "_batch_data":  f["batches"],
        })

    se.flags.ignore_permissions = True
    se.insert()

    if USAR_BUNDLES_MANUALES:
        _asignar_bundles_mtf(se, items_stock_entry, company, sap_id)
        se.reload()

    se.flags.ignore_permissions = True
    se.submit()

    _actualizar_disponibilidad_work_order(work_order)
    print(f"Devolución de materiales a almacén fuente creada con éxito: {se.name}")
    return se.name


# ---------------------------------------------------------------------------
# Bundles manuales
# ---------------------------------------------------------------------------
def _asignar_bundles_mtf(doc, items_stock_entry, company, sap_id):
    if not items_stock_entry:
        return

    batch_lookup = {}
    for row in items_stock_entry:
        if not row.get("_has_batch"):
            continue
        key = (row["item_code"], row["s_warehouse"], row["t_warehouse"])
        batch_lookup[key] = row["_batch_data"]

    for item_row in doc.items:
        item_has_batch = frappe.db.get_value("Item", item_row.item_code, "has_batch_no")
        if not item_has_batch:
            continue

        key = (item_row.item_code, item_row.s_warehouse, item_row.t_warehouse)
        batch_data = batch_lookup.get(key)

        if not batch_data:
            frappe.throw(
                f"No se encontraron lotes para {item_row.item_code} (WO {sap_id})."
            )

        total_lotes = sum(flt(x["Quantity"]) for x in batch_data)
        if abs(total_lotes - flt(item_row.qty)) > 0.000001:
            frappe.throw(
                f"Cantidad de lotes incorrecta para {item_row.item_code}. "
                f"Línea: {item_row.qty}, Bundles: {total_lotes}"
            )

        bundle_name = crear_paquete_de_lotes(
            item_code=item_row.item_code,
            warehouse=item_row.s_warehouse,
            lotes_sap=batch_data,
            voucher_type="Stock Entry",
            voucher_no=doc.name,
            voucher_detail_no=item_row.name,
            company=company,
            type_of_transaction="Outward",
        )

        if bundle_name:
            item_row.serial_and_batch_bundle = bundle_name
            item_row.db_update()
        else:
            frappe.throw(
                f"No se pudo crear el Serial and Batch Bundle para {item_row.item_code}."
            )


def crear_paquete_de_lotes(item_code, warehouse, lotes_sap,
                           voucher_type, voucher_no, voucher_detail_no,
                           company, type_of_transaction):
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

    for lote in lotes_sap:
        sap_batch_number = lote.get("BatchNumber")
        if not sap_batch_number:
            _safe_log(
                message=json.dumps(lote, indent=2, default=str),
                title=f"Bundle {item_code}: lote sin BatchNumber",
            )
            continue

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
            "qty":       lote.get("Quantity"),
            "warehouse": warehouse,
        })

    bundle.insert(ignore_permissions=True)
    return bundle.name


# ---------------------------------------------------------------------------
# Creación de Batch
# ---------------------------------------------------------------------------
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
# Proceso principal
# ---------------------------------------------------------------------------
def procesar_datos(registros_sap, mapeo_lista, doctype, company, debug_messages):
    procesados = errores = omitidos = 0
    linea = 0

    por_wo = defaultdict(list)
    for r in registros_sap:
        linea += 1
        # >>> CAMBIO: antes era 'and'; con 'and' solo descartaba si AMBAS
        # condiciones fallaban. Debe ser 'or' para descartar si cualquiera
        # no cumple.
        if r.get("TransactionType") not in TIPOS_VALIDOS or r.get("Location") != UBICACION_PRODUCCION:
            continue

        por_wo[r.get("DocEntrySAP")].append(r)
        print(f" linea {linea} -- Procesando registro SAP {r.get('InternIDProduct')} → "
              f"Batch {r.get('BatchNumber')} (DeltaQty {r.get('DeltaQty')}) "
              f"---- (TransactionType {r.get('TransactionType')}) "
              f"---- (Location {r.get('Location')})")

    if not por_wo:
        return {"procesados": 0, "errores": 0,
                "omitidos": len(registros_sap), "total": len(registros_sap)}

    for doc_entry, records in por_wo.items():
        try:
            res = _procesar_wo_mtf(doc_entry, records, company)
            procesados += res["procesados"]
            omitidos   += res["omitidos"]
        except Exception:
            errores += 1
            _safe_log(
                message=f"Error procesando WO {doc_entry}:\n\n{traceback.format_exc()}",
                title=f"Sync MTF WO {doc_entry}",
                sap_id=doc_entry,
            )
            try:
                frappe.db.rollback()
            except Exception:
                pass

    return {
        "procesados": procesados,
        "errores":    errores,
        "omitidos":   omitidos,
        "total":      len(registros_sap),
    }