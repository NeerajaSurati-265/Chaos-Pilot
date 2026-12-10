"""Errors evidence tools raise. run_tool() turns every one into a result, never a crash."""


class EvidenceError(Exception):
    """A failure the agent can read and act on: {code, message, hint}."""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "hint": self.hint}
