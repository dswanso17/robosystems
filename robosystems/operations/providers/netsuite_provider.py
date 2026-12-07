"""NetSuite connection provider (fork-only) — credentials check plus
sync/disconnect.

NetSuite keeps the group parent's books, as QuickBooks does, but there is no
browser authorization: the deployment's integration credentials (the
``NETSUITE_*`` secrets, see ``adapters/custom_netsuite/credentials.py``) are
proven against the account when the connection is created, and the row is
``connected`` at once. It mirrors the books (``shadow``) until write-back
lands. The pipeline lives in ``adapters/custom_netsuite``.
"""

import asyncio
from typing import Any

import httpx
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from ...adapters.custom_netsuite import queries
from ...adapters.custom_netsuite.client import (
  NetSuiteAuthError,
  NetSuiteClient,
  NetSuiteError,
  NetSuiteRequestError,
  credentials_from_bundle,
)
from ...adapters.custom_netsuite.credentials import (
  env_bundle,
  stored_bundle,
  sync_settings,
)
from ...logger import logger
from ...models.api.graphs.connections import NetSuiteConnectionConfig
from ...operations.connection_service import ConnectionService
from .types import SyncOutcome

PROVIDER = "netsuite"

# Answers on any account the role can query, OneWorld or not.
_PROBE_SQL = "SELECT 1 AS ok FROM dual"


def _open_client(account_id: str, bundle: dict[str, str]) -> NetSuiteClient:
  return NetSuiteClient(credentials_from_bundle(account_id, bundle))


def probe_account(account_id: str, bundle: dict[str, str]) -> str | None:
  """Prove the credentials can query the account; the name of its top
  subsidiary when the role can read it, else None.

  Raises ``NetSuiteAuthError`` or ``NetSuiteError`` when NetSuite refuses.
  """
  with _open_client(account_id, bundle) as client:
    client.suiteql(_PROBE_SQL)
    try:
      subsidiaries = client.suiteql(queries.subsidiaries())
    except NetSuiteRequestError:
      return None
  roots = [s for s in subsidiaries if not s.get("parent")]
  if not roots:
    return None
  return str(roots[0].get("name") or "") or None


async def create_netsuite_connection(
  entity_id: str,
  config: NetSuiteConnectionConfig,
  user_id: str,
  graph_id: str,
  db: Session,
) -> str:
  """Prove the deployment's credentials against the account, open a
  ``connected`` connection that keeps the group parent's books, and start
  its first sync.

  A deployment without the secrets is refused (``ValueError``, naming the
  missing variables); an account that refuses them is a 400. Nothing is
  stored for a refused connect.
  """
  bundle = env_bundle()
  try:
    entity_name = await asyncio.to_thread(probe_account, config.account_id, bundle)
  except (NetSuiteAuthError, NetSuiteError, httpx.HTTPError) as exc:
    logger.warning(
      f"NetSuite refused the credentials for account {config.account_id}: "
      f"{type(exc).__name__}"
    )
    raise HTTPException(
      status_code=status.HTTP_400_BAD_REQUEST,
      detail=(
        f"NetSuite account {config.account_id} refused this deployment's "
        "credentials, or its role cannot run SuiteQL."
      ),
    ) from exc

  connection_data = await ConnectionService.create_connection(
    entity_id=entity_id,
    provider=PROVIDER,
    user_id=user_id,
    credentials=stored_bundle(
      {
        "subsidiary_id": config.subsidiary_id or "",
        "accounting_book_id": config.accounting_book_id or "",
      }
    ),
    metadata={
      "status": "connected",
      "realm_id": config.account_id,
      "entity_name": entity_name,
    },
    graph_id=graph_id,
    db_session=db,
  )
  connection_id = str(connection_data["connection_id"])
  await _dispatch_first_sync(graph_id, connection_id, user_id)
  return connection_id


async def _dispatch_first_sync(graph_id: str, connection_id: str, user_id: str) -> None:
  """Best-effort: a failed dispatch leaves a connected row the operator can
  sync by hand; it never fails the connect."""
  from ...operations.connection_service import dispatch_connection_sync

  try:
    await dispatch_connection_sync(
      graph_id=graph_id,
      connection_id=connection_id,
      user_id=user_id,
      full_rebuild=True,
    )
  except Exception as exc:
    logger.warning(
      f"First NetSuite sync not dispatched for connection {connection_id}: {exc}"
    )


def _stored_sync_settings(connection_id: str) -> dict[str, str]:
  from ...database import platform_session
  from ...models.core import ConnectionCredentials

  with platform_session() as db:
    creds = ConnectionCredentials.get_by_connection_id(connection_id, db)
    stored = creds.get_credentials() if creds else {}
  return sync_settings(stored)


async def sync_netsuite_connection(
  connection: dict[str, Any], sync_options: dict[str, Any] | None, graph_id: str
) -> SyncOutcome:
  """Submit the ``ns_sync`` Dagster job; returns its run id.

  ``sync_options`` accepts ``full_rebuild``, ``lookback_days`` (default 60),
  ``since_date`` (overrides the lookback), ``sync_lock_id``, and
  ``unattended`` (a scheduled sync: nothing that spends credits is started).
  """
  from robosystems.middleware.sse.dagster_monitor import submit_dagster_job_sync

  metadata = connection.get("metadata", {}) or {}
  options = sync_options or {}

  account_id = metadata.get("realm_id", "")
  connection_id = str(connection.get("connection_id", ""))
  user_id = str(connection.get("user_id", ""))
  if not account_id:
    raise ValueError("NetSuite account id not found in connection metadata")

  # Until a sync has succeeded the account's history has not arrived.
  full_rebuild = options.get("full_rebuild", False) or not metadata.get("last_sync")
  since_date = options.get("since_date", "") or ""
  sync_config = {
    "graph_id": graph_id,
    "connection_id": connection_id,
    "user_id": user_id,
    "account_id": account_id,
    **_stored_sync_settings(connection_id),
    "full_rebuild": bool(full_rebuild),
    "lookback_days": int(options.get("lookback_days", 60)),
    "since_date": str(since_date),
    "sync_lock_id": str(options.get("sync_lock_id", "") or ""),
    "unattended": bool(options.get("unattended", False)),
  }

  run_id = submit_dagster_job_sync(
    job_name="ns_sync",
    run_config={
      "ops": {
        "ns_extract": {"config": sync_config},
        "ns_transform": {"config": sync_config},
        "ns_load": {"config": sync_config},
      }
    },
    tags={"graph_id": graph_id, "connection_id": connection_id, "pipeline": PROVIDER},
  )
  logger.info(
    f"NetSuite sync submitted for graph={graph_id}, connection={connection_id}, "
    f"run_id={run_id}, full_rebuild={full_rebuild}, "
    f"since_date={since_date or '<lookback>'}"
  )
  return SyncOutcome(status="dispatched", task_id=run_id)


async def cleanup_netsuite_connection(
  connection: dict[str, Any], graph_id: str
) -> None:
  """Nothing to revoke: the credentials are the deployment's, not the
  connection's, and stay valid for its other graphs. The integration's
  tokens are revoked in NetSuite itself."""
  logger.info(
    f"NetSuite cleanup for connection "
    f"{connection.get('connection_id') or connection.get('id')}: no grant to revoke"
  )
