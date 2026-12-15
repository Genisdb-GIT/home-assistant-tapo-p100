"""Onboarding, validation, defaults, and disabling local events."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tapo.config_flow import TapoConfigFlow
from custom_components.tapo.const import DOMAIN
from custom_components.tapo.hub.local_push import (
    CONF_LOCAL_PUSH_LEGACY_DEGREES,
    async_validate_push,
)

A = "A" * 40
CHOICES = [{"value": A, "label": "Test knob"}]
DATA = {"host": "192.0.2.1", "username": "user", "password": "secret"}


@pytest.mark.parametrize("compatibility", [False, True])
async def test_first_h100_setup_offers_push_with_all_knobs_selected(
    hass, compatibility
):
    device = SimpleNamespace(
        model="H100",
        nickname="Test hub",
        host=DATA["host"],
        mac="AA:BB:CC:DD:EE:FF",
        children=[SimpleNamespace(model="S200D", device_id=A, nickname="Test knob")],
    )
    with (
        patch.object(
            TapoConfigFlow, "_async_get_device", AsyncMock(return_value=device)
        ),
        patch("custom_components.tapo.async_setup_entry", AsyncMock(return_value=True)),
        patch(
            "custom_components.tapo.config_flow.async_validate_push",
            AsyncMock(return_value={}),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}, data=DATA
        )
        assert result["step_id"] == "local_push"
        assert result["data_schema"]({})["local_push_device_ids"] == [A]
        assert result["data_schema"]({})[CONF_LOCAL_PUSH_LEGACY_DEGREES] is False
        final = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "local_push_device_ids": [A],
                "local_push_port": 18081,
                "local_push_host": "192.0.2.2",
                CONF_LOCAL_PUSH_LEGACY_DEGREES: compatibility,
            },
        )
        assert final["type"] == "create_entry"
        assert final["data"]["local_push_port"] == 18081
        assert final["data"]["local_push_device_ids"] == [A]
        assert final["data"]["password"] == DATA["password"]
        assert final["data"][CONF_LOCAL_PUSH_LEGACY_DEGREES] is compatibility


async def test_options_can_enable_and_disable_legacy_degrees(hass, monkeypatch):
    monkeypatch.setattr(
        "custom_components.tapo.config_flow.async_validate_push",
        AsyncMock(return_value={}),
    )
    entry = MockConfigEntry(
        domain=DOMAIN, data=DATA | {"local_push_device_ids": [A]}, version=8
    )
    entry.add_to_hass(hass)
    hass.data[DOMAIN] = {
        entry.entry_id: SimpleNamespace(
            device=SimpleNamespace(model="H100"),
            child_coordinators=[
                SimpleNamespace(
                    device=SimpleNamespace(model="S200D", device_id=A, nickname="Knob")
                )
            ],
            local_push=None,
        )
    }
    for compatibility in [True, False]:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        defaults = result["data_schema"]({"host": DATA["host"]})
        assert defaults[CONF_LOCAL_PUSH_LEGACY_DEGREES] is (not compatibility)
        final = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"host": DATA["host"], CONF_LOCAL_PUSH_LEGACY_DEGREES: compatibility},
        )
        assert final["type"] == "create_entry"
        assert entry.data[CONF_LOCAL_PUSH_LEGACY_DEGREES] is compatibility
        assert entry.data["local_push_device_ids"] == [A]


async def test_options_errors_do_not_save_and_empty_selection_disables(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, data=DATA | {"local_push_device_ids": [A]}, version=8
    )
    entry.add_to_hass(hass)
    hass.data[DOMAIN] = {
        entry.entry_id: SimpleNamespace(
            device=SimpleNamespace(model="H100"),
            child_coordinators=[
                SimpleNamespace(
                    device=SimpleNamespace(model="S200D", device_id=A, nickname="Knob")
                )
            ],
            local_push=None,
        )
    }
    result = await hass.config_entries.options.async_init(entry.entry_id)
    invalid = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "host": DATA["host"],
            "local_push_device_ids": [A],
            "local_push_host": "not-an-ip",
            "local_push_port": 18080,
        },
    )
    assert invalid["errors"] == {"local_push_host": "invalid_receiver_address"}
    assert entry.data["local_push_device_ids"] == [A]
    final = await hass.config_entries.options.async_configure(
        result["flow_id"], {"host": DATA["host"], "local_push_device_ids": []}
    )
    assert final["type"] == "create_entry"
    assert entry.data["local_push_device_ids"] == []
    assert entry.data["password"] == DATA["password"]


async def test_failed_entry_options_can_disable_without_live_device(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, data=DATA | {"local_push_device_ids": [A]}, version=8
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "local_push_device_ids" in result["data_schema"]({"host": DATA["host"]})
    final = await hass.config_entries.options.async_configure(
        result["flow_id"], {"host": DATA["host"], "local_push_device_ids": []}
    )
    assert final["type"] == "create_entry"


async def test_unknown_knob_and_invalid_ip_are_actionable(hass):
    errors = await async_validate_push(
        hass, DATA | {"local_push_device_ids": ["B" * 40]}, CHOICES
    )
    assert errors == {"local_push_device_ids": "invalid_push_devices"}
    errors = await async_validate_push(
        hass,
        DATA | {"local_push_device_ids": [A], "local_push_host": "0.0.0.0"},
        CHOICES,
    )
    assert errors == {"local_push_host": "invalid_receiver_address"}


async def test_port_conflict_and_current_receiver_exemption(hass):
    data = DATA | {
        "local_push_device_ids": [A],
        "local_push_host": "127.0.0.1",
        "local_push_port": 18080,
    }
    with patch("custom_components.tapo.hub.local_push.socket.socket") as probe:
        probe.return_value.__enter__.return_value.bind.side_effect = OSError("in use")
        assert await async_validate_push(hass, data, CHOICES) == {
            "base": "receiver_unavailable"
        }
        # The existing receiver already owns both sockets; do not reject its settings.
        hass.data["tapo_local_push_discovery"] = {"127.0.0.1": object()}
        assert (
            await async_validate_push(
                hass,
                data,
                CHOICES,
                current=SimpleNamespace(host="127.0.0.1", port=18080, listening=True),
            )
            == {}
        )
        # A failed manager with the same configured ports owns no sockets.
        assert await async_validate_push(
            hass,
            data,
            CHOICES,
            current=SimpleNamespace(host="127.0.0.1", port=18080, listening=False),
        ) == {"base": "receiver_unavailable"}


@pytest.mark.parametrize("hub_address", ["192.0.2.1", "192.0.2.1:80", "192.0.2.1:8080"])
async def test_validation_routes_to_hub_ip_without_management_port(hass, hub_address):
    with (
        patch(
            "custom_components.tapo.hub.local_push.async_get_source_ip",
            AsyncMock(return_value="127.0.0.1"),
        ) as source_ip,
        patch("custom_components.tapo.hub.local_push.socket.socket"),
    ):
        assert (
            await async_validate_push(
                hass,
                DATA | {"host": hub_address, "local_push_device_ids": [A]},
                CHOICES,
            )
            == {}
        )
    source_ip.assert_awaited_once_with(hass, target_ip="192.0.2.1")


def test_s200b_is_never_auto_selected_by_experimental_toggle():
    """An explicit second Configure step is required before S200B hub writes."""
    from custom_components.tapo.config_flow import push_choices, push_schema
    from custom_components.tapo.hub.local_push import (
        CONF_LOCAL_PUSH_S200B_EXPERIMENTAL,
    )

    knob_b = "B" * 40
    knob_d = "D" * 40
    hub = SimpleNamespace(
        children=[
            SimpleNamespace(model="S200B", device_id=knob_b, nickname="Robot"),
            SimpleNamespace(model="S200D", device_id=knob_d, nickname="Dimmer"),
        ]
    )
    assert [c["value"] for c in push_choices(hub)] == [knob_d]
    choices = push_choices(hub, include_s200b=True)
    assert {c["value"] for c in choices} == {knob_b, knob_d}
    data = {CONF_LOCAL_PUSH_S200B_EXPERIMENTAL: True}
    defaults = push_schema(data, choices)({})
    assert defaults[CONF_LOCAL_PUSH_S200B_EXPERIMENTAL] is True
    assert defaults["local_push_device_ids"] == [knob_d]


async def test_s200b_is_not_selected_during_initial_setup(hass):
    """The first setup step must not create rules for a solitary S200B."""
    from custom_components.tapo.hub.local_push import (
        CONF_LOCAL_PUSH_S200B_EXPERIMENTAL,
    )

    knob_b = "B" * 40
    device = SimpleNamespace(
        model="H100",
        nickname="Test hub",
        host=DATA["host"],
        mac="AA:BB:CC:DD:EE:FE",
        children=[SimpleNamespace(model="S200B", device_id=knob_b, nickname="Robot")],
    )
    with (
        patch.object(
            TapoConfigFlow, "_async_get_device", AsyncMock(return_value=device)
        ),
        patch("custom_components.tapo.async_setup_entry", AsyncMock(return_value=True)),
        patch(
            "custom_components.tapo.config_flow.async_validate_push",
            AsyncMock(return_value={}),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}, data=DATA
        )
        assert result["step_id"] == "local_push"
        assert result["data_schema"]({})["local_push_device_ids"] == []
        final = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_LOCAL_PUSH_S200B_EXPERIMENTAL: True}
        )
        assert final["type"] == "create_entry"
        assert final["data"][CONF_LOCAL_PUSH_S200B_EXPERIMENTAL] is True
        assert final["data"].get("local_push_device_ids", []) == []
