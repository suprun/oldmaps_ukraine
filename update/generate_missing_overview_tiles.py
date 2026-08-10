#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Generate and upload only missing server overview tiles for oversized maps.
"""

from __future__ import annotations

import argparse
import datetime
import json
import shutil
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import generate_server_overview_tiles as overview_gen
import upload_to_supabase

DEFAULT_GPKG_PATH = REPO_ROOT / "data" / "oldmaps.gpkg"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "generated_server_tiles"
DEFAULT_BACKUP_DIR = Path("C:/tmp")
DEFAULT_RAILWAY_ENV = REPO_ROOT / "RAILWAY.ENV"
DEFAULT_SUPABASE_ENV = REPO_ROOT / "SUPABASE.ENV"
DEFAULT_STORAGE_ENV = (
    DEFAULT_SUPABASE_ENV if DEFAULT_SUPABASE_ENV.exists() else DEFAULT_RAILWAY_ENV
)
DEFAULT_OVERVIEW_URL_BASE = upload_to_supabase.get_public_url_base(
    upload_to_supabase.parse_env(DEFAULT_STORAGE_ENV)
)


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def json_or_none(value: Any) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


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
        if zoom_dir.exists() and any(zoom_dir.rglob(f"*{ext}")):
            return True
    return False


def overview_url_for_tile(tile_url: str, overview_url_base: str) -> str:
    rel_path, ext = overview_gen.extract_server_relative_path(tile_url)
    return f"{overview_url_base.rstrip('/')}/{rel_path}/{{z}}/{{x}}/{{y}}{ext}"


def load_missing_targets(args: argparse.Namespace) -> list[dict[str, Any]]:
    conn = sqlite3.connect(str(args.gpkg_path))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    rows = cur.execute(
        """
        SELECT id, page_url, name, tile_url, bounds_json, overview_tile_url
        FROM layers
        WHERE bounds_json IS NOT NULL AND bounds_json != ''
        ORDER BY page_url, name
        """
    ).fetchall()
    conn.close()

    selected_tile_urls = set(args.tile_url or [])
    targets_by_url: dict[str, dict[str, Any]] = {}
    for row in rows:
        tile_url = row["tile_url"]
        if selected_tile_urls and tile_url not in selected_tile_urls:
            continue
        if tile_url in targets_by_url:
            continue

        bounds = json_or_none(row["bounds_json"])
        if not isinstance(bounds, dict):
            continue

        area_km2 = overview_gen.calculate_map_area_km2(bounds)
        if area_km2 < args.min_area:
            continue

        if (
            not args.force
            and overview_tiles_exist(
                args.output_dir,
                tile_url,
                args.min_zoom,
                args.max_zoom,
            )
        ):
            continue

        rel_path, _ = overview_gen.extract_server_relative_path(tile_url)
        targets_by_url[tile_url] = {
            "id": row["id"],
            "page_url": row["page_url"],
            "name": row["name"],
            "tile_url": tile_url,
            "bounds": bounds,
            "area_km2": area_km2,
            "rel_path": rel_path,
            "overview_tile_url": row["overview_tile_url"],
        }

    targets = sorted(
        targets_by_url.values(),
        key=lambda item: item["area_km2"],
        reverse=True,
    )
    if args.max_targets > 0:
        targets = targets[: args.max_targets]
    return targets


def backup_gpkg(gpkg_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = backup_dir / f"{gpkg_path.stem}_before_missing_overviews_{timestamp}.gpkg"
    shutil.copy2(gpkg_path, backup_path)
    return backup_path


def update_gpkg_overview_metadata(
    gpkg_path: Path,
    targets: list[dict[str, Any]],
    overview_url_base: str,
    overview_max_zoom: int,
) -> int:
    if not targets:
        return 0

    conn = sqlite3.connect(str(gpkg_path))
    cur = conn.cursor()
    updated_rows = 0
    for target in targets:
        cur.execute(
            """
            UPDATE layers
            SET overview_tile_url = ?, overview_max_zoom = ?
            WHERE tile_url = ?
            """,
            (
                overview_url_for_tile(target["tile_url"], overview_url_base),
                overview_max_zoom,
                target["tile_url"],
            ),
        )
        updated_rows += cur.rowcount

    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat().replace(
        "+00:00",
        "Z",
    )
    cur.execute(
        "INSERT OR REPLACE INTO metadata (key, value) VALUES ('updated_at', ?)",
        (now_utc,),
    )
    conn.commit()
    conn.close()
    return updated_rows


def collect_target_files(
    output_dir: Path,
    targets: list[dict[str, Any]],
    min_zoom: int,
    max_zoom: int,
) -> list[Path]:
    files: list[Path] = []
    for target in targets:
        _, ext = overview_gen.extract_server_relative_path(target["tile_url"])
        layer_dir = output_dir / target["rel_path"]
        if not layer_dir.exists():
            continue
        for zoom in range(min_zoom, max_zoom + 1):
            zoom_dir = layer_dir / str(zoom)
            if zoom_dir.exists():
                files.extend(path for path in zoom_dir.rglob(f"*{ext}") if path.is_file())
    return sorted(set(files))


def upload_files(
    files: list[Path],
    output_dir: Path,
    env_path: Path,
    max_workers: int,
) -> dict[str, int]:
    if not files:
        return {"success": 0, "failed": 0}

    config = upload_to_supabase.parse_env(env_path)
    if not config:
        raise RuntimeError(f"Unable to load Supabase credentials from {env_path}")

    success_count = 0
    fail_count = 0
    print(f"Uploading {len(files)} generated files to Supabase...")

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {}
        for file_path in files:
            s3_key = str(file_path.relative_to(output_dir)).replace("\\", "/")
            futures[
                executor.submit(
                    upload_to_supabase.upload_file_s3,
                    file_path,
                    s3_key,
                    config,
                )
            ] = s3_key

        for idx, future in enumerate(as_completed(futures), start=1):
            if future.result():
                success_count += 1
            else:
                fail_count += 1

            if idx % 50 == 0 or idx == len(futures):
                print(
                    f"Upload progress: [{idx}/{len(futures)}] "
                    f"Uploaded: {success_count}, Failed: {fail_count}"
                )

    return {"success": success_count, "failed": fail_count}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpkg-path", type=Path, default=DEFAULT_GPKG_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--input-dir", type=Path)
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    parser.add_argument("--min-area", type=float, default=10000.0)
    parser.add_argument("--min-zoom", type=int, default=8)
    parser.add_argument("--max-zoom", type=int, default=12)
    parser.add_argument("--overview-max-url-zoom", type=int, default=11)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--max-targets", type=int, default=0)
    parser.add_argument("--tile-url", action="append", default=[])
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--upload", action="store_true")
    parser.add_argument(
        "--railway-env",
        "--storage-env",
        "--supabase-env",
        type=Path,
        default=DEFAULT_STORAGE_ENV,
        dest="storage_env",
    )
    parser.add_argument("--overview-url-base", default=DEFAULT_OVERVIEW_URL_BASE)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--report-json", type=Path)
    return parser


def main() -> int:
    configure_stdio()
    args = build_parser().parse_args()

    if not args.gpkg_path.exists():
        print(f"GeoPackage not found: {args.gpkg_path}", file=sys.stderr)
        return 1

    targets = load_missing_targets(args)
    generated_targets: list[dict[str, Any]] = []
    failed: list[str] = []
    upload_summary = None
    backup_path = None

    if not args.dry_run:
        for idx, target in enumerate(targets, start=1):
            print(
                f"[overview {idx}/{len(targets)}] "
                f"{target['name']} ({target['area_km2']:,.1f} km2)"
            )
            try:
                overview_gen.process_map_layer(
                    target,
                    input_dir=args.input_dir,
                    output_dir=args.output_dir,
                    min_zoom=args.min_zoom,
                    max_zoom=args.max_zoom,
                    max_workers=args.workers,
                )
            except Exception as exc:
                failed.append(f"{target['tile_url']}: {exc}")
                continue

            if overview_tiles_exist(
                args.output_dir,
                target["tile_url"],
                args.min_zoom,
                args.max_zoom,
            ):
                generated_targets.append(target)
            else:
                failed.append(f"{target['tile_url']}: no output tiles were generated")

        if generated_targets:
            backup_path = backup_gpkg(args.gpkg_path, args.backup_dir)
            update_gpkg_overview_metadata(
                args.gpkg_path,
                generated_targets,
                args.overview_url_base,
                args.overview_max_url_zoom,
            )

        if args.upload and generated_targets:
            files = collect_target_files(
                args.output_dir,
                generated_targets,
                args.min_zoom,
                args.max_zoom,
            )
            upload_summary = upload_files(
                files,
                args.output_dir,
                args.storage_env,
                args.workers,
            )

    summary = {
        "targets_count": len(targets),
        "targets": [
            {
                "name": target["name"],
                "tile_url": target["tile_url"],
                "rel_path": target["rel_path"],
                "area_km2": round(target["area_km2"], 1),
            }
            for target in targets
        ],
        "generated_count": len(generated_targets),
        "failed": failed,
        "backup_path": str(backup_path) if backup_path else None,
        "upload": upload_summary,
    }
    summary_json = json.dumps(summary, ensure_ascii=False, indent=2)
    print(summary_json)

    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(summary_json + "\n", encoding="utf-8")

    if failed:
        return 1
    if upload_summary and upload_summary["failed"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
