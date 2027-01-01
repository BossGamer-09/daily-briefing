#!/usr/bin/env python3
"""
Daily Briefing v3 — static HTML generator for GitHub Pages.

Sources (no API keys required):
  - News RSS (politically diverse mix)
  - GDELT 2.0 (global conflict events)
  - Hacker News top stories
  - Yahoo Finance v8 (stocks + indexes)
  - CoinGecko (crypto prices)
  - NOAA Space Weather (Kp + alerts)
  - Open-Meteo (weather + air quality)
  - Sunrise-Sunset.org
  - 🚀 Space:
      * NASA APOD (image of the day)
      * Spaceflight News API (latest articles)
      * Open Notify (ISS position + crew)
      * The Space Devs (upcoming launches)
      * NASA NeoWs (near-Earth asteroids)

Writes: index.html and osint.html
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import feedparser
import requests

# --- CONFIG ---------------------------------------------------------------

LOCATION_NAME = "Bisbee, AZ"
LAT, LON = 31.4478, -109.0523
# Arizona observes MST year-round (no DST), so page times and the 05:00/17:00
# build schedule are stable all year.
TZ = ZoneInfo("America/Phoenix")

# OSINT page sources (keyless)
MIL_FLIGHTS_URL = "https://api.adsb.lol/v2/mil"
QUAKES_URL = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.geojson"

# Politically diverse mix: center-left, center, center-right, business
LOCAL_FEEDS = [
    ("AZ Daily Star / Tucson", "https://tucson.com/search/?f=rss"),
    ("AZ Capitol Times", "https://azcapitoltimes.com/feed/"),
]

GLOBAL_FEEDS = [
    # Center-left of mainstream
    ("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("NPR News", "https://feeds.npr.org/1001/rss.xml"),
    ("Guardian World", "https://www.theguardian.com/world/rss"),
    # Center / international
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ("Deutsche Welle", "https://rss.dw.com/rdf/rss-en-world"),
    # Business / center-right of mainstream
    ("WSJ World", "https://feeds.content.dowjones.io/public/rss/RSSWorldNews"),
    ("Washington Examiner", "https://www.washingtonexaminer.com/section/news/feed"),
]

MAX_PER_FEED = 4
USER_AGENT = "DailyBriefing/2.0 (github-actions; personal-use)"

# Stocks via Cloudflare Worker (proxies Yahoo Finance with CORS).
# Set this to your deployed Worker URL after one-time setup.
# Format: https://daily-briefing-stocks.YOURUSER.workers.dev
# Leave as-is to disable browser-side stock updates (server still works).
STOCK_WORKER_URL = "https://daily-briefing-stocks.mwilmot.workers.dev"

# Stocks — Yahoo Finance symbols. Indexes use ^ prefix.
STOCK_INDEXES = [
    ("S&P 500", "^GSPC"),
    ("NASDAQ", "^IXIC"),
    ("Dow Jones", "^DJI"),
]
STOCK_TICKERS = [
    ("Apple", "AAPL"),
    ("Microsoft", "MSFT"),
    ("Alphabet", "GOOGL"),
    ("Tesla", "TSLA"),
    ("Nvidia", "NVDA"),
    ("Amazon", "AMZN"),
    ("Meta", "META"),
]

# Crypto — CoinGecko coin ids
CRYPTO_COINS = [
    ("Bitcoin",   "bitcoin",      "BTC"),
    ("Ethereum",  "ethereum",     "ETH"),
    ("Solana",    "solana",       "SOL"),
    ("XRP",       "ripple",       "XRP"),
    ("Cardano",   "cardano",      "ADA"),
    ("Dogecoin",  "dogecoin",     "DOGE"),
]

# Our OSINT globe
SENTINEL_URL = "https://news.drawmyoshi.com/"

# --- LOGGING --------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("briefing")


# --- DATA TYPES -----------------------------------------------------------

@dataclass
class Article:
    source: str
    title: str
    url: str


@dataclass
class Quote:
    name: str
    symbol: str
    price: float | None
    change: float | None       # absolute change
    change_pct: float | None   # percent change


# --- HTTP helper ----------------------------------------------------------

def _get_json(url: str, timeout: int = 20, headers: dict | None = None) -> Any:
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        h.update(headers)
    r = requests.get(url, timeout=timeout, headers=h)
    r.raise_for_status()
    return r.json()


# --- NEWS / RSS -----------------------------------------------------------

def fetch_rss(name: str, url: str) -> list[Article]:
    try:
        parsed = feedparser.parse(url, agent=USER_AGENT)
        if parsed.bozo and not parsed.entries:
            log.warning("Feed bad: %s — %s", name, parsed.bozo_exception)
            return []
        out: list[Article] = []
        for entry in parsed.entries[:MAX_PER_FEED]:
            title = (entry.get("title") or "").strip()
            link = entry.get("link") or "#"
            if title:
                out.append(Article(source=name, title=title, url=link))
        return out
    except Exception as e:
        log.warning("Feed failed: %s — %s", name, e)
        return []


def fetch_gdelt() -> list[Article]:
    params = {
        "query": "(theme:ARMEDCONFLICT OR theme:TERROR)",
        "mode": "ArtList",
        "maxrecords": "10",
        "timespan": "24H",
        "format": "json",
        "sort": "hybridrel",
    }
    url = f"https://api.gdeltproject.org/api/v2/doc/doc?{urlencode(params)}"
    for attempt in (1, 2):
        try:
            data = _get_json(url, timeout=45)
            arts = [
                Article(
                    source=a.get("domain", "GDELT"),
                    title=a.get("title", "").strip(),
                    url=a.get("url", "#"),
                )
                for a in data.get("articles", [])[:10]
                if a.get("title")
            ]
            if arts:
                return arts
        except Exception as e:
            log.warning("GDELT attempt %d failed: %s", attempt, e)
    return []


def fetch_hackernews() -> list[Article]:
    """HN top stories — pulls top 10 IDs then their items."""
    try:
        ids = _get_json("https://hacker-news.firebaseio.com/v0/topstories.json", timeout=15)
        out: list[Article] = []
        for sid in ids[:10]:
            try:
                item = _get_json(
                    f"https://hacker-news.firebaseio.com/v0/item/{sid}.json", timeout=10
                )
                title = (item.get("title") or "").strip()
                url = item.get("url") or f"https://news.ycombinator.com/item?id={sid}"
                if title:
                    out.append(Article(source="HN", title=title, url=url))
            except Exception:
                continue
        return out
    except Exception as e:
        log.warning("HN failed: %s", e)
        return []


# --- SPACE ----------------------------------------------------------------
# All free, no key required (NASA's DEMO_KEY works at low traffic — twice/day is fine).
# Drop in a personal NASA key from https://api.nasa.gov/ if you want headroom.

NASA_KEY = "DEMO_KEY"  # 30 req/hr GLOBAL across all DEMO_KEY users; fine for our 2x/day


def fetch_apod() -> dict | None:
    """NASA Image of the Day. RSS first (no key, no rate limit), API as fallback."""
    try:
        parsed = feedparser.parse("https://www.nasa.gov/rss/dyn/image_of_the_day.rss")
        if parsed.entries:
            e = parsed.entries[0]
            img = ""
            for enc in e.get("enclosures", []):
                if enc.get("type", "").startswith("image") or not img:
                    img = enc.get("url", "")
            desc = re.sub(r"<[^>]+>", "", e.get("description", "") or "").strip()
            return {
                "title": e.get("title", ""),
                "date": e.get("published", ""),
                "url": img or e.get("link", ""),
                "hdurl": img or e.get("link", ""),
                "media_type": "image",
                "explanation": desc,
                "copyright": "",
            }
    except Exception as e:
        log.warning("APOD RSS failed: %s", e)
    try:
        url = f"https://api.nasa.gov/planetary/apod?api_key={NASA_KEY}"
        d = _get_json(url, timeout=15)
        return {
            "title": d.get("title", ""),
            "date": d.get("date", ""),
            "url": d.get("url", ""),
            "hdurl": d.get("hdurl", ""),
            "media_type": d.get("media_type", ""),  # "image" or "video"
            "explanation": d.get("explanation", ""),
            "copyright": d.get("copyright", ""),
        }
    except Exception as e:
        log.warning("APOD failed: %s", e)
        return None


def fetch_spaceflight_news() -> list[Article]:
    """Spaceflight News API — aggregates SpaceNews, NASASpaceflight, ESA, etc."""
    url = "https://api.spaceflightnewsapi.net/v4/articles/?limit=10&ordering=-published_at"
    try:
        d = _get_json(url, timeout=15)
        out: list[Article] = []
        for a in d.get("results", [])[:10]:
            title = (a.get("title") or "").strip()
            link = a.get("url") or "#"
            site = a.get("news_site") or "Space"
            if title:
                out.append(Article(source=site, title=title, url=link))
        return out
    except Exception as e:
        log.warning("Spaceflight News failed: %s", e)
        return []


def fetch_iss() -> dict:
    """ISS current location + crew. Returns dict with location, crew_count, crew names."""
    out = {"location": None, "crew_count": None, "crew_names": []}
    try:
        # Position
        pos = _get_json("http://api.open-notify.org/iss-now.json", timeout=10)
        if pos.get("message") == "success":
            lat = float(pos["iss_position"]["latitude"])
            lon = float(pos["iss_position"]["longitude"])
            # Reverse-geocode to a human-readable location
            try:
                geo = _get_json(
                    f"https://api.bigdatacloud.net/data/reverse-geocode-client"
                    f"?latitude={lat}&longitude={lon}&localityLanguage=en",
                    timeout=10,
                )
                country = geo.get("countryName")
                locality = geo.get("locality")
                # If over an ocean, locality has the ocean name; country empty
                if country:
                    place = f"{locality}, {country}" if locality else country
                else:
                    place = locality or "open ocean"
                out["location"] = f"{place} ({lat:.1f}°, {lon:.1f}°)"
            except Exception:
                out["location"] = f"{lat:.1f}°N, {lon:.1f}°E"
    except Exception as e:
        log.warning("ISS position failed: %s", e)

    try:
        # Crew (filters to ISS only since open-notify also lists Tiangong)
        crew = _get_json("http://api.open-notify.org/astros.json", timeout=10)
        iss_people = [p["name"] for p in crew.get("people", []) if p.get("craft") == "ISS"]
        out["crew_count"] = len(iss_people)
        out["crew_names"] = iss_people
    except Exception as e:
        log.warning("ISS crew failed: %s", e)

    return out


def fetch_launches() -> list[dict]:
    """Upcoming rocket launches via The Space Devs Launch Library 2."""
    url = "https://ll.thespacedevs.com/2.3.0/launches/upcoming/?limit=5&mode=list"
    try:
        d = _get_json(url, timeout=20)
        out: list[dict] = []
        for l in d.get("results", [])[:5]:
            net_iso = l.get("net", "")  # "2026-04-28T00:52:00Z"
            try:
                net_dt = datetime.fromisoformat(net_iso.replace("Z", "+00:00"))
                net_local = net_dt.astimezone(TZ).strftime("%a %b %-d, %-I:%M %p %Z")
            except Exception:
                net_local = net_iso[:16]
            out.append({
                "name": l.get("name", "?"),
                "when": net_local,
                "status": (l.get("status") or {}).get("name", ""),
            })
        return out
    except Exception as e:
        log.warning("Launches failed: %s", e)
        return []


def fetch_asteroids() -> list[dict]:
    """Today's near-Earth asteroid close passes from NASA NeoWs."""
    today = datetime.now(TZ).date().isoformat()
    url = (
        f"https://api.nasa.gov/neo/rest/v1/feed?start_date={today}&end_date={today}"
        f"&api_key={NASA_KEY}"
    )
    try:
        d = _get_json(url, timeout=20)
        neos = d.get("near_earth_objects", {}).get(today, [])
        out: list[dict] = []
        for n in neos:
            ca = (n.get("close_approach_data") or [{}])[0]
            miss_lunar = ca.get("miss_distance", {}).get("lunar")
            try:
                miss_lunar_f = float(miss_lunar) if miss_lunar is not None else None
            except (TypeError, ValueError):
                miss_lunar_f = None
            diam = n.get("estimated_diameter", {}).get("meters", {})
            d_min = diam.get("estimated_diameter_min")
            d_max = diam.get("estimated_diameter_max")
            try:
                d_avg = (float(d_min) + float(d_max)) / 2 if d_min and d_max else None
            except (TypeError, ValueError):
                d_avg = None
            time_utc = ca.get("close_approach_date_full", "")[-5:]  # "HH:MM"
            out.append({
                "name": n.get("name", "?"),
                "diameter_m": d_avg,
                "miss_lunar": miss_lunar_f,
                "time_utc": time_utc,
                "hazardous": n.get("is_potentially_hazardous_asteroid", False),
                "url": n.get("nasa_jpl_url", "#"),
            })
        # Sort by closest miss distance
        out.sort(key=lambda x: x["miss_lunar"] if x["miss_lunar"] is not None else 9999)
        return out[:5]
    except Exception as e:
        log.warning("Asteroids failed: %s", e)
        return []



# --- OSINT -----------------------------------------------------------------

def fetch_military_flights() -> list[dict]:
    """Worldwide military aircraft via adsb.lol /v2/mil (keyless)."""
    try:
        data = _get_json(MIL_FLIGHTS_URL, timeout=25)
        ac = data.get("ac") if isinstance(data, dict) else data
        out: list[dict] = []
        for a in ac or []:
            lat, lon = a.get("lat"), a.get("lon")
            if lat is None or lon is None:
                continue
            out.append({
                "cs": (a.get("flight") or a.get("r") or a.get("icao24") or "?").strip(),
                "type": (a.get("t") or a.get("desc") or "").strip(),
                "reg": (a.get("r") or "").strip(),
                "alt": int(a["alt_geom"]) if isinstance(a.get("alt_geom"), (int, float)) else (int(a["alt_baro"]) if isinstance(a.get("alt_baro"), (int, float)) else None),
                "gs": round(a["gs"]) if isinstance(a.get("gs"), (int, float)) else None,
                "track": round(a["track"]) if isinstance(a.get("track"), (int, float)) else None,
                "squawk": str(a.get("squawk") or ""),
                "emg": a.get("emergency") or "none",
                "seen": int(a["seen"]) if isinstance(a.get("seen"), (int, float)) else None,
                "lat": round(lat, 3),
                "lon": round(lon, 3),
            })
            if len(out) >= 300:
                break
        return out
    except Exception as e:
        log.warning("adsb.lol mil failed: %s", e)
        return []


def fetch_quakes() -> list[dict]:
    """USGS earthquakes M2.5+ past day, strongest first."""
    try:
        d = _get_json(QUAKES_URL, timeout=30)
        feats = d.get("features", [])
        feats.sort(key=lambda f: (f.get("properties", {}).get("mag") or 0), reverse=True)
        out: list[dict] = []
        for f in feats[:60]:
            p = f.get("properties", {})
            g = f.get("geometry", {})
            coords = g.get("coordinates") or [None, None, None]
            if coords[0] is None:
                continue
            t = datetime.fromtimestamp((p.get("time") or 0) / 1000, TZ)
            out.append({
                "mag": p.get("mag"),
                "place": p.get("place", "?"),
                "url": p.get("url", "#"),
                "depth_km": round(coords[2], 1) if coords[2] is not None else None,
                "felt": p.get("felt"),
                "when": t.strftime("%b %-d, %H:%M"),
                "lat": round(coords[1], 3),
                "lon": round(coords[0], 3),
            })
        return out
    except Exception as e:
        log.warning("USGS quakes failed: %s", e)
        return []


# --- AVIATION ---------------------------------------------------------------

# Airports near Bisbee, AZ (31.4478, -109.0523), closest first.
BISBEE_LAT, BISBEE_LON = 31.4478, -109.0523
AVIATION_AIRPORTS = [
    ("KBDE", "Bisbee Douglas Intl", 31.358, -108.942),
    ("KSIY", "Sierra Vista Muni (Libby)", 31.352, -109.013),
    ("KDMN", "Deming Muni", 32.278, -107.720),
    ("KTUS", "Tucson Intl", 32.116, -110.941),
    ("KHMN", "Holloman AFB (Las Cruces)", 32.986, -106.993),
]


def _dist_mi(lat: float, lon: float) -> float:
    import math
    dlat = math.radians(lat - BISBEE_LAT)
    dlon = math.radians(lon - BISBEE_LON)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(BISBEE_LAT)) * math.cos(math.radians(lat)) * math.sin(dlon / 2) ** 2
    return 3959 * 2 * math.asin(math.sqrt(a))


def fetch_atis(icao: str) -> tuple[str, str] | None:
    """ATIS or CTAF/UNICOM frequency from AirNav, e.g. ('ATIS', '123.8 279.65')."""
    try:
        r = requests.get(f"https://www.airnav.com/airport/{icao}",
                         headers={"User-Agent": USER_AGENT}, timeout=15)
        m = re.search(r"(ATIS|CTAF(?:/UNICOM)?):&nbsp;</TD><TD[^>]*>([^<]+)", r.text)
        if m:
            return (m.group(1), m.group(2).strip())
    except Exception as e:
        log.warning("AirNav %s failed: %s", icao, e)
    return None


def fetch_metars() -> dict:
    ids = ",".join(a[0] for a in AVIATION_AIRPORTS)
    try:
        data = _get_json(
            f"https://aviationweather.gov/api/data/metar?ids={ids}&format=json",
            timeout=20,
        )
        return {a["icaoId"]: a for a in data if isinstance(a, dict) and a.get("icaoId")}
    except Exception as e:
        log.warning("METAR failed: %s", e)
        return {}


def fetch_aviation_news() -> list[Article]:
    try:
        parsed = feedparser.parse(
            "https://news.google.com/rss/search?q=aviation+OR+airport+when:2d&hl=en-US&gl=US&ceid=US:en"
        )
        out: list[Article] = []
        for e in parsed.entries[:6]:
            title = (e.get("title") or "").strip()
            if title:
                out.append(Article(source="Aviation", title=title, url=e.get("link") or "#"))
        return out
    except Exception as e:
        log.warning("Aviation news failed: %s", e)
        return []


def fetch_hourly() -> str:
    """Next 12 hours of temp/precip for the home location, compact string."""
    params = {
        "latitude": LAT, "longitude": LON,
        "hourly": "temperature_2m,precipitation_probability",
        "temperature_unit": "fahrenheit",
        "timezone": "auto", "forecast_days": 1,
    }
    url = f"https://api.open-meteo.com/v1/forecast?{urlencode(params)}"
    try:
        w = _get_json(url, timeout=15)
        h = w["hourly"]
        now = datetime.now(TZ)
        out = []
        for t, temp, pop in zip(h["time"], h["temperature_2m"],
                                h["precipitation_probability"]):
            try:
                dt = datetime.strptime(t, "%Y-%m-%dT%H:%M").replace(tzinfo=TZ)
            except ValueError:
                continue
            if dt >= now and len(out) < 12:
                out.append(f"{dt.strftime('%I').lstrip('0')}{dt.strftime('%p').lower()} {temp:.0f}°/{pop}%")
        return " · ".join(out) if out else "Hourly unavailable."
    except Exception as e:
        log.warning("Hourly failed: %s", e)
        return "Hourly unavailable."


def fetch_bases() -> list[dict]:
    """Military air/navy bases from OpenStreetMap Overpass (keyless)."""
    q = ('[out:json][timeout:40];(node["military"~"^(air_base|navy_base|airfield|naval_base)$"];'
         'way["military"~"^(air_base|navy_base)$"];);out center 800;')
    url = "https://overpass-api.de/api/interpreter?" + urlencode({"data": q})
    try:
        data = _get_json(url, timeout=60)
        out, seen = [], set()
        for e in data.get("elements", []):
            tags = e.get("tags", {})
            name = tags.get("name") or tags.get("operator") or tags.get("name:en")
            if not name:
                continue
            lat = e.get("lat") or (e.get("center") or {}).get("lat")
            lon = e.get("lon") or (e.get("center") or {}).get("lon")
            if lat is None or lon is None:
                continue
            key = (name, round(lat, 2), round(lon, 2))
            if key in seen:
                continue
            seen.add(key)
            out.append({"name": name, "type": tags.get("military", ""),
                        "lat": round(lat, 3), "lon": round(lon, 3)})
        return out
    except Exception as e:
        log.warning("Overpass bases failed: %s", e)
        return []


def fetch_ships() -> list[dict]:
    """Ships from the operator ShadowBroker API when reachable, else the
    committed snapshot in data/ships.json."""
    base = os.environ.get("SHADOW_URL", "").rstrip("/")
    if base:
        headers = {"User-Agent": USER_AGENT}
        tok = os.environ.get("SHADOW_TOKEN")
        if tok:
            headers["X-Operator-Key"] = tok
        try:
            data = _get_json(base + "/api/layer/ships", timeout=20, headers=headers)
            recs = data if isinstance(data, list) else (data.get("records") or data.get("items") or [])
            return [
                {"name": r.get("name", "?"), "type": r.get("type", ""),
                 "lat": r.get("lat"), "lng": r.get("lng") or r.get("lon"),
                 "desc": r.get("desc", "")}
                for r in recs if r.get("lat") is not None
            ]
        except Exception as e:
            log.warning("ShadowBroker ships failed: %s", e)
    snap = Path(__file__).parent / "data" / "ships.json"
    if snap.exists():
        try:
            return json.loads(snap.read_text())
        except Exception as e:
            log.warning("ships.json failed: %s", e)
    return []


def fetch_airports() -> list[dict]:
    metars = fetch_metars()
    out = []
    for icao, name, lat, lon in AVIATION_AIRPORTS:
        freq = fetch_atis(icao)
        m = metars.get(icao) or {}
        wind = ""
        if m.get("wspd") is not None and m.get("wdir") is not None:
            wind = f"{m['wdir']:03d}° @ {m['wspd']} kt"
        altim_inhg = f"{m['altim'] * 0.02953:.2f}" if m.get("altim") else ""
        out.append({
            "icao": icao,
            "name": name,
            "mi": round(_dist_mi(lat, lon)),
            "freq_label": freq[0] if freq else "",
            "freq": freq[1] if freq else "",
            "wind": wind,
            "vis": m.get("visib", ""),
            "temp": f"{m['temp']}°C / {m['dewp']}°C" if m.get("temp") is not None else "",
            "altim": altim_inhg,
        })
    return out


# --- MARKETS --------------------------------------------------------------

def fetch_yahoo_quotes(symbols: list[str]) -> dict[str, Quote]:
    """Yahoo Finance v8 chart API — works from cloud IPs (unlike v7 quote).
    One request per symbol, but they're parallel-friendly and return fast.
    """
    out: dict[str, Quote] = {}
    if not symbols:
        return out

    # Use a browser-style UA — Yahoo treats library-default UAs more strictly.
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }

    for sym in symbols:
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=5d"
            r = requests.get(url, timeout=15, headers=headers)
            r.raise_for_status()
            data = r.json()
            result = data.get("chart", {}).get("result", [])
            if not result:
                continue
            meta = result[0].get("meta", {})
            price = meta.get("regularMarketPrice")
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
            if price is None or prev is None:
                continue
            change = price - prev
            pct = (change / prev * 100) if prev else None
            name = meta.get("longName") or meta.get("shortName") or sym
            out[sym] = Quote(
                name=name, symbol=sym,
                price=price, change=change, change_pct=pct,
            )
        except Exception as e:
            log.warning("Yahoo failed for %s: %s", sym, e)
            continue

    return out


def fetch_stocks() -> tuple[list[Quote], list[Quote]]:
    """Returns (indexes, tickers)."""
    all_pairs = STOCK_INDEXES + STOCK_TICKERS
    sym_to_name = {s: n for n, s in all_pairs}
    quotes = fetch_yahoo_quotes([s for _, s in all_pairs])
    # Re-map to original display names
    for sym, q in quotes.items():
        if sym in sym_to_name:
            q.name = sym_to_name[sym]
    indexes = [quotes[s] for _, s in STOCK_INDEXES if s in quotes]
    tickers = [quotes[s] for _, s in STOCK_TICKERS if s in quotes]
    return indexes, tickers


def fetch_crypto() -> list[Quote]:
    """CoinGecko simple price — free, no key."""
    ids = ",".join(c[1] for c in CRYPTO_COINS)
    url = (
        "https://api.coingecko.com/api/v3/simple/price"
        f"?ids={ids}&vs_currencies=usd&include_24hr_change=true"
    )
    try:
        data = _get_json(url, timeout=20)
        out: list[Quote] = []
        for name, coin_id, sym in CRYPTO_COINS:
            d = data.get(coin_id)
            if not d:
                continue
            price = d.get("usd")
            pct = d.get("usd_24h_change")
            out.append(
                Quote(
                    name=name,
                    symbol=sym,
                    price=price,
                    change=None,
                    change_pct=pct,
                )
            )
        return out
    except Exception as e:
        log.warning("CoinGecko failed: %s", e)
        return []


# --- ENVIRONMENT ----------------------------------------------------------

def fetch_space_weather() -> str:
    """NOAA Kp index. As of late 2025 the format is a JSON array of dicts:
       [{"time_tag": "...", "Kp": 3.33, "a_running": 18, "station_count": 8}, ...]
    """
    try:
        kp = _get_json(
            "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json",
            timeout=15,
        )
        if not kp or not isinstance(kp, list):
            return "Unavailable"
        latest = kp[-1]
        # Handle both legacy (array of arrays) and current (array of dicts) formats
        if isinstance(latest, dict):
            kp_val = float(latest.get("Kp", 0))
            kp_time = latest.get("time_tag", "")
        else:
            # Legacy fallback
            kp_val = float(latest[1])
            kp_time = latest[0]

        if kp_val >= 7:
            status = "G3+ severe geomagnetic storm"
        elif kp_val >= 5:
            status = "G1-G2 minor/moderate storm"
        elif kp_val >= 4:
            status = "active — auroras possible at high latitudes"
        else:
            status = "quiet"
        return f"Kp {kp_val:.1f} ({status}) as of {kp_time} UTC"
    except Exception as e:
        log.warning("NOAA failed: %s", e)
        return "Unavailable"


def fetch_weather() -> str:
    params = {
        "latitude": LAT,
        "longitude": LON,
        "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "timezone": "auto",
        "forecast_days": 2,
    }
    url = f"https://api.open-meteo.com/v1/forecast?{urlencode(params)}"
    try:
        w = _get_json(url, timeout=15)
        c = w["current"]
        d = w["daily"]
        return (
            f"Now: {c['temperature_2m']}°F · humidity {c['relative_humidity_2m']}% · "
            f"wind {c['wind_speed_10m']} mph. "
            f"Today: high {d['temperature_2m_max'][0]}°F / low {d['temperature_2m_min'][0]}°F · "
            f"precip {d['precipitation_probability_max'][0]}%."
        )
    except Exception as e:
        log.warning("Weather failed: %s", e)
        return "Weather unavailable."


def fetch_air_quality() -> str:
    """Open-Meteo air quality — US AQI, PM2.5, PM10."""
    params = {
        "latitude": LAT,
        "longitude": LON,
        "current": "us_aqi,pm2_5,pm10",
        "timezone": "auto",
    }
    url = f"https://air-quality-api.open-meteo.com/v1/air-quality?{urlencode(params)}"
    try:
        d = _get_json(url, timeout=15)
        c = d.get("current", {})
        aqi = c.get("us_aqi")
        pm25 = c.get("pm2_5")
        pm10 = c.get("pm10")
        if aqi is None:
            return "Air quality unavailable."
        if aqi <= 50:
            label = "Good"
        elif aqi <= 100:
            label = "Moderate"
        elif aqi <= 150:
            label = "Unhealthy for sensitive groups"
        elif aqi <= 200:
            label = "Unhealthy"
        elif aqi <= 300:
            label = "Very Unhealthy"
        else:
            label = "Hazardous"
        return f"AQI {aqi} ({label}) · PM2.5 {pm25} µg/m³ · PM10 {pm10} µg/m³"
    except Exception as e:
        log.warning("AQI failed: %s", e)
        return "Air quality unavailable."


def fetch_sun() -> str:
    """Sunrise/sunset for today, local time."""
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    url = (
        f"https://api.sunrise-sunset.org/json"
        f"?lat={LAT}&lng={LON}&date={today}&formatted=0"
    )
    try:
        d = _get_json(url, timeout=15)
        if d.get("status") != "OK":
            return "Sun times unavailable."
        results = d["results"]
        sunrise_utc = datetime.fromisoformat(results["sunrise"])
        sunset_utc = datetime.fromisoformat(results["sunset"])
        sr = sunrise_utc.astimezone(TZ).strftime("%-I:%M %p")
        ss = sunset_utc.astimezone(TZ).strftime("%-I:%M %p")
        # Day length in HH:MM
        secs = int(results["day_length"])
        h, m = secs // 3600, (secs % 3600) // 60
        return f"Sunrise {sr} · Sunset {ss} · Day length {h}h {m}m"
    except Exception as e:
        log.warning("Sun failed: %s", e)
        return "Sun times unavailable."


# --- HTML BUILDER ---------------------------------------------------------

def render_articles(arts: list[Article]) -> str:
    if not arts:
        return '<p class="empty">No items.</p>'
    lis = []
    for a in arts:
        lis.append(
            f'<li><a href="{html.escape(a.url)}" target="_blank" rel="noopener">'
            f'<strong>{html.escape(a.source)}</strong> — {html.escape(a.title)}'
            f"</a></li>"
        )
    return f"<ul>{''.join(lis)}</ul>"


def render_quotes(quotes: list[Quote], price_fmt: str = "${:,.2f}",
                  kind: str = "stock") -> str:
    """kind: 'stock' or 'crypto' — controls which data-attr we emit so JS can
    target the right rows."""
    if not quotes:
        return '<p class="empty">No data.</p>'
    rows = []
    for q in quotes:
        if q.price is None:
            continue
        cls = "up" if (q.change_pct or 0) >= 0 else "down"
        arrow = "▲" if (q.change_pct or 0) >= 0 else "▼"
        pct = f"{q.change_pct:+.2f}%" if q.change_pct is not None else "—"
        price = price_fmt.format(q.price)
        # data-* attributes let the live-updater find this row and refresh it
        if kind == "crypto":
            data_attr = f'data-coin-id="{html.escape(q.symbol.lower())}"'
            # Crypto symbols are uppercased coin tickers; we'll match by symbol below
            # Actually: for crypto we want the coingecko id, which is in the original config.
            # The symbol shown is e.g. "BTC", but coingecko id is "bitcoin".
            # Simpler: emit data-symbol and look it up client-side via a map we inject.
            data_attr = f'data-crypto-sym="{html.escape(q.symbol)}"'
        else:
            data_attr = f'data-stock-sym="{html.escape(q.symbol)}"'
        rows.append(
            f'<tr class="qrow" data-kind="{kind}" {data_attr}>'
            f'<td class="qname"><strong>{html.escape(q.name)}</strong> '
            f'<span class="qsym">{html.escape(q.symbol)}</span></td>'
            f'<td class="qprice">{price}</td>'
            f'<td class="qchg {cls}">{arrow} {pct}</td>'
            f'</tr>'
        )
    if not rows:
        return '<p class="empty">No data.</p>'
    return f'<table class="quotes">{"".join(rows)}</table>'


def render_apod(apod: dict | None) -> str:
    if not apod:
        return '<p class="empty">APOD unavailable.</p>'
    title = html.escape(apod.get("title", ""))
    date = html.escape(apod.get("date", ""))
    url = html.escape(apod.get("url", ""))
    hdurl = html.escape(apod.get("hdurl") or apod.get("url", ""))
    media = apod.get("media_type", "")
    explain = html.escape((apod.get("explanation", "") or "")[:400])
    if explain and len(apod.get("explanation", "")) > 400:
        explain += "…"
    copyright_ = apod.get("copyright")
    credit = f' · © {html.escape(copyright_.strip())}' if copyright_ else ""

    if media == "image":
        return f"""
<a href="{hdurl}" target="_blank" rel="noopener">
  <img class="apod-img" src="{url}" alt="{title}" loading="lazy">
</a>
<p class="apod-cap"><strong>{title}</strong>
  <span class="muted">· {date}{credit}</span>
</p>
<p class="apod-text">{explain}</p>
"""
    elif media == "video":
        return f"""
<p class="apod-cap"><strong>{title}</strong>
  <span class="muted">· {date} · video</span>
</p>
<p class="apod-text">{explain}</p>
<p><a href="{url}" target="_blank" rel="noopener">▶ Watch on NASA →</a></p>
"""
    else:
        return f'<p class="empty">APOD format not supported.</p>'


def render_iss(iss: dict) -> str:
    loc = iss.get("location") or "Position unavailable"
    crew_count = iss.get("crew_count")
    crew_names = iss.get("crew_names") or []
    crew_str = (
        f"<strong>{crew_count} crew aboard</strong>: " + ", ".join(html.escape(n) for n in crew_names)
        if crew_count else "<em>Crew info unavailable</em>"
    )
    return f"""
<p class="kv" data-iss-location><strong>Currently over:</strong> <span data-iss-place>{html.escape(loc)}</span></p>
<p class="kv">{crew_str}</p>
"""


def render_launches(launches: list[dict]) -> str:
    if not launches:
        return '<p class="empty">No upcoming launches.</p>'
    items = []
    for l in launches:
        name = html.escape(l.get("name", ""))
        when = html.escape(l.get("when", ""))
        status = l.get("status", "")
        status_html = f' <span class="muted">({html.escape(status)})</span>' if status and status != "Go for Launch" else ""
        items.append(f'<li><strong>{when}</strong> — {name}{status_html}</li>')
    return f"<ul>{''.join(items)}</ul>"


def render_asteroids(asteroids: list[dict]) -> str:
    if not asteroids:
        return '<p class="empty">No close passes today.</p>'
    items = []
    for a in asteroids:
        name = html.escape(a.get("name", "?"))
        miss = a.get("miss_lunar")
        diam = a.get("diameter_m")
        url = html.escape(a.get("url", "#"))
        miss_str = f"{miss:.2f} LD" if miss is not None else "?"
        diam_str = f"~{diam:.0f}m" if diam else "size unknown"
        haz = ' <span class="haz">⚠ PHA</span>' if a.get("hazardous") else ""
        items.append(
            f'<li><a href="{url}" target="_blank" rel="noopener">'
            f'<strong>{name}</strong></a> · {diam_str} · {miss_str}{haz}</li>'
        )
    return f'<ul>{"".join(items)}</ul><p class="muted" style="font-size:11px;margin-top:6px">LD = lunar distance (~384,400 km). Earth&rsquo;s atmosphere ends at ~0.0003 LD.</p>'


def render_airports(airports: list[dict]) -> str:
    if not airports:
        return '<p class="empty">No airport data.</p>'
    rows = []
    for a in airports:
        freq = (
            f'<span class="atis">{html.escape(a["freq_label"])} {html.escape(a["freq"])}</span>'
            if a["freq"] else '<span class="muted">no ATIS</span>'
        )
        metar = " · ".join(x for x in (a["wind"], a["vis"], a["temp"],
                                       a["altim"] + " inHg" if a["altim"] else "") if x)
        rows.append(
            f'<tr><td><a href="https://www.airnav.com/airport/{a["icao"]}" '
            f'target="_blank" rel="noopener"><strong>{html.escape(a["name"])}</strong></a> '
            f'<span class="qsym">{a["icao"]}</span></td>'
            f'<td>{a["mi"]} mi</td><td>{freq}</td>'
            f'<td class="metar">{html.escape(metar) or "—"}</td></tr>'
        )
    return f'<table class="quotes apt">{"".join(rows)}</table>'


def build_html(*, weather, hourly, air, sun, space_wx,
               indexes, tickers, crypto,
               local, global_, gdelt, hn,
               apod, space_news, iss, launches, asteroids,
               aviation_news, airports) -> str:
    import json as _json
    now_local = datetime.now(TZ)
    now_utc = datetime.now(timezone.utc)
    timestamp = now_local.strftime("%A, %B %-d, %Y — %-I:%M %p %Z")
    iso_built = now_utc.isoformat(timespec="seconds")

    # Config that gets inlined into the live-update <script> block.
    # All values are JSON-encoded so we can embed them directly into JS.
    stock_worker_json = _json.dumps(STOCK_WORKER_URL)
    all_stock_syms = [s for _, s in STOCK_INDEXES] + [s for _, s in STOCK_TICKERS]
    stock_symbols_json = _json.dumps(all_stock_syms)
    # Map of display symbol → coingecko id (e.g. "BTC" → "bitcoin")
    crypto_map_json = _json.dumps({sym: coin_id for _, coin_id, sym in CRYPTO_COINS})
    location_name_json = _json.dumps(LOCATION_NAME)

    # Build optional sub-blocks first (cleaner than inlining in the f-string)
    apod_block = render_apod(apod)
    iss_block = render_iss(iss)
    launches_block = render_launches(launches)
    asteroids_block = render_asteroids(asteroids)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="3600">
<title>Daily Briefing — {timestamp}</title>
<meta name="generated-at" content="{iso_built}">
<style>
:root {{
  --bg: #07090d; --panel: rgba(17, 21, 29, .82); --border: #232a36;
  --border-hi: #38414f; --text: #e6edf3; --muted: #8b93a3;
  --accent: #58a6ff; --accent2: #f0883e;
  --up: #3fb950; --down: #f85149;
  --shadow: 0 10px 30px rgba(0, 0, 0, .35);
}}
* {{ box-sizing: border-box; }}
html {{ scroll-behavior: smooth; }}
body {{
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
  background:
    radial-gradient(1100px 500px at 85% -10%, rgba(88, 166, 255, .10), transparent 60%),
    radial-gradient(900px 500px at -15% 25%, rgba(240, 136, 62, .07), transparent 60%),
    var(--bg);
  color: var(--text); margin: 0; padding: 0 16px 24px; line-height: 1.55;
}}
.wrap {{ max-width: 1150px; margin: 0 auto; }}
.topbar {{
  position: sticky; top: 0; z-index: 50;
  display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
  max-width: 1150px; margin: 0 auto; padding: 10px 4px;
  background: rgba(7, 9, 13, .85); backdrop-filter: blur(8px);
  border-bottom: 1px solid var(--border);
}}
.brand {{ font-weight: 700; font-size: 15px; }}
.topbar nav {{ display: flex; gap: 4px; flex-wrap: wrap; margin-left: auto; }}
.topbar nav a {{
  color: var(--muted); font-size: 13px; text-decoration: none;
  padding: 5px 10px; border-radius: 999px; border: 1px solid transparent;
}}
.topbar nav a:hover {{ color: var(--text); background: #1a2030; text-decoration: none; }}
.topbar nav a.pill {{ border-color: var(--border-hi); color: var(--accent); }}
.topbar nav a.pill:hover {{ background: rgba(88, 166, 255, .12); }}
.clock {{ font-variant-numeric: tabular-nums; font-size: 12px; }}
header.hero {{ padding: 18px 4px 4px; border-bottom: 0; }}
h1 {{ margin: 0 0 4px 0; font-size: 28px; letter-spacing: -.3px; }}
h1 .accent {{ color: var(--accent); }}
.muted {{ color: var(--muted); font-size: 13px; }}
.row {{ display: grid; grid-template-columns: 1fr; gap: 16px; }}
@media (min-width: 900px) {{ .row.two {{ grid-template-columns: 1fr 1fr; }} }}
.card {{
  background: linear-gradient(180deg, rgba(22, 27, 34, .85), rgba(13, 17, 23, .9));
  border: 1px solid var(--border); border-radius: 14px;
  box-shadow: var(--shadow); padding: 18px 22px; margin: 16px 0;
}}
.card:hover {{ border-color: var(--border-hi); }}
.card h2 {{
  margin: 22px 0 10px 0; font-size: 13px; color: #9aa4b2;
  border-bottom: 1px solid var(--border); padding-bottom: 8px;
  letter-spacing: .1em; text-transform: uppercase;
}}
.card h2:first-child {{ margin-top: 0; }}
.card ul {{ padding-left: 20px; margin: 0; }}
.card li {{ margin-bottom: 6px; }}
a {{ color: var(--accent); text-decoration: none; }}
a:hover {{ text-decoration: underline; }}
.empty {{ color: var(--muted); font-style: italic; margin: 6px 0; }}
.kv {{ font-size: 14px; margin: 6px 0; }}
.tag {{ display: inline-block; padding: 2px 9px; border-radius: 999px;
       font-size: 10px; letter-spacing: .08em; margin-right: 6px;
       border: 1px solid var(--border-hi); }}
.tag-gdelt   {{ background: #1f3a5f; color: #79c0ff; }}
.tag-space   {{ background: #4a2d5f; color: #d2a8ff; }}
.tag-spx     {{ background: #2d1f5f; color: #b8a8ff; }}
.tag-wx      {{ background: #5a3a1a; color: #ffd28a; }}
.tag-aqi     {{ background: #2d4f4f; color: #7eccd8; }}
.tag-sun     {{ background: #5a4a1a; color: #ffe28a; }}
.tag-tide    {{ background: #1a3a5a; color: #8ac4ff; }}
.tag-mkt     {{ background: #3a5a1a; color: #b4ff8a; }}
.tag-crypto  {{ background: #5a1a3a; color: #ff8ac4; }}
.tag-hn      {{ background: #5a3a1a; color: #ff9e3a; }}
.tag-iss     {{ background: #1a4a4a; color: #8ae8e8; }}
.tag-launch  {{ background: #4a1a1a; color: #ff9e9e; }}
.tag-rock    {{ background: #3a3a1a; color: #d8d88a; }}
.tag-osint   {{ background: #143a2a; color: #7ee8a2; }}
.tag-av      {{ background: #1a3a4a; color: #8ad8ff; }}
.qrow {{ cursor: pointer; }}
.atis {{ background: #143a2a; color: #7ee8a2; border-radius: 4px;
        padding: 1px 6px; font-size: 12px; white-space: nowrap; }}
.metar {{ color: var(--muted); font-size: 12px; }}
.quotes.apt td {{ font-size: 13px; }}
.sparkrow td {{ padding: 2px 8px 10px; }}
.sparkrow svg {{ width: 100%; height: 44px; display: block; }}
.sparkrow .up {{ stroke: var(--up); }}
.sparkrow .down {{ stroke: var(--down); }}
.sparkrow .hint {{ color: var(--muted); font-size: 11px; }}
.apod-img {{ width: 100%; max-height: 480px; object-fit: cover;
            border-radius: 8px; display: block; }}
.apod-cap {{ font-size: 14px; margin: 8px 0 4px 0; }}
.apod-text {{ font-size: 13px; color: var(--text); margin: 4px 0;
              line-height: 1.5; }}
.haz {{ background: #5a1a1a; color: #ff9e9e; padding: 1px 5px;
        border-radius: 3px; font-size: 11px; }}
.live-indicator {{
  display: inline-block; margin-left: 8px; padding: 1px 8px;
  border-radius: 10px; font-size: 11px; font-weight: 500;
  background: #1a1a1a; color: var(--muted);
  transition: all 0.3s;
}}
.live-indicator.on    {{ background: #0d2818; color: #3fb950; }}
.live-indicator.off   {{ background: #281818; color: #f85149; }}
.live-indicator.idle  {{ background: #1a1a1a; color: #8b949e; }}
.qprice, .qchg {{ transition: background 0.6s ease-out; }}
.qprice.flash, .qchg.flash {{ background: rgba(88, 166, 255, 0.25); }}
.quotes {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
.quotes td {{ padding: 6px 8px; border-bottom: 1px solid var(--border); }}
.quotes tr:last-child td {{ border-bottom: 0; }}
.quotes tr:hover td {{ background: rgba(88, 166, 255, .06); }}
.qname {{ width: 50%; }}
.qsym {{ color: var(--muted); font-size: 12px; margin-left: 4px; }}
.qprice {{ font-variant-numeric: tabular-nums; text-align: right; }}
.qchg {{ font-variant-numeric: tabular-nums; text-align: right; width: 100px; }}
.qchg.up {{ color: var(--up); }}
.qchg.down {{ color: var(--down); }}
.footer {{
  text-align: center; color: var(--muted); font-size: 12px;
  margin-top: 24px; padding-top: 12px; border-top: 1px solid var(--border);
}}
.footer a {{ color: var(--muted); }}
.sentinel-link {{
  display: inline-block; margin: 6px 8px 0 0; padding: 8px 14px;
  background: #1f3a5f; color: #79c0ff; border-radius: 6px;
  text-decoration: none; font-size: 14px;
}}
.sentinel-link:hover {{ background: #26476f; text-decoration: none; }}
.iconbtn {{ background: none; border: 1px solid var(--border); color: var(--text);
  border-radius: 999px; padding: 4px 10px; cursor: pointer; font-size: 13px; }}
.iconbtn:hover {{ background: #1a2030; }}
.tscroll {{ overflow-x: auto; }}
.hourly {{ font-variant-numeric: tabular-nums; font-size: 13px; color: var(--muted); }}
body.light {{ --bg: #f2f4f8; --panel: #ffffff; --border: #d0d7de;
  --border-hi: #b6c2cf; --text: #111827; --muted: #57606a; }}
body.light .card {{ background: #ffffff; }}
body.light .topbar {{ background: rgba(242, 244, 248, .88); }}
body.light .iconbtn:hover {{ background: #e6e9ee; }}
@media (max-width: 700px) {{
  h1 {{ font-size: 22px; }}
  .card {{ padding: 14px; }}
  .topbar nav a {{ padding: 4px 8px; font-size: 12px; }}
}}
</style>
</head>
<body>
<div class="topbar">
  <span class="brand"><span class="accent">☕</span> Daily Briefing</span>
  <nav>
    <a href="#env">Environment</a>
    <a href="#markets">Markets</a>
    <a href="#sentinel">Globe</a>
    <a href="#space">Space</a>
    <a href="#news">News</a>
    <a class="pill" href="osint.html">OSINT map →</a>
  </nav>
  <span class="muted clock" id="az-clock"></span>
  <button id="theme" class="iconbtn" title="toggle light/dark">◐</button>
  <span id="live-indicator" class="live-indicator off">⚪ initializing</span>
</div>
<div class="wrap">

<header class="hero">
  <h1><span class="accent">☕</span> Daily Briefing</h1>
  <div class="muted">{timestamp} · {LOCATION_NAME}</div>
</header>

<!-- Top row: at-a-glance environment -->
<div class="card" id="env">
  <h2><span class="tag tag-wx">WEATHER</span> {LOCATION_NAME}</h2>
  <p class="kv" data-weather>{html.escape(weather)}</p>
  <h2><span class="tag tag-wx">HOURLY</span> Next 12 h</h2>
  <p class="kv hourly">{html.escape(hourly)}</p>

  <h2><span class="tag tag-aqi">AIR QUALITY</span></h2>
  <p class="kv">{html.escape(air)}</p>

  <h2><span class="tag tag-sun">SUN</span></h2>
  <p class="kv">{html.escape(sun)}</p>

  <h2><span class="tag tag-space">SPACE WX</span></h2>
  <p class="kv">{html.escape(space_wx)}</p>
</div>

<!-- Markets -->
<div class="row two" id="markets">
  <div class="card">
    <h2><span class="tag tag-mkt">STOCKS</span> Indexes</h2>
    <div class="tscroll">{render_quotes(indexes, "{:,.2f}", kind="stock")}</div>
    <h2><span class="tag tag-mkt">STOCKS</span> Watchlist</h2>
    <div class="tscroll">{render_quotes(tickers, "${:,.2f}", kind="stock")}</div>
  </div>

  <div class="card">
    <h2><span class="tag tag-crypto">CRYPTO</span> Top coins</h2>
    <div class="tscroll">{render_quotes(crypto, "${:,.2f}", kind="crypto")}</div>
  </div>
</div>

<!-- Geopolitics -->
<div class="card" id="sentinel">
  <h2>🌍 Live Geopolitical Globe</h2>
  <p class="kv">For the live map of conflicts, military flights, and SIGINT:</p>
  <a class="sentinel-link" href="{SENTINEL_URL}" target="_blank" rel="noopener">
    Open OSINT globe →
  </a>
  <a class="sentinel-link" href="osint.html">Open OSINT map →</a>

  <h2><span class="tag tag-gdelt">GDELT</span> Global Events — past 24h</h2>
  {render_articles(gdelt)}
</div>

<!-- Aviation -->
<div class="card" id="aviation">
  <h2><span class="tag tag-av">AVIATION</span> Bisbee-area airports — ATIS &amp; METAR</h2>
  {render_airports(airports)}
  <h2><span class="tag tag-av">NEWS</span> Aviation headlines</h2>
  {render_articles(aviation_news)}
</div>

<!-- 🚀 SPACE CARD -->
<div class="card" id="space">
  <h2><span class="tag tag-space">APOD</span> NASA Picture of the Day</h2>
  {apod_block}

  <h2><span class="tag tag-spx">NEWS</span> Spaceflight Headlines</h2>
  {render_articles(space_news)}

  <h2><span class="tag tag-iss">ISS</span> International Space Station</h2>
  {iss_block}

  <h2><span class="tag tag-launch">LAUNCH</span> Upcoming Launches</h2>
  {launches_block}

  <h2><span class="tag tag-rock">NEO</span> Today&rsquo;s Asteroid Close Passes</h2>
  {asteroids_block}
</div>

<!-- Tech -->
<div class="card">
  <h2><span class="tag tag-hn">HN</span> Hacker News — Top</h2>
  {render_articles(hn)}
</div>

<!-- News -->
<div class="card" id="news">
  <h2>Local — Bisbee / Southeast Arizona</h2>
  {render_articles(local)}

  <h2>Global — Politically diverse mix</h2>
  {render_articles(global_)}
</div>

<div class="footer">
  Generated {iso_built} UTC by GitHub Actions · page times in Arizona (MST) ·
  Sources: RSS · GDELT 2.0 · HN · Yahoo Finance · CoinGecko ·
  NOAA SWPC · Open-Meteo · Sunrise-Sunset · NASA APOD/NeoWs ·
  Spaceflight News · The Space Devs · Open Notify ·
  Live updates via Cloudflare Worker ·
  <a href="osint.html">OSINT map</a>
</div>

</div>

<script>
// === LIVE UPDATER ===========================================================
// Refreshes stocks/crypto/weather/ISS in-place without a page reload.
// Pauses when tab is hidden. Backs off on errors.
// All config below is inlined from briefing.py at build time.

const CONFIG = {{
  stockWorkerUrl: {stock_worker_json},
  stockSymbols: {stock_symbols_json},
  cryptoMap: {crypto_map_json},
  weather: {{
    lat: {LAT},
    lon: {LON},
    locationName: {location_name_json}
  }},
  intervals: {{
    stock: 2 * 60 * 1000,
    crypto: 2 * 60 * 1000,
    weather: 10 * 60 * 1000,
    iss: 30 * 1000
  }}
}};

const STATE = {{
  errorCounts: {{ stock: 0, crypto: 0, weather: 0, iss: 0 }},
  lastSuccess: {{ stock: 0, crypto: 0, weather: 0, iss: 0 }},
  visible: !document.hidden
}};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);

function setIndicator(state, msg) {{
  const el = $('#live-indicator');
  if (!el) return;
  el.className = 'live-indicator ' + state;
  const dot = state === 'on' ? '🟢' : state === 'off' ? '🔴' : '⚪';
  el.textContent = dot + ' ' + msg;
}}

function flash(el) {{
  if (!el) return;
  el.classList.remove('flash');
  void el.offsetWidth; // restart animation
  el.classList.add('flash');
  setTimeout(() => el.classList.remove('flash'), 600);
}}

function fmtPrice(n, withDollar = true) {{
  if (n == null) return '—';
  const opts = {{ minimumFractionDigits: 2, maximumFractionDigits: 2 }};
  if (n >= 1000) {{ opts.minimumFractionDigits = 0; opts.maximumFractionDigits = 0; }}
  return (withDollar ? '$' : '') + n.toLocaleString('en-US', opts);
}}

function fmtPct(p) {{
  if (p == null || isNaN(p)) return '—';
  return (p >= 0 ? '+' : '') + p.toFixed(2) + '%';
}}

function updateRow(row, price, changePct, withDollar = true) {{
  if (!row || price == null) return;
  const priceEl = row.querySelector('.qprice');
  const chgEl = row.querySelector('.qchg');
  if (!priceEl || !chgEl) return;

  const oldPrice = priceEl.textContent.replace(/[^0-9.\\-]/g, '');
  const newPriceText = fmtPrice(price, withDollar);
  if (oldPrice !== '' && parseFloat(oldPrice).toFixed(2) !== price.toFixed(2)) {{
    flash(priceEl);
  }}
  priceEl.textContent = newPriceText;

  const arrow = (changePct ?? 0) >= 0 ? '▲' : '▼';
  chgEl.className = 'qchg ' + ((changePct ?? 0) >= 0 ? 'up' : 'down');
  chgEl.textContent = arrow + ' ' + fmtPct(changePct);
}}

// --- Clickable price history (sparklines) ----------------------------------
const SPARK_CACHE = new Map();

function sparkSvg(vals) {{
  const w = 600, h = 44, p = 2;
  const min = Math.min(...vals), max = Math.max(...vals);
  const span = (max - min) || 1;
  const pts = vals.map((v, i) =>
    (p + i * (w - 2 * p) / (vals.length - 1)).toFixed(1) + ',' +
    (h - p - (v - min) / span * (h - 2 * p)).toFixed(1)).join(' ');
  const cls = vals[vals.length - 1] >= vals[0] ? 'up' : 'down';
  return '<svg viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none">' +
    '<polyline points="' + pts + '" fill="none" class="' + cls + '" stroke-width="2"/></svg>';
}}

async function fetchHist(kind, sym) {{
  if (kind === 'stock') {{
    const r = await fetch(CONFIG.stockWorkerUrl + '/quote?symbols=' +
      encodeURIComponent(sym) + '&hist=7', {{ cache: 'no-store' }});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const d = await r.json();
    const closes = d[sym] && d[sym].closes;
    return closes && closes.length > 1 ? closes : null;
  }}
  const id = CONFIG.cryptoMap[sym];
  const r = await fetch('https://api.coingecko.com/api/v3/coins/' + id +
    '/market_chart?vs_currency=usd&days=7', {{ cache: 'no-store' }});
  if (!r.ok) throw new Error('HTTP ' + r.status);
  const d = await r.json();
  return d.prices && d.prices.length > 1 ? d.prices.map(p => p[1]) : null;
}}

document.addEventListener('click', async (ev) => {{
  const tr = ev.target.closest('tr.qrow');
  if (!tr) return;
  const kind = tr.dataset.kind;
  const sym = kind === 'stock' ? tr.dataset.stockSym : tr.dataset.cryptoSym;
  if (!sym) return;
  const next = tr.nextElementSibling;
  if (next && next.classList.contains('sparkrow')) {{ next.remove(); return; }}
  const row = document.createElement('tr');
  row.className = 'sparkrow';
  row.innerHTML = '<td colspan="3"><span class="hint">loading ' + sym + '…</span></td>';
  tr.after(row);
  try {{
    const key = kind + ':' + sym;
    let vals = SPARK_CACHE.get(key);
    if (vals === undefined) {{
      vals = await fetchHist(kind, sym);
      SPARK_CACHE.set(key, vals);
    }}
    if (vals) {{
      row.innerHTML = '<td colspan="3">' + sparkSvg(vals) + '</td>';
    }} else {{
      row.innerHTML = '<td colspan="3" class="hint">No inline history — opening the chart page.</td>';
      window.open(kind === 'stock'
        ? 'https://finance.yahoo.com/quote/' + encodeURIComponent(sym)
        : 'https://www.coingecko.com/en/coins/' + CONFIG.cryptoMap[sym], '_blank');
    }}
  }} catch (e) {{
    row.innerHTML = '<td colspan="3" class="hint">History unavailable (' + e.message + ')</td>';
  }}
}});

// --- Stocks (via Cloudflare Worker) -----------------------------------------
async function refreshStocks() {{
  if (!CONFIG.stockWorkerUrl || !CONFIG.stockSymbols.length) return;
  if (!isMarketOpenOrRecent() && Date.now() - STATE.lastSuccess.stock < 30 * 60 * 1000) {{
    return; // markets closed, last update <30 min ago — skip
  }}
  try {{
    const url = CONFIG.stockWorkerUrl + '/quote?symbols=' +
      encodeURIComponent(CONFIG.stockSymbols.join(','));
    const r = await fetch(url, {{ cache: 'no-store' }});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const data = await r.json();
    let updated = 0;
    for (const [sym, q] of Object.entries(data)) {{
      const row = document.querySelector(`[data-stock-sym="${{sym}}"]`);
      if (row && q.price != null) {{
        updateRow(row, q.price, q.change_pct, sym.startsWith('^') ? false : true);
        updated++;
      }}
    }}
    STATE.errorCounts.stock = 0;
    STATE.lastSuccess.stock = Date.now();
    console.log(`[stocks] updated ${{updated}} symbols`);
  }} catch (e) {{
    STATE.errorCounts.stock++;
    console.warn('[stocks] failed:', e.message);
  }}
}}

// --- Crypto (CoinGecko, CORS-friendly) --------------------------------------
async function refreshCrypto() {{
  const ids = Object.values(CONFIG.cryptoMap).join(',');
  if (!ids) return;
  try {{
    const url = `https://api.coingecko.com/api/v3/simple/price?ids=${{ids}}&vs_currencies=usd&include_24hr_change=true`;
    const r = await fetch(url, {{ cache: 'no-store' }});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const data = await r.json();
    let updated = 0;
    for (const [sym, coinId] of Object.entries(CONFIG.cryptoMap)) {{
      const d = data[coinId];
      if (!d) continue;
      const row = document.querySelector(`[data-crypto-sym="${{sym}}"]`);
      if (row) {{
        updateRow(row, d.usd, d.usd_24h_change, true);
        updated++;
      }}
    }}
    STATE.errorCounts.crypto = 0;
    STATE.lastSuccess.crypto = Date.now();
    console.log(`[crypto] updated ${{updated}} coins`);
  }} catch (e) {{
    STATE.errorCounts.crypto++;
    console.warn('[crypto] failed:', e.message);
  }}
}}

// --- Weather (Open-Meteo, CORS-friendly) ------------------------------------
async function refreshWeather() {{
  try {{
    const u = `https://api.open-meteo.com/v1/forecast?latitude=${{CONFIG.weather.lat}}&longitude=${{CONFIG.weather.lon}}&current=temperature_2m,relative_humidity_2m,wind_speed_10m&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max&temperature_unit=fahrenheit&wind_speed_unit=mph&timezone=auto&forecast_days=2`;
    const r = await fetch(u, {{ cache: 'no-store' }});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const w = await r.json();
    const c = w.current, d = w.daily;
    const txt = `Now: ${{c.temperature_2m}}°F · humidity ${{c.relative_humidity_2m}}% · wind ${{c.wind_speed_10m}} mph. Today: high ${{d.temperature_2m_max[0]}}°F / low ${{d.temperature_2m_min[0]}}°F · precip ${{d.precipitation_probability_max[0]}}%.`;
    const el = $('[data-weather]');
    if (el && el.textContent !== txt) {{
      el.textContent = txt;
      flash(el);
    }}
    STATE.errorCounts.weather = 0;
    STATE.lastSuccess.weather = Date.now();
  }} catch (e) {{
    STATE.errorCounts.weather++;
    console.warn('[weather] failed:', e.message);
  }}
}}

// --- ISS (CORS proxy + reverse geocoding) -----------------------------------
// open-notify is HTTP-only, so we use wheretheiss.at which is HTTPS + CORS.
async function refreshIss() {{
  try {{
    const r = await fetch('https://api.wheretheiss.at/v1/satellites/25544', {{ cache: 'no-store' }});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const d = await r.json();
    const lat = d.latitude;
    const lon = d.longitude;
    // Reverse geocode (CORS-friendly)
    let place = `${{lat.toFixed(1)}}°, ${{lon.toFixed(1)}}°`;
    try {{
      const g = await fetch(
        `https://api.bigdatacloud.net/data/reverse-geocode-client?latitude=${{lat}}&longitude=${{lon}}&localityLanguage=en`,
        {{ cache: 'no-store' }}
      );
      if (g.ok) {{
        const geo = await g.json();
        const country = geo.countryName;
        const locality = geo.locality;
        const where = country
          ? (locality ? `${{locality}}, ${{country}}` : country)
          : (locality || 'open ocean');
        place = `${{where}} (${{lat.toFixed(1)}}°, ${{lon.toFixed(1)}}°)`;
      }}
    }} catch (e) {{ /* fall through to bare coords */ }}

    const el = $('[data-iss-place]');
    if (el && el.textContent !== place) {{
      el.textContent = place;
      flash(el.parentElement);
    }}
    STATE.errorCounts.iss = 0;
    STATE.lastSuccess.iss = Date.now();
  }} catch (e) {{
    STATE.errorCounts.iss++;
    console.warn('[iss] failed:', e.message);
  }}
}}

// --- Helpers ---------------------------------------------------------------

function isMarketOpenOrRecent() {{
  // US equity hours: M-F 9:30am-4pm ET. Approximate without DST headaches:
  // ET is UTC-5 (EST) or UTC-4 (EDT). We accept a generous 14:00-21:00 UTC window
  // M-F. Outside that, "stale-ok" mode kicks in.
  const now = new Date();
  const day = now.getUTCDay();      // 0=Sun, 6=Sat
  const hour = now.getUTCHours();
  if (day === 0 || day === 6) return false;
  return hour >= 13 && hour < 22;
}}

function backoffMs(base, errors) {{
  // Double interval per consecutive failure, capped at 1 hour
  return Math.min(base * Math.pow(2, errors), 60 * 60 * 1000);
}}

function scheduleAll() {{
  // Initial fetch right away
  refreshStocks();
  refreshCrypto();
  refreshWeather();
  refreshIss();

  // Recurring polls — recompute interval each tick to honor backoff
  function loop(name, fn) {{
    const tick = async () => {{
      if (STATE.visible) {{
        await fn();
        updateIndicator();
      }}
      const interval = backoffMs(CONFIG.intervals[name], STATE.errorCounts[name]);
      setTimeout(tick, interval);
    }};
    setTimeout(tick, CONFIG.intervals[name]);
  }}

  loop('stock', refreshStocks);
  loop('crypto', refreshCrypto);
  loop('weather', refreshWeather);
  loop('iss', refreshIss);
}}

function updateIndicator() {{
  const totalErrors = Object.values(STATE.errorCounts).reduce((a, b) => a + b, 0);
  const lastUpdate = Math.max(...Object.values(STATE.lastSuccess));
  if (lastUpdate === 0) {{
    setIndicator('off', 'no data yet');
  }} else if (totalErrors >= 3) {{
    setIndicator('off', 'connection issues');
  }} else if (!STATE.visible) {{
    setIndicator('idle', 'paused (tab inactive)');
  }} else {{
    const ageSec = Math.floor((Date.now() - lastUpdate) / 1000);
    const ageStr = ageSec < 60 ? `${{ageSec}}s ago`
                  : ageSec < 3600 ? `${{Math.floor(ageSec/60)}}m ago`
                  : `${{Math.floor(ageSec/3600)}}h ago`;
    setIndicator('on', `live · last update ${{ageStr}}`);
  }}
}}

// Pause polling when tab hidden, resume on return
document.addEventListener('visibilitychange', () => {{
  STATE.visible = !document.hidden;
  updateIndicator();
  if (STATE.visible) {{
    // Refresh everything immediately on return
    refreshStocks();
    refreshCrypto();
    refreshWeather();
    refreshIss();
  }}
}});

// Update the "last X seconds ago" indicator every second
setInterval(updateIndicator, 1000);

// Arizona clock in the top bar (Phoenix observes MST year-round)
function tickClock() {{
  const el = $('#az-clock');
  if (el) el.textContent = new Date().toLocaleTimeString('en-US', {{
    hour: 'numeric', minute: '2-digit', second: '2-digit',
    hour12: true, timeZone: 'America/Phoenix'
  }}) + ' AZ';
}}
tickClock();
setInterval(tickClock, 1000);

// Theme toggle (persisted)
(function () {{
  const btn = document.getElementById('theme');
  if (!btn) return;
  if (localStorage.getItem('theme') === 'light') document.body.classList.add('light');
  btn.addEventListener('click', () => {{
    document.body.classList.toggle('light');
    localStorage.setItem('theme', document.body.classList.contains('light') ? 'light' : 'dark');
  }});
}})();

// Boot
scheduleAll();
console.log('[live] updater started', CONFIG);

</script>

</body>
</html>
"""


# --- OSINT PAGE ------------------------------------------------------------

def build_osint_html(*, flights: list[dict], quakes: list[dict],
                     gdelt: list[Article],
                     bases: list[dict], ships: list[dict]) -> str:
    import json as _json
    now_local = datetime.now(TZ)
    now_utc = datetime.now(timezone.utc)
    timestamp = now_local.strftime("%A, %B %-d, %Y — %-I:%M %p %Z")
    iso_built = now_utc.isoformat(timespec="seconds")
    flights_json = _json.dumps(flights)
    quakes_json = _json.dumps(quakes)
    ships_json = _json.dumps(ships)
    bases_json = _json.dumps(bases)

    emg = [f for f in flights if f.get("emg") not in (None, "none")]
    types: dict[str, int] = {}
    for f in flights:
        if f["type"]:
            types[f["type"]] = types.get(f["type"], 0) + 1
    top_types = ", ".join(f"{t} ×{n}" for t, n in sorted(types.items(), key=lambda kv: -kv[1])[:6])

    flights.sort(key=lambda f: (f.get("emg") in (None, "none"), -(f.get("alt") or 0)))

    def flight_li(f: dict) -> str:
        bits = []
        if f["type"]:
            bits.append(html.escape(f["type"]))
        if f["reg"] and f["reg"] != f["cs"]:
            bits.append("tail " + html.escape(f["reg"]))
        meta = []
        if f["alt"] is not None:
            meta.append(f"{f['alt']:,} ft")
        if f["gs"] is not None:
            meta.append(f"{f['gs']} kt")
        if f["track"] is not None:
            meta.append(f"hdg {f['track']:03d}°")
        if f["squawk"]:
            meta.append("sqk " + html.escape(f["squawk"]))
        emg_html = (' <span class="emg">' + html.escape(f["emg"]) + '</span>'
                    if f.get("emg") not in (None, "none") else "")
        if f.get("seen") is not None:
            bits.append("seen " + str(f["seen"]) + "s ago")
        cs = f["cs"]
        fr = ""
        if cs and cs != "?":
            kind = "aircraft" if ("-" in cs or re.match(r"^N\d{1,5}[A-Z]{1,2}$", cs)) else "flights"
            fr = (' <a class="fr24" href="https://www.flightradar24.com/data/'
                  + kind + '/' + html.escape(cs.lower())
                  + '" target="_blank" rel="noopener">FR24</a>')
        return ('<li><strong>' + html.escape(f["cs"]) + '</strong>'
                + (' <span class="src">' + " · ".join(bits) + '</span>' if bits else '')
                + emg_html + fr
                + ('<br><span class="src">' + " · ".join(meta) + '</span>' if meta else '')
                + '</li>')

    flight_items = "".join(flight_li(f) for f in flights[:80]) or '<li class="empty">No military traffic right now.</li>'

    quake_items = "".join(
        '<li><span class="qmag m' + ("45" if (q["mag"] or 0) >= 4.5 else
        "35" if (q["mag"] or 0) >= 3.5 else "25") + '">M' + f"{q['mag']:.1f}" + '</span> '
        + html.escape(q["place"])
        + ' <span class="src">' + q["when"] + ' · ' + str(q["depth_km"]) + ' km'
        + (' · ' + str(q["felt"]) + ' felt' if q.get("felt") else '') + '</span>'
        + ' <a href="' + html.escape(q["url"]) + '" target="_blank" rel="noopener">USGS</a></li>'
        for q in quakes
    ) or '<li class="empty">No M2.5+ quakes in the past day.</li>'

    gdelt_items = "".join(
        '<li><a href="' + html.escape(a.url) + '" target="_blank" rel="noopener">'
        + html.escape(a.title) + '</a> <span class="src">' + html.escape(a.source) + '</span></li>'
        for a in gdelt
    ) or '<li class="empty">No items.</li>'

    ship_items = "".join(
        '<li><strong>' + html.escape(s["name"]) + '</strong>'
        + (' <span class="src">' + html.escape(s["type"]) + '</span>' if s.get("type") else '')
        + ('<br><span class="src">' + html.escape(s["desc"]) + '</span>' if s.get("desc") else '')
        + '</li>' for s in ships[:60]
    ) or '<li class="empty">No ship data.</li>'

    base_items = "".join(
        '<li><strong>' + html.escape(b["name"]) + '</strong>'
        + (' <span class="src">' + html.escape(b["type"]) + '</span>' if b.get("type") else '')
        + '</li>' for b in bases[:80]
    ) or '<li class="empty">No base data.</li>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="3600">
<title>OSINT — Military &amp; Seismic — {timestamp}</title>
<meta name="generated-at" content="{iso_built}">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
:root {{
  --bg: #07090d; --panel: rgba(17, 21, 29, .92); --border: #232a36;
  --border-hi: #38414f; --text: #e6edf3; --muted: #8b93a3;
  --accent: #58a6ff; --up: #3fb950; --down: #f85149;
}}
* {{ box-sizing: border-box; }}
html, body {{ height: 100%; }}
body {{
  margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.45;
}}
#top {{
  display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
  padding: 10px 14px; border-bottom: 1px solid var(--border);
  background: rgba(7, 9, 13, .9); position: sticky; top: 0; z-index: 1200;
}}
#top .brand {{ font-weight: 700; font-size: 15px; }}
#top .brand a {{ color: var(--text); text-decoration: none; }}
#top .brand .accent {{ color: var(--accent); }}
#top nav {{ margin-left: auto; display: flex; gap: 8px; }}
#top nav a {{ color: var(--muted); font-size: 13px; text-decoration: none;
  padding: 5px 10px; border-radius: 999px; border: 1px solid transparent; }}
#top nav a:hover {{ color: var(--text); background: #1a2030; }}
#top nav a.pill {{ border-color: var(--border-hi); color: var(--accent); }}
.clock {{ font-variant-numeric: tabular-nums; font-size: 12px; color: var(--muted); }}
#wrap {{ display: flex; height: calc(100% - 49px); }}
#map {{ flex: 1; min-width: 0; }}
#panel {{
  width: 400px; flex-shrink: 0; overflow-y: auto; padding: 14px 16px;
  border-left: 1px solid var(--border); background: var(--panel);
}}
#panel h2 {{
  font-size: 12px; text-transform: uppercase; letter-spacing: .1em;
  color: #9aa4b2; margin: 16px 0 6px; border-bottom: 1px solid var(--border);
  padding-bottom: 6px;
}}
#panel h2:first-child {{ margin-top: 0; }}
#panel ul {{ list-style: none; margin: 0; padding: 0; font-size: 13px; }}
#panel li {{ padding: 5px 2px; border-bottom: 1px solid #1a202b; }}
#panel li:last-child {{ border-bottom: 0; }}
.src {{ color: var(--muted); font-size: 11px; margin-left: 4px; }}
.emg {{ background: #5a1a1a; color: #ff9e9e; border-radius: 4px;
       padding: 0 5px; font-size: 11px; margin-left: 4px; }}
#fq {{ width: 100%; margin: 4px 0 6px; padding: 6px 8px; font-size: 12px;
  background: #0d1117; color: var(--text); border: 1px solid var(--border);
  border-radius: 6px; }}
#fq:focus {{ outline: 1px solid var(--accent); }}
.empty {{ color: var(--muted); font-style: italic; }}
.qmag {{ display: inline-block; min-width: 44px; text-align: center;
  border-radius: 4px; font-weight: 700; font-size: 12px; padding: 1px 4px; }}
.qmag.m45 {{ background: #5a1a1a; color: #ff9e9e; }}
.qmag.m35 {{ background: #5a3a1a; color: #ffd28a; }}
.qmag.m25 {{ background: #3a3a1a; color: #d8d88a; }}
.leaflet-popup-content {{ font-size: 12px; }}
.leaflet-popup-content a {{ color: #58a6ff; }}
.fr24 {{ color: var(--accent); font-size: 11px; text-decoration: none;
  border: 1px solid var(--border-hi); border-radius: 4px; padding: 0 5px; }}
.fr24:hover {{ background: rgba(88, 166, 255, .12); }}
.toggles {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 8px 0; }}
.toggles label {{ font-size: 12px; color: var(--muted); display: flex; gap: 4px;
  align-items: center; cursor: pointer; }}
.iconbtn {{ background: none; border: 1px solid var(--border); color: var(--text);
  border-radius: 999px; padding: 4px 10px; cursor: pointer; font-size: 13px;
  margin-left: auto; }}
.iconbtn:hover {{ background: #1a2030; }}
body.light {{ --bg: #f2f4f8; --panel: #ffffff; --border: #d0d7de;
  --border-hi: #b6c2cf; --text: #111827; --muted: #57606a; }}
body.light #top {{ background: rgba(242, 244, 248, .9); }}
body.light #panel {{ background: #ffffff; }}
body.light .iconbtn:hover {{ background: #e6e9ee; }}
@media (max-width: 860px) {{
  #wrap {{ flex-direction: column; }}
  #panel {{ width: 100%; height: 45%; border-left: 0; border-top: 1px solid var(--border); }}
  #top .brand {{ font-size: 13px; }}
  #top nav a {{ padding: 4px 8px; font-size: 12px; }}
}}
</style>
</head>
<body>
<div id="top">
  <span class="brand"><span class="accent">🛰</span> <a href="index.html">OSINT</a> — military &amp; seismic</span>
  <nav><a href="index.html">← Daily Briefing</a><a class="pill" href="https://news.drawmyoshi.com/" target="_blank" rel="noopener">Live globe</a></nav>
  <span class="clock" id="az-clock"></span>
</div>
<div id="wrap">
  <div id="map"></div>
  <div id="panel">
    <h2>Stats</h2>
    <ul>
      <li>{len(flights)} aircraft · {len(emg)} emergency · {len(ships)} ships · {len(bases)} bases · {len(quakes)} quakes · {len(gdelt)} headlines</li>
      <li class="src">Fleet mix: {top_types or '—'}</li>
      <li class="src">Built {timestamp} · refresh hourly · adsb.lol + USGS + GDELT + OSM Overpass</li>
    </ul>
    <div class="toggles" id="layers">
      <label><input type="checkbox" data-layer="flights" checked> Aircraft</label>
      <label><input type="checkbox" data-layer="quakes" checked> Quakes</label>
      <label><input type="checkbox" data-layer="ships" checked> Ships</label>
      <label><input type="checkbox" data-layer="bases" checked> Bases</label>
      <button id="theme" class="iconbtn" title="toggle light/dark">◐</button>
    </div>
    <h2>Military aircraft (ADS-B)</h2>
    <input id="fq" placeholder="filter aircraft…" autocomplete="off">
    <ul id="flightlist">{flight_items}</ul>
    <h2>Ships</h2>
    <ul>{ship_items}</ul>
    <h2>Military bases (OSM)</h2>
    <ul>{base_items}</ul>
    <h2>Earthquakes M2.5+, past day</h2>
    <ul>{quake_items}</ul>
    <h2>Conflict headlines (GDELT)</h2>
    <ul>{gdelt_items}</ul>
  </div>
</div>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const FLIGHTS = {flights_json};
const QUAKES = {quakes_json};
const SHIPS = {ships_json};
const BASES = {bases_json};
const map = L.map('map').setView([24, 5], 2);
L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{{z}}/{{y}}/{{x}}', {{
  attribution: '&copy; Esri, TomTom, Garmin, USGS', maxZoom: 16
}}).addTo(map);
const gFlights = L.layerGroup().addTo(map);
const gQuakes = L.layerGroup().addTo(map);
const gShips = L.layerGroup().addTo(map);
const gBases = L.layerGroup().addTo(map);
FLIGHTS.forEach(f => {{
  const emg = f.emg && f.emg !== 'none';
  const bits = [f.type, f.reg].filter(Boolean).join(' · ');
  const meta = [];
  if (f.alt != null) meta.push(f.alt.toLocaleString() + ' ft');
  if (f.gs != null) meta.push(f.gs + ' kt');
  if (f.track != null) meta.push('hdg ' + String(f.track).padStart(3, '0') + '°');
  if (f.squawk) meta.push('sqk ' + f.squawk);
  L.circleMarker([f.lat, f.lon], {{ radius: emg ? 6 : 4, color: '#0b0e14', weight: 1,
    fillColor: emg ? '#ff5252' : '#4fc3f7', fillOpacity: 0.9 }})
    .bindPopup('<b>' + f.cs + '</b><br>' + bits + '<br>' + meta.join(' · ') +
      (emg ? '<br><b style="color:#ff5252">EMERGENCY: ' + f.emg + '</b>' : ''))
    .addTo(gFlights);
}});
QUAKES.forEach(q => {{
  const col = q.mag >= 4.5 ? '#ff5252' : q.mag >= 3.5 ? '#ffb74d' : '#ffd28a';
  L.circleMarker([q.lat, q.lon], {{ radius: 3 + (q.mag || 0) * 2, color: '#0b0e14',
    weight: 1, fillColor: col, fillOpacity: 0.85 }})
    .bindPopup('<b>M' + q.mag.toFixed(1) + '</b> ' + q.place + '<br>' +
      q.depth_km + ' km deep · ' + q.when + '<br><a href="' + q.url +
      '" target="_blank">USGS page</a>')
    .addTo(gQuakes);
}});
SHIPS.forEach(s => {{
  L.circleMarker([s.lat, s.lng], {{ radius: 5, color: '#0b0e14', weight: 1,
    fillColor: '#b48aff', fillOpacity: 0.9 }})
    .bindPopup('<b>' + s.name + '</b><br>' + (s.type || '') + '<br>' + (s.desc || ''))
    .addTo(gShips);
}});
BASES.forEach(b => {{
  L.circleMarker([b.lat, b.lon], {{ radius: 4, color: '#0b0e14', weight: 1,
    fillColor: '#3fb950', fillOpacity: 0.9 }})
    .bindPopup('<b>' + b.name + '</b><br>' + (b.type || 'military'))
    .addTo(gBases);
}});
document.querySelectorAll('#layers input[data-layer]').forEach(cb => {{
  cb.addEventListener('change', () => {{
    const g = {{ flights: gFlights, quakes: gQuakes, ships: gShips, bases: gBases }}[cb.dataset.layer];
    if (!g) return;
    cb.checked ? g.addTo(map) : map.removeLayer(g);
  }});
}});
(function () {{
  const btn = document.getElementById('theme');
  if (!btn) return;
  if (localStorage.getItem('theme') === 'light') document.body.classList.add('light');
  btn.addEventListener('click', () => {{
    document.body.classList.toggle('light');
    localStorage.setItem('theme', document.body.classList.contains('light') ? 'light' : 'dark');
  }});
}})();
const fq = document.getElementById('fq');
if (fq) fq.addEventListener('input', () => {{
  const q = fq.value.trim().toLowerCase();
  document.querySelectorAll('#flightlist li').forEach(li => {{
    li.style.display = !q || li.textContent.toLowerCase().includes(q) ? '' : 'none';
  }});
}});
function tickClock() {{
  const el = document.getElementById('az-clock');
  if (el) el.textContent = new Date().toLocaleTimeString('en-US', {{
    hour: 'numeric', minute: '2-digit', second: '2-digit',
    hour12: true, timeZone: 'America/Phoenix'
  }}) + ' AZ';
}}
tickClock();
setInterval(tickClock, 1000);
</script>
</body>
</html>
"""


# --- MAIN -----------------------------------------------------------------

def main() -> int:
    log.info("=== Starting briefing v2 ===")

    log.info("Local news...")
    local: list[Article] = []
    for name, url in LOCAL_FEEDS:
        local.extend(fetch_rss(name, url))

    log.info("Global news...")
    global_: list[Article] = []
    for name, url in GLOBAL_FEEDS:
        global_.extend(fetch_rss(name, url))

    log.info("GDELT...")
    gdelt = fetch_gdelt()

    log.info("Hacker News...")
    hn = fetch_hackernews()

    log.info("Stocks...")
    indexes, tickers = fetch_stocks()

    log.info("Crypto...")
    crypto = fetch_crypto()

    log.info("Space weather...")
    space_wx = fetch_space_weather()

    log.info("Weather...")
    weather = fetch_weather()

    log.info("Air quality...")
    air = fetch_air_quality()

    log.info("Sun times...")
    sun = fetch_sun()

    log.info("APOD...")
    apod = fetch_apod()

    log.info("Spaceflight News...")
    space_news = fetch_spaceflight_news()

    log.info("ISS...")
    iss = fetch_iss()

    log.info("Upcoming launches...")
    launches = fetch_launches()

    log.info("Near-Earth asteroids...")
    asteroids = fetch_asteroids()

    log.info("OSINT sources (military flights, quakes)...")
    flights = fetch_military_flights()
    quakes = fetch_quakes()

    log.info("Aviation (news, airports, ATIS)...")
    aviation_news = fetch_aviation_news()
    airports = fetch_airports()

    log.info("Hourly weather...")
    hourly = fetch_hourly()

    log.info("OSINT bases/ships...")
    bases = fetch_bases()
    ships = fetch_ships()

    log.info(
        "Counts — local:%d global:%d gdelt:%d hn:%d "
        "indexes:%d tickers:%d crypto:%d "
        "apod:%s spx_news:%d launches:%d asteroids:%d iss_crew:%s "
        "mil_flights:%d quakes:%d",
        len(local), len(global_), len(gdelt), len(hn),
        len(indexes), len(tickers), len(crypto),
        "yes" if apod else "no", len(space_news), len(launches), len(asteroids),
        iss.get("crew_count"), len(flights), len(quakes),
    )

    html_doc = build_html(
        weather=weather, hourly=hourly, air=air, sun=sun, space_wx=space_wx,
        indexes=indexes, tickers=tickers, crypto=crypto,
        local=local, global_=global_, gdelt=gdelt, hn=hn,
        apod=apod, space_news=space_news, iss=iss,
        launches=launches, asteroids=asteroids,
        aviation_news=aviation_news, airports=airports,
    )

    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html_doc)
    log.info("Wrote index.html (%d bytes)", len(html_doc))

    log.info("Building OSINT page...")
    osint_doc = build_osint_html(flights=flights, quakes=quakes, gdelt=gdelt,
                                 bases=bases, ships=ships)
    with open("osint.html", "w", encoding="utf-8") as f:
        f.write(osint_doc)
    log.info("Wrote osint.html (%d bytes)", len(osint_doc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
