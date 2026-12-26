import frappe
from frappe.utils import getdate, today, nowdate, add_days, flt
from erpnext.stock.doctype.batch.batch import get_batch_qty



#================================================================================
#Funcion nativa de ERPNEXT para consultar el Stock por lotes.
#
#================================================================================
def get_stock_qty_batch(item_code, warehouse, batch_no):
    """
    Stock neto real de un lote vía API nativa de ERPNext.
    - Usa get_batch_qty con for_stock_levels=True → lee SLE internamente
    - Es exactamente la cantidad que ERPNext validará al submit
    - Cero riesgo de divergencia por dirección de SABB, cancelaciones, etc.

    Retorna float. Nunca lanza por stock inexistente (devuelve 0.0).
    """
    try:
        qty = get_batch_qty(
            batch_no=batch_no,
            warehouse=warehouse,
            item_code=item_code,
            for_stock_levels=True,
        )
        return flt(qty or 0)
    except Exception:
        # Si el batch no existe o hay un dato raro, tratamos como 0
        # y logueamos para diagnóstico (no rompemos la sincronización).
        frappe.log_error(
            message=frappe.get_traceback(),
            title=f"get_stock_qty_batch falló: {item_code} / {batch_no} / {warehouse}",
        )
        return 0.0



def obtener_o_crear_batch(item_code, expiry_date=None, custom_batchnum=None):
    """
    Devuelve el `name` del Batch en ERPNext para (item_code, custom_batchnum).

    - Si NO existe → lo crea con la fecha normalizada (si SAP la envía
      vencida, se corre a today+5).
    - Si existe y su expiry_date está VACÍO o VENCIDO → lo actualiza a la
      fecha normalizada.
    - Si existe y su expiry_date es válido (futuro) → NO lo toca.
      (Esto evita que la fecha del batch "derive" +1 día en cada sync.)

    Retorna `name` del Batch, o None si no se envió custom_batchnum.
    """
    if not custom_batchnum:
        return None

    new_expiry = _normalizar_expiry_sap(expiry_date)

    batch_name = frappe.db.get_value(
        "Batch",
        {"custom_batchnum": custom_batchnum, "item": item_code},
        "name",
    )
    if batch_name:
        _actualizar_expiry_batch(batch_name, new_expiry)
        return batch_name

    # No existe → crear
    batch_no = f"{item_code}-{custom_batchnum}"
    batch_doc = frappe.get_doc({
        "doctype":         "Batch",
        "batch_id":        batch_no,
        "item":            item_code,
        "expiry_date":     new_expiry,
        "custom_batchnum": custom_batchnum,
    })
    batch_doc.insert(ignore_permissions=True)
    return batch_doc.name


def _normalizar_expiry_sap(expiry_date):
    """
    Normaliza la fecha recibida de SAP:
      - Acepta datetime ISO (con 'T') → toma solo la parte YYYY-MM-DD
      - Si la fecha resultante está vencida (< hoy) → la mueve a today+5
      - Si no hay fecha (o es inválida) → None
    """
    if not expiry_date:
        return None
    try:
        expiry_date = str(expiry_date).strip()
        if not expiry_date:
            return None
        if "T" in expiry_date:
            expiry_date = expiry_date.split("T")[0]
        if getdate(expiry_date) < getdate(today()):
            expiry_date = add_days(getdate(nowdate()), 5)
        return expiry_date
    except Exception as e:
        print(f"⚠ _normalizar_expiry_sap: fecha inválida '{expiry_date}': {e}")
        return None


def _actualizar_expiry_batch(batch_name, new_expiry):
    """
    Actualiza expiry_date del Batch solo cuando el actual está VACÍO o VENCIDO.
    Si el actual sigue vigente, no lo toca (evita churn y drift en syncs diarios).
    """
    if not new_expiry:
        return
    try:
        current = frappe.db.get_value("Batch", batch_name, "expiry_date")
        if current and getdate(current) >= getdate(today()):
            # El batch actual sigue vigente → no tocar
            return
        frappe.db.set_value(
            "Batch", batch_name,
            "expiry_date", new_expiry,
            update_modified=False,   # no ensuciar modified / no dispara on_update
        )
        print(
            f"🔄 Batch {batch_name}: expiry "
            f"{current or '∅'} → {new_expiry}"
        )
    except Exception as e:
        print(f"⚠ No se pudo actualizar expiry de {batch_name}: {e}")