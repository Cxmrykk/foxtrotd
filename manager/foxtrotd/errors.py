STATUS = {
    "bad_request": 400,
    "unknown_type": 400,
    "script_error": 400,
    "unauthorized": 401,
    "forbidden": 403,
    "not_found": 404,
    "conflict": 409,
    "too_large": 413,
    "quota_exceeded": 429,
    "internal": 500,
    "browser_not_ready": 503,
    "timeout": 504,
}


class Problem(Exception):
    """An error with a protocol code; maps to an error envelope or an HTTP status."""

    def __init__(self, code, detail="", status=None):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail
        self._status = status

    @property
    def status(self):
        return self._status or STATUS.get(self.code, 502)
