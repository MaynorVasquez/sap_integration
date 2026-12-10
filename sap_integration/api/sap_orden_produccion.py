import frappe
import json
import traceback
import hashlib
from frappe.utils import get_datetime
from sap_integration.utils.procesar_empresa_individual import procesar_empresa_individual


@frappe.whitelist()
def sincronizar_orden_produccion(docname=None):
    doctype_logs   = "Sincronizacion orden de fabricacion SAP"
    doctype_target = "Work Order"
    doctype_mapeo  = "Mapeo orden de fabricacion"
    key_sap        = "AbsoluteEntry"
    key_erpnext    = "custom_docentry"
    campos_delta = {
        "create_date": "CreationDate", # Nombre del campo en SAP para fecha de creación
        "create_time": "U_DocTime",      # Nombre del campo en SAP para hora de creación
        "update_date": "U_UpdateDate",   # Nombre del campo en SAP para fecha de actualización
        "update_time": "U_UpdateTime"    # Nombre del campo en SAP para hora de actualización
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
            campos_delta = campos_delta
        )
        resultados.append({
            "company":   empresa.company,
            "endpoint":  empresa.endpoint,
            "resultado": resultado,
        })

    return resultados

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

def _item_esta_deshabilitado(item_name):
    return bool(frappe.db.get_value("Item", item_name, "disabled"))

def _resolver_almacen_erpnext(warehouse_sap, company):
    """
    Resuelve el código de almacén SAP ('64', '17', etc.) al 'name'
    del Warehouse en ERPNext, buscando por custom_warehousecode + company.
    Retorna None si no lo encuentra.
    """
    if not warehouse_sap:
        return None

    return frappe.db.get_value(
        "Warehouse",
        filters={
            "custom_warehousecode": warehouse_sap,
            "company": company,
        },
        fieldname="name",
    )

def _safe_log(message, title, sap_id=None):
    try:
        safe_title = (title or f"Sync WO {sap_id or ''}").strip()[:140]
        frappe.log_error(message=message, title=safe_title)
    except Exception as log_exc:
        print(f"[_safe_log FALLÓ] title='{safe_title}': {log_exc}")
        print(f"[_safe_log mensaje] {message}")


def _calcular_hash_wo(lista_mapeo, campos_head, campos_lineas):
    """Hash estable para detectar cambios reales en la orden de fabricación."""
    cabecera = {k: lista_mapeo.get(v) for k, v in campos_head.items()}
    lineas = []
    for linea in (lista_mapeo.get("ProductionOrderLines") or []):
        lineas.append({
            erp_field: linea.get(sap_field)
            for erp_field, sap_field in campos_lineas.items()
        })
    lineas.sort(key=lambda x: str(x.get("item_code", "")))
    payload = {"head": cabecera, "lines": lineas}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

def _obtener_bom_activo(production_item, company):
    """Devuelve el BOM activo y por defecto del ítem en la compañía, si existe."""
    bom = frappe.get_all(
        "BOM",
        filters={
            "item": production_item,
            "company": company,
            "docstatus": 1,
            "is_active": 1,
            "is_default": 1,
        },
        fields=["name"],
        limit=1,
    )
    if bom:
        return bom[0]["name"]

    # Fallback: cualquier BOM activo enviado
    bom = frappe.get_all(
        "BOM",
        filters={"item": production_item, "company": company, "docstatus": 1, "is_active": 1},
        fields=["name"],
        limit=1,
    )
    return bom[0]["name"] if bom else None

def _parse_sap_datetime(valor):
    """
    Convierte una fecha ISO 8601 de SAP ('2026-11-23T00:00:00Z') a un
    datetime NAIVE (sin tzinfo) que MySQL/Frappe acepta en columnas DATETIME.
    """
    if not valor:
        return None

    dt = get_datetime(valor)

    # Quitar tzinfo si viene con zona horaria (Z / +00:00 / etc.)
    if dt is not None and dt.tzinfo is not None:
        dt = dt.replace(tzinfo=None)

    return dt

def _get_item_stock_uom(item_code):
    """Devuelve el stock_uom (UOM por defecto) del Item en ERPNext."""
    if not item_code:
        return None
    return frappe.db.get_value("Item", item_code, "stock_uom")

# ---------------------------------------------------------------------------
# Proceso principal
# ---------------------------------------------------------------------------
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
            if not sap_id:
                _safe_log(
                    message=json.dumps(lista_mapeo, indent=2, default=str),
                    title="WO sin DocEntry SAP",
                )
                errores += 1
                continue

            # ---------- 1. Ítem terminado ----------
            item_code_sap    = lista_mapeo.get("ItemNo")
            ItemCode_ERPNEXT = _resolver_item_erpnext(item_code_sap, company)

            if not ItemCode_ERPNEXT:
                _safe_log(
                    message=json.dumps(lista_mapeo, indent=2, default=str),
                    title=f"WO {sap_id}: sin ítem ERPNext ({item_code_sap})",
                    sap_id=sap_id,
                )
                errores += 1
                continue

            # ---------- 2. BOM fantasma (solo para satisfacer ERPNext) ----------
            bom_no = _obtener_bom_activo(ItemCode_ERPNEXT, company)
            if not bom_no:
                _safe_log(
                    message=f"No existe BOM activo para {ItemCode_ERPNEXT} en {company}",
                    title=f"WO {sap_id}: sin BOM",
                    sap_id=sap_id,
                )
                errores += 1
                continue

            # ---------- 3. Cabecera mapeada (qty, fechas, etc.) ----------
            dato_lista = {}
            for erp_field, sap_field in campos_head.items():

                # Campos que NUNCA vienen del mapeo de cabecera
                if erp_field in ("production_item", "bom_no", "company",
                                "required_items", "from_bom"):
                    continue

                valor = lista_mapeo.get(sap_field)

                # ---- Conversión de fechas/horas ISO 8601 → datetime de Frappe ----
                if erp_field in ("planned_start_date", "planned_end_date", "expected_delivery_date"):
                    if valor:
                        valor = _parse_sap_datetime(valor)

                # Traducir códigos SAP → names de ERPNext
                if erp_field in ("source_warehouse", "fg_warehouse"):
                    almacen = _resolver_almacen_erpnext(valor, company)
                    if not almacen:
                        _safe_log(
                            message=f"Almacén SAP '{valor}' no encontrado en ERPNext ({company})",
                            title=f"WO {sap_id}: {erp_field} sin resolver",
                            sap_id=sap_id,
                        )
                        # Decisión: si falta un almacén obligatorio, saltar el WO
                        if erp_field in ("fg_warehouse", "wip_warehouse"):
                            raise ValueError(f"Almacén obligatorio no resuelto: {erp_field}={valor}")
                        continue  # scrap/source son opcionales, se omiten si no resuelven
                    valor = almacen

                dato_lista[erp_field] = valor   # ✅ usas el valor (posiblemente traducido)

            dato_lista["production_item"] = ItemCode_ERPNEXT
            dato_lista["bom_no"]          = bom_no
            dato_lista["company"]         = company
            dato_lista["from_bom"]        = 0
            dato_lista["stock_uom"]       = _get_item_stock_uom(ItemCode_ERPNEXT)

            # ---------- 4. required_items DESDE SAP (ProductionOrderLines) ----------
            required_items = []
            for linea in (lista_mapeo.get("ProductionOrderLines") or []):
                linea_sap_code = linea.get("ItemNo")
                linea_erp      = _resolver_item_erpnext(linea_sap_code, company)
                
                if not linea_erp:
                    _safe_log(
                        message=f"Línea {linea_sap_code} sin ítem ERPNext en {company}",
                        title=f"WO {sap_id}: línea sin ítem",
                        sap_id=sap_id,
                    )
                    continue

                item_data = {}
                item_data["stock_uom"]  = _get_item_stock_uom(linea_sap_code)
                for erp_field, sap_field in campos_lineas.items():
                    if erp_field in ("item_code", "item"):
                        continue
        
                    valor = linea.get(sap_field)

                    # Almacén: traducir código SAP → name ERPNext
                    if erp_field == "source_warehouse":
                        valor = _resolver_almacen_erpnext(valor, company) or valor

                    item_data[erp_field] = valor

                item_data["item_code"] = linea_erp
                required_items.append(item_data)

            if not required_items:
                _safe_log(
                    message=json.dumps(lista_mapeo, indent=2, default=str),
                    title=f"WO {sap_id}: sin required_items",
                    sap_id=sap_id,
                )
                errores += 1
                continue

            dato_lista["required_items"] = required_items

            # ---------- 5. Hash / existente ----------
            hash_actual = _calcular_hash_wo(lista_mapeo, campos_head, campos_lineas)

            filtros = {"company": company, 
                        erp_key_field: sap_id,
                        "docstatus": ["!=", 2]}
            existente = frappe.get_all(doctype, filters=filtros, limit=1)

            if existente:
                doc = frappe.get_doc(doctype, existente[0]["name"])

                if doc.get("custom_sap_wo_hash") == hash_actual:
                    omitidos += 1
                    print(f"WO {sap_id} sin cambios, se omite")
                    continue

                # -------- WO en borrador → actualizar y enviar --------
                if doc.docstatus == 0:
                    for field, value in dato_lista.items():
                        if field in ("doctype", "required_items"):
                            continue
                        setattr(doc, field, value)
                    doc.set("required_items", [])
                    for it in required_items:
                        doc.append("required_items", it)
                    doc.custom_sap_wo_hash = hash_actual
                    doc.flags.ignore_permissions = True
                    doc.save()
                    doc.submit()
                    print(f"WO {sap_id} (actualizada y enviada)")

                # -------- WO YA enviada → intentar actualizar in-place --------
                elif doc.docstatus == 1:
                    try:
                        _actualizar_wo_enviada(doc, dato_lista, required_items, hash_actual)
                        print(f"WO {sap_id} (actualizada in-place)")
                    except ValueError as e:
                        # No es seguro modificar → log y NO tocar la WO
                        _safe_log(
                            message=str(e),
                            title=f"WO {sap_id}: no se puede actualizar in-place",
                            sap_id=sap_id,
                        )
                        errores += 1
                        continue
                    except Exception:
                        # Cualquier otro fallo inesperado → log completo
                        _safe_log(
                            message=f"Error actualizando WO {sap_id}:\n\n{traceback.format_exc()}",
                            title=f"Sync WO {sap_id}: update in-place falló",
                            sap_id=sap_id,
                        )
                        errores += 1
                        continue

                # -------- WO cancelada (docstatus=2) → recrear --------
                else:
                    nuevo = frappe.copy_doc(doc)
                    nuevo.docstatus          = 0
                    nuevo.custom_sap_wo_hash = hash_actual
                    for field, value in dato_lista.items():
                        if field in ("doctype", "required_items"):
                            continue
                        setattr(nuevo, field, value)
                    nuevo.set("required_items", [])
                    for it in required_items:
                        nuevo.append("required_items", it)
                    nuevo.insert(ignore_permissions=True)
                    nuevo.submit()
                    print(f"WO {sap_id} (recreada desde cancelada)")

                frappe.db.commit()
                procesados += 1
            else:
                dato_lista["custom_sap_wo_hash"] = hash_actual
                doc = frappe.get_doc({"doctype": doctype, **dato_lista})
                doc.insert(ignore_permissions=True)
                doc.submit()
                frappe.db.commit()
                print(f"WO {sap_id} (creado y enviado)")

            procesados += 1

        except Exception:
            try:
                frappe.db.rollback()
            except Exception:
                pass
            _safe_log(
                message=f"Error procesando WO {sap_id}:\n\n{traceback.format_exc()}",
                title=f"Sync WO {sap_id}",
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



def _actualizar_wo_enviada(doc, dato_lista, required_items, hash_actual):
    """
    Actualiza una WO ya enviada (docstatus=1) sin crear una nueva.
    Solo modifica lo que es seguro modificar. Lanza ValueError si no lo es.
    """
    nueva_qty     = dato_lista.get("qty")
    produced_qty  = doc.produced_qty or 0

    # 1) qty del header
    if nueva_qty is not None and nueva_qty < produced_qty:
        raise ValueError(
            f"No se puede reducir qty a {nueva_qty}: "
            f"ya hay {produced_qty} producidas en {doc.name}"
        )

    # 2) required_items: diff por item_code
    nuevos = {it["item_code"]: it for it in required_items}

    # 2.a) Recorrer las que ya están
    for r in list(doc.required_items):
        if r.item_code in nuevos:
            nueva_req    = nuevos[r.item_code].get("required_qty", r.required_qty)
            transferred  = r.transferred_qty or 0
            consumed     = r.consumed_qty    or 0

            if nueva_req < transferred:
                raise ValueError(
                    f"{r.item_code}: nueva required_qty {nueva_req} "
                    f"< transferred_qty {transferred} en {doc.name}"
                )
            if nueva_req < consumed:
                raise ValueError(
                    f"{r.item_code}: nueva required_qty {nueva_req} "
                    f"< consumed_qty {consumed} en {doc.name}"
                )

            r.required_qty = nueva_req
            # Sobrescribir otros campos del mapping (warehouse, uom, stock_uom, etc.)
            for k, v in nuevos[r.item_code].items():
                if k in ("item_code", "required_qty"):
                    continue
                if hasattr(r, k):
                    setattr(r, k, v)

            del nuevos[r.item_code]
        else:
            # Ya no viene de SAP → intentar eliminarla
            if (r.transferred_qty or 0) > 0 or (r.consumed_qty or 0) > 0:
                raise ValueError(
                    f"{r.item_code}: tiene movimientos "
                    f"(transferred={r.transferred_qty}, consumed={r.consumed_qty}), "
                    f"no se puede eliminar de {doc.name}"
                )
            doc.remove(r)

    # 2.b) Agregar las nuevas
    for it in nuevos.values():
        doc.append("required_items", it)

    # 3) Header: el resto de campos (fechas, almacenes, etc.)
    for field, value in dato_lista.items():
        if field in ("doctype", "required_items", "qty"):
            continue
        setattr(doc, field, value)

    # 4) Activar el flag + persistir
    if nueva_qty is not None:
        doc.qty = nueva_qty
    doc.update_planned_qty  = 1
    doc.custom_sap_wo_hash  = hash_actual

    doc.flags.ignore_permissions = True
    # Por si 'qty' tuviera allow_on_submit=0 en tu instalación:
    doc.flags.ignore_validate_update_after_submit = True

    doc.save()
    doc.reload()