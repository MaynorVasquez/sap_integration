from urllib.parse import urlparse, parse_qs, urlencode, urlunparse, unquote_plus
from frappe.utils import get_datetime
import frappe
from frappe import _

def construir_filtro_tiempo(ultima_sync, campos_delta, incluir_hora=True):
    """
    Construye un $filter OData para delta sync.

    Args:
        ultima_sync: datetime o string de última sincronización.
        campos_delta (dict): claves opcionales
            - create_date, create_time
            - update_date, update_time
        incluir_hora (bool): si True, incluye comparación por hora en cada bloque
            (modo clásico). Si False, genera solo filtro por fecha usando `ge`
            (necesario para endpoints como InventoryGenEntries donde filtrar por
            DocTime/UpdateTime produce error 299).

    Returns:
        str | None: expresión $filter lista para usar, o None si no hay datos.
    """
    if not ultima_sync or not campos_delta:
        return None

    dt = get_datetime(ultima_sync)
    sap_date = dt.strftime("%Y-%m-%d")
    sap_time = dt.strftime("%H:%M:%S")   # formato esperado por SAP: 'HH:MM:SS'

    c_date = campos_delta.get("create_date")
    c_time = campos_delta.get("create_time")
    u_date = campos_delta.get("update_date")
    u_time = campos_delta.get("update_time")

    filtros_partes = []

    # ---- Bloque Creación ----
    if c_date:
        if incluir_hora and c_time:
            # Modo con hora (funciona en endpoints sin el bug)
            filtros_partes.append(
                f"(({c_date} gt '{sap_date}') or "
                f"({c_date} eq '{sap_date}' and {c_time} ge '{sap_time}'))"
            )
        else:
            # Modo solo fecha (seguro para InventoryGenEntries)
            # ge: incluye todo el día para no perder documentos previos a la hora de sync;
            # el refinamiento por hora se hace en el cliente.
            filtros_partes.append(f"({c_date} ge '{sap_date}')")

    # ---- Bloque Actualización ----
    if u_date:
        if incluir_hora and u_time:
            filtros_partes.append(
                f"(({u_date} gt '{sap_date}') or "
                f"({u_date} eq '{sap_date}' and {u_time} ge '{sap_time}'))"
            )
        else:
            filtros_partes.append(f"({u_date} ge '{sap_date}')")

    if filtros_partes:
        # Unimos Creación y Actualización con OR
        return f"({' or '.join(filtros_partes)})"

    return None



def inyectar_filtro_a_url(url_original, filtro_delta):
    """
    Agrega el filtro delta y garantiza que $top y $skip
    queden siempre al final de la query.
    """

    if not filtro_delta:
        return url_original

    partes_url = urlparse(url_original)

    query_params = parse_qs(
        partes_url.query,
        keep_blank_values=True
    )

    # --------------------------------------------------
    # 1. Agregar / combinar $filter
    # --------------------------------------------------

    if "$filter" in query_params:

        filtro_existente = query_params["$filter"][0]

        nuevo_filtro_completo = (
            f"({filtro_existente}) and ({filtro_delta})"
        )

        query_params["$filter"] = [
            nuevo_filtro_completo
        ]

    else:

        query_params["$filter"] = [
            filtro_delta
        ]

    # --------------------------------------------------
    # 2. Separar $top y $skip
    # --------------------------------------------------

    top = query_params.pop("$top", None)
    skip = query_params.pop("$skip", None)

    # --------------------------------------------------
    # 3. Construir parámetros normales
    # --------------------------------------------------

    parametros = []

    for key, values in query_params.items():
        for value in values:
            parametros.append((key, value))

    # --------------------------------------------------
    # 4. Agregar $top y $skip AL FINAL
    # --------------------------------------------------

    if top is not None:
        for value in top:
            parametros.append(("$top", value))

    if skip is not None:
        for value in skip:
            parametros.append(("$skip", value))

    # --------------------------------------------------
    # 5. Reconstruir URL
    # --------------------------------------------------

    nueva_query = urlencode(
        parametros,
        doseq=True
    )

    url_final_codificada = urlunparse((
        partes_url.scheme,
        partes_url.netloc,
        partes_url.path,
        partes_url.params,
        nueva_query,
        partes_url.fragment
    ))

    # Convertir + nuevamente a espacios
    return unquote_plus(url_final_codificada)
