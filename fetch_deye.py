import hashlib, json, os, time, urllib.parse, urllib.request

BASE = os.environ.get("DEYE_BASE", "https://eu1-developer.deyecloud.com/v1.0")
APP_ID = os.environ["DEYE_APP_ID"]
APP_SECRET = os.environ["DEYE_APP_SECRET"]
EMAIL = os.environ["DEYE_EMAIL"]
PASSWORD = os.environ["DEYE_PASSWORD"]
STATION_ID = os.environ.get("DEYE_STATION_ID", "").strip()


def call(path, body, token=None, query=None):
    url = BASE + path + ("?" + urllib.parse.urlencode(query) if query else "")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, json.dumps(body).encode(), headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    if data.get("success") is False:
        raise SystemExit(f"{path}: {data.get('code')} {data.get('msg')}")
    return data


def num(d, *keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)):
            return v
        if isinstance(v, str):
            try:
                return float(v)
            except ValueError:
                pass
    return None


t = call(
    "/account/token",
    {"appSecret": APP_SECRET, "email": EMAIL,
     "password": hashlib.sha256(PASSWORD.encode()).hexdigest()},
    query={"appId": APP_ID},
)
token = t.get("accessToken") or t.get("access_token")
if not token:
    raise SystemExit("no token in reply, keys: " + ", ".join(t))

if not STATION_ID:
    st = call("/station/list", {"page": 1, "size": 10}, token)["stationList"][0]
    STATION_ID = str(st.get("id") or st.get("stationId"))

rt = call("/station/latest", {"stationId": int(STATION_ID)}, token)
print("station/latest:", json.dumps(rt))

measured = rt.get("lastUpdateTime")
if isinstance(measured, (int, float)) and measured < 1e11:
    measured = int(measured * 1000)

out = {
    "soc": num(rt, "batterySOC", "batterySoc"),
    "pv_w": num(rt, "generationPower"),
    "load_w": num(rt, "consumptionPower"),
    "grid_w": num(rt, "gridPower", "wirePower"),
    "batt_w": num(rt, "batteryPower"),
    "charge_w": num(rt, "chargePower"),
    "discharge_w": num(rt, "dischargePower"),
    "measured": measured,
    "updated": int(time.time() * 1000),
}



def grid_phases():
    """Per-phase grid voltage (V), current (A) and power (W) from the inverter.

    /station/latest has no phase data, so this reads /device/latest for the
    station's inverter. Key names (GridVoltageL1, GridCurrentL1, GridPowerL1 ...)
    are the ones Deye Cloud uses for 3-phase hybrids; current and power come
    from the external CT (city side) when present. Anything missing becomes
    null, and any error here leaves the rest of data.json untouched.
    """
    sn = os.environ.get("DEYE_DEVICE_SN", "").strip()
    if not sn:
        try:
            with open(SN_CACHE) as f:
                sn = f.read().strip()
        except OSError:
            pass
    if not sn:
        items = call("/station/device",
                     {"page": 1, "size": 50, "stationIds": [int(STATION_ID)]},
                     token).get("deviceListItems") or []
        inverters = [d for d in items if str(d.get("deviceType", "")).upper() == "INVERTER"]
        if not inverters:
            raise ValueError("no inverter in /station/device")
        sn = str(inverters[0]["deviceSn"])
        with open(SN_CACHE, "w") as f:
            f.write(sn)
    dev = call("/device/latest", {"deviceList": [sn]}, token).get("deviceDataList") or []
    values = {}
    for d in dev:
        for item in d.get("dataList") or []:
            if item.get("key"):
                values[item["key"]] = item.get("value")
    print("device/latest grid keys:",
          {k: v for k, v in values.items() if k.startswith(("Grid", "ExternalCT", "Meter"))})
    # Current and power: the city side first (external CT / meter at the house
    # entrance), the inverter's own grid port only when those are missing.
    city = {"a": ("ExternalCTCurrentL{n}", "ExternalCT{n}Current", "MeterCurrentL{n}"),
            "w": ("ExternalCTPowerL{n}", "ExternalCT{n}Power", "MeterPowerL{n}")}
    port = {"a": ("GridCurrentL{n}",), "w": ("GridPowerL{n}",)}
    phases, used = [], set()
    for n in ("1", "2", "3"):
        ph = {"v": num(values, "GridVoltageL" + n)}
        for f in ("a", "w"):
            v = num(values, *[k.format(n=n) for k in city[f]])
            if v is not None:
                used.add("external_ct")
            else:
                v = num(values, *[k.format(n=n) for k in port[f]])
                if v is not None:
                    used.add("grid_port")
            ph[f] = v
        phases.append(ph)
    src = used.pop() if len(used) == 1 else ("mixed" if used else None)
    return phases, src


SN_CACHE = "inverter_sn.txt"
try:
    out["grid_phases"], out["grid_phases_src"] = grid_phases()
except (Exception, SystemExit) as e:  # never fail the run because of phase data
    print("grid_phases failed:", repr(e))
    out["grid_phases"] = [{"v": None, "a": None, "w": None} for _ in range(3)]
    out["grid_phases_src"] = None

# History for the widget chart: [time ms, soc, pv W], last 24 hours.
hist = []
try:
    with open("prev.json") as f:
        hist = json.load(f).get("hist") or []
except Exception:
    pass
at = measured if isinstance(measured, int) else out["updated"]
hist = [h for h in hist if isinstance(h, list) and len(h) == 3 and at - h[0] < 24 * 3600 * 1000 and h[0] < at]
if out["soc"] is not None:
    hist.append([at, out["soc"], out["pv_w"] or 0])
out["hist"] = hist

with open("data.json", "w") as f:
    json.dump(out, f)
print(out)
