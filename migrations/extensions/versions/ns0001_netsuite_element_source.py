"""admit 'netsuite' as an element source — the fork's NetSuite adapter

Fork-only migration (adapters/custom_netsuite). The NetSuite sync loads its
chart of accounts as elements with ``source = 'netsuite'``, which the closed
``check_element_source`` list refuses. This widens it, exactly as 0029 did
for ``'linked'``.

It chains after upstream's head at the time it was written. After an
upstream merge that adds a migration, ``down_revision`` moves to the new
upstream head, so the chain stays linear and ``upgrade head`` has one head.

No data changes. The downgrade narrows the list again and fails if any
NetSuite elements are present, which is the honest outcome.

Revision ID: ns0001
Revises: 0075
Create Date: 2026-12-06

"""

from __future__ import annotations

from alembic import op

from migrations.extensions.helpers import TenantOps, for_each_tenant_schema

# revision identifiers, used by Alembic.
revision = "ns0001"
down_revision = "0075"
branch_labels = None
depends_on = None

# 0029's _SOURCE_WIDENED plus 'netsuite'.
_SOURCE_WIDENED = (
  "source IN ("
  "'fac', 'rs-gaap', 'us-gaap', 'ifrs', "
  "'quickbooks', 'xero', 'plaid', 'native', 'import', 'system', "
  "'disclosures', 'checklist', 'styles', 'cm', 'rs-metric', 'rs-driver', "
  "'linked', 'netsuite'"
  ")"
)
# Byte-identical to 0029's _SOURCE_WIDENED.
_SOURCE_ORIGINAL = (
  "source IN ("
  "'fac', 'rs-gaap', 'us-gaap', 'ifrs', "
  "'quickbooks', 'xero', 'plaid', 'native', 'import', 'system', "
  "'disclosures', 'checklist', 'styles', 'cm', 'rs-metric', 'rs-driver', "
  "'linked'"
  ")"
)


def _widen(conn, schema: str) -> None:
  TenantOps(conn, schema).add_check("elements", "check_element_source", _SOURCE_WIDENED)


def _narrow(conn, schema: str) -> None:
  TenantOps(conn, schema).add_check(
    "elements", "check_element_source", _SOURCE_ORIGINAL
  )


def upgrade() -> None:
  conn = op.get_bind()
  _widen(conn, "public")
  for_each_tenant_schema(conn, _widen)


def downgrade() -> None:
  conn = op.get_bind()
  _narrow(conn, "public")
  for_each_tenant_schema(conn, _narrow)
