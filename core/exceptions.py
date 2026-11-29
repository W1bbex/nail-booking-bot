"""Domain exception hierarchy replacing fragile text-based HTTP error mapping."""


class DomainError(ValueError):
    """Base domain validation or business-rule error (maps to HTTP 400)."""


class EntityNotFoundError(LookupError, DomainError):
    """Raised when a requested domain entity does not exist or is archived (maps to HTTP 404)."""


class DomainPermissionError(PermissionError):
    """Raised when an actor lacks permission for the requested domain operation (maps to HTTP 403)."""


class BookingConflictError(DomainError):
    """Raised on slot overlap, master collision, or duplicate active client booking."""
