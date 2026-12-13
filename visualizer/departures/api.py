"""AVV EFA JSON adapter, based on the standalone departure demo."""
import json
import sys
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

DEFAULT_BASE = "https://fahrtauskunft.avv-augsburg.de/efa/"
TIMEZONE = ZoneInfo("Europe/Berlin")


def as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def get_json(base, endpoint, params, debug=False):
    url = base.rstrip("/") + "/" + endpoint + "?" + urlencode(params)
    if debug:
        print(f"Request: {url}", file=sys.stderr)
    req = Request(url, headers={
        "User-Agent": "spotify-visualizer/1.0 (personal departure display)",
        "Accept": "application/json, text/plain, */*",
    })
    try:
        with urlopen(req, timeout=12) as res:
            body = res.read()
    except HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {base}: {exc.reason}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Network error contacting {base}: {exc}") from exc

    try:
        data = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        excerpt = body[:160].decode("utf-8", errors="replace").replace("\n", " ")
        raise RuntimeError(f"Expected EFA JSON, received: {excerpt!r}") from exc
    if debug:
        print("Top-level response keys:", list(data) if isinstance(data, dict) else type(data).__name__, file=sys.stderr)
    if not isinstance(data, dict):
        raise RuntimeError("Expected an EFA JSON object")
    return data


def stop_candidates(data):
    """Support modern `locations` and legacy `stopFinder.points.point` results."""
    locations = as_list(data.get("locations"))
    if locations:
        return locations
    finder = data.get("stopFinder") or {}
    if not isinstance(finder, dict):
        return []
    points = finder.get("points") or {}
    if isinstance(points, dict):
        return as_list(points.get("point"))
    return as_list(points)


def value_text(value):
    if isinstance(value, dict):
        for key in ("id", "name", "text", "value", "nameWO", "object"):
            if key in value and not isinstance(value[key], (dict, list)):
                return str(value[key])
        return ""
    return str(value) if value is not None else ""


def stop_id(entry):
    return value_text(entry.get("id") or entry.get("ref") or entry.get("stateless") or entry.get("object"))


def stop_name(entry):
    return value_text(entry.get("name") or entry.get("nameWO") or entry.get("disassembledName"))


def find_stop(base, query, debug=False):
    data = get_json(base, "XML_STOPFINDER_REQUEST", {
        "outputFormat": "JSON",
        "language": "de",
        "type_sf": "any",
        "name_sf": query,
        "anyObjFilter_sf": "2",  # Stops, not address or POI results
        "anyMaxSizeHitList": "15",
    }, debug)
    candidates = [s for s in stop_candidates(data) if isinstance(s, dict) and stop_id(s)]
    if debug:
        print("Stop candidates:", [(stop_id(s), stop_name(s)) for s in candidates], file=sys.stderr)
    if not candidates:
        raise RuntimeError("No stops returned for the requested name. Try --stop 'Rathausplatz' --debug")

    # Prefer Augsburg, then an exact stop suffix and EFA's match quality.
    def score(entry):
        name = stop_name(entry).casefold()
        return (
            int("augsburg" in name),
            int(name.endswith(query.casefold()) or name == query.casefold()),
            int(entry.get("isBest", False)),
            float(entry.get("matchQuality") or 0),
        )

    chosen = max(candidates, key=score)
    return stop_id(chosen), stop_name(chosen) or query


def parse_time(value):
    """Handle ISO strings and legacy EFA dateTime objects."""
    if not value:
        return None
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.replace(tzinfo=TIMEZONE) if dt.tzinfo is None else dt.astimezone(TIMEZONE)
        except ValueError:
            return None
    if isinstance(value, dict):
        date_part = value.get("date", value)
        time_part = value.get("time", value)
        if isinstance(date_part, str) and isinstance(time_part, str):
            return parse_time(date_part + "T" + time_part)
        if isinstance(date_part, dict) and isinstance(time_part, dict):
            try:
                return datetime(
                    int(date_part["year"]), int(date_part["month"]), int(date_part["day"]),
                    int(time_part["hour"]), int(time_part["minute"]),
                    int(time_part.get("second", 0)), tzinfo=TIMEZONE,
                )
            except (KeyError, ValueError, TypeError):
                pass
    return None


def normalize_departure(item):
    line_info = item.get("servingLine") or {}
    if not isinstance(line_info, dict):
        return None
    line = value_text(line_info.get("number") or line_info.get("name") or item.get("line"))
    direction = value_text(line_info.get("direction") or item.get("direction"))
    mot = line_info.get("motType", line_info.get("mot", item.get("mot")))

    estimated = parse_time(item.get("departureTimeEstimated") or item.get("realDateTime") or item.get("rtDateTime"))
    planned = parse_time(item.get("departureTimePlanned") or item.get("dateTime"))
    when = estimated or planned
    if not when:
        return None
    return {
        "line": line or "?",
        "product": value_text(line_info.get("trainType") or line_info.get("symbol")),
        "cancelled": bool({"CANCELLED", "CANCELED"}.intersection(
            str(item.get("realtimeTripStatus", "")).upper().split("|"))),
        "direction": direction or "?",
        "mot": str(mot) if mot is not None else "",
        "when": when,
        "realtime": estimated is not None,
        "platform": value_text(item.get("platform")),
        "delay_min": round((estimated - planned).total_seconds() / 60) if estimated and planned else None,
    }


def get_departures(base, sid, limit, debug=False):
    data = get_json(base, "XML_DM_REQUEST", {
        "outputFormat": "JSON",
        "language": "de",
        "mode": "direct",
        "useProxFootSearch": "0",
        "type_dm": "any",
        "name_dm": sid,
        "limit": str(limit),
        "useRealtime": "1",
    }, debug)
    if not isinstance(data, dict) or "departureList" not in data:
        raise RuntimeError("EFA response has no departure list")
    raw = as_list(data.get("departureList"))
    if debug and raw:
        print("First departure fields:", list(raw[0]), file=sys.stderr)
    return [d for item in raw if isinstance(item, dict) if (d := normalize_departure(item)) is not None]

