"""STREAM AC 5000 family: the device settings controls.

X-Boost, UPS, Feed-in Control, Light Brightness and AC Port Standby Time are
not rebuilt from a recorded write. What can be pinned without hardware is
pinned here: each frame decodes to exactly the expected config command, on the
envelope the recorded writes use, and each setting reads back from the
captures on file with values from the option lists.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ecoflow_energy.const import (
    STREAMAC5000_AC_STANDBY_VALUES,
    STREAMAC5000_LIGHT_BRIGHTNESS_VALUES,
)
from ecoflow_energy.ecoflow.parsers.stream_ac5000_proto import (
    parse_stream_ac5000_message,
)
from ecoflow_energy.ecoflow.proto.decoder import decode_header_message
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)
from ecoflow_energy.ecoflow.stream_ac5000_commands import (
    AC_STANDBY_MINUTES,
    LIGHT_BRIGHTNESS_LEVELS,
    build_ac_standby_payload,
    build_backup_socket_payload,
    build_feed_in_payload,
    build_light_brightness_payload,
    build_ups_payload,
    build_xboost_payload,
)

FIXTURES = Path(__file__).parent / "fixtures" / "stream_ac5000"
SN = "ES21ZE1B2J5P0137"


def _pdata(frame: bytes) -> bytes:
    headers, _ = decode_header_message(frame)
    assert len(headers) == 1
    header = headers[0]
    assert (header["cmd_func"], header["cmd_id"]) == (254, 38)
    return bytes.fromhex(header["pdata"])


def _state(name: str) -> dict:
    frames = json.loads((FIXTURES / name).read_text(encoding="utf-8"))["frames"]
    state: dict = {}
    for frame in frames:
        if "hex" not in frame:
            continue
        parsed = parse_stream_ac5000_message(bytes.fromhex(frame["hex"]))
        if parsed:
            state.update(parsed)
    return state


def _cmd(field: int, inner: bytes) -> bytes:
    """The config command: field 1 names the field written, then the field."""
    return encode_field_varint(1, field) + encode_field_bytes(field, inner)


class TestPayloads:
    @pytest.mark.parametrize("enabled", [True, False])
    def test_xboost(self, enabled: bool) -> None:
        assert _pdata(build_xboost_payload(enabled, SN, seq=1)) == _cmd(
            23, encode_field_varint(5, int(enabled))
        )

    @pytest.mark.parametrize("enabled", [True, False])
    def test_ups(self, enabled: bool) -> None:
        assert _pdata(build_ups_payload(enabled, SN, seq=1)) == _cmd(
            23, encode_field_varint(6, int(enabled))
        )

    def test_feed_in_is_written_as_a_limit(self) -> None:
        """Allowing feed-in clears the limit flag; disallowing sets it."""
        assert _pdata(build_feed_in_payload(True, SN, seq=1)) == _cmd(
            10, encode_field_varint(3, 0)
        )
        assert _pdata(build_feed_in_payload(False, SN, seq=1)) == _cmd(
            10, encode_field_varint(3, 1)
        )

    @pytest.mark.parametrize("level", sorted(LIGHT_BRIGHTNESS_LEVELS))
    def test_light_brightness(self, level: int) -> None:
        assert _pdata(build_light_brightness_payload(level, SN, seq=1)) == _cmd(
            5, encode_field_varint(1, level)
        )

    @pytest.mark.parametrize("level", [3, 5, 8, 100])
    def test_light_brightness_refuses_a_level_the_app_does_not_offer(
        self, level: int
    ) -> None:
        with pytest.raises(ValueError):
            build_light_brightness_payload(level, SN)

    @pytest.mark.parametrize("minutes", AC_STANDBY_MINUTES)
    def test_ac_standby_is_sent_in_milliseconds(self, minutes: int) -> None:
        assert _pdata(build_ac_standby_payload(minutes, SN, seq=1)) == _cmd(
            31, encode_field_varint(1, minutes * 60_000)
        )

    def test_ac_standby_refuses_an_unoffered_time(self) -> None:
        with pytest.raises(ValueError):
            build_ac_standby_payload(45, SN)

    def test_same_envelope_as_a_recorded_write(self) -> None:
        """Only the payload differs from the recorded backup socket frame."""
        ours = decode_header_message(build_xboost_payload(True, SN, seq=7))[0][0]
        recorded = decode_header_message(build_backup_socket_payload(True, SN, seq=7))[
            0
        ][0]
        for key in ("pdata", "data_len"):
            ours.pop(key, None)
            recorded.pop(key, None)
        assert ours == recorded


class TestSelectMapsMatchTheBuilders:
    def test_brightness(self) -> None:
        assert set(STREAMAC5000_LIGHT_BRIGHTNESS_VALUES) == set(LIGHT_BRIGHTNESS_LEVELS)

    def test_standby(self) -> None:
        assert set(STREAMAC5000_AC_STANDBY_VALUES) == set(AC_STANDBY_MINUTES)


class TestReadbacks:
    """Every setting reads back from the captures, within the option lists."""

    @pytest.mark.parametrize(
        ("fixture", "expected"),
        [
            (
                "es22_get_reply_masked.json",
                {
                    "feed_in_control_enabled": False,
                    "light_brightness_level": 7,
                    "ac_standby_time_min": 30,
                    "xboost_enabled": False,
                    "ups_enabled": False,
                },
            ),
            (
                "es21_two_pack_751.json",
                {
                    "feed_in_control_enabled": True,
                    "light_brightness_level": 1,
                    "ac_standby_time_min": 0,
                    "xboost_enabled": False,
                    "ups_enabled": True,
                },
            ),
            (
                "es22_dual_ct_solar_596_masked.json",
                {"light_brightness_level": 2},
            ),
        ],
    )
    def test_capture(self, fixture: str, expected: dict) -> None:
        state = _state(fixture)
        for key, value in expected.items():
            assert state[key] == value, key

    def test_every_reported_value_is_an_app_option(self) -> None:
        for path in sorted(FIXTURES.glob("*.json")):
            if "frames" not in json.loads(path.read_text(encoding="utf-8")):
                continue
            state = _state(path.name)
            if "light_brightness_level" in state:
                assert state["light_brightness_level"] in LIGHT_BRIGHTNESS_LEVELS
            if "ac_standby_time_min" in state:
                assert state["ac_standby_time_min"] in AC_STANDBY_MINUTES
