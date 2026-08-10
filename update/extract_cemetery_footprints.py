#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Extract test vector footprints from OldMaps cemetery PNG overlay tiles.

The script is intentionally separate from the main parser. It is used to
validate whether hatched transparent PNG cemetery overlays can be converted
into polygon footprints that are useful in QGIS.
"""

from __future__ import annotations

import argparse
import html
import io
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np


def configure_proj_data() -> None:
    candidates = [
        Path(sys.prefix) / "Lib" / "site-packages" / "osgeo" / "data" / "proj",
        Path(sys.base_prefix) / "Lib" / "site-packages" / "osgeo" / "data" / "proj",
    ]
    for candidate in candidates:
        if (candidate / "proj.db").exists():
            os.environ["PROJ_LIB"] = str(candidate)
            os.environ["PROJ_DATA"] = str(candidate)
            return


configure_proj_data()

from osgeo import gdal, ogr, osr
from PIL import Image, ImageFilter
from shapely import wkb
from shapely.geometry import MultiPolygon, Point, Polygon
from shapely.ops import unary_union


gdal.DontUseExceptions()
ogr.DontUseExceptions()
osr.DontUseExceptions()

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_OUTPUT_PATH = REPO_ROOT / "data" / "test_cemetery_footprints.gpkg"
DEFAULT_PAGES = (
    "https://oldmaps.com.ua/dnipro",
    "https://oldmaps.com.ua/kryvbas",
)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "OldMapsCemeteryFootprintTest/1.0"
    ),
}
JS_STRING_RE = r"(['\"])((?:\\.|(?!\1).)*?)\1"
WEB_MERCATOR_HALF_WORLD = 20037508.342789244
WEB_MERCATOR_RADIUS = 6378137.0
SRS_WKT = {
    3857: (
        'PROJCS["WGS 84 / Pseudo-Mercator",'
        'GEOGCS["WGS 84",'
        'DATUM["WGS_1984",'
        'SPHEROID["WGS 84",6378137,298.257223563,'
        'AUTHORITY["EPSG","7030"]],AUTHORITY["EPSG","6326"]],'
        'PRIMEM["Greenwich",0,AUTHORITY["EPSG","8901"]],'
        'UNIT["degree",0.0174532925199433,AUTHORITY["EPSG","9122"]],'
        'AUTHORITY["EPSG","4326"]],'
        'PROJECTION["Mercator_1SP"],'
        'PARAMETER["central_meridian",0],'
        'PARAMETER["scale_factor",1],'
        'PARAMETER["false_easting",0],'
        'PARAMETER["false_northing",0],'
        'UNIT["metre",1,AUTHORITY["EPSG","9001"]],'
        'AXIS["X",EAST],AXIS["Y",NORTH],'
        'EXTENSION["PROJ4",'
        '"+proj=merc +a=6378137 +b=6378137 +lat_ts=0.0 '
        '+lon_0=0.0 +x_0=0.0 +y_0=0 +k=1.0 '
        '+units=m +nadgrids=@null +wktext +no_defs"],'
        'AUTHORITY["EPSG","3857"]]'
    ),
    4326: (
        'GEOGCS["WGS 84",'
        'DATUM["WGS_1984",'
        'SPHEROID["WGS 84",6378137,298.257223563,'
        'AUTHORITY["EPSG","7030"]],AUTHORITY["EPSG","6326"]],'
        'PRIMEM["Greenwich",0,AUTHORITY["EPSG","8901"]],'
        'UNIT["degree",0.0174532925199433,AUTHORITY["EPSG","9122"]],'
        'AXIS["Longitude",EAST],AXIS["Latitude",NORTH],'
        'AUTHORITY["EPSG","4326"]]'
    ),
}


@dataclass
class CemeteryMarker:
    page_slug: str
    page_url: str
    name: str
    popup_html: str
    color: str
    photo_url: str
    photo_caption: str
    lat: float
    lng: float


@dataclass
class CemeteryTileLayer:
    page_slug: str
    page_url: str
    tile_url: str
    attribution: str


@dataclass
class CemeteryPageData:
    page_slug: str
    page_url: str
    markers: list[CemeteryMarker]
    tile_layers: list[CemeteryTileLayer]


@dataclass
class DownloadedTile:
    layer: CemeteryTileLayer
    zoom: int
    x: int
    y: int
    url: str
    content: bytes


@dataclass
class FootprintFeature:
    page_slug: str
    page_url: str
    source_tile_url: str
    marker: CemeteryMarker | None
    marker_count: int
    geometry: Polygon | MultiPolygon
    tile_zoom: int
    tile_count: int
    area_m2: float


def read_url(url: str, timeout: float, retries: int = 3) -> str:
    last_error: Exception | None = None
    headers = dict(HEADERS)
    headers["Referer"] = "https://oldmaps.com.ua/"
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="ignore")
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(0.5 * attempt)
    raise RuntimeError(f"Cannot read {url}: {last_error}")


def js_unescape(value: str) -> str:
    if "\\" not in value:
        return value

    result: list[str] = []
    idx = 0
    while idx < len(value):
        char = value[idx]
        if char != "\\" or idx + 1 >= len(value):
            result.append(char)
            idx += 1
            continue

        idx += 1
        escaped = value[idx]
        if escaped == "n":
            result.append("\n")
        elif escaped == "r":
            result.append("\r")
        elif escaped == "t":
            result.append("\t")
        elif escaped in ("\\", "'", '"', "/"):
            result.append(escaped)
        elif escaped == "u" and idx + 4 < len(value):
            hex_value = value[idx + 1:idx + 5]
            try:
                result.append(chr(int(hex_value, 16)))
                idx += 4
            except ValueError:
                result.append("\\" + escaped)
        elif escaped == "x" and idx + 2 < len(value):
            hex_value = value[idx + 1:idx + 3]
            try:
                result.append(chr(int(hex_value, 16)))
                idx += 2
            except ValueError:
                result.append("\\" + escaped)
        else:
            result.append(escaped)
        idx += 1

    return "".join(result)


def clean_popup_name(value: str) -> str:
    value = re.sub(r"<br\s*/?>", " / ", value, flags=re.IGNORECASE)
    value = re.sub(r"<[^>]+>", "", value)
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def extract_string_property(js_object: str, property_name: str) -> str:
    pattern = re.compile(
        rf"\b{re.escape(property_name)}\s*:\s*{JS_STRING_RE}",
        flags=re.DOTALL,
    )
    match = pattern.search(js_object)
    if not match:
        return ""
    return js_unescape(match.group(2)).strip()


def extract_attribution(options: str) -> str:
    return clean_popup_name(extract_string_property(options, "attribution"))


def page_slug_from_url(page_url: str) -> str:
    parsed = urllib.parse.urlsplit(page_url)
    slug = parsed.path.strip("/").split("/")[-1]
    return slug or "root"


def absolute_url(page_url: str, value: str) -> str:
    if not value:
        return ""
    return urllib.parse.urljoin(page_url, value)


def extract_cemetery_tile_layers(
    page_url: str,
    page_slug: str,
    page_html: str,
) -> list[CemeteryTileLayer]:
    tile_layer_re = re.compile(
        r"L\.tileLayer\s*\(\s*"
        + JS_STRING_RE
        + r"\s*,\s*(\{.*?\})\s*\)",
        flags=re.DOTALL,
    )

    tile_layers: list[CemeteryTileLayer] = []
    seen_urls: set[str] = set()
    for match in tile_layer_re.finditer(page_html):
        tile_url = js_unescape(match.group(2))
        if "cemetery" not in tile_url.lower():
            continue

        tile_url = absolute_url(page_url, tile_url)
        if tile_url in seen_urls:
            continue

        seen_urls.add(tile_url)
        tile_layers.append(
            CemeteryTileLayer(
                page_slug=page_slug,
                page_url=page_url,
                tile_url=tile_url,
                attribution=extract_attribution(match.group(3)),
            )
        )

    return tile_layers


def extract_cemetery_markers(
    page_url: str,
    page_slug: str,
    page_html: str,
) -> list[CemeteryMarker]:
    array_re = re.compile(
        r"\b(?:var|let|const)\s+([A-Za-z_$][\w$]*)\s*=\s*\[(.*?)\]\s*;",
        flags=re.DOTALL,
    )
    object_re = re.compile(r"\{(.*?)\}", flags=re.DOTALL)
    coords_re = re.compile(
        r"\bcoords\s*:\s*\[\s*([+-]?\d+(?:\.\d+)?)\s*,\s*"
        r"([+-]?\d+(?:\.\d+)?)\s*\]",
        flags=re.DOTALL,
    )

    markers: list[CemeteryMarker] = []
    for array_match in array_re.finditer(page_html):
        variable_name = array_match.group(1)
        if "cemeter" not in variable_name.lower():
            continue

        for object_match in object_re.finditer(array_match.group(2)):
            js_object = object_match.group(1)
            coords_match = coords_re.search(js_object)
            if not coords_match:
                continue

            popup_html = extract_string_property(js_object, "name")
            photo_url = absolute_url(
                page_url,
                extract_string_property(js_object, "photo"),
            )
            markers.append(
                CemeteryMarker(
                    page_slug=page_slug,
                    page_url=page_url,
                    name=clean_popup_name(popup_html),
                    popup_html=popup_html,
                    color=extract_string_property(js_object, "color"),
                    photo_url=photo_url,
                    photo_caption=clean_popup_name(
                        extract_string_property(js_object, "photoCaption")
                    ),
                    lat=float(coords_match.group(1)),
                    lng=float(coords_match.group(2)),
                )
            )

    return markers


def extract_page_data(page_url: str, timeout: float) -> CemeteryPageData:
    page_html = read_url(page_url, timeout=timeout)
    page_slug = page_slug_from_url(page_url)
    return CemeteryPageData(
        page_slug=page_slug,
        page_url=page_url,
        markers=extract_cemetery_markers(page_url, page_slug, page_html),
        tile_layers=extract_cemetery_tile_layers(page_url, page_slug, page_html),
    )


def deg2num(lat_deg: float, lon_deg: float, zoom: int) -> tuple[int, int]:
    lat_rad = math.radians(lat_deg)
    n = 2**zoom
    x_tile = int((lon_deg + 180.0) / 360.0 * n)
    y_tile = int(
        (
            1.0
            - math.log(math.tan(lat_rad) + (1.0 / math.cos(lat_rad))) / math.pi
        )
        / 2.0
        * n
    )
    max_tile = n - 1
    return max(0, min(max_tile, x_tile)), max(0, min(max_tile, y_tile))


def lonlat_to_mercator(lon: float, lat: float) -> tuple[float, float]:
    lat = max(-85.05112878, min(85.05112878, lat))
    x_coord = WEB_MERCATOR_RADIUS * math.radians(lon)
    y_coord = WEB_MERCATOR_RADIUS * math.log(
        math.tan(math.pi / 4.0 + math.radians(lat) / 2.0)
    )
    return x_coord, y_coord


def tile_to_mercator_bbox(
    zoom: int,
    x_tile: int,
    y_tile: int,
) -> tuple[float, float, float, float]:
    tile_count = 1 << zoom
    tile_size = (WEB_MERCATOR_HALF_WORLD * 2.0) / tile_count
    xmin = x_tile * tile_size - WEB_MERCATOR_HALF_WORLD
    xmax = (x_tile + 1) * tile_size - WEB_MERCATOR_HALF_WORLD
    ymax = WEB_MERCATOR_HALF_WORLD - y_tile * tile_size
    ymin = WEB_MERCATOR_HALF_WORLD - (y_tile + 1) * tile_size
    return xmin, ymin, xmax, ymax


def tile_url_for_xyz(tile_url: str, zoom: int, x_tile: int, y_tile: int) -> str:
    return (
        tile_url.replace("{z}", str(zoom))
        .replace("{x}", str(x_tile))
        .replace("{y}", str(y_tile))
    )


def build_tile_queue(
    pages: list[CemeteryPageData],
    zoom: int,
    tile_radius: int,
) -> list[tuple[CemeteryTileLayer, int, int, str]]:
    queue: list[tuple[CemeteryTileLayer, int, int, str]] = []
    seen: set[tuple[str, int, int]] = set()

    for page in pages:
        if not page.tile_layers:
            continue

        for marker in page.markers:
            center_x, center_y = deg2num(marker.lat, marker.lng, zoom)
            for dx in range(-tile_radius, tile_radius + 1):
                for dy in range(-tile_radius, tile_radius + 1):
                    x_tile = center_x + dx
                    y_tile = center_y + dy
                    key = (page.tile_layers[0].tile_url, x_tile, y_tile)
                    if key in seen:
                        continue
                    seen.add(key)
                    queue.append((page.tile_layers[0], x_tile, y_tile, marker.page_url))

    return queue


def download_tile(
    layer: CemeteryTileLayer,
    zoom: int,
    x_tile: int,
    y_tile: int,
    referer: str,
    timeout: float,
) -> DownloadedTile | None:
    url = tile_url_for_xyz(layer.tile_url, zoom, x_tile, y_tile)
    headers = dict(HEADERS)
    headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
        if not data:
            return None
        return DownloadedTile(
            layer=layer,
            zoom=zoom,
            x=x_tile,
            y=y_tile,
            url=url,
            content=data,
        )
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            print(f"HTTP {exc.code}: {url}", file=sys.stderr)
    except Exception as exc:
        print(f"Cannot read tile: {url} ({exc})", file=sys.stderr)

    return None


def download_tiles(
    queue: list[tuple[CemeteryTileLayer, int, int, str]],
    zoom: int,
    timeout: float,
    workers: int,
) -> list[DownloadedTile]:
    downloaded: list[DownloadedTile] = []
    if not queue:
        return downloaded

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(download_tile, layer, zoom, x_tile, y_tile, referer, timeout)
            for layer, x_tile, y_tile, referer in queue
        ]
        for future in as_completed(futures):
            result = future.result()
            if result is not None:
                downloaded.append(result)

    return downloaded


def build_mask(
    image_data: bytes,
    alpha_threshold: int,
    close_radius: int,
    close_iterations: int,
) -> Image.Image | None:
    try:
        image = Image.open(io.BytesIO(image_data)).convert("RGBA")
    except Exception:
        return None

    alpha = image.getchannel("A")
    mask = alpha.point(lambda value: 255 if value >= alpha_threshold else 0)
    if not mask.getbbox():
        return None

    if close_radius > 0:
        filter_size = close_radius * 2 + 1
        for _ in range(max(1, close_iterations)):
            mask = mask.filter(ImageFilter.MaxFilter(filter_size))
            mask = mask.filter(ImageFilter.MinFilter(filter_size))

    return mask


def mask_to_polygons(
    mask: Image.Image,
    zoom: int,
    x_tile: int,
    y_tile: int,
    min_area_m2: float,
) -> list[Polygon]:
    array = (np.array(mask, dtype=np.uint8) > 0).astype(np.uint8)
    if not array.any():
        return []

    xmin, ymin, xmax, ymax = tile_to_mercator_bbox(zoom, x_tile, y_tile)
    pixel_width = (xmax - xmin) / array.shape[1]
    pixel_height = (ymax - ymin) / array.shape[0]

    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)

    raster_driver = gdal.GetDriverByName("MEM")
    raster = raster_driver.Create("", array.shape[1], array.shape[0], 1, gdal.GDT_Byte)
    raster.SetGeoTransform((xmin, pixel_width, 0.0, ymax, 0.0, -pixel_height))
    raster.SetProjection(srs.ExportToWkt())

    band = raster.GetRasterBand(1)
    band.WriteArray(array)

    vector_driver = ogr.GetDriverByName("MEM") or ogr.GetDriverByName("Memory")
    vector = vector_driver.CreateDataSource("")
    layer = vector.CreateLayer("mask", srs, ogr.wkbPolygon)
    layer.CreateField(ogr.FieldDefn("value", ogr.OFTInteger))

    gdal.Polygonize(band, None, layer, 0, [], callback=None)

    polygons: list[Polygon] = []
    for feature in layer:
        if feature.GetField("value") != 1:
            continue

        ogr_geometry = feature.GetGeometryRef()
        if ogr_geometry is None:
            continue

        shapely_geometry = wkb.loads(bytes(ogr_geometry.ExportToWkb()))
        if shapely_geometry.area < min_area_m2:
            continue

        if isinstance(shapely_geometry, Polygon):
            polygons.append(shapely_geometry)
        elif isinstance(shapely_geometry, MultiPolygon):
            polygons.extend(
                polygon
                for polygon in shapely_geometry.geoms
                if polygon.area >= min_area_m2
            )

    return polygons


def polygons_from_tiles(
    downloaded_tiles: list[DownloadedTile],
    alpha_threshold: int,
    close_radius: int,
    close_iterations: int,
    min_area_m2: float,
) -> dict[str, list[Polygon]]:
    grouped: dict[str, list[Polygon]] = {}

    for tile in downloaded_tiles:
        mask = build_mask(
            tile.content,
            alpha_threshold=alpha_threshold,
            close_radius=close_radius,
            close_iterations=close_iterations,
        )
        if mask is None:
            continue

        tile_polygons = mask_to_polygons(
            mask,
            zoom=tile.zoom,
            x_tile=tile.x,
            y_tile=tile.y,
            min_area_m2=min_area_m2,
        )
        if not tile_polygons:
            continue

        grouped.setdefault(tile.layer.page_slug, []).extend(tile_polygons)

    return grouped


def iter_polygon_parts(geometry: Any) -> list[Polygon]:
    if geometry.is_empty:
        return []
    if isinstance(geometry, Polygon):
        return [geometry]
    if isinstance(geometry, MultiPolygon):
        return list(geometry.geoms)
    return [
        item
        for item in getattr(geometry, "geoms", [])
        if isinstance(item, Polygon) and not item.is_empty
    ]


def merge_page_polygons(
    page_polygons: dict[str, list[Polygon]],
    min_area_m2: float,
    simplify_tolerance: float,
) -> dict[str, list[Polygon]]:
    merged: dict[str, list[Polygon]] = {}
    for page_slug, polygons in page_polygons.items():
        if not polygons:
            continue

        unioned = unary_union(polygons)
        if not unioned.is_valid:
            unioned = unioned.buffer(0)

        parts: list[Polygon] = []
        for polygon in iter_polygon_parts(unioned):
            if polygon.area < min_area_m2:
                continue

            if simplify_tolerance > 0:
                polygon = polygon.simplify(
                    simplify_tolerance,
                    preserve_topology=True,
                )
            if polygon.is_valid and polygon.area >= min_area_m2:
                parts.append(polygon)

        merged[page_slug] = parts

    return merged


def marker_points(markers: list[CemeteryMarker]) -> list[tuple[CemeteryMarker, Point]]:
    result: list[tuple[CemeteryMarker, Point]] = []
    for marker in markers:
        x_coord, y_coord = lonlat_to_mercator(marker.lng, marker.lat)
        result.append((marker, Point(x_coord, y_coord)))
    return result


def assign_marker(
    polygon: Polygon,
    markers: list[tuple[CemeteryMarker, Point]],
    max_distance_m: float,
) -> tuple[CemeteryMarker | None, int]:
    containing = [
        (marker, point)
        for marker, point in markers
        if polygon.covers(point)
    ]
    if containing:
        centroid = polygon.centroid
        containing.sort(key=lambda item: item[1].distance(centroid))
        return containing[0][0], len(containing)

    nearest_marker: CemeteryMarker | None = None
    nearest_distance: float | None = None
    for marker, point in markers:
        distance = polygon.distance(point)
        if nearest_distance is None or distance < nearest_distance:
            nearest_marker = marker
            nearest_distance = distance

    if nearest_distance is not None and nearest_distance <= max_distance_m:
        return nearest_marker, 0
    return None, 0


def build_footprint_features(
    pages: list[CemeteryPageData],
    merged_polygons: dict[str, list[Polygon]],
    zoom: int,
    tile_count_by_page: dict[str, int],
    max_marker_distance_m: float,
) -> list[FootprintFeature]:
    pages_by_slug = {page.page_slug: page for page in pages}
    features: list[FootprintFeature] = []

    for page_slug, polygons in sorted(merged_polygons.items()):
        page = pages_by_slug[page_slug]
        marker_candidates = marker_points(page.markers)
        source_tile_url = page.tile_layers[0].tile_url if page.tile_layers else ""
        for polygon in sorted(polygons, key=lambda item: item.area, reverse=True):
            marker, marker_count = assign_marker(
                polygon,
                marker_candidates,
                max_distance_m=max_marker_distance_m,
            )
            features.append(
                FootprintFeature(
                    page_slug=page_slug,
                    page_url=page.page_url,
                    source_tile_url=source_tile_url,
                    marker=marker,
                    marker_count=marker_count,
                    geometry=polygon,
                    tile_zoom=zoom,
                    tile_count=tile_count_by_page.get(page_slug, 0),
                    area_m2=polygon.area,
                )
            )

    return features


def create_srs(epsg: int) -> osr.SpatialReference:
    srs = osr.SpatialReference()
    if srs.ImportFromEPSG(epsg) != 0:
        if epsg not in SRS_WKT:
            raise ValueError(f"Unsupported EPSG:{epsg}")
        srs.ImportFromWkt(SRS_WKT[epsg])
    if hasattr(osr, "OAMS_TRADITIONAL_GIS_ORDER"):
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def add_field(layer: ogr.Layer, name: str, field_type: int, width: int = 0) -> None:
    field = ogr.FieldDefn(name, field_type)
    if width > 0:
        field.SetWidth(width)
    layer.CreateField(field)


def create_footprint_layer(dataset: ogr.DataSource) -> ogr.Layer:
    layer = dataset.CreateLayer(
        "cemetery_footprints",
        create_srs(3857),
        ogr.wkbMultiPolygon,
    )
    add_field(layer, "id", ogr.OFTString, 80)
    add_field(layer, "page_slug", ogr.OFTString, 80)
    add_field(layer, "page_url", ogr.OFTString, 255)
    add_field(layer, "source_tile_url", ogr.OFTString, 255)
    add_field(layer, "marker_name", ogr.OFTString, 255)
    add_field(layer, "popup_html", ogr.OFTString, 2048)
    add_field(layer, "color", ogr.OFTString, 32)
    add_field(layer, "photo_url", ogr.OFTString, 255)
    add_field(layer, "photo_caption", ogr.OFTString, 2048)
    add_field(layer, "marker_lat", ogr.OFTReal)
    add_field(layer, "marker_lng", ogr.OFTReal)
    add_field(layer, "tile_zoom", ogr.OFTInteger)
    add_field(layer, "tile_count", ogr.OFTInteger)
    add_field(layer, "marker_count", ogr.OFTInteger)
    add_field(layer, "area_m2", ogr.OFTReal)
    add_field(layer, "area_ha", ogr.OFTReal)
    add_field(layer, "method", ogr.OFTString, 255)
    return layer


def create_marker_layer(dataset: ogr.DataSource) -> ogr.Layer:
    layer = dataset.CreateLayer(
        "cemetery_markers",
        create_srs(4326),
        ogr.wkbPoint,
    )
    add_field(layer, "id", ogr.OFTString, 80)
    add_field(layer, "page_slug", ogr.OFTString, 80)
    add_field(layer, "page_url", ogr.OFTString, 255)
    add_field(layer, "name", ogr.OFTString, 255)
    add_field(layer, "popup_html", ogr.OFTString, 2048)
    add_field(layer, "color", ogr.OFTString, 32)
    add_field(layer, "photo_url", ogr.OFTString, 255)
    add_field(layer, "photo_caption", ogr.OFTString, 2048)
    add_field(layer, "has_footprint", ogr.OFTInteger)
    return layer


def create_metadata_layer(dataset: ogr.DataSource) -> ogr.Layer:
    layer = dataset.CreateLayer("metadata", None, ogr.wkbNone)
    add_field(layer, "key", ogr.OFTString, 80)
    add_field(layer, "value", ogr.OFTString, 2048)
    return layer


def as_multipolygon_wkb(geometry: Polygon | MultiPolygon) -> bytes:
    if isinstance(geometry, Polygon):
        geometry = MultiPolygon([geometry])
    return geometry.wkb


def write_footprints(
    layer: ogr.Layer,
    features: list[FootprintFeature],
    method: str,
) -> set[tuple[str, float, float]]:
    assigned_marker_keys: set[tuple[str, float, float]] = set()
    layer_definition = layer.GetLayerDefn()

    for index, item in enumerate(features, start=1):
        feature = ogr.Feature(layer_definition)
        feature.SetField("id", f"{item.page_slug}-cemetery-{index:03d}")
        feature.SetField("page_slug", item.page_slug)
        feature.SetField("page_url", item.page_url)
        feature.SetField("source_tile_url", item.source_tile_url)
        feature.SetField("tile_zoom", item.tile_zoom)
        feature.SetField("tile_count", item.tile_count)
        feature.SetField("marker_count", item.marker_count)
        feature.SetField("area_m2", float(item.area_m2))
        feature.SetField("area_ha", float(item.area_m2) / 10000.0)
        feature.SetField("method", method)

        if item.marker:
            feature.SetField("marker_name", item.marker.name)
            feature.SetField("popup_html", item.marker.popup_html)
            feature.SetField("color", item.marker.color)
            feature.SetField("photo_url", item.marker.photo_url)
            feature.SetField("photo_caption", item.marker.photo_caption)
            feature.SetField("marker_lat", item.marker.lat)
            feature.SetField("marker_lng", item.marker.lng)
            assigned_marker_keys.add(
                (item.marker.page_slug, item.marker.lat, item.marker.lng)
            )

        ogr_geometry = ogr.CreateGeometryFromWkb(as_multipolygon_wkb(item.geometry))
        feature.SetGeometry(ogr_geometry)
        layer.CreateFeature(feature)
        feature = None

    return assigned_marker_keys


def write_markers(
    layer: ogr.Layer,
    pages: list[CemeteryPageData],
    assigned_marker_keys: set[tuple[str, float, float]],
) -> None:
    layer_definition = layer.GetLayerDefn()
    marker_index = 1

    for page in pages:
        for marker in page.markers:
            feature = ogr.Feature(layer_definition)
            feature.SetField("id", f"{marker.page_slug}-marker-{marker_index:03d}")
            feature.SetField("page_slug", marker.page_slug)
            feature.SetField("page_url", marker.page_url)
            feature.SetField("name", marker.name)
            feature.SetField("popup_html", marker.popup_html)
            feature.SetField("color", marker.color)
            feature.SetField("photo_url", marker.photo_url)
            feature.SetField("photo_caption", marker.photo_caption)
            feature.SetField(
                "has_footprint",
                int((marker.page_slug, marker.lat, marker.lng) in assigned_marker_keys),
            )

            point = ogr.Geometry(ogr.wkbPoint)
            point.AddPoint_2D(marker.lng, marker.lat)
            feature.SetGeometry(point)
            layer.CreateFeature(feature)
            feature = None
            marker_index += 1


def write_metadata(layer: ogr.Layer, values: dict[str, Any]) -> None:
    layer_definition = layer.GetLayerDefn()
    for key, value in values.items():
        feature = ogr.Feature(layer_definition)
        feature.SetField("key", str(key))
        feature.SetField("value", str(value))
        layer.CreateFeature(feature)
        feature = None


def write_gpkg(
    output_path: Path,
    pages: list[CemeteryPageData],
    features: list[FootprintFeature],
    method: str,
    metadata: dict[str, Any],
    overwrite: bool,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        if not overwrite:
            raise FileExistsError(
                f"{output_path} already exists. Use --overwrite to replace it."
            )
        output_path.unlink()

    driver = ogr.GetDriverByName("GPKG")
    dataset = driver.CreateDataSource(str(output_path))
    if dataset is None:
        raise RuntimeError(f"Cannot create {output_path}")

    footprint_layer = create_footprint_layer(dataset)
    marker_layer = create_marker_layer(dataset)
    metadata_layer = create_metadata_layer(dataset)

    assigned_marker_keys = write_footprints(footprint_layer, features, method)
    write_markers(marker_layer, pages, assigned_marker_keys)
    write_metadata(metadata_layer, metadata)

    dataset = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Create a test GPKG with cemetery vector footprints extracted "
            "from OldMaps transparent PNG overlay tiles."
        )
    )
    parser.add_argument(
        "--page",
        action="append",
        dest="pages",
        help=(
            "OldMaps page URL. Can be used multiple times. "
            "Default: dnipro and kryvbas."
        ),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"Output GPKG path. Default: {DEFAULT_OUTPUT_PATH}",
    )
    parser.add_argument(
        "--zoom",
        type=int,
        default=16,
        help="Zoom level used for reading cemetery PNG tiles. Default: 16.",
    )
    parser.add_argument(
        "--tile-radius",
        type=int,
        default=1,
        help="Tile radius around every marker coordinate. Default: 1.",
    )
    parser.add_argument(
        "--alpha-threshold",
        type=int,
        default=8,
        help="Minimum alpha value considered as cemetery overlay. Default: 8.",
    )
    parser.add_argument(
        "--close-radius",
        type=int,
        default=6,
        help=(
            "Morphological close radius in pixels. Larger values connect "
            "transparent gaps in hatching. Default: 6."
        ),
    )
    parser.add_argument(
        "--close-iterations",
        type=int,
        default=1,
        help="Number of close passes. Default: 1.",
    )
    parser.add_argument(
        "--min-area-m2",
        type=float,
        default=150.0,
        help="Drop smaller polygon components. Default: 150.",
    )
    parser.add_argument(
        "--simplify-tolerance",
        type=float,
        default=2.0,
        help="Simplify output polygons in EPSG:3857 meters. Default: 2.",
    )
    parser.add_argument(
        "--max-marker-distance-m",
        type=float,
        default=250.0,
        help="Maximum distance for assigning a marker to a polygon. Default: 250.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="HTTP timeout in seconds. Default: 20.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="Parallel tile download workers. Default: 8.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite output GPKG if it already exists.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    page_urls = args.pages or list(DEFAULT_PAGES)

    print("Reading pages...")
    pages = [extract_page_data(page_url, timeout=args.timeout) for page_url in page_urls]
    for page in pages:
        print(
            f"  {page.page_slug}: markers={len(page.markers)} "
            f"cemetery_tile_layers={len(page.tile_layers)}"
        )

    tile_queue = build_tile_queue(
        pages,
        zoom=args.zoom,
        tile_radius=args.tile_radius,
    )
    print(f"Downloading cemetery tiles: queued={len(tile_queue)} zoom={args.zoom}")
    downloaded_tiles = download_tiles(
        tile_queue,
        zoom=args.zoom,
        timeout=args.timeout,
        workers=max(1, args.workers),
    )

    tile_count_by_page: dict[str, int] = {}
    for tile in downloaded_tiles:
        tile_count_by_page[tile.layer.page_slug] = (
            tile_count_by_page.get(tile.layer.page_slug, 0) + 1
        )
    print(
        "Downloaded tiles: "
        + ", ".join(
            f"{page_slug}={tile_count}"
            for page_slug, tile_count in sorted(tile_count_by_page.items())
        )
        if tile_count_by_page
        else "Downloaded tiles: 0"
    )

    raw_polygons = polygons_from_tiles(
        downloaded_tiles,
        alpha_threshold=args.alpha_threshold,
        close_radius=args.close_radius,
        close_iterations=args.close_iterations,
        min_area_m2=args.min_area_m2,
    )
    for page_slug, polygons in sorted(raw_polygons.items()):
        print(f"  {page_slug}: raw_polygons={len(polygons)}")

    merged_polygons = merge_page_polygons(
        raw_polygons,
        min_area_m2=args.min_area_m2,
        simplify_tolerance=args.simplify_tolerance,
    )
    for page_slug, polygons in sorted(merged_polygons.items()):
        print(f"  {page_slug}: merged_polygons={len(polygons)}")

    features = build_footprint_features(
        pages,
        merged_polygons,
        zoom=args.zoom,
        tile_count_by_page=tile_count_by_page,
        max_marker_distance_m=args.max_marker_distance_m,
    )

    method = (
        f"alpha>={args.alpha_threshold}; close_radius={args.close_radius}; "
        f"close_iterations={args.close_iterations}; zoom={args.zoom}; "
        f"tile_radius={args.tile_radius}; min_area_m2={args.min_area_m2}; "
        f"simplify_tolerance={args.simplify_tolerance}"
    )
    metadata = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "script": "update/extract_cemetery_footprints.py",
        "pages": ",".join(page_urls),
        "zoom": args.zoom,
        "tile_radius": args.tile_radius,
        "queued_tiles": len(tile_queue),
        "downloaded_tiles": len(downloaded_tiles),
        "footprints": len(features),
        "method": method,
    }

    write_gpkg(
        args.output,
        pages=pages,
        features=features,
        method=method,
        metadata=metadata,
        overwrite=args.overwrite,
    )

    print(f"Wrote {args.output}")
    print(f"Footprints: {len(features)}")
    print(f"Markers: {sum(len(page.markers) for page in pages)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
