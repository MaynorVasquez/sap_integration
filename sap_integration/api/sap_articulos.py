import frappe
from frappe import _
import json
import traceback  # Importación añadida
from datetime import datetime
from frappe.utils import get_datetime, getdate, today, nowdate, add_days,flt
from sap_integration.utils.procesar_empresa_individual import procesar_empresa_individual
from sap_integration.api.sap_lista_precio import sincronizar_lista_precio
# from sap_integration.api.last_update import sync_tracker, sync_tracker_update


@frappe.whitelist()

def sincronizar_lista_articulos(docname=None):
    doctype_logs = "Sincronizacion Articulos SAP"
    doctype_target =  "Item"
    doctype_mapeo = "Mapeo Articulo SAP"
    key_erpnext = "custom_itemcode"
    key_sap = "ItemCode"
    campos_delta = {
        "create_date": "CreateDate", # Nombre del campo en SAP para fecha de creación
        "create_time": "CreateTime",      # Nombre del campo en SAP para hora de creación
        "update_date": "UpdateDate",   # Nombre del campo en SAP para fecha de actualización
        "update_time": "UpdateTime"    # Nombre del campo en SAP para hora de actualización
    }

    config = frappe.get_doc(doctype_mapeo, docname)

    resultados = []

    for empresa in config.company_detalle:
        resultado = procesar_empresa_individual(config, 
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
            "company": empresa.company,
            "endpoint": empresa.endpoint,
            "resultado": resultado
        })

    return resultados

def _parse_sap_datetime(valor):
    if not valor:
        return None
    try:
        dt = get_datetime(valor)
    except Exception:
        return None
    if dt is not None and dt.tzinfo is not None:
        dt = dt.replace(tzinfo=None)
    return dt


def _coerce_sap_value(valor, erp_field, doctype="Item"):
    """
    Convierte valores de SAP B1 Service Layer al tipo real del campo ERPNext,
    usando la metadata del doctype destino.
    - "tYES" → 1, "tNO" → 0 (Check)
    - Fechas ISO → date/datetime según el fieldtype
    - Números como string → float/int según el fieldtype
    - Strings en blanco → None
    """
    if valor is None:
        return None

    if isinstance(valor, str):
        if valor.strip() == "":
            return None
        if valor == "tYES":
            return 1
        if valor == "tNO":
            return 0

    try:
        field_meta = frappe.get_meta(doctype).get_field(erp_field)
    except Exception:
        field_meta = None
    fieldtype = field_meta.fieldtype if field_meta else None

    # Fechas
    if fieldtype == "Date":
        dt = _parse_sap_datetime(valor)
        return dt.date() if dt else None

    if fieldtype == "Datetime":
        return _parse_sap_datetime(valor)

    # Numéricos
    if fieldtype in ("Float", "Currency", "Percent"):
        try:
            return flt(valor)
        except Exception:
            return valor

    if fieldtype in ("Int", "Check"):
        try:
            return int(float(valor))
        except Exception:
            return valor

    return valor

def procesar_datos(registros_sap, mapeo_lista, doctype, company,debug_messages):
    sap_key_field = mapeo_lista["key_field"]  
    erp_key_field = mapeo_lista["erp_key_field"]
    processed = 0
    failed = 0
    for lista_mapeo in registros_sap:
        try:     
            sap_id = lista_mapeo.get(sap_key_field)
            doctype_synctracker = "SAP Sync Tracker Items"
            doctype_syncrecord = "SAP Sync Record Items"
            
            # Obtener campos de fecha y hora de actualización o creación
            update_date = (lista_mapeo.get("UpdateDate") or "").split("T")[0]
            update_time = lista_mapeo.get("UpdateTime") or ""

            if not update_date or not update_time:
                update_date = (lista_mapeo.get("CreateDate") or "").split("T")[0]
                update_time = lista_mapeo.get("CreateTime") or ""

            update_datetime = None
            update_str = f"{update_date} {update_time}".strip()
            if update_str:
                try:
                    update_datetime = datetime.strptime(update_str, "%Y-%m-%d %H:%M:%S")
                except Exception:
                    frappe.log_error(
                        message=traceback.format_exc(),
                        title=f"Sync Item {sap_id}: fecha inválida '{update_str}'",
                    )
            
            # # Convertir a datetime
            update_str = f"{update_date} {update_time}"
            try:
                update_datetime = datetime.strptime(update_str, "%Y-%m-%d %H:%M:%S")
            except Exception as e:
                frappe.log_error("Error al convertir datetime", f"{update_str}\n{traceback.format_exc()}")
                return None, "Error al convertir la fecha de actualización"
            print(f"valor erp_key_field: {erp_key_field}")
            dato_existente = frappe.db.sql("""
                SELECT T0.name
                FROM `tabItem` T0
                INNER JOIN `tabItem Default` T1
                    ON T0.name = T1.parent
                WHERE T0.{erp_key_field} = %s
                AND T1.company = %s
                LIMIT 1
            """.format(erp_key_field=erp_key_field), (sap_id, company), as_dict=True)
            
            codigo_grupo_articulo = lista_mapeo.get("ItemsGroupCode")

            grupo_articulo = frappe.db.get_value(
                "Item Group",
                filters={"custom_number": codigo_grupo_articulo, "custom_company": company},
                fieldname="name"
            )
            
            InventoryUoMEntry = lista_mapeo.get("InventoryUoMEntry")
            InventoryUoMEntry_uom = frappe.get_value(
                "UOM",
                filters={"custom_absentry": InventoryUoMEntry, "custom_company": company},
                fieldname="name"
            )

            DefaultPurchasingUoMEntry = lista_mapeo.get("DefaultPurchasingUoMEntry")
            DefaultPurchasingUoMEntry_uom = frappe.get_value(
                "UOM",
                filters={"custom_absentry": DefaultPurchasingUoMEntry, "custom_company": company},
                fieldname="name"
            )

            DefaultSalesUoMEntry = lista_mapeo.get("DefaultSalesUoMEntry")
            DefaultSalesUoMEntry_uom = frappe.get_value(
                "UOM",
                filters={"custom_absentry": DefaultSalesUoMEntry, "custom_company": company},
                fieldname="name"
            )

            # 1. Obtener datos básicos
            campos = mapeo_lista.get("sap_fields", {}).get("head", {})
            company_abbr = frappe.get_value("Company", company, "abbr")

            dato_lista = {}
            nuevo_nombre = None

            # 2. Mapear campos y preparar el nombre
            for erp_field, sap_field in campos.items():
                valor = lista_mapeo.get(sap_field)

                # ---------- Casos especiales: SIEMPRE aplican, con o sin valor ----------
                if erp_field == "name":
                    if valor:
                        nuevo_nombre = f"{company_abbr} - {valor}"
                    continue

                if erp_field == "item_code":
                    if valor:
                        dato_lista["item_code"] = f"{company_abbr} - {valor}"
                    continue

                if erp_field == "disabled":
                    # tYES en SAP = válido/activo → disabled = 0
                    # tNO  en SAP = inválido/inactivo → disabled = 1
                    if valor == "tYES":
                        dato_lista["disabled"] = 0
                    elif valor == "tNO":
                        dato_lista["disabled"] = 1
                    continue

                if erp_field == "has_batch_no":
                    if valor == "tYES":
                        dato_lista["has_batch_no"] = 1
                    elif valor == "tNO":
                        dato_lista["has_batch_no"] = 0
                    continue

                if erp_field == "item_group":
                    if grupo_articulo:
                        dato_lista["item_group"] = grupo_articulo
                    continue

                if erp_field == "stock_uom":
                    if InventoryUoMEntry_uom:
                        dato_lista["stock_uom"] = InventoryUoMEntry_uom
                    continue

                if erp_field == "weight_uom":
                    if InventoryUoMEntry_uom:
                        dato_lista["weight_uom"] = InventoryUoMEntry_uom
                    continue

                if erp_field == "purchase_uom":
                    if DefaultPurchasingUoMEntry_uom:
                        dato_lista["purchase_uom"] = DefaultPurchasingUoMEntry_uom
                    continue

                if erp_field == "sales_uom":
                    if DefaultSalesUoMEntry_uom:
                        dato_lista["sales_uom"] = DefaultSalesUoMEntry_uom
                    continue

                # ---------- Campos normales ----------
                if valor is not None:
                    dato_lista[erp_field] = _coerce_sap_value(valor, erp_field, doctype="Item")
            warehouse = frappe.get_value(
                "Warehouse",
                {"company": company, "is_group": 0},
                "name"
            )
            print(f"El Valor encontrado es: {dato_existente}")
            if dato_existente:

                doc = frappe.get_doc(doctype, dato_existente[0].name)

                # --- NUEVO: proteger cambio de stock_uom si ya hay transacciones ---
                if "stock_uom" in dato_lista and dato_lista["stock_uom"] != doc.stock_uom:
                    tiene_movimientos = frappe.db.exists(
                        "Stock Ledger Entry", {"item_code": doc.name, "is_cancelled": 0}
                    )
                    if tiene_movimientos:
                        dato_lista.pop("stock_uom", None)
                        debug_messages.append(
                            f"[{doc.name}] stock_uom NO actualizado: el ítem ya tiene transacciones"
                        )

                for campo, valor in dato_lista.items():
                    if campo != "name":
                        doc.set(campo, valor)
                
                print(f"Update --> {nuevo_nombre}")           

                
                if nuevo_nombre and doc.name != nuevo_nombre:
                    if not frappe.db.exists(doctype, nuevo_nombre):
                        frappe.rename_doc(doctype, doc.name, nuevo_nombre, force=True)
                        doc = frappe.get_doc(doctype, nuevo_nombre)
                
                doc.flags.ignore_permissions = True 
                doc.save()
                frappe.db.commit()
                processed += 1
                # sync_tracker_update(doctype_synctracker, nuevo_nombre, company,update_datetime)
                sincronizar_uoms(doc, lista_mapeo, company)
                sincronizar_articulo_precio(nuevo_nombre, lista_mapeo, company)
            else:
                # Crear nuevo documento
                doc_data = {
                    "doctype": doctype,
                    **dato_lista,
                    "item_defaults": []
                }
                if nuevo_nombre:
                    doc_data["item_code"] = nuevo_nombre

                if warehouse:
                    doc_data["item_defaults"].append({
                        "company": company,
                        "default_warehouse": warehouse
                    })

                print(f"Insert -->{nuevo_nombre}")
                doc = frappe.get_doc(doc_data)
                doc.flags.ignore_permissions = True 
                doc.insert()
                frappe.db.commit()
                processed += 1
                # sync_tracker_update(doctype_synctracker, nuevo_nombre, company,update_datetime)        
        except Exception as e:
            # Log seguro: title truncado a 140 y siempre con mensaje
            try:
                failed += 1
                title = f"Sync Item {sap_id}: error"[:140]
                message = (
                    f"Error procesando artículo SAP {sap_id} (company={company}):\n"
                    f"{type(e).__name__}: {e}\n\n"
                    f"{traceback.format_exc()}"
                )
                frappe.log_error(message=message, title=title)
            except Exception:
                # Nunca dejar que el log rompa el bucle
                frappe.logger("sap_integration").exception(
                    f"Fallo log_error para SAP ID {sap_id}"
                )

            debug_messages.append(f"Error en {sap_id}: {type(e).__name__}: {e}")
            continue
    return {
        "processed": processed,
        "failed": failed,
        "complete": failed == 0,
    }

def sincronizar_uoms(item_doc, lista_mapeo, company):
    try:
        # 1. Extraer todos los UoMPrices de forma plana y eficiente
        uom_prices_raw = [
            uom for price in lista_mapeo.get("ItemPrices", []) 
            for uom in price.get("UoMPrices", []) 
            if uom.get("UoMEntry")
        ]

        if not uom_prices_raw:
            return

        # 2. OPTIMIZACIÓN SQL: Buscar todos los UOMs de una sola vez
        uom_ids = [u.get("UoMEntry") for u in uom_prices_raw]
        
        uoms_erp_data = frappe.get_all("UOM", 
            filters={
                "custom_absentry": ["in", uom_ids],
                "custom_company": company
            }, 
            fields=["name", "custom_absentry"]
        )
        
        # Crear mapa de búsqueda rápida {absentry: name_erp}
        uom_map = {d.custom_absentry: d.name for d in uoms_erp_data}

        # 3. Preparar set de UOMs ya existentes en el ítem para evitar duplicados
        uoms_actuales = {row.uom for row in item_doc.uoms}
        hay_cambios = False

        for uom_price in uom_prices_raw:
            abs_entry = uom_price.get("UoMEntry")
            uom_name_erp = uom_map.get(abs_entry)

            if uom_name_erp and uom_name_erp not in uoms_actuales:
                item_doc.append("uoms", {
                    "uom": uom_name_erp,
                    "conversion_factor": float(uom_price.get("Factor", 1.0)) or 1.0
                })
                uoms_actuales.add(uom_name_erp) # Evitar duplicados si SAP envía la misma UOM dos veces
                hay_cambios = True

        # Solo guardamos si realmente agregamos algo
        if hay_cambios:
            item_doc.flags.ignore_permissions = True 
            item_doc.save()
            frappe.db.commit()

    except Exception as e:
        frappe.log_error(f"Error sincronizando UOMs para {item_doc.name}: {str(e)}")


def sincronizar_articulo_precio(item_code, lista_mapeo, company):

    try:
        if not item_code:
            frappe.log_error("Item code vacío al sincronizar precios")
            return

        # Validar que el item exista
        if not frappe.db.exists("Item", item_code):
            frappe.log_error(f"Item no existe en ERPNext: {item_code}")
            return

        item_prices = lista_mapeo.get("ItemPrices", [])
        inv_uom_entry = lista_mapeo.get("InventoryUoMEntry")

        uom_por_defecto = frappe.get_value(
            "UOM",
            filters={"custom_absentry": inv_uom_entry, "custom_company": company},
            fieldname="name"
        )

        for precio in item_prices:
            try:
                price_list_id = precio.get("PriceList")

                if price_list_id == -1:
                    continue

                price_list_name = frappe.get_value(
                    "Price List",
                    filters={
                        "custom_pricelistno": price_list_id,
                        "custom_company": company
                    },
                    fieldname="name"
                )

                if not price_list_name:
                    sincronizar_lista_precio()

                    price_list = frappe.get_all(
                        "Price List",
                        filters={"custom_sap_pricelist": price_list_id},
                        fields=["name"],
                        limit=1
                    )

                    if not price_list:
                        frappe.log_error(
                            f"Lista de precios SAP {price_list_id} no encontrada"
                        )
                        continue

                    price_list_name = price_list[0].name

                moneda = precio.get("Currency", "QTZ")
                precio_base = precio.get("Price")
                uom_prices = precio.get("UoMPrices", [])

                if moneda == "QTZ":
                    moneda = "GTQ"

                # Precio base
                if precio_base is not None and uom_por_defecto:
                    insertar_o_actualizar_item_price({
                        "item_code": item_code,
                        "price_list": price_list_name,
                        "price_list_rate": precio_base,
                        "uom": uom_por_defecto,
                        "currency": moneda
                    })

                # Precios por UOM
                for uom in uom_prices:
                    uom_entry = uom.get("UoMEntry")
                    precio_uom = uom.get("Price")
                    moneda_uom = uom.get("Currency", "QTZ")

                    if moneda_uom == "QTZ":
                        moneda_uom = "GTQ"

                    if uom_entry and precio_uom:
                        uom_doc = frappe.get_all(
                            "UOM",
                            filters={
                                "custom_absentry": uom_entry,
                                "custom_company": company
                            },
                            fields=["name"],
                            limit=1
                        )

                        if uom_doc:
                            insertar_o_actualizar_item_price({
                                "item_code": item_code,
                                "price_list": price_list_name,
                                "price_list_rate": precio_uom,
                                "uom": uom_doc[0].name,
                                "currency": moneda_uom
                            })

            except Exception as e:
                frappe.log_error(
                    f"Error procesando precio {precio.get('PriceList')} para item {item_code}: {str(e)}"
                )
                continue

    except Exception as e:
        frappe.log_error(
            f"Error general sincronizando precios para item {item_code}: {str(e)}"
        )
        

def insertar_o_actualizar_item_price(data):
    """Crea o actualiza un registro en Item Price con base en el código de artículo, lista de precios y UOM."""
    
    try:
        # 🔹 Validaciones básicas
        if not data.get("item_code") or not data.get("price_list"):
            frappe.log_error(f"Datos incompletos para Item Price: {data}")
            return

        # Validar que el item exista
        if not frappe.db.exists("Item", data["item_code"]):
            frappe.log_error(f"Item no existe al insertar precio: {data['item_code']}")
            return

        filtros = {
            "item_code": data["item_code"],
            "price_list": data["price_list"],
            "uom": data.get("uom")
        }

        item_price = frappe.get_all(
            "Item Price",
            filters=filtros,
            fields=["name"],
            limit=1
        )

        # 🔹 UPDATE
        if item_price:
            try:
                doc = frappe.get_doc("Item Price", item_price[0].name)
                doc.price_list_rate = data.get("price_list_rate")
                doc.currency = data.get("currency")

                doc.flags.ignore_permissions = True
                doc.save()
                frappe.db.commit()

            except Exception as e:
                frappe.log_error(
                    f"Error actualizando Item Price {item_price[0].name}: {str(e)}\nData: {data}"
                )

        # 🔹 INSERT
        else:
            try:
                doc = frappe.new_doc("Item Price")
                doc.flags.ignore_permissions = True
                doc.update(data)
                doc.insert()
                frappe.db.commit()

            except Exception as e:
                frappe.log_error(
                    f"Error insertando Item Price: {str(e)}\nData: {data}"
                )

    except Exception as e:
        frappe.log_error(
            f"Error general en insertar_o_actualizar_item_price: {str(e)}\nData: {data}"
        )     
