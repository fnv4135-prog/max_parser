"""Errors of the MAX Bot API client."""


class MaxAPIError(Exception):
    """MAX answered with an error: HTTP status, MAX's code and message."""

    def __init__(self, code: str, message: str, status: int = 0):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(f"[{status}] {code}: {message}")


class MaxNetworkError(Exception):
    """The request did not reach MAX or the answer did not come back."""
