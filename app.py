"""HIMA-LENS Flask application and read-only geospatial API."""
from __future__ import annotations

import csv
import email.utils
import gzip
import html
import io
import json
import re
import time
import urllib.request
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
import sys

BASE_DIR = Path(__file__).resolve().parent
CORE_DIR = BASE_DIR / 'core'
if CORE_DIR.exists() and str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from flask import Flask, jsonify, render_template, request, Response, redirect, url_for
import supabase_db
import ai_assessment
import cap_engine
import geotech_vision
import photogrammetry_engine
import geotech_engine
import geotech_schematic
import geology_engine
from config import (
    ANNOTATED_PLATES_DIR,
    APP_DESCRIPTION,
    APP_NAME,
    BASE_DIR,
    CESIUM_ION_TOKEN,
    DATASET_PATH,
    DISTRICT_BOUNDARIES_PATH,
    MANDI_ROADS_PATH,
    LANDSLIDE_POLYGONS_MANDI_PATH,
    LANDSLIDE_POLYGONS_HP_PATH,
    ENVIRONMENTAL_OVERLAYS_META_PATH,
    COMMUNITY_REPORTS_PATH,
    COMMUNITY_REPORTS_UPLOAD_DIR,
)

app = Flask(__name__)

@app.context_processor
def inject_global_data():
    return {
        "active_broadcast": supabase_db.get_active_broadcast()
    }
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
app.json.sort_keys = False

ALIASES = {
    "district": ("district", "District", "DISTRICT"),
    "activity": ("activity", "Activity", "ACTIVITY", "activity_status", "activityStatus", "status"),
    "movement": ("movement_type", "movementType", "movement", "MOVEMENT_T", "MOVEMENT_", "MOVEMENT", "movement_t"),
    "material": ("material_type", "materialType", "material", "MATERIAL_T", "MATERIAL", "material_t"),
    "period": ("period", "Period", "time", "Time", "season", "Season"),
    "year": ("year", "Year", "recorded_year", "recordedYear"),
}

def prop(feature: dict[str, Any], name: str, default: str = "") -> str:
    properties = feature.get("properties") or {}
    for key in ALIASES.get(name, (name,)):
        value = properties.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return default

@lru_cache(maxsize=1)
def administrative_boundaries() -> dict[str, Any]:
    with DISTRICT_BOUNDARIES_PATH.open(encoding="utf-8") as source:
        data = json.load(source)
    if data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
        raise ValueError("District boundaries are not a GeoJSON FeatureCollection")
    features = []
    for feature in data["features"]:
        properties = feature.get("properties") or {}
        district = properties.get("name") or properties.get("lgd_districtname")
        if district:
            features.append({
                "type": "Feature",
                "properties": {
                    "district": district,
                    "lgd_code": properties.get("lgd_districtcode"),
                    "source": "India Administrative Boundaries 2024"
                },
                "geometry": feature.get("geometry")
            })
    return {"type": "FeatureCollection", "features": features}

@lru_cache(maxsize=1)
def inventory() -> dict[str, Any]:
    with DATASET_PATH.open(encoding="utf-8") as source:
        data = json.load(source)
    if data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
        raise ValueError("Dataset is not a GeoJSON FeatureCollection")

    # Ground-truth spatial alignment: ensure points are attributed to the district they actually lie in
    try:
        from shapely.geometry import shape, Point
        from shapely.prepared import prep
        bounds_data = administrative_boundaries()
        dist_lookup = {}
        for b in bounds_data["features"]:
            name = prop(b, "district")
            if name and b.get("geometry"):
                geom = shape(b["geometry"])
                dist_lookup[name.title()] = (prep(geom), geom.bounds)

        for f in data["features"]:
            orig_d = prop(f, "district")
            coords = f.get("geometry", {}).get("coordinates", [])
            if len(coords) < 2:
                continue
            lng, lat = float(coords[0]), float(coords[1])
            pt = Point(lng, lat)

            # Fast check: inside stated district?
            inside_stated = False
            if orig_d.title() in dist_lookup:
                pgeom, bnds = dist_lookup[orig_d.title()]
                if bnds[0] <= lng <= bnds[2] and bnds[1] <= lat <= bnds[3]:
                    if pgeom.contains(pt):
                        inside_stated = True

            if not inside_stated:
                for dname, (pgeom, bnds) in dist_lookup.items():
                    if bnds[0] <= lng <= bnds[2] and bnds[1] <= lat <= bnds[3]:
                        if pgeom.contains(pt):
                            f.setdefault("properties", {})["district"] = dname
                            break
    except Exception as e:
        print("Spatial district alignment notice:", e)

    return data

@lru_cache(maxsize=1)
def serialized_boundaries() -> str:
    return json.dumps(administrative_boundaries())

@lru_cache(maxsize=1)
def gzipped_boundaries() -> bytes:
    return gzip.compress(serialized_boundaries().encode("utf-8"), compresslevel=6)

@lru_cache(maxsize=1)
def cached_roads() -> str:
    if not MANDI_ROADS_PATH.exists():
        return json.dumps({"type": "FeatureCollection", "features": []})
    return MANDI_ROADS_PATH.read_text(encoding="utf-8")

@lru_cache(maxsize=1)
def cached_mandi_polygons() -> str:
    if not LANDSLIDE_POLYGONS_MANDI_PATH.exists():
        return json.dumps({"type": "FeatureCollection", "features": []})
    return LANDSLIDE_POLYGONS_MANDI_PATH.read_text(encoding="utf-8")

@lru_cache(maxsize=1)
def cached_hp_polygons() -> str:
    if not LANDSLIDE_POLYGONS_HP_PATH.exists():
        return json.dumps({"type": "FeatureCollection", "features": []})
    return LANDSLIDE_POLYGONS_HP_PATH.read_text(encoding="utf-8")

@lru_cache(maxsize=1)
def cached_environmental_meta() -> dict[str, Any]:
    if not ENVIRONMENTAL_OVERLAYS_META_PATH.exists():
        return {}
    with ENVIRONMENTAL_OVERLAYS_META_PATH.open(encoding="utf-8") as f:
        return json.load(f)

def matching_features() -> list[dict[str, Any]]:
    tokens = request.args.get("bounds", "").split(",")
    try:
        west, south, east, north = map(float, tokens) if len(tokens) == 4 else (None,) * 4
    except ValueError:
        west = south = east = north = None
    criteria = {key: request.args.get(key, "").strip().casefold() for key in ALIASES}
    active_criteria = {k: v for k, v in criteria.items() if v and v != "all"}
    if not active_criteria and west is None:
        return inventory()["features"]
    output = []
    for feature in inventory()["features"]:
        geometry = feature.get("geometry") or {}
        coordinates = geometry.get("coordinates") or []
        if geometry.get("type") != "Point" or len(coordinates) < 2:
            continue
        try:
            lng, lat = float(coordinates[0]), float(coordinates[1])
        except (TypeError, ValueError):
            continue
        if west is not None and not (west <= lng <= east and south <= lat <= north):
            continue
        if any(prop(feature, key).casefold() != value for key, value in active_criteria.items()):
            continue
        output.append(feature)
    return output

# -------------------------------------------------------------
# LIVE HIMACHAL PRADESH LANDSLIDE & HAZARD NEWS WIRE
# -------------------------------------------------------------
_NEWS_CACHE: dict[str, Any] = {"timestamp": 0, "articles": []}
_NEWS_CACHE_TTL = 900  # 15 minutes in seconds

HP_LOCATIONS = [
    "himachal", "himachal pradesh",
    "mandi", "shimla", "kullu", "kinnaur", "kangra", "chamba", 
    "solan", "sirmaur", "sirmour", "bilaspur", "hamirpur", "una", 
    "lahaul", "spiti",
    "manali", "dharamshala", "dharamsala", "mcleodganj", "dalhousie", 
    "kasauli", "palampur", "paonta", "rampur", "rohru", "bharmour", "pandoh", 
    "aut", "larji", "parvati", "parbati", "beas", "sutlej", "sangla", "chitkul", "kalpa", 
    "reckong peo", "kaza", "keylong", "rohtang", "atal tunnel", "jalori", 
    "samej", "nigulsari", "kotropi", "kiratpur", "parwanoo", "jabli", "kalka-shimla",
    "shikari devi", "kamrau", "shillai", "suni", "theog", "narkanda", "karsog",
    "arki", "sundernagar", "jogindernagar", "baijnath", "nurpur", "jawali",
    "chopal", "jubbal", "kotkhai", "sarahan", "tapri", "pooh", "jhakri"
]

NON_HP_PRIMARY = [
    "in nepal", "nepal flood", "nepal landslide", "sikkim", "wayanad", "kerala", 
    "uttarakhand", "arunachal", "meghalaya", "manipur", "mizoram", "nagaland", 
    "tripura", "assam", "ladakh", "jabalpur", "bhopal", "bihar", "odisha", 
    "poonch", "kashmir", "bangladesh", "pakistan"
]

IRRELEVANT_NOISE = [
    "raksha bandhan", "diwali", "holiday", "festival", "fiscal landslide", 
    "election", "cricket", "bollywood", "cabinet", "bypoll", "congress", "bjp", 
    "assembly election", "no, the video is from"
]

HAZARD_KEYWORDS = [
    "landslide", "rockfall", "rockslide", "cloudburst", "flash flood", 
    "debris flow", "subsidence", "sinking", "slope", "boulder", "heavy rain", 
    "deluge", "highway blocked", "nh-", "nh ", "road blocked", "tunnel", 
    "erosion", "damaged", "washed away", "ravine", "alert", "warning", "toll", "traffic"
]

def _is_strictly_himachal(title: str, desc: str) -> bool:
    t_lower = title.casefold()
    d_lower = desc.casefold()
    combined = t_lower + " " + d_lower

    if any(nk in t_lower for nk in IRRELEVANT_NOISE):
        return False
    if "nepal" in t_lower or "trishuli" in t_lower:
        return False
    if not any(hk in combined for hk in HAZARD_KEYWORDS):
        return False
    if not any(k in combined for k in HP_LOCATIONS):
        return False

    has_hp_in_title = any(k in t_lower for k in HP_LOCATIONS)
    for other in NON_HP_PRIMARY:
        if other in t_lower and not has_hp_in_title:
            return False
        if other.startswith("in ") and other in t_lower:
            return False

    return True

def _classify_news_district(text: str) -> str:
    lower = text.casefold()
    if any(k in lower for k in ["lahaul", "spiti", "kaza", "keylong", "tabo", "lossar", "malling"]):
        return "Lahaul & Spiti"
    if any(k in lower for k in ["sirmaur", "sirmour", "paonta", "shillai", "kamrau", "nahan", "rajgarh"]):
        return "Sirmaur"
    if any(k in lower for k in ["kinnaur", "sangla", "chitkul", "kalpa", "reckong", "nigulsari", "urni", "pooh", "tapri", "nichar"]):
        return "Kinnaur"
    if any(k in lower for k in ["kullu", "manali", "sainj", "malana", "parvati", "parbati", "rohtang", "atal tunnel", "jalori", "bhuntar", "naggar"]):
        return "Kullu"
    if any(k in lower for k in ["shimla", "summer hill", "rampur", "rohru", "samej", "theog", "narkanda", "chopal", "jubbal", "kotkhai", "sarahan", "suni"]):
        return "Shimla"
    if any(k in lower for k in ["mandi", "pandoh", "kotropi", "sundernagar", "jogindernagar", "aut", "larji", "karsog", "padhar", "urla", "balh"]):
        return "Mandi"
    if any(k in lower for k in ["kangra", "dharamshala", "dharamsala", "mcleodganj", "palampur", "bhagsu", "nurpur", "baijnath", "jawali", "jawalamukhi"]):
        return "Kangra"
    if any(k in lower for k in ["solan", "kasauli", "parwanoo", "jabli", "kumarhatti", "arki", "kandaghat", "chail"]):
        return "Solan"
    if any(k in lower for k in ["chamba", "dalhousie", "bharmour", "tissa", "salooni", "manimahesh", "khajjiar", "chaurasi"]):
        return "Chamba"
    if "bilaspur" in lower or "ghumarwin" in lower or "swarghat" in lower:
        return "Bilaspur"
    if "hamirpur" in lower or "nadaun" in lower or "bhoranj" in lower or "barsar" in lower:
        return "Hamirpur"
    if "una" in lower or "amb" in lower or "haroli" in lower or "gagret" in lower:
        return "Una"
    return "Himachal Pradesh"

def _classify_news_category(text: str) -> str:
    lower = text.casefold()
    if any(k in lower for k in ["highway", "nh-", "nh ", "road", "traffic", "blocked", "commute", "tunnel", "parwanoo", "kiratpur", "pandoh", "kalka"]):
        return "Highway & Transport"
    if any(k in lower for k in ["cloudburst", "flash flood", "flood", "deluge", "inundat", "overflow", "river", "khad", "nullah", "water level"]):
        return "Flash Flood & Cloudburst"
    if any(k in lower for k in ["heavy rain", "incessant", "monsoon surge", "precipitation"]):
        return "Slope Incident & Field Report"
    return "Slope Incident & Field Report"

def _format_relative_time(dt: datetime) -> str:
    try:
        now = datetime.now(timezone.utc)
        diff = now - dt
        secs = int(diff.total_seconds())
        if secs < 0:
            return "Just now"
        if secs < 3600:
            return f"{max(1, secs // 60)}m ago"
        if secs < 86400:
            return f"{secs // 3600}h ago"
        days = secs // 86400
        if days == 1:
            return "1 day ago"
        if days < 30:
            return f"{days} days ago"
        return dt.strftime("%b %d, %Y")
    except Exception:
        return ""

def _get_fallback_news() -> list[dict[str, Any]]:
    return [
        {
            "id": "fb-1",
            "title": "Himachal's Key Chandigarh-Shimla National Highway on Landslide Edge, Geotechnical Survey Warns",
            "link": "https://www.tribuneindia.com",
            "source": "The Tribune India",
            "pub_date": "Recent Bulletin",
            "time_ago": "1 day ago",
            "timestamp": int(time.time()) - 86400,
            "district": "Solan",
            "category": "Highway & Transport",
            "snippet": "Multi-agency geological risk assessments highlight acute slope vulnerability along the Solan-Parwanoo and Shimla bypass corridors following repetitive monsoon shearing."
        },
        {
            "id": "fb-2",
            "title": "Samej Khad Hydro Catchment Debris Clearance & Mitigation Protocol Intensified",
            "link": "https://newsonair.gov.in",
            "source": "All India Radio",
            "pub_date": "Recent Bulletin",
            "time_ago": "2 days ago",
            "timestamp": int(time.time()) - 172800,
            "district": "Shimla",
            "category": "Flash Flood & Cloudburst",
            "snippet": "Disaster management forces continue systematic channel desiltation and slope stabilization works following high-altitude cloudburst surges near Rampur border."
        },
        {
            "id": "fb-3",
            "title": "Kiratpur-Manali NH-21 Stretch Near Pandoh Dam Reinforced with Rock Bolt Meshing",
            "link": "https://timesofindia.indiatimes.com",
            "source": "Times of India",
            "pub_date": "Recent Bulletin",
            "time_ago": "3 days ago",
            "timestamp": int(time.time()) - 259200,
            "district": "Mandi",
            "category": "Highway & Transport",
            "snippet": "NHAI and geotechnical teams deploy active rock-bolting, hydroseeding, and plum concrete retaining breast walls along vulnerable river scarp zones in Mandi."
        },
        {
            "id": "fb-4",
            "title": "IMD Issues Seasonal Warning for Fragile Slopes Across Kangra, Chamba and Mandi Valleys",
            "link": "https://www.ndtv.com",
            "source": "NDTV",
            "pub_date": "Recent Bulletin",
            "time_ago": "4 days ago",
            "timestamp": int(time.time()) - 345600,
            "district": "Kangra",
            "category": "Slope Incident & Field Report",
            "snippet": "State meteorological centre advises district authorities to maintain active surveillance over identified chronic landslide slips and loose scree deposits."
        },
        {
            "id": "fb-5",
            "title": "Kinnaur NH-5 Shooting Stone Mitigation: Drone Sensors Track Overhanging Escarpments",
            "link": "https://www.hindustantimes.com",
            "source": "Hindustan Times",
            "pub_date": "Recent Bulletin",
            "time_ago": "5 days ago",
            "timestamp": int(time.time()) - 432000,
            "district": "Kinnaur",
            "category": "Slope Incident & Field Report",
            "snippet": "Specialized teams carry out controlled rock scaling and barrier installation at Nigulsari and Batseri rockfall stretches on the Hindustan-Tibet Highway."
        }
    ]

def get_himachal_landslide_news(force_refresh: bool = False) -> list[dict[str, Any]]:
    global _NEWS_CACHE
    now_ts = time.time()
    if not force_refresh and _NEWS_CACHE["articles"] and (now_ts - _NEWS_CACHE["timestamp"]) < _NEWS_CACHE_TTL:
        return _NEWS_CACHE["articles"]

    query = '("Himachal Pradesh" OR Himachal) (landslide OR rockfall OR cloudburst OR "debris flow" OR "flash flood") when:60d'
    encoded_query = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded_query}&hl=en-IN&gl=IN&ceid=IN:en"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
    )
    articles: list[dict[str, Any]] = []

    try:
        with urllib.request.urlopen(req, timeout=7) as response:
            raw_xml = response.read().decode("utf-8", errors="replace")

        root = ET.fromstring(raw_xml)
        for item in root.findall("./channel/item"):
            raw_title = item.findtext("title") or ""
            raw_title = html.unescape(raw_title)
            raw_title = (
                raw_title.replace("\u2018", "'")
                .replace("\u2019", "'")
                .replace("\u201c", '"')
                .replace("\u201d", '"')
                .replace("\u2014", " - ")
                .replace("\u2013", " - ")
            )

            source_tag = item.findtext("source") or ""
            source_tag = html.unescape(source_tag).strip()

            clean_title = raw_title
            for sep in [" - ", " | ", " – ", " — "]:
                if sep in clean_title:
                    parts = clean_title.rsplit(sep, 1)
                    clean_title = parts[0].strip()
                    if not source_tag and len(parts) > 1:
                        source_tag = parts[1].strip()
            if " | " in clean_title:
                clean_title = clean_title.rsplit(" | ", 1)[0].strip()

            link = item.findtext("link") or ""
            pub_date_raw = item.findtext("pubDate") or ""
            
            pub_date_str = pub_date_raw
            time_ago_str = ""
            ts = int(now_ts)
            if pub_date_raw:
                try:
                    dt = email.utils.parsedate_to_datetime(pub_date_raw)
                    pub_date_str = dt.strftime("%b %d, %Y")
                    time_ago_str = _format_relative_time(dt)
                    ts = int(dt.timestamp())
                except Exception:
                    pub_date_str = pub_date_raw[:16]

            raw_desc = item.findtext("description") or ""
            clean_desc = re.sub(r"<[^>]+>", "", html.unescape(raw_desc)).strip()
            if not clean_desc or clean_desc == clean_title:
                clean_desc = f"Field monitoring report concerning slope stability, drainage disruption, or transportation safety across {_classify_news_district(clean_title)}."

            district = _classify_news_district(clean_title + " " + clean_desc)
            category = _classify_news_category(clean_title + " " + clean_desc)

            if _is_strictly_himachal(clean_title, clean_desc):
                articles.append({
                    "id": str(uuid.uuid4())[:8],
                    "title": clean_title,
                    "link": link,
                    "source": source_tag or "Himachal Media Wire",
                    "pub_date": pub_date_str,
                    "time_ago": time_ago_str,
                    "timestamp": ts,
                    "district": district,
                    "category": category,
                    "snippet": clean_desc
                })

        if articles:
            articles.sort(key=lambda a: a.get("timestamp", 0), reverse=True)
            _NEWS_CACHE["articles"] = articles
            _NEWS_CACHE["timestamp"] = now_ts
            return articles

    except Exception:
        if _NEWS_CACHE["articles"]:
            return _NEWS_CACHE["articles"]

    fallback = _get_fallback_news()
    _NEWS_CACHE["articles"] = fallback
    _NEWS_CACHE["timestamp"] = now_ts
    return fallback

@app.get("/")
def home():
    return render_template("index.html")

@app.get("/explore")
def explore():
    return render_template("explore.html", cesium_ion_token=CESIUM_ION_TOKEN)

@app.get("/api")
def api_index():
    return redirect(url_for("explore"))

@app.get("/api/geology/lookup")
def api_geology_lookup():
    """Returns synthesized GSI Bhukosh digital ground truth, Macrostrat/Rockd, and
    geotechnical rock mass classification properties for given coordinates."""
    lat_val = request.args.get("lat")
    lng_val = request.args.get("lng")
    district = request.args.get("district", "Mandi").strip() or "Mandi"
    observed = request.args.get("observed_rock", "").strip() or None

    try:
        lat = float(lat_val)
        lng = float(lng_val)
    except (TypeError, ValueError):
        return jsonify({
            "status": "error",
            "message": "Valid numeric 'lat' and 'lng' query parameters are required"
        }), 400

    dossier = geology_engine.get_geological_synthesis(
        lat=lat,
        lng=lng,
        district=district,
        field_observed_rock=observed,
    )
    return jsonify(dossier)

@app.get("/api/geology/catalog")
def api_geology_catalog():
    """Returns the full reference catalog of Himalayan rock mass classifications,
    mechanical properties, and field diagnostic keys."""
    return jsonify({
        "status": "success",
        "rock_database": geology_engine.HIMALAYAN_ROCK_DATABASE,
        "classification_standards": {
            "rmr": "Bieniawski (1989) Rock Mass Rating System",
            "gsi": "Hoek & Brown (1997) Geological Strength Index",
            "weathering": "IS:13365 (Part 1) / ISRM (1981) Weathering Classification W1–W5",
            "strength": "ISRM Field Hardness Scale R0–R6",
        },
    })

def get_historical_events():
    events_path = Path(__file__).resolve().parent / "data" / "historical_events.json"
    if events_path.exists():
        try:
            with open(events_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Error loading historical_events.json: {e}")
    return []

@app.get("/feed")
@app.get("/news")
def feed():
    tab = request.args.get("tab", "")
    if request.path == "/news":
        tab = "news"
    articles = get_himachal_landslide_news()
    events = get_historical_events()
    return render_template(
        "feed.html",
        initial_tab=tab,
        initial_news=articles,
        news_count=len(articles),
        historical_events=events,
        events_count=len(events),
        last_updated=time.strftime("%d %b %Y, %H:%M UTC", time.gmtime(_NEWS_CACHE["timestamp"])) if _NEWS_CACHE["timestamp"] else "Active"
    )

@app.get("/api/historical-events")
def api_historical_events():
    events = get_historical_events()
    category = request.args.get("category", "").strip().lower()
    district = request.args.get("district", "").strip().lower()
    query = request.args.get("q", "").strip().lower()

    if category and category != "all":
        events = [e for e in events if e.get("category", "").lower() == category]
    if district and district != "all":
        events = [e for e in events if district in e.get("district", "").lower()]
    if query:
        events = [
            e for e in events
            if query in e.get("title", "").lower()
            or query in e.get("summary", "").lower()
            or query in e.get("district", "").lower()
            or query in e.get("corridor", "").lower()
        ]
    return jsonify(events)

@app.get("/api/news")
def api_news():
    force_refresh = request.args.get("refresh", "").lower() in ("1", "true", "yes")
    articles = get_himachal_landslide_news(force_refresh=force_refresh)
    district_filter = request.args.get("district", "").strip()
    category_filter = request.args.get("category", "").strip()
    query = request.args.get("q", "").strip().casefold()

    filtered = articles
    if district_filter and district_filter.lower() != "all":
        filtered = [a for a in filtered if a["district"].casefold() == district_filter.casefold()]
    if category_filter and category_filter.lower() != "all":
        filtered = [a for a in filtered if a["category"].casefold() == category_filter.casefold()]
    if query:
        filtered = [
            a for a in filtered 
            if query in a["title"].casefold() 
            or query in a["source"].casefold() 
            or query in a["district"].casefold()
            or query in a["snippet"].casefold()
        ]

    return jsonify(
        success=True,
        total=len(articles),
        count=len(filtered),
        articles=filtered,
        last_updated=time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(_NEWS_CACHE["timestamp"])) if _NEWS_CACHE["timestamp"] else None
    )

@app.get("/report")
def report():
    return render_template("report.html")

@app.get("/about")
def about():
    return render_template("about.html")

@app.get("/terrain-lab")
@app.get("/himalayan-3d")
@app.get("/space-service")
def terrain_lab():
    return render_template("terrain_lab.html")


@lru_cache(maxsize=1)
def serialized_default_landslides() -> str:
    return json.dumps({"type": "FeatureCollection", "features": inventory()["features"]})

@lru_cache(maxsize=1)
def gzipped_default_landslides() -> bytes:
    return gzip.compress(serialized_default_landslides().encode("utf-8"), compresslevel=6)

@lru_cache(maxsize=1)
def cached_default_summary() -> dict[str, Any]:
    features = inventory()["features"]
    districts = {prop(f, "district") for f in features if prop(f, "district")}
    numeric_years = [int(prop(f, "year")) for f in features if prop(f, "year").isdigit()]
    periods = {prop(f, "period") for f in features if prop(f, "period")}
    return {
        "success": True,
        "total_records": len(features),
        "districts": len(districts),
        "district_names": sorted(districts),
        "periods": sorted(periods),
        "numeric_year_count": len(numeric_years),
        "earliest_year": min(numeric_years, default=None),
        "latest_year": max(numeric_years, default=None),
    }

@app.get("/api/landslides")
def landslides():
    if not request.args:
        if "gzip" in request.headers.get("Accept-Encoding", ""):
            response = Response(gzipped_default_landslides(), status=200, mimetype="application/json")
            response.headers["Content-Encoding"] = "gzip"
        else:
            response = Response(serialized_default_landslides(), status=200, mimetype="application/json")
        response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
        return response
    return jsonify(type="FeatureCollection", features=matching_features())

@app.get("/api/summary")
def summary():
    if not request.args:
        resp = jsonify(cached_default_summary())
        resp.headers["Cache-Control"] = "public, max-age=3600"
        return resp
    features = matching_features()
    districts = {prop(f, "district") for f in features if prop(f, "district")}
    numeric_years = [int(prop(f, "year")) for f in features if prop(f, "year").isdigit()]
    periods = {prop(f, "period") for f in features if prop(f, "period")}
    return jsonify(
        success=True,
        total_records=len(features),
        districts=len(districts),
        district_names=sorted(districts),
        periods=sorted(periods),
        numeric_year_count=len(numeric_years),
        earliest_year=min(numeric_years, default=None),
        latest_year=max(numeric_years, default=None),
    )

@lru_cache(maxsize=1)
def cached_districts_data() -> list[dict[str, Any]]:
    canonical = {feature["properties"]["district"].casefold(): feature["properties"]["district"] for feature in administrative_boundaries()["features"]}
    counts = {name: 0 for name in canonical.values()}
    for feature in inventory()["features"]:
        name = prop(feature, "district", "Unknown")
        canonical_name = canonical.get(name.casefold(), name)
        counts[canonical_name] = counts.get(canonical_name, 0) + 1
    return [{"district": k, "count": v} for k, v in sorted(counts.items())]

@lru_cache(maxsize=1)
def cached_years_data() -> list[dict[str, Any]]:
    counts = {}
    for feature in inventory()["features"]:
        value = prop(feature, "year")
        if value:
            counts[value] = counts.get(value, 0) + 1
    return [{"year": k, "count": v} for k, v in sorted(counts.items(), reverse=True)]

@lru_cache(maxsize=1)
def cached_categories_data() -> dict[str, Any]:
    result = {}
    for category in ("activity", "movement", "material"):
        counts = {}
        for feature in inventory()["features"]:
            value = prop(feature, category, "Unknown")
            counts[value] = counts.get(value, 0) + 1
        result[category] = [{"value": k, "count": v} for k, v in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]
    return result

@lru_cache(maxsize=32)
def cached_district_polygons(district: str) -> str:
    district_clean = district.strip().lower()
    if district_clean == "mandi":
        return cached_mandi_polygons()
    if district_clean and district_clean != "all":
        all_data = json.loads(cached_hp_polygons())
        filtered = [f for f in all_data.get("features", []) if (f.get("properties") or {}).get("district", "").lower() == district_clean]
        return json.dumps({"type": "FeatureCollection", "features": filtered})
    return cached_hp_polygons()

@app.get("/api/districts")
def districts():
    resp = jsonify(success=True, districts=cached_districts_data())
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp

@app.get("/api/years")
def years():
    resp = jsonify(success=True, years=cached_years_data())
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp

@app.get("/api/categories")
def categories():
    resp = jsonify(success=True, categories=cached_categories_data())
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp

@app.get("/api/district-boundaries")
def district_boundaries():
    if "gzip" in request.headers.get("Accept-Encoding", ""):
        response = Response(gzipped_boundaries(), status=200, mimetype="application/json")
        response.headers["Content-Encoding"] = "gzip"
    else:
        response = Response(serialized_boundaries(), status=200, mimetype="application/json")
    response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    return response

@app.get("/api/roads")
def roads():
    response = Response(cached_roads(), status=200, mimetype="application/json")
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response

@app.get("/api/landslide-polygons")
def landslide_polygons():
    district = request.args.get("district", "").strip().lower()
    content = cached_district_polygons(district)
    response = Response(content, status=200, mimetype="application/json")
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response

@app.get("/api/environmental-layers")
def environmental_layers():
    resp = jsonify(success=True, layers=cached_environmental_meta())
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp

def load_community_reports() -> list[dict[str, Any]]:
    return supabase_db.load_local_reports()

def save_community_reports(reports: list[dict[str, Any]]) -> None:
    supabase_db.save_local_reports(reports)

ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif", "heic", "heif", "avif", "jfif"}

def allowed_image_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS

@app.get("/api/reports")
def get_reports():
    reports = supabase_db.fetch_community_reports()
    features = []
    for rep in reports:
        try:
            lat = float(rep["latitude"])
            lng = float(rep["longitude"])
        except (KeyError, ValueError, TypeError):
            continue
        cached = ai_assessment.get_cached_assessment(rep.get("id", ""))
        if cached and cached.get("accuracy_metric") and cached["accuracy_metric"].get("reliability_pct") is not None:
            acc_metric = cached["accuracy_metric"]
        elif cached:
            acc_metric = ai_assessment.compute_report_accuracy_metric(cached, rep)
        else:
            baseline = ai_assessment.compute_deterministic_engineering_dossier(rep)
            acc_metric = baseline.get("accuracy_metric") or ai_assessment.compute_report_accuracy_metric(baseline, rep)

        features.append({
            "type": "Feature",
            "properties": {
                "id": rep.get("id"),
                "district": rep.get("district", "Unknown"),
                "incident_date": rep.get("incident_date", ""),
                "movement_type": rep.get("movement_type", "Unknown"),
                "severity": rep.get("severity", "Moderate"),
                "description": rep.get("description", ""),
                "reporter_name": rep.get("reporter_name", "Anonymous"),
                "photo_url": rep.get("photo_url", "") or ((rep.get("photo_urls") or [""])[0]),
                "photo_urls": rep.get("photo_urls") or ([rep["photo_url"]] if rep.get("photo_url") else []),
                "created_at": rep.get("created_at", ""),
                "accuracy_metric": acc_metric,
                "is_community_report": True
            },
            "geometry": {
                "type": "Point",
                "coordinates": [lng, lat]
            }
        })
    response = jsonify({"type": "FeatureCollection", "features": features})
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response

HP_DISTRICT_CENTROIDS: list[tuple[str, float, float]] = [
    ("Mandi", 31.7082, 76.9319),
    ("Shimla", 31.1048, 77.1734),
    ("Kullu", 31.9579, 77.1095),
    ("Kangra", 32.0998, 76.2691),
    ("Chamba", 32.5534, 76.1258),
    ("Solan", 30.9045, 77.0967),
    ("Sirmaur", 30.6000, 77.3000),
    ("Kinnaur", 31.6510, 78.4752),
    ("Lahaul And Spiti", 32.5694, 77.5855),
    ("Bilaspur", 31.3444, 76.7578),
    ("Hamirpur", 31.6862, 76.5213),
    ("Una", 31.4685, 76.2708),
]


def resolve_nearest_hp_district(lat: float, lng: float) -> str:
    """Resolves closest Himachal Pradesh administrative district from decimal coordinates."""
    best_dist = float("inf")
    best_name = "Mandi"
    for name, c_lat, c_lng in HP_DISTRICT_CENTROIDS:
        dist = photogrammetry_engine.haversine_distance_meters(lat, lng, c_lat, c_lng)
        if dist < best_dist:
            best_dist = dist
            best_name = name
    return best_name


@app.post("/api/reports")
def submit_report():
    photo_urls = []
    files_list = request.files.getlist("photos")
    if not files_list:
        files_list = request.files.getlist("photo")

    # Filter valid image files
    valid_files = [f for f in files_list if f and f.filename and allowed_image_file(f.filename)]

    # -------------------------------------------------------------
    # EXIF GPS EXTRACTION & DELTA CHECK (Cross-Photo Spatial Consistency)
    # -------------------------------------------------------------
    photo_coords: list[tuple[str, tuple[float, float]]] = []
    for file in valid_files:
        try:
            file.seek(0)
            coords = photogrammetry_engine.extract_exif_gps_coordinates(file.stream)
            file.seek(0)
            if coords:
                photo_coords.append((file.filename, coords))
        except Exception:
            try:
                file.seek(0)
            except Exception:
                pass

    # If multiple uploaded photos contain GPS metadata, verify spatial proximity (< 250m)
    if len(photo_coords) >= 2:
        for i in range(len(photo_coords)):
            for j in range(i + 1, len(photo_coords)):
                fn1, (lat1, lon1) = photo_coords[i]
                fn2, (lat2, lon2) = photo_coords[j]
                dist_m = photogrammetry_engine.haversine_distance_meters(lat1, lon1, lat2, lon2)
                if dist_m > 250.0:
                    return jsonify(
                        success=False,
                        error="INCONSISTENT_IMAGE_LOCATIONS",
                        message="Uploaded photos appear to be from different geographic locations. Please submit separate reports for separate landslide sites.",
                        details={
                            "photo_1": fn1,
                            "photo_2": fn2,
                            "distance_meters": round(dist_m, 1),
                            "max_allowed_distance_meters": 250.0,
                        }
                    ), 400

    # -------------------------------------------------------------
    # COORDINATES EXTRACTION: MANUAL INPUT OR PHOTO EXIF METADATA
    # -------------------------------------------------------------
    raw_lat = request.form.get("latitude")
    raw_lng = request.form.get("longitude")

    lat: float | None = None
    lng: float | None = None
    coordinates_source = "form_input"

    try:
        if raw_lat is not None and str(raw_lat).strip():
            lat = float(raw_lat)
        if raw_lng is not None and str(raw_lng).strip():
            lng = float(raw_lng)
    except (TypeError, ValueError):
        lat = None
        lng = None

    # Take coordinates from photo metadata if form coordinates were not supplied, zero, or out of bounds
    if (lat is None or lng is None or (lat == 0.0 and lng == 0.0)) and photo_coords:
        lat, lng = photo_coords[0][1]
        coordinates_source = "photo_metadata_exif"
    elif photo_coords and (lat is not None and lng is not None) and not (30.0 <= lat <= 34.0 and 75.0 <= lng <= 80.0):
        # Fallback to valid photo EXIF if form input was outside HP
        p_lat, p_lng = photo_coords[0][1]
        if 30.0 <= p_lat <= 34.0 and 75.0 <= p_lng <= 80.0:
            lat, lng = p_lat, p_lng
            coordinates_source = "photo_metadata_exif"

    if lat is None or lng is None or (lat == 0.0 and lng == 0.0):
        return jsonify(
            success=False,
            error="INVALID_COORDINATES",
            message="Valid decimal latitude and longitude are required (either manually entered, via GPS lock, or extracted from photo metadata)."
        ), 400

    if not (30.0 <= lat <= 34.0 and 75.0 <= lng <= 80.0):
        return jsonify(
            success=False, 
            error="OUT_OF_BOUNDS", 
            message=f"Coordinates ({lat:.4f}, {lng:.4f}) lie outside Himachal Pradesh boundaries (30.25°N–33.35°N, 75.45°E–79.20°E). Reporting is strictly limited to Himachal Pradesh terrain."
        ), 400

    district = request.form.get("district", "").strip()
    if not district or district.lower() in ("unknown", "select district...", "none"):
        district = resolve_nearest_hp_district(lat, lng)

    incident_date = request.form.get("incident_date", datetime.utcnow().strftime("%Y-%m-%d %H:%M")).strip()
    movement_type = request.form.get("movement_type", "Slide").strip()
    severity = request.form.get("severity", "Moderate").strip()
    description = request.form.get("description", "").strip()
    reporter_name = request.form.get("reporter_name", "Anonymous").strip()

    for file in valid_files:
        u = supabase_db.upload_report_image(file, file.filename)
        if u:
            photo_urls.append(u)
        if len(photo_urls) >= 4:
            break
    photo_url = photo_urls[0] if photo_urls else ""

    report_id = f"IITM-CR-{uuid.uuid4().hex[:8].upper()}"
    new_report = {
        "id": report_id,
        "latitude": round(lat, 5),
        "longitude": round(lng, 5),
        "district": district,
        "incident_date": incident_date,
        "movement_type": movement_type,
        "severity": severity,
        "description": description,
        "reporter_name": reporter_name,
        "photo_url": photo_url,
        "photo_urls": photo_urls,
        "coordinates_source": coordinates_source,
        "status": "active",
        "is_hidden": False,
        "ai_assessment": None,
        "created_at": datetime.utcnow().isoformat() + "Z"
    }
    if photo_coords:
        new_report["exif_coordinates"] = [round(photo_coords[0][1][0], 5), round(photo_coords[0][1][1], 5)]

    supabase_db.save_community_report(new_report)

    supabase_db.record_analytics_event(
        event_type="report_submitted",
        district=district,
        severity=severity,
        movement_type=movement_type,
        metadata={"report_id": report_id, "has_photo": bool(photo_url)}
    )

    return jsonify(success=True, report=new_report), 201

@app.post("/api/extract-exif-coords")
def extract_photo_coords_api():
    """Real-time endpoint for client-side auto-extraction of photo GPS coordinates.
    Accepts photo files and returns extracted decimal coordinates, nearest HP district,
    and territorial boundary verification.
    """
    files = request.files.getlist("photos") or request.files.getlist("photo") or []
    if not files and request.files.get("file"):
        files = [request.files.get("file")]

    valid_files = [f for f in files if f and f.filename and allowed_image_file(f.filename)]
    if not valid_files:
        return jsonify(success=False, error="NO_VALID_FILES", message="No valid image files provided"), 400

    results = []
    for f in valid_files:
        try:
            f.seek(0)
            coords = photogrammetry_engine.extract_exif_gps_coordinates(f.stream)
            f.seek(0)
            if coords:
                lat, lng = coords
                is_hp = (30.0 <= lat <= 34.0 and 75.0 <= lng <= 80.0)
                district = resolve_nearest_hp_district(lat, lng) if is_hp else None
                results.append({
                    "filename": f.filename,
                    "has_gps": True,
                    "latitude": lat,
                    "longitude": lng,
                    "district": district,
                    "is_in_hp": is_hp
                })
            else:
                results.append({
                    "filename": f.filename,
                    "has_gps": False
                })
        except Exception as e:
            results.append({
                "filename": f.filename,
                "has_gps": False,
                "error": str(e)
            })

    gps_found = [r for r in results if r.get("has_gps")]
    if gps_found:
        primary = gps_found[0]
        return jsonify(
            success=True,
            has_gps=True,
            latitude=primary["latitude"],
            longitude=primary["longitude"],
            district=primary.get("district"),
            is_in_hp=primary.get("is_in_hp", False),
            all_results=results
        )
    return jsonify(
        success=True,
        has_gps=False,
        message="No embedded GPS metadata found in uploaded image(s)",
        all_results=results
    )

@app.get("/api/export")
def export_dataset():
    district_param = request.args.get("district", "all").strip().lower()
    year_param = request.args.get("year", "all").strip().lower()
    export_format = request.args.get("format", "csv").strip().lower()

    features = inventory()["features"]
    filtered = []
    for f in features:
        f_district = prop(f, "district", "").lower()
        f_year = prop(f, "year", "").lower()

        if district_param and district_param != "all" and f_district != district_param:
            continue
        if year_param and year_param != "all" and f_year != year_param:
            continue
        filtered.append(f)

    clean_dist = district_param if district_param and district_param != "all" else "all_districts"
    clean_yr = year_param if year_param and year_param != "all" else "all_years"

    if export_format == "csv":
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "id", "latitude", "longitude", "district", "activity", 
            "movement_type", "material_type", "year", "distance_to_road_m"
        ])
        for idx, f in enumerate(filtered, start=1):
            coords = f.get("geometry", {}).get("coordinates", [0, 0])
            writer.writerow([
                f.get("id") or idx,
                coords[1] if len(coords) > 1 else "",
                coords[0] if len(coords) > 0 else "",
                prop(f, "district", "Himachal Pradesh"),
                prop(f, "activity", "Not recorded"),
                prop(f, "movement", "Not recorded"),
                prop(f, "material", "Not recorded"),
                prop(f, "year", "Not recorded"),
                prop(f, "distance_to_road_m", "") or (f.get("properties") or {}).get("distance_to_road_m", "")
            ])
        csv_data = output.getvalue()
        filename = f"HIMA-LENS_landslides_{clean_dist}_{clean_yr}.csv"
        response = Response(csv_data, mimetype="text/csv")
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    elif export_format == "geojson":
        geojson_data = json.dumps({"type": "FeatureCollection", "features": filtered}, indent=2)
        filename = f"HIMA-LENS_landslides_{clean_dist}_{clean_yr}.geojson"
        response = Response(geojson_data, mimetype="application/geo+json")
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    else:
        records = []
        for idx, f in enumerate(filtered, start=1):
            coords = f.get("geometry", {}).get("coordinates", [0, 0])
            records.append({
                "id": f.get("id") or idx,
                "latitude": coords[1] if len(coords) > 1 else None,
                "longitude": coords[0] if len(coords) > 0 else None,
                "district": prop(f, "district", "Himachal Pradesh"),
                "activity": prop(f, "activity", "Not recorded"),
                "movement_type": prop(f, "movement", "Not recorded"),
                "material_type": prop(f, "material", "Not recorded"),
                "year": prop(f, "year", "Not recorded")
            })
        json_data = json.dumps(records, indent=2)
        filename = f"HIMA-LENS_landslides_{clean_dist}_{clean_yr}.json"
        response = Response(json_data, mimetype="application/json")
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

@app.get("/api/health")
def health():
    try:
        count = len(inventory()["features"])
        boundary_count = len(administrative_boundaries()["features"])
        valid, error = True, None
    except Exception as exc:
        count, boundary_count, valid, error = 0, 0, False, str(exc)
    return jsonify(
        success=valid,
        status="ok" if valid else "degraded",
        application=APP_NAME,
        description=APP_DESCRIPTION,
        dataset_available=DATASET_PATH.exists(),
        boundaries_available=DISTRICT_BOUNDARIES_PATH.exists(),
        dataset=str(DATASET_PATH),
        feature_count=count,
        district_boundary_count=boundary_count,
        validation_error=error
    ), (200 if valid else 503)

_REPORT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_REPORT_CACHE_TTL = 180.0  # seconds (in-memory lookup cache to eliminate repeated 550ms Supabase roundtrips)

def invalidate_report_cache(report_id: str) -> None:
    clean_id = (report_id or "").strip()
    _REPORT_CACHE.pop(clean_id, None)
    for prefix in ("IITM-CR-", "HL-CR-", "IITM-STAR-"):
        for suffix in (clean_id.replace("IITM-CR-", "").replace("HL-CR-", "").replace("IITM-STAR-", ""),):
            _REPORT_CACHE.pop(prefix + suffix, None)

def find_report_by_id(report_id: str) -> dict[str, Any] | None:
    clean_id = (report_id or "").strip()
    if not clean_id:
        return None
    now = time.time()
    if clean_id in _REPORT_CACHE:
        ts, val = _REPORT_CACHE[clean_id]
        if now - ts < _REPORT_CACHE_TTL:
            return val

    rep = supabase_db.fetch_report_by_id(report_id)
    if rep:
        _REPORT_CACHE[clean_id] = (now, rep)
        return rep

    candidates = []
    if clean_id.startswith("IITM-CR-"):
        suffix = clean_id[8:]
        candidates = ["HL-CR-" + suffix, "IITM-STAR-" + suffix]
    elif clean_id.startswith("HL-CR-"):
        suffix = clean_id[6:]
        candidates = ["IITM-CR-" + suffix, "IITM-STAR-" + suffix]
    elif clean_id.startswith("IITM-STAR-"):
        suffix = clean_id[10:]
        candidates = ["IITM-CR-" + suffix, "HL-CR-" + suffix]

    for alt_id in candidates:
        if alt_id in _REPORT_CACHE:
            ts, val = _REPORT_CACHE[alt_id]
            if now - ts < _REPORT_CACHE_TTL:
                _REPORT_CACHE[clean_id] = (now, val)
                return val
        alt_rep = supabase_db.fetch_report_by_id(alt_id)
        if alt_rep:
            _REPORT_CACHE[alt_id] = (now, alt_rep)
            _REPORT_CACHE[clean_id] = (now, alt_rep)
            return alt_rep
    return None

@app.post("/api/reports/<report_id>/ai-assessment")
def generate_report_ai_assessment(report_id: str):
    report = find_report_by_id(report_id)
    if not report:
        return jsonify(success=False, error="REPORT_NOT_FOUND", message=f"Report '{report_id}' not found."), 404

    force = request.args.get("force", "").lower() in ("1", "true", "yes")
    assessment = ai_assessment.generate_ai_assessment(report, force_refresh=force)
    supabase_db.record_analytics_event(
        event_type="ai_assessment_run",
        district=report.get("district", "Unknown"),
        severity=report.get("severity", "Moderate"),
        movement_type=report.get("movement_type", "Unknown"),
        metadata={"report_id": report_id}
    )
    return jsonify(success=True, report_id=report_id, assessment=assessment)

@app.post("/api/reports/<report_id>/ai-assessment/save")
def save_custom_ai_assessment(report_id: str):
    report = find_report_by_id(report_id)
    if not report:
        return jsonify(success=False, error="REPORT_NOT_FOUND", message=f"Report '{report_id}' not found."), 404

    payload = request.get_json(silent=True) or {}
    if not payload:
        return jsonify(success=False, error="EMPTY_PAYLOAD", message="No assessment payload provided."), 400

    existing = ai_assessment.get_cached_assessment(report_id) or ai_assessment.compute_deterministic_engineering_dossier(report)
    merged = ai_assessment.deep_merge(existing, payload)
    ai_assessment.save_assessment_to_cache(report_id, merged)
    return jsonify(success=True, report_id=report_id, message="Custom assessment persisted.")


@app.route("/api/reports/<report_id>/vision-annotate", methods=["GET", "POST"])
def get_or_create_vision_annotation(report_id: str):
    """Generates or retrieves SAM-3 publication plate and metric photogrammetry for a report photo."""
    report = find_report_by_id(report_id)
    if not report:
        return jsonify(success=False, error="REPORT_NOT_FOUND", message=f"Report '{report_id}' not found."), 404

    photo_url = report.get("photo_url", "")
    if not photo_url:
        return jsonify(success=False, error="NO_PHOTO", message="Report does not have an attached photograph."), 400

    try:
        result = geotech_vision.segment_and_annotate(photo_url, identifier=report_id)
        return jsonify(success=True, report_id=report_id, **result)
    except Exception as exc:
        return jsonify(success=False, error="VISION_FAILED", message=str(exc)), 500


@app.post("/api/vision/segment-annotate")
def vision_segment_and_annotate_upload():
    """Direct testing and field photogrammetry API for uploaded images via Roboflow SAM-3."""
    if "image" in request.files:
        f = request.files["image"]
        raw_input = f.read()
    elif "file" in request.files:
        f = request.files["file"]
        raw_input = f.read()
    else:
        payload = request.get_json(silent=True) or {}
        photo_url = payload.get("photo_url") or payload.get("image_url")
        if photo_url:
            raw_input = photo_url
        elif payload.get("image_base64"):
            import base64
            raw_input = base64.b64decode(payload["image_base64"])
        else:
            return jsonify(
                success=False,
                error="MISSING_IMAGE",
                message="Upload an image file ('image' or 'file') or provide 'photo_url' in JSON.",
            ), 400

    try:
        custom_id = request.args.get("identifier")
        result = geotech_vision.segment_and_annotate(raw_input, identifier=custom_id)
        return jsonify(success=True, **result)
    except Exception as exc:
        return jsonify(success=False, error="VISION_FAILED", message=str(exc)), 500


@app.get("/report/pwd-sheet/<report_id>")
@app.get("/print/pwd-sheet/<report_id>")
def view_pwd_sheet(report_id: str):
    report = find_report_by_id(report_id)
    if not report:
        return f"Report with ID {report_id} was not found.", 404

    force = request.args.get("force", "").lower() in ("1", "true", "yes")
    annotated = request.args.get("annotated", "").lower() in ("1", "true", "yes")

    # If experimental annotated plate is requested (Admin only evaluation)
    display_report = dict(report)
    if annotated:
        annotated_file = BASE_DIR / "static" / "uploads" / "annotated" / f"sam3_annotated_{report_id}.png"
        if annotated_file.exists():
            display_report["photo_url"] = f"/static/uploads/annotated/sam3_annotated_{report_id}.png"
        elif report.get("photo_url"):
            try:
                res = geotech_vision.segment_and_annotate(report["photo_url"], identifier=report_id)
                display_report["photo_url"] = res.get("annotated_plate_url", report["photo_url"])
            except Exception:
                pass

    # Normalize photo_urls array (up to 4 images) with local backup enrichment
    clean_id = (report_id or "").strip()
    local_rep = next((r for r in supabase_db.load_local_reports() if str(r.get("id", "")).strip().casefold() in (clean_id.casefold(), report_id.casefold()) or str(r.get("id", "")).endswith(clean_id)), None)

    photo_urls = display_report.get("photo_urls") or []
    if isinstance(photo_urls, str):
        photo_urls = [photo_urls]
    elif not isinstance(photo_urls, list):
        photo_urls = []

    if (not photo_urls or len(photo_urls) <= 1) and local_rep and local_rep.get("photo_urls"):
        photo_urls = list(local_rep["photo_urls"])

    if not photo_urls and display_report.get("photo_url"):
        photo_urls = [display_report["photo_url"]]

    # Retain strictly authentic user-uploaded photos (no hardcoded filler images)

    display_report["photo_urls"] = photo_urls[:4]
    display_report["photo_url"] = photo_urls[0] if photo_urls else display_report.get("photo_url", "")

    # Read from cache or run deterministic calculation
    assessment = ai_assessment.generate_ai_assessment(report, force_refresh=force)
    assessment = ai_assessment.normalize_assessment_structure(assessment, report)
    boq = assessment.get("cost_estimate_boq") or geotech_engine.calculate_comprehensive_cost_and_loss_estimate(assessment, report)

    # Burn geodetic survey stamp onto evidence photographs (HIMA-LENS Forest Green Theme)
    try:
        import core.stamped_evidence as stamped_evidence
        telem = assessment.get("telemetry", {})
        stamped_urls = []
        for idx, u in enumerate(display_report["photo_urls"]):
            s_url = stamped_evidence.get_stamped_image_url(u, report_id, idx, telem, force_refresh=force)
            stamped_urls.append(s_url if s_url else u)
        display_report["stamped_photo_urls"] = stamped_urls
        display_report["stamped_photo_url"] = stamped_urls[0] if stamped_urls else display_report.get("photo_url", "")
    except Exception as exc:
        display_report["stamped_photo_urls"] = display_report["photo_urls"]
        display_report["stamped_photo_url"] = display_report.get("photo_url", "")

    return render_template("pwd_sheet.html", report=display_report, assessment=assessment, boq=boq)


@app.get("/api/reports/<report_id>/stamped-photo/<int:photo_idx>")
def get_stamped_photo_endpoint(report_id: str, photo_idx: int = 0):
    """Serves evidence photograph stamped directly with HIMA-LENS geodetic telemetry."""
    force = request.args.get("refresh") == "1"
    report = find_report_by_id(report_id)
    if not report:
        return jsonify(error="Report not found"), 404
    assessment = ai_assessment.get_cached_assessment(report_id) or ai_assessment.generate_ai_assessment(report)
    assessment = ai_assessment.normalize_assessment_structure(assessment, report)
    telem = assessment.get("telemetry", {})
    photo_urls = report.get("photo_urls") or ([report.get("photo_url")] if report.get("photo_url") else [])
    if photo_idx >= len(photo_urls) or photo_idx < 0:
        return jsonify(error="Photo index out of range"), 404

    import core.stamped_evidence as stamped_evidence
    stamped_url = stamped_evidence.get_stamped_image_url(photo_urls[photo_idx], report_id, photo_idx, telem, force_refresh=force)
    if stamped_url and stamped_url.startswith("/"):
        from flask import send_file
        local_path = BASE_DIR / stamped_url.lstrip("/")
        if local_path.exists():
            return send_file(local_path, mimetype="image/jpeg")
    return redirect(photo_urls[photo_idx])

@app.get("/report/solution-sheet/<report_id>")
@app.get("/report/pwd-sheet-v1/<report_id>")
@app.get("/report/legacy-sheet/<report_id>")
def view_legacy_pwd_sheet(report_id: str):
    """Preserved classic v1.0 3-page PWD engineering assessment format (Mitigation & Solution Report)."""
    report = find_report_by_id(report_id)
    if not report:
        return f"Report with ID {report_id} was not found.", 404

    force = request.args.get("force", "").lower() in ("1", "true", "yes")
    assessment = ai_assessment.generate_ai_assessment(report, force_refresh=force)
    assessment = ai_assessment.normalize_assessment_structure(assessment, report)
    boq = assessment.get("cost_estimate_boq") or geotech_engine.calculate_comprehensive_cost_and_loss_estimate(assessment, report)
    return render_template("archive/pwd_sheet_v1.html", report=report, assessment=assessment, boq=boq)

@app.get("/report/cost-estimate/<report_id>")
def get_cost_estimate(report_id: str):
    report = find_report_by_id(report_id)
    if not report:
        return jsonify(success=False, error="REPORT_NOT_FOUND", message=f"Report {report_id} not found."), 404

    force = request.args.get("force", "").lower() in ("1", "true", "yes")
    assessment = ai_assessment.generate_ai_assessment(report, force_refresh=force)
    assessment = ai_assessment.normalize_assessment_structure(assessment, report)
    return jsonify(success=False, message="Cost estimation and BOQ calculations are suspended.")

@app.route("/report/schematic/<report_id>", methods=["GET", "POST"])
@app.route("/api/report/<report_id>/schematic", methods=["GET", "POST"])
def get_report_schematic(report_id: str):
    """Returns the ML-derived kinematic geotechnical cross-section schematic SVG and parameters.
    Supports live dynamic parameter rendering via POST or query parameters."""
    report = find_report_by_id(report_id)
    if not report:
        return jsonify(success=False, error="REPORT_NOT_FOUND", message=f"Report {report_id} not found."), 404

    payload = request.get_json(silent=True) if request.method == "POST" else None
    if not payload:
        payload = request.args.to_dict()

    dynamic_keys = ("failure_vector", "scarp_height_m", "affected_length_m", "debris_width_m", "debris_thickness_m", "cut_slope_angle_deg", "slip_surface_dip_deg", "carriageway_formation_m", "carriageway_open_m", "include_wall")
    if any(k in payload for k in dynamic_keys):
        failure_vec = str(payload.get("failure_vector") or "UPHILL_CUT_SLOPE").strip()
        try:
            h_scarp = float(payload.get("scarp_height_m") or 7.6)
        except (TypeError, ValueError):
            h_scarp = 7.6
        try:
            l_affected = float(payload.get("affected_length_m") or 17.0)
        except (TypeError, ValueError):
            l_affected = 17.0
        try:
            w_debris = float(payload.get("debris_width_m") or 8.0)
        except (TypeError, ValueError):
            w_debris = 8.0
        try:
            d_debris = float(payload.get("debris_thickness_m") or 1.5)
        except (TypeError, ValueError):
            d_debris = 1.5
        try:
            cut_ang = float(payload.get("cut_slope_angle_deg") or 66.0)
        except (TypeError, ValueError):
            cut_ang = 66.0
        try:
            slip_dip = float(payload.get("slip_surface_dip_deg") or 57.0)
        except (TypeError, ValueError):
            slip_dip = 57.0
        try:
            w_pre = float(payload.get("carriageway_formation_m") or 5.25)
        except (TypeError, ValueError):
            w_pre = 5.25
        try:
            w_post = float(payload.get("carriageway_open_m") or 2.30)
        except (TypeError, ValueError):
            w_post = 2.30

        inc_wall_raw = payload.get("include_wall")
        include_wall = True if inc_wall_raw is None else (str(inc_wall_raw).lower() in ("true", "1", "yes"))
        optical_geometry = {
            "failure_vector": failure_vec,
            "scarp_height_m": h_scarp,
            "affected_length_m": l_affected,
            "debris_width_m": w_debris,
            "debris_thickness_m": d_debris,
            "cut_slope_angle_deg": cut_ang,
            "slip_surface_dip_deg": slip_dip,
            "carriageway_formation_m": w_pre,
            "carriageway_open_m": w_post,
            "include_wall": include_wall,
        }
        partial_dossier = {
            "observed_features": {"optical_geometry": optical_geometry},
            "optical_geometry": optical_geometry,
            "site_context": {"road_width_pre_disaster_m": w_pre, "road_width_post_disaster_m": w_post},
            "district": report.get("district", "Mandi"),
            "latitude": report.get("latitude", 31.708),
            "longitude": report.get("longitude", 76.932),
        }
        pdm = geotech_engine.build_project_data_model(dossier=partial_dossier, report=report)
        partial_dossier["project_data_model"] = pdm
        partial_dossier["unified_geometry"] = pdm["unified_geometry"]
        partial_dossier["stability_analysis"] = pdm["stability_analysis"]

        svg = geotech_schematic.generate_schematic_svg(partial_dossier, report, unique_suffix=report_id)
        params = geotech_schematic.extract_ml_kinematic_parameters(partial_dossier, report)

        if request.args.get("raw") == "svg":
            return Response(svg, mimetype="image/svg+xml")

        return jsonify(
            success=True,
            report_id=report_id,
            top_badge=params.get("top_badge"),
            kinematic_parameters=params,
            schematic_svg=svg,
        )

    force = request.args.get("force", "").lower() in ("1", "true", "yes")
    assessment = ai_assessment.generate_ai_assessment(report, force_refresh=force)
    assessment = ai_assessment.normalize_assessment_structure(assessment, report)
    params = geotech_schematic.extract_ml_kinematic_parameters(assessment, report)
    svg = assessment.get("schematic_svg") or geotech_schematic.generate_schematic_svg(assessment, report)

    if request.args.get("raw") == "svg":
        return Response(svg, mimetype="image/svg+xml")

    return jsonify(
        success=True,
        report_id=report_id,
        top_badge=assessment.get("schematic_top_badge") or params.get("top_badge"),
        kinematic_parameters=params,
        schematic_svg=svg,
    )

@app.post("/api/report/<report_id>/parameters")
def update_report_parameters(report_id: str):
    """Updates physical engineering parameters for a report docket with live Cruden & Varnes
    recalculation, ProjectDataModel binding, and persistence."""
    report = find_report_by_id(report_id)
    if not report:
        return jsonify(success=False, error="REPORT_NOT_FOUND", message=f"Report {report_id} not found."), 404

    data = request.get_json() or {}

    failure_vec = str(data.get("failure_vector") or "UPHILL_CUT_SLOPE").strip()
    try:
        h_scarp = float(data.get("scarp_height_m") or 7.6)
    except (TypeError, ValueError):
        h_scarp = 7.6
    try:
        l_affected = float(data.get("affected_length_m") or 17.0)
    except (TypeError, ValueError):
        l_affected = 17.0
    try:
        w_debris = float(data.get("debris_width_m") or 8.0)
    except (TypeError, ValueError):
        w_debris = 8.0
    try:
        d_debris = float(data.get("debris_thickness_m") or 1.5)
    except (TypeError, ValueError):
        d_debris = 1.5
    try:
        cut_ang = float(data.get("cut_slope_angle_deg") or 66.0)
    except (TypeError, ValueError):
        cut_ang = 66.0
    try:
        slip_dip = float(data.get("slip_surface_dip_deg") or 57.0)
    except (TypeError, ValueError):
        slip_dip = 57.0
    try:
        w_pre = float(data.get("carriageway_formation_m") or 5.25)
    except (TypeError, ValueError):
        w_pre = 5.25
    try:
        w_post = float(data.get("carriageway_open_m") or 2.30)
    except (TypeError, ValueError):
        w_post = 2.30
    notes = str(data.get("engineer_notes") or "").strip()

    inc_wall_raw = data.get("include_wall")
    include_wall = True if inc_wall_raw is None else (str(inc_wall_raw).lower() in ("true", "1", "yes"))
    optical_geometry = {
        "failure_vector": failure_vec,
        "scarp_height_m": h_scarp,
        "affected_length_m": l_affected,
        "debris_width_m": w_debris,
        "debris_thickness_m": d_debris,
        "cut_slope_angle_deg": cut_ang,
        "slip_surface_dip_deg": slip_dip,
        "carriageway_formation_m": w_pre,
        "carriageway_open_m": w_post,
        "include_wall": include_wall,
    }

    partial_dossier = {
        "observed_features": {"optical_geometry": optical_geometry},
        "optical_geometry": optical_geometry,
        "site_context": {"road_width_pre_disaster_m": w_pre, "road_width_post_disaster_m": w_post},
        "district": report.get("district", "Mandi"),
        "latitude": report.get("latitude", 31.708),
        "longitude": report.get("longitude", 76.932),
    }
    pdm = geotech_engine.build_project_data_model(dossier=partial_dossier, report=report)

    cached = ai_assessment.get_cached_assessment(report_id) or ai_assessment.compute_deterministic_engineering_dossier(report)
    cached["validation_status"] = "VERIFIED_FIELD_ENGINEER"
    cached["is_engineer_verified"] = True
    cached["is_landslide_or_terrain"] = True
    verified_time = datetime.utcnow().strftime("%d %b %Y, %H:%M UTC")
    cached["engineer_verified_at"] = verified_time
    if notes:
        cached["engineer_verification_notes"] = notes
        cached["senior_engineer_remarks"] = f"VERIFIED BY FIELD ENGINEER ({verified_time}): {notes}"

    cached["optical_geometry"] = optical_geometry
    if "observed_features" not in cached or not isinstance(cached["observed_features"], dict):
        cached["observed_features"] = {}
    cached["observed_features"]["optical_geometry"] = optical_geometry

    cached["project_data_model"] = pdm
    cached["unified_geometry"] = pdm["unified_geometry"]
    cached["stability_analysis"] = pdm["stability_analysis"]
    cached["financial_summary"] = {}
    cached["statutory_capital_works_outlay"] = {}
    cached["boq_items"] = []
    cached["loss_items"] = []
    cached["cost_estimate_boq"] = {}
    cached["source"] = f"Field Engineer Verified Docket ({verified_time})"
    cached["diagnostic_notice"] = f"Parameters verified by Field Engineer on {verified_time}. Cruden & Varnes (1996) volumetric modeling active."

    import geotech_schematic
    cached["schematic_svg"] = geotech_schematic.generate_schematic_svg(cached, report, unique_suffix=report_id)
    cached["schematic_top_badge"] = geotech_schematic.extract_ml_kinematic_parameters(cached, report)["top_badge"]

    ai_assessment.save_assessment_to_cache(report_id, cached)
    invalidate_report_cache(report_id)

    return jsonify(
        success=True,
        report_id=report_id,
        assessment=cached,
        message="Engineering parameters verified and applied successfully.",
    )

@app.post("/api/report/<report_id>/reset-parameters")
def reset_report_parameters(report_id: str):
    """Resets manual overrides and recomputes the baseline assessment."""
    report = find_report_by_id(report_id)
    if not report:
        return jsonify(success=False, error="REPORT_NOT_FOUND", message=f"Report {report_id} not found."), 404

    # Reset to authoritative deterministic baseline
    baseline = ai_assessment.compute_deterministic_engineering_dossier(report)
    assessment = ai_assessment.normalize_assessment_structure(baseline, report)
    ai_assessment.save_assessment_to_cache(report_id, assessment)
    invalidate_report_cache(report_id)

    return jsonify(
        success=True,
        report_id=report_id,
        assessment=assessment,
        message="Parameters reset to original baseline.",
    )

@app.get("/report/boq-sheet/<report_id>")
def view_boq_sheet(report_id: str):
    """Sheet 3 (Cost & BOQ) deprecated/redirected to Sheet 1: Preliminary Report."""
    return redirect(f"/report/pwd-sheet/{report_id}")

@app.get("/report/boq-sheet-v1/<report_id>")
@app.get("/report/legacy-boq/<report_id>")
def view_legacy_boq_sheet(report_id: str):
    """Preserved classic v1.0 BOQ redirected to Sheet 1: Preliminary Report."""
    return redirect(f"/report/pwd-sheet/{report_id}")

@app.get("/admin")
@app.get("/admin/analytics")
def admin_command_console():
    """Central Administrative Command Center for HIMA-LENS."""
    district = request.args.get("district", "all").strip()
    time_range = request.args.get("time_range", "7d").strip()
    active_tab = request.args.get("tab", "triage").strip()

    summary = supabase_db.fetch_analytics_summary(district=district, time_range=time_range)
    all_reports = supabase_db.fetch_community_reports(include_hidden=True)
    broadcast = supabase_db.get_active_broadcast()
    cap_alert = cap_engine.get_active_cap_alert()
    cap_xml = cap_engine.get_active_cap_xml()

    return render_template(
        "admin.html",
        summary=summary,
        reports=all_reports,
        broadcast=broadcast,
        cap_alert=cap_alert,
        cap_xml=cap_xml,
        current_district=district,
        current_range=time_range,
        active_tab=active_tab,
    )


# =============================================================================
# STANDALONE HIDDEN EXPERIMENTAL PHOTOGRAMMETRY & VISION LAB
# =============================================================================

@app.get("/experimental/photogrammetry-lab")
def experimental_photogrammetry_lab():
    """Completely unlisted, standalone experimental photogrammetry lab (hidden from main site and admin page)."""
    return render_template("hidden_photogrammetry_lab.html")


@app.post("/api/experimental/photogrammetry/analyze")
def api_experimental_photogrammetry_analyze():
    """Runs the 3-modality precision photogrammetry pipeline (EXIF + Depth V2 + Ground Control + SAM-3)."""
    raw_input = None
    ground_control_points = None
    run_depth_v2 = True
    focal_override = None
    road_formation_w = 5.25

    if "image" in request.files:
        f = request.files["image"]
        raw_input = f.read()
        run_depth_v2 = request.form.get("run_depth_v2", "true").lower() in ("1", "true", "yes")
        road_formation_w = float(request.form.get("road_formation_w", 5.25))
        gcp_str = request.form.get("gcp_json")
        if gcp_str:
            try:
                ground_control_points = json.loads(gcp_str)
            except Exception:
                pass
    else:
        payload = request.get_json(silent=True) or {}
        raw_input = payload.get("photo_url") or payload.get("image_url")
        run_depth_v2 = bool(payload.get("run_depth_v2", True))
        road_formation_w = float(payload.get("road_formation_w", 5.25))
        focal_override = payload.get("focal_length_mm")
        ground_control_points = payload.get("ground_control_points")

    if not raw_input:
        return jsonify(success=False, error="NO_IMAGE", message="Provide an image file or 'photo_url' in request."), 400

    try:
        result = photogrammetry_engine.execute_precision_photogrammetry(
            raw_input,
            ground_control_points=ground_control_points,
            focal_length_override_mm=focal_override,
            road_formation_w=road_formation_w,
            run_depth_v2=run_depth_v2,
        )
        return jsonify(success=True, **result)
    except Exception as exc:
        return jsonify(success=False, error="PHOTOGRAMMETRY_FAILED", message=str(exc)), 500


@app.post("/api/admin/vision/batch-annotate")
def admin_batch_vision_annotate():
    """Admin endpoint to batch-run SAM-3 photogrammetry across all community reports with photos."""
    reports = supabase_db.fetch_community_reports(include_hidden=True)
    results = []
    for r in reports:
        photo_url = r.get("photo_url")
        if not photo_url:
            continue
        rid = r.get("id")
        try:
            res = geotech_vision.segment_and_annotate(photo_url, identifier=rid)
            results.append({
                "report_id": rid,
                "status": "SUCCESS",
                "plate_url": res["annotated_plate_url"],
                "metrics": res["metrics"],
            })
        except Exception as exc:
            results.append({"report_id": rid, "status": "ERROR", "error": str(exc)})
    return jsonify(success=True, results=results)

@app.get("/api/admin/metrics")
def api_admin_metrics():
    """API endpoint providing real-time telemetry metrics and district distribution."""
    district = request.args.get("district", "all").strip()
    time_range = request.args.get("time_range", "7d").strip()
    summary = supabase_db.fetch_analytics_summary(district=district, time_range=time_range)
    return jsonify(success=True, summary=summary)

@app.post("/api/admin/reports/<report_id>/status")
def admin_update_report_status(report_id: str):
    """Admin endpoint to verify, hide, or restore a community report."""
    data = request.get_json(silent=True) or request.form
    new_status = (data.get("status") or "active").strip().lower()
    is_hidden_param = data.get("is_hidden")
    is_hidden = None
    if is_hidden_param is not None:
        is_hidden = bool(str(is_hidden_param).lower() in ("true", "1"))

    success = supabase_db.update_report_status(report_id, new_status, is_hidden=is_hidden)
    if success:
        return jsonify(success=True, report_id=report_id, status=new_status, is_hidden=is_hidden)
    return jsonify(success=False, error="UPDATE_FAILED", message="Failed to update report status."), 500

@app.post("/api/admin/reports/<report_id>/delete")
def admin_delete_report(report_id: str):
    """Admin endpoint to permanently delete a spam or invalid report."""
    success = supabase_db.delete_report(report_id)
    if success:
        return jsonify(success=True, deleted_id=report_id)
    return jsonify(success=False, error="DELETE_FAILED", message="Failed to delete report."), 500

@app.post("/api/admin/reports/batch")
def admin_batch_reports():
    """Admin batch endpoint to hide, unhide, or delete multiple reports at once."""
    data = request.get_json(silent=True) or request.form
    action = str(data.get("action") or "").strip().lower()
    report_ids = data.get("report_ids") or []
    if isinstance(report_ids, str):
        report_ids = [x.strip() for x in report_ids.split(",") if x.strip()]
    if not report_ids:
        return jsonify(success=False, error="NO_IDS", message="No report IDs provided."), 400

    affected = []
    if action == "delete":
        for rid in report_ids:
            if supabase_db.delete_report(rid):
                affected.append(rid)
    elif action == "hide":
        for rid in report_ids:
            if supabase_db.update_report_status(rid, "hidden", is_hidden=True):
                affected.append(rid)
    elif action == "unhide":
        for rid in report_ids:
            if supabase_db.update_report_status(rid, "active", is_hidden=False):
                affected.append(rid)
    elif action == "verify":
        for rid in report_ids:
            if supabase_db.update_report_status(rid, "verified", is_hidden=False):
                affected.append(rid)
    else:
        return jsonify(success=False, error="INVALID_ACTION", message="Action must be delete, hide, unhide, or verify."), 400

    return jsonify(success=True, action=action, count=len(affected), affected_ids=affected)

@app.post("/api/admin/reports/<report_id>/trigger-ai")
def admin_trigger_ai(report_id: str):
    """Admin endpoint to force-run Gemini AI geotechnical assessment and generate PWD/BOQ sheet."""
    report = supabase_db.fetch_report_by_id(report_id)
    if not report:
        return jsonify(success=False, error="NOT_FOUND", message=f"Report '{report_id}' not found."), 404

    assessment = ai_assessment.generate_ai_assessment(report, force_refresh=True)
    return jsonify(success=True, report_id=report_id, assessment=assessment)

@app.post("/api/admin/broadcast")
def admin_set_broadcast():
    """Admin endpoint to set and publish a live state highway emergency advisory."""
    data = request.get_json(silent=True) or request.form
    title = data.get("title", "STATE HIGHWAY ADVISORY")
    message = data.get("message", "")
    severity = data.get("severity", "critical")
    link = data.get("link", "/feed")
    is_active = str(data.get("is_active", "true")).lower() in ("true", "1")

    if not message.strip():
        return jsonify(success=False, error="EMPTY_MESSAGE", message="Advisory message cannot be blank."), 400

    result = supabase_db.set_active_broadcast(
        title=title, message=message, severity=severity, link=link, is_active=is_active
    )
    return jsonify(success=True, broadcast=result)

@app.post("/api/admin/broadcast/dismiss")
def admin_dismiss_broadcast():
    """Admin endpoint to dismiss/clear the live emergency advisory."""
    supabase_db.dismiss_active_broadcast()
    return jsonify(success=True, message="Broadcast dismissed.")

# ====================================================================
# COMMON ALERTING PROTOCOL (CAP v1.2) GOVERNMENT CELL BROADCAST APIs
# ====================================================================

@app.get("/api/alerts/cap.xml")
def get_cap_xml_feed():
    """Official OASIS CAP v1.2 XML Syndication Feed for NDMA / C-DOT / State Emergency Cells."""
    xml_data = cap_engine.get_active_cap_xml()
    resp = Response(xml_data, mimetype="application/xml")
    resp.headers["Content-Type"] = "application/xml; charset=utf-8"
    resp.headers["Cache-Control"] = "public, max-age=60"
    return resp

@app.get("/api/alerts/cap.json")
def get_cap_json():
    """JSON representation of the active Common Alerting Protocol emergency advisory."""
    return jsonify(success=True, alert=cap_engine.get_active_cap_alert())

@app.get("/api/alerts/cap/<alert_id>.xml")
def get_archived_cap_xml(alert_id: str):
    """Retrieves an archived CAP v1.2 XML alert document by ID."""
    xml_file = cap_engine.CAP_DIR / f"{alert_id}.xml"
    if xml_file.exists():
        resp = Response(xml_file.read_text(encoding="utf-8"), mimetype="application/xml")
        resp.headers["Content-Type"] = "application/xml; charset=utf-8"
        return resp
    return Response("<error>CAP alert document not found</error>", status=404, mimetype="application/xml")

@app.post("/api/admin/cap/dispatch")
def admin_dispatch_cap():
    """Admin endpoint to format, sign, and dispatch an official CAP-SACHET Cell Broadcast alert."""
    payload = request.get_json(silent=True) or request.form.to_dict()
    if not payload.get("headline"):
        return jsonify(success=False, error="EMPTY_HEADLINE", message="Headline cannot be empty."), 400

    alert_record = cap_engine.dispatch_cap_alert(payload)

    # Automatically synchronize with the website top emergency banner
    supabase_db.set_active_broadcast(
        title=alert_record.get("headline", ""),
        message=alert_record.get("description", ""),
        severity="critical" if alert_record.get("severity_cap") in ("Extreme", "Severe") else "warning",
        link=alert_record.get("web", "/feed"),
        is_active=True
    )

    return jsonify(success=True, alert=alert_record, xml_feed_url="/api/alerts/cap.xml")

@app.post("/api/admin/cap/cancel")
def admin_cancel_cap():
    """Admin endpoint to issue an official CAP 1.2 Cancel notice and deactivate cell broadcast."""
    data = request.get_json(silent=True) or request.form
    reason = data.get("reason", "Hazard cleared by district authorities.")
    cancelled = cap_engine.cancel_active_cap_alert(reason=reason)
    supabase_db.dismiss_active_broadcast()
    return jsonify(success=True, alert=cancelled, message="CAP Cell Broadcast alert cancelled.")

@app.get("/api/v1/risk/site")
def api_v1_risk_site():
    """Returns H3 Res 9 geospatial telemetry, SHALSTAB threshold, conformal uncertainty,
    TreeSHAP drivers, live Open-Meteo rainfall risk, and HPPWD manual citations for (lat, lng)."""
    try:
        lat = float(request.args.get("lat", ""))
        lng = float(request.args.get("lng", ""))
    except (TypeError, ValueError):
        return jsonify(success=False, error="INVALID_COORDS", message="Provide numeric lat and lng query parameters."), 400
    import core.h3_spatial_lookup as h3_spatial_lookup
    data = h3_spatial_lookup.lookup_site_telemetry(lat, lng)
    if not data:
        return jsonify(
            success=False,
            error="TELEMETRY_UNAVAILABLE",
            message="hp_h3_telemetry.sqlite not present or coordinate outside Himachal Pradesh coverage.",
        ), 404
    return jsonify(success=True, telemetry=data)


@app.get("/api/v1/risk/research-summary")
def api_v1_research_summary():
    """Returns Stage 8 ablation, 2023 monsoon hindcast, and EO vision metrics when bundled."""
    for p in (
        BASE_DIR / "data" / "research" / "research_summary.json",
        Path("/mnt/data/export/research/research_summary.json"),
    ):
        if p.exists():
            try:
                return jsonify(success=True, summary=json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                pass
    return jsonify(success=False, error="NOT_FOUND", message="research_summary.json not present locally."), 404


@app.errorhandler(FileNotFoundError)
def missing_dataset(error):
    return jsonify(success=False, error="DATASET_NOT_FOUND", message=str(error)), 404

if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)

