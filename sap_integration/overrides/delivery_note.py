from frappe.utils import cint


class SAPDeliveryNoteMixin:
    def validate_batch_is_usable(self, idx, batch_no, expiry_date, disabled):
        if self.flags.get("sap_delivery_note_sync") or cint(self.get("custom_allow_expired_batch")):
            expiry_date = None
        return super().validate_batch_is_usable(idx, batch_no, expiry_date, disabled)
