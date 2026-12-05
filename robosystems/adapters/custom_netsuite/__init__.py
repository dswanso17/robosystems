"""NetSuite adapter (fork-only, under the ``custom_*`` namespace upstream
leaves alone): the REST client and, in later steps, the sync pipeline."""

from robosystems.adapters.custom_netsuite.client import NetSuiteClient

__all__ = ["NetSuiteClient"]
