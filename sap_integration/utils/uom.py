# sap_integration/utils/uom.py   (nuevo)
import frappe
from frappe.utils import flt

def resolver_factor_conversion(uom_origen, stock_uom, logger=None):
    """Ver docstring arriba. logger: callable(msg, title) opcional."""
    if not uom_origen or not stock_uom or uom_origen == stock_uom:
        return 1

    factor = frappe.get_value(
        "UOM Conversion Factor",
        filters={"from_uom": uom_origen, "to_uom": stock_uom},
        fieldname="value",
    )
    if not flt(factor):
        msg = (
            f"No existe UOM Conversion Factor de '{uom_origen}' a "
            f"'{stock_uom}'. Se asume factor 1."
        )
        if logger:
            logger(msg, f"UOM sin conversión: {uom_origen} -> {stock_uom}")
        return 1
    return flt(factor)