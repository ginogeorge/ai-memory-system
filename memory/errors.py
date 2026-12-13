"""Exception types. Messages are written for a human and never contain secrets."""


class MemorySystemError(Exception):
    """Base class for every error this package raises on purpose."""


class ConfigError(MemorySystemError):
    """A setting is missing or has a value that cannot work."""


class GuardError(MemorySystemError):
    """A safety rule refused the request (read-only, mass delete, bad slug...)."""


class NetworkError(MemorySystemError):
    """A remote service could not be reached."""


class EmbedError(MemorySystemError):
    """The embedding service failed or answered with something unusable."""


class VectorError(MemorySystemError):
    """The vector store refused a request or holds incompatible data."""


class SourceError(MemorySystemError):
    """A document source (folder, Paperless-ngx) failed or answered badly."""
