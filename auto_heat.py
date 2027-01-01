"""Automatic heating for the AUX heat pump: outdoor/room curve and power-outage mode.

Borys asked for this on 22.12.2026 («Можешь задавать по улице», «Меняй сам», and:
when the power is cut, hot water off and heating only on maintenance). The aux-auto
workflow calls this script every few minutes; one call = one "tick". Changes go
through set_aux.py (unchanged), which checks that the heat pump accepted them.

Normal mode (every 2 hours):
  base by outdoor (rooms.json "outdoor_c"): ≥ +8 → 35, +4…+8 → 37, 0…+4 → 39,
      −5…0 → 41, < −5 → 43. Without outdoor data the current target is the base.
  −1 if the average of heated rooms > 22.3, +1 if any heated room < 20.5
      (bathroom sensors ignored; a radiator head with an external sensor counts
      by that sensor, so the Гардероб head's own temperature is ignored).
  clamp 35–43, at most 1 °C per step. Hot water is not touched.

Outage mode: all three grid phase voltages (data.json grid_phases) below 50 V on
two fresh readings in a row. Then hot water OFF and heating target 35 °C at once.
After that the target follows the battery (Borys, 22.12: «по градусам можешь
регулировать… главное, чтобы сильно не высаживало»), re-checked every 15 minutes,
at most 1 °C per step, always within 33–37:
  33 if the battery (data.json soc) is below 70 % or falls faster than 8 %/h
      (data.json hist, last ~40 minutes);
  37 if the battery is 90 % or more and a room is 0.5 °C or more below its own
      setpoint (Гостиная, Кухня, Детская, Спальня, Гардероб, Кабинет);
  35 otherwise.
If the battery falls to 50 % or less, heating OFF. Borys, 22.12: «можно в крайнем
случае опускать до 30%, если… через 2 часа условно включится». So the limit is 30 %
while the published schedule for queue 5.2 (Kyiv region, outage-data-ua project,
the data behind esvitlo.site) shows that the outage slot we are in ends within
2 hours; otherwise, if the schedule can't be read, or the outage has run past
the slot, it stays 50 %. Also 30 % when power is back but the phases sag (all
three 100–185 V, the inverter still runs from the battery): Borys says they level
out in 1–2 hours. That counts for 3 hours from the first sagging reading. When all
phases are above 185 V on two fresh readings: heating back ON if this script
turned it off, target straight back to the curve, hot water back ON only if it
was on before the outage.

Heating held off: Borys, 29.12 evening: «Пока отопление не запускай, до моей команды.
Потому что сейчас беда со светом несколько дней будет». While HEATING_HOLD_OFF is
True, heating is kept OFF in every mode (turned off if someone or something turns
it on) and is never switched back on, not even when the grid returns. Hot water
and everything else work as usual. Set it to False only on Borys's word.

One boiler heat: Borys, 29.12 22:28: «Только возможно бойлер. Если будут батареи
минимум 75% заряжены и минимум 185 фазы… Это единоразово». While BOILER_ONCE is
True the usual hot-water rules are off and hot water follows only this: once the
battery (data.json soc) is 75 % or more and all three phases are 185 V or more on
two fresh readings, hot water ON. When the tank reaches its setpoint (within 2 °C)
or after 4 hours of heating, hot water OFF and it stays off ("done"). If the battery
or a phase drops below the limit while heating, hot water OFF; it resumes when the
conditions are back (not sooner than 15 minutes later) until the tank is heated.

Boiler now: Borys, 30.12 06:51 «А включи бойлер пусть нагреет тепловой», and after
the warning about the battery «Включи сейчас». While BOILER_FORCE is True the
one-time heat starts at once, without the battery and phase limits; it stops for
good when the tank reaches 40 °C (Borys, 07:05: «Доведи до 40 - 42 градусов бойлер и
отключай»; the reading lags a few minutes, so it ends near 40–42), after 4 hours of heating, or if the
battery falls to 30 % (his own floor from 22.12).

BOILER_RUN names one heat: when it changes, the boiler state starts over and (with
BOILER_FORCE) heats once more to BOILER_FORCE_STOP_C (52 °C, his «Догревай до 52-55»). 30.12 13:18: «Включи бойлер подогреть, пока
солнце есть».

Back to automation, 31.12 06:36: «Я пелетный пока отключил. Можешь вернутся к
автоматике», and 06:37: «И давай все выключим если свет отключат». So
HEATING_HOLD_OFF is False again and heating goes back on with the curve at once
(HEATING_RESUME). With OUTAGE_ALL_OFF an outage turns heating AND hot water off at
once (no 33–37 °C outage targets, no battery cut-off needed). When the grid is back
(all phases > 185 V twice) heating comes back on, target straight to the curve, and
hot water comes back on once the battery is 90 % or more or it is 13:30 Kyiv time or
later (Borys, 25.12: «бойлер точно нагреть необходимо успеть»). The one-time boiler
heat (BOILER_ONCE) only runs until it is done; after that these usual rules apply.

Only runs anything when heating is on in heat mode and the data is fresh (30 min).
State is kept in auto_heat_state.json and every decision in auto_heat_log.json
(last 300); the workflow keeps both on branch "autoheat".
AUTO_DRY_RUN=1: decide and log, send nothing, keep the state unchanged.
"""

import base64
import datetime
import json
import os
import subprocess
import sys
import time
import urllib.request

MIN_T, MAX_T = 35.0, 43.0
MAX_AGE = 30 * 60
CURVE_EVERY = 2 * 3600
OUTAGE_T = 35.0                 # target at the start of an outage
OUT_MIN, OUT_MAX = 33.0, 37.0   # range during an outage
OUT_EVERY = 15 * 60             # how often the outage target is re-checked
SOC_LOW, SOC_FULL = 70.0, 90.0  # below → 33; at or above (+ cold room) → 37
FAST_DROP = 8.0                 # %/h battery drop that counts as fast → 33
RATE_WINDOW = 40 * 60           # look back this far in data.json hist
COLD_BY = 0.5                   # room this far below its setpoint counts as cold
SOC_OFF_SHORT = 30.0            # limit when the schedule says power is back within…
SHORT_OUTAGE = 2 * 3600         # …this long
SCHEDULE_URL = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json"
QUEUE = "GPV5.2"
OFF_VALUES = ("no", "first", "second", "maybe", "mfirst", "msecond")  # "maybe" counts as off
SAG_V = 100.0                   # all phases 100–185 V: power is back but sagging
SAG_MAX = 3 * 3600              # sagging counts as "back soon" for this long
WATCHED = ("гостиная", "кухня", "детская", "спальня", "гардероб", "кабинет")
SOC_OFF = 50.0
RETRY_AFTER = 15 * 60
OFF_V, ON_V = 50.0, 179.9  # grid "back" at all phases ≥ 180 V twice; 01.01 03:26 «Верни 180 минимум» (was 185, then 170)
BOILER_ONCE = False  # one-off heats over (01.01); was: Borys 29.12 22:28: heat the boiler once at SOC ≥ 75 % and phases ≥ 185 V
BOILER_SOC, BOILER_V = 75.0, 185.0
BOILER_FORCE = True      # Borys 30.12 06:51 «Включи сейчас»: heat the boiler now
BOILER_FORCE_SOC = 50.0  # this heat stops for good at this battery level
BOILER_FORCE_STOP_C = 54.0  # setpoint 55; reading lags ~5 min
BOILER_RUN = "2027-01-01 03:13"  # «Включай бойлер на подогрев» (phases not level yet); a new value starts a new heat
BOILER_FORCE_GRID = True  # this heat ends if the grid goes out
BOILER_MAX = 4 * 3600   # stop the one-time heat after this much heating
BOILER_RESUME = 15 * 60  # pause after an interrupted heat
HEATING_HOLD_OFF = False  # lifted 01.01 00:31 «Когда выровняются фазы, то запускай тепловой насос на подогрев бойлера и отопление»; was: 31.12 16:27 «Выключи пока тепловой. Пусть фазы немного раздуплятся»: off until his word (then False + new HEATING_RESUME)
HEATING_RESUME = "2027-01-01 00:31"  # a new value turns heating back on once (curve target at once); with the
                                     # grid sagging it waits for all phases > 185 V twice, and hot water then comes on at once
OUTAGE_KEEP_SOC = 50.0  # 01.01 08:42 «давай порог до 50% батарей опустим» (was 70); 01.01 03:20 «Отопление до 70% поставь» (was 80);  # 31.12 16:05 «как свет отключат… держать до 80% тепловой и потом отключать»: in a real outage
                        # (all phases < 50 V) heating that is running stays on until the battery is 80 %, then off until the grid
OUTAGE_ALL_OFF = True  # 31.12 06:37 «И давай все выключим если свет отключат»
HW_SOC, HW_LATEST = 90.0, (13, 30)  # old rule, replaced by HW_RULE
# 01.01 08:29 «Бойлер греется если батареи не меньше 50% и фазы минимум 185»: hot water ON while the battery is
# 50 % or more and all three phases are 185 V or more, OFF otherwise (incl. outages). Changes only after two
# fresh readings in a row agree, so a short dip doesn't switch the compressor on and off.
HW_RULE = {"soc": 50.0, "v": 185.0}
# 31.12 09:52 «Или давай включим на 35 сейчас до отсечки» (after «Подожди до 11»; my offer: 35 °C, off at 70 %):
# during this outage heating on at 35 °C now; at battery ≤ 70 % off for the rest of it.
HEAT_35 = False  # 35 °C hold (31.12 15:57) paused by the 16:27 hold-off
                # without the grid it goes off at battery ≤ 50 % (his 22.12 rule) and back on when the grid returns
HEAT_35_SOC_OFF = 80.0  # 31.12 16:05 «Давай держать до 80% тепловой и потом отключать»; then off until the grid is back
SUN_HEAT = None  # 31.12 09:53 «Разожгу камин»: the 35 °C / 70 % heat is cancelled
STATE, LOG = "auto_heat_state.json", "auto_heat_log.json"
DRY = os.environ.get("AUTO_DRY_RUN", "").strip().lower() in ("1", "true", "yes")


def fetch(path, ref):
    repo = os.environ.get("GITHUB_REPOSITORY", "imexed-source/Deye")
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/contents/{path}?ref={ref}", headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(base64.b64decode(json.load(r)["content"]))


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def base_by_outdoor(t):
    if t >= 8:
        return 35.0
    if t >= 4:
        return 37.0
    if t >= 0:
        return 39.0
    if t >= -5:
        return 41.0
    return 43.0


def room_temps(rooms):
    """Temperatures of heated rooms (°C), one per device."""
    out = []
    for r in rooms:
        name = (r.get("name") or "").lower()
        if "сан" in name or "ванн" in name or r.get("online") is False:
            continue
        t = r.get("ext_sensor_temp") if r.get("ext_sensor_temp") is not None else r.get("temp")
        if isinstance(t, (int, float)):
            out.append(t)
    return out


def soc_drop_per_hour(data, now):
    """Battery fall in %/h over the last RATE_WINDOW (positive = falling), or None."""
    pts = [(h[0] / 1000, h[1]) for h in data.get("hist") or []
           if isinstance(h, list) and len(h) >= 2 and isinstance(h[1], (int, float))]
    soc = data.get("soc")
    if isinstance(soc, (int, float)) and data.get("measured"):
        pts.append((data["measured"] / 1000, soc))
    pts = sorted(p for p in pts if now - RATE_WINDOW - 300 <= p[0] <= now + 60)
    if len(pts) < 2:
        return None
    first, last = pts[0], pts[-1]
    if last[0] - first[0] < 20 * 60:
        return None
    return round((first[1] - last[1]) / ((last[0] - first[0]) / 3600), 1)


def cold_rooms(rooms):
    """Watched rooms at least COLD_BY below their own setpoint: ["Детская 21.3/22", ...]."""
    out = []
    for r in rooms:
        name = r.get("name") or ""
        sp = r.get("setpoint")
        if not name.lower().startswith(WATCHED) or r.get("online") is False:
            continue
        t = r.get("ext_sensor_temp") if r.get("ext_sensor_temp") is not None else r.get("temp")
        if isinstance(sp, (int, float)) and isinstance(t, (int, float)) and t <= sp - COLD_BY:
            out.append(f"{name} {t:g}/{sp:g}")
    return out


def outage_target(data, rooms_doc, rooms_fresh, current, now):
    """Wanted outage target (33/35/37), next step and the reasons for the log."""
    soc = data.get("soc")
    rate = soc_drop_per_hour(data, now)
    cold = cold_rooms(rooms_doc.get("rooms") or []) if rooms_fresh else None
    if isinstance(soc, (int, float)) and soc < SOC_LOW:
        want, why = OUT_MIN, f"батарея {soc:g}% < {SOC_LOW:g}%"
    elif rate is not None and rate > FAST_DROP:
        want, why = OUT_MIN, f"батарея падает {rate:g}%/ч"
    elif isinstance(soc, (int, float)) and soc >= SOC_FULL and cold:
        want, why = OUT_MAX, "батарея полная, прохладно: " + ", ".join(cold)
    else:
        want, why = OUTAGE_T, "обычный режим отключения"
    cur = max(OUT_MIN, min(OUT_MAX, float(current)))
    new = cur + max(-1.0, min(1.0, want - cur))
    return new, {"soc_drop_h": rate, "cold": cold, "want": want, "why": why}


def off_intervals(doc, queue=QUEUE):
    """Scheduled outage intervals [(start, end) unix s] for the queue, today and tomorrow."""
    days = ((doc.get("fact") or {}).get("data")) or {}
    slots = []
    for day, groups in days.items():
        try:
            day0 = int(day)
        except (TypeError, ValueError):
            continue
        for hour, val in ((groups or {}).get(queue) or {}).items():
            try:
                h0 = day0 + (int(hour) - 1) * 3600
            except (TypeError, ValueError):
                continue
            if val in ("no", "maybe"):
                slots.append((h0, h0 + 3600))
            elif val in ("first", "mfirst"):
                slots.append((h0, h0 + 1800))
            elif val in ("second", "msecond"):
                slots.append((h0 + 1800, h0 + 3600))
    merged = []
    for a, b in sorted(slots):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def back_by_schedule(doc, now):
    """End of the scheduled slot we are in (unix s), or None if we are not inside one."""
    for a, b in off_intervals(doc):
        if a <= now < b:
            return b
    return None


def soc_limit(now, fetch_schedule, sag_since=None):
    """30 % if power is sagging back or the schedule says it is back within 2 h, else 50 %."""
    if sag_since is not None and now - sag_since <= SAG_MAX:
        return SOC_OFF_SHORT, f"свет есть, фазы просели ({(now - sag_since) / 60:.0f} мин)"
    try:
        back = back_by_schedule(fetch_schedule(), now)
    except Exception as e:
        return SOC_OFF, f"график не прочитан: {type(e).__name__}"[:80]
    if back is None:
        return SOC_OFF, "по графику 5.2 сейчас не отключение (вышли за график или его нет)"
    left = (back - now) / 60
    if back - now <= SHORT_OUTAGE:
        return SOC_OFF_SHORT, f"по графику свет через {left:.0f} мин"
    return SOC_OFF, f"по графику свет через {left:.0f} мин (больше 2 ч)"


def fetch_schedule():
    req = urllib.request.Request(SCHEDULE_URL, headers={"User-Agent": "auto-heat"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def grid_class(data):
    """'off' if all phases < 50 V, 'on' if all > 185 V, else None."""
    volts = [p.get("v") for p in data.get("grid_phases") or []]
    if len(volts) != 3 or not all(isinstance(v, (int, float)) for v in volts):
        return None, volts
    if all(v < OFF_V for v in volts):
        return "off", volts
    if all(v > ON_V for v in volts):
        return "on", volts
    return None, volts


def curve(rooms_doc, current):
    temps = room_temps(rooms_doc.get("rooms") or [])
    if not temps:
        return None, {}
    avg, low = sum(temps) / len(temps), min(temps)
    outdoor = rooms_doc.get("outdoor_c")
    base = base_by_outdoor(outdoor) if isinstance(outdoor, (int, float)) else float(current)
    want = base - (1 if avg > 22.3 else 0) + (1 if low < 20.5 else 0)
    want = max(MIN_T, min(MAX_T, want))
    return want, {"outdoor": outdoor, "rooms_avg": round(avg, 1), "rooms_min": round(low, 1),
                  "base": base, "want": want}


def boiler_once(st, hp, data_doc, changes, entry, now):
    """One-time boiler heat at SOC ≥ 75 % and all phases ≥ 185 V (two fresh readings)."""
    # (the usual hot-water restore waits while this runs and takes over once it is done)
    if st.get("boiler_run") != BOILER_RUN:
        for k in ("boiler", "boiler_tick", "boiler_started", "boiler_heated", "boiler_done", "boiler_paused"):
            st.pop(k, None)
        st["boiler_run"] = BOILER_RUN
    status = st.get("boiler", "waiting")
    entry["boiler"] = status
    hw = hp.get("hot_water_on")
    soc = data_doc.get("soc")
    volts = [p.get("v") for p in data_doc.get("grid_phases") or []]
    good_now = (isinstance(soc, (int, float)) and soc >= BOILER_SOC and len(volts) == 3
                and all(isinstance(v, (int, float)) and v >= BOILER_V for v in volts))
    if BOILER_FORCE:
        good_now = isinstance(soc, (int, float)) and soc > BOILER_FORCE_SOC
        if BOILER_FORCE_GRID and not (len(volts) == 3 and all(
                isinstance(v, (int, float)) and v >= OFF_V for v in volts)):
            good_now = False
    if data_doc.get("updated") != st.get("boiler_stamp"):
        st["boiler_stamp"] = data_doc.get("updated")
        st["boiler_ok"] = st.get("boiler_ok", 0) + 1 if good_now else 0
    tank, target = hp.get("tank_c"), hp.get("hot_water_target_c")
    entry["tank"] = tank
    if status == "heating":
        if hw is True:
            st["boiler_heated"] = st.get("boiler_heated", 0) + max(0, now - st.get("boiler_tick", now))
        st["boiler_tick"] = int(now)
        stop_at = BOILER_FORCE_STOP_C if BOILER_FORCE else (
            target - 2 if isinstance(target, (int, float)) else None)
        heated = isinstance(tank, (int, float)) and stop_at is not None and tank >= stop_at
        if heated or st.get("boiler_heated", 0) >= BOILER_MAX:
            st.update(boiler="done", boiler_done=int(now))
            entry["event"] = entry.get("event") or ("boiler_heated" if heated else "boiler_timeout")
            if hw is not False:
                changes["hotwater"] = "off"
        elif not good_now:
            st.update(boiler="done" if BOILER_FORCE else "waiting", boiler_paused=int(now))
            entry["event"] = entry.get("event") or "boiler_paused"
            if hw is not False:
                changes["hotwater"] = "off"
        elif hw is False and now - st.get("boiler_started", 0) > 10 * 60:
            changes["hotwater"] = "on"   # the on command didn't stick; send it again
        return
    if (status == "waiting" and good_now and (BOILER_FORCE or (
            st.get("boiler_ok", 0) >= 2 and now - st.get("boiler_paused", 0) >= BOILER_RESUME))):
        st.update(boiler="heating", boiler_tick=int(now), boiler_started=int(now))
        entry["event"] = entry.get("event") or "boiler_on"
        if hw is not True:
            changes["hotwater"] = "on"
    elif st["mode"] == "outage" and hw is True:
        changes["hotwater"] = "off"   # usual outage rule


def kyiv_date(now):
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.fromtimestamp(now, ZoneInfo("Europe/Kyiv")).strftime("%Y-%m-%d")
    except Exception:
        return time.strftime("%Y-%m-%d", time.gmtime(now + 2 * 3600))


def kyiv_hm(now):
    try:
        from zoneinfo import ZoneInfo
        t = datetime.datetime.fromtimestamp(now, ZoneInfo("Europe/Kyiv"))
    except Exception:
        t = datetime.datetime.utcfromtimestamp(now + 2 * 3600)
    return t.hour, t.minute


def hold_heating_off(st, hp, changes, entry):
    """Keep heating off until Borys says otherwise; never mark it for restore."""
    entry["hold_off"] = True
    st["heating_off_by_auto"] = False
    st["restore_heating"] = False
    if hp.get("heating_on") is True:
        changes["heating"] = "off"
        entry["event"] = entry.get("event") or "heating_hold_off"


def tick(state, rooms_doc, data_doc, now, schedule=fetch_schedule):
    """Return (changes to send, log entry, new state)."""
    st = dict(state)
    st.setdefault("mode", "normal")
    entry = {"time": int(now), "mode": st["mode"]}
    hp = data_doc.get("heat_pump") or {}
    stamp = data_doc.get("updated")
    data_age = now - (stamp or 0) / 1000

    # 1. Outage detection: two fresh readings in a row (new data.json timestamps).
    cls, volts = grid_class(data_doc) if data_age < 600 else (None, [])
    entry["phases"] = volts
    if stamp != st.get("last_stamp"):
        st["last_stamp"] = stamp
        st["streak_cls"], st["streak"] = (cls, st.get("streak", 0) + 1) if cls and cls == st.get("streak_cls") else (cls, 1 if cls else 0)
    switched = None
    if st["mode"] == "normal" and st.get("streak_cls") == "off" and st.get("streak", 0) >= 2:
        st.update(mode="outage", outage_since=int(now), hw_before=hp.get("hot_water_on"),
                  restore_hw=False, restore_heating=False, heating_off_by_auto=False, last_target=0)
        switched = "outage_start"
    elif st["mode"] == "outage" and st.get("streak_cls") == "on" and st.get("streak", 0) >= 2:
        st.update(mode="normal", restore_hw=bool(st.get("hw_before")) or OUTAGE_ALL_OFF,
                  restore_heating=bool(st.get("heating_off_by_auto")), heating_off_by_auto=False,
                  last_target=0)
        st.pop("outage_since", None)
        st.pop("sag_since", None)
        st.pop("keep_off", None)
        switched = "outage_end"
    if switched:
        entry["event"] = switched
        entry["mode"] = st["mode"]

    # 2. Only act on fresh data with heating on in heat mode.
    rooms_age = now - (rooms_doc.get("updated") or 0) / 1000
    hp_age = now - (hp.get("updated") or 0) / 1000
    current = hp.get("target_water_c")
    if hp.get("stale") or hp_age > MAX_AGE or not isinstance(current, (int, float)):
        return {}, {**entry, "skip": f"данные насоса устарели ({hp_age / 60:.0f} мин)"}, st
    if now - st.get("last_fail", 0) < RETRY_AFTER:
        return {}, {**entry, "skip": "пауза после неудачной команды"}, st
    changes = {}

    # 3. Hot water: off during an outage, back on after it only if it was on before.
    if HW_RULE:
        st["restore_hw"] = False
        st.pop("hw_now", None)
        soc_hw = data_doc.get("soc")
        hw_ok = (isinstance(soc_hw, (int, float)) and soc_hw >= HW_RULE["soc"] and len(volts) == 3
                 and all(isinstance(v, (int, float)) and v >= HW_RULE["v"] for v in volts))
        if stamp != st.get("hw_stamp"):
            st["hw_stamp"] = stamp
            st["hw_streak"] = st.get("hw_streak", 0) + 1 if st.get("hw_last") == hw_ok else 1
            st["hw_last"] = hw_ok
        entry["hw_rule"] = hw_ok
        if st.get("hw_streak", 0) >= 2 and st.get("hw_last") == hw_ok:
            if hw_ok and hp.get("hot_water_on") is False:
                changes["hotwater"] = "on"
                entry["event"] = entry.get("event") or "hw_rule_on"
            elif not hw_ok and hp.get("hot_water_on") is True:
                changes["hotwater"] = "off"
                entry["event"] = entry.get("event") or "hw_rule_off"
    boiler_active = BOILER_ONCE and not (st.get("boiler_run") == BOILER_RUN and st.get("boiler") == "done")
    if HW_RULE:
        pass
    elif boiler_active:
        boiler_once(st, hp, data_doc, changes, entry, now)
    elif st["mode"] == "outage" and hp.get("hot_water_on") is True:
        changes["hotwater"] = "off"
    if not HW_RULE and not boiler_active and st["mode"] == "normal" and st.get("restore_hw"):
        soc_now = data_doc.get("soc")
        if hp.get("hot_water_on") is True:
            st["restore_hw"] = False
            st.pop("hw_now", None)
        elif (st.get("hw_now") or (isinstance(soc_now, (int, float)) and soc_now >= HW_SOC)
              or kyiv_hm(now) >= HW_LATEST):
            changes["hotwater"] = "on"
        else:
            entry["hw_wait"] = "ГВС ждёт 90% батарей или 13:30"

    # 4. Heating.
    heating_ok = hp.get("heating_on") is True and hp.get("mode") == "heat"
    soc = data_doc.get("soc")
    entry["soc"] = soc
    if not HEATING_HOLD_OFF and st.get("resume") != HEATING_RESUME:
        st["resume"] = HEATING_RESUME
        if st["mode"] == "outage":
            st["heating_off_by_auto"] = True   # comes back on with the grid
        else:
            st.update(restore_heating=True, last_target=0, jump=True)
        st["hw_now"] = True
        entry["event"] = entry.get("event") or "heating_resume"
    if st["mode"] == "outage" and OUTAGE_ALL_OFF and not HEATING_HOLD_OFF:
        entry["outage_all_off"] = True
        # Always back on with the grid, even if heating was already switched off
        # by hand when the outage was detected (31.12 07:17).
        st["heating_off_by_auto"] = True
        soc_now = data_doc.get("soc")
        sun = (SUN_HEAT and kyiv_date(now) == SUN_HEAT["date"] and kyiv_hm(now) >= SUN_HEAT["from"]
               and st.get("sun_done") != SUN_HEAT["date"])
        if HEAT_35:
            sun = False
            grid_up = len(volts) == 3 and all(isinstance(v, (int, float)) and v >= SAG_V for v in volts)
            if grid_up:
                st.pop("heat35_off", None)
            elif isinstance(soc_now, (int, float)) and soc_now <= HEAT_35_SOC_OFF:
                st["heat35_off"] = True
            low = bool(st.get("heat35_off")) and not grid_up
            entry["heat_35"] = "off: battery" if low else "on"
            if low:
                if hp.get("heating_on") is True:
                    changes["heating"] = "off"
                    entry["event"] = entry.get("event") or "heat35_off_battery"
            else:
                if hp.get("heating_on") is not True:
                    changes["heating"] = "on"
                    entry["event"] = entry.get("event") or "heat35_on"
                if current != 35.0:
                    changes["target"] = "35"
        if sun and isinstance(soc_now, (int, float)) and soc_now <= SUN_HEAT["soc_off"]:
            st["sun_done"] = SUN_HEAT["date"]
            entry["event"] = entry.get("event") or "sun_heat_off_battery"
            sun = False
        keep = False
        if not HEAT_35 and OUTAGE_KEEP_SOC is not None:
            real_out = len(volts) == 3 and all(isinstance(v, (int, float)) and v < OFF_V for v in volts)
            if not real_out or (isinstance(soc_now, (int, float)) and soc_now <= OUTAGE_KEEP_SOC):
                st["keep_off"] = True
            keep = hp.get("heating_on") is True and real_out and not st.get("keep_off")
            if keep:
                entry["keep_till"] = OUTAGE_KEEP_SOC
        if HEAT_35 or keep:
            pass
        elif sun and isinstance(soc_now, (int, float)):
            entry["sun_heat"] = True
            if hp.get("heating_on") is not True:
                changes["heating"] = "on"
                entry["event"] = entry.get("event") or "sun_heat_on"
            if current != SUN_HEAT["target"]:
                changes["target"] = f"{SUN_HEAT['target']:g}"
        elif hp.get("heating_on") is True:
            changes["heating"] = "off"
            entry["event"] = entry.get("event") or "heating_off_outage"
    elif st["mode"] == "outage":
        sag = len(volts) == 3 and all(isinstance(v, (int, float)) and SAG_V <= v < ON_V for v in volts)
        if sag:
            st.setdefault("sag_since", int(now))
        else:
            st.pop("sag_since", None)
        limit, why_limit = (soc_limit(now, schedule, st.get("sag_since"))
                            if hp.get("heating_on") is True else (SOC_OFF, ""))
        entry["soc_off"], entry["soc_off_why"] = limit, why_limit
        if HEATING_HOLD_OFF:
            hold_heating_off(st, hp, changes, entry)
        elif isinstance(soc, (int, float)) and soc <= limit and hp.get("heating_on") is True:
            changes["heating"] = "off"
            st["heating_off_by_auto"] = True
            entry["event"] = entry.get("event") or "heating_off_low_battery"
        elif heating_ok and switched:
            st["last_target"] = int(now)
            if current != OUTAGE_T:
                changes["target"] = f"{OUTAGE_T:g}"
        elif heating_ok and (now - st.get("last_target", 0) >= OUT_EVERY
                             or not OUT_MIN <= current <= OUT_MAX):
            rooms_fresh = not rooms_doc.get("stale") and rooms_age <= MAX_AGE
            new, info = outage_target(data_doc, rooms_doc, rooms_fresh, current, now)
            entry.update(info)
            st["last_target"] = int(now)
            if new != current:
                changes["target"] = f"{new:g}"
    elif HEATING_HOLD_OFF:
        hold_heating_off(st, hp, changes, entry)
    else:
        if st.get("restore_heating"):
            if hp.get("heating_on") is not True:
                changes["heating"] = "on"
                heating_ok = hp.get("mode") == "heat"
            else:
                st["restore_heating"] = False
        if not heating_ok:
            entry["note"] = "отопление выключено или не в режиме нагрева, уставку не трогаю"
        elif rooms_doc.get("stale") or rooms_age > MAX_AGE:
            entry["note"] = f"комнаты устарели ({rooms_age / 60:.0f} мин), уставку не трогаю"
        elif now - st.get("last_target", 0) >= CURVE_EVERY:
            want, info = curve(rooms_doc, current)
            if HEAT_35 and want is not None:
                want = 35.0
                info["want"] = want
                info["heat_35"] = True
            entry.update(info)
            if want is not None:
                jump = st.pop("jump", False)
                new = want if (switched or jump) else float(current) + max(-1.0, min(1.0, want - current))
                st["last_target"] = int(now)
                if new != current:
                    changes["target"] = f"{new:g}"
    entry["current"] = current
    return changes, entry, st


def send(changes):
    env = {**os.environ, "AUX_SET_TARGET": changes.get("target", ""),
           "AUX_SET_HOTWATER": changes.get("hotwater", ""),
           "AUX_SET_HEATING": changes.get("heating", ""),
           "AUX_SET_MODE": "", "AUX_WAIT_PHASES_V": ""}
    return subprocess.run([sys.executable, "set_aux.py"], env=env).returncode


def main():
    now = time.time()
    state = load(STATE, {})
    try:
        changes, entry, new_state = tick(state, fetch("rooms.json", "rooms"),
                                         fetch("data.json", "data"), now)
    except Exception as e:
        changes, entry, new_state = {}, {"time": int(now), "skip": f"ошибка чтения: {type(e).__name__} {e}"[:200]}, state
    if changes:
        entry["send"] = changes
        if DRY:
            entry["result"] = "dry-run"
        else:
            rc = send(changes)
            entry["result"] = "ok" if rc == 0 else f"set_aux exit {rc}"
            if rc != 0:
                new_state["last_fail"] = int(now)
                new_state["last_target"] = state.get("last_target", 0)
    print(json.dumps(entry, ensure_ascii=False))
    # Log only what matters: events, sends and skips/notes that changed.
    if not DRY:
        with open(STATE, "w") as f:
            json.dump(new_state, f, ensure_ascii=False)
    if changes or entry.get("event") or DRY or "want" in entry:
        log = (load(LOG, []) + [entry])[-300:]
        with open(LOG, "w") as f:
            json.dump(log, f, ensure_ascii=False, indent=0)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path and (changes or entry.get("event") or DRY):
        with open(path, "a") as f:
            f.write("```\n" + json.dumps(entry, ensure_ascii=False, indent=1) + "\n```\n")


if __name__ == "__main__":
    main()
