import frappe
from frappe import _
from datetime import date
from sap_integration.api.sap_auth import login_sap
from sap_integration.api.blueprint import mapping_blueprint1
from sap_integration.utils.url_endpoint_post import url_endpoint_post
from sap_integration.utils.logs_transactional import logs_transactional


def enviar_emision_produccion_sap(docname):
    # Construir el payload para SAP    
    try:

        doc = frappe.get_doc("Stock Entry", docname)
        session = None
        response = None
        company = doc.company
        doctype_mapeo = "Mapeo emision de produccion SAP"
        doctype_logs = "SAP Logs transaccional emision produccion"
        doctype_target = "Stock Entry"

         # Carga el Single DocType (sin necesidad de 'name')
        config = frappe.get_single(doctype_mapeo)

        # Accede al campo Check como atributo
        if not config.envio_automatico_sap:
            return
        
        url = url_endpoint_post(doctype_mapeo,company)
        session = login_sap(company)
        # 2. Obtener el mapeo del blueprint
        mapeo = mapping_blueprint1(doctype_mapeo, "ItemCode", "ItemCode")
        if not mapeo or "sap_fields" not in mapeo:
            frappe.throw(_("No se pudo obtener el mapeo de campos desde el blueprint"))

         # 2b. Verificar si la orden ya existe en SAP (U_OrdenDeCompra = po_no y Cancelled = 'tNO')
        filter_url = f"{url}?$filter=U_NumAtCard eq '{doc.name}' and Cancelled eq 'tNO'"
        print(f"se busca el documento {filter_url}")
        check_resp = session.get(filter_url, timeout=30)
        print(f"Respuesta de verificación de documento existente en SAP: {check_resp.status_code}")
        if check_resp.status_code == 200:
            existing = check_resp.json().get("value", [])
            if existing:
                DocObjectCode = existing[0].get("DocObjectCode")
                sap_docnum = existing[0].get("DocNum")
                sap_docentry = existing[0].get("DocEntry")
                frappe.db.set_value(doctype_target, doc.name, 
                                    {"custom_docnum" : sap_docnum,
                                    "custom_docentry" : sap_docentry,
                                    "custom_docobjectcode" : DocObjectCode  
                                    })
                frappe.db.commit()
                return existing[0]  # No se envía POST nuevamente
            else:
                print(f"No se encontró documento existente en SAP para {doc.name}")

        # 3. Construir el payload para SAP
        payload = _construir_payload_sap(doc, mapeo)
        print(f"Payload construido para SAP")

        # 5. Enviar a SAP
        response = session.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=30
        )
        print(f"Respuesta de SAP: {response.status_code}")

        # 6. Validar respuesta
        if response.status_code in (200, 201):
            data = response.json()
            sap_docnum = data.get("DocNum")
            sap_docentry = data.get("DocEntry")
            DocObjectCode = data.get("DocObjectCode")
            print(f"Emisión de produción: {sap_docnum}")
            frappe.msgprint(_(f"Factura enviada exitosamente a SAP {sap_docnum}"))
            respuesta = f"Factura enviada éxito, referencia SAP: {sap_docnum}"
            if sap_docnum:
                frappe.db.set_value(doctype_target, doc.name, 
                                                    {"custom_docnum" : sap_docnum,
                                                        "custom_docentry" : sap_docentry,
                                                        "custom_docobjectcode" : DocObjectCode
                                                    })
                frappe.db.commit()
            logs_transactional(doctype_logs, doc.name, "Success" , payload, respuesta, doctype_mapeo,doctype_target)
            return data
        else:
            logs_transactional(doctype_logs, doc.name,"Error" ,payload, response.text, doctype_mapeo,doctype_target)
            frappe.log_error(response.text, f"Factura de deudores: {doc.name}")
    except Exception as e:
            frappe.log_error(response.text, f"Factura de deudores: {doc.name} - Error al construir el payload para SAP: {str(e)}") 
    



def _resolver_almacen_erpnext(warehouse):
    if not warehouse:
        return None
    return frappe.db.get_value(
        "Warehouse",
        filters={"name": warehouse},
        fieldname="custom_warehousecode",
    )

def _construir_payload_sap(doc, mapeo):
    payload = {
        "DocEntry": "0",
        "DocType": "dDocument_Items",
        "DocumentLines": []
    }

    # ========================================
    # 🔹 HEAD
    # ========================================
    for campo_erp, campo_sap in mapeo["sap_fields"].get("head", {}).items():


        if campo_erp in [ "posting_date"]:
            fecha = doc.get(campo_erp)
            valor = fecha.strftime("%Y-%m-%d") if fecha else None

        else:
            valor = doc.get(campo_erp)

        if valor is not None:
            payload[campo_sap] = valor   



    # DETALLE
    for idx, item in enumerate(doc.get("items", [])):
        linea = {"LineNum": str(idx)}
        
        # Obtenemos el item_doc una sola vez por cada línea para ahorrar recursos
        item_code_original = item.get("item_code")
        item_doc = frappe.get_cached_doc("Item", item_code_original) if item_code_original else None
        item_code_limpio = item_doc.get("custom_itemcode") or item_code_original if item_doc else item_code_original
        for campo_erp, campo_sap in mapeo["sap_fields"].get("DocumentLines", {}).items():
            # USAR EL CÓDIGO LIMPIO
            if campo_erp == "item_code":
                valor = item_code_limpio
            
            elif campo_erp == "custom_warehousecode":
                warehouse_code = _resolver_almacen_erpnext(item.get("custom_warehousecode"))
                valor = warehouse_code
            elif campo_erp == "uom":
                uom_name = item.get("uom")
                uom_code = None
                if uom_name:
                    uom_doc = frappe.get_doc("UOM", uom_name)
                    uom_code = uom_doc.get("custom_absentry") or uom_name
                valor = uom_code
                
            else:
                valor = item.get(campo_erp)
            # Redondear cantidades a 4 decimales
            if campo_erp in ("qty", "stock_qty") and valor is not None:
                valor = round(float(valor), 5)

            if valor is not None:
                linea[campo_sap] = valor

        # LOTES
        lotes = []
        batch_list = item.get("batches")
        if not batch_list:
            batch_list = []

        # fallback si solo tiene batch_no
        if not batch_list and item.get("batch_no"):
            batch_list = [{
                "BatchNumber": item.get("batch_no"),
                "Quantity": item.get("stock_qty"),
                "ItemCode": item.get("item_code"),
                "BaseLineNumber": idx
            }]

        # nuevo: buscar dentro de serial_and_batch_bundle si tampoco batch_list ni batch_no
        if not batch_list and item.get("serial_and_batch_bundle"):
            try:
                bundle_doc = frappe.get_doc("Serial and Batch Bundle", item.get("serial_and_batch_bundle"))
                for b_item in bundle_doc.get("entries", []):               
                    batch_list.append({
                        "BatchNumber": b_item.batch_no,
                        "Quantity": abs(b_item.qty),  # abs() para quitar el negativo
                        "ItemCode": item.get("item_code"),
                        "BaseLineNumber": idx
                    })
            except frappe.DoesNotExistError:
                frappe.log_error("No existe el bundle", "Error reconstruyendo batch_no desde serial_and_batch_bundle")

        # recorrer los lotes finales
        for lote in batch_list:
            lote_payload = {}
            batch_number_erp = lote.get("BatchNumber") or lote.get("batch_no")
            batchnum_sap = None

            if batch_number_erp:
                try:
                    batch_doc = frappe.get_doc("Batch", batch_number_erp)
                    batchnum_sap = batch_doc.get("custom_batchnum") or batch_number_erp
                except frappe.DoesNotExistError:
                    batchnum_sap = batch_number_erp

            for campo_erp, campo_sap in mapeo["sap_fields"]["BatchNumbers"].items():
                if campo_erp == "item_code":
                    valor = item_code_limpio
                elif campo_erp == "batch_no":
                    valor = batchnum_sap
                elif campo_erp == "stock_qty":
                    valor = lote.get("Quantity") or item.get("stock_qty")
                    valor = round(float(valor), 5)
                elif campo_erp == "BaseLineNumber":
                    valor = idx
                else:
                    valor = lote.get(campo_erp)

                if valor is not None:
                    lote_payload[campo_sap] = valor

            if lote_payload:
                lotes.append(lote_payload)

        if lotes:
            linea["BatchNumbers"] = lotes

        payload["DocumentLines"].append(linea)

    return payload