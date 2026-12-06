"""The STREAM AC 5000 schedule actions: set and remove scheduled tasks.

The task frames themselves are the recorded task format pinned in
`tests/test_stream_ac5000_commands.py`. These tests cover what the actions
decide: which task a call updates, when it adds one, which overlaps refuse
it, and that a second call in the same automation sees the first one's
result. The task list is the one a real `ES21` reported (`es21_once_task`):
a daily charge task 01:00 to 04:30 as number 1 and a once charge task 11:00
to 12:00 as number 2.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.const import DOMAIN
from custom_components.ecoflow_energy.coordinator import (
    EcoFlowDeviceCoordinator,
    ScheduleWindowOverlap,
)
from custom_components.ecoflow_energy.ecoflow.parsers.stream_ac5000_proto import (
    parse_stream_ac5000_message,
)
from custom_components.ecoflow_energy.ecoflow.proto.decoder import (
    decode_header_message,
)
from custom_components.ecoflow_energy.services import (
    SERVICE_REMOVE_STREAM_SCHEDULE_TASKS,
    SERVICE_SET_STREAM_SCHEDULE_TASK,
    async_setup_services,
)

from .test_stream_ac5000_controls import _coordinator, _sender
from .test_stream_ac5000_entities import ES22_DEVICE

ONCE_TASK = (
    Path(__file__).parent.parent
    / "fixtures"
    / "stream_ac5000"
    / "es21_once_task_masked.json"
)


def _reported() -> dict[str, Any]:
    state: dict[str, Any] = {}
    for frame in json.loads(ONCE_TASK.read_text(encoding="utf-8"))["frames"]:
        parsed = parse_stream_ac5000_message(bytes.fromhex(frame["hex"]))
        if parsed:
            state.update(parsed)
    return state


def _fields(raw: bytes) -> list[tuple[int, int | bytes]]:
    out: list[tuple[int, int | bytes]] = []
    pos = 0
    while pos < len(raw):
        key, pos = _varint(raw, pos)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = _varint(raw, pos)
            out.append((number, value))
        elif wire == 2:
            length, pos = _varint(raw, pos)
            out.append((number, raw[pos : pos + length]))
            pos += length
        else:
            raise AssertionError(f"unexpected wire type {wire}")
    return out


def _varint(raw: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = raw[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return value, pos


def _tasks_sent(coordinator: EcoFlowDeviceCoordinator) -> list[dict[int, Any]]:
    """Each sent frame's task as {field: value}, in the order sent."""
    sent = []
    for call in _sender(coordinator).call_args_list:
        headers, _ = decode_header_message(call.args[0])
        pdata = bytes.fromhex(headers[0]["pdata"])
        top = dict(_fields(pdata))
        assert top[1] == 39
        task_list = top[39]
        assert isinstance(task_list, bytes)
        task = dict(_fields(dict(_fields(task_list))[1]))  # type: ignore[arg-type]
        sent.append(task)
    return sent


def _window(task: dict[int, Any]) -> tuple[int, int]:
    packed, _ = _varint(task[7], 0)
    return packed & 0xFFFF, packed >> 16


@pytest.fixture
def coordinator(
    hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
) -> EcoFlowDeviceCoordinator:
    return _coordinator(hass, enhanced_config_entry, _reported())


class TestSetTask:
    async def test_a_free_window_adds_a_daily_task_under_the_next_number(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        slot = await coordinator.async_set_stream_ac5000_schedule_task(
            kind="charge", start_min=300, end_min=420, power_w=1800, soc_target=90
        )

        assert slot is None
        [task] = _tasks_sent(coordinator)
        assert task[1] == 1  # add
        assert task[2] == 3  # after the highest listed number, 2
        assert task[5] == 1  # daily
        assert _window(task) == (300, 420)
        assert coordinator.data["scheduled_task_slot_max"] == 3

    async def test_two_adds_in_a_row_take_two_numbers(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        await coordinator.async_set_stream_ac5000_schedule_task(
            kind="charge", start_min=300, end_min=360, power_w=1000
        )
        await coordinator.async_set_stream_ac5000_schedule_task(
            kind="discharge", start_min=1020, end_min=1200, power_w=800
        )

        assert [task[2] for task in _tasks_sent(coordinator)] == [3, 4]

    async def test_the_same_window_updates_that_task_and_keeps_its_repeat(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        """Task 2 is a once task: the update must not turn it into a daily one."""
        slot = await coordinator.async_set_stream_ac5000_schedule_task(
            kind="charge", start_min=660, end_min=720, power_w=1200
        )

        assert slot == 2
        [task] = _tasks_sent(coordinator)
        assert task[1] == 2  # update
        assert task[2] == 2
        assert task[5] == 4  # once, as the device holds it
        assert task[6] == 1037584  # its date, echoed
        assert _window(task) == (660, 720)

    async def test_an_overlap_refuses_and_sends_nothing(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        with pytest.raises(ScheduleWindowOverlap) as err:
            await coordinator.async_set_stream_ac5000_schedule_task(
                kind="discharge", start_min=180, end_min=600, power_w=500
            )

        assert err.value.slots == [1]
        _sender(coordinator).assert_not_called()

    async def test_replace_overlapping_removes_first_then_adds(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        await coordinator.async_set_stream_ac5000_schedule_task(
            kind="charge",
            start_min=0,
            end_min=1439,
            power_w=1500,
            replace_overlapping=True,
        )

        sent = _tasks_sent(coordinator)
        assert [(task[1], task[2]) for task in sent] == [(3, 1), (3, 2), (1, 3)]
        assert coordinator.data["scheduled_tasks"] == []

    async def test_a_window_across_midnight_is_refused(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        with pytest.raises(ValueError):
            await coordinator.async_set_stream_ac5000_schedule_task(
                kind="charge", start_min=1380, end_min=120, power_w=1000
            )
        _sender(coordinator).assert_not_called()


class TestRemoveTasks:
    async def test_by_kind(self, coordinator: EcoFlowDeviceCoordinator) -> None:
        removed = await coordinator.async_remove_stream_ac5000_tasks(kind="charge")

        assert removed == [1, 2]
        assert [task[1] for task in _tasks_sent(coordinator)] == [3, 3]
        assert coordinator.data["scheduled_tasks"] == []

    async def test_by_window(self, coordinator: EcoFlowDeviceCoordinator) -> None:
        removed = await coordinator.async_remove_stream_ac5000_tasks(
            start_min=60, end_min=270
        )

        assert removed == [1]
        assert [task["slot"] for task in coordinator.data["scheduled_tasks"]] == [2]

    async def test_nothing_matching_sends_nothing(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        assert (
            await coordinator.async_remove_stream_ac5000_tasks(kind="discharge") == []
        )
        _sender(coordinator).assert_not_called()

    async def test_no_criteria_is_refused(
        self, coordinator: EcoFlowDeviceCoordinator
    ) -> None:
        with pytest.raises(ValueError):
            await coordinator.async_remove_stream_ac5000_tasks()


class TestActions:
    """The registered actions, called the way an automation calls them."""

    @pytest.fixture
    def device_id(
        self,
        hass: HomeAssistant,
        enhanced_config_entry: MockConfigEntry,
        coordinator: EcoFlowDeviceCoordinator,
    ) -> str:
        hass.data.setdefault(DOMAIN, {})[enhanced_config_entry.entry_id] = {
            ES22_DEVICE["sn"]: coordinator
        }
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=enhanced_config_entry.entry_id,
            identifiers={(DOMAIN, ES22_DEVICE["sn"])},
        )
        async_setup_services(hass)
        return device.id

    async def test_set_then_remove(
        self,
        hass: HomeAssistant,
        coordinator: EcoFlowDeviceCoordinator,
        device_id: str,
    ) -> None:
        response = await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_STREAM_SCHEDULE_TASK,
            {
                "device_id": device_id,
                "kind": "charge",
                "start": "05:00",
                "end": "07:00",
                "power": 2000,
            },
            blocking=True,
            return_response=True,
        )
        assert response == {"updated_slot": None}
        [task] = _tasks_sent(coordinator)
        assert _window(task) == (300, 420)

        response = await hass.services.async_call(
            DOMAIN,
            SERVICE_REMOVE_STREAM_SCHEDULE_TASKS,
            {"device_id": device_id, "slot": 2},
            blocking=True,
            return_response=True,
        )
        assert response == {"removed_slots": [2]}

    async def test_end_of_day_is_written_as_23_59(
        self,
        hass: HomeAssistant,
        coordinator: EcoFlowDeviceCoordinator,
        device_id: str,
    ) -> None:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_STREAM_SCHEDULE_TASK,
            {
                "device_id": device_id,
                "kind": "discharge",
                "start": "17:00",
                "end": "00:00",
                "power": 800,
            },
            blocking=True,
        )
        [task] = _tasks_sent(coordinator)
        assert _window(task) == (1020, 1439)

    async def test_an_overlap_is_a_validation_error(
        self, hass: HomeAssistant, device_id: str
    ) -> None:
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SET_STREAM_SCHEDULE_TASK,
                {
                    "device_id": device_id,
                    "kind": "charge",
                    "start": "04:00",
                    "end": "06:00",
                    "power": 1000,
                },
                blocking=True,
            )
        assert err.value.translation_key == "schedule_overlap"
        assert err.value.translation_placeholders == {"slots": "1"}

    async def test_a_failed_write_is_an_error(
        self,
        hass: HomeAssistant,
        coordinator: EcoFlowDeviceCoordinator,
        device_id: str,
    ) -> None:
        _sender(coordinator).return_value = False
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SET_STREAM_SCHEDULE_TASK,
                {
                    "device_id": device_id,
                    "kind": "charge",
                    "start": "05:00",
                    "end": "06:00",
                    "power": 1000,
                },
                blocking=True,
            )
        assert err.value.translation_key == "schedule_write_failed"

    async def test_another_device_is_refused(
        self, hass: HomeAssistant, enhanced_config_entry: MockConfigEntry
    ) -> None:
        enhanced_config_entry.add_to_hass(hass)
        other = dr.async_get(hass).async_get_or_create(
            config_entry_id=enhanced_config_entry.entry_id,
            identifiers={(DOMAIN, "R351ZZZZZZZZZZZZ")},
        )
        async_setup_services(hass)
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_REMOVE_STREAM_SCHEDULE_TASKS,
                {"device_id": other.id, "kind": "charge"},
                blocking=True,
            )
        assert err.value.translation_key == "schedule_device_not_supported"
