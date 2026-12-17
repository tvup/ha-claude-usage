"""Smoke tests for the Claude Usage integration.

Coverage:
  - validate_credentials: success / auth failure / Cloudflare block / network error
  - ClaudeUsageCoordinator._async_update_data: success path + metrics update
  - ClaudeUsageCoordinator._async_update_data: auth failure increments failed_requests
  - ClaudeUsageSensor.native_value: usage sensor reads from coordinator.data
  - ClaudeUsageSensor.available: usage sensor unavailable when data is None
  - diagnostics._mask / _success_rate helpers
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.claude_usage.diagnostics import _mask, _success_rate
from custom_components.claude_usage.const import (
    BASE_URL,
    DOMAIN,
    OPTIONAL_ENDPOINTS,
    USAGE_ENDPOINT,
)
from custom_components.claude_usage.coordinator import (
    ClaudeUsageCoordinator,
    UsageMetrics,
    _transform,
    validate_credentials,
)
from custom_components.claude_usage.sensor import (
    SENSORS,
    ClaudeUsageSensor,
    _scoped_description,
)

from .conftest import CF_CLEARANCE, ORG_ID, SESSION_KEY, mock_optional_endpoints

_USAGE_URL = BASE_URL + USAGE_ENDPOINT.format(org_id=ORG_ID)

# ── validate_credentials ────────────────────────────────────────────────────


async def test_validate_credentials_success(
    hass: HomeAssistant, aioclient_mock, fake_raw_api_data
):
    """HTTP 200 → returns parsed JSON without raising."""
    aioclient_mock.get(_USAGE_URL, json=fake_raw_api_data)
    mock_optional_endpoints(aioclient_mock)
    result, _cookies = await validate_credentials(hass, SESSION_KEY, CF_CLEARANCE, ORG_ID)

    assert result["session_5h"]["utilization"] == 42


async def test_validate_credentials_session_expired(hass: HomeAssistant, aioclient_mock):
    """HTTP 401 without Cloudflare body → ConfigEntryAuthFailed('session_expired')."""
    aioclient_mock.get(_USAGE_URL, text="Unauthorized", status=401)
    with pytest.raises(ConfigEntryAuthFailed, match="session_expired"):
        await validate_credentials(hass, SESSION_KEY, CF_CLEARANCE, ORG_ID)


async def test_validate_credentials_cloudflare_block(hass: HomeAssistant, aioclient_mock):
    """HTTP 403 with Cloudflare body → ConfigEntryAuthFailed('cf_clearance_expired')."""
    aioclient_mock.get(_USAGE_URL, text="Just a moment... cloudflare", status=403)
    with pytest.raises(ConfigEntryAuthFailed, match="cf_clearance_expired"):
        await validate_credentials(hass, SESSION_KEY, CF_CLEARANCE, ORG_ID)


async def test_validate_credentials_302_redirect(hass: HomeAssistant, aioclient_mock):
    """HTTP 302 → ConfigEntryAuthFailed('session_expired')."""
    aioclient_mock.get(
        _USAGE_URL, status=302, headers={"Location": "https://claude.ai/login"}
    )
    with pytest.raises(ConfigEntryAuthFailed, match="session_expired"):
        await validate_credentials(hass, SESSION_KEY, CF_CLEARANCE, ORG_ID)


async def test_validate_credentials_unexpected_status(hass: HomeAssistant, aioclient_mock):
    """HTTP 500 → UpdateFailed."""
    aioclient_mock.get(_USAGE_URL, status=500, text="Internal Server Error")
    with pytest.raises(UpdateFailed, match="500"):
        await validate_credentials(hass, SESSION_KEY, CF_CLEARANCE, ORG_ID)


# ── ClaudeUsageCoordinator ──────────────────────────────────────────────────


async def test_coordinator_success_updates_metrics(
    hass: HomeAssistant, aioclient_mock, mock_entry, fake_raw_api_data
):
    """Successful fetch updates data and increments total_requests / last_response_ms."""
    mock_entry.add_to_hass(hass)
    coordinator = ClaudeUsageCoordinator(hass, mock_entry)

    aioclient_mock.get(_USAGE_URL, json=fake_raw_api_data)
    mock_optional_endpoints(aioclient_mock)
    data = await coordinator._async_update_data()

    assert data["session_5h"]["utilization"] == 42
    assert coordinator.metrics.total_requests == 1
    assert coordinator.metrics.failed_requests == 0
    assert coordinator.metrics.last_response_ms is not None
    assert coordinator.metrics.last_success_at is not None


async def test_coordinator_auth_failure_increments_failed(
    hass: HomeAssistant, aioclient_mock, mock_entry
):
    """Auth failure increments failed_requests and re-raises ConfigEntryAuthFailed."""
    mock_entry.add_to_hass(hass)
    coordinator = ClaudeUsageCoordinator(hass, mock_entry)

    aioclient_mock.get(_USAGE_URL, text="Unauthorized", status=401)
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

    assert coordinator.metrics.total_requests == 1
    assert coordinator.metrics.failed_requests == 1


async def test_coordinator_cookie_renewal(
    hass: HomeAssistant, aioclient_mock, mock_entry, fake_raw_api_data
):
    """When server sends a new cf_clearance cookie, cookie_renewals is incremented."""
    mock_entry.add_to_hass(hass)
    coordinator = ClaudeUsageCoordinator(hass, mock_entry)

    aioclient_mock.get(
        _USAGE_URL,
        json=fake_raw_api_data,
        cookies={"cf_clearance": "new-clearance-value"},
    )
    mock_optional_endpoints(aioclient_mock)
    await coordinator._async_update_data()

    assert coordinator.metrics.cookie_renewals == 1
    assert mock_entry.data["cf_clearance"] == "new-clearance-value"


# ── _transform ───────────────────────────────────────────────────────────────


def test_transform_extended_payload(fake_raw_api_data):
    """Limits, scoped limits, breakdown and credit are extracted from the payload."""
    data = _transform(fake_raw_api_data)

    assert data["session_5h"]["severity"] == "normal"
    assert data["session_5h"]["is_active"] is True
    assert data["weekly"]["severity"] == "warning"
    assert data["breakdown"] == {"claude_code": 80, "chat": 20, "cowork": 0, "other": 0}
    assert data["credit"]["used"] == 25.0
    assert data["credit"]["remaining"] == 225.0
    assert data["credit"]["limit"] == 250

    (scoped,) = data["scoped_limits"]
    assert scoped["key"] == "fable"
    assert scoped["name"] == "Fable"
    assert scoped["utilization"] == 30
    assert scoped["allowance_percent_of_weekly"] == 50


def test_transform_legacy_payload():
    """A payload without the newer blocks yields empty/None values, not errors."""
    data = _transform(
        {"five_hour": {"utilization": 1.0, "resets_at": None}, "seven_day": None}
    )

    assert data["session_5h"]["utilization"] == 1.0
    assert data["session_5h"]["severity"] is None
    assert data["weekly"] is None
    assert data["scoped_limits"] == []
    assert data["breakdown"] == {}
    assert data["credit"] is None


def test_scoped_sensor_value_and_attributes(fake_raw_api_data):
    """A scoped-limit sensor exposes its percentage and share attributes."""
    coordinator = MagicMock()
    coordinator.data = _transform(fake_raw_api_data)

    description = _scoped_description(coordinator.data["scoped_limits"][0])
    sensor = _make_sensor(coordinator, description)

    assert description.key == "weekly_scoped_fable"
    assert sensor.native_value == 30
    assert sensor.extra_state_attributes["allowance_percent_of_weekly"] == 50


def test_session_sensor_attributes(fake_raw_api_data):
    """Session sensor carries severity / is_active / resets_at as attributes."""
    coordinator = MagicMock()
    coordinator.data = _transform(fake_raw_api_data)

    session_desc = next(s for s in SENSORS if s.key == "session_utilization")
    sensor = _make_sensor(coordinator, session_desc)

    assert sensor.extra_state_attributes == {
        "severity": "normal",
        "is_active": True,
        "resets_at": "2026-04-14T05:00:00+00:00",
    }


# ── UsageMetrics defaults ────────────────────────────────────────────────────


def test_usage_metrics_defaults():
    m = UsageMetrics()
    assert m.total_requests == 0
    assert m.failed_requests == 0
    assert m.cookie_renewals == 0
    assert m.last_success_at is None
    assert m.last_response_ms is None


# ── Sensor native_value ──────────────────────────────────────────────────────


def _make_sensor(coordinator, description):
    """Instantiate a ClaudeUsageSensor without going through HA entity registry."""
    sensor = ClaudeUsageSensor.__new__(ClaudeUsageSensor)
    sensor.coordinator = coordinator
    sensor.entity_description = description
    return sensor


def test_usage_sensor_reads_value_fn(fake_usage_data):
    """Usage sensor extracts the correct value from coordinator.data."""
    coordinator = MagicMock()
    coordinator.data = fake_usage_data

    session_desc = next(s for s in SENSORS if s.key == "session_utilization")
    sensor = _make_sensor(coordinator, session_desc)
    assert sensor.native_value == 42


def test_usage_sensor_none_when_data_missing():
    """Usage sensor returns None when coordinator.data is None."""
    coordinator = MagicMock()
    coordinator.data = None

    session_desc = next(s for s in SENSORS if s.key == "session_utilization")
    sensor = _make_sensor(coordinator, session_desc)
    assert sensor.native_value is None


# ── Sensor available ─────────────────────────────────────────────────────────


def test_usage_sensor_unavailable_when_no_data():
    """Usage sensor.available is False when coordinator.data is None."""
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.data = None

    session_desc = next(s for s in SENSORS if s.key == "session_utilization")
    sensor = ClaudeUsageSensor.__new__(ClaudeUsageSensor)
    sensor.coordinator = coordinator
    sensor.entity_description = session_desc
    # Bypass CoordinatorEntity.available by calling the property directly
    assert sensor.available is False


# ── Helper functions ─────────────────────────────────────────────────────────


def test_mask_short_value():
    assert _mask("abc") == "abc***"


def test_mask_long_value():
    result = _mask("sk-ant-session-supersecrettoken")
    assert result == "sk-ant-ses***"
    assert "supersecrettoken" not in result


def test_mask_empty():
    assert _mask("") == ""


def test_success_rate_normal():
    assert _success_rate(100, 10) == 90.0


def test_success_rate_zero_total():
    assert _success_rate(0, 0) is None


def test_success_rate_all_failed():
    assert _success_rate(5, 5) == 0.0


# ── Endpoints optionnels + nouveaux champs ──────────────────────────────────

_ORG_URL = BASE_URL + OPTIONAL_ENDPOINTS["organization"].format(org_id=ORG_ID)
_PREPAID_URL = BASE_URL + OPTIONAL_ENDPOINTS["prepaid_credits"].format(org_id=ORG_ID)


async def test_fetch_includes_optional_endpoints(
    hass: HomeAssistant,
    aioclient_mock,
    fake_raw_api_data,
    fake_organization_data,
    fake_prepaid_credits_data,
):
    """Optional endpoints feed plan, usage credits and the raw payloads."""
    aioclient_mock.get(_USAGE_URL, json=fake_raw_api_data)
    mock_optional_endpoints(
        aioclient_mock,
        organization=fake_organization_data,
        prepaid_credits=fake_prepaid_credits_data,
    )
    result, _cookies = await validate_credentials(hass, SESSION_KEY, CF_CLEARANCE, ORG_ID)

    assert result["subscription_type"] == "Max 5x"
    assert result["usage_credits"] == {"amount": 12.5, "amount_cents": 1250, "currency": "USD"}
    assert set(result["raw"]) == {"usage", "organization", "prepaid_credits"}


async def test_optional_endpoint_failure_is_ignored(
    hass: HomeAssistant, aioclient_mock, fake_raw_api_data
):
    """A failing optional endpoint never fails the update."""
    aioclient_mock.get(_USAGE_URL, json=fake_raw_api_data)
    aioclient_mock.get(_ORG_URL, status=404, text="Not found")
    aioclient_mock.get(_PREPAID_URL, status=500, text="boom")
    mock_optional_endpoints(aioclient_mock)
    result, _cookies = await validate_credentials(hass, SESSION_KEY, CF_CLEARANCE, ORG_ID)

    assert result["session_5h"]["utilization"] == 42
    assert result["subscription_type"] is None
    assert result["usage_credits"]["amount"] is None
    assert set(result["raw"]) == {"usage"}


def test_transform_subscription_from_capabilities(fake_raw_api_data):
    data = _transform(fake_raw_api_data, {"organization": {"capabilities": ["chat", "claude_pro"]}})
    assert data["subscription_type"] == "Pro"


def test_transform_cloud_credits_and_limit_resets(fake_raw_api_data):
    raw = {
        **fake_raw_api_data,
        "cloud_session_credits": {
            "remaining_cents": 1000,
            "total_cents": 10000,
            "expires_at": "2026-11-05T07:59:00+00:00",
            "currency": "USD",
        },
        "limit_resets": [
            {"expires_at": "2026-11-20T00:00:00+00:00"},
            {"expires_at": "2026-11-01T00:00:00+00:00"},
        ],
    }
    del raw["iguana_necktie"]
    data = _transform(raw)

    assert data["cloud_credits"] == {
        "remaining": 10.0,
        "total": 100.0,
        "expires_at": "2026-11-05T07:59:00+00:00",
        "currency": "USD",
    }
    assert data["limit_resets"] == {"count": 2, "next_expires_at": "2026-11-01T00:00:00+00:00"}


def test_transform_unknown_sections_are_none(fake_raw_api_data):
    raw = {k: v for k, v in fake_raw_api_data.items() if k != "iguana_necktie"}
    data = _transform(raw)
    assert data["cloud_credits"]["remaining"] is None
    assert data["limit_resets"]["count"] is None


def test_new_sensors_read_values(fake_usage_data):
    coordinator = MagicMock()
    coordinator.data = fake_usage_data

    def value(key):
        return _make_sensor(coordinator, next(s for s in SENSORS if s.key == key)).native_value

    assert value("subscription_type") == "Pro"
    assert value("limit_resets_count") == 1
    assert value("cloud_credits_left") == 10.0
    assert value("cloud_credits_total") == 100.0
    assert value("cloud_credits_expires_at").isoformat() == "2026-11-05T07:59:00+00:00"
    assert value("usage_credits") == 12.5
    assert value("usage_credits_enabled") == "on"
    assert value("monthly_spend_limit") == 40.0
    assert value("monthly_spend_used") == 0.1


def test_usage_sensor_exposes_resets_at(fake_usage_data):
    coordinator = MagicMock()
    coordinator.data = fake_usage_data

    session_desc = next(s for s in SENSORS if s.key == "session_utilization")
    sensor = _make_sensor(coordinator, session_desc)
    assert sensor.extra_state_attributes == {
        "severity": None,
        "is_active": None,
        "resets_at": "2026-04-14T05:00:00+00:00",
    }


def test_transform_codenamed_sections(fake_raw_api_data):
    raw = {
        **fake_raw_api_data,
        "extra_usage": None,
        "iguana_necktie": {
            "utilization": 89.707163,
            "resets_at": "2026-11-05T07:59:00+00:00",
            "limit_dollars": 100,
            "used_dollars": 89.707163,
            "remaining_dollars": 10.292837000000006,
        },
        "cedar_ember": {
            "grants": [
                {"resets_left": 0, "ends_at": "2026-10-22T16:00:00+00:00"},
                {"resets_left": 2, "ends_at": "2026-11-20T00:00:00+00:00"},
            ],
        },
    }
    data = _transform(raw)

    assert data["cloud_credits"] == {
        "remaining": 10.29,
        "total": 100.0,
        "expires_at": "2026-11-05T07:59:00+00:00",
        "currency": "USD",
    }
    assert data["limit_resets"] == {"count": 2, "next_expires_at": "2026-11-20T00:00:00+00:00"}
    assert data["extra_usage"]["used"] is None
    assert data["extra_usage"]["limit"] is None


def test_transform_extra_usage_falls_back_to_overage_spend_limit(fake_raw_api_data):
    raw = {**fake_raw_api_data, "extra_usage": None}
    overage = {"is_enabled": False, "monthly_credit_limit": 4000, "used_credits": 0, "currency": "USD"}
    data = _transform(raw, {"overage_spend_limit": overage})

    assert data["extra_usage"] == {
        "enabled": False,
        "used": 0,
        "limit": 4000,
        "utilization": 0.0,
        "currency": "USD",
    }


def test_transform_extra_usage_null_fields_fall_back_to_overage(fake_raw_api_data):
    raw = {
        **fake_raw_api_data,
        "extra_usage": {"is_enabled": False, "monthly_limit": None, "used_credits": None, "currency": None},
    }
    overage = {"is_enabled": False, "monthly_credit_limit": 4000, "used_credits": 0, "currency": "USD"}
    data = _transform(raw, {"overage_spend_limit": overage})

    assert data["extra_usage"]["limit"] == 4000
    assert data["extra_usage"]["used"] == 0
    assert data["extra_usage"]["currency"] == "USD"
