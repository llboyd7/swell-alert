#!/usr/bin/env python3
"""
Swell Alert v2 — Wrightsville Beach, NC
Three-tier warning system with multi-day projection, direction tracking,
observation logging, and a surf-quality feedback loop.

TIERS (most to least lead time):
  🔭 OUTLOOK   3–7 days out  — Open-Meteo marine model shows a swell day coming
  📡 INCOMING  24–48h out    — projected swell is now inside two days
  🌊/🔥 LIVE   0–18h         — NDBC buoys confirm long-period energy in the water

Every run also appends a row to observations.csv (swell + wind history),
and every alert email links to a pre-filled GitHub issue for rating the
session afterward — ratings land in sessions.csv for calibration.
"""

import csv
import json
import math
import os
import re
import smtplib
import sys
import urllib.request
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText

# ─────────────────────────── CONFIG ────────────────────────────
# Wrightsville Beach nearshore point for the forecast model
LAT, LON = 34.20, -77.79

OFFSHORE_BUOY = "41013"   # Frying Pan Shoals
NEARSHORE_BUOY = "41110"  # Masonboro Inlet
WIND_STATION = "JMPN7"    # Johnnie Mercer's Pier

# Live "GO" alert — the ONE email type. Fires when the buoy shows genuinely
# rideable energy, judged on estimated BEACH-FACE height (long-period swell
# shoals up ~2x offshore), not the raw offshore number. A 1.6ft @ 14s pulse
# breaks chest-high (buds scored Masonboro 9/23 off exactly that).
LIVE_MIN_PERIOD = 9.0       # organized/groundswell period floor to bother
LIVE_MIN_FACE_FT = 2.5      # estimated beach face (waist+) to send a GO
LIVE_FIRE_FACE_FT = 5.0     # head-high+ face = 🔥 emphasis (else 🏄)
LIVE_MAX_WIND_KT = 18.0     # strong CROSS-shore above this = too bumpy (offshore is fine)
LIVE_GALE_KT = 28.0         # even offshore, above this you can't paddle out
LIVE_SIZE_UP_FT = 4.0       # nearshore 41110 >= this = a lower "SIZE UP (windy/rough)" flag
#   ^ big-but-junky days (10/06, 10/11 were C-/D+ with head-high sets) are worth a
#     heads-up, clearly labeled "size up but windy" — NOT the clean "IT'S ON".
SIZE_UP_MIN_DPD = 6.0       # ...but DON'T even cry "size up" when it's pure wind slop:
#   nearshore DPD < 6s OR a VERY_STEEP sea = chop, not head-high sets. 11/17 1:26pm was
#   4.3ft @ DPD 5s VERY_STEEP (junk) and still tripped SIZE-UP — this floor kills that.
SHELTER_RATIO_MIN = 0.50    # a jetty-sheltered spot can rescue a BORDERLINE offshore
#   sea (0.50–0.55 clean ratio) into a clean GO — 10/20 was 0.54 and Mase barrelled —
#   but NOT a genuinely filthy one (9/25 was 0.37, and 11/17 4am was 0.48 — junk by sunrise).
NEARSHORE_CLEAN_DPD = 8.5   # if the NEARSHORE buoy's dominant period >= this, the swell
#   is running the show at the beach = clean (10/26 A- had DPD 10s, 10/27 B+ had 11s;
#   junk days 9/25/10/06 had DPD 5-6s). A direct "clean vs chop" read at the sandbars.
#   ^ 9/24 was really good at 4ft@11s in 20kt N OFFSHORE — strong offshore grooms the
#     wave (hollow/clean), it does NOT junk it. Only onshore / strong cross / gale kills it.

# Forecast alert thresholds — "worth a heads-up" for a beach break.
# A day earns an OUTLOOK if EITHER condition holds (Sensitive preset):
FCST_MIN_TOTAL_FT = 2.5          # total surf height is fun-size on its own, OR
FCST_SWELL_MIN_HEIGHT_FT = 1.5   # a cleaner swell at least this tall...
FCST_SWELL_MIN_PERIOD = 6.5      # ...at this period or longer
# ^ period floor lowered 7.0 -> 6.5 after the 2026-09-01 session: an *ideal*
#   longboard morning (ESE ~2ft @ 7s, light N offshore) forecast at 6.95s was
#   missed by the old 7.0s floor. See sessions.csv.

# Wind + swell angle are gates, not garnish. A day with surfable size still
# does NOT earn an OUTLOOK if the swell is off-angle or it's blown out onshore.
FCST_MAX_ONSHORE_KT = 12.0       # 8am onshore wind stronger than this = junk, skip

# Letter grade A/B/C/D, fit to real logged sessions (sessions.csv). Signals:
# period (king), size, cleanliness (swell/total), dawn wind, and swell angle.
GRADE_A_PERIOD = 10.0            # period >= this (real groundswell) = Grade A juice
GRADE_A_HEIGHT_FT = 3.0         # ...or swell >= this = Grade A on size alone
GRADE_B_HEIGHT_FT = 2.0         # swell >= this (clean, in period) = B base; below = C
FCST_CLEAN_RATIO_MIN = 0.55     # swell/total below this = wind chop on top = auto D
# Big + short-period = closeouts ("can't find a shoulder"). At short period, MORE
# size is worse, not better (9/01 2ft@7s = fun B; 9/25 4.3ft@7.7s = closeout dud).
CLOSEOUT_PERIOD = 9.0           # below this period...
CLOSEOUT_MIN_HEIGHT_FT = 3.0    # ...swell this big or more closes out -> D
# Core swell window: the beach faces ~ESE, so ESE–SE is the organized sweet spot.
# Inside the working window (E–S) but outside this core softens one grade —
# straight-E 9/18 rated C vs ESE 9/01 rated B on otherwise-equal conditions.
CORE_SWELL_MIN_DEG = 100        # ESE
CORE_SWELL_MAX_DEG = 160        # SSE
GRADE_LABELS = {                 # grade -> (emoji, phrase)
    "A": ("🏆", "Grade A — juicy, all boards"),
    "B": ("⭐", "Grade B — clean & fun"),
    "C": ("〰️", "Grade C — small but rideable"),
    "D": ("🚫", "Grade D — junky, skip it"),
}

# Wind at Wrightsville (beach faces ~ESE). Offshore/clean wind blows off the
# land — the WSW→W→NW→N→NE arc. Onshore (junky) blows in off the ocean —
# ENE→E→SE→S. Anything in the gaps (NE–ENE, S–SW) is cross-shore.
OFFSHORE_WIND_MIN_DEG = 245   # WSW
OFFSHORE_WIND_MAX_DEG = 45    # NE
ONSHORE_WIND_MIN_DEG = 60     # ENE
ONSHORE_WIND_MAX_DEG = 190    # S
MAX_WIND_KT = 15.0

# Best swell window for Wrightsville (degrees the swell comes FROM)
IDEAL_SWELL_MIN_DEG = 90    # E
IDEAL_SWELL_MAX_DEG = 180   # S

# Spots share the buoys but differ in WIND exposure. Masonboro has a north jetty
# that shelters northerly wind (NW→N→ENE), so a strong N blow that junks the open
# beach can leave Mase clean (9/24 was pumping in 20kt N at Mase). Out Front
# (August St) is an open beach and feels the wind.
SPOTS = {
    "outfront":  {"name": "Out Front (August St)", "jetty_block": None},
    "masonboro": {"name": "Masonboro",             "jetty_block": (300, 67),   # NW→N→ENE blocked
                  "shoal_tide": True},  # outer shoals bleed the swell below mid-tide (user's theory)
}
DEFAULT_SPOT = "outfront"

# ── TIDE (NOAA CO-OPS, Wrightsville Beach 8658163) ──────────────
# Masonboro's OUTER SHOALS slow/soften the swell until the tide is ~mid or higher,
# UNLESS it's really big (then it breaks through at any tide). Calibrated to 6 Mase
# sessions: 11/23 same swell went "slow" at 31% tide -> "punchy" at 49% (crossed mid);
# 10/30 "needed more water" at 43%; but 10/26 was A- at 1% tide on 4.3ft nearshore
# (big enough to ignore the shoals). Rule below fits all six.
TIDE_STATION = "8658163"
TIDE_MID_FRAC = 0.45              # stage (0=low .. 1=high) at/above this = enough water
TIDE_OVERRIDE_NEARSHORE_FT = 4.0  # nearshore this big breaks through the shoals at any tide

COOLDOWN_HOURS = 12

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, "state.json")
OBS_FILE = os.path.join(BASE, "observations.csv")

NDBC_URL = "https://www.ndbc.noaa.gov/data/realtime2/{station}.{ext}"
MARINE_URL = (
    "https://marine-api.open-meteo.com/v1/marine"
    f"?latitude={LAT}&longitude={LON}"
    "&hourly=swell_wave_height,swell_wave_period,swell_wave_direction,wave_height"
    "&timezone=America%2FNew_York&forecast_days=7"
    # NOAA GFS-Wave (US operational). The default best_match uses a coarse global
    # model (gwam) that flattens period to ~5s here and chronically under-forecast
    # this spot (missed 9/08's 15s day entirely). GFS-Wave resolves real period.
    "&models=ncep_gfswave025"
)
WIND_FCST_URL = (
    "https://api.open-meteo.com/v1/forecast"
    f"?latitude={LAT}&longitude={LON}"
    "&hourly=wind_speed_10m,wind_direction_10m"
    "&wind_speed_unit=kn&timezone=America%2FNew_York&forecast_days=7"
)

M_TO_FT = 3.28084
MPS_TO_KT = 1.94384
COMPASS = ["N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"]
# ───────────────────────────────────────────────────────────────


def http_get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "swell-alert/2.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def deg_to_compass(deg):
    if deg is None:
        return "?"
    return COMPASS[int((deg + 11.25) % 360 // 22.5)]


def parse_float(val: str):
    if val in ("MM", "99.0", "99.00", "999", "999.0", "9999.0"):
        return None
    try:
        return float(val)
    except ValueError:
        return None


def in_window(deg, lo, hi) -> bool:
    """True if compass bearing deg falls in window lo→hi (handles wraparound)."""
    if deg is None:
        return False
    if lo <= hi:
        return lo <= deg <= hi
    return deg >= lo or deg <= hi


def wind_label(deg, kt) -> str:
    """Surfer-style wind read: direction class + strength (beach faces ~ESE)."""
    if deg is None or kt is None:
        return "wind n/a"
    if in_window(deg, OFFSHORE_WIND_MIN_DEG, OFFSHORE_WIND_MAX_DEG):
        cls = "offshore"
    elif in_window(deg, ONSHORE_WIND_MIN_DEG, ONSHORE_WIND_MAX_DEG):
        cls = "onshore"
    else:
        cls = "cross-shore"
    strong = kt > MAX_WIND_KT
    if cls == "offshore":
        return "offshore but strong" if strong else "offshore 🙌"
    return f"{cls}/strong" if strong else cls


# ───────────────────── LIVE BUOY READS ─────────────────────────

def ndbc_lines(station, ext):
    text = http_get(NDBC_URL.format(station=station, ext=ext))
    return [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]


def latest_spec(station):
    """.spec: YY MM DD hh mm WVHT SwH SwP WWH WWP SwD WWD STEEPNESS APD MWD"""
    lines = ndbc_lines(station, "spec")
    if not lines:
        return {}
    f = lines[0].split()
    swh, wvht = parse_float(f[6]), parse_float(f[5])
    mwd = parse_float(f[14]) if len(f) > 14 else None
    return {
        "time_utc": f"{f[0]}-{f[1]}-{f[2]} {f[3]}:{f[4]}Z",
        "wvht_ft": round(wvht * M_TO_FT, 1) if wvht is not None else None,
        "swell_ht_ft": round(swh * M_TO_FT, 1) if swh is not None else None,
        "swell_period_s": parse_float(f[7]),
        "swell_dir": f[10] if len(f) > 10 else "?",     # compass, e.g. "SE"
        "mean_wave_dir_deg": mwd,
        "steepness": f[12] if len(f) > 12 else None,    # SWELL / AVERAGE / STEEP / VERY_STEEP
    }


def latest_met(station):
    """.txt: YY MM DD hh mm WDIR WSPD GST WVHT DPD APD MWD ..."""
    lines = ndbc_lines(station, "txt")
    if not lines:
        return {}
    f = lines[0].split()
    wspd, wvht = parse_float(f[6]), parse_float(f[8])
    return {
        "time_utc": f"{f[0]}-{f[1]}-{f[2]} {f[3]}:{f[4]}Z",
        "wind_dir_deg": parse_float(f[5]),
        "wind_kt": round(wspd * MPS_TO_KT, 1) if wspd is not None else None,
        "wvht_ft": round(wvht * M_TO_FT, 1) if wvht is not None else None,
        "dpd_s": parse_float(f[9]),
    }


# ──────────────────── FORECAST PROJECTION ──────────────────────

def fetch_forecast():
    """
    Return list of daily summaries for the next 7 days:
    [{date, max_swell_ft, period_at_max, dir_at_max_deg, best_wind_kt, best_wind_deg}]
    Wind is sampled at 8am local (dawn-patrol-ish) each day.
    """
    marine = json.loads(http_get(MARINE_URL))["hourly"]
    windf = json.loads(http_get(WIND_FCST_URL))["hourly"]
    days = {}
    for i, ts in enumerate(marine["time"]):
        date = ts[:10]
        d = days.setdefault(date, {"date": date, "max_swell_ft": 0, "max_total_ft": 0,
                                   "period_at_max": None, "dir_at_max_deg": None})
        tot_m = marine["wave_height"][i]
        if tot_m is not None:
            tot_ft = tot_m * M_TO_FT
            if tot_ft > d["max_total_ft"]:
                d["max_total_ft"] = round(tot_ft, 1)
        ht_m = marine["swell_wave_height"][i]
        if ht_m is None:
            continue
        ht_ft = ht_m * M_TO_FT
        if ht_ft > d["max_swell_ft"]:
            d["max_swell_ft"] = round(ht_ft, 1)
            d["period_at_max"] = marine["swell_wave_period"][i]
            d["dir_at_max_deg"] = marine["swell_wave_direction"][i]
    for i, ts in enumerate(windf["time"]):
        if ts[11:13] == "08":  # 8am local
            date = ts[:10]
            if date in days:
                days[date]["wind_8am_kt"] = windf["wind_speed_10m"][i]
                days[date]["wind_8am_deg"] = windf["wind_direction_10m"][i]
    return sorted(days.values(), key=lambda d: d["date"])


def wind_effect(spot, wdeg, wkt):
    """How wind treats a given SPOT: 'clean' (no penalty), 'soften' (one grade),
    or 'blown' (skip). Masonboro's north jetty shelters northerly wind; the open
    beach feels strong offshore as bumpy."""
    if wdeg is None:
        return "clean"                                # unknown -> don't penalize
    wk = wkt or 0
    jb = SPOTS.get(spot, {}).get("jetty_block")
    if jb and in_window(wdeg, jb[0], jb[1]):
        return "clean"                                # sheltered by the jetty, any strength
    if in_window(wdeg, ONSHORE_WIND_MIN_DEG, ONSHORE_WIND_MAX_DEG):
        return "blown" if wk > FCST_MAX_ONSHORE_KT else "soften"      # onshore
    if in_window(wdeg, OFFSHORE_WIND_MIN_DEG, OFFSHORE_WIND_MAX_DEG):
        if wk > LIVE_GALE_KT:
            return "blown"                            # offshore gale, can't paddle out
        return "soften" if wk > LIVE_MAX_WIND_KT else "clean"  # strong offshore (open) = bumpy
    return "blown" if wk > LIVE_MAX_WIND_KT else "soften"      # cross-shore


def _to_eastern(utc_dt):
    """UTC -> America/New_York (DST-aware if tzdata present, else EST fallback)."""
    try:
        from zoneinfo import ZoneInfo
        return utc_dt.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        return utc_dt - timedelta(hours=5)   # EST fallback (winter surf season)


def fetch_tide_stage(now_utc=None):
    """Masonboro tide 'fullness': returns (stage, rising, next_high_str) where stage is
    0.0 (dead low) .. 1.0 (dead high), cosine-interpolated between the bracketing NOAA
    hi/lo predictions. Returns None if the tide API can't be reached — FAIL OPEN, never
    block an alert on a tide hiccup. Station 8658163 (Wrightsville Beach).
    Note: legacy host tidesandcurrents.noaa.gov/api/datagetter (api.tidesandcurrents.gov
    is the newer alias; legacy is used because it resolves everywhere this has run)."""
    now_utc = now_utc or datetime.now(timezone.utc)
    try:
        d0 = (now_utc - timedelta(days=1)).strftime("%Y%m%d")
        d1 = (now_utc + timedelta(days=1)).strftime("%Y%m%d")
        url = ("https://tidesandcurrents.noaa.gov/api/datagetter"
               f"?begin_date={d0}&end_date={d1}&station={TIDE_STATION}"
               "&product=predictions&datum=MLLW&units=english"
               "&time_zone=gmt&format=json&interval=hilo")
        preds = json.loads(http_get(url)).get("predictions") or []
    except Exception as e:
        print(f"Tide fetch failed (ignoring tide): {e}")
        return None
    ext = []
    for p in preds:
        try:
            ext.append((datetime.strptime(p["t"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc),
                        p["type"]))
        except (KeyError, ValueError):
            continue
    prev = [e for e in ext if e[0] <= now_utc]
    nxt = [e for e in ext if e[0] > now_utc]
    if not prev or not nxt:
        return None
    t0 = prev[-1][0]
    t1, ty1 = nxt[0]
    span = (t1 - t0).total_seconds()
    if span <= 0:
        return None
    phase = (now_utc - t0).total_seconds() / span
    rising = ty1 == "H"
    stage = (1 - math.cos(math.pi * phase)) / 2 if rising else (1 + math.cos(math.pi * phase)) / 2
    nh = next((e[0] for e in ext if e[0] > now_utc and e[1] == "H"), None)
    if nh:
        lt = _to_eastern(nh)
        nh_str = f"{(lt.hour % 12) or 12}{'am' if lt.hour < 12 else 'pm'}"
    else:
        nh_str = "?"
    return stage, rising, nh_str


def forecast_day_grade(d, spot=DEFAULT_SPOT):
    """Letter grade A/B/C/D for a day at a SPOT, or None to skip. Base grade from
    period/size, then softened for chop, off-core angle, or the spot's wind."""
    total = d.get("max_total_ft") or 0
    swell = d.get("max_swell_ft") or 0
    period = d.get("period_at_max") or 0
    dir_deg = d.get("dir_at_max_deg")
    wkt, wdeg = d.get("wind_8am_kt"), d.get("wind_8am_deg")

    # ---- hard skips: not even a grade ----
    if not in_window(dir_deg, IDEAL_SWELL_MIN_DEG, IDEAL_SWELL_MAX_DEG):
        return None                                   # off-angle
    if period < FCST_SWELL_MIN_PERIOD:
        return None                                   # short-period wind slop
    we = wind_effect(spot, wdeg, wkt)
    if we == "blown":
        return None                                   # blown out for this spot
    if swell < FCST_SWELL_MIN_HEIGHT_FT and total < FCST_MIN_TOTAL_FT:
        return None                                   # nothing there

    # ---- chop-dominated, tiny, or closeout = automatic D ----
    ratio = (swell / total) if total else 1.0
    if ratio < FCST_CLEAN_RATIO_MIN or swell < FCST_SWELL_MIN_HEIGHT_FT:
        return "D"
    if period < CLOSEOUT_PERIOD and swell >= CLOSEOUT_MIN_HEIGHT_FT:
        return "D"                                    # big + short period = closeouts

    # ---- base grade from juice (period / size) ----
    if period >= GRADE_A_PERIOD or swell >= GRADE_A_HEIGHT_FT:
        base = "A"
    elif swell >= GRADE_B_HEIGHT_FT:
        base = "B"
    else:
        base = "C"

    # ---- soften one notch per factor working against you ----
    softer = {"A": "B", "B": "C", "C": "D", "D": "D"}
    if we == "soften":
        base = softer[base]                           # spot's wind (cross / light onshore / strong open offshore)
    if not in_window(dir_deg, CORE_SWELL_MIN_DEG, CORE_SWELL_MAX_DEG):
        base = softer[base]                           # off-core swell angle (edge of window)
    return base


def forecast_day_qualifies(d, spot=DEFAULT_SPOT) -> bool:
    """Worth an OUTLOOK email — only genuinely good days (A or B). C/D still show
    on the dashboard, but don't fire a notification."""
    return forecast_day_grade(d, spot) in ("A", "B")


def find_swell_days(forecast):
    """Days worth an OUTLOOK email (A/B) under the current thresholds."""
    return [d for d in forecast if forecast_day_qualifies(d)]


def describe_day(d) -> str:
    swell_dir = deg_to_compass(d.get("dir_at_max_deg"))
    angle_txt = "✅ ideal window" if in_window(d.get("dir_at_max_deg"), IDEAL_SWELL_MIN_DEG, IDEAL_SWELL_MAX_DEG) else "⚠️ off-angle"
    wind = ""
    if d.get("wind_8am_kt") is not None:
        wdir = deg_to_compass(d.get("wind_8am_deg"))
        tag = wind_label(d.get("wind_8am_deg"), d.get("wind_8am_kt"))
        wind = f" | 8am wind {d['wind_8am_kt']:.0f}kt {wdir} ({tag})"
    period = d.get("period_at_max")
    pstr = f"{period:.0f}s" if period else "short-period"
    emoji, gtxt = GRADE_LABELS[forecast_day_grade(d)]
    return (f"{d['date']}: {emoji} {gtxt} — {d.get('max_total_ft', 0)}ft surf "
            f"(swell {d['max_swell_ft']}ft @ {pstr} from {swell_dir}) ({angle_txt}){wind}")


# ─────────────────── STATE / LOG / EMAIL ───────────────────────

def load_state():
    try:
        with open(STATE_FILE) as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as fh:
        json.dump(state, fh, indent=2)


def hours_since(iso):
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 3600
    except (ValueError, TypeError):
        return 1e9


def log_observation(offshore, nearshore, wind, tier):
    """Append current readings to observations.csv for history/calibration."""
    new = not os.path.exists(OBS_FILE)
    with open(OBS_FILE, "a", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["utc", "swell_ht_ft", "swell_period_s", "swell_dir",
                        "offshore_wvht_ft", "nearshore_wvht_ft", "nearshore_dpd_s",
                        "wind_kt", "wind_dir_deg", "tier"])
        w.writerow([
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
            offshore.get("swell_ht_ft"), offshore.get("swell_period_s"),
            offshore.get("swell_dir"), offshore.get("wvht_ft"),
            nearshore.get("wvht_ft"), nearshore.get("dpd_s"),
            wind.get("wind_kt"), wind.get("wind_dir_deg"), tier or "",
        ])


def feedback_link() -> str:
    """Pre-filled GitHub issue link for rating the session."""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not repo:
        return ""
    today = datetime.now().strftime("%Y-%m-%d")
    return (f"\nAfter you surf, rate it (builds the calibration log):\n"
            f"https://github.com/{repo}/issues/new"
            f"?title=Session+{today}&body=Rating+(1-10):%20%0ANotes:%20\n")


def send_email(subject, body):
    sender = os.environ["GMAIL_ADDRESS"]
    password = os.environ["GMAIL_APP_PASSWORD"]
    recipients = [r.strip() for r in os.environ["RECIPIENTS"].split(",") if r.strip()]
    if not recipients:
        return
    msg = MIMEText(body)
    msg["Subject"], msg["From"], msg["To"] = subject, sender, ", ".join(recipients)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(sender, password)
        s.sendmail(sender, recipients, msg.as_string())
    print(f"Sent: {subject}")


# ─────────────────────────── MAIN ──────────────────────────────

def check_forecast(state) -> dict:
    """OUTLOOK / INCOMING alerts from the 7-day model. One email per swell event."""
    try:
        forecast = fetch_forecast()
    except Exception as e:
        print(f"Forecast fetch failed (non-fatal): {e}")
        return state

    swell_days = find_swell_days(forecast)
    if not swell_days:
        print("Forecast: no projected swell days in next 7.")
        state["projected_dates"] = []
        return state

    dates = [d["date"] for d in swell_days]
    already = set(state.get("projected_dates", []))
    new_dates = [d for d in dates if d not in already]

    today = datetime.now().date()
    first = datetime.strptime(dates[0], "%Y-%m-%d").date()
    days_out = (first - today).days
    lines = "\n".join("  " + describe_day(d) for d in swell_days)

    if new_dates:
        _g0 = forecast_day_grade(swell_days[0])
        _e0, _ = GRADE_LABELS[_g0]
        subject = f"🔭 OUTLOOK {_e0} Grade {_g0}: {swell_days[0]['max_total_ft']}ft surf projected {dates[0]} ({days_out} days out)"
        body = (f"7-day model projection — Wrightsville Beach\n\nProjected swell days:\n{lines}\n\n"
                f"Model: Open-Meteo marine (WaveWatch-class). Expect refinement as it gets closer;\n"
                f"buoy confirmation alerts will follow when energy actually shows at Frying Pan Shoals.\n")
        send_email(subject, body)
        state["projected_dates"] = dates
        state["incoming_sent_for"] = state.get("incoming_sent_for", "")
    elif 0 <= days_out <= 2 and state.get("incoming_sent_for") != dates[0]:
        subject = f"📡 INCOMING: projected swell now {days_out} day(s) out — plan your window"
        body = (f"Updated projection — Wrightsville Beach\n\n{lines}\n\n"
                f"Buoy confirmation alerts will fire when it arrives.\n")
        send_email(subject, body)
        state["incoming_sent_for"] = dates[0]
    else:
        print(f"Forecast: swell days {dates} already announced.")
    return state


_GRADE_ORDER = {None: 0, "D": 1, "C": 2, "B": 3, "A": 4}


def best_forecast_grade(d):
    """Best letter grade across all spots for a forecast day (a day can be A at
    Masonboro but not Out Front)."""
    best = None
    for sp in SPOTS:
        g = forecast_day_grade(d, sp)
        if _GRADE_ORDER[g] > _GRADE_ORDER[best]:
            best = g
    return best


def check_outlook(state) -> dict:
    """ONE advance heads-up email for a genuinely epic (Grade-A) forecast day, days
    ahead — the lead time the dashboard-only forecast couldn't give. HIGH bar on
    purpose (A only, best spot), so it fires a few times a year, never on marginal
    swell. Deduped per event: once a swell's A-day is announced, adjacent A-days that
    appear as it sharpens don't re-email. The day-of buoy GO is still the 'paddle out
    now' signal (with live size/wind/tide); this is just 'clear your calendar'."""
    try:
        forecast = fetch_forecast()
    except Exception as e:
        print(f"Outlook fetch failed (non-fatal): {e}")
        return state

    a_dates = [d["date"] for d in forecast if best_forecast_grade(d) == "A"]
    today = datetime.now().date()
    # only remember announced dates that are still upcoming (old events age out)
    announced = {s for s in state.get("outlook_sent_for", [])
                 if datetime.strptime(s, "%Y-%m-%d").date() >= today}

    if not a_dates:
        state["outlook_sent_for"] = sorted(announced)
        return state

    if announced & set(a_dates):          # overlaps an already-announced event → same swell
        state["outlook_sent_for"] = sorted(announced | set(a_dates))
        print(f"Outlook: Grade-A day(s) {a_dates} already announced.")
        return state

    a_days = [d for d in forecast if d["date"] in a_dates]
    days_out = (datetime.strptime(a_dates[0], "%Y-%m-%d").date() - today).days

    def line(d):
        g = best_forecast_grade(d)
        emoji, _ = GRADE_LABELS.get(g, ("", ""))
        per = d.get("period_at_max")
        pstr = f"{per:.0f}s" if per else "?"
        sd = deg_to_compass(d.get("dir_at_max_deg"))
        w = (f", 8am wind {d['wind_8am_kt']:.0f}kt {deg_to_compass(d.get('wind_8am_deg'))}"
             if d.get("wind_8am_kt") is not None else "")
        return f"  {d['date']}: {emoji} Grade {g} — {d.get('max_total_ft', 0)}ft ({d['max_swell_ft']}ft @ {pstr} {sd}{w})"

    subject = f"🔭 HEADS UP: Grade-A swell projected {a_dates[0]} ({days_out} days out)"
    body = ("The model is showing a genuinely good day coming — Wrightsville Beach.\n\n"
            "Grade-A day(s) in the 7-day window:\n"
            + "\n".join(line(d) for d in a_days) + "\n\n"
            "This is the advance heads-up so you can plan. A buoy-confirmed GO still\n"
            "follows when the energy actually lands at Frying Pan Shoals — that's your\n"
            "'paddle out now' signal, with live size, wind, and tide.\n\n"
            "(Forecast grade doesn't include tide yet — the day-of GO does, for Masonboro.)\n"
            "Model: Open-Meteo GFS-Wave. Expect refinement as it nears.\n"
            "Live dashboard: https://llboyd7.github.io/swell-alert/\n")
    send_email(subject, body)
    state["outlook_sent_for"] = sorted(announced | set(a_dates))
    print(f"Outlook HEADS-UP sent for {a_dates} ({days_out}d out)")
    return state


def shoal_factor(period):
    """Long-period swell stands up more as it shoals onto the sandbars.
    Rough surfer heuristic mapping deep-water period -> face multiplier."""
    if period is None:
        return 1.0
    if period < 8:
        return 1.0
    if period < 11:
        return 1.4
    if period < 14:
        return 1.9
    return 2.2


def face_height_ft(offshore_swell_ft, period):
    if offshore_swell_ft is None:
        return 0.0
    return offshore_swell_ft * shoal_factor(period)


def size_word(face):
    if face < 1.5:
        return "ankle-knee"
    if face < 2.5:
        return "knee-thigh"
    if face < 3.5:
        return "waist-to-chest"
    if face < 4.5:
        return "chest-to-shoulder"
    if face < 5.5:
        return "head-high"
    if face < 7.5:
        return "overhead"
    return "well overhead"


def check_buoys(state) -> dict:
    """The ONE email: a LIVE 'GO' alert when the buoy shows genuinely rideable
    energy, described in beach-face terms (not the small offshore number)."""
    offshore = latest_spec(OFFSHORE_BUOY)
    nearshore = latest_met(NEARSHORE_BUOY)
    wind = latest_met(WIND_STATION)

    period = offshore.get("swell_period_s")
    height = offshore.get("swell_ht_ft")
    wdeg, wkt = wind.get("wind_dir_deg"), wind.get("wind_kt")
    near = nearshore.get("wvht_ft")
    seas = offshore.get("wvht_ft")
    steep = offshore.get("steepness")

    # Size off the NEARSHORE buoy (41110) — the real breaking size. Shoaling the
    # offshore swell overstated big ones (10/20 read chest-high, not "overhead").
    size_ft = near if near is not None else round(face_height_ft(height, period), 1)
    print(f"41013: {height}ft @ {period}s {offshore.get('swell_dir')} ({steep}) | "
          f"41110: {near}ft DPD {nearshore.get('dpd_s')}s | size~{size_ft}ft | "
          f"wind {wkt}kt {deg_to_compass(wdeg)}")

    # Is the OPEN-ocean reading clean? (swell a real fraction of seas, not VERY_STEEP)
    offshore_clean = (((not seas) or (not height) or (height / seas) >= FCST_CLEAN_RATIO_MIN)
                      and steep != "VERY_STEEP")
    near_dpd = nearshore.get("dpd_s")
    nearshore_clean = near_dpd is not None and near_dpd >= NEARSHORE_CLEAN_DPD  # swell runs the nearshore
    # "Organized" can come from EITHER buoy. The offshore 41013 swell partition often
    # drops to MM (no period) when wind-sea tops the open-ocean point, even while the
    # NEARSHORE 41110 is reading a clean 9s+ at the sandbars (11/20: offshore period MM,
    # but 41110 was 5.2ft @ DPD 9.0 — a real surfable swell the old gate threw out).
    organized = (period is not None and period >= LIVE_MIN_PERIOD) \
                or (near_dpd is not None and near_dpd >= LIVE_MIN_PERIOD)
    big = size_ft is not None and size_ft >= LIVE_MIN_FACE_FT

    # Tide (Masonboro only): outer shoals bleed the swell below ~mid-tide unless it's
    # really big. Fail open — if the tide API is down, tide is None and nothing is held.
    tide = fetch_tide_stage()          # (stage 0..1, rising, next_high_str) or None
    tide_stage = tide[0] if tide else None
    if tide:
        print(f"tide: {tide_stage*100:.0f}% ({'rising' if tide[1] else 'falling'}), "
              f"next high ~{tide[2]}")

    verdicts = {}   # spot -> "clean" | "bumpy" | None
    tide_held = {}  # spot -> next_high_str, when the shoals are holding it down below mid
    for key in SPOTS:
        we = wind_effect(key, wdeg, wkt)
        if we == "blown":
            verdicts[key] = None
            continue
        # A jetty-sheltered spot stays clean when the open-ocean chop is just the wind
        # the jetty blocks (10/20: barrels at Mase in a 0.54-ratio sea) — but only if
        # the sea is merely borderline, not filthy (9/25's 0.37 was junk even at Mase).
        jb = SPOTS[key].get("jetty_block")
        sheltered = bool(jb and in_window(wdeg, jb[0], jb[1]))
        semiclean = (((not seas) or (not height) or (height / seas) >= SHELTER_RATIO_MIN)
                     and steep != "VERY_STEEP")
        spot_clean = offshore_clean or nearshore_clean or (sheltered and semiclean)
        v = (("clean" if we == "clean" else "bumpy")
             if (organized and big and spot_clean) else None)
        # Outer-shoal tide gate: below mid-tide the shoals slow the swell at this spot
        # (it won't break well), unless the nearshore size is big enough to plow through.
        if (v and SPOTS[key].get("shoal_tide") and tide_stage is not None
                and size_ft < TIDE_OVERRIDE_NEARSHORE_FT and tide_stage < TIDE_MID_FRAC):
            v = None
            tide_held[key] = tide[2]
        verdicts[key] = v
    any_go = any(verdicts.values())

    # SIZE UP (lower tier): real nearshore size even when it's NOT clean — "there's
    # size but it's windy/junky" (10/06, 10/11 were C-/D+ with head-high sets).
    size_up = (not any_go) and (near is not None and near >= LIVE_SIZE_UP_FT) \
              and steep != "VERY_STEEP" \
              and (near_dpd is None or near_dpd >= SIZE_UP_MIN_DPD)
    tier = "GO" if any_go else ("SIZE" if size_up else None)

    log_observation(offshore, nearshore, wind, tier)

    if tier is None:
        state.pop("live_tier", None)
        state.pop("live_time", None)
        return state

    # One swell shouldn't email repeatedly (shared cooldown across both tiers).
    if state.get("live_tier") in ("GO", "SIZE") and hours_since(state.get("live_time", "")) < COOLDOWN_HOURS:
        print("Live alert cooldown active.")
        return state

    wind_txt = wind_label(wdeg, wkt)
    swell_dir = offshore.get("swell_dir", "?")

    if any_go:
        words = size_word(size_ft)
        flame = "🔥" if size_ft >= LIVE_FIRE_FACE_FT else "🏄"
        clean_spots = [SPOTS[k]["name"] for k, v in verdicts.items() if v == "clean"]
        lead = clean_spots[0] if clean_spots else next(SPOTS[k]["name"] for k, v in verdicts.items() if v)
        subject = f"{flame} IT'S ON at {lead}: ~{words} ({period:.0f}s {swell_dir})"
        spot_lines = []
        for key in SPOTS:
            v, nm = verdicts[key], SPOTS[key]["name"]
            if v == "clean":
                spot_lines.append(f"  ✅ {nm}: GO — clean")
            elif v == "bumpy":
                spot_lines.append(f"  🌬️ {nm}: rideable but brisk/bumpy ({wind_txt})")
            elif key in tide_held:
                spot_lines.append(f"  ⏳ {nm}: swell's there but the outer shoals are bleeding it "
                                  f"below mid-tide — should turn on near mid (next high ~{tide_held[key]})")
            else:
                spot_lines.append(f"  ⛔ {nm}: not today (wind or too small)")
        tide_line = (f"  Tide: {tide_stage*100:.0f}% ({'rising' if tide[1] else 'falling'}), "
                     f"next high ~{tide[2]}.\n" if tide else "")
        body = (f"Buoy says GO — Wrightsville\n\n"
                f"Estimated surf: ~{words}  (nearshore 41110 ~{size_ft}ft)\n"
                f"  {period:.0f}s {swell_dir} groundswell at Frying Pan Shoals.\n"
                f"  Wind: {wkt} kt {deg_to_compass(wdeg)} — {wind_txt}\n"
                f"{tide_line}\n"
                f"By spot (Masonboro's north jetty shelters N/NE wind; Out Front is open):\n"
                + "\n".join(spot_lines) + "\n\n"
                f"Raw buoy readings:\n"
                f"  Offshore (Frying Pan 41013): {height} ft @ {period}s from {swell_dir}  ({offshore.get('time_utc')})\n"
                f"  Nearshore (Masonboro 41110): {near} ft, DPD {nearshore.get('dpd_s')}s\n\n"
                f"Live dashboard: https://llboyd7.github.io/swell-alert/\n"
                f"{feedback_link()}")
    else:   # SIZE UP tier
        near_word = size_word(near)
        subject = f"🌬️ SIZE UP: ~{near_word} but windy/rough — {wind_txt}"
        spot_notes = []
        for key in SPOTS:
            tag = {"clean": "likely the cleaner call (wind sheltered)",
                   "soften": "workable but textured",
                   "blown": "onshore/jumbled"}[wind_effect(key, wdeg, wkt)]
            spot_notes.append(f"  {SPOTS[key]['name']}: {tag}")
        body = (f"There's SIZE — but it's not clean. Wrightsville\n\n"
                f"Nearshore (Masonboro 41110): {near} ft @ {nearshore.get('dpd_s')}s — breaking roughly {near_word}.\n"
                f"Wind: {wkt} kt {deg_to_compass(wdeg)} — {wind_txt}. Expect jumbled, hard to find a corner.\n\n"
                f"By spot (jetty shelters N/NE at Mase):\n"
                + "\n".join(spot_notes) + "\n\n"
                f"Rideable if you're keen — this is the 'size is up but junky' heads-up, not the clean GO.\n"
                f"Offshore 41013: {height} ft swell @ {period}s, total seas {seas} ft ({steep}).\n\n"
                f"Live dashboard: https://llboyd7.github.io/swell-alert/\n"
                f"{feedback_link()}")

    send_email(subject, body)
    state["live_tier"] = tier
    state["live_time"] = datetime.now(timezone.utc).isoformat()
    return state


def main():
    state = load_state()
    # Two emails only, each meaning one thing:
    #   • HEADS UP — a Grade-A day is coming (days of lead time; a few times a year).
    #   • GO       — the buoys confirm it's rideable NOW (paddle out), with tide/wind.
    # The full C/D forecast still lives on the always-current dashboard, not email.
    # (check_forecast's old OUTLOOK/INCOMING pair stays in the file but isn't called —
    #  it spammed on 1ft forerunners; check_outlook replaces it with a hard A-only gate.)
    state = check_outlook(state)
    state = check_buoys(state)
    save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
