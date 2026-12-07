"""The NetSuite connection provider (fork-only): credentials from the
deployment, the connect-time check against a fake account, sync dispatch and
registration."""

from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from robosystems.adapters.custom_netsuite.client import NetSuiteClient, TbaCredentials
from robosystems.adapters.custom_netsuite.credentials import (
  NetSuiteNotConfiguredError,
  env_bundle,
  resolve_bundle,
  stored_bundle,
  sync_settings,
)
from robosystems.models.api.graphs.connections import (
  CreateConnectionRequest,
  NetSuiteConnectionConfig,
)
from robosystems.models.core.connection.connection import (
  WritePolicy,
  default_write_policy_for_provider,
)
from robosystems.operations.providers import netsuite_provider
from robosystems.operations.providers.netsuite_provider import (
  cleanup_netsuite_connection,
  create_netsuite_connection,
  probe_account,
  sync_netsuite_connection,
)
from tests.adapters.custom_netsuite.fake_netsuite import FakeNetSuite, TbaSecrets
from tests.adapters.custom_netsuite.fake_suiteql import synthetic_books

MODULE = "robosystems.operations.providers.netsuite_provider"
CREDENTIALS = "robosystems.adapters.custom_netsuite.credentials"
ACCOUNT_ID = "1234567_SB1"
TBA = TbaSecrets("ck-fake", "cs-fake", "tk-fake", "ts-fake")
TBA_BUNDLE = {
  "auth_type": "tba",
  "consumer_key": TBA.consumer_key,
  "consumer_secret": TBA.consumer_secret,
  "token_id": TBA.token_id,
  "token_secret": TBA.token_secret,
}


def _env(**values) -> Mock:
  env = Mock()
  for name in (
    "NETSUITE_CLIENT_ID",
    "NETSUITE_CERTIFICATE_ID",
    "NETSUITE_PRIVATE_KEY",
    "NETSUITE_CONSUMER_KEY",
    "NETSUITE_CONSUMER_SECRET",
    "NETSUITE_TOKEN_ID",
    "NETSUITE_TOKEN_SECRET",
  ):
    setattr(env, name, "")
  env.NETSUITE_AUTH_TYPE = "m2m"
  for name, value in values.items():
    setattr(env, name, value)
  return env


@pytest.fixture
def books() -> FakeNetSuite:
  db = synthetic_books({"dual": (("dummy",), [("X",)])})
  return FakeNetSuite(ACCOUNT_ID, tba=TBA, suiteql_db=db)


@pytest.fixture
def fake_client(books: FakeNetSuite):
  """Point the provider's client at the fake account."""

  def open_client(account_id, bundle):
    credentials = TbaCredentials(
      account_id,
      consumer_key=bundle["consumer_key"],
      consumer_secret=bundle["consumer_secret"],
      token_id=bundle["token_id"],
      token_secret=bundle["token_secret"],
    )
    return NetSuiteClient(credentials, http=books.client(), sleep=lambda _: None)

  with patch(f"{MODULE}._open_client", side_effect=open_client):
    yield books


@pytest.mark.unit
class TestEnvBundle:
  def test_m2m_names_the_missing_variables_and_no_value(self):
    env = _env(NETSUITE_CLIENT_ID="client-secret-ish")
    with patch(f"{CREDENTIALS}.env", env):
      with pytest.raises(NetSuiteNotConfiguredError) as caught:
        env_bundle()
    message = str(caught.value)
    assert "NETSUITE_CERTIFICATE_ID" in message
    assert "NETSUITE_PRIVATE_KEY" in message
    assert "client-secret-ish" not in message

  def test_m2m_key_newlines_are_unescaped(self):
    env = _env(
      NETSUITE_CLIENT_ID="cid",
      NETSUITE_CERTIFICATE_ID="cert",
      NETSUITE_PRIVATE_KEY="-----BEGIN-----\\nabc\\n-----END-----",
    )
    with patch(f"{CREDENTIALS}.env", env):
      bundle = env_bundle()
    assert bundle["auth_type"] == "m2m"
    assert bundle["private_key"] == "-----BEGIN-----\nabc\n-----END-----"

  def test_tba(self):
    env = _env(
      NETSUITE_AUTH_TYPE="TBA",
      NETSUITE_CONSUMER_KEY="ck",
      NETSUITE_CONSUMER_SECRET="cs",
      NETSUITE_TOKEN_ID="tk",
      NETSUITE_TOKEN_SECRET="ts",
    )
    with patch(f"{CREDENTIALS}.env", env):
      assert env_bundle() == {
        "auth_type": "tba",
        "consumer_key": "ck",
        "consumer_secret": "cs",
        "token_id": "tk",
        "token_secret": "ts",
      }

  def test_an_unknown_auth_type(self):
    with patch(f"{CREDENTIALS}.env", _env(NETSUITE_AUTH_TYPE="oauth1")):
      with pytest.raises(NetSuiteNotConfiguredError, match="m2m or tba"):
        env_bundle()


@pytest.mark.unit
class TestStoredBundle:
  def test_holds_no_secret(self):
    stored = stored_bundle({"subsidiary_id": "2", "accounting_book_id": ""})
    assert stored == {
      "credential_source": "env",
      "sync_config": {"subsidiary_id": "2", "accounting_book_id": ""},
    }
    assert sync_settings(stored) == {"subsidiary_id": "2", "accounting_book_id": ""}

  def test_an_env_bundle_resolves_to_the_deployments(self):
    with patch(f"{CREDENTIALS}.env_bundle", return_value=TBA_BUNDLE):
      assert resolve_bundle(stored_bundle({})) == TBA_BUNDLE

  def test_a_bundle_with_its_own_credentials_is_used_as_is(self):
    assert resolve_bundle(TBA_BUNDLE) is TBA_BUNDLE


@pytest.mark.unit
class TestProbe:
  def test_names_the_top_subsidiary(self, fake_client):
    assert probe_account(ACCOUNT_ID, TBA_BUNDLE) == "Example Holdings"

  def test_an_unreadable_subsidiary_table_still_proves_the_credentials(
    self, fake_client
  ):
    fake_client.suiteql_db.drop("subsidiary")
    assert probe_account(ACCOUNT_ID, TBA_BUNDLE) is None

  def test_refused_credentials_raise(self, fake_client):
    from robosystems.adapters.custom_netsuite.client import NetSuiteAuthError

    bundle = {**TBA_BUNDLE, "token_secret": "wrong"}
    with pytest.raises(NetSuiteAuthError):
      probe_account(ACCOUNT_ID, bundle)


def _config(**overrides) -> NetSuiteConnectionConfig:
  return NetSuiteConnectionConfig(**{"account_id": ACCOUNT_ID, **overrides})


@pytest.mark.unit
class TestCreate:
  @pytest.mark.asyncio
  async def test_connects_at_once_and_stores_no_secret(self, fake_client):
    create = AsyncMock(return_value={"connection_id": "conn_ns"})
    dispatch = AsyncMock()
    with (
      patch(f"{MODULE}.env_bundle", return_value=TBA_BUNDLE),
      patch(f"{MODULE}.ConnectionService.create_connection", create),
      patch(f"{MODULE}._dispatch_first_sync", dispatch),
    ):
      connection_id = await create_netsuite_connection(
        "kg_test", _config(subsidiary_id="2"), "user_1", "kg_test", Mock()
      )

    assert connection_id == "conn_ns"
    kwargs = create.call_args.kwargs
    assert kwargs["provider"] == "netsuite"
    assert kwargs["metadata"] == {
      "status": "connected",
      "realm_id": ACCOUNT_ID,
      "entity_name": "Example Holdings",
    }
    assert kwargs["credentials"] == {
      "credential_source": "env",
      "sync_config": {"subsidiary_id": "2", "accounting_book_id": ""},
    }
    dispatch.assert_awaited_once_with("kg_test", "conn_ns", "user_1")

  @pytest.mark.asyncio
  async def test_refused_credentials_are_a_400_and_store_nothing(self, fake_client):
    create = AsyncMock()
    with (
      patch(f"{MODULE}.env_bundle", return_value={**TBA_BUNDLE, "token_secret": "x"}),
      patch(f"{MODULE}.ConnectionService.create_connection", create),
    ):
      with pytest.raises(HTTPException) as caught:
        await create_netsuite_connection(
          "kg_test", _config(), "user_1", "kg_test", Mock()
        )
    assert caught.value.status_code == 400
    assert "x" not in str(caught.value.detail).split()
    create.assert_not_awaited()

  @pytest.mark.asyncio
  async def test_a_deployment_without_secrets_is_refused(self):
    create = AsyncMock()
    with (
      patch(f"{CREDENTIALS}.env", _env()),
      patch(f"{MODULE}.ConnectionService.create_connection", create),
    ):
      with pytest.raises(NetSuiteNotConfiguredError, match="NETSUITE_CLIENT_ID"):
        await create_netsuite_connection(
          "kg_test", _config(), "user_1", "kg_test", Mock()
        )
    create.assert_not_awaited()


def _connection(**metadata) -> dict:
  return {
    "connection_id": "conn_ns",
    "user_id": "user_1",
    "metadata": {"realm_id": ACCOUNT_ID, **metadata},
  }


@pytest.mark.unit
class TestSync:
  @pytest.mark.asyncio
  async def test_submits_ns_sync_with_one_config_for_every_asset(self):
    submit = Mock(return_value="run_1")
    with (
      patch(
        "robosystems.middleware.sse.dagster_monitor.submit_dagster_job_sync", submit
      ),
      patch(
        f"{MODULE}._stored_sync_settings",
        return_value={"subsidiary_id": "2", "accounting_book_id": ""},
      ),
    ):
      outcome = await sync_netsuite_connection(
        _connection(last_sync="2026-12-01T00:00:00"),
        {"sync_lock_id": "lock_1", "lookback_days": 30},
        "kg_test",
      )

    assert outcome.dispatched and outcome.task_id == "run_1"
    kwargs = submit.call_args.kwargs
    assert kwargs["job_name"] == "ns_sync"
    ops = kwargs["run_config"]["ops"]
    assert set(ops) == {"ns_extract", "ns_transform", "ns_load"}
    config = ops["ns_extract"]["config"]
    assert all(op["config"] == config for op in ops.values())
    assert config == {
      "graph_id": "kg_test",
      "connection_id": "conn_ns",
      "user_id": "user_1",
      "account_id": ACCOUNT_ID,
      "subsidiary_id": "2",
      "accounting_book_id": "",
      "full_rebuild": False,
      "lookback_days": 30,
      "since_date": "",
      "sync_lock_id": "lock_1",
      "unattended": False,
    }

    # The config is exactly what the pipeline's assets accept.
    from robosystems.adapters.custom_netsuite.pipeline.configs import (
      NetSuiteSyncConfig,
    )

    NetSuiteSyncConfig(**config)

  @pytest.mark.asyncio
  async def test_a_first_sync_is_a_full_rebuild(self):
    submit = Mock(return_value="run_1")
    with (
      patch(
        "robosystems.middleware.sse.dagster_monitor.submit_dagster_job_sync", submit
      ),
      patch(f"{MODULE}._stored_sync_settings", return_value={}),
    ):
      await sync_netsuite_connection(_connection(), None, "kg_test")
    config = submit.call_args.kwargs["run_config"]["ops"]["ns_load"]["config"]
    assert config["full_rebuild"] is True

  @pytest.mark.asyncio
  async def test_an_account_id_is_required(self):
    with pytest.raises(ValueError, match="account id"):
      await sync_netsuite_connection(
        {"connection_id": "conn_ns", "metadata": {}}, None, "kg_test"
      )

  @pytest.mark.asyncio
  async def test_cleanup_has_nothing_to_revoke(self):
    assert await cleanup_netsuite_connection({"connection_id": "c"}, "kg") is None


@pytest.mark.unit
class TestRegistrationAndModels:
  def test_registered_when_enabled(self):
    from tests.operations.providers.test_registry import (
      _build_registry,
      _make_mock_env,
    )

    registry = _build_registry(_make_mock_env(netsuite_enabled=True))
    entry = registry._providers["netsuite"]
    assert entry["create"] is create_netsuite_connection
    assert entry["sync"] is sync_netsuite_connection
    assert entry["config_class"] is NetSuiteConnectionConfig

  def test_absent_when_disabled(self):
    from tests.operations.providers.test_registry import (
      _make_mock_env,
      _registry_context,
    )

    with _registry_context(_make_mock_env(netsuite_enabled=False)) as (registry, _):
      with pytest.raises(ValueError, match="NetSuite provider is not enabled"):
        registry.get_provider("netsuite")

  def test_a_netsuite_connection_needs_its_config(self):
    with pytest.raises(ValidationError, match="netsuite_config is required"):
      CreateConnectionRequest(provider="netsuite", netsuite_config=None)
    request = CreateConnectionRequest(
      provider="netsuite", netsuite_config=_config(accounting_book_id="1")
    )
    assert request.netsuite_config is not None

  def test_the_config_takes_ids_only(self):
    with pytest.raises(ValidationError):
      _config(account_id="123 OR 1=1")
    with pytest.raises(ValidationError):
      _config(subsidiary_id="1; DROP")

  def test_netsuite_is_mirrored_until_write_back(self):
    assert default_write_policy_for_provider("netsuite") == WritePolicy.SHADOW.value

  def test_the_module_names_its_provider(self):
    assert netsuite_provider.PROVIDER == "netsuite"
