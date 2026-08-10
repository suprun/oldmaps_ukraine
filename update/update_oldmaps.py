#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
update_oldmaps.py

Unified OldMaps pipeline script:
1. Extracts location pages from oldmaps.com.ua.
2. Extracts Leaflet tile layer definitions and metadata.
3. Scans tile availability (HTTP probes) to find layer bounds.
4. Generates spatial footprints/polygons (EPSG:3857).
5. Stores metadata, pages, layers, and spatial tile footprints into a single GeoPackage file (data/oldmaps.gpkg).
6. Supports incremental update (skipping existing layers), selective overwrites (--overwrite-location, --overwrite-url, --force),
   and optional export to legacy leaflet_layers.json.
"""

from __future__ import annotations

import argparse
import datetime
import html
import io
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
from osgeo import gdal, ogr, osr

# Suppress GDAL/PROJ environment mismatch warnings from PostGIS/system paths
gdal.PushErrorHandler("CPLQuietErrorHandler")
from PIL import Image

# Import existing extractors in update directory
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import extract_leaflet_layers as layer_extractor
import extract_oldmaps_locations as location_extractor
import scan_tile_bounds as tile_bounds

REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_GPKG_PATH = REPO_ROOT / "data" / "oldmaps.gpkg"
DEFAULT_JSON_PATH = REPO_ROOT / "data" / "leaflet_layers.json"
BORDERS_LAYER_NAME = "tile_footprints"


def clean_layer_name(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"\(\s*<a[^>]*>.*?</a>\s*\)", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\[\s*(?:<a[^>]*>)?\s*центр(?:\s+шару)?\s*(?:</a>)?\s*\]", "", text, flags=re.IGNORECASE)
    text = re.sub(r"(?:[-–:]\s*)?(?:<a[^>]*>)?\s*центр(?:\s+шару)?\s*(?:</a>)?", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^[\s>»•\-–]+", "", text)
    text = re.sub(r"\s{2,}", " ", text)
    text = re.sub(r"\s+[-–:]\s*$", "", text)
    return text.strip()


def init_gpkg_schema(gpkg_path: Path) -> None:
    """Initialize GeoPackage tables and spatial layers if not existing."""
    gpkg_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Initialize valid GeoPackage database container using OGR if not present
    driver = ogr.GetDriverByName("GPKG")
    if not gpkg_path.exists():
        ds = driver.CreateDataSource(str(gpkg_path))
        if ds is None:
            raise RuntimeError(f"Cannot create GeoPackage at {gpkg_path}")
        ds = None  # Flush and close dataset

    # 2. Create metadata, pages, layers attribute tables using sqlite3
    conn = sqlite3.connect(str(gpkg_path))
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT
        );
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS pages (
            page_url TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            center_lat REAL,
            center_lng REAL,
            zoom INTEGER,
            center_variable TEXT,
            layers_count INTEGER,
            order_index INTEGER
        );
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS layers (
            id TEXT PRIMARY KEY,
            page_url TEXT NOT NULL,
            name TEXT NOT NULL,
            label_html TEXT,
            tile_url TEXT NOT NULL,
            year INTEGER,
            attribution TEXT,
            custom_max_zoom INTEGER,
            max_zoom INTEGER,
            bounds_json TEXT,
            order_index INTEGER,
            overview_tile_url TEXT,
            overview_max_zoom INTEGER,
            FOREIGN KEY (page_url) REFERENCES pages(page_url) ON DELETE CASCADE
        );
    """)

    cursor.execute("PRAGMA table_info(layers);")
    layer_columns = {row[1] for row in cursor.fetchall()}
    if "overview_tile_url" not in layer_columns:
        cursor.execute("ALTER TABLE layers ADD COLUMN overview_tile_url TEXT;")
    if "overview_max_zoom" not in layer_columns:
        cursor.execute("ALTER TABLE layers ADD COLUMN overview_max_zoom INTEGER;")

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_layers_page_url ON layers(page_url);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_layers_tile_url ON layers(tile_url);")

    conn.commit()
    conn.close()

    # 3. Create spatial layer tile_footprints using OGR
    ds = driver.Open(str(gpkg_path), 1)
    if ds is None:
        raise RuntimeError(f"Cannot open GeoPackage at {gpkg_path}")

    layer = ds.GetLayerByName(BORDERS_LAYER_NAME)
    if layer is None:
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(3857)  # Web Mercator
        layer = ds.CreateLayer(BORDERS_LAYER_NAME, srs, ogr.wkbMultiPolygon)

        field_tile_url = ogr.FieldDefn("tile_url", ogr.OFTString)
        field_tile_url.SetWidth(500)
        layer.CreateField(field_tile_url)

        field_page_url = ogr.FieldDefn("page_url", ogr.OFTString)
        field_page_url.SetWidth(500)
        layer.CreateField(field_page_url)

        field_layer_name = ogr.FieldDefn("layer_name", ogr.OFTString)
        field_layer_name.SetWidth(255)
        layer.CreateField(field_layer_name)

        field_year = ogr.FieldDefn("year", ogr.OFTInteger)
        layer.CreateField(field_year)

    ds.FlushCache()
    ds = None


def load_existing_db_state(gpkg_path: Path) -> Tuple[Set[str], Set[str]]:
    """Return set of processed page_urls and tile_urls from database."""
    if not gpkg_path.exists():
        return set(), set()

    conn = sqlite3.connect(str(gpkg_path))
    cursor = conn.cursor()

    try:
        cursor.execute("SELECT page_url FROM pages;")
        existing_pages = {row[0] for row in cursor.fetchall() if row[0]}

        cursor.execute("SELECT tile_url FROM layers WHERE bounds_json IS NOT NULL AND bounds_json != '';")
        existing_tiles = {row[0] for row in cursor.fetchall() if row[0]}
    except sqlite3.OperationalError:
        existing_pages = set()
        existing_tiles = set()
    finally:
        conn.close()

    return existing_pages, existing_tiles


def calculate_adaptive_tolerance(area_sq_m: float, px_size: float = 38.2185) -> float:
    """Calculate adaptive tolerance using a uniform 0.5% factor of bounding side."""
    side_m = math.sqrt(area_sq_m)
    factor = 0.005  # Єдиний коефіцієнт 0.5% від сторони екстенту для всіх карт
    raw_tol = side_m * factor
    min_pixel_tol = px_size * 1.5
    return max(min_pixel_tol, min(350.0, raw_tol))


def fill_polygon_holes(geom: ogr.Geometry) -> ogr.Geometry | None:
    """Remove interior rings (holes) from Polygons in MultiPolygon/Polygon."""
    if geom is None or geom.IsEmpty():
        return geom

    geom_type = geom.GetGeometryType() & ~ogr.wkb25DBit

    if geom_type == ogr.wkbPolygon:
        if geom.GetGeometryCount() == 0:
            return geom
        ext_ring = geom.GetGeometryRef(0)
        new_poly = ogr.Geometry(ogr.wkbPolygon)
        new_poly.AddGeometry(ext_ring.Clone())
        return new_poly
    elif geom_type in (ogr.wkbMultiPolygon, ogr.wkbGeometryCollection):
        new_multi = ogr.Geometry(ogr.wkbMultiPolygon)
        for i in range(geom.GetGeometryCount()):
            sub_poly = geom.GetGeometryRef(i)
            filled_sub = fill_polygon_holes(sub_poly)
            if filled_sub and not filled_sub.IsEmpty():
                if filled_sub.GetGeometryType() & ~ogr.wkb25DBit == ogr.wkbPolygon:
                    new_multi.AddGeometry(filled_sub)
                else:
                    for j in range(filled_sub.GetGeometryCount()):
                        new_multi.AddGeometry(filled_sub.GetGeometryRef(j))
        return new_multi.UnionCascaded()
    return geom


def tile_to_mercator_bbox(zoom: int, x: int, y: int) -> tuple[float, float, float, float]:
    """Convert tile XYZ at zoom Z into EPSG:3857 (xmin, ymin, xmax, ymax)."""
    n = 1 << zoom
    unit = (20037508.342789244 * 2.0) / n
    half_world = 20037508.342789244

    xmin = x * unit - half_world
    xmax = (x + 1) * unit - half_world
    ymax = half_world - y * unit
    ymin = half_world - (y + 1) * unit
    return xmin, ymin, xmax, ymax


def bbox_to_polygon(xmin: float, ymin: float, xmax: float, ymax: float) -> ogr.Geometry:
    """Create OGR Polygon geometry from BBOX coordinates."""
    ring = ogr.Geometry(ogr.wkbLinearRing)
    ring.AddPoint(xmin, ymin)
    ring.AddPoint(xmax, ymin)
    ring.AddPoint(xmax, ymax)
    ring.AddPoint(xmin, ymax)
    ring.AddPoint(xmin, ymin)

    poly = ogr.Geometry(ogr.wkbPolygon)
    poly.AddGeometry(ring)
    return poly


def fetch_single_tile(url: str, headers: dict[str, str], retries: int = 3) -> np.ndarray | None:
    """Fetch single tile with retry logic and return alpha mask array."""
    import time
    for attempt in range(retries):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                data = resp.read()
                img = Image.open(io.BytesIO(data)).convert("RGBA")
                if img.size != (256, 256):
                    img = img.resize((256, 256))
                alpha = np.array(img.getchannel("A"))
                return np.where(alpha > 0, 255, 0).astype(np.uint8)
        except Exception:
            if attempt < retries - 1:
                time.sleep(0.3)
    return None


def fetch_tile_alpha_mask(tile_url_pattern: str, zoom: int, tr: dict[str, int]) -> ogr.Geometry | None:
    """
    Download tile PNGs in tile_range (parallel with retries), extract Alpha channel (alpha > 0),
    run gdal.Polygonize, and fill internal holes to generate clean exterior contour.
    """
    x_min, x_max = int(tr["x_min"]), int(tr["x_max"])
    y_min, y_max = int(tr["y_min"]), int(tr["y_max"])

    cols = (x_max - x_min + 1)
    rows = (y_max - y_min + 1)
    tile_px = 256

    full_width = cols * tile_px
    full_height = rows * tile_px

    # Downsample if stitched canvas exceeds 4096px to support huge maps without memory limits
    max_dim = 4096
    scale = max(1, math.ceil(max(full_width, full_height) / max_dim))

    alpha_grid = np.zeros((full_height, full_width), dtype=np.uint8)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) OldMapsPipeline/1.0"}

    tile_tasks = []
    for cy, y in enumerate(range(y_min, y_max + 1)):
        for cx, x in enumerate(range(x_min, x_max + 1)):
            url = tile_url_pattern.format(z=zoom, x=x, y=y)
            tile_tasks.append((cx, cy, url))

    downloaded_tiles = 0
    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = {
            executor.submit(fetch_single_tile, url, headers): (cx, cy)
            for cx, cy, url in tile_tasks
        }
        for future, (cx, cy) in futures.items():
            mask = future.result()
            if mask is not None:
                alpha_grid[cy * tile_px : (cy + 1) * tile_px, cx * tile_px : (cx + 1) * tile_px] = mask
                downloaded_tiles += 1

    if downloaded_tiles == 0 or np.count_nonzero(alpha_grid) == 0:
        return None, 38.2185

    if scale > 1:
        alpha_grid = alpha_grid[::scale, ::scale]

    grid_h, grid_w = alpha_grid.shape

    # Calculate Mercator extent for stitched raster
    xmin_total, _, _, ymax_total = tile_to_mercator_bbox(zoom, x_min, y_min)
    _, ymin_total, xmax_total, _ = tile_to_mercator_bbox(zoom, x_max, y_max)

    px_size_x = (xmax_total - xmin_total) / grid_w
    px_size_y = (ymin_total - ymax_total) / grid_h

    mem_driver = gdal.GetDriverByName("MEM")
    mem_ds = mem_driver.Create("", grid_w, grid_h, 1, gdal.GDT_Byte)
    mem_ds.SetGeoTransform([xmin_total, px_size_x, 0.0, ymax_total, 0.0, px_size_y])

    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    mem_ds.SetProjection(srs.ExportToWkt())

    band = mem_ds.GetRasterBand(1)
    band.WriteArray(alpha_grid)

    vec_driver = ogr.GetDriverByName("MEM")
    vec_ds = vec_driver.CreateDataSource("mem_vec")
    vec_layer = vec_ds.CreateLayer("mask", srs, ogr.wkbPolygon)

    fdefn = ogr.FieldDefn("val", ogr.OFTInteger)
    vec_layer.CreateField(fdefn)

    gdal.Polygonize(band, band, vec_layer, 0, [], callback=None)

    coll = ogr.Geometry(ogr.wkbMultiPolygon)
    for feat in vec_layer:
        if feat.GetField("val") > 0:
            coll.AddGeometry(feat.GetGeometryRef().Clone())

    if coll.IsEmpty():
        return None, 38.2185

    union_poly = coll.UnionCascaded()
    return fill_polygon_holes(union_poly), px_size_x


def bbox_to_ogr_geometry(bounds_dict: dict[str, Any], tile_url: str | None = None) -> ogr.Geometry | None:
    """Convert bounds dict to simplified OGR MultiPolygon geometry using true Alpha mask or Grid Union fallback."""
    if not isinstance(bounds_dict, dict):
        return None

    # 1. Try real Alpha channel contouring if tile_url and tile_range are present
    if tile_url and "tile_range" in bounds_dict and "zoom" in bounds_dict:
        try:
            zoom = int(bounds_dict["zoom"])
            tr = bounds_dict["tile_range"]
            res = fetch_tile_alpha_mask(tile_url, zoom, tr)
            if res is not None:
                alpha_geom, px_size = res if isinstance(res, tuple) else (res, 38.2185)
                if alpha_geom and not alpha_geom.IsEmpty():
                    area_m2 = alpha_geom.GetArea()
                    tol = calculate_adaptive_tolerance(area_m2, px_size=px_size)

                    # Morphological closing (Buffer out then Buffer in) rounds sharp 90-degree pixel staircases
                    buffer_dist = max(px_size * 1.5, math.sqrt(area_m2) * 0.008)
                    buffered = alpha_geom.Buffer(buffer_dist).Buffer(-buffer_dist)
                    target_geom = buffered if (buffered and not buffered.IsEmpty()) else alpha_geom

                    simp_geom = target_geom.Simplify(tol)
                    if simp_geom and not simp_geom.IsEmpty():
                        if simp_geom.GetGeometryType() == ogr.wkbPolygon:
                            multi = ogr.Geometry(ogr.wkbMultiPolygon)
                            multi.AddGeometry(simp_geom)
                            return multi
                        return simp_geom
        except Exception as exc:
            print(f"Warning: Alpha contouring failed for {tile_url}: {exc}", file=sys.stderr)

    # 2. Try building tile grid union + adaptive Simplify if tile_range is present
    if "tile_range" in bounds_dict and "zoom" in bounds_dict:
        try:
            zoom = int(bounds_dict["zoom"])
            tr = bounds_dict["tile_range"]
            x_min, x_max = int(tr["x_min"]), int(tr["x_max"])
            y_min, y_max = int(tr["y_min"]), int(tr["y_max"])

            coll = ogr.Geometry(ogr.wkbMultiPolygon)
            for x in range(x_min, x_max + 1):
                for y in range(y_min, y_max + 1):
                    xmin, ymin, xmax, ymax = tile_to_mercator_bbox(zoom, x, y)
                    poly = bbox_to_polygon(xmin, ymin, xmax, ymax)
                    coll.AddGeometry(poly)

            raw_union = coll.UnionCascaded()
            filled_union = fill_polygon_holes(raw_union) or raw_union

            if filled_union and not filled_union.IsEmpty():
                area_m2 = filled_union.GetArea()
                tol = calculate_adaptive_tolerance(area_m2)
                simp_geom = filled_union.Simplify(tol)
                if simp_geom and not simp_geom.IsEmpty():
                    if simp_geom.GetGeometryType() == ogr.wkbPolygon:
                        multi = ogr.Geometry(ogr.wkbMultiPolygon)
                        multi.AddGeometry(simp_geom)
                        return multi
                    return simp_geom
        except (KeyError, TypeError, ValueError):
            pass

    # Fallback BBOX Polygon
    try:
        xmin = float(bounds_dict["xmin"])
        ymin = float(bounds_dict["ymin"])
        xmax = float(bounds_dict["xmax"])
        ymax = float(bounds_dict["ymax"])
    except (KeyError, TypeError, ValueError):
        return None

    poly = bbox_to_polygon(xmin, ymin, xmax, ymax)
    multipoly = ogr.Geometry(ogr.wkbMultiPolygon)
    multipoly.AddGeometry(poly)
    return multipoly


def parse_year_int(value: Any) -> int | None:
    """Safely convert year value to integer or None."""
    if value is None:
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def save_layer_footprint(
    ds: ogr.DataSource,
    tile_url: str,
    page_url: str,
    layer_name: str,
    year: Any,
    geom: ogr.Geometry,
) -> None:
    """Save or update spatial footprint in tile_footprints layer."""
    layer = ds.GetLayerByName(BORDERS_LAYER_NAME)
    if layer is None:
        return

    # Delete existing feature for tile_url if present
    escaped_url = tile_url.replace("'", "''")
    layer.SetAttributeFilter(f"tile_url = '{escaped_url}'")
    for feat in layer:
        layer.DeleteFeature(feat.GetFID())
    layer.SetAttributeFilter(None)

    feature = ogr.Feature(layer.GetLayerDefn())
    feature.SetField("tile_url", tile_url)
    feature.SetField("page_url", page_url)
    feature.SetField("layer_name", layer_name)
    year_int = parse_year_int(year)
    if year_int is not None:
        feature.SetField("year", year_int)
    feature.SetGeometry(geom)
    layer.CreateFeature(feature)


def write_gpkg_data(
    gpkg_path: Path,
    page_groups: list[dict[str, Any]],
    file_version: str,
) -> None:
    """Write extracted pages, layers, and tile_footprints into GeoPackage database."""
    init_gpkg_schema(gpkg_path)

    # 1. Update SQLite tables (metadata, pages, layers)
    conn = sqlite3.connect(str(gpkg_path))
    cursor = conn.cursor()

    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    date_str = datetime.date.today().isoformat()

    cursor.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES ('file_version', ?);", (file_version,))
    cursor.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES ('version_date', ?);", (date_str,))
    cursor.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES ('version_sequence', '0');")
    cursor.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES ('updated_at', ?);", (now_utc,))

    total_layers_count = 0
    footprints_to_write: list[Tuple[str, str, str, int | None, dict[str, Any]]] = []

    for page_idx, page in enumerate(page_groups):
        page_url = page.get("page_url", "")
        page_name = page.get("name", "")
        map_view = page.get("map_view") or {}
        center = map_view.get("center") or {}
        center_lat = center.get("lat")
        center_lng = center.get("lng")
        zoom = map_view.get("zoom")
        center_var = map_view.get("center_variable")
        layers = page.get("layers", [])

        cursor.execute("""
            INSERT OR REPLACE INTO pages
            (page_url, name, center_lat, center_lng, zoom, center_variable, layers_count, order_index)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?);
        """, (page_url, page_name, center_lat, center_lng, zoom, center_var, len(layers), page_idx))

        for layer_idx, layer in enumerate(layers):
            tile_url = layer.get("tile_url", "")
            if not tile_url:
                continue

            total_layers_count += 1
            layer_id = f"{page_url}#{tile_url}"
            raw_layer_name = layer.get("name", "")
            raw_label_html = layer.get("label_html", raw_layer_name)

            layer_name = clean_layer_name(raw_layer_name)
            label_html = clean_layer_name(raw_label_html)
            year = layer.get("year")
            attribution = layer.get("attribution", "")
            custom_max_zoom = layer.get("custom_max_zoom")
            max_zoom = layer.get("max_zoom")
            bounds = layer.get("bounds")
            bounds_json = json.dumps(bounds, ensure_ascii=False) if bounds else None
            overview_tile_url = layer.get("overview_tile_url")
            overview_max_zoom = layer.get("overview_max_zoom")
            if isinstance(bounds, dict):
                overview_tile_url = overview_tile_url or bounds.get("overview_tile_url")
                if overview_max_zoom is None:
                    overview_max_zoom = bounds.get("overview_max_zoom")

            cursor.execute("""
                INSERT OR REPLACE INTO layers
                (id, page_url, name, label_html, tile_url, year, attribution, custom_max_zoom, max_zoom, bounds_json, order_index, overview_tile_url, overview_max_zoom)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (layer_id, page_url, layer_name, label_html, tile_url, year, attribution, custom_max_zoom, max_zoom, bounds_json, layer_idx, overview_tile_url, overview_max_zoom))

            if bounds and isinstance(bounds, dict):
                footprints_to_write.append((tile_url, page_url, layer_name, year, bounds))

    cursor.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES ('total_pages', ?);", (str(len(page_groups)),))
    cursor.execute("INSERT OR REPLACE INTO metadata (key, value) VALUES ('total_layers', ?);", (str(total_layers_count),))

    conn.commit()
    conn.close()

    # 2. Update OGR spatial footprints after SQLite connection is closed
    if footprints_to_write:
        driver = ogr.GetDriverByName("GPKG")
        ds = driver.Open(str(gpkg_path), 1)
        if ds is not None:
            for tile_url, page_url, layer_name, year, bounds in footprints_to_write:
                geom = bbox_to_ogr_geometry(bounds, tile_url=tile_url)
                if geom is not None:
                    save_layer_footprint(ds, tile_url, page_url, layer_name, year, geom)
            ds = None


def export_to_json(gpkg_path: Path, json_path: Path) -> None:
    """Export GeoPackage database back to legacy leaflet_layers.json format."""
    if not gpkg_path.exists():
        return

    conn = sqlite3.connect(str(gpkg_path))
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT key, value FROM metadata;")
    metadata_rows = cursor.fetchall()
    metadata = {row["key"]: row["value"] for row in metadata_rows}

    file_version = metadata.get("file_version", datetime.date.today().strftime("%Y%m%d0"))
    version_date = metadata.get("version_date", datetime.date.today().isoformat())
    try:
        version_seq = int(metadata.get("version_sequence", "0"))
    except ValueError:
        version_seq = 0

    cursor.execute("SELECT * FROM pages ORDER BY order_index ASC;")
    pages_rows = cursor.fetchall()

    pages_output = []
    for page_row in pages_rows:
        page_url = page_row["page_url"]
        page_dict: dict[str, Any] = {
            "name": page_row["name"],
            "page_url": page_url,
        }

        if page_row["center_lat"] is not None and page_row["center_lng"] is not None:
            map_view: dict[str, Any] = {
                "center": {
                    "lat": page_row["center_lat"],
                    "lng": page_row["center_lng"],
                }
            }
            if page_row["zoom"] is not None:
                map_view["zoom"] = page_row["zoom"]
            if page_row["center_variable"]:
                map_view["center_variable"] = page_row["center_variable"]
            page_dict["map_view"] = map_view

        cursor.execute("SELECT * FROM layers WHERE page_url = ? ORDER BY order_index ASC;", (page_url,))
        layers_rows = cursor.fetchall()
        page_dict["layers_count"] = len(layers_rows)

        layers_output = []
        for l_row in layers_rows:
            l_dict: dict[str, Any] = {
                "name": l_row["name"],
                "label_html": l_row["label_html"] or l_row["name"],
                "tile_url": l_row["tile_url"],
            }
            if l_row["year"] is not None:
                l_dict["year"] = l_row["year"]
            if l_row["attribution"]:
                l_dict["attribution"] = l_row["attribution"]
            if l_row["custom_max_zoom"] is not None:
                l_dict["custom_max_zoom"] = l_row["custom_max_zoom"]
            if l_row["max_zoom"] is not None:
                l_dict["max_zoom"] = l_row["max_zoom"]
            if l_row["bounds_json"]:
                try:
                    l_dict["bounds"] = json.loads(l_row["bounds_json"])
                except Exception:
                    pass
            row_keys = l_row.keys()
            overview_tile_url = (
                l_row["overview_tile_url"] if "overview_tile_url" in row_keys else None
            )
            overview_max_zoom = (
                l_row["overview_max_zoom"] if "overview_max_zoom" in row_keys else None
            )
            if overview_tile_url or overview_max_zoom is not None:
                bounds = l_dict.setdefault("bounds", {})
                if overview_tile_url:
                    bounds["overview_tile_url"] = overview_tile_url
                if overview_max_zoom is not None:
                    bounds["overview_max_zoom"] = overview_max_zoom
            layers_output.append(l_dict)

        page_dict["layers"] = layers_output
        pages_output.append(page_dict)

    conn.close()

    json_data = {
        "metadata": {
            "file_version": file_version,
            "version_date": version_date,
            "version_sequence": version_seq,
        },
        "pages": pages_output,
    }

    json_path.parent.mkdir(parents=True, exist_ok=True)
    with json_path.open("w", encoding="utf-8") as h:
        json.dump(json_data, h, ensure_ascii=False, indent=2)
        h.write("\n")


def load_from_json_file(json_path: Path) -> Tuple[list[dict[str, Any]], str]:
    """Load page groups and version from legacy leaflet_layers.json."""
    with json_path.open("r", encoding="utf-8-sig") as h:
        data = json.load(h)

    metadata = data.get("metadata") or {}
    file_version = metadata.get("file_version") or datetime.date.today().strftime("%Y%m%d0")
    pages = data.get("pages") or []
    return pages, file_version


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpkg-path", type=Path, default=DEFAULT_GPKG_PATH, help="Path to output GeoPackage database.")
    parser.add_argument("--from-json", type=Path, help="Seed/import data directly from existing leaflet_layers.json file.")
    parser.add_argument("--json-export-path", type=Path, default=DEFAULT_JSON_PATH, help="Path to export legacy JSON.")
    parser.add_argument("--export-json", action="store_true", help="Export to legacy leaflet_layers.json after GeoPackage build.")
    parser.add_argument("--force", action="store_true", help="Force full rescan and rewrite of all pages/layers.")
    parser.add_argument("--overwrite-location", action="append", default=[], help="Force rewrite of specific location page name or URL.")
    parser.add_argument("--overwrite-url", action="append", default=[], help="Force rescan of specific layer tile_url.")
    parser.add_argument("--limit-pages", type=int, help="Process only the first N pages.")
    parser.add_argument("--skip-locations", action="store_true", help="Skip fetching page list from website.")
    parser.add_argument("--skip-bounds", action="store_true", help="Skip tile bounds HTTP scanning.")
    parser.add_argument("--skip-overview", action="store_true", help="Skip generating server overview tiles for oversized maps.")
    parser.add_argument(
        "--scan-zoom",
        type=int,
        help="Backward-compatible single zoom override for HTTP tile scanning.",
    )
    parser.add_argument(
        "--scan-zooms",
        default="13,14",
        help="Comma-separated zoom levels for HTTP tile scanning.",
    )
    parser.add_argument(
        "--seed-radius",
        type=int,
        default=tile_bounds.DEFAULT_SEED_RADIUS,
        help="Tile radius for finding the first existing tile.",
    )
    parser.add_argument("--workers", type=int, default=16, help="Concurrent workers for tile scanning.")
    parser.add_argument("--timeout", type=float, default=8.0, help="HTTP timeout per probe.")
    parser.add_argument(
        "--max-requests",
        type=int,
        default=tile_bounds.DEFAULT_MAX_REQUESTS,
        help="Max HTTP requests per tile URL.",
    )
    parser.add_argument("--request-delay", type=float, default=0.0, help="Delay between HTTP probes in seconds.")
    parser.add_argument("--progress-interval", type=float, default=5.0, help="Progress report interval in seconds.")
    return parser


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    args = build_parser().parse_args()
    if args.scan_zoom is not None:
        args.scan_zooms = [args.scan_zoom]
    else:
        args.scan_zooms = tile_bounds.parse_scan_zooms(args.scan_zooms)
    gpkg_path: Path = args.gpkg_path

    print(f"=== OldMaps Unified Data Updater ===", file=sys.stderr)
    print(f"Target GeoPackage: {gpkg_path}", file=sys.stderr)

    file_version = datetime.date.today().strftime("%Y%m%d0")
    page_groups: list[dict[str, Any]] = []

    if args.from_json and args.from_json.exists():
        print(f"Importing dataset from JSON: {args.from_json}...", file=sys.stderr)
        page_groups, file_version = load_from_json_file(args.from_json)
        print(f"Loaded {len(page_groups)} page groups from JSON.", file=sys.stderr)
    else:
        # 1. Fetch locations
        pages: list[dict[str, str]]
        if args.skip_locations and gpkg_path.exists():
            conn = sqlite3.connect(str(gpkg_path))
            cursor = conn.cursor()
            cursor.execute("SELECT name, page_url FROM pages ORDER BY order_index ASC;")
            pages = [{"name": r[0], "url": r[1]} for r in cursor.fetchall()]
            conn.close()
            print(f"Loaded {len(pages)} existing location pages from GeoPackage.", file=sys.stderr)
        else:
            print("Extracting location pages from oldmaps.com.ua...", file=sys.stderr)
            pages = location_extractor.extract_locations(location_extractor.SOURCE_URL)
            print(f"Extracted {len(pages)} location pages.", file=sys.stderr)

        if args.limit_pages is not None:
            pages = pages[: args.limit_pages]
            print(f"Limited to first {len(pages)} pages.", file=sys.stderr)

        existing_pages, existing_tiles = load_existing_db_state(gpkg_path)

        # 2. Extract Leaflet layers for each page
        for page in pages:
            p_name = page["name"]
            p_url = page["url"]

            try:
                p_data = layer_extractor.read_url_or_file(p_url)
                scripts = layer_extractor.extract_script_blocks(p_data[1], p_data[0], True)
                map_view = process_map_view(p_url, scripts)
                extracted_layers = process_layers(p_url, scripts)

                grouped_layers = [
                    {k: v for k, v in l.items() if k != "page_url"}
                    for l in extracted_layers
                ]
                page_group: dict[str, Any] = {
                    "name": p_name,
                    "page_url": p_url,
                    "layers_count": len(grouped_layers),
                    "layers": grouped_layers,
                }
                if map_view:
                    page_group["map_view"] = map_view

                page_groups.append(page_group)
            except Exception as exc:
                print(f"Warning: Failed to extract layers for {p_url}: {exc}", file=sys.stderr)

    # 3. Scan tile bounds
    if not args.skip_bounds:
        print("Scanning tile bounds...", file=sys.stderr)
        existing_pages, existing_tiles = load_existing_db_state(gpkg_path)
        groups = tile_bounds.collect_groups(page_groups, overwrite=args.force)

        # Filter out already scanned tile_urls if not force or targeted for overwrite
        if not args.force:
            overwrite_locations_set = set(args.overwrite_location)
            overwrite_urls_set = set(args.overwrite_url)
            filtered_groups = []
            for g in groups:
                t_url = g.tile_url
                if t_url in overwrite_urls_set:
                    filtered_groups.append(g)
                elif any(ref.page_name in overwrite_locations_set for ref in g.refs):
                    filtered_groups.append(g)
                elif t_url not in existing_tiles:
                    filtered_groups.append(g)
            groups = filtered_groups

        print(f"Scanning tile bounds for {len(groups)} unique tile URLs...", file=sys.stderr)
        for idx, group in enumerate(groups, start=1):
            print(f" [{idx}/{len(groups)}] scanning {group.label}", file=sys.stderr)
            try:
                result = tile_bounds.scan_group_any_zoom(
                    group,
                    scan_zooms=args.scan_zooms,
                    seed_radius=args.seed_radius,
                    timeout=args.timeout,
                    workers=args.workers,
                    max_requests=args.max_requests,
                    request_delay=args.request_delay,
                    progress_interval=args.progress_interval,
                )
                if result is not None:
                    tile_bounds.apply_bounds_for_tile_url(page_groups, result)
            except Exception as exc:
                print(f" Error scanning {group.tile_url}: {exc}", file=sys.stderr)

    # 4. Write to GeoPackage
    print(f"Writing dataset (version {file_version}) to {gpkg_path}...", file=sys.stderr)
    write_gpkg_data(gpkg_path, page_groups, file_version)

    if args.export_json:
        print(f"Exporting legacy JSON to {args.json_export_path}...", file=sys.stderr)
        export_to_json(gpkg_path, args.json_export_path)

    # 5. Generate server overview tiles for oversized maps (area >= 10,000 km2)
    if not getattr(args, "skip_overview", False):
        print("Generating server overview tiles for oversized maps...", file=sys.stderr)
        try:
            import generate_server_overview_tiles as overview_gen
            import update_gpkg_overview

            update_gpkg_overview.update_gpkg(gpkg_path)

            output_dir = REPO_ROOT / "generated_server_tiles"
            conn = sqlite3.connect(str(gpkg_path))
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT id, page_url, name, tile_url, bounds_json FROM layers WHERE bounds_json IS NOT NULL;")
            rows = cursor.fetchall()
            conn.close()

            unique_layers = {}
            for r in rows:
                t_url = r["tile_url"]
                b_str = r["bounds_json"]
                if not b_str or t_url in unique_layers:
                    continue
                try:
                    b_dict = json.loads(b_str)
                except Exception:
                    continue
                a_km2 = overview_gen.calculate_map_area_km2(b_dict)
                if a_km2 >= 10000.0:
                    unique_layers[t_url] = {
                        "name": r["name"],
                        "tile_url": t_url,
                        "bounds": b_dict,
                        "area_km2": a_km2,
                    }

            target_layers = list(unique_layers.values())
            target_layers.sort(key=lambda x: x["area_km2"], reverse=True)
            print(f"Generating overview tiles for {len(target_layers)} oversized layers...", file=sys.stderr)

            for idx, l_info in enumerate(target_layers, start=1):
                overview_gen.process_map_layer(
                    l_info,
                    input_dir=None,
                    output_dir=output_dir,
                    min_zoom=8,
                    max_zoom=12,
                    max_workers=args.workers,
                )
        except Exception as exc:
            print(f"Warning: Failed to generate overview tiles: {exc}", file=sys.stderr)

    # 6. Upload overview tiles to Railway / S3 Storage if credentials exist
    railway_env = REPO_ROOT / "RAILWAY.ENV"
    supabase_env = REPO_ROOT / "SUPABASE.ENV"
    storage_env = railway_env if railway_env.exists() else (supabase_env if supabase_env.exists() else None)
    if storage_env and storage_env.exists():
        print(f"Uploading overview tiles to Railway / S3 Storage ({storage_env.name})...", file=sys.stderr)
        try:
            import upload_to_supabase
            upload_to_supabase.upload_tiles_directory(env_path=storage_env, max_workers=args.workers)
        except Exception as exc:
            print(f"Warning: Failed to upload tiles to S3 Storage: {exc}", file=sys.stderr)

    print("=== Update Completed Successfully ===", file=sys.stderr)
    return 0


def process_map_view(page_url: str, scripts: list[layer_extractor.ScriptBlock]) -> dict[str, Any] | None:
    """Helper to extract map_view from scripts or hash."""
    from process_oldmaps_layers import extract_map_view
    return extract_map_view(page_url, scripts)


def process_layers(page_url: str, scripts: list[layer_extractor.ScriptBlock]) -> list[dict[str, Any]]:
    """Helper to extract layers from scripts using extract_leaflet_layers."""
    import extract_leaflet_layers
    return extract_leaflet_layers.extract_layers_from_page(page_url)


if __name__ == "__main__":
    raise SystemExit(main())
