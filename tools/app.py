from datetime import datetime
import json
import os
import sqlite3
import sys
import time
from flask import Flask, g, jsonify, redirect, render_template_string, request, url_for

_HERE = os.path.dirname(os.path.abspath(__file__))
_DATA = os.environ.get("CARLINKO_DATA") or _HERE

TOTAL_BATTERY_KWH = 18.3
TOTAL_FUEL_LITERS = 60.0
VALID_TRIPS = ("A", "B", "C")

sys.path.append(_HERE)
try:
    import server
    from server import DB as SERVER_DB, live_poll
except ImportError:
    server = None
    live_poll = None
    SERVER_DB = None

app = Flask(__name__)
DATABASE = os.path.abspath(
    os.environ.get("CARLINKO_TRIPS_DB") or os.path.join(_HERE, "trips.db")
)
CARLINKO_DB = os.path.abspath(
    os.path.join(_DATA, "carlinko.db")
    if os.environ.get("CARLINKO_DATA") and os.path.exists(os.path.join(_DATA, "carlinko.db"))
    else (SERVER_DB if SERVER_DB and os.path.exists(SERVER_DB) else os.path.join(_HERE, "..", "carlinko.db"))
)
RATES_FILE = os.path.join(_HERE, "rates.json")

DEFAULT_RATES = {
    "fuel_price_per_l": 1.99,
    "elec_price_per_kwh": 0.33,
    "fuel_tank_capacity_l": 60.0,
    "battery_capacity_kwh": 18.3,
}


def load_rates():
    if os.path.exists(RATES_FILE):
        try:
            with open(RATES_FILE, "r") as f:
                return {**DEFAULT_RATES, **json.load(f)}
        except Exception as e:
            print(f"Error loading rates.json: {e}")
    return DEFAULT_RATES.copy()


def save_rates(rates):
    try:
        with open(RATES_FILE, "w") as f:
            json.dump(rates, f, indent=2)
    except Exception as e:
        print(f"Error saving rates.json: {e}")


def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE, timeout=10.0)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL;")
        db.execute("PRAGMA busy_timeout=10000;")
    return db


@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()


def init_db():
    with app.app_context():
        db = get_db()
        db.execute(
            """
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
            )
            """
        )
        try:
            db.execute("ALTER TABLE trips ADD COLUMN trip_type TEXT DEFAULT 'A'")
        except sqlite3.OperationalError:
            pass
        db.commit()


def sum_mid_trip_topups(start_time_str, end_time_dt):
    """Sum charging_logs and fuel_logs from carlinko.db across a trip's time window."""
    total_kwh_added = 0.0
    total_fuel_added = 0.0

    if not start_time_str or not os.path.exists(CARLINKO_DB):
        return total_kwh_added, total_fuel_added

    try:
        start_epoch = int(datetime.strptime(start_time_str, "%Y-%m-%d %H:%M:%S").timestamp())
        end_epoch = int(end_time_dt.timestamp())

        with sqlite3.connect(CARLINKO_DB, timeout=10.0) as log_conn:
            log_conn.execute("PRAGMA busy_timeout=10000;")
            cur = log_conn.cursor()
            tables = {
                row[0]
                for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }

            if "charging_logs" in tables:
                res = cur.execute(
                    "SELECT SUM(kwh_added) FROM charging_logs WHERE ts BETWEEN ? AND ?",
                    (start_epoch, end_epoch),
                ).fetchone()
                if res and res[0]:
                    total_kwh_added = float(res[0])

            if "fuel_logs" in tables:
                res = cur.execute(
                    "SELECT SUM(liters_added) FROM fuel_logs WHERE ts BETWEEN ? AND ?",
                    (start_epoch, end_epoch),
                ).fetchone()
                if res and res[0]:
                    total_fuel_added = float(res[0])
    except Exception as e:
        print(f"Top-up summation warning (defaulting to 0): {e}")

    return total_kwh_added, total_fuel_added


def fetch_car_telemetry(active_odos=None):
    active_odos = active_odos or {}
    empty = {
        "status": "empty_db",
        "car_status": "OFFLINE",
        "online": 0,
        "odo": 0.0,
        "battery": 0.0,
        "battery_kwh": 0.0,
        "fuel_pct": 0.0,
        "volt12": 0.0,
        "min_tyre": "--",
        "dist_a": 0.0,
        "dist_b": 0.0,
        "dist_c": 0.0,
    }
    try:
        if server and hasattr(server, "live_poll"):
            live_poll()

        if not os.path.exists(CARLINKO_DB):
            return empty

        conn = sqlite3.connect(CARLINKO_DB, timeout=5.0)
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT ts, dt, battery, fuel_pct, odo_guess, tyre_raw, online, volt12, speed
            FROM telemetry
            ORDER BY ts DESC
            LIMIT 1
            """
        )
        row = cursor.fetchone()
        conn.close()

        if not row:
            return empty

        ts, dt, battery, fuel_pct, odo_guess, tyre_raw, online_flag, volt12, speed = row
        if online_flag == 0:
            car_status = "OFFLINE"
        elif online_flag == 1:
            car_status = "ACTIVE"
        else:
            car_status = "PARKED"

        current_odo = float(odo_guess or 0.0)
        battery_pct_val = float(battery or 0.0)
        battery_kwh = round((battery_pct_val / 100.0) * TOTAL_BATTERY_KWH, 2)
        fuel_val = float(fuel_pct or 0.0)
        volt12_val = float(volt12 or 0.0)

        dists = {}
        for t in VALID_TRIPS:
            start_odo = active_odos.get(t)
            dists[f"dist_{t.lower()}"] = (
                max(0.0, current_odo - float(start_odo))
                if start_odo is not None and current_odo > 0
                else 0.0
            )

        return {
            "status": "ok",
            "car_status": car_status,
            "online": online_flag,
            "odo": current_odo,
            "battery": battery_pct_val,
            "battery_kwh": battery_kwh,
            "fuel_pct": fuel_val,
            "volt12": volt12_val,
            "min_tyre": tyre_raw if tyre_raw else "--",
            **dists,
        }
    except Exception as e:
        print(f"Telemetry fetch error: {e}")
        return {**empty, "status": "error", "min_tyre": "Error"}


def calculate_trip_cost(distance, start_bat, end_bat, start_fuel, end_fuel, rates):
    if not distance or distance <= 0:
        return 0.0, 0.0
    kwh_used = (start_bat or 0.0) - (end_bat or 0.0)
    elec_cost = kwh_used * rates["elec_price_per_kwh"]
    liters_used = max(0.0, (start_fuel or 0.0) - (end_fuel or 0.0))
    fuel_cost = liters_used * rates["fuel_price_per_l"]
    total_cost = elec_cost + fuel_cost
    return total_cost, total_cost / distance


def get_active_trips(db):
    active = {}
    for t in VALID_TRIPS:
        row = db.execute(
            "SELECT * FROM trips WHERE trip_type = ? AND status = 'ACTIVE' ORDER BY id DESC LIMIT 1",
            (t,),
        ).fetchone()
        active[t] = dict(row) if row else None
    return active


@app.route("/start/<trip_type>", methods=["POST"])
def start_trip(trip_type):
    trip_type = trip_type.upper()
    if trip_type not in ("B", "C"):
        return redirect(url_for("index", trip="A"))

    db = get_db()
    existing = db.execute(
        "SELECT id FROM trips WHERE trip_type = ? AND status = 'ACTIVE' LIMIT 1",
        (trip_type,),
    ).fetchone()
    if not existing:
        telemetry = fetch_car_telemetry()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        curr_odo = float(telemetry.get("odo") or 0.0)
        curr_bat_kwh = (float(telemetry.get("battery") or 0.0) / 100.0) * TOTAL_BATTERY_KWH
        curr_fuel_l = (float(telemetry.get("fuel_pct") or 0.0) / 100.0) * TOTAL_FUEL_LITERS
        db.execute(
            """
            INSERT INTO trips (
                trip_type, start_time, start_odo, start_battery, start_fuel, status
            ) VALUES (?, ?, ?, ?, ?, 'ACTIVE')
            """,
            (trip_type, now_str, curr_odo, curr_bat_kwh, curr_fuel_l),
        )
        db.commit()
    return redirect(url_for("index", trip=trip_type))


@app.route("/end_trip/<trip_type>", methods=["POST"])
def end_trip(trip_type):
    trip_type = trip_type.upper()
    if trip_type not in ("B", "C"):
        return redirect(url_for("index", trip="A"))

    telemetry = fetch_car_telemetry()
    db = get_db()
    active_trip = db.execute(
        "SELECT * FROM trips WHERE trip_type = ? AND status = 'ACTIVE' ORDER BY id DESC LIMIT 1",
        (trip_type,),
    ).fetchone()

    if active_trip:
        end_time_dt = datetime.now()
        end_time_str = end_time_dt.strftime("%Y-%m-%d %H:%M:%S")

        start_odo = float(active_trip["start_odo"] or 0.0)
        current_odo = float(telemetry.get("odo") or 0.0)
        end_odo = current_odo if current_odo > 0 else start_odo
        if end_odo < start_odo:
            end_odo = start_odo
        distance = end_odo - start_odo

        end_battery_kwh = (float(telemetry.get("battery") or 0.0) / 100.0) * TOTAL_BATTERY_KWH
        end_fuel_liters = (float(telemetry.get("fuel_pct") or 0.0) / 100.0) * TOTAL_FUEL_LITERS

        if distance > 1:
            total_kwh_added, total_fuel_added = sum_mid_trip_topups(
                active_trip["start_time"], end_time_dt
            )
            db.execute(
                """
                UPDATE trips
                SET end_time = ?,
                    end_odo = ?,
                    end_battery = ?,
                    end_fuel = ?,
                    distance = ?,
                    start_battery = start_battery + ?,
                    start_fuel = start_fuel + ?,
                    status = 'COMPLETED'
                WHERE id = ?
                """,
                (
                    end_time_str,
                    end_odo,
                    end_battery_kwh,
                    end_fuel_liters,
                    distance,
                    total_kwh_added,
                    total_fuel_added,
                    active_trip["id"],
                ),
            )
        else:
            db.execute(
                "DELETE FROM trips WHERE id = ? AND status = 'ACTIVE'",
                (active_trip["id"],),
            )
        db.commit()

    return redirect(url_for("index", trip=trip_type))


@app.route("/rates", methods=["POST"])
def update_rates():
    rates = load_rates()
    try:
        rates["fuel_price_per_l"] = float(request.form.get("fuel_price_per_l", rates["fuel_price_per_l"]))
        rates["elec_price_per_kwh"] = float(request.form.get("elec_price_per_kwh", rates["elec_price_per_kwh"]))
        save_rates(rates)
    except (TypeError, ValueError) as e:
        print(f"Invalid rate input: {e}")
    return redirect(url_for("index", trip=(request.args.get("trip") or "A").upper()))


@app.route("/api/telemetry_status")
def api_telemetry_status():
    db = get_db()
    active_map = get_active_trips(db)
    active_odos = {t: (active_map[t]["start_odo"] if active_map[t] else None) for t in VALID_TRIPS}
    data = fetch_car_telemetry(active_odos)
    data["trip_a_active"] = active_map["A"] is not None
    data["trip_b_active"] = active_map["B"] is not None
    data["trip_c_active"] = active_map["C"] is not None
    return jsonify(data)

@app.route("/api/efficiency-trend")
def api_efficiency_trend():
    trip_type = (request.args.get("trip") or "A").upper()
    if trip_type not in VALID_TRIPS:
        trip_type = "A"
    mode = (request.args.get("mode") or "completed").lower()
    if mode not in ("completed", "active"):
        mode = "completed"
    try:
        interval = max(60, int(request.args.get("interval") or 1800))
    except ValueError:
        interval = 1800

    rates = load_rates()
    db = get_db()
    buckets = {}

    if mode == "completed":
        rows = db.execute(
            """
            SELECT end_time, distance, start_battery, end_battery, start_fuel, end_fuel
            FROM trips
            WHERE status = 'COMPLETED' AND trip_type = ? AND end_time IS NOT NULL AND distance > 0
            ORDER BY end_time ASC
            """,
            (trip_type,),
        ).fetchall()

        for r in rows:
            try:
                ts = int(datetime.strptime(r["end_time"], "%Y-%m-%d %H:%M:%S").timestamp())
            except Exception:
                continue
            bucket = (ts // interval) * interval
            cost, _ = calculate_trip_cost(
                r["distance"],
                r["start_battery"],
                r["end_battery"],
                r["start_fuel"],
                r["end_fuel"],
                rates,
            )
            entry = buckets.setdefault(bucket, {"cost": 0.0, "dist": 0.0})
            entry["cost"] += cost
            entry["dist"] += float(r["distance"] or 0.0)
    else:
        active_trip = db.execute(
            """
            SELECT * FROM trips
            WHERE status = 'ACTIVE' AND trip_type = ?
            ORDER BY id DESC LIMIT 1
            """,
            (trip_type,),
        ).fetchone()

        if active_trip:
            now_dt = datetime.now()
            now_ts = int(now_dt.timestamp())
            telemetry = fetch_car_telemetry({trip_type: active_trip["start_odo"]})
            live_dist = float(telemetry.get(f"dist_{trip_type.lower()}") or 0.0)

            if live_dist > 0:
                end_bat_kwh = (float(telemetry.get("battery") or 0.0) / 100.0) * TOTAL_BATTERY_KWH
                end_fuel_l = (float(telemetry.get("fuel_pct") or 0.0) / 100.0) * TOTAL_FUEL_LITERS
                kwh_added, fuel_added = sum_mid_trip_topups(active_trip["start_time"], now_dt)

                adj_start_bat = float(active_trip["start_battery"] or 0.0) + kwh_added
                adj_start_fuel = float(active_trip["start_fuel"] or 0.0) + fuel_added

                cost, _ = calculate_trip_cost(
                    live_dist, adj_start_bat, end_bat_kwh, adj_start_fuel, end_fuel_l, rates
                )
                bucket = (now_ts // interval) * interval
                buckets[bucket] = {"cost": cost, "dist": live_dist}

    labels, efficiency = [], []
    for bucket in sorted(buckets.keys()):
        dist = buckets[bucket]["dist"]
        if dist > 0:
            val = round((buckets[bucket]["cost"] / dist) * 100.0, 2)
            if val > 0:
                fmt = "%m-%d" if interval >= 86400 else "%m-%d %H:%M"
                labels.append(time.strftime(fmt, time.localtime(bucket)))
                efficiency.append(val)

    return jsonify({"labels": labels, "efficiency": efficiency, "mode": mode})

@app.route("/")
def index():
    rates = load_rates()
    db = get_db()

    selected_trip = (request.args.get("trip") or "A").upper()
    if selected_trip not in ("ALL", "A", "B", "C"):
        selected_trip = "A"

    active_map = get_active_trips(db)
    active_odos = {t: (active_map[t]["start_odo"] if active_map[t] else None) for t in VALID_TRIPS}
    telemetry = fetch_car_telemetry(active_odos)

    for t in VALID_TRIPS:
        if active_map[t]:
            active_map[t]["live_dist"] = telemetry[f"dist_{t.lower()}"]

    if selected_trip == "ALL":
        rows = db.execute(
            "SELECT * FROM trips WHERE status = 'COMPLETED' ORDER BY id DESC LIMIT 25"
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM trips WHERE status = 'COMPLETED' AND trip_type = ? ORDER BY id DESC LIMIT 25",
            (selected_trip,),
        ).fetchall()

    completed_trips = []
    for r in rows:
        trip = dict(r)
        batt_used = max(0.0, (trip["start_battery"] or 0.0) - (trip["end_battery"] or 0.0))
        fuel_used = max(0.0, (trip["start_fuel"] or 0.0) - (trip["end_fuel"] or 0.0))
        total_cost, cost_per_km = calculate_trip_cost(
            trip["distance"], trip["start_battery"], trip["end_battery"], trip["start_fuel"], trip["end_fuel"], rates
        )
        completed_trips.append(
            {
                "trip": trip,
                "batt_used": batt_used,
                "fuel_used": fuel_used,
                "total_cost": total_cost,
                "cost_per_100km": cost_per_km * 100.0,
            }
        )

    initial_track = selected_trip if selected_trip in VALID_TRIPS else "A"
    return render_template_string(
        SWIPE_HTML_TEMPLATE,
        telemetry=telemetry,
        active_map=active_map,
        completed_trips=completed_trips,
        rates=rates,
        selected_trip=selected_trip,
        initial_track=initial_track,
    )


SWIPE_HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Tiggo7 Trip Tracker</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #121212; color: #e0e0e0; margin: 0; padding: 8px 10px; display: flex; justify-content: center; }
    .container { width: 100%; max-width: 500px; }
    .header-box { display: flex; align-items: center; justify-content: center; gap: 8px; margin-bottom: 6px; }
    h1 { font-size: 1.05rem; margin: 0; color: #fff; }
    .sub-status-bar { display: flex; justify-content: center; gap: 10px; background: #1e1e1e; padding: 5px 10px; border-radius: 8px; margin-bottom: 8px; font-size: 0.82rem; }
    .sub-status-bar strong { color: #4caf50; }
    .card { background: #1e1e1e; border-radius: 10px; padding: 10px 12px; margin-bottom: 8px; box-shadow: 0 3px 10px rgba(0,0,0,0.45); }
    .current-trip-card { touch-action: pan-y; user-select: none; }
    .trip-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px; }
    .nav-btn { background: transparent; border: none; color: #00b0ff; font-size: 1.35rem; cursor: pointer; padding: 2px 8px; line-height: 1; }
    .trip-title { font-size: 1.05rem; font-weight: 700; color: #00b0ff; }
    .pill-row { display: flex; justify-content: center; gap: 6px; margin-bottom: 8px; }
    .pill { border: 1px solid #444; background: #262626; color: #aaa; border-radius: 999px; padding: 3px 10px; font-size: 0.76rem; cursor: pointer; }
    .pill.active { border-color: #00b0ff; color: #fff; background: #0d3b54; }
    .metrics-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 8px; }
    .metric-box { border: 1.5px solid #00b0ff; border-radius: 8px; padding: 8px 6px; text-align: center; margin-bottom: 0; }
    .metric-value { font-size: 1.15rem; font-weight: 700; color: #fff; line-height: 1.2; }
    .metric-label { font-size: 0.68rem; color: #90a4ae; text-transform: uppercase; margin-top: 2px; }
    .btn { display: block; width: 100%; padding: 9px; border: none; border-radius: 8px; font-size: 0.92rem; font-weight: 700; color: #fff; cursor: pointer; text-decoration: none; text-align: center; box-sizing: border-box; }
    .auto-note { text-align: center; font-size: 0.78rem; color: #81c784; padding: 2px 0 0; }
    .chart-container { position: relative; height: 195px; width: 100%; overflow-x: auto; overflow-y: hidden; padding-left: 4px; box-sizing: border-box; }  
    .rates-form { display: flex; gap: 10px; margin-top: 8px; }
    .rates-field { flex: 1; }
    .rates-field label { display: block; font-size: 0.75rem; color: #aaa; margin-bottom: 3px; }
    .rates-field input { width: 100%; padding: 7px; border-radius: 6px; border: 1px solid #333; background: #2a2a2a; color: #fff; box-sizing: border-box; }
    details summary { cursor: pointer; color: #bbb; font-size: 0.9rem; }
    .history-filter { display: flex; gap: 6px; }
    .filter-link { padding: 4px 10px; border-radius: 6px; background: #2a2a2a; color: #ccc; text-decoration: none; font-size: 0.8rem; }
    .filter-link.active { background: #00b0ff; color: #111; font-weight: 700; }
    table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 0.78rem; }
    th, td { padding: 7px 3px; text-align: center; border-bottom: 1px solid #2c2c2c; }
    th { color: #888; }
    .badge { padding: 2px 6px; border-radius: 4px; font-weight: 700; color: #fff; }
    .badge-a { background: #1565c0; }
    .badge-b { background: #6a1b9a; }
    .badge-c { background: #00838f; }
    .led-indicator { width: 12px; height: 12px; border-radius: 50%; display: inline-block; }
    .led-ok { background: #2ecc71; box-shadow: 0 0 10px #2ecc71; }
    .led-empty { background: #f1c40f; box-shadow: 0 0 10px #f1c40f; }
    .led-error { background: #e74c3c; box-shadow: 0 0 10px #e74c3c; }
    .btn-start { background: #2e7d32; }
    .btn-end { background: #c62828; }
    .btn-save { background: #0288d1; margin-top: 10px; padding: 9px; font-size: 0.9rem; }
  </style>
</head>
<body>
  <div class="container">
    <div class="header-box">
      <span id="led-status" class="led-indicator led-empty" title="Checking status..."></span>
      <h1>Tiggo7 A/B/C Trip Tracker</h1>
    </div>

    <div class="sub-status-bar">
      <span>12V: <strong id="val-volt12">{{ "%.1f"|format(telemetry.volt12) }}V</strong></span>
      <span>|</span>
      <span>Tyre Min: <strong id="val-tyre">{{ telemetry.min_tyre }}</strong></span>
    </div>

    <div class="card current-trip-card" id="swipeCard">
      <div class="trip-header">
        <button type="button" class="nav-btn" onclick="stepTrack(-1)">←</button>
        <div class="trip-title" id="trackTitle">Current Trip (A)</div>
        <button type="button" class="nav-btn" onclick="stepTrack(1)">→</button>
      </div>
      <div class="pill-row">
        <button type="button" class="pill" data-track="A" onclick="setTrack('A')">A (Auto)</button>
        <button type="button" class="pill" data-track="B" onclick="setTrack('B')">B</button>
        <button type="button" class="pill" data-track="C" onclick="setTrack('C')">C</button>
      </div>
      <div id="trackBody"></div>
    </div>

    <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:8px;">
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
            <strong style="color:#00b0ff;">Efficiency Trend</strong>
            <div style="display:flex; gap:4px;">
              <button type="button" id="modeCompleted" class="pill active" onclick="setChartMode('completed')">Completed</button>
              <button type="button" id="modeActive" class="pill" onclick="setChartMode('active')">Active</button>
            </div>
          </div>
          <select id="intervalSelector" onchange="updateEfficiencyChart()" style="background:#2a2a2a;color:#fff;border:1px solid #444;border-radius:4px;padding:4px;">
            <option value="900">15 Mins</option>
            <option value="1800" selected>30 Mins</option>
            <option value="3600">60 Mins</option>
            <option value="86400">1 Day</option>
          </select>
        </div>
        <div class="chart-container">
          <canvas id="efficiencyChart"></canvas>
        </div>
    </div>

    <div class="card">
      <details style="margin-bottom: 12px;">
        <summary>Tariff & Price Settings</summary>
        <form action="{{ url_for('update_rates', trip=initial_track) }}" method="POST">
          <div class="rates-form">
            <div class="rates-field">
              <label>Fuel (RM/L)</label>
              <input type="number" step="0.01" name="fuel_price_per_l" value="{{ rates.fuel_price_per_l }}">
            </div>
            <div class="rates-field">
              <label>Elec (RM/kWh)</label>
              <input type="number" step="0.01" name="elec_price_per_kwh" value="{{ rates.elec_price_per_kwh }}">
            </div>
          </div>
          <button type="submit" class="btn btn-save">Save Rates</button>
        </form>
      </details>

      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
        <strong>Trip History</strong>
        <div class="history-filter">
          <a class="filter-link {{ 'active' if selected_trip == 'ALL' else '' }}" href="/?trip=ALL">All</a>
          <a class="filter-link {{ 'active' if selected_trip == 'A' else '' }}" href="/?trip=A">A</a>
          <a class="filter-link {{ 'active' if selected_trip == 'B' else '' }}" href="/?trip=B">B</a>
          <a class="filter-link {{ 'active' if selected_trip == 'C' else '' }}" href="/?trip=C">C</a>
        </div>
      </div>
      <table>
        <thead>
          <tr><th>Trip</th><th>End</th><th>km</th><th>kWh</th><th>L</th><th>Cost</th><th>/100km</th></tr>
        </thead>
        <tbody>
          {% for item in completed_trips %}
          <tr>
            <td><span class="badge badge-{{ item.trip.trip_type|lower }}">{{ item.trip.trip_type }}</span></td>
            <td>{{ item.trip.end_time[5:16] if item.trip.end_time else '--' }}</td>
            <td>{{ "%.0f"|format(item.trip.distance or 0) }}</td>
            <td>{{ "%.2f"|format(item.batt_used) }}</td>
            <td>{{ "%.1f"|format(item.fuel_used) }}</td>
            <td>RM {{ "%.2f"|format(item.total_cost) }}</td>
            <td>RM {{ "%.2f"|format(item.cost_per_100km) }}</td>
          </tr>
          {% endfor %}
        </tbody>
      </table>
    </div>
  </div>

  <script>
    const TRACKS = ['A', 'B', 'C'];
    let currentTrack = "{{ initial_track }}";
    const activeTrips = {{ active_map | tojson }};
    const activeFlags = {
      A: Boolean(activeTrips.A),
      B: Boolean(activeTrips.B),
      C: Boolean(activeTrips.C)
    };

    function formatElapsed(startStr) {
      if (!startStr) return '-- hr -- min';
      const diffMins = Math.max(0, Math.floor((Date.now() - new Date(startStr.replace(' ', 'T')).getTime()) / 60000));
      const days = Math.floor(diffMins / 1440);
      const hours = Math.floor((diffMins % 1440) / 60);
      const mins = diffMins % 60;
      return days > 0 ? `${days} D - ${hours} Hr` : `${hours} hr ${mins} min`;
    }

    function renderTrackCard() {
      document.getElementById('trackTitle').innerText = `Current Trip (${currentTrack})`;
      document.querySelectorAll('.pill[data-track]').forEach(p => {
          p.classList.toggle('active', p.dataset.track === currentTrack);
      });

      const trip = activeTrips[currentTrack];
      const body = document.getElementById('trackBody');
      const elapsed = trip ? formatElapsed(trip.start_time) : 'Ready';
      const dist = trip ? `${Number(trip.live_dist || 0).toFixed(0)} km` : '0 km';

      let actionHtml = '';
      if (currentTrack === 'A') {
        actionHtml = `<div class="auto-note">${trip ? 'Auto-recording in background (logger.py)' : 'Waiting for ignition (auto-start)'}</div>`;
      } else if (trip) {
        actionHtml = `<form method="POST" action="/end_trip/${currentTrack}"><button class="btn btn-end" type="submit">End Trip ${currentTrack}</button></form>`;
      } else {
        actionHtml = `<form method="POST" action="/start/${currentTrack}"><button class="btn btn-start" type="submit">Start Trip ${currentTrack}</button></form>`;
      }

      body.innerHTML = `
        <div class="metrics-grid">
          <div class="metric-box"><div class="metric-value" id="live-elapsed">${elapsed}</div><div class="metric-label">Elapsed Time</div></div>
          <div class="metric-box"><div class="metric-value" id="live-mileage">${dist}</div><div class="metric-label">Active Mileage</div></div>
        </div>
        ${actionHtml}
      `;
    }

    function setTrack(track) {
      if (!TRACKS.includes(track)) return;
      currentTrack = track;
      renderTrackCard();
      updateEfficiencyChart();
    }

    function stepTrack(delta) {
      const idx = (TRACKS.indexOf(currentTrack) + delta + TRACKS.length) % TRACKS.length;
      setTrack(TRACKS[idx]);
    }

    const swipeCard = document.getElementById('swipeCard');
    let touchStartX = 0;
    swipeCard.addEventListener('touchstart', e => { touchStartX = e.changedTouches[0].clientX; }, { passive: true });
    swipeCard.addEventListener('touchend', e => {
      const dx = e.changedTouches[0].clientX - touchStartX;
      if (Math.abs(dx) > 50) stepTrack(dx < 0 ? 1 : -1);
    }, { passive: true });

    const ctx = document.getElementById('efficiencyChart').getContext('2d');
    const yGuideLinesPlugin = {
      id: 'yGuideLines',
      afterDatasetsDraw(chart) {
        const { ctx, chartArea, scales } = chart;
        if (!chartArea || !scales.y) return;
    
        const levels = [5, 10, 15];
        ctx.save();
        ctx.setLineDash([4, 4]);
        ctx.lineWidth = 1;
        ctx.font = '10px sans-serif';
        ctx.textAlign = 'right';
        ctx.textBaseline = 'bottom';
    
        levels.forEach(val => {
          const y = scales.y.getPixelForValue(val);
          if (y < chartArea.top || y > chartArea.bottom) return;
    
          ctx.strokeStyle = val === 15 ? 'rgba(255, 112, 67, 0.55)' : 'rgba(255, 255, 255, 0.22)';
          ctx.beginPath();
          ctx.moveTo(chartArea.left, y);
          ctx.lineTo(chartArea.right, y);
          ctx.stroke();
    
          // Label near the right edge of the visible scroll container so you can read it while scrolled
          const container = chart.canvas.parentElement;
          const rightEdge = container
            ? Math.min(chartArea.right, container.scrollLeft + container.clientWidth - 6)
            : chartArea.right - 6;
          ctx.fillStyle = 'rgba(224, 224, 224, 0.65)';
          ctx.fillText(String(val), rightEdge, y - 2);
        });
    
        ctx.restore();
      }
    };
    
    const efficiencyChart = new Chart(ctx, {
      type: 'bar',
      data: {
        labels: [],
        datasets: [{
          label: 'RM / 100km',
          data: [],
          backgroundColor: 'rgba(76, 175, 80, 0.65)',
          borderColor: '#4caf50',
          borderWidth: 1
        }]
      },
      plugins: [yGuideLinesPlugin],
      options: {
        responsive: false,
        maintainAspectRatio: false,
        animation: false,
        layout: { padding: { left: 8, right: 12 } },
        plugins: { legend: { display: false } },
        scales: {
          y: {
            beginAtZero: true,
            min: 0,
            max: 15,
            ticks: { stepSize: 5 }
          },
          x: { ticks: { autoSkip: true, autoSkipPadding: 14 } }
        }
      }
    });
    
    let chartMode = 'completed';
    function setChartMode(mode) {
      chartMode = mode;
      document.getElementById('modeCompleted').classList.toggle('active', mode === 'completed');
      document.getElementById('modeActive').classList.toggle('active', mode === 'active');
      updateEfficiencyChart();
    }
    
    async function updateEfficiencyChart() {
      try {
        const interval = document.getElementById('intervalSelector').value;
        const res = await fetch(`/api/efficiency-trend?trip=${currentTrack}&interval=${interval}&mode=${chartMode}`);
        const data = await res.json();
        const labels = [];
        const values = [];
        const bgColors = [];
        const borderColors = [];
    
        (data.efficiency || []).forEach((v, i) => {
          const num = Number(v || 0);
          if (num > 0) {
            const isLive = Boolean((data.is_active || [])[i]);
            labels.push((data.labels || [])[i]);
            values.push(num);
            bgColors.push(isLive ? 'rgba(255, 179, 0, 0.75)' : 'rgba(76, 175, 80, 0.65)');
            borderColors.push(isLive ? '#ffb300' : '#4caf50');
          }
        });
        
        const container = document.querySelector('.chart-container');
        const width = Math.max(container.clientWidth, labels.length * 42);
        efficiencyChart.data.labels = labels;
        efficiencyChart.data.datasets[0].data = values;
        efficiencyChart.resize(width, 185);
        efficiencyChart.update();
        container.scrollLeft = container.scrollWidth;
      } catch (e) { console.error(e); }
    }

    async function checkTelemetryStatus() {
      try {
        const res = await fetch('/api/telemetry_status');
        if (!res.ok) return;
        const data = await res.json();
        if (data.volt12 !== undefined) document.getElementById('val-volt12').innerText = Number(data.volt12).toFixed(1) + 'V';
        if (data.min_tyre !== undefined) document.getElementById('val-tyre').innerText = data.min_tyre;

        const led = document.getElementById('led-status');
        if (led) {
          led.className = 'led-indicator';
          if (data.car_status === 'ACTIVE') led.classList.add('led-ok');
          else if (data.car_status === 'PARKED') led.classList.add('led-empty');
          else led.classList.add('led-error');
        }

        const nextFlags = {
          A: Boolean(data.trip_a_active),
          B: Boolean(data.trip_b_active),
          C: Boolean(data.trip_c_active)
        };
        const changed = TRACKS.some(t => nextFlags[t] !== activeFlags[t]);
        Object.assign(activeFlags, nextFlags);
        if (changed) {
          window.location.reload();
          return;
        }

        if (activeTrips[currentTrack]) {
          const distKey = `dist_${currentTrack.toLowerCase()}`;
          if (data[distKey] !== undefined) {
            activeTrips[currentTrack].live_dist = data[distKey];
            const el = document.getElementById('live-mileage');
            if (el) el.innerText = `${Number(data[distKey]).toFixed(0)} km`;
          }
          const tEl = document.getElementById('live-elapsed');
          if (tEl) tEl.innerText = formatElapsed(activeTrips[currentTrack].start_time);
        }
      } catch (e) {
        const led = document.getElementById('led-status');
        if (led) led.className = 'led-indicator led-error';
        console.error(e);
      }
    }

    renderTrackCard();
    updateEfficiencyChart();
    checkTelemetryStatus();
    setInterval(checkTelemetryStatus, 10000);
    setInterval(renderTrackCard, 10000);
  </script>
</body>
</html>
"""

if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=8088)
