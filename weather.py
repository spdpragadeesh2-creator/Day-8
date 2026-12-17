#!/usr/bin/env python3
"""
Weather Travel Agent  (single file, standard library only)

Flow
  1. Fetch live weather for the coordinates below from Open-Meteo (no API key needed)
  2. Discover and probe Groq models, use the first one that actually works
  3. Ask the model for travel guidance (umbrella, car or bike, clothing, timing ...)
  4. Build a clean, table based, professional e-mail (no emojis, neutral colours)
  5. Send it through Gmail SMTP at the exact scheduled second

Run:  python app.py
"""

import getpass
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

# =============================================================================
# CONFIGURATION  (edit this block)
# =============================================================================

# Exact place where you are staying (decimal degrees).
LATITUDE = 11.0168
LONGITUDE = 76.9558
LOCATION_NAME = "Coimbatore, Tamil Nadu, India"
TIMEZONE = "Asia/Kolkata"            # IANA timezone used by the scheduler

# Default daily trigger times, HH:MM or HH:MM:SS (24 hour). Editable from the menu.
DEFAULT_SCHEDULE = ["07:00:00", "17:30:00"]

# Credentials. Priority: environment variable / .env file, then the values below,
# then an interactive prompt (typed input is hidden and never saved to disk).
GROQ_API_KEY = ""
GMAIL_ADDRESS = ""                   # sender, e.g. yourname@gmail.com
GMAIL_APP_PASSWORD = ""              # 16 character Google App Password
RECEIVER_EMAIL = ""                  # one or more addresses separated by commas

# Seconds before the trigger time at which weather, AI guidance, the mail body and
# the SMTP login are prepared, so the mail leaves exactly on the scheduled second.
PREP_LEAD_SECONDS = 60

# Groq model preference. The live model list is always checked first, so this is
# only an ordering hint, not a hard requirement.
PREFERRED_MODELS = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
]

# =============================================================================
# CONSTANTS
# =============================================================================

APP_DIR = Path(__file__).resolve().parent
STATE_FILE = APP_DIR / "weather_agent_state.json"
ENV_FILE = APP_DIR / ".env"
PREVIEW_FILE = APP_DIR / "weather_preview.html"

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_AIR_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
GROQ_BASE = "https://api.groq.com/openai/v1"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
USER_AGENT = "WeatherTravelAgent/1.0 (+console)"

NON_CHAT_MARKERS = ("whisper", "tts", "orpheus", "guard", "safeguard",
                    "embed", "compound", "playai", "prompt-guard")

WMO = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog", 51: "Light drizzle", 53: "Moderate drizzle",
    55: "Dense drizzle", 56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
}

EMOJI_RE = re.compile("[\U0001F000-\U0001FFFF\u2190-\u21FF\u2300-\u23FF"
                      "\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]")
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

SESSION = {"model": None}

# =============================================================================
# SMALL HELPERS
# =============================================================================

try:
    TZ = ZoneInfo(TIMEZONE) if ZoneInfo else None
except Exception:
    TZ = None
    print("Note: timezone data for '%s' not found (pip install tzdata). "
          "Using the system timezone instead." % TIMEZONE)


def now():
    return datetime.now(TZ) if TZ else datetime.now().astimezone()


def clean(text):
    """Strip emojis and collapse whitespace."""
    return re.sub(r"\s+", " ", EMOJI_RE.sub("", str(text or ""))).strip()


def esc(text):
    return html.escape(clean(text))


def num(value, unit="", nd=0, default="n/a"):
    if value is None:
        return default
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return ("%.*f" % (nd, v)) + (" " + unit if unit else "")


def compass(deg):
    if deg is None:
        return ""
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return names[int((float(deg) % 360) / 22.5 + 0.5) % 16]


def aqi_label(aqi):
    if aqi is None:
        return "n/a"
    for limit, name in ((50, "Good"), (100, "Moderate"), (150, "Unhealthy for sensitive groups"),
                        (200, "Unhealthy"), (300, "Very unhealthy")):
        if aqi <= limit:
            return name
    return "Hazardous"


def ask(prompt, default=None):
    try:
        raw = input(prompt).strip()
    except EOFError:
        raise KeyboardInterrupt
    return raw if raw else (default if default is not None else "")


def line(char="-", width=64):
    print(char * width)


def header(title):
    print()
    line("=")
    print("  " + title)
    line("=")


def load_dotenv():
    if not ENV_FILE.exists():
        return
    try:
        for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw or raw.startswith("#") or "=" not in raw:
                continue
            key, val = raw.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))
    except OSError:
        pass


def split_emails(text):
    return [p.strip() for p in re.split(r"[,;]", text or "") if p.strip()]


def valid_emails(text):
    items = split_emails(text)
    return bool(items) and all(EMAIL_RE.match(i) for i in items)


# =============================================================================
# STATE (schedule + receiver) AND SECRETS
# =============================================================================

def normalize_time(text):
    m = TIME_RE.match(text.strip())
    if not m:
        return None
    return "%02d:%02d:%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def load_state():
    state = {"schedule": [normalize_time(t) for t in DEFAULT_SCHEDULE if normalize_time(t)],
             "receiver": RECEIVER_EMAIL}
    if STATE_FILE.exists():
        try:
            saved = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            sched = [normalize_time(t) for t in saved.get("schedule", [])]
            state["schedule"] = sorted({t for t in sched if t})
            if saved.get("receiver"):
                state["receiver"] = saved["receiver"]
        except (OSError, ValueError):
            pass
    return state


def save_state(state):
    try:
        STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError as exc:
        print("Warning: could not save settings: %s" % exc)


class Secrets:
    """Resolves credentials lazily; prompts (hidden) only when something is missing."""

    INLINE = {"GROQ_API_KEY": GROQ_API_KEY, "GMAIL_ADDRESS": GMAIL_ADDRESS,
              "GMAIL_APP_PASSWORD": GMAIL_APP_PASSWORD}

    def __init__(self):
        self.values = {}

    def get(self, name, label, hidden=True):
        if name in self.values:
            return self.values[name]
        value = os.environ.get(name) or self.INLINE.get(name, "")
        if not value:
            print("\n%s is not configured." % label)
            value = (getpass.getpass("  Enter %s: " % label) if hidden
                     else ask("  Enter %s: " % label))
        value = value.strip()
        if name == "GMAIL_APP_PASSWORD":
            value = value.replace(" ", "")
        if not value:
            raise RuntimeError("%s is required." % label)
        self.values[name] = value
        return value

    def groq(self):
        return self.get("GROQ_API_KEY", "Groq API key")

    def gmail(self):
        return (self.get("GMAIL_ADDRESS", "Gmail address (sender)", hidden=False),
                self.get("GMAIL_APP_PASSWORD", "Gmail App Password"))


def ensure_receiver(state):
    while not valid_emails(state.get("receiver", "")):
        value = ask("Receiver e-mail address(es), comma separated: ")
        if valid_emails(value):
            state["receiver"] = ", ".join(split_emails(value))
            save_state(state)
        else:
            print("  That does not look like a valid e-mail address.")
    return state["receiver"]


# =============================================================================
# HTTP
# =============================================================================

class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def http_json(url, method="GET", headers=None, payload=None, timeout=25, retries=1):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    hdrs.update(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    last = None
    for attempt in range(max(1, retries)):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:600]
            try:
                body = json.loads(body).get("error", {}).get("message", body)
            except (ValueError, AttributeError):
                pass
            last = ApiError("HTTP %s: %s" % (exc.code, body), exc.code)
            if exc.code not in (429, 500, 502, 503, 504):
                raise last
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last = ApiError("Network or parse error: %s" % exc)
        if attempt < retries - 1:
            time.sleep(2 ** attempt)
    raise last


# =============================================================================
# WEATHER  (Open-Meteo, no API key)
# =============================================================================

def fetch_weather():
    params = {
        "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": "auto", "forecast_days": 2,
        "current": ",".join(["temperature_2m", "relative_humidity_2m", "apparent_temperature",
                             "is_day", "precipitation", "weather_code", "cloud_cover",
                             "pressure_msl", "wind_speed_10m", "wind_direction_10m",
                             "wind_gusts_10m"]),
        "hourly": ",".join(["temperature_2m", "precipitation_probability", "precipitation",
                            "weather_code", "wind_speed_10m", "wind_gusts_10m",
                            "visibility", "uv_index"]),
        "daily": ",".join(["weather_code", "temperature_2m_max", "temperature_2m_min",
                           "precipitation_sum", "precipitation_probability_max",
                           "uv_index_max", "sunrise", "sunset", "wind_speed_10m_max"]),
    }
    data = http_json(OPEN_METEO_URL + "?" + urllib.parse.urlencode(params), retries=3)
    cur, hr, dy = data["current"], data["hourly"], data["daily"]

    cur_time = datetime.fromisoformat(cur["time"])
    floor_hour = cur_time.replace(minute=0, second=0, microsecond=0)
    start = 0
    for i, t in enumerate(hr["time"]):
        if datetime.fromisoformat(t) >= floor_hour:
            start = i
            break
    hourly = []
    for i in range(start, min(start + 12, len(hr["time"]))):
        hourly.append({
            "time": hr["time"][i][11:16],
            "condition": WMO.get(hr["weather_code"][i], "Unknown"),
            "temp_c": hr["temperature_2m"][i],
            "rain_chance_pct": hr["precipitation_probability"][i],
            "rain_mm": hr["precipitation"][i],
            "wind_kmh": hr["wind_speed_10m"][i],
            "gust_kmh": hr["wind_gusts_10m"][i],
            "visibility_km": (hr["visibility"][i] / 1000.0) if hr["visibility"][i] is not None else None,
            "uv": hr["uv_index"][i],
        })

    air = None
    try:
        a = http_json(OPEN_METEO_AIR_URL + "?" + urllib.parse.urlencode({
            "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": "auto",
            "current": "us_aqi,pm2_5,pm10"}), retries=2)["current"]
        air = {"us_aqi": a.get("us_aqi"), "pm2_5": a.get("pm2_5"), "pm10": a.get("pm10")}
    except (ApiError, KeyError):
        air = None

    return {
        "location": LOCATION_NAME, "lat": LATITUDE, "lon": LONGITUDE,
        "grid_lat": data.get("latitude"), "grid_lon": data.get("longitude"),
        "elevation_m": data.get("elevation"), "timezone": data.get("timezone"),
        "observed_at": cur["time"].replace("T", " "),
        "current": {
            "condition": WMO.get(cur["weather_code"], "Unknown"),
            "temp_c": cur["temperature_2m"], "feels_like_c": cur["apparent_temperature"],
            "humidity_pct": cur["relative_humidity_2m"], "cloud_pct": cur["cloud_cover"],
            "rain_mm": cur["precipitation"], "pressure_hpa": cur["pressure_msl"],
            "wind_kmh": cur["wind_speed_10m"], "wind_dir": compass(cur["wind_direction_10m"]),
            "gust_kmh": cur["wind_gusts_10m"], "is_day": bool(cur["is_day"]),
        },
        "hourly": hourly,
        "today": {
            "condition": WMO.get(dy["weather_code"][0], "Unknown"),
            "max_c": dy["temperature_2m_max"][0], "min_c": dy["temperature_2m_min"][0],
            "rain_mm": dy["precipitation_sum"][0],
            "rain_chance_pct": dy["precipitation_probability_max"][0],
            "uv_max": dy["uv_index_max"][0],
            "sunrise": dy["sunrise"][0][11:16], "sunset": dy["sunset"][0][11:16],
            "wind_max_kmh": dy["wind_speed_10m_max"][0],
        },
        "air": air,
    }


# =============================================================================
# GROQ  (model discovery, probing, advice generation)
# =============================================================================

def groq_headers(key):
    return {"Authorization": "Bearer " + key}


def groq_list_models(key):
    data = http_json(GROQ_BASE + "/models", headers=groq_headers(key), retries=2)
    return [m for m in data.get("data", []) if m.get("active", True)]


def is_chat_model(model_id):
    low = model_id.lower()
    return not any(marker in low for marker in NON_CHAT_MARKERS)


def rank_models(models):
    ids = [m["id"] for m in models if is_chat_model(m["id"])]
    ordered = [m for m in PREFERRED_MODELS if m in ids]
    ordered += sorted(i for i in ids if i not in ordered)
    return ordered


def groq_chat(key, model, messages, max_tokens=2000, json_mode=False, timeout=60):
    payload = {"model": model, "messages": messages, "temperature": 0.2,
               "max_completion_tokens": max_tokens}
    if model.startswith("openai/gpt-oss"):
        payload["reasoning_effort"] = "low"
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    try:
        out = http_json(GROQ_BASE + "/chat/completions", "POST", groq_headers(key),
                        payload, timeout=timeout)
    except ApiError as exc:
        if json_mode and exc.status == 400:       # model rejects JSON mode, retry plain
            payload.pop("response_format", None)
            out = http_json(GROQ_BASE + "/chat/completions", "POST", groq_headers(key),
                            payload, timeout=timeout)
        else:
            raise
    return (out["choices"][0]["message"].get("content") or "").strip()


def probe_model(key, model):
    started = time.perf_counter()
    try:
        groq_chat(key, model, [{"role": "user", "content": "Reply with the single word OK."}],
                  max_tokens=128, timeout=30)
        return True, time.perf_counter() - started, "working"
    except ApiError as exc:
        status = "rate limited" if exc.status == 429 else str(exc)[:70]
        return False, time.perf_counter() - started, status


def check_models(secrets):
    header("GROQ MODEL CHECK")
    key = secrets.groq()
    print("Fetching live model list ...")
    models = groq_list_models(key)
    ranked = rank_models(models)
    skipped = len(models) - len(ranked)
    print("%d active models found, %d chat candidates (%d audio/guard/system models skipped)\n"
          % (len(models), len(ranked), skipped))
    print("%-38s %-9s %s" % ("Model", "Time", "Result"))
    line()
    working = []
    for model in ranked:
        ok, secs, note = probe_model(key, model)
        print("%-38s %-9s %s" % (model[:38], "%.2fs" % secs, note))
        if ok:
            working.append(model)
    line()
    if working:
        SESSION["model"] = working[0]
        print("Selected model: %s" % working[0])
    else:
        print("No working chat model found. Check the API key, quota and network.")
    return working


def candidate_models(key):
    try:
        ranked = rank_models(groq_list_models(key))
    except ApiError:
        ranked = list(PREFERRED_MODELS)
    if SESSION["model"] in ranked:
        ranked.remove(SESSION["model"])
        ranked.insert(0, SESSION["model"])
    return ranked


ADVICE_SYSTEM = (
    "You are a precise travel and commute advisor. You receive live weather data for one "
    "location and must produce practical guidance for someone about to travel by road. "
    "Use only the data supplied, do not invent numbers. Write plain professional English, "
    "short sentences, no emojis, no markdown. Respond with ONE JSON object and nothing else, "
    "using exactly this schema:\n"
    '{"headline": "max 16 words",'
    ' "summary": "2 to 3 sentences on the day ahead",'
    ' "umbrella": {"needed": "Yes | No | Carry as precaution", "detail": "one sentence"},'
    ' "vehicle": {"recommendation": "Car | Bike | Either", "detail": "one or two sentences '
    'covering rain, wind, visibility, heat and road grip"},'
    ' "clothing": "one sentence",'
    ' "sun_and_health": "one or two sentences using UV, heat index feel and air quality if present",'
    ' "best_time_to_travel": "specific hours from the hourly data",'
    ' "precautions": ["up to 4 short, specific items"]}'
)


def extract_json(text):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in model output")
    return json.loads(text[start:end + 1])


def normalize_advice(raw):
    def pick(value, options, default):
        v = clean(value)
        for opt in options:
            if v.lower().startswith(opt.lower()):
                return opt
        return default

    umb = raw.get("umbrella", {}) if isinstance(raw.get("umbrella"), dict) else {}
    veh = raw.get("vehicle", {}) if isinstance(raw.get("vehicle"), dict) else {}
    precautions = raw.get("precautions", [])
    if not isinstance(precautions, list):
        precautions = [precautions]
    return {
        "headline": clean(raw.get("headline")),
        "summary": clean(raw.get("summary")),
        "umbrella": {"needed": pick(umb.get("needed"), ["Yes", "No", "Carry as precaution"],
                                    "Carry as precaution"),
                     "detail": clean(umb.get("detail"))},
        "vehicle": {"recommendation": pick(veh.get("recommendation"), ["Car", "Bike", "Either"],
                                           "Either"),
                    "detail": clean(veh.get("detail"))},
        "clothing": clean(raw.get("clothing")),
        "sun_and_health": clean(raw.get("sun_and_health")),
        "best_time_to_travel": clean(raw.get("best_time_to_travel")),
        "precautions": [clean(p) for p in precautions if clean(p)][:4],
    }


def rule_based_advice(snap):
    """Deterministic fallback so the mail still goes out if every Groq model fails."""
    hrs, cur, today = snap["hourly"], snap["current"], snap["today"]
    max_pop = max([h["rain_chance_pct"] or 0 for h in hrs] or [0])
    total_mm = sum(h["rain_mm"] or 0 for h in hrs)
    gust = max([h["gust_kmh"] or 0 for h in hrs] + [cur["gust_kmh"] or 0])
    min_vis = min([h["visibility_km"] for h in hrs if h["visibility_km"] is not None] or [99])
    uv = today["uv_max"] or 0
    hot = (cur["feels_like_c"] or 0) >= 35

    if max_pop >= 50 or total_mm >= 1:
        umb = ("Yes", "Rain is likely within the next 12 hours (up to %d%% chance)." % max_pop)
    elif max_pop >= 25 or uv >= 8:
        umb = ("Carry as precaution", "Rain chance is %d%% and UV reaches %s; an umbrella helps "
               "against both." % (max_pop, num(uv, nd=0)))
    else:
        umb = ("No", "Rain chance stays low at %d%%." % max_pop)

    if max_pop >= 60 or gust >= 45 or min_vis < 1.0:
        veh = ("Car", "Wet roads, strong gusts or low visibility make a two wheeler less safe.")
    elif max_pop < 30 and gust < 35 and not hot:
        veh = ("Bike", "Dry, calm conditions suit a two wheeler.")
    else:
        veh = ("Either", "Conditions are acceptable for both; prefer a car if you want protection "
               "from heat or a passing shower.")

    best = [h for h in hrs if (h["rain_chance_pct"] or 0) < 30]
    best_text = ("%s to %s has the lowest rain risk." % (best[0]["time"], best[-1]["time"])
                 if best else "Rain risk is elevated throughout the next 12 hours.")
    return {
        "headline": "%s, %s C now, rain chance up to %d%%" % (cur["condition"],
                                                             num(cur["temp_c"]), max_pop),
        "summary": ("Current conditions are %s at %s C, feels like %s C. Expected high is %s C "
                    "and low is %s C today." % (cur["condition"].lower(), num(cur["temp_c"]),
                                                num(cur["feels_like_c"]), num(today["max_c"]),
                                                num(today["min_c"]))),
        "umbrella": {"needed": umb[0], "detail": umb[1]},
        "vehicle": {"recommendation": veh[0], "detail": veh[1]},
        "clothing": ("Light breathable clothing, add a rain jacket if the umbrella is needed."
                     if (cur["temp_c"] or 0) >= 24 else "Wear a light layer."),
        "sun_and_health": "Peak UV today is %s. Use sunscreen and drink water during long trips."
                          % num(uv, nd=0),
        "best_time_to_travel": best_text,
        "precautions": ["Keep headlights on in poor visibility.",
                        "Reduce speed on wet roads."] if max_pop >= 40 else
                       ["Carry drinking water on longer trips."],
    }


def generate_advice(snap, secrets, log=print):
    key = secrets.groq()
    compact = {k: snap[k] for k in ("location", "observed_at", "current", "hourly", "today", "air")}
    messages = [{"role": "system", "content": ADVICE_SYSTEM},
                {"role": "user", "content": "Current local time: %s. Weather data (units: Celsius, "
                 "km/h, mm, km, hPa):\n%s" % (now().strftime("%Y-%m-%d %H:%M"),
                                              json.dumps(compact, separators=(",", ":")))}]
    tried = 0
    for model in candidate_models(key):
        if tried >= 4:
            break
        tried += 1
        try:
            raw = groq_chat(key, model, messages, max_tokens=2500, json_mode=True)
            advice = normalize_advice(extract_json(raw))
            if not advice["summary"]:
                raise ValueError("empty advice")
            SESSION["model"] = model
            return advice, model
        except (ApiError, ValueError, KeyError) as exc:
            log("    model %s failed (%s), trying next" % (model, str(exc)[:80]))
    log("    all Groq models failed, using rule based guidance")
    return rule_based_advice(snap), "rule-based fallback"


# =============================================================================
# E-MAIL TEMPLATE  (tables only, neutral colours, no emojis)
# =============================================================================

C_TEXT, C_BORDER, C_HEAD, C_LABEL, C_MUTED = "#222222", "#cfcfcf", "#e9e9e9", "#f6f6f6", "#666666"
TD = "padding:8px 10px;border:1px solid %s;font-size:13px;line-height:1.45;color:%s;" % (C_BORDER, C_TEXT)


def h_section(title, body_rows, cols=2):
    return ('<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;margin-top:18px;">'
            '<tr><td colspan="%d" style="padding:8px 10px;background:%s;border:1px solid %s;'
            'font-size:12px;font-weight:bold;letter-spacing:0.6px;text-transform:uppercase;'
            'color:%s;">%s</td></tr>%s</table>' % (cols, C_HEAD, C_BORDER, C_TEXT, esc(title), body_rows))


def h_kv(rows):
    out = []
    for label, value in rows:
        out.append('<tr><td style="%swidth:34%%;background:%s;font-weight:bold;vertical-align:top;">%s</td>'
                   '<td style="%svertical-align:top;">%s</td></tr>' % (TD, C_LABEL, esc(label), TD, value))
    return "".join(out)


def h_grid(headers, rows):
    head = "".join('<td style="%sbackground:%s;font-weight:bold;">%s</td>' % (TD, C_LABEL, esc(h))
                   for h in headers)
    body = "".join("<tr>%s</tr>" % "".join('<td style="%s">%s</td>' % (TD, esc(c)) for c in r)
                   for r in rows)
    return "<tr>%s</tr>%s" % (head, body)


def render_email(snap, adv, model, generated):
    cur, today, air = snap["current"], snap["today"], snap["air"]
    umb, veh = adv["umbrella"], adv["vehicle"]

    advisory = [
        ("Umbrella", "<b>%s</b>. %s" % (esc(umb["needed"]), esc(umb["detail"]))),
        ("Vehicle", "<b>%s</b>. %s" % (esc(veh["recommendation"]), esc(veh["detail"]))),
        ("Clothing", esc(adv["clothing"])),
        ("Sun and health", esc(adv["sun_and_health"])),
        ("Best time to travel", esc(adv["best_time_to_travel"])),
    ]
    if adv["precautions"]:
        advisory.append(("Precautions", "<br>".join("- " + esc(p) for p in adv["precautions"])))

    now_rows = [
        ("Condition", esc(cur["condition"])),
        ("Temperature", esc("%s (feels like %s)" % (num(cur["temp_c"], "C", 1), num(cur["feels_like_c"], "C", 1)))),
        ("Humidity / Cloud cover", esc("%s / %s" % (num(cur["humidity_pct"], "%"), num(cur["cloud_pct"], "%")))),
        ("Wind", esc("%s %s, gusts %s" % (num(cur["wind_kmh"], "km/h"), cur["wind_dir"], num(cur["gust_kmh"], "km/h")))),
        ("Precipitation (now)", esc(num(cur["rain_mm"], "mm", 1))),
        ("Pressure", esc(num(cur["pressure_hpa"], "hPa"))),
    ]
    if air:
        now_rows.append(("Air quality", esc("US AQI %s (%s), PM2.5 %s, PM10 %s" % (
            num(air["us_aqi"]), aqi_label(air["us_aqi"]), num(air["pm2_5"], "ug/m3"), num(air["pm10"], "ug/m3")))))

    day_rows = [
        ("Outlook", esc(today["condition"])),
        ("High / Low", esc("%s / %s" % (num(today["max_c"], "C", 1), num(today["min_c"], "C", 1)))),
        ("Rain (total / max chance)", esc("%s / %s" % (num(today["rain_mm"], "mm", 1), num(today["rain_chance_pct"], "%")))),
        ("Peak UV index", esc(num(today["uv_max"], nd=1))),
        ("Peak wind", esc(num(today["wind_max_kmh"], "km/h"))),
        ("Sunrise / Sunset", esc("%s / %s" % (today["sunrise"], today["sunset"]))),
    ]

    hourly = [[h["time"], h["condition"], num(h["temp_c"], "C", 1),
               num(h["rain_chance_pct"], "%"), num(h["rain_mm"], "mm", 1),
               num(h["wind_kmh"], "km/h"), num(h["visibility_km"], "km", 1), num(h["uv"], nd=0)]
              for h in snap["hourly"]]

    page = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width, initial-scale=1"><title>Weather and Travel Advisory</title></head>'
        '<body style="margin:0;padding:0;background:#ffffff;font-family:Arial,Helvetica,sans-serif;color:%s;">'
        '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr><td align="center" '
        'style="padding:20px 10px;"><table role="presentation" cellpadding="0" cellspacing="0" '
        'style="width:680px;max-width:100%%;border-collapse:collapse;"><tr><td>'
        '<div style="font-size:20px;font-weight:bold;">Weather and Travel Advisory</div>'
        '<div style="font-size:13px;color:%s;padding:4px 0 10px;border-bottom:2px solid #444444;">%s | '
        'Observed %s (%s)</div>'
        '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;margin-top:18px;">'
        '<tr><td style="%sbackground:%s;"><b>%s</b><br>%s</td></tr></table>'
        '%s%s%s%s'
        '<div style="font-size:11px;color:%s;margin-top:18px;border-top:1px solid %s;padding-top:8px;line-height:1.5;">'
        'Coordinates %.4f, %.4f (model grid %.4f, %.4f, elevation %s). Weather data: Open-Meteo. '
        'Guidance: %s. Generated %s. This is an automated advisory; verify local conditions before travel.'
        '</div></td></tr></table></td></tr></table></body></html>'
    ) % (
        C_TEXT, C_MUTED, esc(snap["location"]), esc(snap["observed_at"]), esc(snap["timezone"]),
        TD, C_LABEL, esc(adv["headline"]), esc(adv["summary"]),
        h_section("Travel guidance", h_kv(advisory)),
        h_section("Current conditions", h_kv(now_rows)),
        h_section("Next 12 hours", h_grid(["Time", "Condition", "Temp", "Rain chance", "Rain", "Wind",
                                           "Visibility", "UV"], hourly), cols=8),
        h_section("Today at a glance", h_kv(day_rows)),
        C_MUTED, C_BORDER, snap["lat"], snap["lon"], snap["grid_lat"] or 0, snap["grid_lon"] or 0,
        esc(num(snap["elevation_m"], "m")), esc(model), esc(generated),
    )

    t = ["WEATHER AND TRAVEL ADVISORY", "%s | Observed %s" % (snap["location"], snap["observed_at"]), "",
         adv["headline"], adv["summary"], "", "TRAVEL GUIDANCE"]
    t += ["Umbrella: %s. %s" % (umb["needed"], umb["detail"]),
          "Vehicle: %s. %s" % (veh["recommendation"], veh["detail"]),
          "Clothing: " + adv["clothing"], "Sun and health: " + adv["sun_and_health"],
          "Best time to travel: " + adv["best_time_to_travel"]]
    t += ["Precaution: " + p for p in adv["precautions"]]
    t += ["", "CURRENT CONDITIONS"] + ["%s: %s" % (k, re.sub("<[^>]+>", "", html.unescape(v))) for k, v in now_rows]
    t += ["", "NEXT 12 HOURS", "Time | Condition | Temp | Rain chance | Rain | Wind | Visibility | UV"]
    t += [" | ".join(r) for r in hourly]
    t += ["", "TODAY AT A GLANCE"] + ["%s: %s" % (k, html.unescape(v)) for k, v in day_rows]
    t += ["", "Source: Open-Meteo. Guidance: %s. Generated %s." % (model, generated)]
    return page, "\n".join(t)


def make_message(sender, receivers, subject, text, html_body):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(receivers)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    return msg


def failure_message(sender, receivers, error):
    stamp = now().strftime("%Y-%m-%d %H:%M:%S")
    text = ("Weather and Travel Advisory\n\nThe scheduled report for %s could not be produced at %s.\n"
            "Reason: %s\nThe next scheduled run is unaffected." % (LOCATION_NAME, stamp, error))
    body = ('<html><body style="font-family:Arial,Helvetica,sans-serif;color:%s;"><table cellpadding="0" '
            'cellspacing="0" style="border-collapse:collapse;width:600px;max-width:100%%;">'
            '<tr><td style="%sbackground:%s;font-weight:bold;">Weather and Travel Advisory - report unavailable</td></tr>'
            '<tr><td style="%s">The scheduled report for %s could not be produced at %s.<br>Reason: %s<br>'
            'The next scheduled run is unaffected.</td></tr></table></body></html>'
            % (C_TEXT, TD, C_HEAD, TD, esc(LOCATION_NAME), esc(stamp), esc(error)))
    return make_message(sender, receivers, "Weather advisory unavailable - " + stamp, text, body)


# =============================================================================
# MAIL TRANSPORT  (Gmail SMTP)
# =============================================================================

class Mailer:
    def __init__(self, user, password):
        self.user, self.password, self.server = user, password, None

    def connect(self):
        self.close()
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30)
        server.ehlo()
        server.starttls(context=ssl.create_default_context())
        server.ehlo()
        server.login(self.user, self.password)
        self.server = server

    def send(self, msg):
        last = None
        for _ in range(3):
            try:
                if self.server is None:
                    self.connect()
                self.server.send_message(msg)
                return
            except smtplib.SMTPAuthenticationError:
                raise
            except Exception as exc:                      # stale connection etc.
                last = exc
                self.close()
                time.sleep(1)
        raise last

    def close(self):
        if self.server is not None:
            try:
                self.server.quit()
            except Exception:
                pass
            self.server = None


def explain_smtp_error(exc):
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return ("Gmail rejected the login. Use a 16 character App Password (Google Account > Security > "
                "2-Step Verification > App passwords), not your normal password.")
    return str(exc)


# =============================================================================
# PIPELINE
# =============================================================================

def build_report(secrets, state, log=print):
    """Fetch weather, generate guidance and render the mail. Returns a dict."""
    log("  [1/3] Fetching weather from Open-Meteo ...")
    snap = fetch_weather()
    c = snap["current"]
    log("        %s | %s C (feels %s C) | wind %s km/h | %s" % (
        snap["location"], num(c["temp_c"], nd=1), num(c["feels_like_c"], nd=1),
        num(c["wind_kmh"]), c["condition"]))
    log("  [2/3] Generating travel guidance with Groq ...")
    advice, model = generate_advice(snap, secrets, log)
    log("        guidance by: %s" % model)
    log("  [3/3] Building e-mail ...")
    generated = now().strftime("%Y-%m-%d %H:%M:%S %Z").strip()
    html_body, text_body = render_email(snap, advice, model, generated)
    subject = "Weather and Travel Advisory - %s - %s" % (
        LOCATION_NAME.split(",")[0], now().strftime("%d %b %Y %H:%M"))
    return {"snap": snap, "advice": advice, "model": model, "html": html_body,
            "text": text_body, "subject": subject}


def package(report, secrets, state):
    sender, _ = secrets.gmail()
    return make_message(sender, split_emails(ensure_receiver(state)), report["subject"],
                        report["text"], report["html"])


def action_send_now(secrets, state):
    header("SEND WEATHER MAIL NOW")
    secrets.groq()
    sender, password = secrets.gmail()
    ensure_receiver(state)
    try:
        report = build_report(secrets, state)
        msg = package(report, secrets, state)
        print("  Sending to %s ..." % state["receiver"])
        mailer = Mailer(sender, password)
        mailer.send(msg)
        mailer.close()
        print("  Sent at %s" % now().strftime("%H:%M:%S.%f")[:-3])
    except (ApiError, smtplib.SMTPException, OSError, RuntimeError, KeyError) as exc:
        print("\n  Failed: %s" % explain_smtp_error(exc))


def action_preview(secrets, state):
    header("PREVIEW (nothing is sent)")
    secrets.groq()
    try:
        report = build_report(secrets, state)
    except (ApiError, RuntimeError, KeyError) as exc:
        print("\n  Failed: %s" % exc)
        return
    PREVIEW_FILE.write_text(report["html"], encoding="utf-8")
    adv = report["advice"]
    print()
    line()
    print("  Headline : %s" % adv["headline"])
    print("  Umbrella : %s - %s" % (adv["umbrella"]["needed"], adv["umbrella"]["detail"]))
    print("  Vehicle  : %s - %s" % (adv["vehicle"]["recommendation"], adv["vehicle"]["detail"]))
    print("  Best time: %s" % adv["best_time_to_travel"])
    line()
    print("  Full HTML preview saved to: %s" % PREVIEW_FILE)
    if ask("  Open it in your browser? [y/N]: ").lower() == "y":
        webbrowser.open(PREVIEW_FILE.as_uri())


def action_test_smtp(secrets, state):
    header("GMAIL LOGIN TEST")
    sender, password = secrets.gmail()
    mailer = Mailer(sender, password)
    try:
        print("  Connecting to %s:%d ..." % (SMTP_HOST, SMTP_PORT))
        mailer.connect()
        print("  Login successful for %s" % sender)
    except Exception as exc:
        print("  Failed: %s" % explain_smtp_error(exc))
    finally:
        mailer.close()


# =============================================================================
# PRECISE SCHEDULER
# =============================================================================

def next_run(schedule, after=None):
    after = after or now()
    best = None
    for t in schedule:
        h, m, s = (int(x) for x in t.split(":"))
        for day in (0, 1):
            cand = (after + timedelta(days=day)).replace(hour=h, minute=m, second=s, microsecond=0)
            if cand > after:
                if best is None or cand < best:
                    best = cand
                break
    return best


def fmt_delta(seconds):
    seconds = int(max(0, seconds))
    return "%02d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)


def wait_until(target, label=None):
    """Sleep until `target` with millisecond accuracy: coarse sleep, then halving, then spin."""
    last_shown = -1
    while True:
        remaining = (target - now()).total_seconds()
        if remaining <= 0:
            if label:
                print()
            return
        if label and remaining > 1:
            shown = int(remaining)
            if shown != last_shown:
                last_shown = shown
                sys.stdout.write("\r  %s in %s   " % (label, fmt_delta(remaining)))
                sys.stdout.flush()
        if remaining > 1.0:
            time.sleep(min(0.25, remaining - 1.0))
        elif remaining > 0.002:
            time.sleep(remaining / 2)
        # under 2 ms: busy spin for the final instant


def action_scheduler(secrets, state):
    header("SCHEDULER")
    if not state["schedule"]:
        print("  No schedule times set. Add one from the schedule menu first.")
        return
    secrets.groq()
    sender, password = secrets.gmail()
    ensure_receiver(state)
    print("  Timezone : %s" % (TIMEZONE if TZ else "system"))
    print("  Times    : %s" % ", ".join(state["schedule"]))
    print("  Receiver : %s" % state["receiver"])
    print("  Prepare  : %d seconds before each trigger" % PREP_LEAD_SECONDS)
    print("  Press Ctrl+C to stop and return to the menu.\n")

    mailer = Mailer(sender, password)
    try:
        while True:
            target = next_run(state["schedule"])
            print("  Next trigger: %s" % target.strftime("%Y-%m-%d %H:%M:%S %Z"))
            prep_at = target - timedelta(seconds=PREP_LEAD_SECONDS)
            if now() < prep_at:
                wait_until(prep_at, "Preparation starts")
            print("  Preparing report for %s ..." % target.strftime("%H:%M:%S"))
            receivers = split_emails(state["receiver"])
            try:
                report = build_report(secrets, state)
                msg = make_message(sender, receivers, report["subject"], report["text"], report["html"])
            except Exception as exc:
                print("  Report failed: %s - a notice mail will be sent instead." % exc)
                msg = failure_message(sender, receivers, str(exc))
            try:
                mailer.connect()
                print("  SMTP login ready.")
            except Exception as exc:
                print("  SMTP pre-login failed (%s); will retry at trigger time." % explain_smtp_error(exc))
                mailer.close()

            wait_until(target, "Sending")
            fired = now()
            try:
                mailer.send(msg)
                done = now()
                print("  Triggered at %s | delivered to SMTP at %s | target %s" % (
                    fired.strftime("%H:%M:%S.%f")[:-3], done.strftime("%H:%M:%S.%f")[:-3],
                    target.strftime("%H:%M:%S")))
            except Exception as exc:
                print("  SEND FAILED: %s" % explain_smtp_error(exc))
            mailer.close()
            print()
    except KeyboardInterrupt:
        print("\n  Scheduler stopped.")
    finally:
        mailer.close()


def action_schedule_menu(state):
    while True:
        header("SCHEDULE TIMES")
        if state["schedule"]:
            for i, t in enumerate(state["schedule"], 1):
                print("  %d. %s" % (i, t))
            nxt = next_run(state["schedule"])
            print("\n  Next run: %s (in %s)" % (nxt.strftime("%Y-%m-%d %H:%M:%S"),
                                              fmt_delta((nxt - now()).total_seconds())))
        else:
            print("  (empty)")
        print("\n  A. Add time    R. Remove time    C. Clear all    B. Back")
        choice = ask("  Choose: ").lower()
        if choice == "a":
            raw = ask("  Time as HH:MM or HH:MM:SS (24 hour): ")
            norm = normalize_time(raw)
            if not norm:
                print("  Invalid time.")
                continue
            state["schedule"] = sorted(set(state["schedule"]) | {norm})
            save_state(state)
            print("  Added %s" % norm)
        elif choice == "r":
            raw = ask("  Number or time to remove: ")
            target = None
            if raw.isdigit() and 1 <= int(raw) <= len(state["schedule"]):
                target = state["schedule"][int(raw) - 1]
            elif normalize_time(raw) in state["schedule"]:
                target = normalize_time(raw)
            if target:
                state["schedule"].remove(target)
                save_state(state)
                print("  Removed %s" % target)
            else:
                print("  Not found.")
        elif choice == "c":
            if ask("  Remove all times? [y/N]: ").lower() == "y":
                state["schedule"] = []
                save_state(state)
        elif choice in ("b", ""):
            return


def action_receiver(state):
    header("RECEIVER")
    print("  Current: %s" % (state["receiver"] or "(not set)"))
    value = ask("  New address(es), comma separated (Enter to keep): ")
    if not value:
        return
    if valid_emails(value):
        state["receiver"] = ", ".join(split_emails(value))
        save_state(state)
        print("  Saved.")
    else:
        print("  Invalid address, nothing changed.")


def action_settings(secrets, state):
    header("SETTINGS")
    def flag(name, inline):
        return "set" if (os.environ.get(name) or inline or name in secrets.values) else "missing (will prompt)"
    print("  Location     : %s" % LOCATION_NAME)
    print("  Coordinates  : %.4f, %.4f" % (LATITUDE, LONGITUDE))
    print("  Timezone     : %s%s" % (TIMEZONE, "" if TZ else " (not found, using system)"))
    print("  Now          : %s" % now().strftime("%Y-%m-%d %H:%M:%S %Z"))
    print("  Schedule     : %s" % (", ".join(state["schedule"]) or "(empty)"))
    print("  Receiver     : %s" % (state["receiver"] or "(not set)"))
    print("  Groq key     : %s" % flag("GROQ_API_KEY", GROQ_API_KEY))
    print("  Gmail sender : %s" % flag("GMAIL_ADDRESS", GMAIL_ADDRESS))
    print("  Gmail pass   : %s" % flag("GMAIL_APP_PASSWORD", GMAIL_APP_PASSWORD))
    print("  Active model : %s" % (SESSION["model"] or "not selected yet"))
    print("  Config file  : %s" % STATE_FILE)
    print("\n  Coordinates and location name are edited at the top of app.py.")


# =============================================================================
# MAIN MENU
# =============================================================================

MENU = """
  1. Start scheduler (send mail at the scheduled times)
  2. Send weather mail now
  3. Preview mail (no sending)
  4. Manage schedule times
  5. Check Groq models
  6. Test Gmail login
  7. Change receiver
  8. Show settings
  0. Exit
"""


def main():
    load_dotenv()
    secrets, state = Secrets(), load_state()
    header("WEATHER TRAVEL AGENT")
    print("  %s  (%.4f, %.4f)" % (LOCATION_NAME, LATITUDE, LONGITUDE))
    print("  Local time: %s" % now().strftime("%A, %d %B %Y %H:%M:%S %Z"))
    while True:
        print(MENU)
        choice = ask("  Select an option: ")
        try:
            if choice == "1":
                action_scheduler(secrets, state)
            elif choice == "2":
                action_send_now(secrets, state)
            elif choice == "3":
                action_preview(secrets, state)
            elif choice == "4":
                action_schedule_menu(state)
            elif choice == "5":
                check_models(secrets)
            elif choice == "6":
                action_test_smtp(secrets, state)
            elif choice == "7":
                action_receiver(state)
            elif choice == "8":
                action_settings(secrets, state)
            elif choice == "0":
                print("  Goodbye.")
                return
            else:
                print("  Please enter a number from the menu.")
        except KeyboardInterrupt:
            print("\n  Cancelled.")
        except (ApiError, RuntimeError) as exc:
            print("\n  Error: %s" % exc)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n  Goodbye.")
