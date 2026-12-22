class SAPStockEntryMixin:
    def _validate_no_excess_transfer(self):
        if not self.get("custom_docentry"):
            return super()._validate_no_excess_transfer()
