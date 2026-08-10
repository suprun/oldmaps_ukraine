#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Incremental OldMaps catalog updater for periodic runs.

The script compares live oldmaps.com.ua locations and Leaflet layers with an
existing data/oldmaps.gpkg, upserts changed records, preserves existing bounds
and overview metadata, and can optionally generate/upload overview tiles.
"""

from __future__ import annotations

import argparse
import datetime
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import extract_leaflet_layers as layer_extractor
import extract_oldmaps_locations as location_extractor
import generate_server_overview_tiles as overview_gen
import scan_tile_bounds as tile_bounds
import update_oldmaps
import publish_gpkg_release

DEFAULT_GPKG_PATH = REPO_ROOT / "data" / "oldmaps.gpkg"
DEFAULT_BACKUP_DIR = Path("C:/tmp")
DEFAULT_OVERVIEW_OUTPUT_DIR = REPO_ROOT / "generated_server_tiles"
DEFAULT_RAILWAY_ENV = REPO_ROOT / "RAILWAY.ENV"
DEFAULT_SUPABASE_ENV = REPO_ROOT / "SUPABASE.ENV"
DEFAULT_STORAGE_ENV = (
    DEFAULT_SUPABASE_ENV if DEFAULT_SUPABASE_ENV.exists() else DEFAULT_RAILWAY_ENV
)

import upload_to_supabase

DEFAULT_OVERVIEW_URL_BASE = upload_to_supabase.get_public_url_base(
    upload_to_supabase.parse_env(DEFAULT_STORAGE_ENV)
)



def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def normalized_url(url: str) -> str:
    return str(url or "").strip().rstrip("/")


def utc_timestamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace(
        "+00:00",
        "Z",
    )


def json_or_none(value: Any) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def load_existing_state(gpkg_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(gpkg_path))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    pages = {
        normalized_url(row["page_url"]): dict(row)
        for row in cur.execute("SELECT * FROM pages")
    }
    layers = {
        row["id"]: dict(row)
        for row in cur.execute("SELECT * FROM layers")
    }

    bounds_by_tile_url: dict[str, str] = {}
    overview_by_tile_url: dict[str, tuple[str | None, int | None]] = {}
    for row in layers.values():
        tile_url = row.get("tile_url")
        if not tile_url:
            continue
        if row.get("bounds_json"):
            bounds_by_tile_url.setdefault(tile_url, row["bounds_json"])
        overview_url = row.get("overview_tile_url")
        overview_max_zoom = row.get("overview_max_zoom")
        if overview_url or overview_max_zoom is not None:
            overview_by_tile_url.setdefault(
                tile_url,
                (overview_url, overview_max_zoom),
            )

    metadata = dict(cur.execute("SELECT key, value FROM metadata").fetchall())
    conn.close()
    return {
        "pages": pages,
        "layers": layers,
        "bounds_by_tile_url": bounds_by_tile_url,
        "overview_by_tile_url": overview_by_tile_url,
        "metadata": metadata,
    }


def extract_live_catalog(
    limit_pages: int | None = None,
    page_timeout: float = 30.0,
    page_retries: int = 2,
    page_retry_delay: float = 3.0,
) -> tuple[list[dict[str, Any]], list[str]]:
    locations = location_extractor.extract_locations()
    if limit_pages is not None:
        locations = locations[:limit_pages]

    page_groups: list[dict[str, Any]] = []
    errors: list[str] = []

    for location in locations:
        page_url = normalized_url(location["url"])
        last_error: Exception | None = None
        for attempt in range(page_retries + 1):
            try:
                source_url, html = layer_extractor.read_url_or_file(
                    page_url,
                    timeout=page_timeout,
                )
                scripts = layer_extractor.extract_script_blocks(html, source_url, True)
                map_view = update_oldmaps.process_map_view(page_url, scripts)
                layers = update_oldmaps.process_layers(page_url, scripts)
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                if attempt >= page_retries:
                    break
                print(
                    f"[page retry {attempt + 1}/{page_retries}] {page_url}: {exc}",
                    file=sys.stderr,
                )
                if page_retry_delay > 0:
                    time.sleep(page_retry_delay)

        if last_error is not None:
            errors.append(f"{page_url}: {last_error}")
            continue

        page_group: dict[str, Any] = {
            "name": location["name"],
            "page_url": page_url,
            "layers_count": len(layers),
            "layers": layers,
        }
        if map_view:
            page_group["map_view"] = map_view
        page_groups.append(page_group)

    return page_groups, errors


def clean_layer_record(
    page: dict[str, Any],
    layer: dict[str, Any],
    order_index: int,
    existing_state: dict[str, Any],
) -> dict[str, Any]:
    page_url = normalized_url(page.get("page_url", ""))
    tile_url = layer.get("tile_url", "")
    layer_id = f"{page_url}#{tile_url}"
    existing_layer = existing_state["layers"].get(layer_id, {})

    bounds = layer.get("bounds")
    bounds_json = json.dumps(bounds, ensure_ascii=False) if bounds else None
    if not bounds_json:
        bounds_json = existing_layer.get("bounds_json")
    if not bounds_json:
        bounds_json = existing_state["bounds_by_tile_url"].get(tile_url)

    overview_tile_url = layer.get("overview_tile_url")
    overview_max_zoom = layer.get("overview_max_zoom")
    bounds_dict = bounds if isinstance(bounds, dict) else json_or_none(bounds_json)
    if isinstance(bounds_dict, dict):
        overview_tile_url = overview_tile_url or bounds_dict.get("overview_tile_url")
        if overview_max_zoom is None:
            overview_max_zoom = bounds_dict.get("overview_max_zoom")

    if not overview_tile_url:
        overview_tile_url = existing_layer.get("overview_tile_url")
    if overview_max_zoom is None:
        overview_max_zoom = existing_layer.get("overview_max_zoom")

    if not overview_tile_url and overview_max_zoom is None:
        overview = existing_state["overview_by_tile_url"].get(tile_url)
        if overview:
            overview_tile_url, overview_max_zoom = overview

    if isinstance(bounds_dict, dict) and (overview_tile_url or overview_max_zoom is not None):
        if overview_tile_url:
            bounds_dict["overview_tile_url"] = overview_tile_url
        if overview_max_zoom is not None:
            bounds_dict["overview_max_zoom"] = overview_max_zoom
        bounds_json = json.dumps(bounds_dict, ensure_ascii=False)

    raw_layer_name = layer.get("name", "")
    raw_label_html = layer.get("label_html", raw_layer_name)
    return {
        "id": layer_id,
        "page_url": page_url,
        "page_name": page.get("name", ""),
        "map_view": page.get("map_view"),
        "name": update_oldmaps.clean_layer_name(raw_layer_name),
        "label_html": update_oldmaps.clean_layer_name(raw_label_html),
        "tile_url": tile_url,
        "year": layer.get("year"),
        "attribution": layer.get("attribution", ""),
        "custom_max_zoom": layer.get("custom_max_zoom"),
        "max_zoom": layer.get("max_zoom"),
        "bounds_json": bounds_json,
        "order_index": order_index,
        "overview_tile_url": overview_tile_url,
        "overview_max_zoom": overview_max_zoom,
    }


def comparable_layer(record: dict[str, Any]) -> tuple[Any, ...]:
    return (
        record.get("name"),
        record.get("label_html"),
        record.get("tile_url"),
        record.get("year"),
        record.get("attribution"),
        record.get("custom_max_zoom"),
        record.get("max_zoom"),
    )


def build_update_plan(
    page_groups: list[dict[str, Any]],
    existing_state: dict[str, Any],
    scan_existing_missing_bounds: bool,
) -> dict[str, Any]:
    page_records: list[dict[str, Any]] = []
    layer_records: list[dict[str, Any]] = []
    live_page_urls: set[str] = set()
    live_layer_ids: set[str] = set()
    changed_tile_urls: set[str] = set()
    bounds_targets: dict[str, dict[str, Any]] = {}
    new_pages: list[dict[str, Any]] = []
    changed_pages: list[dict[str, Any]] = []
    new_layers: list[dict[str, Any]] = []
    changed_layers: list[dict[str, Any]] = []

    existing_pages = existing_state["pages"]
    existing_layers = existing_state["layers"]

    for page_idx, page in enumerate(page_groups):
        page_url = normalized_url(page.get("page_url", ""))
        live_page_urls.add(page_url)
        map_view = page.get("map_view") or {}
        center = map_view.get("center") if isinstance(map_view, dict) else {}
        page_record = {
            "page_url": page_url,
            "name": page.get("name", ""),
            "center_lat": center.get("lat") if isinstance(center, dict) else None,
            "center_lng": center.get("lng") if isinstance(center, dict) else None,
            "zoom": map_view.get("zoom") if isinstance(map_view, dict) else None,
            "center_variable": (
                map_view.get("center_variable") if isinstance(map_view, dict) else None
            ),
            "layers_count": len(page.get("layers") or []),
            "order_index": page_idx,
        }
        page_records.append(page_record)

        existing_page = existing_pages.get(page_url)
        if not existing_page:
            new_pages.append(page_record)
        else:
            compare_keys = (
                "name",
                "center_lat",
                "center_lng",
                "zoom",
                "center_variable",
                "layers_count",
                "order_index",
            )
            if any(existing_page.get(key) != page_record.get(key) for key in compare_keys):
                changed_pages.append(page_record)

        for layer_idx, layer in enumerate(page.get("layers") or []):
            if not layer.get("tile_url"):
                continue
            record = clean_layer_record(page, layer, layer_idx, existing_state)
            live_layer_ids.add(record["id"])
            layer_records.append(record)

            existing_layer = existing_layers.get(record["id"])
            is_new_layer = existing_layer is None
            is_changed_layer = False
            if is_new_layer:
                new_layers.append(record)
            else:
                existing_comparable = comparable_layer(existing_layer)
                is_changed_layer = existing_comparable != comparable_layer(record)
                if is_changed_layer:
                    changed_layers.append(record)

            if is_new_layer or is_changed_layer:
                changed_tile_urls.add(record["tile_url"])

            should_scan_bounds = not record.get("bounds_json") and (
                is_new_layer or is_changed_layer or scan_existing_missing_bounds
            )
            if should_scan_bounds:
                bounds_targets.setdefault(
                    record["tile_url"],
                    {
                        "tile_url": record["tile_url"],
                        "label": f"{record['page_name']} - {record['name']}",
                        "refs": [],
                    },
                )
                bounds_targets[record["tile_url"]]["refs"].append(record)

    removed_page_urls = sorted(set(existing_pages) - live_page_urls)
    removed_layer_ids = sorted(set(existing_layers) - live_layer_ids)

    return {
        "page_records": page_records,
        "layer_records": layer_records,
        "live_page_urls": live_page_urls,
        "live_layer_ids": live_layer_ids,
        "new_pages": new_pages,
        "changed_pages": changed_pages,
        "new_layers": new_layers,
        "changed_layers": changed_layers,
        "removed_page_urls": removed_page_urls,
        "removed_layer_ids": removed_layer_ids,
        "bounds_targets": bounds_targets,
        "changed_tile_urls": changed_tile_urls,
    }


def scan_missing_bounds(args: argparse.Namespace, plan: dict[str, Any]) -> dict[str, Any]:
    scanned_bounds: dict[str, dict[str, Any]] = {}
    failed_bounds: list[str] = []
    targets = list(plan["bounds_targets"].values())

    if args.max_bounds_targets > 0:
        targets = targets[: args.max_bounds_targets]

    for idx, target in enumerate(targets, start=1):
        refs = [
            tile_bounds.TileGroupRef(
                ref["page_name"],
                ref["name"],
                center=(ref.get("map_view") or {}).get("center"),
            )
            for ref in target["refs"]
        ]
        group = tile_bounds.TileGroup(target["tile_url"], target["label"], refs)
        print(
            f"[bounds {idx}/{len(targets)}] {target['label']}",
            file=sys.stderr,
        )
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
        if result and result.get("bounds"):
            scanned_bounds[target["tile_url"]] = result["bounds"]
        else:
            failed_bounds.append(target["tile_url"])

    return {
        "scanned_bounds": scanned_bounds,
        "failed_bounds": failed_bounds,
        "target_count": len(targets),
    }


def apply_scanned_bounds(
    plan: dict[str, Any],
    scanned_bounds: dict[str, dict[str, Any]],
) -> None:
    for record in plan["layer_records"]:
        bounds = scanned_bounds.get(record["tile_url"])
        if bounds:
            record["bounds_json"] = json.dumps(bounds, ensure_ascii=False)


def backup_gpkg(gpkg_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = backup_dir / f"{gpkg_path.stem}_before_auto_update_{timestamp}.gpkg"
    shutil.copy2(gpkg_path, backup_path)
    return backup_path


def write_records(
    gpkg_path: Path,
    plan: dict[str, Any],
    prune_missing: bool,
) -> dict[str, int]:
    update_oldmaps.init_gpkg_schema(gpkg_path)
    conn = sqlite3.connect(str(gpkg_path))
    cur = conn.cursor()

    for page in plan["page_records"]:
        cur.execute(
            """
            INSERT OR REPLACE INTO pages
            (page_url, name, center_lat, center_lng, zoom, center_variable, layers_count, order_index)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                page["page_url"],
                page["name"],
                page["center_lat"],
                page["center_lng"],
                page["zoom"],
                page["center_variable"],
                page["layers_count"],
                page["order_index"],
            ),
        )

    for layer in plan["layer_records"]:
        cur.execute(
            """
            INSERT OR REPLACE INTO layers
            (id, page_url, name, label_html, tile_url, year, attribution, custom_max_zoom,
             max_zoom, bounds_json, order_index, overview_tile_url, overview_max_zoom)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                layer["id"],
                layer["page_url"],
                layer["name"],
                layer["label_html"],
                layer["tile_url"],
                layer["year"],
                layer["attribution"],
                layer["custom_max_zoom"],
                layer["max_zoom"],
                layer["bounds_json"],
                layer["order_index"],
                layer["overview_tile_url"],
                layer["overview_max_zoom"],
            ),
        )

    if prune_missing:
        for layer_id in plan["removed_layer_ids"]:
            cur.execute("DELETE FROM layers WHERE id = ?", (layer_id,))
        for page_url in plan["removed_page_urls"]:
            cur.execute("DELETE FROM pages WHERE page_url = ?", (page_url,))
        cur.execute(
            """
            DELETE FROM tile_footprints
            WHERE tile_url NOT IN (SELECT DISTINCT tile_url FROM layers)
            """
        )

    total_pages = cur.execute("SELECT count(*) FROM pages").fetchone()[0]
    total_layers = cur.execute("SELECT count(*) FROM layers").fetchone()[0]
    now = datetime.date.today()
    metadata = {
        "file_version": now.strftime("%Y%m%d0"),
        "version_date": now.isoformat(),
        "version_sequence": "0",
        "updated_at": utc_timestamp(),
        "total_pages": str(total_pages),
        "total_layers": str(total_layers),
    }
    for key, value in metadata.items():
        cur.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
            (key, value),
        )

    conn.commit()
    conn.close()
    return {"total_pages": total_pages, "total_layers": total_layers}


def overview_url_for_tile(
    tile_url: str,
    overview_url_base: str,
) -> str:
    rel_path, ext = overview_gen.extract_server_relative_path(tile_url)
    return f"{overview_url_base.rstrip('/')}/{rel_path}/{{z}}/{{y}}/{{x}}{ext}"


def overview_tiles_exist(
    output_dir: Path,
    tile_url: str,
    min_zoom: int,
    max_zoom: int,
) -> bool:
    rel_path, ext = overview_gen.extract_server_relative_path(tile_url)
    layer_dir = output_dir / rel_path
    if not layer_dir.exists():
        return False

    for zoom in range(min_zoom, max_zoom + 1):
        zoom_dir = layer_dir / str(zoom)
        if not zoom_dir.exists():
            continue
        if any(zoom_dir.rglob(f"*{ext}")):
            return True
    return False


def overview_targets(
    gpkg_path: Path,
    plan: dict[str, Any],
    args: argparse.Namespace,
) -> list[dict[str, Any]]:
    conn = sqlite3.connect(str(gpkg_path))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    rows = cur.execute(
        """
        SELECT id, page_url, name, tile_url, bounds_json, overview_tile_url
        FROM layers
        WHERE bounds_json IS NOT NULL AND bounds_json != ''
        """
    ).fetchall()
    conn.close()

    candidate_tile_urls = set(plan["changed_tile_urls"])
    candidate_tile_urls.update(plan.get("scanned_bounds", {}).keys())

    targets: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["id"] not in plan["live_layer_ids"]:
            continue
        tile_url = row["tile_url"]
        if tile_url in targets:
            continue
        if not args.overview_existing_missing and tile_url not in candidate_tile_urls:
            continue

        has_local_tiles = overview_tiles_exist(
            args.overview_output_dir,
            tile_url,
            args.overview_min_zoom,
            args.overview_max_zoom,
        )
        if has_local_tiles and not args.force_overview:
            continue
        bounds = json_or_none(row["bounds_json"])
        if not isinstance(bounds, dict):
            continue
        area_km2 = overview_gen.calculate_map_area_km2(bounds)
        if area_km2 < args.overview_min_area:
            continue
        targets[tile_url] = {
            "name": row["name"],
            "tile_url": tile_url,
            "bounds": bounds,
            "area_km2": area_km2,
        }

    return sorted(targets.values(), key=lambda item: item["area_km2"], reverse=True)


def generate_overviews(
    gpkg_path: Path,
    plan: dict[str, Any],
    args: argparse.Namespace,
) -> dict[str, Any]:
    targets = overview_targets(gpkg_path, plan, args)
    if args.max_overview_targets > 0:
        targets = targets[: args.max_overview_targets]

    generated: list[str] = []
    failed: list[str] = []
    for idx, target in enumerate(targets, start=1):
        print(
            f"[overview {idx}/{len(targets)}] {target['name']}",
            file=sys.stderr,
        )
        try:
            overview_gen.process_map_layer(
                target,
                input_dir=args.overview_input_dir,
                output_dir=args.overview_output_dir,
                min_zoom=args.overview_min_zoom,
                max_zoom=args.overview_max_zoom,
                max_workers=args.workers,
            )
        except Exception as exc:
            failed.append(f"{target['tile_url']}: {exc}")
            continue

        generated.append(target["tile_url"])

    if generated:
        conn = sqlite3.connect(str(gpkg_path))
        cur = conn.cursor()
        for tile_url in generated:
            cur.execute(
                """
                UPDATE layers
                SET overview_tile_url = ?, overview_max_zoom = ?
                WHERE tile_url = ?
                """,
                (
                    overview_url_for_tile(tile_url, args.overview_url_base),
                    args.overview_max_url_zoom,
                    tile_url,
                ),
            )
        conn.commit()
        conn.close()

    return {
        "target_count": len(targets),
        "generated": generated,
        "failed": failed,
    }


def upload_overviews(args: argparse.Namespace) -> int:
    import upload_to_supabase

    env_path = getattr(args, "railway_env", None) or getattr(
        args, "supabase_env", DEFAULT_STORAGE_ENV
    )
    return upload_to_supabase.upload_tiles_directory(
        tiles_dir=args.overview_output_dir,
        env_path=env_path,
        max_workers=args.workers,
    )


def build_summary(
    page_groups: list[dict[str, Any]],
    extract_errors: list[str],
    plan: dict[str, Any],
    bounds_summary: dict[str, Any] | None,
    overview_summary: dict[str, Any] | None,
    write_summary: dict[str, int] | None,
    backup_path: Path | None,
    upload_exit_code: int | None,
) -> dict[str, Any]:
    return {
        "live_pages": len(page_groups),
        "live_layers": sum(len(page.get("layers") or []) for page in page_groups),
        "extract_errors": extract_errors,
        "new_pages": [
            {"page_url": row["page_url"], "name": row["name"]}
            for row in plan["new_pages"]
        ],
        "changed_pages_count": len(plan["changed_pages"]),
        "new_layers_count": len(plan["new_layers"]),
        "changed_layers_count": len(plan["changed_layers"]),
        "removed_pages_count": len(plan["removed_page_urls"]),
        "removed_layers_count": len(plan["removed_layer_ids"]),
        "bounds_targets_count": len(plan["bounds_targets"]),
        "bounds": bounds_summary,
        "overview": overview_summary,
        "write": write_summary,
        "backup_path": str(backup_path) if backup_path else None,
        "upload_exit_code": upload_exit_code,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpkg-path", type=Path, default=DEFAULT_GPKG_PATH)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit-pages", type=int)
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    parser.add_argument("--prune-missing", action="store_true")
    parser.add_argument("--page-timeout", type=float, default=30.0)
    parser.add_argument("--page-retries", type=int, default=2)
    parser.add_argument("--page-retry-delay", type=float, default=3.0)

    parser.add_argument("--skip-bounds", action="store_true")
    parser.add_argument("--scan-existing-missing-bounds", action="store_true")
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
    )
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--timeout", type=float, default=6.0)
    parser.add_argument(
        "--max-requests",
        type=int,
        default=tile_bounds.DEFAULT_MAX_REQUESTS,
    )
    parser.add_argument("--request-delay", type=float, default=0.0)
    parser.add_argument("--progress-interval", type=float, default=10.0)
    parser.add_argument("--max-bounds-targets", type=int, default=0)

    parser.add_argument("--skip-overview", action="store_true")
    parser.add_argument("--overview-existing-missing", action="store_true")
    parser.add_argument("--force-overview", action="store_true")
    parser.add_argument("--overview-min-area", type=float, default=10000.0)
    parser.add_argument("--overview-min-zoom", type=int, default=8)
    parser.add_argument("--overview-max-zoom", type=int, default=12)
    parser.add_argument("--overview-max-url-zoom", type=int, default=11)
    parser.add_argument(
        "--overview-output-dir",
        type=Path,
        default=DEFAULT_OVERVIEW_OUTPUT_DIR,
    )
    parser.add_argument("--overview-input-dir", type=Path)
    parser.add_argument("--overview-url-base", default=DEFAULT_OVERVIEW_URL_BASE)
    parser.add_argument("--max-overview-targets", type=int, default=0)

    parser.add_argument("--upload-overview", action="store_true")
    parser.add_argument("--supabase-env", type=Path, default=DEFAULT_SUPABASE_ENV)
    parser.add_argument("--publish-gpkg", action="store_true")
    parser.add_argument("--upload-gpkg", action="store_true")
    parser.add_argument(
        "--gpkg-staging-dir",
        type=Path,
        default=publish_gpkg_release.DEFAULT_STAGING_DIR,
    )
    parser.add_argument(
        "--gpkg-public-base-url",
        default=publish_gpkg_release.DEFAULT_PUBLIC_BASE_URL,
    )
    parser.add_argument("--report-json", type=Path)
    return parser


def main() -> int:
    configure_stdio()
    args = build_parser().parse_args()
    if args.upload_gpkg:
        args.publish_gpkg = True
    if args.scan_zoom is not None:
        args.scan_zooms = [args.scan_zoom]
    else:
        args.scan_zooms = tile_bounds.parse_scan_zooms(args.scan_zooms)

    if not args.gpkg_path.exists():
        print(f"GeoPackage not found: {args.gpkg_path}", file=sys.stderr)
        return 1

    if args.limit_pages is not None and args.prune_missing:
        print(
            "Partial scan requested; --prune-missing is disabled for this run.",
            file=sys.stderr,
        )
        args.prune_missing = False

    existing_state = load_existing_state(args.gpkg_path)
    page_groups, extract_errors = extract_live_catalog(
        limit_pages=args.limit_pages,
        page_timeout=args.page_timeout,
        page_retries=args.page_retries,
        page_retry_delay=args.page_retry_delay,
    )
    if not page_groups:
        print("No live pages extracted; GeoPackage was not changed.", file=sys.stderr)
        return 1

    if extract_errors and args.prune_missing:
        print(
            "Extraction errors detected; --prune-missing is disabled for this run.",
            file=sys.stderr,
        )
        args.prune_missing = False

    plan = build_update_plan(
        page_groups,
        existing_state,
        scan_existing_missing_bounds=args.scan_existing_missing_bounds,
    )

    bounds_summary = None
    overview_summary = None
    write_summary = None
    backup_path = None
    upload_exit_code = None
    gpkg_release_summary = None

    if not args.skip_bounds and not args.dry_run:
        bounds_summary = scan_missing_bounds(args, plan)
        plan["scanned_bounds"] = bounds_summary["scanned_bounds"]
        apply_scanned_bounds(plan, bounds_summary["scanned_bounds"])

    if not args.dry_run:
        backup_path = backup_gpkg(args.gpkg_path, args.backup_dir)
        write_summary = write_records(args.gpkg_path, plan, args.prune_missing)

        if not args.skip_overview:
            overview_summary = generate_overviews(args.gpkg_path, plan, args)

        if args.upload_overview:
            upload_exit_code = upload_overviews(args)

        if args.publish_gpkg:
            gpkg_release = publish_gpkg_release.prepare_release_files(
                argparse.Namespace(
                    gpkg_path=args.gpkg_path,
                    staging_dir=args.gpkg_staging_dir,
                    public_base_url=args.gpkg_public_base_url,
                    dry_run=False,
                )
            )
            gpkg_upload = None
            if args.upload_gpkg:
                gpkg_upload = publish_gpkg_release.upload_release_files(
                    gpkg_release,
                    args.supabase_env,
                )
            gpkg_release_summary = {
                "file_version": gpkg_release["file_version"],
                "versioned_key": gpkg_release["versioned_key"],
                "manifest_key": gpkg_release["manifest_key"],
                "upload": gpkg_upload,
            }

    summary = build_summary(
        page_groups,
        extract_errors,
        plan,
        bounds_summary,
        overview_summary,
        write_summary,
        backup_path,
        upload_exit_code,
    )
    if gpkg_release_summary is not None:
        summary["gpkg_release"] = gpkg_release_summary
    summary_json = json.dumps(summary, ensure_ascii=False, indent=2)
    print(summary_json)
    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(summary_json + "\n", encoding="utf-8")

    return 0 if not extract_errors else 2


if __name__ == "__main__":
    raise SystemExit(main())
