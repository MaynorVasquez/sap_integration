import frappe
from sap_integration.api import (
    sap_almacenes,
    sap_articulos_grupo,
    sap_clientes_grupos,
    sap_lista_precio,
    sap_vendedores,
    sap_uom,
    sap_uom_categoria,
    sap_uom_conversion,
    sap_precios_especiales_sn,
    sap_numero_catagolo_interno
)

def job_secuenciales():
    # --- Jobs ligeros secuenciales ---
    ligeros = [
        ("Almacenes", sap_almacenes.sincronizar_lista_alamacenes),
        ("Grupo de articulos", sap_articulos_grupo.sincronizar_articulos_grupo),
        ("Lista UOM", sap_uom.sincronizar_uom),
        ("Categoria UOM", sap_uom_categoria.sincronizar_uom_categoria),
        ("Lista UOM Conversion", sap_uom_conversion.sincronizar_uom_conversion),
        ("Grupo cliente", sap_clientes_grupos.sincronizar_lista_clientes_grupos),
        ("Lista de precios", sap_lista_precio.sincronizar_lista_precio),
        ("Vendedores", sap_vendedores.sincronizar_lista_vendedores),
        ("Precios Especiales SN", sap_precios_especiales_sn.sincronizar_precios_especiales_sn),
        ("Catalogo interno SN", sap_numero_catagolo_interno.sincronizar_numero_catalogo_interno),

    ]

    for nombre, funcion in ligeros:
        try:
            frappe.logger().info(f"Iniciando job: {nombre}")
            funcion()
            frappe.logger().info(f"Job finalizado: {nombre}")
        except Exception as e:
            frappe.log_error(f"Error en job {nombre}: {e}", title="Error Job Maestro")
