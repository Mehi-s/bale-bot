from __future__ import annotations


class ServiceError(Exception):
    """User-presentable failure from a remote content service."""

    def __init__(self, message: str, *, retryable: bool = False, code: str = "service") -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.code = code
