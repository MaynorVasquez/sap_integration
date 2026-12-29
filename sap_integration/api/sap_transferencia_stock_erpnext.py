import frappe
import json
import traceback
from frappe.utils import get_datetime, getdate, today, nowdate, add_days,flt
from sap_integration.utils.procesar_empresa_individual import procesar_empresa_individual
from sap_integration.api.sap_auth import get_credentials, login_sap
from erpnext.stock.doctype.batch.batch import get_batch_qty 
from sap_integration.utils.sync_safety import  calculate_stock_shortfall


@frappe.whitelist()
def sincronizar_transferencia_stock(docname=None):
    doctype_logs   = "Sincronizacion transferencia stock SAP"
    doctype_target = "Stock Entry"
    doctype_mapeo  = "Mapeo transferencia de stock SAP"
    key_sap        = "DocEntry"
    key_erpnext    = "custom_docentry"
    campos_delta = {
        "create_date": "CreationDate",
        "create_time": "U_DocTime",
        "update_date": "UpdateDate",
        "update_time": "U_UpdateTime",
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
                                key_sap, 
                                key_erpnext,
                                campos_delta=campos_delta,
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

def _asignar_bundles(doc, items_stock_entry, company, sap_id):

    if len(doc.items) != len(items_stock_entry):
        _safe_log(
            message=(
                f"Descuadre de filas: doc.items={len(doc.items)} vs "
                f"items_stock_entry={len(items_stock_entry)}"
            ),
            title=f"Transferencia {sap_id}: descuadre filas bundles",
            sap_id=sap_id,
        )

    for idx, item_row in enumerate(doc.items):
        row_data = items_stock_entry[idx] if idx < len(items_stock_entry) else {}

        if not row_data.get("_has_batch"):
            # Fallback: si el ítem en ERPNext requiere lote pero SAP no marcó
            # _has_batch, es un error de la data → log y seguir (ERPNext validará).
            if frappe.db.get_value("Item", item_row.item_code, "has_batch_no"):
                raise ValueError(
                    f"Ítem {item_row.item_code} requiere lote pero no llegó "
                    f"BatchNumbers de SAP (transferencia {sap_id}, fila {item_row.idx})."
                )
            continue

        batch_data = row_data.get("_batch_data") or []
        if not batch_data:
            raise ValueError(
                f"Ítem {item_row.item_code} requiere lote pero no llegó "
                f"BatchNumbers de SAP (transferencia {sap_id}, fila {item_row.idx})."
            )

        entries = []
        for lote in batch_data:
            sap_batch_number = lote.get("BatchNumber")
            qty_lote = flt(lote.get("Quantity") or 0)
            if not sap_batch_number or qty_lote <= 0:
                continue

            batch_name = obtener_o_crear_batch(
                item_row.item_code, lote.get("ExpiryDate"), sap_batch_number,
            )
            if not batch_name:
                raise ValueError(
                    f"No se pudo resolver el lote '{sap_batch_number}' "
                    f"para {item_row.item_code} (transferencia {sap_id})."
                )

            entries.append({
                "batch_no": batch_name,
                "qty": qty_lote,
                "warehouse": item_row.s_warehouse,
            })

        if not entries:
            continue


        qty_esperada = flt(item_row.transfer_qty or item_row.qty)
        suma_sap = sum(flt(e["qty"]) for e in entries)

        if qty_esperada and suma_sap > 0 and abs(suma_sap - qty_esperada) > 1e-9:
            if len(entries) == 1:
                entries[0]["qty"] = qty_esperada
            else:
                factor = qty_esperada / suma_sap
                for e in entries:
                    e["qty"] = flt(e["qty"]) * factor
                # Ajustar la última entrada por el residuo de redondeo
                diff = qty_esperada - sum(flt(e["qty"]) for e in entries)
                entries[-1]["qty"] = flt(entries[-1]["qty"]) + diff

        bundle = frappe.get_doc({
            "doctype": "Serial and Batch Bundle",
            "voucher_type": "Stock Entry",
            "voucher_no": doc.name,
            "voucher_detail_no": item_row.name,
            "item_code": item_row.item_code,
            "warehouse": item_row.s_warehouse,
            "company": company,
            "type_of_transaction": "Outward",
            "has_batch_no": 1,
            "entries": entries,
        })
        bundle.insert(ignore_permissions=True)

        item_row.serial_and_batch_bundle = bundle.name
        item_row.db_update()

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
    Ítems CON lote: repone stock o valoración por (item, warehouse, batch)
    agregado entre TODAS las filas del documento. Evita sub-reponer cuando
    el mismo lote aparece en varias líneas hacia distintos destinos.
    """
    # 1) Agregar cantidades necesarias por (item, warehouse, batch)
    needed = {}
    ref_row = {}
    for row in items_stock_entry:
        if not row.get("_has_batch"):
            continue
        item_code  = row["item_code"]
        warehouse  = row.get("s_warehouse")
        for lote in (row.get("_batch_data") or []):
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
            key = (item_code, warehouse, batch_name)
            needed[key] = needed.get(key, 0.0) + qty_lote
            ref_row.setdefault(key, row)

    # 2) Reponer solo el total necesario por clave
    for (item_code, warehouse, batch_name), qty_total in needed.items():
        disponible = _obtener_stock_lote(item_code, warehouse, batch_name)
        valuacion  = _obtener_valuation_rate(item_code, warehouse, batch_name)

        qty_a_reponer = 0.0
        if disponible < qty_total:
            qty_a_reponer = qty_total - disponible
        elif valuacion <= 0:
            qty_a_reponer = qty_total

        if qty_a_reponer <= 0:
            continue

        valuation_rate = _calcular_valuation_rate_sap(ref_row[(item_code, warehouse, batch_name)], company)
        print(
            f"🔁 Reposición lote {batch_name} ({item_code}) en {warehouse}: "
            f"{qty_a_reponer} @ {valuation_rate} "
            f"(disp {disponible}, val {valuacion}, total req {qty_total})"
        )
        _crear_stock_entry_entrada(
            item_code=item_code,
            qty=qty_a_reponer,
            batch_no=batch_name,
            warehouse=warehouse,
            valuation_rate=valuation_rate,
        )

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

def _requiere_batch(lineas_sap, company):
    """True si al menos un ítem existente en ERPNext maneja lotes."""
    for linea in lineas_sap:
        item_erp = _resolver_item_erpnext(linea.get("ItemCode"), company)
        if item_erp and frappe.db.get_value("Item", item_erp, "has_batch_no"):
            return True
    return False

def _obtener_documento_completo_sap(docentry, company):
    """
    Bug conocido de SAP B1 Service Layer: el listado con $select omite las
    sub-colecciones (BatchNumbers, SerialNumbers, etc.). Solo el endpoint
    individual por DocEntry las devuelve. Mismo patrón que las facturas.
    """
    session = login_sap(company)
    try:
        _credentials, sap_url, _login_endpoint = get_credentials(company)
        url = f"{sap_url.rstrip('/')}/StockTransfers({docentry})"
        response = session.get(url, timeout=(10, 60))
        response.raise_for_status()
        return response.json()
    finally:
        session.close()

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

# ---------------------------------------------------------------------------
# Proceso principal
# ---------------------------------------------------------------------------
def procesar_datos(registros_sap, mapeo_lista, doctype, company, debug_messages):
    sap_key_field = mapeo_lista["key_field"]
    erp_key_field = mapeo_lista["erp_key_field"]
    campos_head   = mapeo_lista.get("sap_fields", {}).get("head", {})
    campos_lineas = mapeo_lista.get("sap_fields", {}).get("DocumentLines", {})

    processed = 0
    failed    = 0

    for lista_mapeo in registros_sap:
        sap_id = None
        sap_docnum = None
        try:
            sap_id = lista_mapeo.get(sap_key_field)
            sap_docnum = lista_mapeo.get("DocNum")
            if not sap_id:
                _safe_log(
                    message=json.dumps(lista_mapeo, indent=2, default=str),
                    title="Transferencia de Stock DocEntry SAP",
                )
                failed += 1
                continue

            # ---------- 1. Líneas del listado ----------
            lineas_sap = lista_mapeo.get("StockTransferLines") or []
            if not lineas_sap:
                _safe_log(
                    message=json.dumps(lista_mapeo, indent=2, default=str),
                    title=f"Transferencia de Stock {sap_id}: sin líneas",
                    sap_id=sap_id,
                )
                failed += 1
                continue

            # ---------- 2. Fetch por DocEntry (solo si hay ítems con lote) ----------
            if _requiere_batch(lineas_sap, company):
                try:
                    payload = _obtener_documento_completo_sap(sap_id, company)
                    lineas_full = payload.get("StockTransferLines") or []
                    if lineas_full:
                        lineas_sap = lineas_full
                        print(f"[SAP] Transferencia de Stock {sap_id}: {len(lineas_sap)} líneas, "
                                f"{sum(1 for l in lineas_sap if l.get('BatchNumbers'))} con lotes")
                except Exception:
                    _safe_log(
                        message=f"Falló el fetch completo de SAP:\n{traceback.format_exc()}",
                        title=f"Transferencia de Stock {sap_id}: fetch completo falló",
                        sap_id=sap_id,
                    )
                    failed += 1
                    continue


# ---------- 4. Construir items del Stock Entry ----------
            items_stock_entry = []

            for linea in lineas_sap:
                # --- 1. Aplicar mapeo DocumentLines primero ---
                item_row = {}
                for erp_field, sap_field in campos_lineas.items():
                    item_row[erp_field] = linea.get(sap_field)

                # --- 2. Resolver ítem ERPNext (necesita lookup, no puede quedar crudo) ---
                item_sap = linea.get("ItemCode")
                item_erp = _resolver_item_erpnext(item_sap, company)
                if not item_erp:
                    _safe_log(
                        message=f"Ítem SAP {item_sap} no mapeado en {company}",
                        title=f"Transferencia {sap_id}: ítem sin mapeo",
                        sap_id=sap_id,
                    )
                    continue
                item_row["item_code"] = item_erp

                # --- 3. Resolver almacenes (lookup SAP code -> nombre ERPNext) ---
                s_warehouse = _resolver_almacen_erpnext(linea.get("FromWarehouseCode"), company)
                t_warehouse = _resolver_almacen_erpnext(linea.get("WarehouseCode"), company)
                item_row["s_warehouse"] = s_warehouse
                item_row["t_warehouse"] = t_warehouse

                # --- 4. Resolver UOM ---
                uom_sap = linea.get("UoMEntry")
                uom_erpnext = frappe.get_value(
                    "UOM",
                    filters={"custom_absentry": uom_sap, "custom_company": company},
                    fieldname="name",
                )
                item_row["uom"] = uom_erpnext

                # --- 5. Defaults (respetando lo que ya venga del mapeo) ---
                item_row.setdefault("qty", float(linea.get("Quantity", 0) or 0))
                item_row.setdefault("conversion_factor", 1)
                item_row.setdefault("use_serial_batch_fields", 1)

                # --- 6. Batch ---
                has_batch = frappe.db.get_value("Item", item_erp, "has_batch_no")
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

# ---------- 5. Cabecera mapeada ----------
            dato_lista = {}
            for erp_field, sap_field in campos_head.items():
                valor = lista_mapeo.get(sap_field)
                if erp_field == "posting_date" and valor:
                    valor = _parse_sap_datetime(valor)
                dato_lista[erp_field] = valor

            dato_lista["doctype"]          = doctype
            dato_lista["company"]          = company
            dato_lista["stock_entry_type"] = "Material Transfer"
            dato_lista["items"]            = items_stock_entry

# ---------- 6. Existencia previa ----------
            existente = frappe.db.get_value(
                doctype,
                filters={"custom_docentry": sap_id, "company": company, "docstatus": 1},
                fieldname="name",
            )
            if existente:
                print(f"Stock Entry para emision {sap_id} ya existe ({existente}). Se omite.")
                failed += 1
                continue

            # ---------- 7. Reposición ANTES del insert ----------
            _reponer_stock_faltante(items_stock_entry, company, sap_id)     # sin lote
            _reponer_lotes_faltantes(items_stock_entry, company, sap_id)    # con lote

            # ---------- 8. Insertar Stock Entry ----------
            doc = frappe.get_doc(dato_lista)
            doc.flags.ignore_permissions = True
            doc.insert()

            # ---------- 9. Asignar bundles (después del insert, antes del submit) ----------
            _asignar_bundles(doc, items_stock_entry, company, sap_id)

            # ---------- 10. Enviar ----------
            doc.reload()
            doc.flags.ignore_permissions = True
            doc.submit()
            frappe.db.commit()
            processed += 1

        except Exception:
            try:
                frappe.db.rollback()
            except Exception:
                pass
            _safe_log(
                message=f"Error procesando transferencia de stock {sap_id}:\n\n{traceback.format_exc()}",
                title=f"Sync SE DocEntry: {sap_id} --- DocNum: {sap_docnum}",
                sap_id=sap_id,
            )
            failed += 1
            continue

    return {
        "processed": processed,
        "failed": failed,
        "complete": failed == 0,
    }