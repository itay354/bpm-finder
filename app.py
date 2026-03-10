from flask import Flask, render_template, request, jsonify, Response
from dotenv import load_dotenv
from concurrent.futures import ThreadPoolExecutor, as_completed
from supabase import create_client
import requests
import json
import time
import os

load_dotenv()

app = Flask(__name__)

DEEZER_API = "https://api.deezer.com"
DISCOGS_API = "https://api.discogs.com"
DISCOGS_USERNAME = os.getenv("DISCOGS_USERNAME")
DISCOGS_TOKEN = os.getenv("DISCOGS_TOKEN")
DISCOGS_HEADERS = {
    "Authorization": f"Discogs token={DISCOGS_TOKEN}",
    "User-Agent": "BPMFinder/1.0",
}

# Supabase client
supabase = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))


def load_cache():
    """Load entire cache from Supabase into a dict keyed by release_id."""
    try:
        resp = supabase.table("bpm_cache").select("release_id, tracks").execute()
        return {row["release_id"]: {"tracks": row["tracks"]} for row in resp.data}
    except Exception:
        return {}


def save_cache_entry(release_id, tracks):
    """Upsert a single release's tracks into Supabase."""
    try:
        supabase.table("bpm_cache").upsert({
            "release_id": release_id,
            "tracks": tracks,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }).execute()
    except Exception:
        pass


def discogs_get(url, params=None):
    """Make a Discogs API request with rate-limit retry."""
    for attempt in range(3):
        resp = requests.get(url, params=params, headers=DISCOGS_HEADERS, timeout=15)
        if resp.status_code != 429:
            return resp
        wait = int(resp.headers.get("Retry-After", 3))
        time.sleep(wait)
    return resp


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/search")
def search():
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"error": "No query provided"}), 400

    resp = requests.get(f"{DEEZER_API}/search", params={"q": query, "limit": 5}, timeout=10)
    data = resp.json()
    tracks = data.get("data", [])

    if not tracks:
        return jsonify({"error": "No tracks found"}), 404

    response = []
    for track in tracks:
        detail = requests.get(f"{DEEZER_API}/track/{track['id']}", timeout=10).json()
        bpm = detail.get("bpm")
        bpm = round(bpm) if bpm and bpm > 0 else None

        response.append({
            "name": track.get("title_short", track.get("title", "")),
            "artist": track.get("artist", {}).get("name", ""),
            "album": track.get("album", {}).get("title", ""),
            "image": track.get("album", {}).get("cover_medium"),
            "bpm": bpm,
        })

    return jsonify(response)


@app.route("/collection")
def collection_page():
    return render_template("collection.html")


@app.route("/api/collection/all")
def api_collection_all():
    """Fetch entire Discogs collection with cached track data."""
    cache = load_cache()
    all_items = []
    page = 1

    while True:
        resp = discogs_get(
            f"{DISCOGS_API}/users/{DISCOGS_USERNAME}/collection/folders/0/releases",
            params={"page": page, "per_page": 100, "sort": "added", "sort_order": "desc"},
        )
        data = resp.json()
        releases = data.get("releases", [])
        pagination = data.get("pagination", {})

        for r in releases:
            info = r.get("basic_information", {})
            artist = ", ".join(a["name"] for a in info.get("artists", []) if a.get("name"))
            artist = artist.replace(" (2)", "").replace(" (3)", "").replace(" (4)", "")
            formats = ", ".join(
                f.get("name", "") + (" " + "/".join(f.get("descriptions", [])) if f.get("descriptions") else "")
                for f in info.get("formats", [])
            )
            release_id = str(info.get("id", ""))
            cached = cache.get(release_id)

            item = {
                "id": release_id,
                "title": info.get("title", ""),
                "artist": artist,
                "year": info.get("year", 0),
                "thumb": info.get("cover_image") or info.get("thumb"),
                "formats": formats,
                "genres": info.get("genres", []),
                "styles": info.get("styles", []),
                "tracks": cached.get("tracks") if cached else None,
            }
            all_items.append(item)

        if page >= pagination.get("pages", 1):
            break
        page += 1

    return jsonify({"items": all_items, "total": len(all_items)})


@app.route("/api/release/<release_id>/tracks")
def api_release_tracks(release_id):
    """Fetch tracklist for a release from Discogs."""
    cache = load_cache()
    cached = cache.get(release_id)

    if cached and cached.get("tracks") is not None:
        return jsonify({"tracks": cached["tracks"]})

    resp = discogs_get(f"{DISCOGS_API}/releases/{release_id}")
    if resp.status_code == 429:
        return jsonify({"error": "Rate limited"}), 429

    data = resp.json()
    tracklist = data.get("tracklist", [])
    artist = ", ".join(a.get("name", "") for a in data.get("artists", []))
    artist = artist.replace(" (2)", "").replace(" (3)", "").replace(" (4)", "")

    tracks = []
    for t in tracklist:
        if t.get("type_") != "track":
            continue
        tracks.append({
            "position": t.get("position", ""),
            "title": t.get("title", ""),
            "duration": t.get("duration", ""),
            "artist": artist,
            "bpm": None,
        })

    save_cache_entry(release_id, tracks)

    return jsonify({"tracks": tracks})


SCRAPE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}


def lookup_bpm_deezer(artist, title):
    """Look up BPM via Deezer API."""
    try:
        query = f"{artist} {title}".strip()
        resp = requests.get(f"{DEEZER_API}/search", params={"q": query, "limit": 1}, timeout=10)
        data = resp.json()
        tracks = data.get("data", [])
        if not tracks:
            return None
        detail = requests.get(f"{DEEZER_API}/track/{tracks[0]['id']}", timeout=10).json()
        bpm = detail.get("bpm")
        return round(bpm) if bpm and bpm > 0 else None
    except Exception:
        return None


def _slugify(s):
    import re as _re
    s = s.lower().strip()
    s = _re.sub(r"[^a-z0-9\s-]", "", s)
    s = _re.sub(r"[\s]+", "-", s)
    return s


def lookup_bpm_songbpm(artist, title):
    """Look up BPM via songbpm.com (direct URL, then search fallback)."""
    import re as _re
    from bs4 import BeautifulSoup

    # Try direct URL first (most accurate)
    url = f"https://songbpm.com/{_slugify(artist)}/{_slugify(title)}"
    try:
        resp = requests.get(url, headers=SCRAPE_HEADERS, timeout=10)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for el in soup.select("p, span, div"):
                text = el.get_text(strip=True)
                if text and _re.match(r"^\d{2,3}$", text):
                    parent_text = el.parent.get_text(strip=True) if el.parent else ""
                    if "BPM" in parent_text:
                        return int(text)
    except Exception:
        pass

    # Fallback: search
    try:
        q = f"{artist} {title}".replace(" ", "+")
        resp = requests.get(f"https://songbpm.com/@search?q={q}", headers=SCRAPE_HEADERS, timeout=10)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            cards = soup.select("div.bg-card")
            for card in cards[:5]:
                text = card.get_text(" ", strip=True)
                if artist.lower() in text.lower() and title.lower() in text.lower():
                    bpm_match = _re.search(r"BPM\s+(\d+)", text)
                    if bpm_match:
                        return int(bpm_match.group(1))
    except Exception:
        pass

    return None


def lookup_bpm(artist, title):
    """Look up BPM from multiple sources: Deezer, then songbpm.com."""
    # Source 1: Deezer
    bpm = lookup_bpm_deezer(artist, title)
    if bpm:
        return bpm

    # Source 2: songbpm.com
    bpm = lookup_bpm_songbpm(artist, title)
    if bpm:
        return bpm

    return None


@app.route("/api/bpm")
def api_bpm():
    artist = request.args.get("artist", "").strip()
    title = request.args.get("title", "").strip()
    if not title:
        return jsonify({"bpm": None})
    return jsonify({"bpm": lookup_bpm(artist, title)})


@app.route("/api/bpm/batch", methods=["POST"])
def api_bpm_batch():
    """Look up BPMs for tracks, save to cache per release."""
    items = request.json or []
    cache = load_cache()
    results = []
    to_fetch = []

    for item in items:
        rid = str(item.get("release_id", ""))
        track_idx = item.get("track_idx", 0)
        cached_release = cache.get(rid, {})
        cached_tracks = cached_release.get("tracks", [])

        if track_idx < len(cached_tracks) and cached_tracks[track_idx].get("bpm") is not None:
            results.append({
                "release_id": rid,
                "track_idx": track_idx,
                "bpm": cached_tracks[track_idx]["bpm"],
            })
        else:
            to_fetch.append(item)

    def fetch_one(item):
        bpm = lookup_bpm(item.get("artist", ""), item.get("title", ""))
        return item.get("release_id"), item.get("track_idx"), bpm

    if to_fetch:
        # Group by release_id to save per-release
        updated_releases = {}
        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(fetch_one, item) for item in to_fetch]
            for future in as_completed(futures):
                rid, track_idx, bpm = future.result()
                results.append({
                    "release_id": str(rid),
                    "track_idx": track_idx,
                    "bpm": bpm,
                })
                rid_str = str(rid)
                if rid_str in cache and "tracks" in cache[rid_str]:
                    tracks = cache[rid_str]["tracks"]
                    if track_idx < len(tracks):
                        tracks[track_idx]["bpm"] = bpm
                        updated_releases[rid_str] = tracks

        for rid_str, tracks in updated_releases.items():
            save_cache_entry(rid_str, tracks)

    return jsonify(results)


@app.route("/api/fetch-all")
def api_fetch_all():
    """Stream progress of fetching all tracklists + BPMs."""
    def generate():
      try:
        cache = load_cache()

        # Get all release IDs from collection
        all_releases = []
        page = 1
        while True:
            resp = discogs_get(
                f"{DISCOGS_API}/users/{DISCOGS_USERNAME}/collection/folders/0/releases",
                params={"page": page, "per_page": 100, "sort": "added", "sort_order": "desc"},
            )
            data = resp.json()
            for r in data.get("releases", []):
                info = r.get("basic_information", {})
                rid = str(info.get("id", ""))
                artist = ", ".join(a["name"] for a in info.get("artists", []) if a.get("name"))
                artist = artist.replace(" (2)", "").replace(" (3)", "").replace(" (4)", "")
                all_releases.append({"id": rid, "artist": artist})
            if page >= data.get("pagination", {}).get("pages", 1):
                break
            page += 1

        total = len(all_releases)
        found_bpm = 0
        total_tracks = 0

        for i, release in enumerate(all_releases):
            rid = release["id"]
            artist = release["artist"]

            # Step 1: Get tracklist (from cache or Discogs)
            if rid in cache and cache[rid].get("tracks") is not None:
                tracks = cache[rid]["tracks"]
            else:
                resp = discogs_get(f"{DISCOGS_API}/releases/{rid}")
                if resp.status_code == 200:
                    rdata = resp.json()
                    tracklist = rdata.get("tracklist", [])
                    r_artist = ", ".join(a.get("name", "") for a in rdata.get("artists", []))
                    r_artist = r_artist.replace(" (2)", "").replace(" (3)", "").replace(" (4)", "")
                    tracks = []
                    for t in tracklist:
                        if t.get("type_") != "track":
                            continue
                        tracks.append({
                            "position": t.get("position", ""),
                            "title": t.get("title", ""),
                            "duration": t.get("duration", ""),
                            "artist": r_artist,
                            "bpm": None,
                        })
                else:
                    tracks = cache.get(rid, {}).get("tracks", [])

            # Step 2: Fetch BPMs for tracks that don't have them
            missing = [(idx, t) for idx, t in enumerate(tracks) if t.get("bpm") is None]

            if missing:
                def fetch_one(args):
                    idx, t = args
                    bpm = lookup_bpm(t.get("artist", artist), t["title"])
                    return idx, bpm

                with ThreadPoolExecutor(max_workers=10) as executor:
                    futures = [executor.submit(fetch_one, m) for m in missing]
                    for future in as_completed(futures):
                        idx, bpm = future.result()
                        tracks[idx]["bpm"] = bpm

            # Count stats
            for t in tracks:
                total_tracks += 1
                if t.get("bpm") is not None:
                    found_bpm += 1

            save_cache_entry(rid, tracks)

            # Send progress
            msg = {
                "release": i + 1,
                "total": total,
                "rid": rid,
                "tracks": tracks,
                "found_bpm": found_bpm,
                "total_tracks": total_tracks,
            }
            yield f"data: {json.dumps(msg)}\n\n"

        yield f"data: {json.dumps({'done': True, 'found_bpm': found_bpm, 'total_tracks': total_tracks})}\n\n"
      except Exception as e:
        yield f"data: {json.dumps({'error': str(e)})}\n\n"

    return Response(generate(), mimetype="text/event-stream")


@app.route("/add")
def add_page():
    return render_template("add.html")


@app.route("/api/discogs/search")
def api_discogs_search():
    """Search Discogs by barcode or text query."""
    barcode = request.args.get("barcode", "").strip()
    catno = request.args.get("catno", "").strip()
    query = request.args.get("q", "").strip()

    params = {"per_page": 10}
    if barcode:
        params["barcode"] = barcode
    elif catno:
        params["catno"] = catno
        params["type"] = "release"
    elif query:
        params["q"] = query
        params["type"] = "release"
    else:
        return jsonify({"error": "No search query"}), 400

    resp = discogs_get(f"{DISCOGS_API}/database/search", params=params)
    data = resp.json()
    results = []

    for r in data.get("results", []):
        results.append({
            "id": r.get("id"),
            "title": r.get("title", ""),
            "year": r.get("year"),
            "thumb": r.get("cover_image") or r.get("thumb"),
            "format": ", ".join(r.get("format", [])),
            "label": ", ".join(r.get("label", [])),
            "country": r.get("country", ""),
            "type": r.get("type", ""),
        })

    return jsonify({"results": results})


@app.route("/api/discogs/release/<release_id>")
def api_discogs_release(release_id):
    """Get full release details from Discogs."""
    resp = discogs_get(f"{DISCOGS_API}/releases/{release_id}")
    if resp.status_code != 200:
        return jsonify({"error": "Release not found"}), 404

    data = resp.json()
    artist = ", ".join(a.get("name", "") for a in data.get("artists", []))
    artist = artist.replace(" (2)", "").replace(" (3)", "").replace(" (4)", "")

    tracks = []
    for t in data.get("tracklist", []):
        if t.get("type_") != "track":
            continue
        tracks.append({
            "position": t.get("position", ""),
            "title": t.get("title", ""),
            "duration": t.get("duration", ""),
            "artist": artist,
            "bpm": None,
        })

    return jsonify({
        "id": release_id,
        "title": data.get("title", ""),
        "artist": artist,
        "year": data.get("year", 0),
        "thumb": data.get("images", [{}])[0].get("uri") if data.get("images") else data.get("thumb"),
        "formats": ", ".join(
            f.get("name", "") + (" " + "/".join(f.get("descriptions", [])) if f.get("descriptions") else "")
            for f in data.get("formats", [])
        ),
        "genres": data.get("genres", []),
        "styles": data.get("styles", []),
        "tracks": tracks,
    })


@app.route("/api/discogs/collection/add", methods=["POST"])
def api_add_to_collection():
    """Add a release to the user's Discogs collection."""
    release_id = request.json.get("release_id")
    if not release_id:
        return jsonify({"error": "No release_id"}), 400

    resp = requests.post(
        f"{DISCOGS_API}/users/{DISCOGS_USERNAME}/collection/folders/1/releases/{release_id}",
        headers=DISCOGS_HEADERS,
        timeout=15,
    )

    if resp.status_code in (200, 201):
        return jsonify({"success": True})
    else:
        return jsonify({"error": f"Discogs returned {resp.status_code}"}), resp.status_code


if __name__ == "__main__":
    app.run(debug=True, port=5050)
