import frappe
from frappe import _
from sap_integration.utils.procesar_empresa_individual import procesar_empresa_individual
from frappe.utils import nowdate, getdate, today, add_days, flt, now_datetime
from erpnext.stock.doctype.batch.batch import get_batch_qty
from collections import defaultdict

import uuid
import logging
import traceback


# =============================================================================
#  CONFIGURACIÓN DE LOGGING
# =============================================================================
_LOG_PREFIX = "SYNC STOCK"

# Consola (bench execute / bench console): siempre por default
_CONSOLE_LOG = True

# Archivo físico en sites/<site>/logs/sync_stock_debug.log
# (apagado por default; actívalo si algún día necesitas persistir)
_WRITE_FILE_LOG = False

# Niveles que van a frappe Error Log (visible en la UI)
#   ("error",)         → solo errores reales (RECOMENDADO)
#   ("error", "warn")  → errores + warnings
#   ()                 → NADA a Error Log (solo consola)
_ERROR_LOG_LEVELS = ("error",)

# ⚠ La limpieza de lotes huérfanos POR PÁGINA puede ser peligrosa si los
# ítems de un almacén se reparten entre varias páginas. Solo actívala si
# sincronizas por almacén completo o si es un paso aparte.
ENABLE_ORPHAN_CLEANUP = True

# Separar Stock Entries en homogéneos: uno para items con lote y otro para
# items sin lote. Evita problemas de validación en ERPNext v15 al mezclar
# use_serial_batch_fields=1 y =0.
SEPARATE_SE_BY_BATCH = True


# =============================================================================
#  LOGGERS
# =============================================================================
_file_logger = None


def _get_file_logger():
    """Logger a archivo (solo si _WRITE_FILE_LOG=True)."""
    global _file_logger
    if _file_logger is not None:
        return _file_logger
    try:
        logger = logging.getLogger("sync_stock_file")
        if logger.handlers:
            _file_logger = logger
            return logger
        log_path = frappe.get_site_path("logs", "sync_stock_debug.log")
        handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
        )
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        _file_logger = logger
        return logger
    except Exception:
        return None


def _new_run_id(company=None):
    ts = now_datetime().strftime("%Y%m%d-%H%M%S")
    rnd = uuid.uuid4().hex[:6]
    comp = (company or "NA")[:12].replace(" ", "_")
    return f"{ts}-{comp}-{rnd}"


def _log(run_id, msg, title_suffix="DEBUG", level="info"):
    """
    Logging por niveles:
      - info   → consola (+ archivo si _WRITE_FILE_LOG)
      - warn   → igual que info (pero puedes incluirlo en _ERROR_LOG_LEVELS)
      - error  → consola + frappe.log_error() (visible en UI)

    NO guarda info/warn en Error Log → no satura la tabla.
    """
    full = f"[{run_id}] {msg}"

    if _CONSOLE_LOG:
        try:
            print(full)
        except Exception:
            pass

    if _WRITE_FILE_LOG:
        lg = _get_file_logger()
        if lg:
            try:
                lg.info(full)
            except Exception:
                pass

    if level in _ERROR_LOG_LEVELS:
        try:
            frappe.log_error(
                message=full[:60000],
                title=f"{_LOG_PREFIX} {title_suffix} [{run_id}]"[:140],
            )
        except Exception:
            pass


# =============================================================================
#  ENTRY POINT
# =============================================================================

@frappe.whitelist()
def sincronizar_lista_stock(docname=None, doctype_logs=None, almacen=None):
    run_id = _new_run_id("GLOBAL")

    # Nota: si se invoca sin args (botón / scheduler), el docname y el filtro
    # de almacén se resuelven internamente en procesar_empresa_individual.
    _log(
        run_id,
        f"START sincronizar_lista_stock "
        f"(docname={docname!r}, almacen={almacen!r}, doctype_logs={doctype_logs!r}) "
        f"→ mapeo/filtro se resuelven internamente",
        title_suffix="START",
    )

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
        _log(
            run_id,
            f"Filtro por almacén={almacen} whscode={sap_whscode} company={company}",
            title_suffix="ALMACEN",
        )
        for empresa in config.company_detalle:
            if empresa.company == company:
                empresas_a_procesar.append(empresa)
                break
    else:
        empresas_a_procesar = config.company_detalle

    _log(
        run_id,
        f"Empresas a procesar: {[e.company for e in empresas_a_procesar]}",
        title_suffix="EMPRESAS",
    )

    for empresa in empresas_a_procesar:
        try:
            resultado = procesar_empresa_individual(
                config, empresa, docname, procesar_datos, doctype_logs,
                doctype_target, doctype_mapeo, key_sap, key_erpnext,
                usa_paginacion, sap_whscode,
            )
            resultados.append({
                "company": empresa.company,
                "endpoint": empresa.endpoint,
                "resultado": resultado,
            })
            _log(
                run_id,
                f"Empresa {empresa.company} → {resultado}",
                title_suffix="RESULTADO",
            )
        except Exception as e:
            _log(
                run_id,
                f"Empresa {empresa.company} FALLÓ: {e}\n{traceback.format_exc()}",
                title_suffix="EMPRESA_FAIL",
                level="error",
            )
            resultados.append({
                "company": empresa.company,
                "endpoint": empresa.endpoint,
                "resultado": {"error": str(e)},
            })

    _log(
        run_id,
        f"END sincronizar_lista_stock resultados={len(resultados)}",
        title_suffix="END",
    )
    return resultados


# =============================================================================
#  PROCESO PRINCIPAL (por página / por empresa)
# =============================================================================

SKIP = "__SKIP__"


def procesar_datos(registros_sap, mapeo_lista, doctype, company, debug_messages):
    """
    Conciliación SAP vs ERPNext.
    - Soporta items con lote (has_batch_no=1) y sin lote (has_batch_no=0).
    - Omite registros inválidos sin cancelar toda la página.
    - Genera hasta 2 SE por tipo (batch / no-batch) → hasta 4 SE por corrida.
    - `mapeo_lista` y `doctype` se conservan por compatibilidad de firma.
    """
    run_id = _new_run_id(company)
    start_idx = len(debug_messages)

    def _dump(tag):
        """Vuelca los mensajes nuevos en consola (info, no Error Log)."""
        new = debug_messages[start_idx:]
        if new:
            _log(
                run_id,
                f"===== {tag} =====\n" + "\n".join(str(m) for m in new),
                title_suffix=tag,
            )

    _log(
        run_id,
        f"START procesar_datos company={company} registros_sap={len(registros_sap)}",
        title_suffix="PAGE_START",
    )

    if not registros_sap:
        _log(run_id, "registros_sap vacío. Nada que procesar.",
             title_suffix="PAGE_EMPTY")
        return {"processed": 0, "failed": 0, "complete": True}

    items_in, items_out = [], []
    skip_errors = 0
    exception_errors = 0
    claves_unicas = set()
    vistos_en_sap = set()
    skip_reasons = {}

    for idx, registro_sap in enumerate(registros_sap):
        try:
            data = _preparar_registro(registro_sap, company, debug_messages, run_id)
            item_code, batch, warehouse, diferencia, rate, has_batch, seen_key = data

            if item_code == SKIP:
                skip_errors += 1
                skip_reasons[batch] = skip_reasons.get(batch, 0) + 1
                continue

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
            exception_errors += 1
            _log(
                run_id,
                f"EXC procesando registro idx={idx}: {e}\n{traceback.format_exc()}\n"
                f"registro={registro_sap}",
                title_suffix="PAGE_EXCEPTION",
                level="error",
            )
            debug_messages.append(f"✗ Error procesando idx={idx}: {e}")

    _log(
        run_id,
        f"COUNTS registros={len(registros_sap)} items_in={len(items_in)} "
        f"items_out={len(items_out)} vistos={len(vistos_en_sap)} "
        f"unicas={len(claves_unicas)} skips={skip_errors} "
        f"exceptions={exception_errors} skip_reasons={skip_reasons}",
        title_suffix="PAGE_COUNTS",
    )

    if skip_errors or exception_errors:
        debug_messages.append(
            f"⚠ {skip_errors} skip(s) + {exception_errors} exception(s) omitidos; "
            f"se continúa con los válidos."
        )

    _dump("PAGE_PREPARED")

    # ---------------------------------------------------------------
    #  Limpieza de lotes huérfanos (opcional)
    # ---------------------------------------------------------------
    if ENABLE_ORPHAN_CLEANUP:
        try:
            _limpiar_huerfanos(vistos_en_sap, items_out, debug_messages, run_id)
            _dump("PAGE_ORPHAN_CLEANUP")
        except Exception as e:
            _log(
                run_id,
                f"ORPHAN FAIL: {e}\n{traceback.format_exc()}",
                title_suffix="PAGE_ORPHAN_FAIL",
                level="error",
            )
            debug_messages.append(f"⚠ Error limpieza lotes: {e}")
            return {"processed": 0, "failed": 1, "complete": False}
    else:
        _log(run_id, "Orphan cleanup DESHABILITADO (flag=False)",
             title_suffix="PAGE_ORPHAN_SKIP")

    # ---------------------------------------------------------------
    #  Crear Stock Entries
    # ---------------------------------------------------------------
    total_in = total_out = 0
    try:
        if items_in:
            _log(run_id, f"Creando SE tipo=In n={len(items_in)}",
                 title_suffix="PAGE_SE_IN")
            total_in = _crear_por_grupos(items_in, "In", debug_messages, run_id)

        if items_out:
            # ⚠ Ajustar salidas al stock real ANTES de crear el SE Out.
            #    Se ejecuta DESPUÉS del SE In, así ya contempla lo que acaba
            #    de entrar en esta misma corrida.
            items_out = _ajustar_salidas_a_stock_real(
                items_out, debug_messages, run_id
            )
            if items_out:
                _log(run_id, f"Creando SE tipo=Out n={len(items_out)}",
                     title_suffix="PAGE_SE_OUT")
                total_out = _crear_por_grupos(items_out, "Out", debug_messages, run_id)
            else:
                _log(run_id, "Todas las salidas omitidas por falta de stock real.",
                     title_suffix="PAGE_SE_OUT_EMPTY")

    except Exception as e:
        _log(
            run_id,
            f"SE FAIL → rollback: {e}\n{traceback.format_exc()}",
            title_suffix="PAGE_SE_FAIL",
            level="error",
        )
        frappe.db.rollback()
        _dump("PAGE_SE_FAIL_DEBUG")
        raise

    _dump("PAGE_FINAL")

    return {
        "processed": total_in + total_out,
        "failed": skip_errors + exception_errors,
        "complete": True,
    }


# =============================================================================
#  HELPERS
# =============================================================================

def _preparar_registro(registro_sap, company, debug_messages, run_id=None):
    """
    Valida y prepara un registro SAP.
    Retorna (item_code, batch, warehouse, diferencia, rate, has_batch, seen_key)
    o (SKIP, motivo, None, 0, 0, False, None) si debe omitirse.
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
        debug_messages.append(
            f"❌ Omitido: código SAP {codigo_sap} no existe en ERPNext (company={company})."
        )
        return (SKIP, f"ITEM_NO_EXISTE:{codigo_sap}", None, 0, 0, False, None)

    item = item_data[0]
    item_code = item["name"]
    has_batch = bool(item["has_batch_no"])
    is_disabled = bool(item["disabled"])

    whs_code = registro_sap.get("WhsCode")
    warehouse = frappe.get_value(
        "Warehouse",
        filters={"custom_warehousecode": whs_code, "company": company},
        fieldname="name",
    )
    if not warehouse:
        debug_messages.append(
            f"❌ Almacén no encontrado: WhsCode={whs_code} company={company}"
        )
        return (SKIP, f"WH_NO_EXISTE:{whs_code}", None, 0, 0, False, None)

    raw_batch = (registro_sap.get("BatchNum") or "").strip()
    batch = f"{item_code}-{raw_batch}" if raw_batch else None

    if has_batch and not batch:
        debug_messages.append(
            f"❌ {item_code} requiere lote pero SAP no envió BatchNum. Se omite."
        )
        return (SKIP, f"BATCH_FALTANTE:{item_code}", None, 0, 0, False, None)

    if not has_batch and batch:
        debug_messages.append(
            f"⚠ {item_code} no maneja lote en ERPNext; se ignora BatchNum={raw_batch} de SAP."
        )
        batch = None

    seen_key = (item_code, batch, warehouse)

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

    if batch:
        _upsert_batch(item_code, batch, fecha_exp, raw_batch, debug_messages, run_id)

    return (item_code, batch, warehouse, diferencia, valuation_rate, has_batch, seen_key)


def _upsert_batch(item_code, batch_id, expiry_date, custom_batchnum,
                  debug_messages, run_id=None):
    lote = frappe.get_value("Batch", {"batch_id": batch_id, "item": item_code}, "name")
    if not lote:
        try:
            lote_doc = frappe.new_doc("Batch")
            lote_doc.batch_id = batch_id
            lote_doc.item = item_code
            lote_doc.expiry_date = expiry_date
            lote_doc.custom_batchnum = custom_batchnum
            lote_doc.flags.ignore_validate = True
            lote_doc.flags.ignore_mandatory = True
            lote_doc.insert(ignore_permissions=True)
            debug_messages.append(f"✔ Lote creado: {batch_id}")
        except Exception as e:
            debug_messages.append(f"⚠ No se pudo crear lote {batch_id}: {e}")
            _log(
                run_id or "NA",
                f"Batch create FAIL {batch_id}: {e}\n{traceback.format_exc()}",
                title_suffix="BATCH_CREATE_FAIL",
                level="warn",   # no va a Error Log por default, sí a consola
            )
    else:
        try:
            frappe.db.set_value("Batch", lote, {
                "expiry_date": expiry_date,
                "custom_batchnum": custom_batchnum,
            })
        except Exception as e:
            debug_messages.append(f"⚠ No se pudo actualizar lote {batch_id}: {e}")


def _limpiar_huerfanos(vistos_en_sap, items_out, debug_messages, run_id=None):
    """
    Da de baja stock en ERPNext que ya no existe en SAP:
      - Items con lote (SABB con batch_no)
      - Items sin lote (Bin) — solo items cuyo has_batch_no=0
    Restringe a los almacenes tocados en esta sincronización.
    """
    warehouses_lista = list({w for _, _, w in vistos_en_sap})
    if not warehouses_lista:
        debug_messages.append("⚠ Limpieza huérfanos: sin warehouses en vistos_en_sap.")
        return

    placeholders = ", ".join(["%s"] * len(warehouses_lista))

    # ---- 1) Items con lote (SABB) ----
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

    huerfanos_batch = 0
    for row in lotes_erp:
        clave_erp = (row.item_code, row.batch_no, row.warehouse)
        if clave_erp not in vistos_en_sap:
            huerfanos_batch += 1
            items_out.append({
                "item_code": row.item_code,
                "qty": row.qty,
                "warehouse": row.warehouse,
                "valuation_rate": 0,
                "has_batch": True,
                "batch_no": row.batch_no,
            })
            debug_messages.append(
                f"🗑️ [lote] {row.item_code} | Lote {row.batch_no} | "
                f"Qty {row.qty} | {row.warehouse} no está en SAP."
            )

    # ---- 2) Items sin lote (Bin) ----
    # Solo items cuyo has_batch_no=0 (los que manejan lote se limpian por SABB)
    bins_erp = frappe.db.sql(f"""
        SELECT B.item_code, B.warehouse, B.actual_qty AS qty
        FROM `tabBin` B
        INNER JOIN `tabItem` I ON I.name = B.item_code
        WHERE B.warehouse IN ({placeholders})
          AND B.actual_qty > 0
          AND IFNULL(I.has_batch_no, 0) = 0
    """, tuple(warehouses_lista), as_dict=True)

    huerfanos_nobatch = 0
    for row in bins_erp:
        clave_erp = (row.item_code, None, row.warehouse)
        if clave_erp not in vistos_en_sap:
            huerfanos_nobatch += 1
            items_out.append({
                "item_code": row.item_code,
                "qty": row.qty,
                "warehouse": row.warehouse,
                "valuation_rate": 0,
                "has_batch": False,
                "batch_no": None,
            })
            debug_messages.append(
                f"🗑️ [sin lote] {row.item_code} | Qty {row.qty} | "
                f"{row.warehouse} no está en SAP."
            )

    debug_messages.append(
        f"🗑️ Limpieza huérfanos: {huerfanos_batch} lote(s) + "
        f"{huerfanos_nobatch} sin lote → salidas a crear."
    )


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


def get_stock_qty_no_batch(item_code, warehouse):
    qty = frappe.db.get_value(
        "Bin",
        {"item_code": item_code, "warehouse": warehouse},
        "actual_qty",
    )
    return flt(qty) if qty is not None else 0.0


def _get_batch_stock_map(keys):
    """
    keys: list of (item_code, warehouse, batch_no) tuples.
    Devuelve dict {(item_code, warehouse, batch_no): qty_neta_SLE}.
    Una sola query agrupada → eficiente para cientos de items.
    """
    if not keys:
        return {}
    items_set   = list({k[0] for k in keys})
    wh_set      = list({k[1] for k in keys})
    batch_set   = list({k[2] for k in keys})

    ph_i = ", ".join(["%s"] * len(items_set))
    ph_w = ", ".join(["%s"] * len(wh_set))
    ph_b = ", ".join(["%s"] * len(batch_set))

    rows = frappe.db.sql(f"""
        SELECT item_code, warehouse, batch_no, SUM(actual_qty) AS qty
        FROM `tabStock Ledger Entry`
        WHERE is_cancelled = 0
          AND item_code IN ({ph_i})
          AND warehouse IN ({ph_w})
          AND batch_no IN ({ph_b})
        GROUP BY item_code, warehouse, batch_no
    """, tuple(items_set + wh_set + batch_set), as_dict=True)

    return {
        (r.item_code, r.warehouse, r.batch_no): flt(r.qty or 0)
        for r in rows
    }


def _get_nobatch_stock_map(keys):
    """
    keys: list of (item_code, warehouse) tuples.
    Devuelve dict {(item_code, warehouse): qty_neta_Bin}.
    """
    if not keys:
        return {}
    items_set = list({k[0] for k in keys})
    wh_set    = list({k[1] for k in keys})

    ph_i = ", ".join(["%s"] * len(items_set))
    ph_w = ", ".join(["%s"] * len(wh_set))

    rows = frappe.db.sql(f"""
        SELECT item_code, warehouse, actual_qty AS qty
        FROM `tabBin`
        WHERE item_code IN ({ph_i})
          AND warehouse IN ({ph_w})
    """, tuple(items_set + wh_set), as_dict=True)

    return {(r.item_code, r.warehouse): flt(r.qty or 0) for r in rows}


def _ajustar_salidas_a_stock_real(items_out, debug_messages, run_id):
    """
    Antes de crear el SE Out, ajusta cantidades al stock real disponible.

    Estrategia:
      1. Agrupar por (item_code, batch_no, warehouse) — mismo key que
         ERPNext usa al validar submit.
      2. Query net stock real (SLE para batch, Bin para no-batch).
      3. Si stock_real <= 0 → omitir grupo entero.
      4. Si suma_deseada > stock_real → recortar proporcionalmente.
      5. Si suma_deseada <= stock_real → dejar tal cual.

    Garantiza que ningún SE Out exceda el stock real, evitando
    NegativeStockError.
    """
    if not items_out:
        return items_out

    grupos = defaultdict(list)
    for item in items_out:
        key = (item["item_code"], item.get("batch_no"), item["warehouse"])
        grupos[key].append(item)

    # Precargar stock real en 2 queries agrupadas (no N queries)
    batch_keys = [
        (item_code, warehouse, batch_no)
        for (item_code, batch_no, warehouse) in grupos.keys()
        if batch_no
    ]
    nobatch_keys = [
        (item_code, warehouse)
        for (item_code, batch_no, warehouse) in grupos.keys()
        if not batch_no
    ]

    stock_batch   = _get_batch_stock_map(batch_keys)
    stock_nobatch = _get_nobatch_stock_map(nobatch_keys)

    resultado = []
    ajustados = 0
    omitidos  = 0

    for (item_code, batch_no, warehouse), items in grupos.items():
        qty_deseada = sum(flt(i["qty"]) for i in items)

        if batch_no:
            stock_real = stock_batch.get((item_code, warehouse, batch_no), 0.0)
        else:
            stock_real = stock_nobatch.get((item_code, warehouse), 0.0)

        if stock_real <= 0:
            omitidos += 1
            msg = (
                f"⚠ Omitida salida {item_code} | lote={batch_no or 'N/A'} | "
                f"wh={warehouse} | stock_real={stock_real} ≤ 0 | "
                f"deseada={qty_deseada}"
            )
            debug_messages.append(msg)
            _log(run_id, msg, title_suffix="SALIDA_OMITIDA")
            continue

        if qty_deseada <= stock_real:
            resultado.extend(items)
            continue

        # Recortar proporcionalmente
        factor = stock_real / qty_deseada
        ajustados += 1
        msg = (
            f"⚠ Ajustada salida {item_code} | lote={batch_no or 'N/A'} | "
            f"wh={warehouse} | deseada={qty_deseada} → real={stock_real} "
            f"(factor={factor:.4f})"
        )
        debug_messages.append(msg)
        _log(run_id, msg, title_suffix="SALIDA_AJUSTADA")

        qty_asignada = 0.0
        for i, item in enumerate(items):
            if i == len(items) - 1:
                nueva_qty = flt(stock_real - qty_asignada, 6)
            else:
                nueva_qty = flt(flt(item["qty"]) * factor, 6)

            if nueva_qty < 1e-6:
                continue

            item_ajustado = item.copy()
            item_ajustado["qty"] = nueva_qty
            resultado.append(item_ajustado)
            qty_asignada += nueva_qty

    if ajustados or omitidos:
        _log(
            run_id,
            f"AJUSTE SALIDAS: {ajustados} ajustada(s), {omitidos} omitida(s) "
            f"de {len(grupos)} grupo(s).",
            title_suffix="SALIDA_RESUMEN",
        )

    return resultado


# =============================================================================
#  STOCK ENTRY
# =============================================================================

def _crear_por_grupos(items, tipo, debug_messages, run_id):
    """
    Crea Stock Entries homogéneos: uno para items con lote y otro para
    items sin lote. Devuelve la cantidad total de líneas creadas.
    """
    if not items:
        return 0

    if not SEPARATE_SE_BY_BATCH:
        se = crear_stock_entry_multiple(
            items, tipo=tipo, debug_messages=debug_messages,
            run_id=run_id, group_label=f"{tipo}-mixed",
        )
        return len(items) if se else 0

    con_batch = [i for i in items if i.get("has_batch")]
    sin_batch = [i for i in items if not i.get("has_batch")]
    created = 0

    if sin_batch:
        se = crear_stock_entry_multiple(
            sin_batch, tipo=tipo, debug_messages=debug_messages,
            run_id=run_id, group_label=f"{tipo}-nobatch",
        )
        if se:
            created += len(sin_batch)

    if con_batch:
        se = crear_stock_entry_multiple(
            con_batch, tipo=tipo, debug_messages=debug_messages,
            run_id=run_id, group_label=f"{tipo}-batch",
        )
        if se:
            created += len(con_batch)

    return created


def _build_item_row(item, tipo, debug_messages, run_id):
    item_code = item["item_code"]
    qty = item["qty"]
    batch_no = item.get("batch_no")
    warehouse = item["warehouse"]
    rate = item.get("valuation_rate", 0) or 0
    has_batch = item.get("has_batch", bool(batch_no))

    row = {
        "item_code": item_code,
        "qty": qty,
    }

    # Rate defensivo:
    #   - Receipt (In): si rate == 0 → allow_zero_valuation_rate
    #   - Issue  (Out): si rate == 0 → no setear basic_rate (usa valoración actual)
    if tipo == "In":
        if rate > 0:
            row["basic_rate"] = rate
        else:
            row["basic_rate"] = 0
            row["allow_zero_valuation_rate"] = 1
    else:
        if rate > 0:
            row["basic_rate"] = rate

    if has_batch and batch_no:
        row["batch_no"] = batch_no
        row["use_serial_batch_fields"] = 1

    if tipo == "In":
        row["t_warehouse"] = warehouse
    else:
        row["s_warehouse"] = warehouse

    return row


def crear_stock_entry_multiple(items, tipo="In", debug_messages=None,
                               run_id=None, group_label=None):
    run_id = run_id or _new_run_id("SE")
    group_label = group_label or tipo

    if not items:
        if debug_messages is not None:
            debug_messages.append(f"⚠ Lista {tipo} vacía. No se creó SE.")
        _log(run_id, f"SE {group_label}: lista vacía.", title_suffix="SE_EMPTY")
        return None

    tipo_entrada = "Material Receipt" if tipo == "In" else "Material Issue"

    try:
        se = frappe.new_doc("Stock Entry")
        se.stock_entry_type = tipo_entrada
        se.purpose = tipo_entrada

        for idx, item in enumerate(items, start=1):
            try:
                row = _build_item_row(item, tipo, debug_messages, run_id)
                se.append("items", row)

                if debug_messages is not None:
                    debug_messages.append(
                        f"✅ {tipo_entrada} [{group_label}] #{idx}: "
                        f"{item['item_code']} | Lote: {item.get('batch_no') or 'SIN LOTE'} | "
                        f"Qty: {item['qty']} | Rate: {item.get('valuation_rate', 0)} | "
                        f"{item['warehouse']}"
                    )

            except Exception as item_error:
                msg = (
                    f"Error armando ítem #{idx} [{group_label}]\n"
                    f"Item: {item.get('item_code')}\n"
                    f"Lote: {item.get('batch_no')}\n"
                    f"Cantidad: {item.get('qty')}\n"
                    f"Bodega: {item.get('warehouse')}\n"
                    f"Detalle: {item_error}"
                )
                _log(run_id, msg + "\n" + traceback.format_exc(),
                     title_suffix="SE_ITEM_FAIL", level="error")
                if debug_messages is not None:
                    debug_messages.append("❌ " + msg)
                raise

        if not se.items:
            _log(run_id, f"SE {group_label}: sin items luego de append.",
                 title_suffix="SE_EMPTY")
            if debug_messages is not None:
                debug_messages.append(f"✗ No se agregó ningún ítem al SE {tipo_entrada}.")
            return None

        se.flags.ignore_permissions = True
        _log(run_id, f"SE {group_label}: insert() n={len(se.items)}",
             title_suffix="SE_INSERT")
        se.insert(ignore_permissions=True)
        _log(run_id, f"SE {group_label}: insert OK name={se.name}; submit()...",
             title_suffix="SE_SUBMIT")
        se.submit()
        _log(run_id, f"SE {group_label}: submit OK name={se.name}",
             title_suffix="SE_OK")

        if debug_messages is not None:
            debug_messages.append(
                f"🚚 Stock Entry creado: {se.name} ({tipo_entrada}, {group_label}) "
                f"con {len(se.items)} ítems."
            )
        return se

    except Exception as e:
        _log(
            run_id,
            f"SE {group_label}: FALLO tipo={tipo_entrada} n={len(items)}\n"
            f"{traceback.format_exc()}",
            title_suffix="SE_FAIL",
            level="error",
        )
        if debug_messages is not None:
            debug_messages.append(f"❌ SE {group_label} FALLO: {e}")
        raise