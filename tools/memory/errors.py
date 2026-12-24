"""Errors shared by offline bundle verification and the optional cloud client."""


class MemoryClientError(Exception):
    """A deliberately content-free error, safe to return through agent tools.

    `detail` names only offending fields/kinds (never values), bounded by the service.
    """
    def __init__(self, code: str, *, request_key: str | None = None, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.request_key = request_key
        self.detail = detail
