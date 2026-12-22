"""Local research engine for predicted-stocks-race-01 (stdlib only).

Everything here is read-only replay and simulation. No live order
endpoint is called and no external account is touched.
"""

__all__ = [
    "model",
    "feeds",
    "scoring",
    "broker",
    "strategies",
    "engine",
    "runner",
]

__version__ = "0.1.0"
