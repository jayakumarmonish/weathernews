"""
Daily Brief: weather + top 2 international news + top 2 India news, sent by email.
No news API key needed: news comes from public RSS feeds. Standard library only.

=====================  WORKFLOW YAML (GitHub needs this as its own file)  =====================
Create  .github/workflows/daily.yml  in your repo and paste this block
(GitHub web UI: Add file -> Create new file -> type the path above):

name: Daily Brief
on:
  schedule:
    - cron: "30 1 * * *"   # UTC. 01:30 UTC = 07:00 AM IST. Edit to change the time.
  workflow_dispatch:
permissions:
  contents: read
jobs:
  send:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: python news.py
        env:
          GMAIL_USER: ${{ secrets.GMAIL_USER }}
          GMAIL_APP_PASSWORD: ${{ secrets.GMAIL_APP_PASSWORD }}
          MAIL_TO: ${{ secrets.MAIL_TO }}
          CITY: Chennai
          LATITUDE: "13.0827"
          LONGITUDE: "80.2707"

Repo secrets needed (Settings -> Secrets and variables -> Actions):
  GMAIL_USER, GMAIL_APP_PASSWORD (Gmail App Password), MAIL_TO (optional)
===============================================================================================
"""


import html
import json
import os
import re
import smtplib
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from email.message import EmailMessage
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo


# ---------- Config ----------
def env(name, default=""):
    """Like os.getenv, but an empty value (e.g. an unset GitHub secret) counts as missing."""
    return (os.getenv(name) or "").strip() or default


LAT = float(env("LATITUDE", "13.0827"))  # Chennai default
LON = float(env("LONGITUDE", "80.2707"))
CITY = env("CITY", "Chennai")
TZ = env("TIMEZONE", "Asia/Kolkata")

GMAIL_USER = env("GMAIL_USER")
# Gmail shows app passwords in groups of four with spaces; SMTP wants them without.
GMAIL_APP_PASSWORD = env("GMAIL_APP_PASSWORD").replace(" ", "")
MAIL_TO = env("MAIL_TO", GMAIL_USER)

# Public RSS feeds, no key required. First working feed in each list is used.
FEEDS = {
    "world": [
        ("BBC News", "https://feeds.bbci.co.uk/news/world/rss.xml"),
        ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ],
    "india": [
        ("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
        ("Times of India", "https://timesofindia.indiatimes.com/rssfeedstopstories.cms"),
    ],
}

WMO = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    56: "Freezing drizzle", 57: "Heavy freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain",
    66: "Freezing rain", 67: "Heavy freezing rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Rain showers", 81: "Heavy showers", 82: "Violent showers",
    85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm, hail", 99: "Severe thunderstorm, hail",
}


def http_get(url, attempts=3):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 daily-brief/1.0"})
    last_error = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except HTTPError as e:  # must come before URLError (it is a subclass)
            if e.code not in (429, 500, 502, 503, 504):
                raise
            last_error = e
        except (URLError, TimeoutError, ConnectionError) as e:
            last_error = e
        if attempt < attempts - 1:
            time.sleep(2 ** attempt)
    raise last_error


# ---------- Weather (Open-Meteo, no key needed) ----------
def fetch_weather():
    params = {
        "latitude": LAT, "longitude": LON, "timezone": TZ, "forecast_days": 1,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                   "wind_speed_10m,weather_code",
        "daily": "temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max,uv_index_max",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    d = json.loads(http_get(url))
    c, day = d["current"], d["daily"]
    code = c.get("weather_code")
    return [
        ("Condition", WMO.get(code, f"Code {code}")),
        ("Temperature", f"{c['temperature_2m']} °C (feels {c['apparent_temperature']} °C)"),
        ("High / Low", f"{day['temperature_2m_max'][0]} °C / {day['temperature_2m_min'][0]} °C"),
        ("Humidity", f"{c['relative_humidity_2m']} %"),
        ("Wind", f"{c['wind_speed_10m']} km/h"),
        ("Rain chance", f"{day['precipitation_probability_max'][0]} %"),
        ("UV index (max)", f"{day['uv_index_max'][0]}"),
    ]


# ---------- News (public RSS, no key) ----------
def clean(text):
    text = re.sub(r"<[^>]+>", "", html.unescape(text or ""))
    return re.sub(r"\s+", " ", text).strip()


def fetch_news(region, limit=2):
    for source, url in FEEDS[region]:
        try:
            root = ET.fromstring(http_get(url))
            out = []
            for it in root.findall(".//item"):
                title = clean(it.findtext("title"))
                desc = clean(it.findtext("description"))
                link = (it.findtext("link") or it.findtext("guid") or "").strip()
                # Only accept real web links (blocks javascript:, etc. in the email)
                if title and link.startswith(("http://", "https://")):
                    out.append((title, desc[:200], link, source))
                if len(out) == limit:
                    break
            if out:
                return out
        except Exception as e:
            print(f"News feed failed ({source}): {e}")
    return []


def safe(fetcher, *args):
    """Run a fetcher; on failure log it and return None so one bad source can't kill the email."""
    try:
        return fetcher(*args)
    except Exception as e:
        print(f"{fetcher.__name__} failed: {e}")
        return None


# ---------- Email HTML ----------
def weather_table(rows):
    if not rows:
        return "<p style='color:#888'>Weather unavailable right now.</p>"
    body = "".join(
        f"<tr><td style='padding:8px 12px;border:1px solid #ddd;background:#f6f8fa'><b>{html.escape(k)}</b></td>"
        f"<td style='padding:8px 12px;border:1px solid #ddd'>{html.escape(v)}</td></tr>"
        for k, v in rows
    )
    return f"<table style='border-collapse:collapse;width:100%;font-size:14px'>{body}</table>"


def news_block(title, items):
    if not items:
        return f"<h3>{html.escape(title)}</h3><p style='color:#888'>Unavailable right now.</p>"
    rows = "".join(
        f"<tr><td style='padding:10px 12px;border:1px solid #ddd'>"
        f"<a href='{html.escape(u, quote=True)}' style='font-weight:bold;color:#0b5cad;text-decoration:none'>{html.escape(t)}</a><br>"
        f"<span style='font-size:13px;color:#444'>{html.escape(d)}</span><br>"
        f"<span style='font-size:12px;color:#888'>{html.escape(s)}</span></td></tr>"
        for t, d, u, s in items
    )
    return f"<h3>{html.escape(title)}</h3><table style='border-collapse:collapse;width:100%'>{rows}</table>"


def plain_text(now, weather, world, india):
    lines = [f"Daily Brief - {now}", "", f"Weather in {CITY}"]
    lines += [f"  {k}: {v}" for k, v in weather] if weather else ["  Unavailable right now."]
    for title, items in (("Top International News", world), ("Top India News", india)):
        lines += ["", title]
        if not items:
            lines.append("  Unavailable right now.")
        for t, d, u, s in items or []:
            lines += [f"  * {t} ({s})", f"    {u}"]
    return "\n".join(lines)


def build_email():
    now = datetime.now(ZoneInfo(TZ)).strftime("%A, %d %b %Y")
    weather = safe(fetch_weather)
    world = safe(fetch_news, "world")
    india = safe(fetch_news, "india")

    html_body = (
        '<div style="font-family:Arial,sans-serif;max-width:640px;margin:auto">'
        f"<h2>Daily Brief &ndash; {html.escape(now)}</h2>"
        f"<h3>Weather in {html.escape(CITY)}</h3>"
        f"{weather_table(weather)}"
        f"{news_block('Top International News', world)}"
        f"{news_block('Top India News', india)}"
        "</div>"
    )
    return html_body, plain_text(now, weather, world, india), now


def send_email(html_body, text_body, date_str):
    msg = EmailMessage()  # handles UTF-8 in headers and body correctly
    msg["Subject"] = f"Daily Brief - {CITY} - {date_str}"
    msg["From"] = GMAIL_USER
    msg["To"] = MAIL_TO
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        s.send_message(msg)


if __name__ == "__main__":
    missing = [n for n, v in (("GMAIL_USER", GMAIL_USER),
                              ("GMAIL_APP_PASSWORD", GMAIL_APP_PASSWORD)) if not v]
    if missing:
        sys.exit("Missing required secret(s): " + ", ".join(missing)
                 + " (Settings -> Secrets and variables -> Actions)")
    html_body, text_body, date_str = build_email()
    send_email(html_body, text_body, date_str)
    print("Email sent.")
