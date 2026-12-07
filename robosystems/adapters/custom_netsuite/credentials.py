"""Where a connection's NetSuite credentials come from.

The deployment holds one integration's credentials in its ``NETSUITE_*``
secrets (a git-ignored ``.env`` locally, Secrets Manager when deployed). A
connection stores only which of them it uses (``credential_source: env``)
and its sync settings, never a secret of its own, so rotating a secret takes
effect at the next sync.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from robosystems.config import env

ENV_SOURCE = "env"

_ENV_FIELDS: dict[str, dict[str, str]] = {
  "m2m": {
    "client_id": "NETSUITE_CLIENT_ID",
    "certificate_id": "NETSUITE_CERTIFICATE_ID",
    "private_key": "NETSUITE_PRIVATE_KEY",
  },
  "tba": {
    "consumer_key": "NETSUITE_CONSUMER_KEY",
    "consumer_secret": "NETSUITE_CONSUMER_SECRET",
    "token_id": "NETSUITE_TOKEN_ID",
    "token_secret": "NETSUITE_TOKEN_SECRET",
  },
}


class NetSuiteNotConfiguredError(ValueError):
  """The deployment lacks a NetSuite secret the connection needs."""


def env_bundle() -> dict[str, str]:
  """The deployment's credential bundle, in the shape
  ``credentials_from_bundle`` reads. Raises naming the missing variables,
  never a value."""
  auth_type = (env.NETSUITE_AUTH_TYPE or "m2m").strip().lower()
  fields = _ENV_FIELDS.get(auth_type)
  if fields is None:
    raise NetSuiteNotConfiguredError(
      f"NETSUITE_AUTH_TYPE must be m2m or tba, not {auth_type!r}"
    )
  bundle = {"auth_type": auth_type}
  missing = []
  for field, variable in fields.items():
    value = str(getattr(env, variable, "") or "").strip()
    if not value:
      missing.append(variable)
    bundle[field] = value
  if missing:
    raise NetSuiteNotConfiguredError(
      f"NetSuite {auth_type} connections need {', '.join(missing)} set on "
      "this deployment"
    )
  if "private_key" in bundle:
    # A PEM kept on one .env line carries its newlines as "\n".
    bundle["private_key"] = bundle["private_key"].replace("\\n", "\n")
  return bundle


def stored_bundle(sync_config: Mapping[str, Any]) -> dict[str, Any]:
  """What a connection stores as its credentials: the source and its sync
  settings, no secret."""
  return {"credential_source": ENV_SOURCE, "sync_config": dict(sync_config)}


def resolve_bundle(stored: Mapping[str, Any]) -> Mapping[str, Any]:
  """The credentials a stored bundle names: the deployment's for an ``env``
  connection, the bundle itself for one that carries its own."""
  if stored.get("credential_source") == ENV_SOURCE:
    return env_bundle()
  return stored


def sync_settings(stored: Mapping[str, Any]) -> dict[str, str]:
  """The subsidiary and accounting book a connection was created for."""
  config = stored.get("sync_config") or {}
  return {
    "subsidiary_id": str(config.get("subsidiary_id") or ""),
    "accounting_book_id": str(config.get("accounting_book_id") or ""),
  }
