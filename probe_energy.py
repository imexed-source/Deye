"""One-off read-only probe: what daily energy data Deye Cloud and AUX Cloud give.

Prints only energy numbers and field names, never credentials. Changes nothing.
"""
import asyncio, hashlib, json, os, sys, types, urllib.parse, urllib.request

BASE = "https://eu1-developer.deyecloud.com/v1.0"


def deye():
    def call(path, body, token=None, query=None):
        url = BASE + path + ("?" + urllib.parse.urlencode(query) if query else "")
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = "Bearer " + token
        r = urllib.request.Request(url, json.dumps(body).encode(), h, method="POST")
        with urllib.request.urlopen(r, timeout=30) as f:
            return json.load(f)
    t = call("/account/token", {"appSecret": os.environ["DEYE_APP_SECRET"], "email": os.environ["DEYE_EMAIL"],
             "password": hashlib.sha256(os.environ["DEYE_PASSWORD"].encode()).hexdigest()},
             query={"appId": os.environ["DEYE_APP_ID"]})
    tok = t.get("accessToken")
    st = call("/station/list", {"page": 1, "size": 10}, tok)["stationList"][0]
    sid = int(st.get("id") or st.get("stationId"))
    import statistics as S, datetime as D
    for day in ("2026-12-19", "2026-12-20", "2026-12-21"):
        d = call("/station/history", {"stationId": sid, "granularity": 1, "startAt": day, "endAt": day}, tok)
        items = d.get("stationDataItems") or []
        by = {}
        for it in items:
            h = (D.datetime.fromtimestamp(it["timeStamp"], D.timezone.utc) + D.timedelta(hours=2)).hour
            by.setdefault(h, []).append(it.get("consumptionPower") or 0)
        print(day, "n", len(items))
        for h in sorted(by):
            v = sorted(by[h]); print(f"  {h:02d} min {v[0]:.0f} p25 {v[len(v)//4]:.0f} med {S.median(v):.0f} max {v[-1]:.0f}")
    return
    for g, a, b in ((2, "2026-12-15", "2026-12-22"), (1, "2026-12-21", "2026-12-21")):
        try:
            d = call("/station/history", {"stationId": sid, "granularity": g, "startAt": a, "endAt": b}, tok)
            items = d.get("stationDataItems") or []
            print(f"deye history g={g}: keys={list(d)} n={len(items)}")
            if g == 2:
                for it in items:
                    print("  day", json.dumps(it))
            else:
                for it in items[:3] + items[-2:]:
                    print("  frame", json.dumps(it))
        except Exception as e:
            print(f"deye history g={g} failed:", type(e).__name__, str(e)[:200])


async def aux():
    lib = "aux_lib/custom_components/aux_cloud"
    pkg = types.ModuleType("aux_cloud"); pkg.__path__ = [os.path.abspath(lib)]; sys.modules["aux_cloud"] = pkg
    import aiohttp
    from aux_cloud.api.models import AuxCredentials
    from aux_cloud.devices import HEAT_PUMP_PRODUCT_IDS
    from aux_cloud.dna.client import DnaClient
    from aux_cloud.dna.codec import ENERGY_STATISTICS_ENDPOINT, build_energy_statistics_request
    e, p = os.environ["AUX_EMAIL"].strip(), os.environ["AUX_PASSWORD"]
    creds = AuxCredentials.email(e, p) if "@" in e else AuxCredentials.phone(e, p)
    async with aiohttp.ClientSession() as http:
        c = DnaClient(os.environ.get("AUX_REGION", "").strip() or "eu", http)
        await c.login(creds)
        snap = await c.scan_devices()
        pumps = [d for d in snap.devices if d.get("productId") in HEAT_PUMP_PRODUCT_IDS]
        print("aux pumps:", len(pumps))
        for dev in pumps:
            for rep in ("fw_auxoverseamonthconsum_v1", "serv_auxmonthelec_v1",
                        "fw_auxoverseadayconsum_v1", "fw_auxoverseahourconsum_v1"):
                try:
                    raw = await c._session.make_request(ENERGY_STATISTICS_ENDPOINT,
                                                       data=build_energy_statistics_request(dev, rep))
                    tbl = (raw or {}).get("table") or []
                    vals = tbl[0].get("values") if tbl else None
                    print(f"aux report {rep}: status={raw.get('status')} msg={raw.get('msg')} total={tbl[0].get('total') if tbl else None}")
                    for v in (vals or [])[-8:]:
                        print("   ", json.dumps(v))
                except Exception as ex:
                    print(f"aux report {rep} failed:", type(ex).__name__, str(ex)[:200])
            try:
                prm = await c.get_device_params(dev)
                print("aux all params:", json.dumps({k: v for k, v in prm.items() if not str(k).startswith("_")}))
            except Exception as ex:
                print("aux params failed:", type(ex).__name__, str(ex)[:200])
        await c.close()


try:
    deye()
except Exception as e:
    print("deye failed:", type(e).__name__, str(e)[:200])
if 0:
    asyncio.run(aux())
except Exception as e:
    print("aux failed:", type(e).__name__, str(e)[:200])
