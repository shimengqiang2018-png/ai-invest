"""Vendored subset of opentdx (pure Python, Python 3.11+ compatible).

Upstream: opentdx (installed locally via tdx-mcp 0.2.4).
Local changes: removed Python 3.12-only ``typing.override`` decorators,
made the optional pandas import in ``utils/block_reader.py`` lazy, and
rewrote ``opentdx.*`` imports to package-relative imports.  The DBP
adapter only uses the TCP standard client, the quotation parsers and the
``const``/``utils`` helpers.
"""
from .client.standardClient import StandardClient as QuotationClient
from .const import ADJUST, MARKET, PERIOD, main_hosts

__all__ = ["QuotationClient", "MARKET", "PERIOD", "ADJUST", "main_hosts"]
