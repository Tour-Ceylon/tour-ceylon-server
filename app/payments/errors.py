class PaymentError(Exception):
    """A payment request the caller can fix or must abandon; carries an HTTP status."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class PriceMismatchError(PaymentError):
    """Raised when submitted prices, add-ons, or rate plans do not match server prices."""

    def __init__(self, detail: str = "A price has changed since you added this to your cart. Please review your cart and try again."):
        super().__init__(409, detail)
