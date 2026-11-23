import argparse
from collections import defaultdict
import json
import os
import tempfile
import time
import osmium
import requests
from dotenv import load_dotenv
from psycopg2.extras import execute_values
from sqlalchemy import create_engine

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), '..', '.env'))

GEOFABRIK_BASE = "https://download.geofabrik.de"

# Regions to ingest. bbox mirrors api/_regions.js and src/regions.js —
# keep the three in sync. The purge is scoped per-region by this bbox, so
# regions must not overlap (Tenerife/Gran Canaria share latitudes but their
# lon ranges are disjoint: -16.1 vs -15.85 leaves a 0.25° sea gap).
# Regions sharing the same Geofabrik extract (e.g. Tenerife + Gran Canaria)
# are processed together in a single PBF download and pass.
REGIONS = [
    dict(
        id="tenerife",
        lat_min=27.9, lat_max=28.6, lon_min=-16.9, lon_max=-16.1,
        pbf_url=f"{GEOFABRIK_BASE}/africa/canary-islands-latest.osm.pbf",
    ),
    dict(
        id="malaga",
        lat_min=36.55, lat_max=36.78, lon_min=-4.58, lon_max=-4.30,
        pbf_url=f"{GEOFABRIK_BASE}/europe/spain/andalucia-latest.osm.pbf",
    ),
    dict(
        id="gran-canaria",
        lat_min=27.72, lat_max=28.20, lon_min=-15.85, lon_max=-15.37,
        pbf_url=f"{GEOFABRIK_BASE}/africa/canary-islands-latest.osm.pbf",
    ),
]

# Subcategories where unnamed OSM elements are junk (e.g. leisure=
# swimming_pool matches thousands of private backyard pools — public
# pools virtually always carry a name)
NAME_REQUIRED = {"piscina"}

# Each entry: (osm_key, osm_value, category, subcategory)
OSM_SOURCES = [
    # salud
    ("amenity", "pharmacy",       "salud",      "farmacia"),
    ("amenity", "hospital",       "salud",      "hospital"),
    ("amenity", "clinic",         "salud",      "clinica"),
    ("amenity", "doctors",        "salud",      "medico"),
    # educacion
    ("amenity", "school",         "educacion",  "colegio"),
    ("amenity", "university",     "educacion",  "universidad"),
    ("amenity", "college",        "educacion",  "instituto"),
    ("amenity", "kindergarten",   "educacion",  "guarderia"),
    # ocio – naturaleza
    ("leisure", "park",           "ocio",       "parque"),
    # ocio – restauracion
    ("amenity", "restaurant",     "ocio",       "restaurante"),
    ("amenity", "cafe",           "ocio",       "cafe"),
    ("amenity", "bar",            "ocio",       "bar"),
    ("amenity", "fast_food",      "ocio",       "comida_rapida"),
    ("amenity", "ice_cream",      "comercio",   "heladeria"),
    # ocio – noche
    ("amenity", "nightclub",      "ocio",       "discoteca"),
    # ocio – deporte
    ("leisure", "sports_centre",  "ocio",       "deportes"),
    ("leisure", "swimming_pool",  "ocio",       "piscina"),
    ("leisure", "fitness_centre", "ocio",       "gimnasio"),
    # comercio — supermarkets use shop= tag in OSM
    ("shop",    "supermarket",    "comercio",   "supermercado"),
    ("shop",    "convenience",    "comercio",   "tienda"),
    ("shop",    "variety_store",  "comercio",   "tienda"),
    ("shop",    "bakery",         "comercio",   "panaderia"),
    ("shop",    "hairdresser",    "comercio",   "peluqueria"),
    ("shop",    "barber",         "comercio",   "peluqueria"),
    ("shop",    "hardware",       "comercio",   "ferreteria"),
    ("shop",    "doityourself",   "comercio",   "ferreteria"),
    ("shop",    "greengrocer",    "comercio",   "fruteria"),
    ("shop",    "butcher",        "comercio",   "carniceria"),
    ("shop",    "seafood",        "comercio",   "pescaderia"),
    ("shop",    "books",          "comercio",   "libreria"),
    ("shop",    "florist",        "comercio",   "floristeria"),
    ("amenity", "marketplace",    "comercio",   "mercado"),
    # comercio — retail con subcategoría propia
    ("shop",    "clothes",        "comercio",   "ropa"),
    ("shop",    "shoes",          "comercio",   "calzado"),
    ("shop",    "jewelry",        "comercio",   "joyeria"),
    ("shop",    "optician",       "comercio",   "optica"),
    ("shop",    "gift",           "comercio",   "regalos"),
    ("shop",    "beauty",         "comercio",   "estetica"),
    ("shop",    "perfumery",      "comercio",   "perfumeria"),
    ("shop",    "cosmetics",      "comercio",   "perfumeria"),
    ("shop",    "chemist",        "comercio",   "perfumeria"),
    ("shop",    "stationery",     "comercio",   "papeleria"),
    ("shop",    "tobacco",        "comercio",   "estanco"),
    ("shop",    "kiosk",          "comercio",   "kiosko"),
    ("shop",    "furniture",      "comercio",   "muebles"),
    ("shop",    "electronics",    "comercio",   "electronica"),
    # servicios
    ("shop",    "car_repair",     "comercio",   "taller"),
    # cultura
    ("amenity", "library",        "cultura",    "biblioteca"),
    ("tourism", "museum",         "cultura",    "museo"),
    ("amenity", "theatre",        "cultura",    "teatro"),
    ("amenity", "cinema",         "cultura",    "cine"),
    # transporte: parada_bus excluida a propósito — el sidebar no la muestra
    # y eran ~4000 filas que dominaban el tiempo de ingesta
]

EXCLUDED_EXTRA_KEYS = {
    "name", "name:es", "amenity", "leisure", "shop",
    "tourism", "highway", "addr:street", "addr:city",
}

# Checked in reverse order so that if an OSM element carries two matching
# tags (e.g. amenity=restaurant + shop=bakery), the later entry in OSM_SOURCES
# wins — identical to the previous sequential-upsert precedence.
SOURCE_PRECEDENCE = list(reversed(OSM_SOURCES))
TAG_FILTER_PAIRS = [(key, value) for key, value, _, _ in OSM_SOURCES]

_ENGINE = None


def get_engine():
    global _ENGINE
    if _ENGINE is None:
        # .strip() guards against trailing newlines pasted into the GitHub secret
        _ENGINE = create_engine(os.environ["DATABASE_URL"].strip())
    return _ENGINE


def download_pbf(url: str, dest_path: str) -> None:
    """Streams a Geofabrik .osm.pbf extract to disk with retries and size check."""
    headers = {"User-Agent": "AccesibilidadAPie/1.0 (ingesta semanal)"}
    last_err = None
    for attempt in range(3):
        try:
            t0 = time.monotonic()
            with requests.get(url, headers=headers, stream=True, timeout=(30, 120)) as r:
                r.raise_for_status()
                expected = int(r.headers.get("Content-Length") or 0)
                downloaded = 0
                with open(dest_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
            if expected and downloaded != expected:
                raise IOError(f"Incomplete download: got {downloaded} of {expected} bytes")
            mb = downloaded / (1024 * 1024)
            print(f"  Downloaded {mb:.1f} MB in {time.monotonic() - t0:.1f}s")
            return
        except Exception as e:
            last_err = e
            wait = 5 * (3 ** attempt)
            print(f"  Download error (attempt {attempt + 1}/3): {e}")
            if attempt < 2:
                time.sleep(wait)
    raise RuntimeError(f"Failed to download {url}: {last_err}")


def _way_center(way) -> tuple[float, float] | None:
    """Bounding-box midpoint of valid way nodes (matches Overpass `out center`)."""
    min_lat = min_lon = float("inf")
    max_lat = max_lon = float("-inf")
    found = False
    for n in way.nodes:
        if n.location.valid():
            lat = n.location.lat
            lon = n.location.lon
            if lat < min_lat:
                min_lat = lat
            if lat > max_lat:
                max_lat = lat
            if lon < min_lon:
                min_lon = lon
            if lon > max_lon:
                max_lon = lon
            found = True
    if not found:
        return None
    return (min_lat + max_lat) / 2.0, (min_lon + max_lon) / 2.0


def _match_source(tags: dict) -> tuple[str, str] | None:
    for key, value, category, subcategory in SOURCE_PRECEDENCE:
        if tags.get(key) == value:
            return category, subcategory
    return None


def _match_region(lat: float, lon: float, regions: list[dict]) -> dict | None:
    for region in regions:
        if (region["lat_min"] <= lat <= region["lat_max"]
                and region["lon_min"] <= lon <= region["lon_max"]):
            return region
    return None


def extract_from_pbf(pbf_path: str, regions: list[dict]) -> dict[str, list[dict]]:
    """Extracts matching POIs for all given regions in a single streaming pass."""
    rows_by_region: dict[str, list[dict]] = {r["id"]: [] for r in regions}

    # Filter nodes & ways by exact (key, value) pairs in C++ before touching
    # Python; .with_locations() still caches untagged way-vertex nodes first.
    fp = (
        osmium.FileProcessor(pbf_path, osmium.osm.NODE | osmium.osm.WAY)
        .with_locations()
        .with_filter(osmium.filter.TagFilter(*TAG_FILTER_PAIRS))
    )

    for obj in fp:
        if obj.is_node():
            if not obj.location.valid():
                continue
            lat, lon = obj.location.lat, obj.location.lon
            el_type = "node"
        elif obj.is_way():
            center = _way_center(obj)
            if center is None:
                continue
            lat, lon = center
            el_type = "way"
        else:
            continue

        region = _match_region(lat, lon, regions)
        if region is None:
            continue

        tags = {t.k: t.v for t in obj.tags}
        matched = _match_source(tags)
        if matched is None:
            continue
        category, subcategory = matched

        # Keep OSM names verbatim — .title() mangles "McDonald's" → "Mcdonald'S".
        # Only the subcategory fallback (no name in OSM) gets title-cased.
        raw_name = (tags.get("name") or tags.get("name:es") or "").strip()
        if not raw_name and subcategory in NAME_REQUIRED:
            continue
        name = raw_name if raw_name else subcategory.replace("_", " ").title()

        rows_by_region[region["id"]].append({
            "name":         name,
            "category":     category,
            "subcategory":  subcategory,
            "lat":          lat,
            "lon":          lon,
            "address":      tags.get("addr:street", ""),
            "municipality": tags.get("addr:city", "").upper(),
            "source":       "osm",
            "source_id":    f"{el_type}_{obj.id}",
            "extra":        {k: v for k, v in tags.items()
                             if k not in EXCLUDED_EXTRA_KEYS},
        })

    return rows_by_region


UPSERT_SQL = """
    INSERT INTO resource
        (name, category, subcategory, location, address,
         municipality, source, source_id, extra)
    VALUES %s
    ON CONFLICT (source, source_id) DO UPDATE SET
        name         = EXCLUDED.name,
        category     = EXCLUDED.category,
        subcategory  = EXCLUDED.subcategory,
        location     = EXCLUDED.location,
        address      = EXCLUDED.address,
        municipality = EXCLUDED.municipality,
        extra        = EXCLUDED.extra,
        updated_at   = now()
"""

UPSERT_TEMPLATE = (
    "(%(name)s, %(category)s, %(subcategory)s, "
    "ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326), "
    "%(address)s, %(municipality)s, %(source)s, %(source_id)s, %(extra)s::jsonb)"
)


def upsert(rows: list[dict]):
    if not rows:
        return
    payload = [{**row, "extra": json.dumps(row["extra"])} for row in rows]
    # Batched multi-VALUES insert: one round trip per 500 rows instead of
    # one per row — the remote pooler latency dominated ingestion time
    with get_engine().begin() as conn:
        with conn.connection.cursor() as cur:
            execute_values(cur, UPSERT_SQL, payload,
                           template=UPSERT_TEMPLATE, page_size=500)


# Ghost purge: every upserted row refreshes updated_at, so rows OSM no
# longer returns go stale. 21 days = 3 missed weekly runs of tolerance.
PURGE_THRESHOLD = "21 days"
# If the purge would delete more than this fraction of the table, assume
# something went wrong upstream (partial data, broken runs) and abort
# instead of mass-deleting.
PURGE_MAX_FRACTION = 0.20


def purge_stale(region: dict):
    # Scope the purge to this region's bbox so ingesting one region never
    # touches another's rows. `&&` on a point uses the GIST index and is
    # true iff the point falls inside the envelope.
    rid = region["id"]
    in_bbox = ("location && ST_MakeEnvelope("
               "%(lon_min)s, %(lat_min)s, %(lon_max)s, %(lat_max)s, 4326)")
    p = {k: region[k] for k in ("lon_min", "lat_min", "lon_max", "lat_max")}
    with get_engine().begin() as conn:
        with conn.connection.cursor() as cur:
            cur.execute(
                f"SELECT count(*) FROM resource WHERE source = 'osm' AND {in_bbox}", p)
            total = cur.fetchone()[0]
            cur.execute(
                f"SELECT count(*) FROM resource WHERE source = 'osm' AND {in_bbox} "
                "AND updated_at < now() - interval %(thr)s", {**p, "thr": PURGE_THRESHOLD})
            stale = cur.fetchone()[0]
            if stale == 0:
                print(f"Purge [{rid}]: nothing stale")
                return
            if total and stale / total > PURGE_MAX_FRACTION:
                print(f"Purge [{rid}] ABORTED: {stale}/{total} rows stale "
                      f"(> {PURGE_MAX_FRACTION:.0%}) — check the ingestion")
                return
            cur.execute(
                f"DELETE FROM resource WHERE source = 'osm' AND {in_bbox} "
                "AND updated_at < now() - interval %(thr)s", {**p, "thr": PURGE_THRESHOLD})
            print(f"Purge [{rid}]: {stale} stale rows deleted (gone from OSM)")


def run(region_ids: list[str] | None = None, dry_run: bool = False):
    t_total = time.monotonic()
    if region_ids:
        known = {r["id"] for r in REGIONS}
        unknown = [rid for rid in region_ids if rid not in known]
        if unknown:
            raise SystemExit(f"Unknown region(s): {', '.join(unknown)}. "
                             f"Valid: {', '.join(sorted(known))}")
        selected = [r for r in REGIONS if r["id"] in region_ids]
    else:
        selected = list(REGIONS)

    # Group regions by PBF URL so shared extracts (e.g. Canarias) are
    # downloaded and scanned only once.
    by_pbf: dict[str, list[dict]] = defaultdict(list)
    for region in selected:
        by_pbf[region["pbf_url"]].append(region)

    with tempfile.TemporaryDirectory(prefix="apie_pbf_") as tmpdir:
        for idx, (pbf_url, group_regions) in enumerate(by_pbf.items()):
            names = ", ".join(r["id"] for r in group_regions)
            print(f"=== PBF [{names}]: {pbf_url} ===")
            pbf_path = os.path.join(tmpdir, f"extract_{idx}.osm.pbf")
            download_pbf(pbf_url, pbf_path)

            t_parse = time.monotonic()
            rows_by_region = extract_from_pbf(pbf_path, group_regions)
            print(f"  Parsed PBF in {time.monotonic() - t_parse:.1f}s")

            # Free disk space before downloading the next extract
            os.remove(pbf_path)

            for region in group_regions:
                rid = region["id"]
                rows = rows_by_region[rid]
                print(f"--- Region: {rid} ({len(rows)} records extracted) ---")
                if dry_run:
                    counts: dict[str, int] = defaultdict(int)
                    for row in rows:
                        counts[row["category"]] += 1
                    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
                    print(f"  [dry-run] {summary}")
                    continue

                if not rows:
                    print(f"  WARNING [{rid}]: 0 rows extracted — skipping upsert and purge")
                    continue

                t_db = time.monotonic()
                upsert(rows)
                print(f"  {len(rows)} records upserted in {time.monotonic() - t_db:.1f}s")
                purge_stale(region)

    print(f"=== Done in {time.monotonic() - t_total:.1f}s ===")


def main():
    parser = argparse.ArgumentParser(description="Ingest OSM POIs from Geofabrik PBF extracts.")
    parser.add_argument(
        "--region",
        action="append",
        help="Region ID to ingest (repeatable). Defaults to all regions.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Download and parse PBF extracts without writing to the database.",
    )
    args = parser.parse_args()
    run(region_ids=args.region, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
