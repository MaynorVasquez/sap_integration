import frappe
import json
import traceback
import hashlib
from sap_integration.utils.procesar_empresa_individual import procesar_empresa_individual


@frappe.whitelist()
def sincronizar_bom_sap(docname=None):
    doctype_logs   = "Sincronizacion BOM SAP"
    doctype_target = "BOM"
    doctype_mapeo  = "Mapeo lista de materiales SAP"
    key_sap        = "TreeCode"
    key_erpnext    = "item"
    campos_delta = {
        "create_date": "U_CreationDate", # Nombre del campo en SAP para fecha de creación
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


def _item_esta_deshabilitado(item_name):
    return bool(frappe.db.get_value("Item", item_name, "disabled"))


def _safe_log(message, title, sap_id=None):
    """Logger que NUNCA lanza excepción (título ≤ 140 chars)."""
    try:
        safe_title = (title or f"Sync BOM {sap_id or ''}").strip()[:140]
        frappe.log_error(message=message, title=safe_title)
    except Exception as log_exc:
        print(f"[_safe_log FALLÓ] title='{safe_title}': {log_exc}")
        print(f"[_safe_log mensaje] {message}")


def calcular_hash_bom(lista_mapeo, campos_head, campos_lineas):
    cabecera_relevante = {"item": lista_mapeo.get("TreeCode")}
    lineas = []
    for linea in (lista_mapeo.get("ProductTreeLines") or []):
        lineas.append({
            erp_field: linea.get(sap_field)
            for erp_field, sap_field in campos_lineas.items()
        })
    lineas.sort(key=lambda x: str(x.get("item_code", "")))
    payload = {"head": cabecera_relevante, "lines": lineas}
    serialized = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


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
                    title="BOM sin código SAP",
                )
                errores += 1
                continue

            # ---------- Cabecera: resolver y validar ítem terminado ----------
            item_code_sap     = lista_mapeo.get("TreeCode")
            ItemCode_ERPNEXT  = _resolver_item_erpnext(item_code_sap, company)

            if not ItemCode_ERPNEXT:
                _safe_log(
                    message=json.dumps(lista_mapeo, indent=2, default=str),
                    title=f"Sin ítem ERPNext (TreeCode {item_code_sap})",
                    sap_id=sap_id,
                )
                errores += 1
                continue

            if _item_esta_deshabilitado(ItemCode_ERPNEXT):
                _safe_log(
                    message=f"El ítem terminado {ItemCode_ERPNEXT} "
                            f"(TreeCode {item_code_sap}) está deshabilitado en ERPNext.",
                    title=f"BOM {sap_id}: cabecera deshabilitada",
                    sap_id=sap_id,
                )
                errores += 1
                continue

            # ---------- Líneas ----------
            items        = []
            linea_error  = None
            for linea in (lista_mapeo.get("ProductTreeLines") or []):
                linea_sap_code = linea.get("ItemCode")
                linea_erp      = _resolver_item_erpnext(linea_sap_code, company)

                if not linea_erp:
                    linea_error = f"Línea {linea_sap_code}: sin ítem ERPNext en {company}"
                    break
                if _item_esta_deshabilitado(linea_erp):
                    linea_error = f"Línea {linea_erp} deshabilitada"
                    break

                item_data = {}
                for erp_field, sap_field in campos_lineas.items():
                    if erp_field in ("item_code", "item"):
                        continue
                    item_data[erp_field] = linea.get(sap_field)
                item_data["item_code"] = linea_erp
                items.append(item_data)

            if linea_error:
                _safe_log(
                    message=json.dumps(lista_mapeo, indent=2, default=str),
                    title=f"BOM {sap_id}: {linea_error}",
                    sap_id=sap_id,
                )
                errores += 1
                continue

            if not items:
                _safe_log(
                    message=json.dumps(lista_mapeo, indent=2, default=str),
                    title=f"BOM {sap_id}: sin líneas",
                    sap_id=sap_id,
                )
                errores += 1
                continue

            # ---------- Cabecera mapeada ----------
            dato_lista = {}
            for erp_field, sap_field in campos_head.items():
                if erp_field == "item":
                    continue
                dato_lista[erp_field] = lista_mapeo.get(sap_field)
            dato_lista["item"]    = ItemCode_ERPNEXT
            dato_lista["company"] = company
            dato_lista["items"]   = items

            # ---------- Hash / existente ----------
            hash_actual = calcular_hash_bom(lista_mapeo, campos_head, campos_lineas)

            filtros = {"company": company}
            filtros[erp_key_field] = (
                ItemCode_ERPNEXT if erp_key_field == "item" else sap_id
            )

            existente = frappe.get_all(doctype, filters=filtros, limit=1)

            if existente:
                doc = frappe.get_doc(doctype, existente[0]["name"])

                if doc.get("custom_sap_bom_hash") == hash_actual:
                    print(f"{sap_id} sin cambios, se omite")
                    omitidos += 1
                    continue

                if doc.docstatus == 0:
                    for field, value in dato_lista.items():
                        if field == "items":
                            continue
                        setattr(doc, field, value)
                    doc.set("items", [])
                    for it in items:
                        doc.append("items", it)
                    doc.custom_sap_bom_hash = hash_actual
                    doc.flags.ignore_permissions = True
                    doc.save()
                    doc.submit()
                else:
                    # Versionado: copiar, REEMPLAZAR datos e items, insertar
                    nuevo = frappe.copy_doc(doc)
                    nuevo.custom_sap_bom_hash = hash_actual
                    for field, value in dato_lista.items():
                        if field == "items":
                            continue
                        setattr(nuevo, field, value)
                    nuevo.set("items", [])
                    for it in items:
                        nuevo.append("items", it)
                    nuevo.insert(ignore_permissions=True)
                    nuevo.submit()
                    frappe.db.set_value("BOM", doc.name, "is_active", 0)

                frappe.db.commit()
                print(f"{sap_id} (actualizado)")
            else:
                dato_lista["custom_sap_bom_hash"] = hash_actual
                doc = frappe.get_doc({"doctype": doctype, **dato_lista})
                doc.insert(ignore_permissions=True)
                doc.submit()
                frappe.db.commit()
                print(f"{sap_id} (creado y enviado)")

            procesados += 1

        except Exception as e:
            # Rollback de esta iteración, no de todo
            try:
                frappe.db.rollback()
            except Exception:
                pass

            _safe_log(
                message=f"Error procesando BOM {sap_id}:\n\n{traceback.format_exc()}",
                title=f"Sync BOM {sap_id}",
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