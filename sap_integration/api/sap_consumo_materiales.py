import frappe
import json
from frappe.utils import getdate, today, nowdate, add_days, flt

# ============================================================
# FUNCIÓN PRINCIPAL
# ============================================================

def create_proportional_consumption_entry(doc, method):
    if doc.purpose != "Manufacture" or not doc.work_order:
        return

    wo = frappe.get_doc("Work Order", doc.work_order)
    baseentry = wo.get("custom_docentry")
    if not baseentry or not flt(wo.qty):
        return

    # ------------------------------------------------------------------
    # CORRECCIÓN 1: Fracción acumulada (no solo la entrega actual)
    # ------------------------------------------------------------------
    previous_fg = frappe.db.sql(
        """
        SELECT COALESCE(SUM(fg_completed_qty), 0)
        FROM `tabStock Entry`
        WHERE work_order = %s
          AND purpose = 'Manufacture'
          AND docstatus = 1
          AND name != %s
        """,
        (wo.name, doc.name),
    )[0][0] or 0

    cumulative_fg = flt(previous_fg) + flt(doc.fg_completed_qty)
    fraction_completed = cumulative_fg / flt(wo.qty)

    # Datos base: transferencias netas (con devoluciones restadas) y consumos previos
    transferred_data = get_transferred_batches(wo.name)
    consumed_data = get_consumed_batches(wo.name)

    # Aquí acumularemos las filas a consumir
    # Cada fila representa un lote (o un ítem sin lote) con su cantidad
    items_to_consume = []

    for wo_item in wo.required_items:
        item_code = wo_item.item_code
        baseline = wo_item.custom_linenumber
        warehousecode = wo_item.source_warehouse

        item_transfers = transferred_data.get(item_code)
        print(f"Procesando ítem {item_code}: transferencias netas = {item_transfers}, consumos previos = {consumed_data.get(item_code)}")
        if not item_transfers or item_transfers["total"] <= 0:
            continue

        # Consumo total que corresponde a esta fracción acumulada
        consumption_for_fraction = flt(wo_item.required_qty) * fraction_completed
        print(f"Ítem {item_code}: consumo total para fracción acumulada = {consumption_for_fraction}")

        # Ya consumido previamente de este ítem (sumando todos sus lotes)
        already_consumed_item = sum(
            consumed_data.get(item_code, {}).values()
        )
        print(f"Ítem {item_code}: ya consumido previamente = {already_consumed_item}")

        # Cuota pendiente para esta fracción (puede ser 0 o negativa si ya se consumió de más)
        cuota_pendiente = flt(consumption_for_fraction - already_consumed_item)
        print(f"Ítem {item_code}: cuota pendiente para consumir = {cuota_pendiente}")
        if cuota_pendiente <= 0:
            continue

        # ------------------------------------------------------------------
        # Consumo FIFO por lote (en lugar de proporcional puro)
        # ------------------------------------------------------------------
        for batch_no, batch_info in item_transfers["batches"].items():
            if cuota_pendiente <= 0:
                break

            saldo_lote = flt(batch_info["qty"]) - flt(
                consumed_data.get(item_code, {}).get(batch_no, 0)
            )
            if saldo_lote <= 0:
                continue

            tomar = flt(min(cuota_pendiente, saldo_lote), 4)
            if tomar <= 0:
                continue

            items_to_consume.append({
                "item_code": item_code,
                "s_warehouse": batch_info["warehouse"],
                "qty": tomar,
                "uom": wo_item.stock_uom
                       or frappe.db.get_value("Item", item_code, "stock_uom"),
                "batch_no": batch_no or None,
                "custom_baseline": baseline,
                "custom_baseentry": baseentry,
                "custom_basetype": 202,
                "custom_warehousecode": warehousecode,
            })
            cuota_pendiente = flt(cuota_pendiente - tomar, 4)

    print(f"Ítems a consumir: {json.dumps(items_to_consume, indent=2)}")

    if not items_to_consume:
        return

    # ------------------------------------------------------------------
    # Construcción del Stock Entry de consumo
    # ------------------------------------------------------------------
    consumption_entry = frappe.new_doc("Stock Entry")
    consumption_entry.purpose = "Material Consumption for Manufacture"
    consumption_entry.stock_entry_type = "Material Consumption for Manufacture"
    consumption_entry.fg_completed_qty = flt(doc.fg_completed_qty, 4)
    consumption_entry.company = doc.company
    consumption_entry.work_order = wo.name
    consumption_entry.from_bom = 1
    consumption_entry.use_multi_level_bom = 1

    for idx, item in enumerate(items_to_consume):
        item["custom_linenum"] = idx
        consumption_entry.append("items", item)

    # Insertar en borrador para obtener los nombres de las filas (row.name)
    consumption_entry.insert(ignore_permissions=True)

    # Integración con Serial and Batch Bundle
    print(f"Creando bundles de lotes para {len(consumption_entry.items)} ítems.")

    for row in consumption_entry.items:
        if not row.batch_no:
            continue

        bundle_name = _crear_paquete_de_lotes(
            item_code=row.item_code,
            warehouse=row.s_warehouse,
            lotes_sap=[
                {
                    "BatchNumber": row.batch_no,
                    "Quantity": row.qty
                }
            ],
            voucher_type="Stock Entry",
            voucher_no=consumption_entry.name,
            voucher_detail_no=row.name,
            company=consumption_entry.company,
            type_of_transaction="Outward",
        )

        row.serial_and_batch_bundle = bundle_name
        row.batch_no = None

    consumption_entry.save(ignore_permissions=True)

    # Confirmar el consumo
    consumption_entry.submit()

    print(
        f"Stock Entry de consumo confirmado: "
        f"{consumption_entry.name}"
    )

    frappe.enqueue(
        "sap_integration.api.sap_emision_produccion.enviar_emision_produccion_sap",
        docname=consumption_entry.name,
        queue="short",
        enqueue_after_commit=True
    )



# ============================================================
# FUNCIONES AUXILIARES
# ============================================================

def get_transferred_batches(work_order_name):
    result = {}
    print(f"Obteniendo transferencias netas para la orden de trabajo {work_order_name}...")

    entries = frappe.get_all(
        "Stock Entry",
        filters={
            "work_order": work_order_name,
            "purpose": "Material Transfer for Manufacture",
            "docstatus": 1,
        },
        fields=["name", "is_return"],
        order_by="modified desc, name asc",
    )
    print(f"Se encontraron {len(entries)} transferencias para la orden de trabajo {work_order_name}.")

    for entry_meta in entries:
        entry = frappe.get_doc("Stock Entry", entry_meta.name)
        sign = -1 if entry_meta.is_return else 1

        for row in entry.items:
            print(f"Procesando fila de ítem {row.item_code} con cantidad {row.qty} y lote {row.batch_no}.")
            item_data = result.setdefault(
                row.item_code, {"total": 0.0, "batches": {}}
            )
            for b in _get_row_batches(row):
                qty = b["qty"] * sign
                item_data["total"] += qty

                batch_key = b["batch_no"]  # "" si no tiene lote
                batch_entry = item_data["batches"].setdefault(
                    batch_key, {"qty": 0.0, "warehouse": b["warehouse"]}
                )
                batch_entry["qty"] += qty
                if not entry_meta.is_return and b["warehouse"]:
                    batch_entry["warehouse"] = b["warehouse"]

    # Limpiar lotes cuyo saldo neto ≤ 0
    for item_code in list(result.keys()):
        result[item_code]["batches"] = {
            b: info
            for b, info in result[item_code]["batches"].items()
            if flt(info["qty"]) > 0
        }
        result[item_code]["total"] = sum(
            info["qty"] for info in result[item_code]["batches"].values()
        )
        if result[item_code]["total"] <= 0:
            del result[item_code]

    print(f"Transferencias netas: {json.dumps(result, indent=2)}")
    return result


def get_consumed_batches(work_order_name):
    result = {}
    print(f"Obteniendo consumos previos para la orden de trabajo {work_order_name}...")
    entries = frappe.get_all(
        "Stock Entry",
        filters={
            "work_order": work_order_name,
            "purpose": "Material Consumption for Manufacture",
            "docstatus": 1,
        },
        pluck="name",
    )

    for entry_name in entries:
        entry = frappe.get_doc("Stock Entry", entry_name)
        for row in entry.items:
            item_data = result.setdefault(row.item_code, {})
            for b in _get_row_batches(row):
                batch_key = b["batch_no"]
                item_data[batch_key] = item_data.get(batch_key, 0.0) + b["qty"]

    print(f"Consumos acumulados: {json.dumps(result, indent=2)}")
    return result

def _crear_paquete_de_lotes(item_code, warehouse, lotes_sap,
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
            continue

        # Si el nombre ya existe como Batch en ERPNext, usarlo directamente
        # (caso típico cuando viene del bundle de una transferencia previa)
        if frappe.db.exists("Batch", sap_batch_number):
            batch_name = sap_batch_number
        else:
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

def _get_row_batches(row):
    """
    Obtiene los lotes y cantidades de una fila de Stock Entry.

    Compatible con:
      1. Serial and Batch Bundle (ERPNext 15/16).
      2. Campo tradicional batch_no.
      3. Artículos sin lote.
    """
    result = []

    bundle_name = row.get("serial_and_batch_bundle")

    # ERPNext 15/16: múltiples lotes mediante Serial and Batch Bundle
    if bundle_name:
        bundle = frappe.get_cached_doc(
            "Serial and Batch Bundle", bundle_name
        )

        entries = frappe.get_all(
            "Serial and Batch Entry",
            filters={"parent": bundle_name},
            fields=["batch_no", "qty"],
            order_by="idx",
        )

        for entry in entries:
            result.append({
                "batch_no": entry.batch_no or "",
                "qty": abs(flt(entry.qty)),
                "warehouse": row.t_warehouse or bundle.warehouse,
            })

        return result

    # Compatibilidad con registros anteriores
    if row.get("batch_no"):
        result.append({
            "batch_no": row.batch_no,
            "qty": abs(flt(row.qty)),
            "warehouse": row.t_warehouse or row.s_warehouse,
        })
        return result

    # Artículos sin lote
    result.append({
        "batch_no": "",
        "qty": abs(flt(row.qty)),
        "warehouse": row.t_warehouse or row.s_warehouse,
    })

    return result

