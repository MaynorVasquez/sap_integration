# tu_app/stock_entry_hooks.py
import frappe
import json
import traceback
from collections import defaultdict
from frappe.utils import get_datetime, getdate, today, nowdate, add_days,flt
#from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry


# ── Ítems que NO deben incluirse en el SE de consumo ────────────────
# Útil para familias (Mano de Obra, Gastos, Servicios) que en SAP no
# manejan lotes pero en ERPNext quedaron con has_batch_no=1.
# Se pueden comentar/quitar cuando ya no se necesiten para pruebas.
SKIP_BATCH_ITEM_PREFIXES = (
    "YAESTA - MO",   # Mano de Obra
    #"YAESTA - GF",   # Gastos de Fabricación 
)

# Exclusiones puntuales por item_code exacto (opcional)
SKIP_BATCH_ITEM_CODES = set()

# Alternativa/complemento: omitir por almacén de origen (BODEGUITA
# PRODUCCION suele ser donde viven MO/GF en tu data)
SKIP_BATCH_WAREHOUSES = (
    #"BODEGUITA PRODUCCION - YAESTA",
)


def _debe_omitir_consumo(item_code, warehouse):
    """True si el ítem NO debe incluirse en el SE de consumo por config."""
    if item_code in SKIP_BATCH_ITEM_CODES:
        return True
    if any(item_code.startswith(p) for p in SKIP_BATCH_ITEM_PREFIXES):
        return True
    if warehouse and warehouse in SKIP_BATCH_WAREHOUSES:
        return True
    return False

def _safe_log(message, title, sap_id=None):
    try:
        safe_title = (title or f"Sync SE {sap_id or ''}").strip()[:140]
        #frappe.log_error(message=message, title=safe_title)
        print(f"Mensaje logueado: '{message}' (title='{safe_title}') ")
    except Exception as log_exc:
        print(f"[_safe_log FALLÓ] title='{safe_title}': {log_exc}")
        print(f"[_safe_log mensaje] {message}")


def crear_consumo_desde_manufactura(doc, method=None):
    if doc.purpose != "Manufacture" or not doc.work_order:
        return

    wo = frappe.get_doc("Work Order", doc.work_order)
    qty_producida = flt(doc.fg_completed_qty)
    if qty_producida <= 0:
        return

    factor = qty_producida / flt(wo.qty)

    # ── 1. Mapa de lotes desde custom_listado_de_lotes ────────────────
    # Agrupamos por (item_code, batch_number) porque un mismo lote puede
    # venir en varias filas (ej: ME00374 / 230926 aparece 2 veces con
    # 170500 y 2343). Las sumamos para no duplicar entradas en el bundle.
    lot_map = defaultdict(lambda: defaultdict(lambda: {
        "Quantity": 0.0, "warehouse": None, "ExpiryDate": None,
    }))
    for lote in wo.get("custom_listado_de_lotes") or []:
        d = lot_map[lote.itemcode][lote.batchnumber]
        d["Quantity"] += flt(lote.qtypicked)
        if lote.get("source_warehouse"):
            d["warehouse"] = lote["source_warehouse"]
        # Si tu tabla tiene expiry_date, agrégalo aquí:
        # d["ExpiryDate"] = lote.get("expiry_date")

    # ── 2. Crear el Stock Entry en draft (sin lotes aún) ──────────────
    se_dict = make_stock_entry(wo.name, "Material Consumption for Manufacture", qty_producida)

    # make_stock_entry devuelve frappe._dict → convertirlo a Document
    se = frappe.get_doc(se_dict)
    se.set("items", [])

    items_stock_entry = []

    # ── 3. Iterar required_items y armar líneas proporcionales ────────
    for req_item in wo.required_items:
        item_code      = req_item.item_code
        item_has_batch = frappe.db.get_value("Item", item_code, "has_batch_no")
        source_wh      = req_item.source_warehouse or wo.source_warehouse
        total_qty      = flt(flt(req_item.required_qty) * factor, 2)

        if total_qty <= 0:
            continue

        if _debe_omitir_consumo(item_code, source_wh):
            _safe_log(
                message=f"Omitido del consumo: {item_code} | qty={total_qty} | wh={source_wh}",
                title="MCFM skip",
            )
            continue

        lotes_dict = lot_map.get(item_code, {})

        if item_has_batch:
            if not lotes_dict:
                frappe.throw(
                    f"El ítem {item_code} requiere lote pero no hay lotes "
                    f"en custom_listado_de_lotes de la WO {wo.name}"
                )

            # 3a. Calcular proporcional por lote
            lotes_prop = []
            print(f"Procesando {len(lotes_dict)} lotes para {item_code} (total_qty={total_qty})")
            for batch_number, data in lotes_dict.items():
                lotes_prop.append({
                    "BatchNumber": batch_number,
                    "Quantity":    flt(flt(data["Quantity"]) * factor, 2),
                    "warehouse":   data.get("warehouse") or source_wh,
                    "ExpiryDate":  data["ExpiryDate"],
                })

            # 3b. Ajuste de residual en el último lote para cuadrar
            #     exactamente con total_qty (evita diferencias por redondeo)
            print(f"Sumando cantidades de lotes para {item_code}: {[l['Quantity'] for l in lotes_prop]}")
            suma = sum(l["Quantity"] for l in lotes_prop)
            diff = flt(total_qty - suma, 2)
            if diff and lotes_prop:
                lotes_prop[-1]["Quantity"] = flt(lotes_prop[-1]["Quantity"] + diff, 2)

            # 3c. Agrupar por almacén (usualmente uno, pero por seguridad)
            by_wh = defaultdict(list)
            for l in lotes_prop:
                if l["Quantity"] > 0:
                    by_wh[l["warehouse"]].append(l)

            for wh, grupo in by_wh.items():
                row_qty = flt(sum(l["Quantity"] for l in grupo), 2)
                se.append("items", {
                    "item_code":   item_code,
                    "s_warehouse": wh,
                    "qty":         row_qty,
                    "uom":         req_item.stock_uom,
                    "conversion_factor": 1.0,
                    "use_serial_batch_fields": 0,  # ← fuerza el uso de bundle
                })
                items_stock_entry.append({
                    "_has_batch":  True,
                    "item_code":   item_code,
                    "s_warehouse": wh,
                    "_batch_data": grupo,  # ← estructura exacta que espera crear_paquete_de_lotes
                })

        else:
            # Ítems sin lote (MO, GF, servicios, etc.)
            se.append("items", {
                "item_code":   item_code,
                "s_warehouse": req_item.source_warehouse or wo.source_warehouse,
                "qty":         total_qty,
                "uom":         req_item.stock_uom,
                "conversion_factor": 1.0,
            })

    if not se.items:
        frappe.msgprint(f"Sin líneas de consumo para WO {wo.name}", alert=True)
        return

    # ── 4. Insert → asignar bundles → submit ──────────────────────────
    # El insert es OBLIGATORIO antes de _asignar_bundles porque:
    #   * Necesitamos item_row.name para voucher_detail_no
    #   * _asignar_bundles hace db_update() sobre item_row
    se.flags.ignore_permissions = True
    se.insert()
    print(f"Stock Entry {se.name} creado en draft con {len(se.items)} líneas.")
    _asignar_bundles(
        doc=se,
        items_stock_entry=items_stock_entry,
        company=wo.company,
        sap_id=wo.custom_docnum or wo.name,
    )

    #se.submit()
    frappe.db.commit()
    print(f"Stock Entry {se.name} enviado (submit) con {len(se.items)} líneas.")
    frappe.msgprint(
        f"✅ Consumo generado: {se.name} ({qty_producida} uds)",
        alert=True, indicator="green",
    )

def _asignar_bundles(doc, items_stock_entry, company, sap_id):
    """
    Crea los Serial and Batch Bundles para las filas con lote y los asigna.
    Lookup por (item_code, warehouse) con fallback por item_code (ERPNext
    puede cambiar el warehouse durante validate).
    """
    batch_lookup = {}
    for row in items_stock_entry:
        if not row.get("_has_batch"):
            continue
        key = (row["item_code"], row.get("t_warehouse") or row.get("s_warehouse"))
        batch_lookup[key] = row["_batch_data"]

    for item_row in doc.items:
        warehouse      = item_row.t_warehouse or item_row.s_warehouse
        item_has_batch = frappe.db.get_value("Item", item_row.item_code, "has_batch_no")
        batch_data     = batch_lookup.get((item_row.item_code, warehouse)) or []

        # Fallback: si ERPNext cambió el warehouse en validate, buscar por item_code
        if not batch_data:
            for (it, _wh), data in batch_lookup.items():
                if it == item_row.item_code and data:
                    batch_data = data
                    break

        if item_has_batch and not batch_data:
            raise ValueError(
                f"Ítem {item_row.item_code} requiere lote pero no llegó "
                f"BatchNumbers de SAP (recibo {sap_id})."
            )

        if not batch_data:
            continue

        type_of_transaction = "Inward" if item_row.is_finished_item else "Outward"
        almacen_lote        = item_row.t_warehouse if item_row.is_finished_item else item_row.s_warehouse

        bundle_name = crear_paquete_de_lotes(
            item_code=item_row.item_code,
            warehouse=almacen_lote,
            lotes_sap=batch_data,
            voucher_type="Stock Entry",
            voucher_no=doc.name,
            voucher_detail_no=item_row.name,
            company=company,
            type_of_transaction=type_of_transaction,
        )
        if bundle_name:
            item_row.serial_and_batch_bundle = bundle_name
            item_row.db_update()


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