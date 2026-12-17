"""Terminal + email AI weather agent. See README.md."""
import email, html, imaplib, json, os, re, smtplib, sqlite3, ssl, time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.policy import default as email_policy
from email.utils import parseaddr
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from bs4 import BeautifulSoup
from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")


def env(name, fallback=""):
    return os.getenv(name, "").strip() or fallback


TZ = ZoneInfo(env("DEFAULT_TIMEZONE", "Asia/Kolkata"))
DB = BASE / "weather.db"
ADDRESS = env("EMAIL_ADDRESS").lower()
PASSWORD = env("EMAIL_APP_PASSWORD").replace(" ", "")
AUTHORIZED = [a.strip().lower() for a in env("AUTHORIZED_EMAIL").split(",") if a.strip()]
IMD_URL = env("IMD_URL", "https://city.imd.gov.in/citywx/city_weather_test.php?id=43321")
IMD_STATION = env("IMD_STATION", "11.0331,77.0497")
NEWS_API_KEY = env("NEWS_API_KEY", "")
NEWS_SOURCE_INTERNATIONAL = env("NEWS_SOURCE_INTERNATIONAL", "bbc-news")
NEWS_SOURCE_INDIAN = env("NEWS_SOURCE_INDIAN", "times-of-india")
scheduler = BackgroundScheduler(timezone=TZ)


def log(message):
    print(f"[{datetime.now(TZ):%H:%M:%S}] {message}")


# ---------- SQLite ----------
def db(sql, args=()):
    """Run one statement; return (rows, changed_count, new_id)."""
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        with con:
            cur = con.execute(sql, args)
            return cur.fetchall(), cur.rowcount, cur.lastrowid
    finally:
        con.close()


def init_db():
    db("""CREATE TABLE IF NOT EXISTS schedules(id INTEGER PRIMARY KEY AUTOINCREMENT,
       recurrence TEXT, time TEXT, date TEXT, forecast TEXT, lat REAL, lon REAL,
       place TEXT, recipient TEXT, active INTEGER DEFAULT 1, last_run TEXT)""")
    db("CREATE TABLE IF NOT EXISTS processed(message_id TEXT PRIMARY KEY)")
    db("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")


# ---------- Groq ----------
def groq(system, user, as_json=False):
    if not env("GROQ_API_KEY"):
        raise ValueError("GROQ_API_KEY is missing in .env")
    model = env("GROQ_MODEL", "openai/gpt-oss-20b")
    body = {"model": model, "temperature": 0, "max_completion_tokens": 700,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}]}
    if "gpt-oss" in model:
        body["reasoning_effort"] = "low"
    if as_json:
        body["response_format"] = {"type": "json_object"}
    r = requests.post("https://api.groq.com/openai/v1/chat/completions", json=body,
                      headers={"Authorization": "Bearer " + env("GROQ_API_KEY")}, timeout=30)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()


def parse_instruction(text):
    system = f"""Convert a weather instruction to JSON. Now: {datetime.now(TZ):%Y-%m-%d %H:%M %A}.
Keys: action (weather|email|schedule|list|cancel|clarify), location (city or null),
latitude, longitude, time (24h HH:MM or null), date (delivery YYYY-MM-DD or null),
forecast (today|tomorrow, relative to the delivery date), recurrence (once|daily|null),
schedule_id (number or null), question (null unless action is clarify).
"every morning at 7" is daily 07:00. "tonight at 8" is once, today, 20:00.
Use action "email" when the user asks to email/send the weather right now without a future schedule time.
Use clarify when a schedule has a recurring or future intent with no clear time, the request is ambiguous,
unrelated, or needs a forecast beyond tomorrow or weekly recurrence. Never guess."""
    return json.loads(groq(system, text, as_json=True))


def validate(i):
    """Return an error/clarification message, or None if the intent is safe to run."""
    action = i.get("action")
    if action == "clarify":
        return i.get("question") or "Please rephrase your request."
    if action not in ("weather", "email", "schedule", "list", "cancel"):
        return "I did not understand that request."
    lat, lon = i.get("latitude"), i.get("longitude")
    if (lat is None) != (lon is None):
        return "Please give both latitude and longitude."
    if lat is not None:
        try:
            if not (-90 <= float(lat) <= 90 and -180 <= float(lon) <= 180):
                return "Those coordinates are out of range."
        except (TypeError, ValueError):
            return "Coordinates must be numbers."
    if i.get("forecast") not in (None, "today", "tomorrow"):
        return "I can report only today or tomorrow."
    if action == "schedule":
        if i.get("recurrence") not in ("once", "daily"):
            return "Should this run once or daily?"
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(i.get("time"))):
            return "What time should I send it?"
        if i["recurrence"] == "once":
            try:
                if run_time(i["date"], i["time"]) <= datetime.now(TZ):
                    return "That time has passed. Please give a future date and time."
            except (KeyError, TypeError, ValueError):
                return "On which date should I send it?"
    return None


def run_time(date, clock):
    return datetime.strptime(f"{date} {clock}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


# ---------- Location and weather ----------
def get_json(url, params):
    r = requests.get(url, params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def set_coordinates(lat, lon):
    lat, lon = float(lat), float(lon)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Coordinates out of range")
    db("REPLACE INTO settings VALUES('coords',?)", (f"{lat},{lon}",))


def resolve(i):
    if i.get("latitude") is not None:
        lat, lon = float(i["latitude"]), float(i["longitude"])
        return lat, lon, f"{lat}, {lon}"
    city = i.get("location")
    home = env("DEFAULT_LOCATION", "Coimbatore")
    if not city or city.lower() == home.lower():
        saved = db("SELECT value FROM settings WHERE key='coords'")[0]
        if saved:
            lat, lon = map(float, saved[0]["value"].split(","))
            return lat, lon, f"saved location ({lat}, {lon})"
        if env("DEFAULT_LATITUDE") and env("DEFAULT_LONGITUDE"):
            return float(env("DEFAULT_LATITUDE")), float(env("DEFAULT_LONGITUDE")), home
        city = home
    found = get_json("https://geocoding-api.open-meteo.com/v1/search",
                     {"name": city, "count": 1}).get("results")
    if not found:
        raise ValueError(f"City '{city}' not found. Please send coordinates.")
    g = found[0]
    place = ", ".join(filter(None, [g["name"], g.get("admin1"), g.get("country")]))
    return g["latitude"], g["longitude"], place


def fetch_weather(lat, lon):
    return get_json("https://api.open-meteo.com/v1/forecast", {
        "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 2,
        "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
        "hourly": "temperature_2m,relative_humidity_2m,precipitation_probability",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max,wind_speed_10m_max,uv_index_max"})


def fetch_imd(lat, lon, day):
    """Fetch official IMD city forecast; return (data_dict_or_None, status_message)."""
    s_lat, s_lon = map(float, IMD_STATION.split(","))
    if abs(lat - s_lat) > 0.3 or abs(lon - s_lon) > 0.3:
        return None, "IMD: not used (location is away from the configured IMD station)."
    try:
        r = requests.get(IMD_URL, timeout=20,
                         headers={"User-Agent": "PersonalWeatherAgent/1.0"})
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        issued = re.search(r"Dated\s*:\s*([A-Za-z]{3} \d{1,2}, \d{4})",
                           soup.get_text(" ", strip=True))
        if not issued:
            return None, "IMD: page format not recognised; no IMD data used."
        issued_date = datetime.strptime(issued[1], "%b %d, %Y").date()
        if abs((datetime.now(TZ).date() - issued_date).days) > 1:
            return None, f"IMD: page is out of date (dated {issued_date}); not used."
        for row in soup.find_all("tr"):
            c = [x.get_text(" ", strip=True) for x in row.find_all("td", recursive=False)]
            if len(c) >= 4 and c[0].lower() == day.strftime("%d-%b").lower():
                data = {"issued": issued_date.strftime("%d %b %Y"),
                        "min": c[1], "max": c[2], "summary": c[3], "url": IMD_URL}
                msg = (f"IMD forecast (issued {issued_date}): {c[3]}, "
                       f"min {c[1]} °C, max {c[2]} °C\nSource: {IMD_URL}")
                return data, msg
        return None, "IMD: no row for the requested date."
    except (requests.RequestException, ValueError) as e:
        return None, f"IMD: unavailable ({type(e).__name__})."


def scrape_imd(lat, lon, day):
    """Scrape the official IMD city forecast with BeautifulSoup (near the station only)."""
    return fetch_imd(lat, lon, day)[1]


def describe(code):
    if code is None:
        return "Unknown"
    for limit, text in ((0, "Clear"), (1, "Mainly clear"), (2, "Partly cloudy"), (3, "Overcast"),
                        (48, "Fog"), (57, "Drizzle"), (67, "Rain"), (77, "Snow"),
                        (82, "Rain showers"), (86, "Snow showers"), (99, "Thunderstorm")):
        if code <= limit:
            return text
    return "Unknown"


def weather_icon(code):
    if code is None:
        return "🌡️"
    for limit, icon in ((0, "☀️"), (2, "⛅"), (3, "☁️"), (48, "🌫️"), (57, "🌦️"),
                        (67, "🌧️"), (77, "❄️"), (82, "🌧️"), (86, "🌨️"), (99, "⛈️")):
        if code <= limit:
            return icon
    return "🌡️"


def uv_label(uv):
    if uv is None:
        return ""
    for limit, label in ((2.9, "Low"), (5.9, "Moderate"), (7.9, "High"), (10.9, "Very High")):
        if uv <= limit:
            return label
    return "Extreme"


def fetch_news():
    """Fetch international and Indian news top 2 each. Returns (intl_news, indian_news)."""
    if not NEWS_API_KEY:
        return ["No API key"], ["No API key"]
    try:
        # International news
        intl_url = f"https://newsapi.org/v2/top-headlines?source={NEWS_SOURCE_INTERNATIONAL}&language=en&apiKey={NEWS_API_KEY}"
        intl_r = requests.get(intl_url, timeout=10).json()
        intl_articles = intl_r.get("articles", [])[:2]
        intl_news = [a["title"] for a in intl_articles] if intl_articles else ["No international news"]

        # Indian news
        ind_url = f"https://newsapi.org/v2/top-headlines?source={NEWS_SOURCE_INDIAN}&language=en&apiKey={NEWS_API_KEY}"
        ind_r = requests.get(ind_url, timeout=10).json()
        ind_articles = ind_r.get("articles", [])[:2]
        indian_news = [a["title"] for a in ind_articles] if ind_articles else ["No Indian news"]

        return intl_news, indian_news
    except Exception as e:
        return [f"Error fetching intl news: {e}"], [f"Error fetching Indian news: {e}"]


def format_hour_ranges(hours):
    """Collapse sorted ['06:00', '07:00', '08:00'] slots into ['06:00 - 08:00']."""
    nums = sorted({int(h[:2]) for h in hours})
    if not nums:
        return ""
    ranges, start, prev = [], nums[0], nums[0]
    for cur in nums[1:]:
        if cur == prev + 1:
            prev = cur
        else:
            ranges.append(f"{start:02d}:00" if start == prev else f"{start:02d}:00 – {prev:02d}:00")
            start = prev = cur
    ranges.append(f"{start:02d}:00" if start == prev else f"{start:02d}:00 – {prev:02d}:00")
    return ", ".join(ranges)


def advice(code, high, low, rain, wind, uv, humidity, good_hours):
    """Return concise, actionable weather tips. None values are skipped."""
    tips = []
    if rain is not None and rain >= 40:
        tips.append(f"Carry an umbrella ({rain}% rain chance).")
    if high is not None:
        if high >= 30:
            tips.append("Wear light cotton clothes.")
        elif high < 22:
            tips.append("Carry a warm layer.")
        if high >= 32:
            tips.append("Stay hydrated and drink water regularly.")
    if uv is not None and uv >= 6:
        tips.append(f"Use sun protection around midday (UV {uv}).")
    if good_hours:
        tips.append(f"Best outdoor window: {format_hour_ranges(good_hours)}.")
    return tips


def fmt_val(value, unit=""):
    return "—" if value is None else f"{value}{unit}"


def short_place(place):
    if place.startswith("saved location"):
        return "Saved Location"
    if re.fullmatch(r"-?\d+(?:\.\d+)?,\s*-?\d+(?:\.\d+)?", place.strip()):
        return place.strip()
    return place.split(",")[0].strip()


def make_weather_subject(r):
    label = "Today" if r["is_today"] else "Tomorrow"
    if r["is_today"] and r["now_temp"] is not None:
        temp = f"{r['now_temp']}°C"
    elif r["temp_min"] is not None and r["temp_max"] is not None:
        temp = f"{r['temp_min']}–{r['temp_max']}°C"
    else:
        temp = ""
    parts = [p for p in (temp, r["condition"]) if p]
    detail = f": {', '.join(parts)}" if parts else ""
    return f"{short_place(r['place'])} Weather ({label}){detail}"


def collect_report(lat, lon, place, forecast="today", question=None):
    """Fetch Open-Meteo + optional IMD + Groq summary into a structured report dict."""
    log(f"Fetching weather for {place}")
    w = fetch_weather(lat, lon)
    n = 1 if forecast == "tomorrow" else 0
    d = {k: v[n] for k, v in w["daily"].items()}
    h, now = w["hourly"], w.get("current") or {}
    date_str = d["time"]
    day_dt = datetime.strptime(date_str, "%Y-%m-%d")
    now_prefix = str(now.get("time") or "")[:13]

    all_day = [x for x in zip(h["time"], h["temperature_2m"], h["relative_humidity_2m"],
                               h["precipitation_probability"])
               if x[0].startswith(date_str)]
    daytime = [x for x in all_day if 6 <= int(x[0][11:13]) <= 19
               and (n or x[0] >= now_prefix)]
    outlook_pool = [x for x in all_day if 6 <= int(x[0][11:13]) <= 21
                    and (n or x[0] >= now_prefix)]
    if not n and not outlook_pool:
        outlook_pool = [x for x in all_day if x[0] >= now_prefix]
    step = 3 if len(outlook_pool) >= 6 else (2 if len(outlook_pool) >= 4 else 1)
    hourly = [{"time": x[0][11:16], "temp": x[1], "humidity": x[2], "rain": x[3]}
              for x in outlook_pool[::step]]

    humid_vals = [x[2] for x in daytime if x[2] is not None]
    avg_humidity = round(sum(humid_vals) / len(humid_vals)) if humid_vals else None
    good = [x[0][11:16] for x in daytime
            if x[1] is not None and x[3] is not None and x[1] <= 32 and x[3] < 30]
    code = d.get("weather_code")
    condition = describe(code)
    tips = advice(code, d.get("temperature_2m_max"), d.get("temperature_2m_min"),
                  d.get("precipitation_probability_max"), d.get("wind_speed_10m_max"),
                  d.get("uv_index_max"), avg_humidity, good)

    imd_data, imd_status = fetch_imd(lat, lon, day_dt)
    if imd_data is None:
        log(imd_status)

    intl_news, indian_news = fetch_news()

    summary = None
    if env("GROQ_API_KEY"):
        uv_val = d.get("uv_index_max")
        uv_info = f"{uv_val} ({uv_label(uv_val)})" if uv_val is not None else "unknown"
        context = [
            f"Location: {place} | Date: {date_str} ({forecast})",
            f"Condition: {condition}",
            f"Temperature: {d.get('temperature_2m_min')} to {d.get('temperature_2m_max')} °C",
            f"Rain probability: {d.get('precipitation_probability_max')}%",
            f"Max wind: {d.get('wind_speed_10m_max')} km/h | UV index: {uv_info}",
        ]
        if not n and now:
            context.append(
                f"Now: {now.get('temperature_2m')} °C, humidity {now.get('relative_humidity_2m')}%, "
                f"wind {now.get('wind_speed_10m')} km/h"
            )
        if hourly:
            context.append("Hourly (time, °C, rain%): " + "; ".join(
                f"{r['time']} {r['temp']} {r['rain']}" for r in hourly))
        if imd_data:
            context.append(
                f"IMD official: {imd_data['summary']}, {imd_data['min']} to {imd_data['max']} °C"
            )
        try:
            summary = groq(
                "Give a clear 1-2 sentence weather takeaway (or answer the question) using ONLY "
                "the data given. Highlight practical conditions (temperature, rain, wind, UV) "
                "without listing raw hourly tables or mentioning sending emails. Never invent values.",
                f"Question: {question or 'Summarise the main weather takeaways.'}\n"
                + "\n".join(context),
            )
        except Exception as e:
            log(f"Groq summary skipped: {type(e).__name__}")

    return {
        "place": place,
        "forecast": forecast,
        "is_today": n == 0,
        "date": date_str,
        "date_pretty": day_dt.strftime("%a, %d %b %Y"),
        "code": code,
        "condition": condition,
        "icon": weather_icon(code),
        "temp_min": d.get("temperature_2m_min"),
        "temp_max": d.get("temperature_2m_max"),
        "rain_prob": d.get("precipitation_probability_max"),
        "wind_max": d.get("wind_speed_10m_max"),
        "uv_max": d.get("uv_index_max"),
        "now_temp": now.get("temperature_2m") if not n else None,
        "now_humidity": now.get("relative_humidity_2m") if not n else None,
        "now_wind": now.get("wind_speed_10m") if not n else None,
        "avg_humidity": avg_humidity,
        "hourly": hourly,
        "tips": tips,
        "imd": imd_data,
        "summary": summary,
        "is_question": bool(question and "?" in question),
        "intl_news": intl_news,
        "indian_news": indian_news,
        "retrieved": datetime.now(TZ).strftime("%d %b %Y, %H:%M %Z"),
    }


def render_report_text(r):
    lines = [
        f"{r['place']} — {r['forecast'].capitalize()} ({r['date_pretty']})",
        f"Condition: {r['condition']} | Temp: {fmt_val(r['temp_min'], '°C')} to {fmt_val(r['temp_max'], '°C')}",
    ]
    if r["is_today"] and r["now_temp"] is not None:
        lines.append(
            f"Now: {fmt_val(r['now_temp'], '°C')}, Humidity {fmt_val(r['now_humidity'], '%')}, "
            f"Wind {fmt_val(r['now_wind'], ' km/h')}"
        )
    uv_text = fmt_val(r["uv_max"]) + (f" ({uv_label(r['uv_max'])})" if r["uv_max"] is not None else "")
    lines.append(
        f"Rain: {fmt_val(r['rain_prob'], '%')} | Max wind: {fmt_val(r['wind_max'], ' km/h')} | UV: {uv_text}"
    )
    if r["summary"]:
        label = "Answer" if r["is_question"] else "Summary"
        lines += ["", f"{label}: {r['summary']}"]
    if r["tips"]:
        lines += ["", "Good to know:"] + [f"- {t}" for t in r["tips"]]
    if r.get("intl_news") and r["intl_news"][0] not in ("No API key", "Error fetching intl news"):
        lines += ["", "International News:"]
        for title in r["intl_news"]:
            lines.append(f"  • {title}")
    if r.get("indian_news") and r["indian_news"][0] not in ("No API key", "Error fetching Indian news"):
        lines += ["", "Indian News Top 2:"]
        for title in r["indian_news"]:
            lines.append(f"  • {title}")
    if r["hourly"]:
        lines += ["", "Hourly outlook:"] + [
            f"  {row['time']}  {fmt_val(row['temp'], '°C')}  Rain {fmt_val(row['rain'], '%')}  "
            f"Humidity {fmt_val(row['humidity'], '%')}"
            for row in r["hourly"]
        ]
    lines += ["", f"Open-Meteo (CC BY 4.0) · Updated {r['retrieved']}"]
    return "\n".join(lines)


def _esc(value):
    return html.escape(str(value), quote=True)


def _email_shell(title, header_title, header_sub, badge, badge_bg, body_html, footer_text):
    return (
        "<!DOCTYPE html>"
        "<html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1.0'>"
        f"<title>{_esc(title)}</title></head>"
        "<body style='margin:0;padding:0;background-color:#f1f5f9;"
        "font-family:-apple-system,BlinkMacSystemFont,\"Segoe UI\",Roboto,Helvetica,Arial,sans-serif;"
        "color:#0f172a;-webkit-font-smoothing:antialiased;'>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0' "
        "style='background-color:#f1f5f9;padding:24px 12px;'>"
        "<tr><td align='center'>"
        "<div style='max-width:560px;width:100%;margin:0 auto;background-color:#ffffff;"
        "border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;text-align:left;'>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0' "
        "style='background-color:#0f172a;'>"
        "<tr><td style='padding:18px 24px;'>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0'>"
        "<tr><td valign='top' style='padding-right:12px;'>"
        f"<div style='font-size:18px;font-weight:700;color:#ffffff;line-height:1.3;'>{_esc(header_title)}</div>"
        + (f"<div style='font-size:13px;color:#cbd5e1;margin-top:4px;'>{_esc(header_sub)}</div>"
           if header_sub else "")
        + "</td><td align='right' valign='top' style='white-space:nowrap;'>"
        f"<span style='display:inline-block;background-color:{badge_bg};color:#ffffff;"
        "font-size:11px;font-weight:700;letter-spacing:0.06em;padding:4px 10px;"
        f"border-radius:999px;text-transform:uppercase;'>{_esc(badge)}</span>"
        "</td></tr></table></td></tr></table>"
        f"{body_html}"
        "<div style='padding:12px 24px 16px;border-top:1px solid #f1f5f9;"
        f"font-size:11px;color:#94a3b8;text-align:center;'>{_esc(footer_text)}</div>"
        "</div></td></tr></table></body></html>"
    )


def _metric_card(label, value, sub=None, bg="#f8fafc", border="#e2e8f0", val_color="#0f172a"):
    sub_html = (f"<div style='font-size:11.5px;color:#64748b;margin-top:3px;'>{_esc(sub)}</div>"
                if sub else "")
    return (
        f"<td width='49%' valign='top' style='background-color:{bg};border:1px solid {border};"
        "border-radius:8px;padding:12px 14px;'>"
        f"<div style='font-size:11px;font-weight:700;letter-spacing:0.05em;"
        f"text-transform:uppercase;color:#64748b;'>{_esc(label)}</div>"
        f"<div style='font-size:18px;font-weight:700;color:{val_color};margin-top:4px;'>"
        f"{_esc(value)}</div>{sub_html}</td>"
    )


def render_report_html(r):
    badge = "TODAY" if r["is_today"] else "TOMORROW"
    badge_bg = "#2563eb" if r["is_today"] else "#4f46e5"

    if r["is_today"] and r["now_temp"] is not None:
        hero_main = f"{r['now_temp']}°C"
        hero_font = "36px"
        high_low = (
            f"<div style='font-size:13px;font-weight:600;color:#0f172a;'>"
            f"High {fmt_val(r['temp_max'], '°C')}</div>"
            f"<div style='font-size:13px;color:#64748b;margin-top:4px;'>"
            f"Low {fmt_val(r['temp_min'], '°C')}</div>"
        )
    else:
        hero_main = f"{fmt_val(r['temp_min'], '°')} – {fmt_val(r['temp_max'], '°C')}"
        hero_font = "28px"
        high_low = (
            "<div style='font-size:12px;font-weight:600;color:#64748b;text-transform:uppercase;"
            "letter-spacing:0.04em;'>Forecast Range</div>"
        )

    sections = [
        "<div style='padding:20px 24px 16px;border-bottom:1px solid #e2e8f0;'>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0'>"
        "<tr><td valign='middle'>"
        f"<div style='font-size:{hero_font};font-weight:700;color:#0f172a;line-height:1.1;'>"
        f"{_esc(hero_main)}</div>"
        "<div style='margin-top:6px;font-size:15px;font-weight:600;color:#334155;'>"
        f"{_esc(r['icon'])} {_esc(r['condition'])}</div>"
        f"</td><td align='right' valign='middle'>{high_low}</td></tr></table></div>"
    ]

    if r["summary"]:
        summary_label = "Answer" if r["is_question"] else "Summary"
        sections.append(
            "<div style='padding:16px 24px 0;'>"
            "<div style='background-color:#eff6ff;border-left:4px solid #2563eb;"
            "border-radius:6px;padding:12px 14px;'>"
            f"<div style='font-size:11px;font-weight:700;letter-spacing:0.06em;"
            f"text-transform:uppercase;color:#1d4ed8;margin-bottom:4px;'>{_esc(summary_label)}</div>"
            f"<div style='font-size:14px;line-height:1.5;color:#1e293b;'>{_esc(r['summary'])}</div>"
            "</div></div>"
        )

    rain_val = r["rain_prob"]
    rain_high = rain_val is not None and rain_val >= 40
    rain_card = _metric_card(
        "Rain Chance",
        fmt_val(rain_val, "%"),
        "Umbrella likely needed" if rain_high else "Low chance",
        bg="#eff6ff" if rain_high else "#f8fafc",
        border="#bfdbfe" if rain_high else "#e2e8f0",
        val_color="#1d4ed8" if rain_high else "#0f172a",
    )

    if r["is_today"] and r["now_humidity"] is not None:
        hum_val = f"{r['now_humidity']}%"
        hum_sub = f"Daytime avg {r['avg_humidity']}%" if r["avg_humidity"] is not None else "Current"
    else:
        hum_val = fmt_val(r["avg_humidity"], "%")
        hum_sub = "Daytime avg"
    hum_card = _metric_card("Humidity", hum_val, hum_sub)

    wind_sub = (f"Now {r['now_wind']} km/h" if r["is_today"] and r["now_wind"] is not None
                else "Daily peak")
    wind_card = _metric_card("Max Wind", fmt_val(r["wind_max"], " km/h"), wind_sub)

    uv_val = r["uv_max"]
    uv_high = uv_val is not None and uv_val >= 6
    uv_card = _metric_card(
        "UV Index",
        fmt_val(uv_val),
        uv_label(uv_val) or None,
        bg="#fffbeb" if uv_high else "#f8fafc",
        border="#fde68a" if uv_high else "#e2e8f0",
        val_color="#b45309" if uv_high else "#0f172a",
    )

    spacer_col = "<td width='2%' style='font-size:0;line-height:0;'>&nbsp;</td>"
    spacer_row = "<tr><td colspan='3' height='10' style='font-size:0;line-height:0;'>&nbsp;</td></tr>"
    sections.append(
        "<div style='padding:18px 24px 6px;'>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0'>"
        f"<tr>{rain_card}{spacer_col}{hum_card}</tr>"
        f"{spacer_row}"
        f"<tr>{wind_card}{spacer_col}{uv_card}</tr>"
        "</table></div>"
    )

    if r["tips"]:
        items = "".join(
            "<li style='padding:3px 0;font-size:13.5px;color:#1e293b;line-height:1.5;'>"
            f"<span style='color:#2563eb;font-weight:700;margin-right:6px;'>&#8226;</span>{_esc(tip)}</li>"
            for tip in r["tips"]
        )
        sections.append(
            "<div style='padding:14px 24px 4px;'>"
            "<div style='font-size:11px;font-weight:700;letter-spacing:0.06em;"
            "text-transform:uppercase;color:#64748b;margin-bottom:6px;'>Good to Know</div>"
            f"<ul style='margin:0;padding:0;list-style:none;'>{items}</ul></div>"
        )

    if r.get("intl_news") and r["intl_news"][0] not in ("No API key", "Error fetching intl news"):
        intl_news_links = "<br>".join([_esc(t) for t in r['intl_news'][1:]]) if len(r['intl_news']) > 1 else ""
        sections.append(
            "<div style='padding:14px 24px 4px;'>"
            "<div style='font-size:11px;font-weight:700;letter-spacing:0.06em;"
            "text-transform:uppercase;color:#64748b;margin-bottom:6px;'>International News</div>"
            f"<p style='margin:0;padding:0;color:#1e293b;'>{_esc(r['intl_news'][0])}</p>"
            f"<p style='margin:0;padding:0;color:#1e293b;'>{intl_news_links}</p>"
            "</div>"
        )
    if r.get("indian_news") and r["indian_news"][0] not in ("No API key", "Error fetching Indian news"):
        indian_news_links = "<br>".join([_esc(t) for t in r['indian_news'][1:]]) if len(r['indian_news']) > 1 else ""
        sections.append(
            "<div style='padding:14px 24px 4px;'>"
            "<div style='font-size:11px;font-weight:700;letter-spacing:0.06em;"
            "text-transform:uppercase;color:#64748b;margin-bottom:6px;'>Indian News Top 2</div>"
            f"<p style='margin:0;padding:0;color:#1e293b;'>{_esc(r['indian_news'][0])}</p>"
            f"<p style='margin:0;padding:0;color:#1e293b;'>{indian_news_links}</p>"
            "</div>"
        )

    if r["hourly"]:
        rows_html = []
        last_idx = len(r["hourly"]) - 1
        for idx, row in enumerate(r["hourly"]):
            bdr = "none" if idx == last_idx else "1px solid #f1f5f9"
            rain_color = "#1d4ed8;font-weight:700" if (row["rain"] or 0) >= 40 else "#334155"
            rows_html.append(
                "<tr>"
                f"<td style='padding:8px 10px;font-size:13px;font-weight:600;color:#0f172a;border-bottom:{bdr};'>{_esc(row['time'])}</td>"
                f"<td align='right' style='padding:8px 10px;font-size:13px;color:#0f172a;border-bottom:{bdr};'>{_esc(fmt_val(row['temp'], '°C'))}</td>"
                f"<td align='right' style='padding:8px 10px;font-size:13px;color:{rain_color};border-bottom:{bdr};'>{_esc(fmt_val(row['rain'], '%'))}</td>"
                f"<td align='right' style='padding:8px 10px;font-size:13px;color:#475569;border-bottom:{bdr};'>{_esc(fmt_val(row['humidity'], '%'))}</td>"
                "</tr>"
            )
        sections.append(
            "<div style='padding:14px 24px 18px;'>"
            "<div style='font-size:11px;font-weight:700;letter-spacing:0.06em;"
            "text-transform:uppercase;color:#64748b;margin-bottom:8px;'>Hourly Outlook</div>"
            "<div style='border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;'>"
            "<table width='100%' cellpadding='0' cellspacing='0' border='0' style='border-collapse:collapse;'>"
            "<tr style='background-color:#f8fafc;'>"
            "<th align='left' style='padding:8px 10px;font-size:11px;font-weight:700;color:#64748b;"
            "text-transform:uppercase;border-bottom:1px solid #e2e8f0;'>Time</th>"
            "<th align='right' style='padding:8px 10px;font-size:11px;font-weight:700;color:#64748b;"
            "text-transform:uppercase;border-bottom:1px solid #e2e8f0;'>Temp</th>"
            "<th align='right' style='padding:8px 10px;font-size:11px;font-weight:700;color:#64748b;"
            "text-transform:uppercase;border-bottom:1px solid #e2e8f0;'>Rain</th>"
            "<th align='right' style='padding:8px 10px;font-size:11px;font-weight:700;color:#64748b;"
            "text-transform:uppercase;border-bottom:1px solid #e2e8f0;'>Humidity</th>"
            "</tr>"
            + "".join(rows_html)
            + "</table></div></div>"
        )
    else:
        sections.append("<div style='height:14px;'></div>")

    return _email_shell(
        make_weather_subject(r),
        r["place"],
        r["date_pretty"],
        badge,
        badge_bg,
        "".join(sections),
        f"Open-Meteo (CC BY 4.0) · Updated {r['retrieved']}",
    )


def _schedules_table_html(rows):
    if not rows:
        return (
            "<div style='background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;"
            "padding:16px;text-align:center;font-size:13.5px;color:#64748b;'>"
            "No active schedules.</div>"
        )
    body_rows = []
    last_idx = len(rows) - 1
    for idx, s in enumerate(rows):
        bdr = "none" if idx == last_idx else "1px solid #f1f5f9"
        when = f"Daily · {s['time']}" if s["recurrence"] == "daily" else f"{s['date']} · {s['time']}"
        body_rows.append(
            "<tr>"
            f"<td style='padding:9px 10px;font-size:13px;font-weight:700;color:#2563eb;border-bottom:{bdr};'>#{s['id']}</td>"
            f"<td style='padding:9px 10px;font-size:13px;color:#0f172a;border-bottom:{bdr};'>{_esc(when)}</td>"
            f"<td style='padding:9px 10px;font-size:13px;color:#334155;border-bottom:{bdr};text-transform:capitalize;'>{_esc(s['forecast'])}</td>"
            f"<td style='padding:9px 10px;font-size:13px;color:#475569;border-bottom:{bdr};'>{_esc(s['place'])}</td>"
            "</tr>"
        )
    return (
        "<div style='border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;'>"
        "<table width='100%' cellpadding='0' cellspacing='0' border='0' style='border-collapse:collapse;'>"
        "<tr style='background-color:#f8fafc;'>"
        "<th align='left' style='padding:8px 10px;font-size:11px;font-weight:700;color:#64748b;text-transform:uppercase;border-bottom:1px solid #e2e8f0;'>ID</th>"
        "<th align='left' style='padding:8px 10px;font-size:11px;font-weight:700;color:#64748b;text-transform:uppercase;border-bottom:1px solid #e2e8f0;'>When</th>"
        "<th align='left' style='padding:8px 10px;font-size:11px;font-weight:700;color:#64748b;text-transform:uppercase;border-bottom:1px solid #e2e8f0;'>Forecast</th>"
        "<th align='left' style='padding:8px 10px;font-size:11px;font-weight:700;color:#64748b;text-transform:uppercase;border-bottom:1px solid #e2e8f0;'>Location</th>"
        "</tr>"
        + "".join(body_rows)
        + "</table></div>"
    )


def render_notice_html(title, badge, badge_bg, message, details=None, hint=None, schedules=None):
    parts = [f"<div style='padding:20px 24px;'>"]
    if message:
        parts.append(
            f"<div style='font-size:14.5px;line-height:1.55;color:#1e293b;'>{_esc(message)}</div>"
        )
    if details:
        detail_rows = "".join(
            "<tr>"
            f"<td style='padding:7px 0;font-size:12.5px;font-weight:600;color:#64748b;width:110px;'>{_esc(k)}</td>"
            f"<td style='padding:7px 0;font-size:13.5px;color:#0f172a;font-weight:500;'>{_esc(v)}</td>"
            "</tr>"
            for k, v in details
        )
        parts.append(
            "<div style='margin-top:14px;background-color:#f8fafc;border:1px solid #e2e8f0;"
            "border-radius:8px;padding:10px 14px;'>"
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' border='0'>"
            f"{detail_rows}</table></div>"
        )
    if schedules is not None:
        margin = "margin-top:14px;" if message else ""
        parts.append(f"<div style='{margin}'>{_schedules_table_html(schedules)}</div>")
    if hint:
        parts.append(
            f"<div style='margin-top:14px;font-size:12.5px;color:#64748b;line-height:1.45;'>{_esc(hint)}</div>"
        )
    parts.append("</div>")
    return _email_shell(
        title,
        title,
        datetime.now(TZ).strftime("%a, %d %b %Y · %H:%M %Z"),
        badge,
        badge_bg,
        "".join(parts),
        "Weather Agent",
    )


def build_report(lat, lon, place, forecast="today", question=None):
    return render_report_text(collect_report(lat, lon, place, forecast, question))


# ---------- Email ----------
def send_email(to, subject, body, reply_to_id=None, html_body=None):
    if not (ADDRESS and PASSWORD):
        raise ValueError("Email is not configured in .env")
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = ADDRESS, to, subject
    m["Auto-Submitted"] = "auto-replied"
    if reply_to_id:
        m["In-Reply-To"] = m["References"] = reply_to_id
    m.set_content(body)
    if html_body:
        m.add_alternative(html_body, subtype="html")
    with smtplib.SMTP(env("SMTP_HOST", "smtp.gmail.com"),
                      int(env("SMTP_PORT", "587")), timeout=30) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(ADDRESS, PASSWORD)
        s.send_message(m)
    log(f"Email sent to {to}")


def open_inbox():
    box = imaplib.IMAP4_SSL(env("IMAP_HOST", "imap.gmail.com"),
                            int(env("IMAP_PORT", "993")),
                            ssl_context=ssl.create_default_context(), timeout=30)
    box.login(ADDRESS, PASSWORD)
    box.select("INBOX")
    return box


def is_trusted(m):
    sender = parseaddr(str(m.get("From", "")))[1].lower()
    if sender not in AUTHORIZED or sender == ADDRESS:
        return False
    if str(m.get("Auto-Submitted", "no")).lower() != "no":
        return False
    if "gmail" in env("IMAP_HOST", "imap.gmail.com"):  # reject forged senders
        results = m.get_all("Authentication-Results") or [""]
        return "dmarc=pass" in str(results[0])
    return True


def instruction_from(m):
    part = m.get_body(preferencelist=("plain",))
    lines = []
    for line in (part.get_content() if part else "").splitlines():
        if line.startswith(">") or re.match(r"On .+(wrote:|<)", line) or line.strip() == "--":
            break
        lines.append(line)
    return ("\n".join(lines).strip() or str(m.get("Subject", "")))[:500]


def poll_email():
    box = open_inbox()
    try:
        for sender in AUTHORIZED:
            _, data = box.uid("search", None, "UNSEEN", "FROM", f'"{sender}"')
            for uid in data[0].split():
                _, got = box.uid("fetch", uid, "(BODY.PEEK[])")
                m = email.message_from_bytes(got[0][1], policy=email_policy)
                box.uid("store", uid, "+FLAGS", r"(\Seen)")
                key = str(m.get("Message-ID") or f"uid-{uid.decode()}")
                if not is_trusted(m):
                    log("Ignored an untrusted or automatic email")
                    continue
                if not db("INSERT OR IGNORE INTO processed VALUES(?)", (key,))[1]:
                    continue
                who = parseaddr(str(m["From"]))[1].lower()
                log(f"Instruction received from {who}")
                res = handle_structured(instruction_from(m), who)
                orig_subject = (str(m.get("Subject") or "").strip() or "Weather")
                reply_subject = orig_subject if orig_subject.lower().startswith("re:") else f"Re: {orig_subject}"
                send_email(who, reply_subject, res["text"],
                           str(m.get("Message-ID", "")) or None, html_body=res["html"])
    finally:
        box.logout()


# ---------- Scheduling ----------
def run_schedule(sid):
    slot = "once"
    rows = db("SELECT * FROM schedules WHERE id=? AND active=1", (sid,))[0]
    if not rows:
        return
    s = rows[0]
    if s["recurrence"] == "daily":
        slot = f"{datetime.now(TZ):%Y-%m-%d}"
    # Atomic claim: only one process can run each slot
    if not db("UPDATE schedules SET last_run=? WHERE id=? AND (last_run IS NULL OR last_run<>?)",
              (slot, sid, slot))[1]:
        return
    try:
        report = collect_report(s["lat"], s["lon"], s["place"], s["forecast"])
        text = render_report_text(report)
        if s["recipient"]:
            send_email(s["recipient"], make_weather_subject(report), text,
                       html_body=render_report_html(report))
        else:
            print("\n" + text)
    except Exception as e:
        log(f"Schedule {sid} FAILED: {type(e).__name__}: {e}")
    finally:
        if s["recurrence"] == "once":
            db("UPDATE schedules SET active=0 WHERE id=?", (sid,))


def sync_jobs():
    """Make APScheduler match the database (restores schedules after a restart)."""
    wanted = set()
    for s in db("SELECT * FROM schedules WHERE active=1")[0]:
        job = f"s{s['id']}"
        if s["recurrence"] == "daily":
            hour, minute = s["time"].split(":")
            trigger = {"trigger": "cron", "hour": int(hour), "minute": int(minute)}
        else:
            when = run_time(s["date"], s["time"])
            if s["last_run"] or when < datetime.now(TZ) - timedelta(hours=1):
                db("UPDATE schedules SET active=0 WHERE id=?", (s["id"],))
                continue
            trigger = {"trigger": "date", "run_date": when}
        wanted.add(job)
        if not scheduler.get_job(job):
            scheduler.add_job(run_schedule, id=job, args=[s["id"]],
                              misfire_grace_time=3600, coalesce=True, **trigger)
    for job in scheduler.get_jobs():
        if job.id.startswith("s") and job.id[1:].isdigit() and job.id not in wanted:
            job.remove()


def get_active_schedules(owner=None):
    rows = db("SELECT * FROM schedules WHERE active=1")[0]
    return [s for s in rows if owner is None or s["recipient"] == owner]


def list_schedules(owner=None):
    rows = get_active_schedules(owner)
    return "\n".join(
        f"#{s['id']} {' '.join(filter(None, [s['recurrence'], s['date'], s['time']]))} | "
        f"{s['forecast']} | {s['place']} -> {s['recipient'] or 'terminal'}"
        for s in rows) or "No active schedules."


def cancel_structured(sid=None, owner=None):
    rows = get_active_schedules(owner)
    ids = [s["id"] for s in rows]
    if sid is None and len(ids) == 1:
        sid = ids[0]
    if sid is None or not str(sid).isdigit() or int(sid) not in ids:
        return False, "Say which schedule number to cancel.\n" + list_schedules(owner), rows
    db("UPDATE schedules SET active=0 WHERE id=?", (int(sid),))
    sync_jobs()
    return True, f"Cancelled schedule #{sid}.", []


def cancel(sid=None, owner=None):
    return cancel_structured(sid, owner)[1]


# ---------- Orchestrator ----------
def handle_structured(text, sender=None):
    """Parse -> validate -> resolve -> run or schedule. Returns {'text', 'html'}."""
    try:
        log("Understanding instruction with Groq")
        i = parse_instruction(text)
        log(f"Intent: {json.dumps({k: v for k, v in i.items() if v is not None})}")
        problem = validate(i)
        if problem:
            msg = problem + "\nPlease send the complete instruction again."
            return {
                "text": msg,
                "html": render_notice_html(
                    "Need More Details", "CLARIFY", "#d97706", problem,
                    hint="Example: \"Send me tomorrow's weather every day at 7 AM\"",
                ),
            }
        if i["action"] == "list":
            rows = get_active_schedules(sender)
            return {
                "text": list_schedules(sender),
                "html": render_notice_html(
                    "Active Weather Schedules", "SCHEDULES", "#2563eb",
                    None, schedules=rows,
                ),
            }
        if i["action"] == "cancel":
            ok, msg, rows = cancel_structured(i.get("schedule_id"), sender)
            if ok:
                return {
                    "text": msg,
                    "html": render_notice_html(
                        "Schedule Cancelled", "CANCELLED", "#475569", msg,
                    ),
                }
            return {
                "text": msg,
                "html": render_notice_html(
                    "Which Schedule to Cancel?", "ACTION NEEDED", "#d97706",
                    "Reply with the schedule number you want to cancel.",
                    schedules=rows,
                ),
            }
        lat, lon, place = resolve(i)
        forecast = i.get("forecast") or "today"
        if i["action"] in ("weather", "email"):
            report = collect_report(
                lat, lon, place, forecast, text if i["action"] == "weather" else None
            )
            text_body = render_report_text(report)
            html_body = render_report_html(report)
            if i["action"] == "email" and sender is None:
                if not (ADDRESS and PASSWORD and AUTHORIZED):
                    raise ValueError("Email is not configured in .env")
                to = AUTHORIZED[0]
                send_email(to, make_weather_subject(report), text_body, html_body=html_body)
                return {
                    "text": f"Sent {forecast}'s weather to {to}.\n\n{text_body}",
                    "html": html_body,
                }
            return {"text": text_body, "html": html_body}
        to = sender or (AUTHORIZED[0] if AUTHORIZED and ADDRESS and PASSWORD else "")
        date = i["date"] if i["recurrence"] == "once" else None
        sid = db("INSERT INTO schedules(recurrence,time,date,forecast,lat,lon,place,recipient)"
                 " VALUES(?,?,?,?,?,?,?,?)",
                 (i["recurrence"], i["time"], date, forecast, lat, lon, place, to))[2]
        sync_jobs()
        when_str = " ".join(filter(None, [i["recurrence"], date, "at", i["time"], f"({TZ})"]))
        msg = (f"Scheduled #{sid}: {when_str}, "
               f"{forecast}'s weather for {place}, delivered to {to or 'this terminal'}.\n"
               "Keep the computer on and agent.py running.")
        return {
            "text": msg,
            "html": render_notice_html(
                "Weather Schedule Confirmed", "ACTIVE", "#16a34a",
                f"Schedule #{sid} is set.",
                details=[
                    ("When", f"Daily at {i['time']} ({TZ})" if i["recurrence"] == "daily"
                             else f"{date} at {i['time']} ({TZ})"),
                    ("Forecast", f"{forecast.capitalize()}'s weather"),
                    ("Location", place),
                    ("Delivery", to or "Terminal"),
                ],
                hint="Keep your computer awake with agent.py running for scheduled reports.",
            ),
        }
    except requests.RequestException as e:
        code = getattr(e.response, "status_code", "no response")
        msg = f"A web service failed ({code}). Check your key, model and internet."
        return {
            "text": msg,
            "html": render_notice_html("Service Unavailable", "ERROR", "#dc2626", msg),
        }
    except Exception as e:
        msg = f"Could not complete the request: {e}"
        return {
            "text": msg,
            "html": render_notice_html("Request Failed", "ERROR", "#dc2626", msg),
        }


def handle(text, sender=None):
    """Parse -> validate -> resolve -> run or schedule. Returns the reply text."""
    return handle_structured(text, sender)["text"]


# ---------- Terminal ----------
def test_connections():
    def check_groq():
        if not env("GROQ_API_KEY"):
            raise ValueError("GROQ_API_KEY not set")
        groq("Reply with OK.", "ping")

    def check_smtp():
        if not (ADDRESS and PASSWORD):
            raise ValueError("email not configured")
        with smtplib.SMTP(env("SMTP_HOST", "smtp.gmail.com"),
                          int(env("SMTP_PORT", "587")), timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(ADDRESS, PASSWORD)

    for name, check in (("Groq", check_groq), ("Open-Meteo", lambda: fetch_weather(11, 77)),
                        ("SMTP", check_smtp), ("IMAP", lambda: open_inbox().logout())):
        try:
            check()
            print(f"{name}: OK")
        except Exception as e:
            print(f"{name}: FAILED - {e}")
    s_lat, s_lon = map(float, IMD_STATION.split(","))
    print(scrape_imd(s_lat, s_lon, datetime.now(TZ)))


def email_agent():
    if not (ADDRESS and PASSWORD and AUTHORIZED):
        print("Set EMAIL_ADDRESS, EMAIL_APP_PASSWORD and AUTHORIZED_EMAIL in .env first.")
        return
    wait = max(15, int(env("EMAIL_POLL_INTERVAL_SECONDS", "60")))
    log(f"Email agent running (every {wait}s). Press Ctrl+C to stop.")
    try:
        while True:
            try:
                poll_email()
            except Exception as e:
                log(f"Email check failed: {e}")
            time.sleep(wait)
    except KeyboardInterrupt:
        log("Email agent stopped")


MENU = """
================================
       AI WEATHER AGENT
================================
1. Enter natural-language instruction
2. Set scheduled time & send weather
7. Start autonomous email agent
3. Exit
"""


def main():
    init_db()
    scheduler.start()
    sync_jobs()
    scheduler.add_job(sync_jobs, "interval", seconds=30, id="sync")
    print(f"Hello, {env('DEFAULT_USER_NAME', 'there')}!")
    while True:
        try:
            print(MENU)
            choice = input("Select an option: ").strip()
            if choice == "1":
                print(handle(input("Instruction: ")))
            elif choice == "2":
                print(handle(input("Instruction (e.g., 'send weather at 12pm daily'): ")))
            elif choice == "7":
                email_agent()
            else:
                break
        except (KeyboardInterrupt, EOFError):
            break
        except Exception as e:
            log(f"Error: {e}")
    scheduler.shutdown(wait=False)
    print("Goodbye. Scheduled reports do not run while the agent is closed.")


if __name__ == "__main__":
    main()
