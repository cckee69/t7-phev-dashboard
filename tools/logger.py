"""CarLinko telemetry logger.
Polls the realtime WebSocket (token auth, no signing) and records each frame to SQLite.
Stores clean telemetry columns directly into carlinko.db (no raw blob hex parsing needed in Flask).

Usage:
  python logger.py            # single poll
  python logger.py --loop 600 # poll every 600s forever (Ctrl-C to stop)
  python logger.py --adaptive # fast when awake, slow when parked
"""
import argparse
import json
import os
import socket
import sqlite3
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import websocket  # websocket-client

# Force IPv4: some hosts resolve an AAAA record and hang on the WS handshake.
_orig_gai = socket.getaddrinfo
def _gai_v4(host, port, family=0, *a, **k):
    res = _orig_gai(host, port, socket.AF_INET, *a, **k)
    return res or _orig_gai(host, port, family, *a, **k)
socket.getaddrinfo = _gai_v4

_HERE = os.path.dirname(os.path.abspath(__file__))
_DATA = os.environ.get("CARLINKO_DATA") or _HERE
def _cfg():
    try:
        return json.load(open(os.path.join(_DATA, "creds.json")))
    except Exception:
        return {}
_C = _cfg()
WS_URL = f"ws://wss-cqr-{_C.get('region','sea')}.hzhjcl.com:4002/"
_TOKEN_FILE = os.path.join(_DATA, "token.txt")
TOKEN = open(_TOKEN_FILE).read().strip() if os.path.exists(_TOKEN_FILE) else ""
VEHICLE = str(_C.get("vehicle_id") or "")
SN = _C.get("device_sn") or ""

DB = (
    os.path.join(_DATA, "carlinko.db")
    if os.environ.get("CARLINKO_DATA")
    else os.path.abspath(os.path.join(_HERE, "..", "carlinko.db"))
)
TRIPS_DB = os.path.abspath(
    os.environ.get("CARLINKO_TRIPS_DB") or os.path.join(_HERE, "trips.db")
)

TOTAL_BATTERY_KWH = 18.3
TOTAL_FUEL_LITERS = 60.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS telemetry (
    ts        INTEGER PRIMARY KEY,
    dt        TEXT,
    battery   INTEGER,
    fuel_pct  INTEGER,
    odo_guess INTEGER,
    tyre_raw  TEXT,
    online    INTEGER,
    volt12    REAL,
    speed     REAL
);

CREATE TABLE IF NOT EXISTS charging_logs (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        INTEGER,
    kwh_added REAL
);

CREATE TABLE IF NOT EXISTS fuel_logs (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        INTEGER,
    liters_added REAL
);
"""

TRIPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS trips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_type TEXT DEFAULT 'A',
    start_time TEXT,
    end_time TEXT,
    start_odo REAL,
    end_odo REAL,
    start_battery REAL,
    end_battery REAL,
    start_fuel REAL,
    end_fuel REAL,
    distance REAL,
    status TEXT
);
"""


def _configure_sqlite(conn):
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=10000;")


def _trips_conn():
    conn = sqlite3.connect(TRIPS_DB, timeout=10.0)
    conn.row_factory = sqlite3.Row
    _configure_sqlite(conn)
    conn.executescript(TRIPS_SCHEMA)
    return conn


def sync_trip_a_from_logger(online_flag, d, now_str):
    """State-based background Trip A sync (logger.py is single source of truth)."""
    if online_flag is None:
        return
    try:
        curr_online = int(online_flag)
    except (TypeError, ValueError):
        return

    curr_odo = float(d.get("odo_guess") or 0.0)
    curr_bat_kwh = (float(d.get("battery") or 0.0) / 100.0) * TOTAL_BATTERY_KWH
    curr_fuel_l = (float(d.get("fuel_pct") or 0.0) / 100.0) * TOTAL_FUEL_LITERS

    try:
        with _trips_conn() as tconn:
            active_a = tconn.execute(
                """
                SELECT * FROM trips
                WHERE trip_type = 'A' AND status = 'ACTIVE'
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()

            if curr_online in (1, 2) and not active_a:
                recent = tconn.execute(
                    """
                    SELECT id FROM trips
                    WHERE trip_type = 'A'
                      AND (
                        status = 'ACTIVE'
                        OR datetime(start_time) >= datetime('now', 'localtime', '-120 seconds')
                        OR datetime(end_time) >= datetime('now', 'localtime', '-120 seconds')
                      )
                    ORDER BY id DESC LIMIT 1
                    """
                ).fetchone()
                if not recent:
                    tconn.execute(
                        """
                        INSERT INTO trips (
                            trip_type, start_time, start_odo, start_battery, start_fuel, status
                        ) VALUES ('A', ?, ?, ?, ?, 'ACTIVE')
                        """,
                        (now_str, curr_odo, curr_bat_kwh, curr_fuel_l),
                    )
                    tconn.commit()
                    print(f"[TripA] Auto-START at {now_str} (odo={curr_odo}, online={curr_online})")

            elif curr_online == 0 and active_a:
                start_odo = float(active_a["start_odo"] or curr_odo)
                distance = max(0.0, curr_odo - start_odo) if curr_odo > 0 else 0.0
                tconn.execute(
                    """
                    UPDATE trips
                    SET end_time = ?, end_odo = ?, end_battery = ?, end_fuel = ?, distance = ?, status = 'COMPLETED'
                    WHERE id = ?
                    """,
                    (now_str, curr_odo, curr_bat_kwh, curr_fuel_l, distance, active_a["id"]),
                )
                tconn.commit()
                print(f"[TripA] Auto-END at {now_str} (id={active_a['id']}, dist={distance:.1f}km)")
    except Exception as e:
        print(f"[TripA] sync error: {e}")


def evaluate_tyre_status(decoded):
    """Evaluate tyre pressures and compute delta drops against the group average."""
    tyre_vals = [
        v for k, v in decoded.items()
        if ("tyre" in k.lower() or "tire" in k.lower() or k.endswith("_pressure"))
        and isinstance(v, (int, float))
    ]
    if tyre_vals and len(tyre_vals) >= 2:
        min_tyre = min(tyre_vals)
        others = [v for v in tyre_vals if v != min_tyre]
        if others:
            avg_others = sum(others) / len(others)
            if avg_others > 0:
                delta_pct = (avg_others - min_tyre) / avg_others * 100
                if delta_pct > 30:
                    return f"ALERT ({int(min_tyre)} - {int(delta_pct)}%)"
                if delta_pct > 10:
                    return f"Warning ({int(min_tyre)} - {int(delta_pct)}%)"
                return f"OK ({int(min_tyre * 1.7826)})"
        return f"OK ({int(min_tyre * 1.7826)})"
    if tyre_vals:
        return f"OK ({int(tyre_vals[0])})"
    return "--"


def decode(hexstr):
    b = bytes.fromhex(hexstr)
    d = {"raw": hexstr}
    if len(b) > 30:
        d["battery"] = b[28]
        d["range_km"] = int.from_bytes(b[29:31], "big")
        d["odo_guess"] = int.from_bytes(b[18:21], "big")
        d["unlocked"] = b[3] != 0
        d["speed"] = int.from_bytes(b[14:16], "big") / 16.0
        d["volt12"] = int.from_bytes(b[12:14], "big") / 100.0
    if len(b) >= 22:
        d["fuel_pct"] = b[21]
        d["hv_state"] = b[5]
    if len(b) >= 48:
        fl, fr, rl, rr = b[44], b[45], b[46], b[47]
        tyre_vals = [val for val in (fl, fr, rl, rr) if val != 0xFF]
        if tyre_vals:
            d["fl_pressure"] = fl if fl != 0xFF else 0
            d["fr_pressure"] = fr if fr != 0xFF else 0
            d["rl_pressure"] = rl if rl != 0xFF else 0
            d["rr_pressure"] = rr if rr != 0xFF else 0
            d["tyre_raw"] = evaluate_tyre_status(d)
        else:
            d["tyre_raw"] = "--"
    else:
        d["tyre_raw"] = "--"
    return d


def connect(attempts=3):
    last = None
    for i in range(attempts):
        try:
            return websocket.create_connection(
                WS_URL, timeout=20, suppress_origin=True,
                header=["User-Agent: Dart/3.10 (dart:io)"]
            )
        except Exception as e:
            last = e
            time.sleep(2 + i * 2)
    raise last


def reload_config():
    global TOKEN, VEHICLE, SN, WS_URL, _C
    _C = _cfg()
    VEHICLE = str(_C.get("vehicle_id") or "") or VEHICLE
    SN = _C.get("device_sn") or SN
    WS_URL = f"ws://wss-cqr-{_C.get('region','sea')}.hzhjcl.com:4002/"
    if os.path.exists(_TOKEN_FILE):
        TOKEN = open(_TOKEN_FILE).read().strip() or TOKEN


def check_parking_deltas(conn, d, ts):
    cursor = conn.cursor()
    cursor.execute("SELECT battery FROM telemetry WHERE battery IS NOT NULL ORDER BY ts DESC LIMIT 1;")
    last_bat_row = cursor.fetchone()
    last_battery = last_bat_row[0] if last_bat_row else None

    cursor.execute("SELECT fuel_pct FROM telemetry WHERE fuel_pct IS NOT NULL ORDER BY ts DESC LIMIT 1;")
    last_fuel_row = cursor.fetchone()
    last_fuel = last_fuel_row[0] if last_fuel_row else None

    curr_battery = d.get("battery")
    curr_fuel = d.get("fuel_pct")
    event_detected = False

    if last_battery is not None and curr_battery is not None:
        bat_diff = curr_battery - last_battery
        if bat_diff > 0:
            est_kwh = bat_diff * 0.183
            cursor.execute("INSERT INTO charging_logs (ts, kwh_added) VALUES (?, ?);", (ts, est_kwh))
            print(f"[Auto-Log] Charging detected: +{bat_diff}% battery jump (Est. {est_kwh:.2f} kWh)")
            event_detected = True

    if last_fuel is not None and curr_fuel is not None:
        fuel_diff = curr_fuel - last_fuel
        if fuel_diff > 1:
            est_liters = fuel_diff * 0.6
            cursor.execute("INSERT INTO fuel_logs (ts, liters_added) VALUES (?, ?);", (ts, est_liters))
            print(f"[Auto-Log] Refuel detected: +{fuel_diff}% fuel jump (Est. {est_liters:.1f} Liters)")
            event_detected = True

    conn.commit()
    return event_detected


prev_online_flag = None
consecutive_zero_speed = 0


def poll_once(conn, _retried=False):
    global TOKEN, consecutive_zero_speed, prev_online_flag
    if not _retried:
        reload_config()
        conn.executescript(SCHEMA)
    ws = connect()
    try:
        ws.send(json.dumps({"action": 1, "data": {"token": TOKEN, "vehicleId": VEHICLE}}))
        login = json.loads(ws.recv())
        if login.get("code") != "0000":
            try:
                ws.close()
            except Exception:
                pass
            if not _retried:
                print(f"token invalid ({login.get('code')}); self-logging in...")
                try:
                    import auth
                    TOKEN = auth.login()
                    print("got fresh token, retrying poll")
                    return poll_once(conn, _retried=True)
                except Exception as e:
                    print("self-login FAILED:", e)
                    return None
            print("LOGIN FAILED after refresh:", login)
            return None
        ws.send(json.dumps({"action": 6}))
        ws.send(json.dumps({"action": 0, "data": {"sn": SN}}))
        blob = None
        ws.settimeout(8)
        t_end = time.time() + 10
        while time.time() < t_end:
            try:
                j = json.loads(ws.recv())
            except Exception:
                break
            if j.get("action") == 6 and isinstance(j.get("data"), str):
                blob = j["data"]
                break
    finally:
        ws.close()

    ts = int(time.time())
    dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    if blob:
        d = decode(blob)
        speed = d.get("speed", 0.0) or 0.0
        unlocked = d.get("unlocked", False)
        hv = d.get("hv_state", 0)
        is_topped_up = check_parking_deltas(conn, d, ts)

        if speed > 0.0:
            consecutive_zero_speed = 0
            online_flag = 1
            conn.execute(
                "INSERT OR REPLACE INTO telemetry VALUES (?,?,?,?,?,?,?,?,?)",
                (ts, dt, d.get("battery"), d.get("fuel_pct"), d.get("odo_guess"),
                 d.get("tyre_raw"), online_flag, d.get("volt12", 0.0), speed),
            )
            conn.commit()
            sync_trip_a_from_logger(online_flag, d, dt)
            print(
                f"{dt}  battery={d.get('battery')}%  fuel={d.get('fuel_pct')}%  "
                f"range={d.get('range_km')}km  odo?={d.get('odo_guess')}  spd={speed}  "
                f"tyre={d.get('tyre_raw')}  unl={unlocked}  hv_state={hv}"
            )
        else:
            if hv < 2:
                consecutive_zero_speed += 1
                online_flag = 0
            else:
                online_flag = 2
                consecutive_zero_speed = 0

            state_changed = (prev_online_flag is not None and online_flag != prev_online_flag)
            if state_changed or hv != 0 or consecutive_zero_speed <= 1 or is_topped_up:
                conn.execute(
                    "INSERT OR REPLACE INTO telemetry VALUES (?,?,?,?,?,?,?,?,?)",
                    (ts, dt, d.get("battery"), d.get("fuel_pct"), d.get("odo_guess"),
                     d.get("tyre_raw"), online_flag, d.get("volt12", 0.0), speed),
                )
                conn.commit()
                print(
                    f"{dt} Parking/State write (online={online_flag}): No={consecutive_zero_speed}X "
                    f"battery={d.get('battery')}%  spd={speed} hv_state={hv}"
                )
            else:
                print(f"{dt} Power OFF state: — skipping write. hv_state={hv}")

            sync_trip_a_from_logger(online_flag, d, dt)

        prev_online_flag = online_flag
        return d

    return None


ACTIVE = int(_C.get("poll_active") or 15)
PARK = int(_C.get("poll_parked") or 30)
OFFLINE_SLOW = int(_C.get("poll_offline") or 900)
HOLD = 600
OFFLINE_AFTER = 3


def adaptive_loop(conn):
    print(f"adaptive logging to {os.path.abspath(DB)} (trips: {os.path.abspath(TRIPS_DB)})")
    miss = 0
    while True:
        try:
            st = poll_once(conn)
            conn.commit()
        except Exception as e:
            print("poll error:", repr(e))
            st = None

        if st:
            miss = 0
            speed = st.get("speed", 0.0) or 0.0
            delay = ACTIVE if speed > 0.0 else PARK
        else:
            miss += 1
            delay = OFFLINE_SLOW if miss >= OFFLINE_AFTER else PARK

        time.sleep(delay)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", type=int, default=0, help="fixed seconds between polls; 0 = single")
    ap.add_argument("--adaptive", action="store_true", help="fast when awake, slow when parked")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=10.0)
    _configure_sqlite(conn)
    conn.executescript(SCHEMA)

    if args.adaptive:
        adaptive_loop(conn)
    elif args.loop <= 0:
        poll_once(conn)
        conn.commit()
    else:
        print(f"logging every {args.loop}s to {os.path.abspath(DB)}  (Ctrl-C to stop)")
        while True:
            try:
                poll_once(conn)
                conn.commit()
            except Exception as e:
                print("poll error:", repr(e))
            time.sleep(args.loop)


if __name__ == "__main__":
    main()
