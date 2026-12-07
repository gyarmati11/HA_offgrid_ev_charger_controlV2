"""Charging controller – the brain of the Off-Grid EV Charger integration."""
from __future__ import annotations

import asyncio
from datetime import datetime, time as dtime, timedelta
import logging
import math
import traceback
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_PREFIX,
    CARWINGS_FIRST_REFRESH,
    CARWINGS_MIN_REFRESH,
    CARWINGS_NEAR_INTERVAL,
    CARWINGS_NEAR_TARGET,
    CARWINGS_NONE,
    CAR_FULL_DELAY,
    CHARGER_OFFLINE_NOTIFY_MIN,
    CHARGING_THRESHOLD_W,
    CONF_BATTERY_POWER,
    CONF_BATTERY_SOC,
    CONF_CAR_DEVICE,
    CONF_CARWINGS_VIN,
    CONF_CHARGER_POWER,
    CONF_CHARGER_POWER_UNIT,
    CONF_CONTROL,
    CONF_CURRENT,
    CONF_EV_SOC,
    CONF_GRID_POWER,
    CONF_GRID_STATES,
    CONF_INVERTER_MODE,
    CONF_NOTIFY,
    CONF_PLUG,
    CONF_PLUG_STATES,
    CONF_POWER_SIGN,
    CONF_START_OPTION,
    CONF_STOP_OPTION,
    DATA_ERROR_DELAY,
    DEFAULT_DEPARTURE,
    DEFAULT_GRID_STATES,
    DEPARTURE_MARGIN_H,
    GRID_MARGIN_W,
    GRID_ON_THRESHOLD_W,
    GRID_RESTART_DELAY,
    GRID_SETTLE_S,
    DEFAULT_PLUG_STATES,
    DEFAULT_START_OPTION,
    DEFAULT_STOP_OPTION,
    DOMAIN,
    EVENT_NOTIFICATION_ACTION,
    MODE_FAST,
    MODE_MANUAL,
    MODE_OFF,
    MODE_SOLAR,
    MODE_TRICKLE,
    MODES,
    PARAMS,
    QUESTION_MODES,
    SIGN_POS_CHARGE,
    SOC_HYSTERESIS,
    SOLAR_RESTART_DELAY,
    SOLAR_SHORTAGE_DELAY,
    STORAGE_VERSION,
    TICK_SECONDS,
    UNPLUG_DELAY,
)
from homeassistant.helpers import entity_registry as er

from .carwings import CAR_PLATFORMS, CarLink, device_for_vin, find_car_devices

_LOGGER = logging.getLogger(__name__)

def _aware(ts: datetime | None) -> datetime | None:
    """Treat naive timestamps (e.g. from the car API) as UTC."""
    if ts is not None and ts.tzinfo is None:
        return ts.replace(tzinfo=dt_util.UTC)
    return ts


TARGET_HYSTERESIS = 2          # % – restart only below target − this
STALE_SOC_GRACE_MIN = 15       # min – ignore a pre-plug-in SOC reading this long
CURRENT_RETRY_S = 120          # s – resend a current the charger did not take over at most this often
CURRENT_MAX_RETRIES = 3        # resends before we report "the charger ignores the current"
CURRENT_OVER_A = 2.0           # A – measured current this much above the command is suspicious
CURRENT_OVER_S = 120           # s – … for this long before we report it

_INVALID = (STATE_UNKNOWN, STATE_UNAVAILABLE, "", "none", "None")
_CAL_PERIODS = ("day", "week", "month", "year")

MODE_LABELS = {
    MODE_SOLAR: "☀️ Szolár",
    MODE_FAST: "⚡ Gyors",
    MODE_TRICKLE: "💧 Csepp",
    MODE_OFF: "⏸️ Kikapcsolva",
    MODE_MANUAL: "🖐️ Kézi",
}


def format_duration(seconds: float) -> str:
    """Return 'H ó MM p'."""
    minutes = int(round(seconds / 60))
    return f"{minutes // 60} ó {minutes % 60:02d} p"


class EVChargeController:
    """Reads the inverter/charger entities and drives the charger."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.signal = f"{DOMAIN}_{entry.entry_id}_update"
        self._store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")

        # persisted
        self.mode: str = MODE_SOLAR
        self.params: dict[str, float] = {k: float(v[3]) for k, v in PARAMS.items()}
        self.total_kwh = 0.0
        self.periods: dict[str, dict[str, Any]] = {
            p: {"key": None, "kwh": 0.0, "sec": 0.0} for p in _CAL_PERIODS
        }
        self.session: dict[str, Any] = {"kwh": 0.0, "sec": 0.0, "start": None}

        # runtime
        self.status = "⏳ Indulás…"
        self.charger_power = 0.0
        self.power_estimated = True
        self.plugged = False
        self.charging = False
        self.car_full = False
        self.data_error = False
        self.missing: list[str] = []
        self.target_current: int | None = None
        self.current_readback: int | None = None   # what the charger entity reports
        self.measured_current: float | None = None  # from the measured charger power
        self.current_mismatch = False              # charger entity does not follow our command
        self.current_over = False                  # car draws clearly more than commanded
        self._current_retries = 0
        self._over_since: datetime | None = None
        self.question_pending = False
        self.question_deadline: datetime | None = None
        self.readings: dict[str, Any] = {}

        self._unsubs: list[CALLBACK_TYPE] = []
        self._lock = asyncio.Lock()
        self._rerun = False
        self._last_tick: datetime | None = None
        self._missing_since: datetime | None = None
        self._full_since: datetime | None = None
        self._short_since: datetime | None = None
        self._last_stop: datetime | None = None
        self._last_current: int | None = None
        self._sent_current: int | None = None
        self._cmd_enabled = False
        self._want_charge = False
        self._offline_since: datetime | None = None
        self._offline_notified = False
        self.charger_offline = False
        self.charger_missing: list[str] = []
        self.last_error: str | None = None

        # car (OpenCARWINGS) / target / departure
        self.car: CarLink | None = None
        self.car_info: dict[str, Any] = {}
        self.soc_anchor: dict[str, Any] | None = None
        self.departure_time: str = DEFAULT_DEPARTURE
        self.departure_on = False
        self.boost_active = False
        self.ev_soc_est: float | None = None
        self.soc_stale = False
        self.ev_range: float | None = None
        self.range_at_target: float | None = None
        self.energy_to_target: float | None = None
        self.minutes_to_target: float | None = None
        self.finish_at: datetime | None = None
        self.capacity_used: float | None = None
        self._boost_until: datetime | None = None
        self._last_refresh: datetime | None = None
        self._refresh_after_stop = False
        self._plugged_at: datetime | None = None
        self._target_reached = False

        # grid (inverter on utility / bypass)
        self.grid_configured = False
        self.on_grid: bool | None = None
        self.grid_power: float | None = None
        self._grid_updated: datetime | None = None
        self._last_cmd: datetime | None = None
        self._unplug_timer: CALLBACK_TYPE | None = None
        self._question_timer: CALLBACK_TYPE | None = None

    # ------------------------------------------------------------------
    # Setup / teardown
    # ------------------------------------------------------------------
    @property
    def cfg(self) -> dict[str, Any]:
        return {**self.entry.data, **self.entry.options}

    async def async_setup(self) -> None:
        data = await self._store.async_load() or {}
        if data.get("mode") in MODES:
            self.mode = data["mode"]
        for key, val in (data.get("params") or {}).items():
            if key in PARAMS:
                try:
                    self.params[key] = float(val)
                except (TypeError, ValueError):
                    pass
        self.total_kwh = float(data.get("total_kwh", 0.0))
        for period, val in (data.get("periods") or {}).items():
            if period in self.periods and isinstance(val, dict):
                self.periods[period].update(val)
        if isinstance(data.get("session"), dict):
            self.session.update(data["session"])
        if isinstance(data.get("soc_anchor"), dict):
            self.soc_anchor = data["soc_anchor"]
        if isinstance(data.get("departure_time"), str):
            self.departure_time = data["departure_time"]
        self.departure_on = bool(data.get("departure_on", False))
        device_id = self.resolve_car_device()
        if device_id:
            self.car = CarLink(self.hass, device_id)
        self._rollover()

        self.plugged = bool(self._raw_plugged())

        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._async_tick, timedelta(seconds=TICK_SECONDS)
            )
        )
        self._unsubs.append(
            async_track_state_change_event(
                self.hass, [self.cfg[CONF_PLUG]], self._plug_changed
            )
        )
        self._unsubs.append(
            self.hass.bus.async_listen(EVENT_NOTIFICATION_ACTION, self._on_action)
        )
        grid_ids = [e for e in (self.cfg.get(CONF_GRID_POWER), self.cfg.get(CONF_INVERTER_MODE)) if e]
        if grid_ids:
            self._unsubs.append(
                async_track_state_change_event(self.hass, grid_ids, self._grid_changed)
            )
        self._unsubs.append(async_call_later(self.hass, 5, self._async_tick))

    async def async_shutdown(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._cancel_timers()
        await self._store.async_save(self._data())

    def _cancel_timers(self) -> None:
        if self._unplug_timer:
            self._unplug_timer()
            self._unplug_timer = None
        if self._question_timer:
            self._question_timer()
            self._question_timer = None

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _data(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "params": self.params,
            "total_kwh": self.total_kwh,
            "periods": self.periods,
            "session": self.session,
            "soc_anchor": self.soc_anchor,
            "departure_time": self.departure_time,
            "departure_on": self.departure_on,
        }

    def _save(self) -> None:
        self._store.async_delay_save(self._data, 60)

    # ------------------------------------------------------------------
    # Public API for entities
    # ------------------------------------------------------------------
    @callback
    def _update(self) -> None:
        async_dispatcher_send(self.hass, self.signal)

    async def async_set_mode(self, mode: str, from_user: bool = True) -> None:
        if mode not in MODES:
            return
        self.mode = mode
        self._save()
        if from_user and self.question_pending:
            await self._close_question()
        self._update()
        self.async_request_tick()

    async def async_set_param(self, key: str, value: float) -> None:
        if key == "target_soc" and float(value) != self.params.get(key):
            self._target_reached = False
            self._boost_until = None
        self.params[key] = float(value)
        self._save()
        self._update()
        self.async_request_tick()

    async def async_set_departure(self, value: dtime) -> None:
        self.departure_time = value.strftime("%H:%M:%S")
        self._boost_until = None
        self._save()
        self._update()
        self.async_request_tick()

    async def async_set_departure_on(self, on: bool) -> None:
        self.departure_on = bool(on)
        self._boost_until = None
        self._save()
        self._update()
        self.async_request_tick()

    async def async_refresh_car(self) -> None:
        if self.car and await self.car.async_refresh():
            self._last_refresh = dt_util.utcnow()

    def _ev_soc_entity(self) -> float | None:
        """Optional manual car SOC entity – only accepted if it is a percentage."""
        eid = self.cfg.get(CONF_EV_SOC)
        st = self._state(eid)
        if st is None:
            return None
        unit = st.attributes.get("unit_of_measurement")
        if st.domain == "sensor" and unit not in ("%", None):
            return None
        if unit is None:
            ent = er.async_get(self.hass).async_get(eid)
            if ent is not None and ent.platform in CAR_PLATFORMS:
                return None  # e.g. "OpenCARWINGS Cars" = number of cars, not a SOC
        val = self._num(eid)
        return val if val is not None and 0 <= val <= 100 else None

    def resolve_car_device(self) -> str | None:
        """Car device from the config; old entries (VIN) and unset ones are auto-linked."""
        cfg = self.cfg
        try:
            if CONF_CAR_DEVICE in cfg:
                return (cfg.get(CONF_CAR_DEVICE) or "").strip() or None
            vin = (cfg.get(CONF_CARWINGS_VIN) or "").strip()
            if vin and vin != CARWINGS_NONE and (dev := device_for_vin(self.hass, vin)):
                return dev
            cars = find_car_devices(self.hass)
            if len(cars) == 1:
                dev = next(iter(cars))
                _LOGGER.info("Car device %s (%s) linked automatically", dev, cars[dev])
                return dev
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Car auto-link failed")
        return None

    def departure_value(self) -> dtime:
        try:
            return dtime.fromisoformat(self.departure_time)
        except ValueError:
            return dtime(7, 0)

    def next_departure(self, now: datetime) -> datetime:
        local = dt_util.as_local(now)
        t = self.departure_value()
        dep = local.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if dep <= local:
            dep += timedelta(days=1)
        return dep

    async def async_reset_statistics(self) -> None:
        self.total_kwh = 0.0
        for period in self.periods.values():
            period["kwh"] = 0.0
            period["sec"] = 0.0
        self.session.update({"kwh": 0.0, "sec": 0.0})
        self.soc_anchor = None
        await self._store.async_save(self._data())
        self._update()

    @callback
    def async_request_tick(self) -> None:
        self.hass.async_create_task(self._async_tick())

    def stats(self, period: str) -> dict[str, float]:
        src = self.session if period == "session" else self.periods[period]
        kwh = float(src.get("kwh", 0.0))
        sec = float(src.get("sec", 0.0))
        cons = self.params["ev_consumption"] or 16.0
        km = kwh / cons * 100
        litres = km * self.params["petrol_consumption"] / 100
        savings = litres * self.params["petrol_price"] - kwh * self.params["electricity_price"]
        return {"kwh": kwh, "sec": sec, "km": km, "savings": savings}

    def period_start(self, period: str) -> datetime | None:
        if period == "session":
            start = self.session.get("start")
            return dt_util.parse_datetime(start) if start else None
        now = dt_util.now()
        day = dt_util.start_of_local_day(now)
        if period == "day":
            return day
        if period == "week":
            return day - timedelta(days=now.weekday())
        if period == "month":
            return day.replace(day=1)
        return day.replace(month=1, day=1)

    # ------------------------------------------------------------------
    # Entity helpers
    # ------------------------------------------------------------------
    def _state(self, entity_id: str | None) -> State | None:
        if not entity_id:
            return None
        st = self.hass.states.get(entity_id)
        if st is None or st.state in _INVALID:
            return None
        return st

    def _num(self, entity_id: str | None) -> float | None:
        st = self._state(entity_id)
        if st is None:
            return None
        try:
            val = float(st.state)
        except (TypeError, ValueError):
            return None
        return val if math.isfinite(val) else None

    def _raw_plugged(self) -> bool | None:
        st = self._state(self.cfg.get(CONF_PLUG))
        if st is None:
            return None
        if st.domain in ("binary_sensor", "switch", "input_boolean"):
            return st.state == STATE_ON
        allowed = [
            s.strip().lower()
            for s in str(self.cfg.get(CONF_PLUG_STATES) or DEFAULT_PLUG_STATES).split(",")
            if s.strip()
        ]
        return st.state.lower() in allowed

    def _charger_enabled(self, st: State | None) -> bool:
        if st is None:
            return False
        if st.domain in ("switch", "input_boolean"):
            return st.state == STATE_ON
        return st.state == (self.cfg.get(CONF_START_OPTION) or DEFAULT_START_OPTION)

    async def _call(self, domain: str, service: str, data: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(10):
                await self.hass.services.async_call(domain, service, data, blocking=True)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("%s.%s failed (%s): %s", domain, service, data, err)

    async def _set_enabled(self, on: bool) -> None:
        eid = self.cfg[CONF_CONTROL]
        domain = eid.split(".")[0]
        if domain in ("switch", "input_boolean"):
            await self._call(domain, "turn_on" if on else "turn_off", {"entity_id": eid})
        else:
            option = (
                self.cfg.get(CONF_START_OPTION) or DEFAULT_START_OPTION
                if on
                else self.cfg.get(CONF_STOP_OPTION) or DEFAULT_STOP_OPTION
            )
            await self._call(domain, "select_option", {"entity_id": eid, "option": option})

    async def _set_current(self, amps: int) -> None:
        eid = self.cfg[CONF_CURRENT]
        st = self.hass.states.get(eid)
        if st is not None:
            lo = st.attributes.get("min")
            hi = st.attributes.get("max")
            if lo is not None:
                amps = max(amps, int(math.ceil(float(lo))))
            if hi is not None:
                amps = min(amps, int(float(hi)))
        await self._call(eid.split(".")[0], "set_value", {"entity_id": eid, "value": amps})
        self._last_cmd = dt_util.utcnow()

    async def _apply_current(self, amps: int, readback: int | None, now: datetime) -> None:
        """Send the current when it changes; resend (with back-off) if the charger did not take it."""
        if amps != self._sent_current:
            await self._set_current(amps)
            self._sent_current = amps
            self._last_current = amps
            self._current_retries = 0
            self.current_mismatch = False
            return
        if readback is None or readback == amps:
            self._current_retries = 0
            self.current_mismatch = False
            return
        # readback differs from what we sent
        since = (now - self._last_cmd).total_seconds() if self._last_cmd else 1e9
        if self._current_retries < CURRENT_MAX_RETRIES:
            if since >= CURRENT_RETRY_S:
                self._current_retries += 1
                await self._set_current(amps)
        else:
            if not self.current_mismatch:
                _LOGGER.warning(
                    "%s reports %s A although %s A was sent %s times – "
                    "the charger seems to ignore it or report a stale value",
                    self.cfg[CONF_CURRENT], readback, amps, CURRENT_MAX_RETRIES + 1,
                )
            self.current_mismatch = True
            if since >= CURRENT_RETRY_S * 5:  # keep trying, but rarely
                await self._set_current(amps)

    # ------------------------------------------------------------------
    # Notifications
    # ------------------------------------------------------------------
    def _nid(self, tag: str) -> str:
        return f"{DOMAIN}_{self.entry.entry_id}_{tag}"

    async def _notify(
        self, title: str, message: str, tag: str, actions: list[dict] | None = None
    ) -> None:
        nid = self._nid(tag)
        persistent_notification.async_create(self.hass, message, title, nid)
        service = (self.cfg.get(CONF_NOTIFY) or "").strip()
        if not service:
            return
        service = service.removeprefix("notify.")
        payload: dict[str, Any] = {"title": title, "message": message, "data": {"tag": nid}}
        if actions:
            payload["data"]["actions"] = actions
        try:
            await self.hass.services.async_call("notify", service, payload, blocking=False)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Notification via notify.%s failed: %s", service, err)

    async def _clear(self, tag: str) -> None:
        nid = self._nid(tag)
        persistent_notification.async_dismiss(self.hass, nid)
        service = (self.cfg.get(CONF_NOTIFY) or "").strip().removeprefix("notify.")
        if service:
            try:
                await self.hass.services.async_call(
                    "notify",
                    service,
                    {"message": "clear_notification", "data": {"tag": nid}},
                    blocking=False,
                )
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # Plug handling and mode question
    # ------------------------------------------------------------------
    @callback
    def _plug_changed(self, event: Event) -> None:
        raw = self._raw_plugged()
        if raw is None:
            return  # unavailable – handled by data error logic
        if raw:
            if self._unplug_timer:
                self._unplug_timer()
                self._unplug_timer = None
            if not self.plugged:
                self.plugged = True
                self.hass.async_create_task(self._on_plugged())
        elif self.plugged and self._unplug_timer is None:
            self._unplug_timer = async_call_later(
                self.hass, UNPLUG_DELAY, self._confirm_unplug
            )

    async def _on_plugged(self) -> None:
        self.session = {"kwh": 0.0, "sec": 0.0, "start": dt_util.utcnow().isoformat()}
        self._plugged_at = dt_util.utcnow()
        self._last_refresh = None
        self._target_reached = False
        self._boost_until = None
        self.mode = MODE_SOLAR
        self._save()
        timeout = int(self.params["question_timeout"])
        soc = self._num(self.cfg[CONF_BATTERY_SOC])
        ev_soc = self.ev_soc_est
        msg = "Milyen módon töltsünk?"
        if soc is not None:
            msg += f" Ház-akku: {round(soc)}%."
        if ev_soc is not None:
            msg += f" Autó: ~{round(ev_soc)}%."
        msg += f" {timeout} perc múlva automatikusan Szolár."
        suffix = f"_{self.entry.entry_id}"
        actions = [
            {"action": f"{ACTION_PREFIX}{m.upper()}{suffix}", "title": MODE_LABELS[m]}
            for m in QUESTION_MODES
        ]
        self.question_pending = True
        self.question_deadline = dt_util.utcnow() + timedelta(minutes=timeout)
        await self._notify("🔌 Autó csatlakoztatva", msg, "question", actions)
        if self._question_timer:
            self._question_timer()
        self._question_timer = async_call_later(
            self.hass, timeout * 60, self._question_timeout
        )
        self._update()
        self.async_request_tick()

    async def _question_timeout(self, _now: datetime) -> None:
        self._question_timer = None
        if not self.question_pending:
            return
        await self._close_question()
        await self.async_set_mode(MODE_SOLAR, from_user=False)

    async def _close_question(self) -> None:
        self.question_pending = False
        self.question_deadline = None
        if self._question_timer:
            self._question_timer()
            self._question_timer = None
        await self._clear("question")
        self._update()

    @callback
    def _on_action(self, event: Event) -> None:
        action = str(event.data.get("action", ""))
        suffix = f"_{self.entry.entry_id}"
        if not (action.startswith(ACTION_PREFIX) and action.endswith(suffix)):
            return
        mode = action[len(ACTION_PREFIX) : -len(suffix)].lower()
        if mode in MODES:
            self.hass.async_create_task(self.async_set_mode(mode, from_user=True))

    async def _confirm_unplug(self, _now: datetime) -> None:
        self._unplug_timer = None
        if self._raw_plugged() is not False:
            return
        self.plugged = False
        if self.question_pending:
            await self._close_question()
        st = self.stats("session")
        if st["kwh"] > 0.05:
            await self._notify(
                "🚗 Töltés vége",
                f"{st['kwh']:.2f} kWh ≈ {st['km']:.0f} km, "
                f"töltési idő: {format_duration(st['sec'])}, "
                f"megtakarítás: {st['savings']:.0f} {self.hass.config.currency}. "
                f"Ma összesen: {self.stats('day')['kwh']:.2f} kWh.",
                "summary",
            )
        await self._clear("full")
        await self._clear("target")
        self._update()
        self.async_request_tick()

    # ------------------------------------------------------------------
    # Grid detection
    # ------------------------------------------------------------------
    def _read_grid(self) -> None:
        cfg = self.cfg
        gp_id = cfg.get(CONF_GRID_POWER)
        mode_id = cfg.get(CONF_INVERTER_MODE)
        self.grid_configured = bool(gp_id or mode_id)
        gp = self._num(gp_id)
        self.grid_power = abs(gp) if gp is not None else None
        gst = self._state(gp_id)
        self._grid_updated = gst.last_updated if gst is not None else None
        on: bool | None = None
        st = self._state(mode_id)
        if st is not None:
            states = [
                x.strip().lower()
                for x in str(cfg.get(CONF_GRID_STATES) or DEFAULT_GRID_STATES).split(",")
                if x.strip()
            ]
            on = st.state.strip().lower() in states
        elif self.grid_power is not None:
            on = self.grid_power > GRID_ON_THRESHOLD_W
        self.on_grid = on

    @callback
    def _grid_changed(self, event: Event) -> None:
        """React at once when the inverter switches to grid or the grid limit is exceeded."""
        if self.mode not in (MODE_FAST, MODE_SOLAR) or not self.plugged:
            return
        before = self.on_grid
        self._read_grid()
        limit = self.params["grid_max_power"] - GRID_MARGIN_W
        if self.on_grid != before or (
            self.on_grid and self.grid_power is not None and self.grid_power > limit
        ):
            self.async_request_tick()

    # ------------------------------------------------------------------
    # Energy accounting
    # ------------------------------------------------------------------
    def _rollover(self) -> None:
        now = dt_util.now()
        iso = now.isocalendar()
        keys = {
            "day": now.date().isoformat(),
            "week": f"{iso[0]}-W{iso[1]:02d}",
            "month": now.strftime("%Y-%m"),
            "year": str(now.year),
        }
        for period, key in keys.items():
            if self.periods[period].get("key") != key:
                self.periods[period] = {"key": key, "kwh": 0.0, "sec": 0.0}

    def _account(self, dt: float) -> None:
        self._rollover()
        if dt <= 0:
            return
        kwh = self.charger_power * dt / 3_600_000
        sec = dt if self.charger_power > CHARGING_THRESHOLD_W else 0.0
        self.total_kwh += kwh
        for period in self.periods.values():
            period["kwh"] += kwh
            period["sec"] += sec
        if self.plugged:
            self.session["kwh"] = float(self.session.get("kwh", 0.0)) + kwh
            self.session["sec"] = float(self.session.get("sec", 0.0)) + sec
        if kwh or sec:
            self._save()

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------
    async def _async_tick(self, _now: datetime | None = None) -> None:
        if self._lock.locked():
            self._rerun = True
            return
        async with self._lock:
            self._rerun = True
            while self._rerun:
                self._rerun = False
                try:
                    async with asyncio.timeout(60):
                        await self._run()
                    self.last_error = None
                except Exception as err:  # noqa: BLE001
                    _LOGGER.exception("EV charge controller tick failed")
                    frame = traceback.extract_tb(err.__traceback__)[-1] if err.__traceback__ else None
                    where = f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno} {frame.name}" if frame else ""
                    self.last_error = f"{type(err).__name__}: {err} @ {where}"[:250]
                    self.status = f"⚠️ Belső hiba: {self.last_error}"[:255]
                    self._update()

    async def _run(self) -> None:
        cfg = self.cfg
        P = self.params
        now = dt_util.utcnow()
        dt = 0.0
        if self._last_tick is not None:
            dt = min(max((now - self._last_tick).total_seconds(), 0.0), 120.0)
        self._last_tick = now
        self._account(dt)

        soc = self._num(cfg[CONF_BATTERY_SOC])
        p_raw = self._num(cfg[CONF_BATTERY_POWER])
        ctrl = self._state(cfg[CONF_CONTROL])
        # "unknown" is NOT offline: many chargers expose a write-only start/stop
        # select or button whose state stays unknown. Only a missing or
        # "unavailable" entity means we cannot reach the charger.
        ctrl_raw = self.hass.states.get(cfg[CONF_CONTROL])
        ctrl_offline = ctrl_raw is None or ctrl_raw.state == STATE_UNAVAILABLE
        cur = self._num(cfg[CONF_CURRENT])
        plug_raw = self._raw_plugged()

        # Critical: only the house battery data. Without it we cannot protect the battery.
        missing = [
            eid
            for eid, ok in (
                (cfg[CONF_BATTERY_SOC], soc is not None),
                (cfg[CONF_BATTERY_POWER], p_raw is not None),
            )
            if not ok
        ]
        # Charger side: many chargers report "unknown" current while stopped or drop
        # off Wi-Fi when idle. That is not dangerous – we simply cannot command them.
        self.charger_missing = [
            eid
            for eid, ok in (
                (cfg[CONF_CONTROL], not ctrl_offline),
                (cfg[CONF_PLUG], plug_raw is not None),
            )
            if not ok
        ]
        self.missing = missing
        if missing:
            self._missing_since = self._missing_since or now
            error = (now - self._missing_since).total_seconds() >= DATA_ERROR_DELAY
        else:
            self._missing_since = None
            error = False
        try:
            self._read_grid()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Grid detection failed")
            self.on_grid = None
        needs_batt = self._needs_battery()
        if error and not self.data_error:
            await self._notify(
                "⚠️ EV töltés – hiányzó ház-akku adat",
                f"Nem elérhető: {', '.join(missing)}. "
                + (
                    "A töltés biztonsági okból leállt, "
                    if needs_batt
                    else "A szolár vezérlés szünetel (Csepp/Gyors mód tovább tölt), "
                )
                + "az adatok visszatérésekor automatikusan folytatódik.",
                "error",
            )
        elif not error and self.data_error:
            await self._clear("error")
        self.data_error = error

        p = None
        if p_raw is not None:
            p = -p_raw if cfg.get(CONF_POWER_SIGN) == SIGN_POS_CHARGE else p_raw

        # Current. The readback of the charger's current entity is often stale (cloud /
        # polled chargers) – while we are driving the charger our own last command is
        # the truth; the readback is only used when we have not commanded anything.
        readback = int(round(cur)) if cur is not None else None
        self.current_readback = readback
        if self._sent_current is not None and self.mode != MODE_MANUAL:
            current = self._sent_current
        elif readback is not None:
            current = readback
            self._last_current = current
        else:
            current = int(self._last_current or P["min_current"])

        # Measured charger power (needed below to guess the on/off state if unknown)
        cp_meas = self._num(cfg.get(CONF_CHARGER_POWER))
        if cp_meas is not None and cfg.get(CONF_CHARGER_POWER_UNIT) == "kW":
            cp_meas *= 1000

        if ctrl is not None:
            enabled = self._charger_enabled(ctrl)
        elif cp_meas is not None and cp_meas > CHARGING_THRESHOLD_W:
            enabled = True
        else:
            enabled = self._cmd_enabled
        ev_soc = self._ev_soc_entity()

        # --- charger power (measured or estimated)
        if cp_meas is not None:
            cp = cp_meas
            self.power_estimated = False
        else:
            self.power_estimated = True
            cp = current * P["voltage"] if (enabled and self.plugged and not ctrl_offline) else 0.0
        self.charger_power = float(max(round(cp), 0))
        self.charging = self.charger_power > CHARGING_THRESHOLD_W
        U = P["voltage"] or 230.0
        self.measured_current = (
            round(self.charger_power / U, 1) if (self.charging and not self.power_estimated) else None
        )
        # Safety check: is the car drawing clearly more than we asked for?
        if (
            self.measured_current is not None
            and self._sent_current is not None
            and self.mode != MODE_MANUAL
            and self.measured_current > self._sent_current + CURRENT_OVER_A
        ):
            self._over_since = self._over_since or now
            over = (now - self._over_since).total_seconds() >= CURRENT_OVER_S
        else:
            self._over_since = None
            over = False
        if over and not self.current_over:
            await self._notify(
                "⚠️ EV töltő – nagyobb áram a beállítottnál",
                f"A töltő {self._sent_current} A-re van állítva, de a mért teljesítmény "
                f"({self.charger_power / 1000:.2f} kW) kb. {self.measured_current:.1f} A-nek felel meg. "
                "Ellenőrizd az áram-entitást az integráció beállításaiban.",
                "over",
            )
        elif not over and self.current_over:
            await self._clear("over")
        self.current_over = over

        try:
            ev_soc = self._update_car(now, ev_soc)
        except Exception:  # noqa: BLE001 – the car link must never stop charging control
            _LOGGER.exception("OpenCARWINGS update failed")
        plan_soc = ev_soc
        if (
            self.soc_stale
            and self._plugged_at is not None
            and (now - self._plugged_at).total_seconds() < STALE_SOC_GRACE_MIN * 60
        ):
            plan_soc = None  # reading is from before plug-in – wait for a fresh one
        self.readings = {
            "battery_soc": soc,
            "battery_power": p,
            "ev_soc": ev_soc,
            # what the card shows: the real (measured) current if we have it,
            # otherwise the commanded one – never a stale readback
            "charge_current": (
                self.measured_current
                if self.measured_current is not None
                else (current if (enabled and self.plugged) else None)
            ),
            "charge_current_measured": self.measured_current is not None,
            "charge_current_set": self._sent_current if self.mode != MODE_MANUAL else readback,
            "charge_current_readback": readback,
            "charge_current_known": cur is not None,
            "current_mismatch": self.current_mismatch,
            "current_over": self.current_over,
            "charger_enabled": enabled,
            "on_grid": self.on_grid,
            "grid_power": self.grid_power,
            "grid_limit": self.params["grid_max_power"] if self.grid_configured else None,
        }

        # --- car full: enabled, plugged, measured power below threshold for 5 min
        if (
            self.plugged
            and enabled
            and not ctrl_offline
            and not self.power_estimated
            and self.charger_power < CHARGING_THRESHOLD_W
        ):
            self._full_since = self._full_since or now
            full = (now - self._full_since).total_seconds() >= CAR_FULL_DELAY
        else:
            self._full_since = None
            full = False
        if full and not self.car_full:
            st = self.stats("session")
            await self._notify(
                "🔋 Az autó feltöltött",
                "Csatlakoztatva van, de nem vesz fel áramot. "
                f"Ez az alkalom: {st['kwh']:.2f} kWh (~{st['km']:.0f} km), "
                f"{format_duration(st['sec'])}, megtakarítás: "
                f"{st['savings']:.0f} {self.hass.config.currency}.",
                "full",
            )
        self.car_full = full

        if missing and not error and needs_batt:
            self.status = f"⏳ Ház-akku adatra várakozás: {', '.join(missing)}"[:255]
            self._update()
            return

        # --- charger unreachable: nothing to command, wait for it
        if ctrl_offline:
            self._offline_since = self._offline_since or now
            mins = int((now - self._offline_since).total_seconds() // 60)
            self.charger_offline = True
            if (
                self._want_charge
                and self.plugged
                and mins >= CHARGER_OFFLINE_NOTIFY_MIN
                and not self._offline_notified
            ):
                self._offline_notified = True
                await self._notify(
                    "📡 EV töltő nem elérhető",
                    f"A töltő {mins} perce nem érhető el ({cfg[CONF_CONTROL]}), "
                    "pedig töltenie kellene. Visszatéréskor automatikusan folytatódik.",
                    "offline",
                )
            why = f"{cfg[CONF_CONTROL]}: {ctrl_raw.state if ctrl_raw else 'nem létezik'}"
            self.status = (
                f"📡 Töltő nem elérhető ({why})"
                + (f" {mins} perce" if mins else "")
            )[:255]
            self.target_current = None
            self._update()
            return
        if self.charger_offline:
            self.charger_offline = False
            self._offline_since = None
            if self._offline_notified:
                self._offline_notified = False
                await self._clear("offline")
            self._sent_current = None  # charger may have restarted: resend
            self._current_retries = 0

        enable, amps, msg = self._plan(now, error, soc, p, enabled, current, plan_soc, ctrl)
        if enable is not None:
            self._want_charge = enable

        if enable is True:
            if amps is not None:
                await self._apply_current(amps, readback, now)
            if not enabled:
                if amps is not None and self._sent_current is None:
                    # make sure the charger starts with a defined current
                    await self._set_current(amps)
                    self._sent_current = amps
                    self._last_current = amps
                await self._set_enabled(True)
            self._cmd_enabled = True
        elif enable is False:
            if enabled:
                await self._set_enabled(False)
                self._last_stop = now
            # Do NOT touch the current while stopped – several chargers reject it
            # and report "unknown" afterwards. It is set again right before start.
            self._cmd_enabled = False
            self._sent_current = None
            self._current_retries = 0
            self.current_mismatch = False

        self.target_current = amps if enable else None
        # the readings were collected before we commanded the charger – refresh them
        if self.mode != MODE_MANUAL:
            self.readings["charge_current_set"] = self._sent_current
            self.readings["current_mismatch"] = self.current_mismatch
            if self.measured_current is None and self.readings.get("charge_current") is not None:
                self.readings["charge_current"] = self._sent_current or self.readings["charge_current"]
        if enable and self.current_mismatch:
            msg += f" · ⚠️ a töltő {readback} A-t jelez"
        self.status = msg[:255]
        try:
            await self._maybe_refresh(now)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("OpenCARWINGS refresh failed")
        self._update()

    # ------------------------------------------------------------------
    # Car (OpenCARWINGS) – SOC estimate, range, time to target, refresh
    # ------------------------------------------------------------------
    def _update_car(self, now: datetime, ev_soc_entity: float | None) -> float | None:
        P = self.params
        info: dict[str, Any] = self.car.read() if self.car else {}
        csoc = info.get("soc")
        if self.car and csoc is not None:
            ts = info.get("updated")
            ts_iso = ts.isoformat() if ts else None
            a = self.soc_anchor
            if (
                a is None
                or a.get("ts") != ts_iso
                or a.get("soc") != csoc
                or float(a.get("kwh", 0.0)) > self.total_kwh + 1e-9
            ):
                self.soc_anchor = {"soc": csoc, "kwh": self.total_kwh, "ts": ts_iso}
                self._save()

        cap = P["battery_capacity"] or 40.0
        wh = info.get("wh_content")
        if wh and csoc and csoc >= 10:
            auto = wh / 1000 / (csoc / 100)
            if 10 <= auto <= 120:
                cap = auto
        elif info.get("soh") and 50 <= info["soh"] <= 100:
            # no energy-content sensor: scale the nominal capacity by the battery health
            cap = cap * info["soh"] / 100
        self.capacity_used = round(cap, 1)
        eff = (P["charge_efficiency"] or 88.0) / 100

        est: float | None = None
        stale = False
        if self.car and self.soc_anchor:
            a = self.soc_anchor
            est = float(a["soc"]) + (self.total_kwh - float(a["kwh"])) * eff / cap * 100
            est = max(0.0, min(100.0, est))
            ts = _aware(dt_util.parse_datetime(a["ts"])) if a.get("ts") else None
            stale = bool(self._plugged_at and ts and ts < self._plugged_at)
        elif ev_soc_entity is not None:
            est = ev_soc_entity
        self.ev_soc_est = round(est, 1) if est is not None else None
        self.soc_stale = stale

        target = P["target_soc"]
        if info.get("range_acoff") and csoc:
            km_per_pct = info["range_acoff"] / csoc
        else:
            km_per_pct = cap / (P["ev_consumption"] or 16.0)
        if est is None:
            self.ev_range = None
        elif info.get("range_acoff") and csoc:
            # anchor on the car's own range figure so the card and the car agree
            self.ev_range = round(info["range_acoff"] + (est - csoc) * km_per_pct)
        else:
            self.ev_range = round(est * km_per_pct)
        self.range_at_target = round(target * km_per_pct)
        if est is not None:
            self.energy_to_target = round(max(0.0, (target - est) / 100 * cap / eff), 2)
        else:
            self.energy_to_target = None
        if self.energy_to_target and self.charger_power > CHARGING_THRESHOLD_W:
            self.minutes_to_target = round(self.energy_to_target / (self.charger_power / 1000) * 60)
            self.finish_at = now + timedelta(minutes=self.minutes_to_target)
        else:
            self.minutes_to_target = None
            self.finish_at = None

        upd = info.get("updated")
        self.car_info = {
            **{k: v for k, v in info.items() if k != "updated"},
            "updated": upd.isoformat() if upd else None,
            "configured": self.car is not None,
        }
        return self.ev_soc_est

    async def _maybe_refresh(self, now: datetime) -> None:
        if not self.car or not self.plugged or not self.car_info.get("refresh_entity"):
            return
        interval = self.params["carwings_refresh"]
        if interval <= 0:
            return
        last = self._last_refresh
        if last is None:
            since_plug = (
                (now - self._plugged_at).total_seconds() / 60 if self._plugged_at else 1e9
            )
            due = since_plug >= CARWINGS_FIRST_REFRESH
        else:
            mins = (now - last).total_seconds() / 60
            if mins < CARWINGS_MIN_REFRESH:
                return
            due = False
            if self._refresh_after_stop:
                due = True
            elif self.charging or self._want_charge:
                iv = interval
                est = self.ev_soc_est
                if est is not None and self.params["target_soc"] - est <= CARWINGS_NEAR_TARGET:
                    iv = min(iv, CARWINGS_NEAR_INTERVAL)
                due = mins >= iv
        if due and await self.car.async_refresh():
            self._last_refresh = now
            self._refresh_after_stop = False

    async def _notify_target(self, ev_soc: float) -> None:
        km = f" (~{self.range_at_target} km)" if self.range_at_target else ""
        st = self.stats("session")
        await self._notify(
            "✅ Az autó elérte a célt",
            f"Töltöttség: ~{round(ev_soc)}%{km}. Ez az alkalom: {st['kwh']:.2f} kWh, "
            f"{format_duration(st['sec'])}.",
            "target",
        )

    def _needs_battery(self) -> bool:
        """Does the current mode depend on the house battery data?"""
        if self.mode == MODE_SOLAR:
            return True
        return self.mode == MODE_FAST and not self.grid_configured

    def _plan_fast_grid(
        self,
        now: datetime,
        enabled: bool,
        current: int,
        p: float | None,
        U: float,
        min_a: int,
        max_a: int,
        tag: str,
        batt: str,
    ) -> tuple[bool | None, int | None, str]:
        """Fast: max current on battery, grid import capped when on grid."""
        P = self.params
        grid_max = P["grid_max_power"]
        limit = grid_max - GRID_MARGIN_W
        gp = self.grid_power
        pause = f"{tag}⚡ Gyors szünetel – hálózat {round(gp or 0)} W, korlát {round(grid_max)} W"

        if self.on_grid:
            if gp is None:
                amps = min(max(math.floor(limit * 0.6 / U), min_a), max_a)
                return True, amps, f"{tag}⚡ Gyors · hálózaton, nincs grid adat – óvatos {amps} A"
            if not enabled:
                room = limit - gp
                if room < (min_a + 1) * U:  # 1 A margin against on/off flapping
                    return False, None, pause
                since = (now - self._last_stop).total_seconds() if self._last_stop else 1e9
                if since < GRID_RESTART_DELAY:
                    return False, None, f"{tag}⚡ Gyors vár – újraindítási szünet ({round(gp)} W)"
                amps = min(max(math.floor(room / U), min_a), max_a)
                return True, amps, f"{tag}⚡ Gyors indul hálózatról · {amps} A"
            if (
                self._last_cmd is not None
                and self._grid_updated is not None
                and self._grid_updated <= self._last_cmd
                and (now - self._last_cmd).total_seconds() < GRID_SETTLE_S
            ):
                # the grid reading is older than our last current change – wait for it
                return True, current, f"{tag}⚡ Gyors · hálózatról · {current} A · mérésre vár"
            err = gp - limit
            if err > 0:
                amps = current - math.ceil(err / U)
                if amps < min_a:
                    return False, None, pause
            elif err < -U:
                amps = current + min(3, math.floor(-err / U))
            else:
                amps = current
            amps = min(max(amps, min_a), max_a)
            return (
                True,
                amps,
                f"{tag}⚡ Gyors · hálózatról · {amps} A · {round(gp)} / {round(grid_max)} W",
            )

        if self.on_grid is None:
            amps = min(max(math.floor(limit * 0.6 / U), min_a), max_a)
            return True, amps, f"{tag}⚡ Gyors · inverter állapot ismeretlen – óvatos {amps} A"

        # on battery: as fast as allowed
        max_dis = P["max_battery_discharge"]
        if p is not None and enabled and p > max_dis:
            amps = current - math.ceil((p - max_dis) / U)
            label = "⚡ Gyors · akkuról, inverter limit"
        elif p is not None and enabled:
            amps = current + math.floor((max_dis - p) / U)
            label = "⚡ Gyorstöltés akkuról"
        else:
            amps = max_a
            label = "⚡ Gyorstöltés akkuról"
        amps = min(max(amps, min_a), max_a)
        return True, amps, f"{tag}{label} · {amps} A{batt}"

    # ------------------------------------------------------------------
    # Decision logic
    # ------------------------------------------------------------------
    def _plan(
        self,
        now: datetime,
        error: bool,
        soc: float | None,
        p: float | None,
        enabled: bool,
        current: int,
        ev_soc: float | None,
        ctrl: State | None,
    ) -> tuple[bool | None, int | None, str]:
        """Return (enable?, amps, status). enable=None → leave charger alone."""
        P = self.params
        U = P["voltage"] or 230.0
        min_a = int(P["min_current"])
        max_a = max(int(P["max_current"]), min_a)
        mode = self.mode
        if mode != MODE_SOLAR:
            self._short_since = None

        if not self.plugged:
            return False, min_a, "🔌 Nincs autó csatlakoztatva"
        if mode == MODE_MANUAL:
            return None, None, "🖐️ Kézi mód – az integráció nem vezérli a töltőt"
        if mode == MODE_OFF:
            return False, None, "⏸️ Töltés kikapcsolva"

        socr = round(soc) if soc is not None else None
        batt = f" · ház-akku {socr}%" if socr is not None else ""
        target = P["target_soc"]
        if ev_soc is not None:
            reached = ev_soc >= target or (
                self._target_reached and ev_soc > target - TARGET_HYSTERESIS
            )
            if reached:
                if not self._target_reached:
                    self._target_reached = True
                    self._refresh_after_stop = True
                    self.hass.async_create_task(self._notify_target(ev_soc))
                self.boost_active = False
                return False, None, f"✅ Cél elérve: {round(ev_soc)}% / {round(target)}%"
            self._target_reached = False
        if self.car_full:
            return None, None, "🔋 Autó feltöltve – csatlakoztatva, nem vesz fel áramot"

        # ---------------- Ready-by (departure) boost ----------------
        tag = ""
        boost = False
        if (
            self.departure_on
            and mode in (MODE_SOLAR, MODE_TRICKLE)
            and ev_soc is not None
            and ev_soc < target
        ):
            dep = self.next_departure(now)
            if self._boost_until is not None and now < self._boost_until:
                boost = True
            else:
                self._boost_until = None
                max_kw = max_a * U / 1000
                need_h = (self.energy_to_target or 0.0) / max_kw + DEPARTURE_MARGIN_H
                left_h = (dep - now).total_seconds() / 3600
                if need_h >= left_h:
                    boost = True
                    self._boost_until = dep
            if boost:
                mode = MODE_FAST
                self._short_since = None
                tag = f"⏰ Indulásig ({dep.strftime('%H:%M')}) · "
        else:
            self._boost_until = None
        self.boost_active = boost

        # ---------------- Trickle: independent of the house battery ----------------
        if mode == MODE_TRICKLE:
            amps = min(max(int(P["trickle_current"]), min_a), max_a)
            return True, amps, f"💧 Csepptöltés · {amps} A{batt}"

        # ---------------- Fast with grid detection ----------------
        if mode == MODE_FAST and self.grid_configured:
            return self._plan_fast_grid(now, enabled, current, p, U, min_a, max_a, tag, batt)

        # ---------------- From here the house battery data is required ----------------
        if error or soc is None or p is None:
            return False, None, f"⚠️ Nem elérhető: {', '.join(self.missing)} – biztonsági leállítás"
        if soc < P["protect_soc"]:
            return (
                False,
                None,
                f"🛑 Ház-akku {socr}% – védelmi szint ({round(P['protect_soc'])}%) alatt",
            )

        # ---------------- Fast without grid detection (battery limits) ----------------
        if mode == MODE_FAST:
            limit = P["fast_min_soc"] + (0 if enabled else SOC_HYSTERESIS)
            if soc < limit:
                return False, None, f"{tag}⚡ Gyors szünetel – ház-akku {socr}% < {round(limit)}%"
            max_dis = P["max_battery_discharge"]
            if not enabled:
                amps, label = min_a, "⚡ Gyorstöltés indul"
            elif p > max_dis:
                amps = current - math.ceil((p - max_dis) / U)
                label = "⚡ Gyors · inverter/akku limit miatt visszafogva"
            else:
                amps = current + min(2, math.floor((max_dis - p) / U))
                label = "⚡ Gyorstöltés"
            amps = min(max(amps, min_a), max_a)
            return True, amps, f"{tag}{label} · {amps} A{batt}"

        # ---------------- Solar ----------------
        full = soc >= P["battery_full_soc"]
        goal = P["solar_allowed_discharge"] if full else -P["solar_reserve"]
        err = p - goal  # >0 → too much drawn from battery

        if not enabled:
            self._short_since = None
            surplus = round(-p - P["solar_reserve"])
            if soc < P["solar_start_soc"]:
                return (
                    False,
                    None,
                    f"☀️ Szolár vár – ház-akku {socr}% (indul {round(P['solar_start_soc'])}% felett)",
                )
            since = (now - self._last_stop).total_seconds() if self._last_stop else 1e9
            if since < SOLAR_RESTART_DELAY:
                return False, None, "☀️ Szolár vár – újraindítási szünet"
            if surplus >= min_a * U:
                return True, min_a, f"☀️ Szolár indul – felesleg {surplus} W"
            if full and p <= 50:
                return True, min_a, "☀️ Szolár indul – ház-akku tele, rejtett PV keresése"
            return False, None, f"☀️ Szolár vár – kevés felesleg ({max(surplus, 0)} W)"

        if soc < P["solar_stop_soc"]:
            return (
                False,
                min_a,
                f"☀️ Szolár leáll – ház-akku {socr}% < {round(P['solar_stop_soc'])}%",
            )

        if current <= min_a and err > 300:
            self._short_since = self._short_since or now
            if (now - self._short_since).total_seconds() >= SOLAR_SHORTAGE_DELAY:
                self._short_since = None
                return False, min_a, "☀️ Szolár leáll – tartósan nincs felesleg"
        else:
            self._short_since = None

        if err > 0:
            delta = -math.ceil(err / U)
        elif err < -U:
            delta = min(math.floor(-err / U), 3)
        else:
            delta = 0
        amps = min(max(current + delta, min_a), max_a)
        arrow = "↑" if amps > current else ("↓" if amps < current else "=")
        msg = f"☀️ Szolár · {amps} A {arrow} · ház-akku {socr}%"
        if full:
            msg += " · PV keresés"
        return True, amps, msg
