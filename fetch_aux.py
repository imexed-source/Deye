"""Read the AUX heat pump from AUX Cloud (the AC Freedom app's cloud) into data.json.

Read only: this script never changes anything on the heat pump.

It uses the cloud client from the open-source Home Assistant integration
maeek/ha-aux-cloud (MIT), cloned by the workflow into AUX_LIB. That client is an
unofficial, reverse-engineered copy of what the AC Freedom app does.

Runs right after fetch_deye.py, which has just written a fresh data.json. This
script adds a "heat_pump" key to it. It never fails the run: with no AUX_EMAIL
secret it does nothing, and on any error it keeps the last good reading from
prev.json (marked stale) so the Deye data still gets published.

To be gentle with the cloud it reads at most every AUX_INTERVAL seconds (default
300) and keeps one login for the whole job (session in aux_session.json, which
is never published).
"""

import asyncio
import json
import os
import sys
import time
import types

EMAIL = os.environ.get("AUX_EMAIL", "").strip()
PASSWORD = os.environ.get("AUX_PASSWORD", "")
REGION = os.environ.get("AUX_REGION", "").strip() or "eu"
LIB = os.environ.get("AUX_LIB", "aux_lib/custom_components/aux_cloud")
INTERVAL = int(os.environ.get("AUX_INTERVAL", "300"))
SESSION_FILE = "aux_session.json"

MODES = {1: "cool", 4: "heat"}


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def tenths(v):
    return v / 10 if isinstance(v, (int, float)) else None


def scalars(params):
    """Raw cloud parameters, scalars only, for reading what the unit reports."""
    return {k: v for k, v in sorted(params.items())
            if isinstance(v, (int, float, str, bool)) and not k.startswith("_")}


def describe(device, is_v3):
    p = device.get("params") or {}
    tank = p.get("hp_water_tank_temp")
    return {
        "name": device.get("friendlyName"),
        "online": device.get("state") == 1,
        "heating_on": p.get("ac_pwr") == 1 if "ac_pwr" in p else None,
        "mode": MODES.get(p.get("ac_mode"), p.get("ac_mode")),
        "target_water_c": tenths(p.get("ac_temp")),
        "auto_water_temp": p.get("hp_auto_wtemp"),
        "hot_water_on": p.get("hp_pwr") == 1 if "hp_pwr" in p else None,
        "hot_water_target_c": tenths(p.get("hp_hotwater_temp")),
        "tank_c": (tank / 10 if is_v3 else tank) if isinstance(tank, (int, float)) else None,
        "fast_hot_water": p.get("hp_fast_hotwater"),
        "eco": p.get("ecomode"),
        "quiet": p.get("qtmode"),
        "error_flag": p.get("err_flag"),
        "error_code": p.get("ac_errcode1"),
        "protocol": device.get("_aux_protocol_version"),
        "raw": scalars(p),
    }


async def read_heat_pumps():
    # Load the integration's cloud client without Home Assistant: register an
    # empty "aux_cloud" package so its __init__.py (which needs HA) never runs.
    pkg = types.ModuleType("aux_cloud")
    pkg.__path__ = [os.path.abspath(LIB)]
    sys.modules["aux_cloud"] = pkg
    import aiohttp
    from aux_cloud.api.models import AuxCredentials
    from aux_cloud.devices import HEAT_PUMP_PRODUCT_IDS, is_v3_heat_pump
    from aux_cloud.dna.client import DnaClient

    creds = (AuxCredentials.email(EMAIL, PASSWORD) if "@" in EMAIL
             else AuxCredentials.phone(EMAIL, PASSWORD))
    async with aiohttp.ClientSession() as http:
        client = DnaClient(REGION, http)
        saved = load(SESSION_FILE)
        if saved.get("loginsession") and saved.get("userid"):
            # Reuse this job's login; the client logs in again by itself if the
            # cloud says the session has expired.
            client._session.loginsession = saved["loginsession"]
            client._session.userid = saved["userid"]
            client._session._credentials = creds
        else:
            await client.login(creds)
            print("aux: logged in")
        try:
            snap = await client.scan_devices()
        finally:
            with open(SESSION_FILE, "w") as f:
                json.dump({"loginsession": client._session.loginsession,
                           "userid": client._session.userid}, f)
            await client.close()
    pumps = [d for d in snap.devices if d.get("productId") in HEAT_PUMP_PRODUCT_IDS]
    print("aux devices:", [(d.get("friendlyName"), d.get("productId")) for d in snap.devices])
    return [describe(d, is_v3_heat_pump(d)) for d in pumps]


def main():
    if not EMAIL or not PASSWORD:
        print("aux: no AUX_EMAIL/AUX_PASSWORD secrets, skipping")
        return
    data = load("data.json")
    if not data:
        print("aux: no data.json from the Deye step, skipping")
        return
    prev = load("prev.json").get("heat_pump")
    now = int(time.time() * 1000)
    if (isinstance(prev, dict) and not prev.get("stale")
            and isinstance(prev.get("updated"), int)
            and now - prev["updated"] < INTERVAL * 1000):
        data["heat_pump"] = prev
    else:
        try:
            pumps = asyncio.run(read_heat_pumps())
            if not pumps:
                raise ValueError("no AUX heat pump on this account")
            hp = pumps[0]
            hp["updated"] = now
            if len(pumps) > 1:
                hp["others"] = pumps[1:]
            data["heat_pump"] = hp
            print("aux heat_pump:", json.dumps({k: v for k, v in hp.items() if k != "raw"}))
        except (Exception, SystemExit) as e:  # never fail the Deye run
            print("aux failed:", type(e).__name__, str(e)[:300])
            if isinstance(prev, dict):
                data["heat_pump"] = {**prev, "stale": True}
    with open("data.json", "w") as f:
        json.dump(data, f)


if __name__ == "__main__":
    main()
