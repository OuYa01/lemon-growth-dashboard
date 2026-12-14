"""
LemonWatch · Flask Backend (v2 — separated files)
===================================================
Serves:
  /                      → templates/index.html
  /static/style.css      → static/style.css
  /static/dashboard.js   → static/dashboard.js
  /api/data              → JSON payload
  /api/status            → health check
"""

from http.client import HTTPConnection, HTTPException
import math
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from flask import Flask, abort, jsonify, render_template, request
from flask_cors import CORS
from werkzeug.wrappers import Response as WSGIResponse

from ingestion import DEFAULT_DB, latest_snapshots, register_ingestion
import daily_contract as contract
from scope_store import readers, scope_identifier
from sync_measurements import COLUMNS, SCOPE, configuration, csv_path

# ── Base directory: always the folder where server.py lives ───────
# This makes paths work correctly no matter which directory you run
# `python server.py` from — the most common cause of "mock data" bugs.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ── Config ────────────────────────────────────────────────────────
CSV_PATH     = os.environ.get("LEMON_CSV",    os.path.join(BASE_DIR, "data", "lemon_measurements.csv"))
SQLITE_PATH  = os.environ.get("LEMON_SQLITE", os.path.join(BASE_DIR, "data", "lemon_measurements.db"))
SQLITE_TABLE = "lemon_measurements"
CONF_THRESHOLD = 0.70
# Far above the monitor capture range (up to 11 cm). Bounds the chart tick loops.
MAX_DIRECT_CHART_CM = 1000.0
MODE = os.environ.get("LEMON_MODE", "demo")
PUBLIC_READ_ONLY = os.environ.get("LEMON_PUBLIC_READ_ONLY") == "1"
PUBLIC_RESEARCH = PUBLIC_READ_ONLY and os.environ.get("LEMON_PUBLIC_RESEARCH") == "1"
PUBLICATION_FILE = (Path(os.environ["LEMON_PUBLICATION_FILE"])
                    if not PUBLIC_READ_ONLY and os.environ.get("LEMON_PUBLICATION_FILE") else None)
PUBLICATION_PATH = "/internal/published-research"
PUBLICATION_LIMIT = 8_000_000
CHART_COLUMNS = ("timestamp", "lemon_id", "diameter_cm", "confidence")
PUBLIC_PATHS = frozenset({"/", "/api/data", "/api/anomalies", "/static/dashboard.js", "/static/style.css"})


def public_routes(application):
    """Default-deny requests before dispatch, including any future Flask routes."""
    def restricted(environ, start_response):
        if environ.get("REQUEST_METHOD") not in ("GET", "HEAD") or environ.get("PATH_INFO") not in PUBLIC_PATHS:
            return WSGIResponse("Not found", status=404, mimetype="text/plain")(environ, start_response)
        return application(environ, start_response)
    return restricted
if MODE not in ("demo", "remote", "direct"):
    raise ValueError("LEMON_MODE must be demo, remote or direct")
REMOTE_SCOPE = configuration() if MODE in ("remote", "direct") else None
DIRECT_DB = Path(os.environ.get("LEMON_INGEST_DB", DEFAULT_DB))
if PUBLIC_READ_ONLY and (MODE != "direct" or
                         REMOTE_SCOPE["dataset_provenance"] != ("operator_provided" if PUBLIC_RESEARCH else "synthetic")):
    raise ValueError("Public mode requires an explicitly configured synthetic or approved research scope")
PRIVATE_DB = (Path(os.environ["LEMON_EXPERIMENT_DB"])
              if MODE == "direct" and not PUBLIC_READ_ONLY and os.environ.get("LEMON_EXPERIMENT_DB") else None)
if PRIVATE_DB is not None and PRIVATE_DB.resolve() == DIRECT_DB.resolve():
    raise ValueError("Private experiments require a separate database")
if MODE == "remote":
    CSV_PATH = csv_path(REMOTE_SCOPE)

# Flask paths also anchored to BASE_DIR so templates/static always found
app = Flask(__name__,
            template_folder=os.path.join(BASE_DIR, "templates"),
            static_folder=os.path.join(BASE_DIR, "static"))
if REMOTE_SCOPE is None:
    CORS(app, resources={r"^/(?!api/ingest$).*": {"origins": "*"}})
if PUBLIC_READ_ONLY:
    app.wsgi_app = public_routes(app.wsgi_app)
else:
    register_ingestion(app)


def permitted_experiments():
    if PRIVATE_DB is None:
        return {}
    try:
        # Only the loopback reverse proxy is trusted to assert a reader login.
        login = request.headers.get("Tailscale-User-Login") if request.remote_addr in ("127.0.0.1", "::1") else None
        return readers(PRIVATE_DB, login)
    except (OSError, ValueError, sqlite3.Error):
        abort(503, description="Private experiment selection unavailable.")


def selected_dataset(options=None):
    selections = request.args.getlist("scope")
    if not selections:
        return REMOTE_SCOPE, DIRECT_DB
    if PRIVATE_DB is None or len(selections) != 1:
        abort(404)
    key = selections[0]
    if not key:
        return REMOTE_SCOPE, DIRECT_DB
    if options is None:
        options = permitted_experiments()
    if key not in options:
        abort(404)
    return options[key], PRIVATE_DB


@app.after_request
def protect_private_responses(response):
    if MODE == "direct" and (not PUBLIC_READ_ONLY or PUBLIC_RESEARCH):
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


# ── Data loading ──────────────────────────────────────────────────
@app.get(PUBLICATION_PATH)
def published_research():
    # This endpoint has one administrator-approved scope and accepts no visitor input.
    if (PUBLICATION_FILE is None or PRIVATE_DB is None or request.remote_addr != "127.0.0.1"
            or request.host != "127.0.0.1:8787" or request.query_string):
        abort(404)
    try:
        with PUBLICATION_FILE.open("rb") as approval:
            raw = approval.read(4097)
        if len(raw) > 4096:
            raise ValueError("Publication approval is too large")
        scope = contract.loads(raw)
        if scope["dataset_provenance"] != "operator_provided" or scope_identifier(scope) not in readers(
                PRIVATE_DB, include_all=True):
            raise ValueError("Publication scope is not registered research")
        snapshots = latest_snapshots(PRIVATE_DB, scope)
    except FileNotFoundError:
        abort(404)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RecursionError):
        abort(503, description="Published research is unavailable.")
    rows = [[batch["date"], item["fruit_id"], item["diameter_cm"], item["model_confidence"]]
            for batch in snapshots for item in batch["measurements"]
            if item["model_confidence"] >= CONF_THRESHOLD]
    if any(row[2] > MAX_DIRECT_CHART_CM for row in rows):
        abort(503, description="Published research is unavailable.")
    return jsonify(scope=scope, rows=rows)


def publication_rows(scope):
    # Fixed localhost destination, with no redirects, proxy settings, request headers or query forwarding.
    connection = HTTPConnection("127.0.0.1", 8787, timeout=8)
    try:
        connection.request("GET", PUBLICATION_PATH)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Publication unavailable")
        body = response.read(PUBLICATION_LIMIT + 1)
        if len(body) > PUBLICATION_LIMIT:
            raise ValueError("Publication too large")
        publication = contract.loads(body)
        contract.fields(publication, {"scope", "rows"})
        if publication["scope"] != scope or not isinstance(publication["rows"], list):
            raise ValueError("Publication scope mismatch")
        for day, fruit, diameter, confidence in publication["rows"]:
            contract.day(day)
            contract.integer(fruit)
            contract.number(diameter, maximum=MAX_DIRECT_CHART_CM, positive=True)
            contract.number(confidence, minimum=CONF_THRESHOLD, maximum=1)
        return publication["rows"]
    except (OSError, HTTPException, ValueError, TypeError, RecursionError):
        abort(503, description="Published research is unavailable.")
    finally:
        connection.close()


def load_raw(scope, database) -> tuple[pd.DataFrame, str]:
    if PUBLIC_RESEARCH:
        return pd.DataFrame(publication_rows(scope), columns=CHART_COLUMNS), "Published research: " + " / ".join(scope.values())
    if MODE == "direct":
        try:
            snapshots = latest_snapshots(database, scope, synthetic_only=PUBLIC_READ_ONLY)
        except (OSError, ValueError, sqlite3.Error):
            abort(503, description="Direct measurements unavailable. Check the ingestion database.")
        rows = [
            (batch["date"], entry["fruit_id"], entry["diameter_cm"], entry["model_confidence"],
             *(batch[key] for key in SCOPE), batch["timezone"], batch["batch_id"], batch["revision"])
            for batch in snapshots
            for entry in batch["measurements"]
        ]
        if any(row[2] > MAX_DIRECT_CHART_CM for row in rows):
            abort(503, description="A stored diameter exceeds the direct dashboard display range.")
        return pd.DataFrame(rows, columns=COLUMNS), "Direct daily summaries: " + " / ".join(scope.values())
    if REMOTE_SCOPE is not None:
        try:
            df = pd.read_csv(CSV_PATH, parse_dates=["timestamp"], dtype={key: str for key in SCOPE},
                             keep_default_na=False)
            if set(df.columns) != set(COLUMNS) or any(
                    not df[key].eq(value).all() for key, value in REMOTE_SCOPE.items()):
                raise ValueError("Invalid synchronized CSV or scope")
        except (OSError, ValueError):
            abort(503, description="Synchronized measurements unavailable. Run sync_measurements.py.")
        return df, "Sheets daily summaries: " + " / ".join(REMOTE_SCOPE.values())
    if os.path.exists(CSV_PATH):
        df = pd.read_csv(CSV_PATH, parse_dates=["timestamp"])
        return df, "demo CSV" if CSV_PATH == os.path.join(BASE_DIR, "data", "lemon_measurements.csv") else f"csv:{CSV_PATH}"
    if os.path.exists(SQLITE_PATH):
        con = sqlite3.connect(SQLITE_PATH)
        df  = pd.read_sql(f"SELECT * FROM {SQLITE_TABLE}", con, parse_dates=["timestamp"])
        con.close()
        return df, f"sqlite:{SQLITE_PATH}"
    return generate_mock(), "mock"


def process(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    if MODE == "direct":
        # The v3 contract validates ISO dates, including dates outside pandas' nanosecond range.
        df["date"] = df["timestamp"]
    else:
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df["date"] = df["timestamp"].dt.strftime("%Y-%m-%d")
    df = df[df["confidence"] >= CONF_THRESHOLD]
    return df


def build_payload(df: pd.DataFrame) -> dict:
    if df.empty:
        return {"fleet_daily": [], "lemon_daily": {}, "latest_dist": [], "lemon_ids": [],
                "summary": {"measurements": 0, "latest_date": None}}
    fleet = (
        df.groupby("date")["diameter_cm"]
        .agg(median=lambda x: float(np.median(x)),
             q25   =lambda x: float(np.quantile(x, 0.25)),
             q75   =lambda x: float(np.quantile(x, 0.75)))
        .reset_index()
    )
    counts = df.groupby("date")["lemon_id"].nunique().rename("count").reset_index()
    fleet  = fleet.merge(counts, on="date").sort_values("date")

    lemon_daily_raw = (
        df.groupby(["lemon_id", "date"])["diameter_cm"]
        .median().reset_index()
    )
    lemon_daily_raw.columns = ["lemon_id", "date", "median"]
    lemon_daily_raw["median"] = lemon_daily_raw["median"].round(3)

    lemon_daily = {}
    for lid, grp in lemon_daily_raw.groupby("lemon_id"):
        lemon_daily[int(lid)] = grp[["date","median"]].sort_values("date").to_dict(orient="records")

    latest_date = df["date"].max()
    latest_dist = df[df["date"] == latest_date]["diameter_cm"].round(3).tolist()
    lemon_ids   = sorted(df["lemon_id"].unique().tolist())

    last  = fleet.iloc[-1]
    prev  = fleet.iloc[-2] if len(fleet) > 1 else last
    summary = {
        "lemons_today":    int(last["count"]),
        "lemons_delta":    int(last["count"] - prev["count"]),
        "median_diameter": round(float(last["median"]), 2),
        "diameter_delta":  round(float(last["median"] - prev["median"]), 2),
        "days_monitored":  int(df["date"].nunique()),
        "date_range":      f"{df['date'].min()} → {df['date'].max()}",
        "avg_confidence":  round(float(df["confidence"].mean()), 3),
        "measurements":    int(len(df)),
        "latest_date":     latest_date,
    }
    return {
        "fleet_daily": fleet.to_dict(orient="records"),
        "lemon_daily": lemon_daily,
        "latest_dist": latest_dist,
        "lemon_ids":   [int(x) for x in lemon_ids],
        "summary":     summary,
    }


def generate_mock(n_lemons=20, n_days=50, seed=42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    start = datetime(2024, 3, 1)
    rows  = []
    for lid in range(1, n_lemons + 1):
        offset   = rng.uniform(0, 12)
        max_diam = rng.uniform(5.5, 8.2)
        k        = rng.uniform(0.12, 0.20)
        for day in range(n_days):
            for _ in range(rng.integers(2, 5)):
                hour   = rng.integers(6, 20)
                minute = int(rng.choice([0, 30]))
                ts     = start + timedelta(days=int(day), hours=int(hour), minutes=minute)
                t      = max(0.0, day - offset)
                diam   = max_diam / (1 + np.exp(-k * (t - 16)))
                diam  += rng.normal(0, 0.12)
                conf   = float(rng.beta(8, 2)) * 0.3 + 0.7
                if rng.random() < 0.08:
                    conf = float(rng.uniform(0.3, 0.69))
                rows.append({
                    "timestamp":   ts.isoformat(),
                    "lemon_id":    lid,
                    "diameter_cm": round(float(max(0.5, diam)), 3),
                    "confidence":  round(float(conf), 3),
                })
    return pd.DataFrame(rows)


# ── Routes ────────────────────────────────────────────────────────
@app.route("/")
def index():
    # Flask looks in templates/index.html automatically
    options = permitted_experiments()
    selected_dataset(options)
    return render_template("index.html", experiments=options, selection=request.args.get("scope", ""),
                           default_scope=REMOTE_SCOPE, public_research=PUBLIC_RESEARCH)


@app.route("/api/data")
def api_data():
    scope, database = selected_dataset()
    raw, source = load_raw(scope, database)
    df          = process(raw)
    payload     = build_payload(df)
    payload["_meta"] = {
        "source":    source,
        "generated": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "rows_raw":  len(raw),
        "rows_kept": len(df),
        "filtered":  len(raw) - len(df),
        "scope": scope,
        "demo": source in ("mock", "demo CSV") or (scope is not None and
                scope["dataset_provenance"] in ("synthetic", "demonstration")),
    }
    return jsonify(payload)


@app.route("/api/download")
def api_download():
    """Return the raw (post-filter) data as a downloadable CSV."""
    from flask import Response
    scope, database = selected_dataset()
    raw, source = load_raw(scope, database)
    df          = process(raw)
    columns = ["timestamp", "lemon_id", "diameter_cm", "confidence", "date"]
    if scope is not None:
        columns.extend([*SCOPE, "timezone", "batch_id", "revision"])
    csv_str = df[columns].to_csv(index=False)
    return Response(
        csv_str,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=lemon_measurements_export.csv"}
    )


@app.route("/api/anomalies")
def api_anomalies():
    """
    Detect per-lemon anomalies: days where diameter change vs prior day
    exceeds threshold (default ±1.5 cm, configurable via ?threshold=X).
    Returns list of {lemon_id, date, diameter, prev_diameter, delta, type}.
    """
    from flask import request as freq
    try:
        threshold = float(freq.args.get("threshold", 1.5))
        if not math.isfinite(threshold) or threshold <= 0:
            raise ValueError
    except ValueError:
        return jsonify({"error": "threshold must be a finite positive diameter change in cm"}), 400
    scope, database = selected_dataset()
    raw, _  = load_raw(scope, database)
    df      = process(raw)

    # Daily median per lemon
    daily = (
        df.groupby(["lemon_id","date"])["diameter_cm"]
        .median().reset_index()
        .rename(columns={"diameter_cm":"median"})
        .sort_values(["lemon_id","date"])
    )

    anomalies = []
    for lid, grp in daily.groupby("lemon_id"):
        grp = grp.reset_index(drop=True)
        for i in range(1, len(grp)):
            delta = grp.loc[i,"median"] - grp.loc[i-1,"median"]
            if abs(delta) >= threshold:
                anomalies.append({
                    "lemon_id":      int(lid),
                    "date":          grp.loc[i,"date"],
                    "diameter":      round(float(grp.loc[i,"median"]),3),
                    "prev_diameter": round(float(grp.loc[i-1,"median"]),3),
                    "delta":         round(float(delta),3),
                    "type":          "drop" if delta < 0 else "spike",
                })

    return jsonify({
        "anomalies": sorted(anomalies, key=lambda x: abs(x["delta"]), reverse=True),
        "threshold": threshold,
        "total":     len(anomalies),
    })


@app.route("/api/status")
def api_status():
    scope, database = selected_dataset()
    raw, source = load_raw(scope, database)
    df          = process(raw)
    return jsonify({
        "ok":          True,
        "source":      source,
        "latest_date": df["date"].max() if not df.empty else None,
        "total_rows":  len(df),
        "server_time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    })


# ── Entry point ───────────────────────────────────────────────────
if __name__ == "__main__":
    print("\n  🍋  LemonWatch Backend")
    print("  ─────────────────────────────────────")
    print(f"  Base dir    : {BASE_DIR}")
    print(f"  CSV path    : {CSV_PATH}")
    print(f"  CSV found   : {os.path.exists(CSV_PATH)}")
    print(f"  SQLite path : {SQLITE_PATH}")
    print(f"  Dashboard   : http://localhost:5000")
    print(f"  Data API    : http://localhost:5000/api/data")
    print(f"  Status      : http://localhost:5000/api/status")
    print("  ─────────────────────────────────────\n")
    if MODE == "direct":
        print(f"  Direct SQLite: {DIRECT_DB}")
    elif not os.path.exists(CSV_PATH):
        print("  CSV unavailable. Run sync_measurements.py." if REMOTE_SCOPE is not None
              else "  CSV unavailable. Demo fallback can be used.")
        print(f"     Expected file at: {CSV_PATH}\n")
    app.run(host="127.0.0.1", debug=False, port=8788 if PUBLIC_READ_ONLY else 5000)