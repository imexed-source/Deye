import hashlib, json, os, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

BASE = os.environ.get("SOLARMAN_BASE", "https://globalapi.solarmanpv.com")
APP_ID = os.environ["SOLARMAN_APP_ID"]
APP_SECRET = os.environ["SOLARMAN_APP_SECRET"]
EMAIL = os.environ["SOLARMAN_EMAIL"]
PASSWORD = os.environ["SOLARMAN_PASSWORD"]
STATION_ID = os.environ.get("SOLARMAN_STATION_ID", "").strip()
TZ = timezone(timedelta(hours=2))


def call(path, body, token=None, query=None):
    url = BASE + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, json.dumps(body).encode(), headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def num(d, *keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)):
            return v
    return None


token = call(
    "/account/v1.0/token",
    {"appSecret": APP_SECRET, "email": EMAIL,
     "password": hashlib.sha256(PASSWORD.encode()).hexdigest()},
    query={"appId": APP_ID, "language": "en"},
)["access_token"]

if not STATION_ID:
    st = call("/station/v1.0/list", {"pageNum": 1, "pageSize": 10}, token)
    STATION_ID = str(st["stationList"][0]["id"])

rt = call("/station/v1.0/realTime", {"stationId": int(STATION_ID)}, token)

day_kwh = None
try:
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    h = call("/station/v1.0/history",
             {"stationId": int(STATION_ID), "timeType": 2,
              "startTime": today, "endTime": today}, token)
    items = h.get("stationDataItems") or []
    if items:
        day_kwh = num(items[0], "generationValue")
except Exception as e:
    print("day total skipped:", e)

out = {
    "soc": num(rt, "batterySoc"),
    "pv_w": num(rt, "generationPower"),
    "load_w": num(rt, "usePower"),
    "grid_w": num(rt, "wirePower"),
    "batt_w": num(rt, "batteryPower"),
    "day_kwh": day_kwh,
    "updated": int(time.time() * 1000),
}
with open("data.json", "w") as f:
    json.dump(out, f)
print(out)
