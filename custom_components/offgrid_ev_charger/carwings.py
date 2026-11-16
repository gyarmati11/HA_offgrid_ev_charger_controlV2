"""Link to the car (Nissan Leaf / e-NV200 via OpenCARWINGS, or any car device).

The user picks the car *device*. Its entities are classified automatically by
unique ID, name, device class and unit, so it works with the different
OpenCARWINGS integrations (ha_opencarwings, opencarwings, forks) and other cars.
"""
from __future__ import annotations

from datetime import datetime
import logging
import math
import re
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

CAR_PLATFORMS = ("ha_opencarwings", "opencarwings", "nissan_leaf", "leaf", "carwings")
_INVALID = (STATE_UNKNOWN, STATE_UNAVAILABLE, "", "none", "None")
_REMAP_SECONDS = 300

# Exact unique-ID prefixes of czapeczek/ha_opencarwings (checked first)
_UID_PREFIX: dict[str, tuple[str, str]] = {
    "soc": ("sensor", "ha_opencarwings_soc_"),
    "soc_display": ("sensor", "ha_opencarwings_soc_display_"),
    "range_acoff": ("sensor", "ha_opencarwings_range_acoff_"),
    "range_acon": ("sensor", "ha_opencarwings_range_acon_"),
    "plugged_in": ("sensor", "ha_opencarwings_plugged_in_"),
    "charging": ("sensor", "ha_opencarwings_charging_"),
    "quick_charging": ("sensor", "ha_opencarwings_quick_charging_"),
    "charge_finish": ("sensor", "ha_opencarwings_charge_finish_"),
    "soh": ("sensor", "ha_opencarwings_soh_"),
    "cabin_temp": ("sensor", "ha_opencarwings_cabin_temp_"),
    "wh_content": ("sensor", "ha_opencarwings_wh_content_"),
    "last_updated": ("sensor", "ha_opencarwings_last_updated_"),
    "refresh": ("button", "ha_opencarwings_car_refresh_"),
    "ac": ("switch", "ha_opencarwings_ac_"),
}

KEYS = tuple(_UID_PREFIX)


def _norm(*parts: Any) -> str:
    text = " ".join(str(p or "") for p in parts).lower()
    return re.sub(r"[_\-.]+", " ", text)


def _has(text: str, *words: str) -> bool:
    return any(re.search(rf"(^|\W){re.escape(w)}(\W|$)", text) for w in words)


def classify(entities: list[dict[str, Any]]) -> dict[str, str]:
    """Map car entities to roles. Each entity: entity_id, domain, uid, name, device_class, unit.

    Pure function – unit tested.
    """
    found: dict[str, str] = {}

    # 1) exact unique-ID matches (ha_opencarwings)
    for key, (domain, prefix) in _UID_PREFIX.items():
        for e in entities:
            uid = str(e.get("uid") or "")
            if e["domain"] != domain or not uid.startswith(prefix):
                continue
            rest = uid[len(prefix):]
            if key == "soc" and rest.startswith("display_"):
                continue
            found.setdefault(key, e["entity_id"])

    # 2) heuristics on name / unique id / entity id / device class / unit
    def pick(key: str, pred) -> None:
        if key in found:
            return
        for e in entities:
            if e["entity_id"] in found.values():
                continue
            t = _norm(e.get("name"), e.get("uid"), e["entity_id"].split(".", 1)[1])
            if pred(e, t):
                found[key] = e["entity_id"]
                return

    dc = lambda e: str(e.get("device_class") or "").lower()  # noqa: E731
    unit = lambda e: str(e.get("unit") or "")  # noqa: E731
    bad_soc = ("health", "soh", "display", "12v", "bars", "gids", "time", "capacity")

    pick("soh", lambda e, t: e["domain"] == "sensor" and unit(e) == "%" and (
        _has(t, "soh", "health", "state of health", "akku állapot")))
    pick("soc", lambda e, t: e["domain"] == "sensor" and unit(e) == "%" and not any(w in t for w in bad_soc) and (
        _has(t, "soc", "state of charge", "battery level", "charge level", "töltöttség", "battery")
        or dc(e) == "battery"))
    pick("soc_display", lambda e, t: e["domain"] == "sensor" and unit(e) == "%" and "display" in t and _has(t, "soc", "charge"))
    pick("range_acon", lambda e, t: e["domain"] == "sensor" and unit(e) in ("km", "mi") and "range" in t and (
        "acon" in t.replace(" ", "") or _has(t, "a/c on", "ac on", "with a/c", "climate", "klímával") or "a c on" in t))
    pick("range_acoff", lambda e, t: e["domain"] == "sensor" and unit(e) in ("km", "mi") and "range" in t
         and not _has(t, "odometer", "mileage"))
    pick("plugged_in", lambda e, t: e["domain"] in ("sensor", "binary_sensor") and (
        _has(t, "plug", "plugged", "plugged in", "cable", "charge cable", "connected", "kábel")))
    pick("quick_charging", lambda e, t: e["domain"] in ("sensor", "binary_sensor") and "quick" in t and "charg" in t
         and "time" not in t)
    pick("charge_finish", lambda e, t: e["domain"] in ("sensor", "binary_sensor") and "finish" in t)
    pick("charging", lambda e, t: e["domain"] in ("sensor", "binary_sensor") and (
        dc(e) == "battery_charging" or (_has(t, "charging", "charge status", "töltés") and not any(
            w in t for w in ("time", "bars", "quick", "finish", "limit", "%", "80")))))
    pick("cabin_temp", lambda e, t: e["domain"] == "sensor" and (dc(e) == "temperature" or "cabin" in t))
    pick("wh_content", lambda e, t: e["domain"] == "sensor" and ("wh content" in t or unit(e) == "Wh"))
    pick("last_updated", lambda e, t: e["domain"] == "sensor" and (
        "last updated" in t or "last update" in t or (dc(e) == "timestamp" and "updat" in t)))
    pick("refresh", lambda e, t: e["domain"] == "button" and ("refresh" in t or "frissít" in t or "update" in t))
    pick("ac", lambda e, t: e["domain"] in ("switch", "climate") and (
        _has(t, "a/c", "ac", "hvac", "climate", "klíma") or "a c" in t))
    return found


def _registry_entities(hass: HomeAssistant, device_id: str) -> list[dict[str, Any]]:
    reg = er.async_get(hass)
    out = []
    for ent in er.async_entries_for_device(reg, device_id, include_disabled_entities=False):
        st = hass.states.get(ent.entity_id)
        attrs = st.attributes if st else {}
        out.append(
            {
                "entity_id": ent.entity_id,
                "domain": ent.entity_id.split(".", 1)[0],
                "uid": ent.unique_id,
                "name": ent.name or ent.original_name or attrs.get("friendly_name"),
                "device_class": ent.device_class or ent.original_device_class or attrs.get("device_class"),
                "unit": ent.unit_of_measurement or attrs.get("unit_of_measurement"),
                "platform": ent.platform,
            }
        )
    return out


def find_car_devices(hass: HomeAssistant) -> dict[str, str]:
    """Return {device_id: name} for devices of known car integrations."""
    reg = er.async_get(hass)
    dreg = dr.async_get(hass)
    cars: dict[str, str] = {}
    for ent in reg.entities.values():
        if ent.platform not in CAR_PLATFORMS or not ent.device_id or ent.device_id in cars:
            continue
        dev = dreg.async_get(ent.device_id)
        if dev is None:
            continue
        cars[ent.device_id] = dev.name_by_user or dev.name or ent.device_id
    # prefer real car devices (battery / range / refresh); drop account-level devices
    scored = {d: classify(_registry_entities(hass, d)) for d in cars}
    with_soc = {d: cars[d] for d, m in scored.items() if "soc" in m or "soc_display" in m}
    if with_soc:
        return with_soc
    car_like = {d: cars[d] for d, m in scored.items() if {"range_acoff", "refresh", "plugged_in"} & set(m)}
    return car_like or cars


def device_for_vin(hass: HomeAssistant, vin: str) -> str | None:
    """Backwards compatibility (≤1.3): VIN → device id."""
    reg = er.async_get(hass)
    for ent in reg.entities.values():
        if ent.platform in CAR_PLATFORMS and ent.device_id and str(ent.unique_id).endswith(vin):
            return ent.device_id
    return None


def _bool(state: str | None) -> bool | None:
    if state is None:
        return None
    s = state.strip().lower()
    if s in ("true", "on", "plugged", "plugged_in", "connected", "charging", "1", "yes"):
        return True
    if s in ("false", "off", "unplugged", "disconnected", "not_charging", "idle", "0", "no"):
        return False
    return None


class CarLink:
    """Reads the car state and sends commands."""

    def __init__(self, hass: HomeAssistant, device_id: str) -> None:
        self.hass = hass
        self.device_id = device_id
        self.map: dict[str, str] = {}
        self._mapped_at: datetime | None = None

    def _remap(self) -> None:
        now = dt_util.utcnow()
        if self.map and self._mapped_at and (now - self._mapped_at).total_seconds() < _REMAP_SECONDS:
            return
        self.map = classify(_registry_entities(self.hass, self.device_id))
        self._mapped_at = now

    def entity_id(self, key: str) -> str | None:
        self._remap()
        return self.map.get(key)

    def _state(self, key: str):
        eid = self.entity_id(key)
        st = self.hass.states.get(eid) if eid else None
        if st is None or st.state in _INVALID:
            return None
        return st

    def _num(self, key: str) -> float | None:
        st = self._state(key)
        if st is None:
            return None
        try:
            val = float(st.state)
        except (TypeError, ValueError):
            return None
        return val if math.isfinite(val) else None

    def read(self) -> dict[str, Any]:
        self._remap()
        soc = self._num("soc")
        soc_key = "soc"
        if soc is None:
            soc = self._num("soc_display")
            soc_key = "soc_display"
        soc_state = self._state(soc_key)
        ts: datetime | None = None
        lu = self._state("last_updated")
        if lu is not None:
            try:
                ts = dt_util.parse_datetime(lu.state)
            except (TypeError, ValueError):
                ts = None
        if ts is None and soc_state is not None:
            ts = soc_state.last_updated
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt_util.UTC)
        ac = self._state("ac")
        plugged = self._state("plugged_in")
        charging = self._state("charging")
        quick = self._state("quick_charging")
        finish = self._state("charge_finish")
        rng_off = self._num("range_acoff")
        rng_on = self._num("range_acon")
        if rng_off is not None and rng_on is not None and rng_on > rng_off:
            rng_off, rng_on = rng_on, rng_off  # heuristics swapped them
        return {
            "found": soc is not None or bool(self.map),
            "device_id": self.device_id,
            "soc": soc,
            "range_acoff": rng_off,
            "range_acon": rng_on,
            "soh": self._num("soh"),
            "cabin_temp": self._num("cabin_temp"),
            "wh_content": self._num("wh_content"),
            "plugged": _bool(plugged.state) if plugged else None,
            "charging": (
                bool(_bool(charging.state) or (_bool(quick.state) if quick else False))
                if charging
                else None
            ),
            "charge_finish": _bool(finish.state) if finish else None,
            "ac_on": (ac.state in ("on", "heat", "cool", "heat_cool", "auto")) if ac else None,
            "updated": ts,
            "refresh_entity": self.map.get("refresh"),
            "ac_entity": self.map.get("ac"),
            "entities": dict(self.map),
        }

    async def async_refresh(self) -> bool:
        eid = self.entity_id("refresh")
        if not eid:
            return False
        try:
            await self.hass.services.async_call(
                "button", "press", {"entity_id": eid}, blocking=False
            )
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Car data refresh failed: %s", err)
            return False
