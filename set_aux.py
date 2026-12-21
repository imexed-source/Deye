"""Change the AUX heat pump's heating settings through AUX Cloud (AC Freedom).

Run only by the aux-set workflow, which a person starts by hand (or asks Claude
to start). Nothing here runs on a schedule.

Inputs (environment, from the workflow form; empty or "unchanged" = leave as is):
  AUX_SET_TARGET   heating water target in °C, 25–45, whole or .5 degrees
  AUX_SET_HEATING  on | off
  AUX_SET_MODE     heat | cool

It reads the heat pump, sends only the requested changes, reads it again and
fails unless the cloud now reports the new values. Uses the same cloud client
as fetch_aux.py (maeek/ha-aux-cloud, pinned, in AUX_LIB).
"""

import asyncio
import os
import sys
import types

EMAIL = os.environ.get("AUX_EMAIL", "").strip()
PASSWORD = os.environ.get("AUX_PASSWORD", "")
REGION = os.environ.get("AUX_REGION", "").strip() or "eu"
LIB = os.environ.get("AUX_LIB", "aux_lib/custom_components/aux_cloud")
TARGET_MIN, TARGET_MAX = 25.0, 45.0
MODES = {"heat": 4, "cool": 1}
MODE_NAMES = {v: k for k, v in MODES.items()}


def arg(name):
    v = os.environ.get(name, "").strip().lower()
    return "" if v in ("", "unchanged", "без изменений") else v


def requested():
    """Turn the form inputs into AUX parameter values, or exit with a reason."""
    values = {}
    target = arg("AUX_SET_TARGET").replace(",", ".")
    if target:
        try:
            t = float(target)
        except ValueError:
            sys.exit(f"уставка «{target}» не число")
        if not TARGET_MIN <= t <= TARGET_MAX or (t * 2) % 1:
            sys.exit(f"уставка {t} вне {TARGET_MIN:g}–{TARGET_MAX:g} °C или не кратна 0,5")
        values["ac_temp"] = int(round(t * 10))
    heating = arg("AUX_SET_HEATING")
    if heating:
        if heating not in ("on", "off"):
            sys.exit(f"отопление «{heating}»: нужно on или off")
        values["ac_pwr"] = 1 if heating == "on" else 0
    mode = arg("AUX_SET_MODE")
    if mode:
        if mode not in MODES:
            sys.exit(f"режим «{mode}»: нужно heat или cool")
        values["ac_mode"] = MODES[mode]
    if not values:
        sys.exit("ничего не задано: укажи уставку, отопление или режим")
    return values


def show(p):
    t = p.get("ac_temp")
    return (f"отопление {'вкл' if p.get('ac_pwr') == 1 else 'выкл'}, "
            f"режим {MODE_NAMES.get(p.get('ac_mode'), p.get('ac_mode'))}, "
            f"уставка воды {t / 10 if isinstance(t, (int, float)) else '?'} °C")


def summary(line):
    print(line)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(line + "\n\n")


async def run(values):
    pkg = types.ModuleType("aux_cloud")
    pkg.__path__ = [os.path.abspath(LIB)]
    sys.modules["aux_cloud"] = pkg
    import aiohttp
    from aux_cloud.api.models import AuxCredentials
    from aux_cloud.device_metadata import get_protocol_version_details
    from aux_cloud.devices import HEAT_PUMP_PRODUCT_IDS
    from aux_cloud.dna.client import DnaClient

    creds = (AuxCredentials.email(EMAIL, PASSWORD) if "@" in EMAIL
             else AuxCredentials.phone(EMAIL, PASSWORD))

    async def heat_pump(client):
        snap = await client.scan_devices()
        pumps = [d for d in snap.devices if d.get("productId") in HEAT_PUMP_PRODUCT_IDS]
        if not pumps:
            sys.exit("на аккаунте нет теплового насоса AUX")
        return pumps[0]

    async with aiohttp.ClientSession() as http:
        client = DnaClient(REGION, http)
        try:
            await client.login(creds)
            dev = await heat_pump(client)
            if dev.get("state") != 1:
                sys.exit("насос не в сети, команду не отправляю")
            before = dict(dev.get("params") or {})
            summary(f"**До:** {show(before)}")
            print("protocol:", get_protocol_version_details(dev))
            todo = {k: v for k, v in values.items() if before.get(k) != v}
            if not todo:
                summary("Насос уже в нужном состоянии, команду не отправлял.")
                return
            print("sending:", todo)
            await client.set_device_params(dev, todo)
            after = {}
            for _ in range(4):  # the cloud may take a few seconds to report back
                await asyncio.sleep(5)
                after = dict((await heat_pump(client)).get("params") or {})
                if all(after.get(k) == v for k, v in todo.items()):
                    break
        finally:
            await client.close()
    summary(f"**После:** {show(after)}")
    missed = [k for k, v in todo.items() if after.get(k) != v]
    if missed:
        sys.exit("насос не принял: " + ", ".join(missed))
    summary("Готово, насос принял изменения.")


def main():
    if not EMAIL or not PASSWORD:
        sys.exit("нет секретов AUX_EMAIL/AUX_PASSWORD")
    asyncio.run(run(requested()))


if __name__ == "__main__":
    main()
