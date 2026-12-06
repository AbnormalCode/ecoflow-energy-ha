"""STREAM AC 5000 family: run state, battery heating and the battery times.

`254/39 f43` and `f44` were not read off a recording of a known change, so
these tests pin them to the captures already in the fixtures:
every get-all from both models carries them, and the decoded values have to
agree with readings this parser already trusts.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ecoflow_energy.ecoflow.parsers.stream_ac5000_proto import (
    parse_stream_ac5000_message,
)
from ecoflow_energy.ecoflow.proto_encoding import (
    encode_field_bytes,
    encode_field_varint,
)

FIXTURES = Path(__file__).parent / "fixtures" / "stream_ac5000"

RUN_STATE_OPTIONS = (
    "self_powered",
    "intelligent_plus",
    "custom",
    "price_based",
    "backup_charging",
    "phase_detection",
    "controlled",
    "third_party_controlled",
)


def _state(name: str) -> dict:
    """Replay every frame of one capture the way the coordinator merges them."""
    frames = json.loads((FIXTURES / name).read_text(encoding="utf-8"))["frames"]
    state: dict = {}
    for frame in frames:
        parsed = parse_stream_ac5000_message(bytes.fromhex(frame["hex"]))
        if parsed:
            state.update(parsed)
    return state


def _telemetry(inner: bytes) -> bytes:
    header = (
        encode_field_bytes(1, inner)
        + encode_field_varint(8, 254)
        + encode_field_varint(9, 39)
    )
    return encode_field_bytes(1, header)


class TestRunStateFromCaptures:
    """The run state follows the set mode in every capture, on both models."""

    @pytest.mark.parametrize(
        ("fixture", "expected"),
        [
            ("es22_get_reply_masked.json", "self_powered"),
            ("es22_dual_ct_solar_596_masked.json", "self_powered"),
            ("es21_pair_pv_masked.json", "intelligent_plus"),
            ("es21_pv_masked.json", "custom"),
            ("es22_653_task_list_masked.json", "custom"),
        ],
    )
    def test_matches_work_mode(self, fixture: str, expected: str) -> None:
        state = _state(fixture)
        assert state["system_run_state"] == expected
        assert state["work_mode"] == expected


class TestRunStateDecoding:
    @pytest.mark.parametrize(("raw", "expected"), enumerate(RUN_STATE_OPTIONS))
    def test_every_app_value(self, raw: int, expected: str) -> None:
        parsed = parse_stream_ac5000_message(_telemetry(encode_field_varint(43, raw)))
        assert parsed is not None
        assert parsed["system_run_state"] == expected

    def test_unknown_value_is_none_not_an_int(self) -> None:
        parsed = parse_stream_ac5000_message(_telemetry(encode_field_varint(43, 99)))
        assert parsed is not None
        assert parsed["system_run_state"] is None


class TestBatteryCard:
    def test_time_to_full_matches_charge_power(self) -> None:
        """767 min on `.7` while the unit charges, as its own figures predict.

        The same `f44` block says 218 W into the pack (zigzag 436 on `.2`),
        5008 Wh full and 2195 Wh remaining: 2813 Wh at 218 W is 774 min.
        """
        state = _state("es21_once_task_masked.json")
        assert state["chg_remain_time_min"] == 767
        assert state["batt_heating"] is False

    def test_time_to_empty_matches_discharge_power(self) -> None:
        """A unit discharging reports a short time to empty on `.6`."""
        state = _state("es22_get_reply_masked.json")
        assert state["dsg_remain_time_min"] == 145
        assert state["batt_w"] < 0

    def test_heating_flag(self) -> None:
        inner = encode_field_bytes(44, encode_field_varint(3, 1))
        parsed = parse_stream_ac5000_message(_telemetry(inner))
        assert parsed is not None
        assert parsed["batt_heating"] is True

    def test_partial_report_leaves_other_keys_alone(self) -> None:
        """A delta carrying only `.7` must not clear `.6` or the heating flag."""
        inner = encode_field_bytes(44, encode_field_varint(7, 120))
        parsed = parse_stream_ac5000_message(_telemetry(inner))
        assert parsed is not None
        assert parsed["chg_remain_time_min"] == 120
        assert "dsg_remain_time_min" not in parsed
        assert "batt_heating" not in parsed


class TestBatteryLimits:
    """`f33.1` to `f33.4`, the battery figures the device plans with."""

    def test_single_unit(self) -> None:
        state = _state("es22_get_reply_masked.json")
        assert state["batt_max_charge_power_w"] == 2550.0
        assert state["batt_max_discharge_power_w"] == 2700.0
        assert state["batt_charge_efficiency_pct"] == pytest.approx(99.99, abs=0.01)
        assert state["batt_discharge_efficiency_pct"] == pytest.approx(99.0)

    def test_expansion_battery_raises_both_limits(self) -> None:
        state = _state("es21_two_pack_751.json")
        assert state["batt_max_charge_power_w"] == 4000.0
        assert state["batt_max_discharge_power_w"] == 4500.0

    def test_discharge_limit_is_zero_at_the_discharge_floor(self) -> None:
        """The unit at 5% SoC, its discharge limit, can give nothing."""
        state = _state("es22_653_task_list_masked.json")
        assert state["soc_pct"] == 5
        assert state["batt_max_discharge_power_w"] == 0.0
