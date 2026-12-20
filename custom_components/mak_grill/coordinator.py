from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

from .const import (
    GRILL_TIMEOUT_SECONDS,
    FLAMEOUT_THRESHOLD_F,
    FLAMEOUT_DURATION_SECONDS,
    FLAMEOUT_MAX_HOLD_F,
    FLAMEOUT_WARMUP_GRACE_SECONDS,
)

_LOGGER = logging.getLogger(__name__)


class GrillCoordinator:
    """Holds grill state (push-updated) and outbound commands."""

    def __init__(self, hass: HomeAssistant, name: str) -> None:
        self.hass = hass
        self.name = name

        self.grill_state: dict[str, Any] = {
            "grill_id": "Unknown",
            "temp": None,
            "power": "OFF",
            "probe1": None,
            "probe2": None,
            "probe3": None,
            "flags": "",
        }

        self.grill_command: dict[str, Any] = {
            "setPoint": 225,
            "potStatus": "",
            "cookMode": 1,
            "zoneProbe": 1,
            "power": 1,
        }

        self._user_set_commands: set[str] = set()
        self._setpoint_synced: bool = False

        self.last_seen: float = 0.0
        self.last_seen_utc: datetime | None = None
        self.post_count: int = 0
        self._prev_flags: str | None = None
        self._flameout_start: float | None = None
        self.flameout_triggered: bool = False
        # Warm-up grace: flameout is only judged once the pit has reached the target band
        self._flameout_armed: bool = False
        self._flameout_target: int | None = None
        self._warmup_start: float | None = None
        self._listeners: list = []
        self._timeout_unsub: callable | None = None

    def mark_user_set(self, key: str) -> None:
        """Mark a command parameter as explicitly set by the user via HA."""
        self._user_set_commands.add(key)

    @property
    def connected(self) -> bool:
        if self.last_seen == 0.0:
            return False
        return (time.monotonic() - self.last_seen) < GRILL_TIMEOUT_SECONDS

    @property
    def at_setpoint(self) -> bool:
        return "ATSET" in (self.grill_state.get("flags") or "").upper()

    def register_listener(self, listener) -> None:
        self._listeners.append(listener)

    def remove_listener(self, listener) -> None:
        self._listeners.remove(listener)

    @callback
    def _notify_listeners(self) -> None:
        for listener in self._listeners:
            listener()

    @callback
    def schedule_timeout_check(self) -> None:
        """After each POST, schedule a callback to re-notify when the grill goes silent."""
        if self._timeout_unsub is not None:
            self._timeout_unsub()
        self._timeout_unsub = async_call_later(
            self.hass, GRILL_TIMEOUT_SECONDS + 1, self._timeout_expired
        )

    @callback
    def cancel_timeout_check(self) -> None:
        """Cancel any pending silence-timeout callback (e.g. on entry unload)."""
        if self._timeout_unsub is not None:
            self._timeout_unsub()
            self._timeout_unsub = None

    @callback
    def _timeout_expired(self, _now) -> None:
        self._timeout_unsub = None
        self._notify_listeners()

    def process_post(self, form_data: dict[str, str]) -> str:
        """Handle an inbound POST from the Pellet Boss. Returns command payload."""
        _LOGGER.debug("Grill POST raw fields: %s", dict(form_data))

        now = time.monotonic()
        self.last_seen = now
        self.last_seen_utc = datetime.now(timezone.utc)
        self.post_count += 1

        self.grill_state["grill_id"] = form_data.get("GrillId", "Unknown")
        self.grill_state["temp"] = self._parse_val(form_data.get("Temp"))
        self.grill_state["power"] = form_data.get("Power", "OFF")
        self.grill_state["probe1"] = self._parse_val(form_data.get("Probe1"))
        self.grill_state["probe2"] = self._parse_val(form_data.get("Probe2"))
        self.grill_state["probe3"] = self._parse_val(form_data.get("Probe3"))
        self.grill_state["flags"] = form_data.get("GrillFlags", "")

        if not self._setpoint_synced and "setPoint" not in self._user_set_commands:
            pit = self.grill_state.get("temp")
            reported_pwr = (self.grill_state.get("power") or "OFF").upper()
            if pit is not None and pit > 100 and reported_pwr == "ON":
                self.grill_command["setPoint"] = int(pit)
                self._setpoint_synced = True
                _LOGGER.info(
                    "Auto-synced setpoint to pit temp %s°F (user has not set it)",
                    int(pit),
                )

        new_flags = self.grill_state["flags"]
        if self._prev_flags is not None and new_flags != self._prev_flags:
            _LOGGER.debug(
                "GrillFlags changed: '%s' -> '%s'", self._prev_flags, new_flags
            )
        self._prev_flags = new_flags

        self._evaluate_flameout(now)
        self._evaluate_cooldown()

        self.hass.loop.call_soon_threadsafe(self._notify_listeners)

        return self._build_response()

    def _evaluate_flameout(self, now: float) -> None:
        reported_pwr = (self.grill_state.get("power") or "OFF").upper()
        pit_temp = self.grill_state.get("temp")
        setpoint = self.grill_command.get("setPoint")

        if reported_pwr != "ON" or pit_temp is None or setpoint is None:
            # Not cooking: the next cook starts with a fresh warm-up grace
            self._flameout_start = None
            self.flameout_triggered = False
            self._flameout_armed = False
            self._flameout_target = None
            self._warmup_start = None
            return

        target = min(int(setpoint), FLAMEOUT_MAX_HOLD_F)
        if target != self._flameout_target:
            # New cook or new setpoint: wait for the pit to come up to it again
            self._flameout_target = target
            self._flameout_armed = False
            self._flameout_start = None
            self.flameout_triggered = False
            self._warmup_start = now

        low = target - FLAMEOUT_THRESHOLD_F

        if not self._flameout_armed:
            if pit_temp >= low:
                self._flameout_armed = True
                self.flameout_triggered = False
            elif (now - self._warmup_start) >= FLAMEOUT_WARMUP_GRACE_SECONDS:
                if not self.flameout_triggered:
                    self.flameout_triggered = True
                    _LOGGER.warning(
                        "Flameout detected: pit %s°F never reached %s°F within %d min",
                        pit_temp, target, FLAMEOUT_WARMUP_GRACE_SECONDS // 60,
                    )
            return

        if pit_temp < low:
            if self._flameout_start is None:
                self._flameout_start = now
            elif (now - self._flameout_start) >= FLAMEOUT_DURATION_SECONDS:
                if not self.flameout_triggered:
                    self.flameout_triggered = True
                    _LOGGER.warning(
                        "Flameout detected: pit %s°F, setpoint %s°F (judged against %s°F)",
                        pit_temp, setpoint, target,
                    )
        else:
            self._flameout_start = None
            self.flameout_triggered = False

    def _evaluate_cooldown(self) -> None:
        reported_pwr = (self.grill_state.get("power") or "OFF").upper()
        if self.grill_command["power"] == 0 and (
            "COOL" in reported_pwr or "CD" in reported_pwr or reported_pwr == "OFF"
        ):
            _LOGGER.info(
                "Cooldown acknowledged by grill (%s), resetting power command to 1",
                reported_pwr,
            )
            self.grill_command["power"] = 1

    def _build_response(self) -> str:
        cmd = self.grill_command
        resp = (
            f'"setPoint={cmd["setPoint"]}'
            f'&potStatus={cmd["potStatus"]}'
            f'&cookMode={cmd["cookMode"]}'
            f'&zoneProbe={cmd["zoneProbe"]}'
            f'&power={cmd["power"]}"'
        )
        _LOGGER.debug("Grill response: %s (user-set: %s)", resp, self._user_set_commands)
        return resp

    @staticmethod
    def _parse_val(raw) -> float | None:
        if raw is None:
            return None
        raw_str = str(raw).strip()
        if raw_str == "":
            return None
        try:
            return float(raw_str)
        except (ValueError, TypeError):
            return None
