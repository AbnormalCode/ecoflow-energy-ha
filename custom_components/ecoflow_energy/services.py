"""Actions for the STREAM AC 5000 family's charge and discharge schedule.

The power numbers change the one settable task of each kind. These two
actions edit the schedule itself, so an automation can plan a day, for
example add a charge window when the electricity price drops below a
threshold and remove it when the price rises again:

- `ecoflow_energy.set_stream_schedule_task` adds a daily task for a window, or
  updates the task of that kind already set for exactly that window.
- `ecoflow_energy.remove_stream_schedule_tasks` removes the tasks matching a
  number, a kind or a window.

Both refuse before anything is sent when the target is not a STREAM AC 5000
or STREAM 5000 this integration may write to, or when the schedule has not
been read yet.
"""

from __future__ import annotations

from datetime import time
from typing import Any

import voluptuous as vol
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import (
    DEVICE_TYPE_STREAM_AC5000,
    DOMAIN,
    supports_stream_ac5000_controls,
)
from .coordinator import (
    DeviceValueNotReported,
    EcoFlowDeviceCoordinator,
    ScheduleWindowOverlap,
    ScheduleWriteFailed,
)
from .ecoflow.stream_ac5000_commands import MAX_TASK_POWER_W, MINUTES_PER_DAY

SERVICE_SET_STREAM_SCHEDULE_TASK = "set_stream_schedule_task"
SERVICE_REMOVE_STREAM_SCHEDULE_TASKS = "remove_stream_schedule_tasks"

ATTR_DEVICE_ID = "device_id"
ATTR_KIND = "kind"
ATTR_START = "start"
ATTR_END = "end"
ATTR_POWER = "power"
ATTR_SOC_TARGET = "soc_target"
ATTR_ENABLED = "enabled"
ATTR_REPLACE_OVERLAPPING = "replace_overlapping"
ATTR_SLOT = "slot"

KINDS = ("charge", "discharge")

SET_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_KIND): vol.In(KINDS),
        vol.Required(ATTR_START): cv.time,
        vol.Required(ATTR_END): cv.time,
        vol.Required(ATTR_POWER): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=MAX_TASK_POWER_W)
        ),
        vol.Optional(ATTR_SOC_TARGET, default=100): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=100)
        ),
        vol.Optional(ATTR_ENABLED, default=True): cv.boolean,
        vol.Optional(ATTR_REPLACE_OVERLAPPING, default=False): cv.boolean,
    }
)

REMOVE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_SLOT): vol.All(vol.Coerce(int), vol.Range(min=1)),
        vol.Optional(ATTR_KIND): vol.In(KINDS),
        vol.Optional(ATTR_START): cv.time,
        vol.Optional(ATTR_END): cv.time,
    }
)


def _start_minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _end_minutes(value: time) -> int:
    """An end time in minutes; 00:00 is the end of the day.

    Stored as 23:59, the end the integration's own whole-day task uses, rather
    than as 00:00, which the device reads as a window running into tomorrow.
    """
    minutes = value.hour * 60 + value.minute
    return MINUTES_PER_DAY - 1 if minutes == 0 else minutes


def _coordinator(hass: HomeAssistant, device_id: str) -> EcoFlowDeviceCoordinator:
    """The coordinator of a STREAM AC 5000 this integration may write to."""
    device = dr.async_get(hass).async_get(device_id)
    serials = (
        {ident for domain, ident in device.identifiers if domain == DOMAIN}
        if device is not None
        else set()
    )
    for coordinators in hass.data.get(DOMAIN, {}).values():
        if not isinstance(coordinators, dict):
            continue
        for coordinator in coordinators.values():
            if (
                isinstance(coordinator, EcoFlowDeviceCoordinator)
                and coordinator.device_sn in serials
                and coordinator.device_type == DEVICE_TYPE_STREAM_AC5000
                and supports_stream_ac5000_controls(coordinator.device_sn)
            ):
                return coordinator
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="schedule_device_not_supported",
    )


def _not_ready() -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key="schedule_not_ready"
    )


def _write_failed(err: ScheduleWriteFailed) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="schedule_write_failed",
        translation_placeholders={"removed": ", ".join(map(str, err.removed)) or "-"},
    )


async def _async_set_task(call: ServiceCall) -> ServiceResponse:
    data = call.data
    coordinator = _coordinator(call.hass, data[ATTR_DEVICE_ID])
    try:
        slot = await coordinator.async_set_stream_ac5000_schedule_task(
            kind=data[ATTR_KIND],
            start_min=_start_minutes(data[ATTR_START]),
            end_min=_end_minutes(data[ATTR_END]),
            power_w=data[ATTR_POWER],
            soc_target=data[ATTR_SOC_TARGET],
            enabled=data[ATTR_ENABLED],
            replace_overlapping=data[ATTR_REPLACE_OVERLAPPING],
        )
    except DeviceValueNotReported as err:
        raise _not_ready() from err
    except ScheduleWindowOverlap as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="schedule_overlap",
            translation_placeholders={"slots": ", ".join(map(str, err.slots))},
        ) from err
    except ScheduleWriteFailed as err:
        raise _write_failed(err) from err
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="schedule_invalid",
            translation_placeholders={"reason": str(err)},
        ) from err
    return {"updated_slot": slot}


async def _async_remove_tasks(call: ServiceCall) -> ServiceResponse:
    data = call.data
    coordinator = _coordinator(call.hass, data[ATTR_DEVICE_ID])
    start = data.get(ATTR_START)
    end = data.get(ATTR_END)
    try:
        removed = await coordinator.async_remove_stream_ac5000_tasks(
            slot=data.get(ATTR_SLOT),
            kind=data.get(ATTR_KIND),
            start_min=None if start is None else _start_minutes(start),
            end_min=None if end is None else _end_minutes(end),
        )
    except DeviceValueNotReported as err:
        raise _not_ready() from err
    except ScheduleWriteFailed as err:
        raise _write_failed(err) from err
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="schedule_invalid",
            translation_placeholders={"reason": str(err)},
        ) from err
    result: dict[str, Any] = {"removed_slots": removed}
    return result


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the schedule actions once for the integration."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_STREAM_SCHEDULE_TASK,
        _async_set_task,
        schema=SET_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOVE_STREAM_SCHEDULE_TASKS,
        _async_remove_tasks,
        schema=REMOVE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
