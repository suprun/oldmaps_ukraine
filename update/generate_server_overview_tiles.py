#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
generate_server_overview_tiles.py

Універсальний скрипт генерації оглядових тайлів (zoom 12, 11, 10, 9, 8) для сервера s.oldmaps.dp.ua.

Скрипт:
1. Зчитує метадані карт з data/oldmaps.gpkg (або заданих шарів).
2. Завантажує/зчитує тайли базового рівня сканування (наприклад, zoom 13).
3. Покроково будує об'єднані 256x256 оглядові тайли для рівня 12 -> 11 -> 10 -> 9 -> 8.
4. Зберігає їх у файловій структурі, готовій для прямого завантаження на сервер s.oldmaps.dp.ua:
   generated_server_tiles/maps/<назва_карти>/Z<зум>/<y>/<x>.<ext>
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_GPKG_PATH = REPO_ROOT / "data" / "oldmaps.gpkg"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "generated_server_tiles"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) OldMapsServerPyramidGen/1.0",
    "Referer": "https://oldmaps.com.ua",
}


def web_mercator_to_lonlat(x: float, y: float) -> tuple[float, float]:
    lon = (x / 6378137.0) * (180.0 / math.pi)
    lat = (math.atan(math.exp(y / 6378137.0)) - math.pi / 4.0) * 2.0 * (180.0 / math.pi)
    return lon, lat


def tile_to_mercator_bbox(zoom: int, x: int, y: int) -> tuple[float, float, float, float]:
    n = 1 << zoom
    unit = (20037508.342789244 * 2.0) / n
    half_world = 20037508.342789244

    xmin = x * unit - half_world
    xmax = (x + 1) * unit - half_world
    ymax = half_world - y * unit
    ymin = half_world - (y + 1) * unit
    return xmin, ymin, xmax, ymax


def calculate_map_area_km2(bounds: dict) -> float:
    xmin = bounds.get("xmin")
    ymin = bounds.get("ymin")
    xmax = bounds.get("xmax")
    ymax = bounds.get("ymax")
    tile_range = bounds.get("tile_range")
    if (
        xmin is None
        and ymin is None
        and xmax is None
        and ymax is None
        and isinstance(tile_range, dict)
        and bounds.get("zoom") is not None
    ):
        try:
            zoom = int(bounds["zoom"])
            xmin, _, _, ymax = tile_to_mercator_bbox(
                zoom,
                int(tile_range["x_min"]),
                int(tile_range["y_min"]),
            )
            _, ymin, xmax, _ = tile_to_mercator_bbox(
                zoom,
                int(tile_range["x_max"]),
                int(tile_range["y_max"]),
            )
        except (KeyError, TypeError, ValueError):
            return 0.0

    if xmin is not None and ymin is not None and xmax is not None and ymax is not None:
        lon_min, lat_min = web_mercator_to_lonlat(xmin, ymin)
        lon_max, lat_max = web_mercator_to_lonlat(xmax, ymax)
        mid_lat = (lat_min + lat_max) / 2.0
        width_km = abs(lon_max - lon_min) * 111.32 * math.cos(math.radians(mid_lat))
        height_km = abs(lat_max - lat_min) * 111.0
        return width_km * height_km
    return 0.0


def extract_server_relative_path(tile_url: str) -> tuple[str, str]:
    """
    Приклад tile_url: https://s.oldmaps.dp.ua/maps/kherson/1820-3/Z{z}/{y}/{x}.png
    Повертає: ('maps/kherson/1820-3', '.png')
    """
    parsed = urllib.parse.urlsplit(tile_url)
    path = parsed.path.lstrip("/")
    # Cut off /Z{z}/{y}/{x}.ext
    ext = ".png"
    if "." in path.rsplit("/", 1)[-1]:
        ext = "." + path.rsplit(".", 1)[-1]

    path_clean = re.sub(
        r"/(?:Z)?\{z\}/(?:\{y\}/\{x\}|\{x\}/\{y\})\..*$",
        "",
        path,
        flags=re.IGNORECASE,
    )
    return path_clean, ext


import re


def load_tile_image(
    input_dir: Optional[Path],
    output_dir: Path,
    rel_path: str,
    ext: str,
    z: int,
    x: int,
    y: int,
    tile_url: Optional[str] = None,
) -> Optional[Image.Image]:
    # 1. Check in output_dir first (already generated)
    local_path = output_dir / rel_path / str(z) / str(y) / f"{x}{ext}"
    if local_path.exists() and local_path.stat().st_size > 0:
        try:
            return Image.open(local_path).convert("RGBA")
        except Exception:
            pass

    # 2. Check input_dir if provided
    if input_dir:
        input_path = input_dir / rel_path / str(z) / str(y) / f"{x}{ext}"
        if input_path.exists() and input_path.stat().st_size > 0:
            try:
                return Image.open(input_path).convert("RGBA")
            except Exception:
                pass

    # 3. Fetch from remote tile server if tile_url provided (keep in memory, do not save base level to output_dir)
    if tile_url:
        url = tile_url.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = resp.read()
                if len(data) > 0:
                    return Image.open(io.BytesIO(data)).convert("RGBA")
        except Exception:
            pass

    return None


def generate_parent_tile(
    input_dir: Optional[Path],
    output_dir: Path,
    rel_path: str,
    ext: str,
    parent_z: int,
    parent_x: int,
    parent_y: int,
    src_tile_url: Optional[str] = None,
) -> bool:
    out_file = output_dir / rel_path / str(parent_z) / str(parent_y) / f"{parent_x}{ext}"
    if out_file.exists() and out_file.stat().st_size > 0:
        return True

    child_z = parent_z + 1
    children_specs = [
        (2 * parent_x, 2 * parent_y, (0, 0)),
        (2 * parent_x + 1, 2 * parent_y, (128, 0)),
        (2 * parent_x, 2 * parent_y + 1, (0, 128)),
        (2 * parent_x + 1, 2 * parent_y + 1, (128, 128)),
    ]

    canvas = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    has_content = False

    for cx, cy, pos in children_specs:
        img = load_tile_image(input_dir, output_dir, rel_path, ext, child_z, cx, cy, tile_url=src_tile_url)
        if img is not None:
            resized = img.resize((128, 128), Image.Resampling.LANCZOS)
            canvas.paste(resized, pos)
            has_content = True

    if not has_content:
        return False

    # Save format
    out_file.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    if ext.lower() in (".jpg", ".jpeg"):
        rgb_canvas = Image.new("RGB", (256, 256), (255, 255, 255))
        rgb_canvas.paste(canvas, mask=canvas.split()[3])
        rgb_canvas.save(buf, format="JPEG", quality=85)
    else:
        canvas.save(buf, format="PNG", optimize=True)

    png_bytes = buf.getvalue()
    tmp_file = out_file.with_name(f"{parent_x}{ext}.tmp")
    tmp_file.write_bytes(png_bytes)
    tmp_file.replace(out_file)
    return True


def check_remote_tile_exists(tile_url: str, z: int, x: int, y: int) -> bool:
    url = tile_url.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            return resp.status == 200 and len(resp.read()) > 0
    except Exception:
        return False


def process_map_layer(
    layer_info: dict,
    input_dir: Optional[Path],
    output_dir: Path,
    min_zoom: int = 8,
    max_zoom: int = 12,
    max_workers: int = 16,
):
    name = layer_info["name"]
    tile_url = layer_info["tile_url"]
    bounds = layer_info["bounds"]
    area_km2 = layer_info["area_km2"]
    scan_z = bounds.get("zoom", 13)
    tr = bounds.get("tile_range", {})
    x_min, x_max = tr.get("x_min", 0), tr.get("x_max", 0)
    y_min, y_max = tr.get("y_min", 0), tr.get("y_max", 0)

    rel_path, ext = extract_server_relative_path(tile_url)

    # Check if level 12 already exists on the server
    level12_exists = False
    if scan_z > 12:
        shift = scan_z - 12
        mid_x_12 = ((x_min + x_max) // 2) >> shift
        mid_y_12 = ((y_min + y_max) // 2) >> shift
        level12_exists = check_remote_tile_exists(tile_url, 12, mid_x_12, mid_y_12)

    if level12_exists:
        base_z = 12
        start_gen_z = 11
        zoom_msg = "Рівень 12 ВЖЕ ІСНУЄ на сервері. Генеруємо тільки 11..8!"
    else:
        base_z = scan_z
        start_gen_z = min(max_zoom, scan_z - 1)
        zoom_msg = f"Рівень 12 відсутній. Генеруємо рівні {start_gen_z}..8!"

    print(f"\n==================================================")
    print(f"Карта: {name}")
    print(f"Площа: {area_km2:,.1f} км2 | Базовий зум: {scan_z}")
    print(f"Шлях для сервера: {rel_path} (формат {ext})")
    print(f"Статус: {zoom_msg}")
    print(f"==================================================")

    start_time = time.time()
    total_generated = 0

    # Iteratively generate zoom levels start_gen_z down to min_zoom
    for target_z in range(start_gen_z, min_zoom - 1, -1):
        shift = base_z - target_z
        z_x_min, z_x_max = (x_min >> (scan_z - base_z)) >> shift, (x_max >> (scan_z - base_z)) >> shift
        z_y_min, z_y_max = (y_min >> (scan_z - base_z)) >> shift, (y_max >> (scan_z - base_z)) >> shift

        level_tasks = []
        for px in range(z_x_min, z_x_max + 1):
            for py in range(z_y_min, z_y_max + 1):
                level_tasks.append((target_z, px, py))

        print(f"  Зум {target_z:2d}: генерація {len(level_tasks)} тайлів (X=[{z_x_min}..{z_x_max}], Y=[{z_y_min}..{z_y_max}])...")

        level_generated = 0
        src_url = tile_url if target_z == base_z - 1 else None

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(
                    generate_parent_tile, input_dir, output_dir, rel_path, ext, p_z, p_x, p_y, src_url
                )
                for p_z, p_x, p_y in level_tasks
            ]
            for f in as_completed(futures):
                if f.result():
                    level_generated += 1

        total_generated += level_generated
        print(f"  Зум {target_z:2d} завершено: {level_generated}/{len(level_tasks)} тайлів створено.")

    elapsed = time.time() - start_time
    print(f"Успішно оброблено карту '{name}' за {elapsed:.1f}с. Створено оглядових тайлів: {total_generated}")


def main():
    parser = argparse.ArgumentParser(
        description="Генератор оглядових тайлів (zoom 12-8) для сервера s.oldmaps.dp.ua"
    )
    parser.add_argument("--gpkg", type=Path, default=DEFAULT_GPKG_PATH, help="Шлях до oldmaps.gpkg")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help="Каталог для збереження готових тайлів сервера")
    parser.add_argument("--input-dir", type=Path, default=None, help="Опціональний локальний каталог з вихідними тайлами")
    parser.add_argument("--min-area", type=float, default=10000.0, help="Мінімальна площа карт для обробки (км2), за замовчуванням 10000")
    parser.add_argument("--all", action="store_true", help="Обробити абсолютно всі карти в базі незалежно від площі")
    parser.add_argument("--min-zoom", type=int, default=8, help="Мінімальний рівень зуму (за замовчуванням 8)")
    parser.add_argument("--max-zoom", type=int, default=12, help="Максимальний оглядовий рівень зуму (за замовчуванням 12)")
    parser.add_argument("--workers", type=int, default=16, help="Кількість паралельних потоків (за замовчуванням 16)")
    args = parser.parse_args()

    if not args.gpkg.exists():
        print(f"Помилка: Файл {args.gpkg} не знайдено.")
        sys.exit(1)

    print("=== Генератор оглядових тайлів для сервера OldMaps ===")
    print(f"База даних: {args.gpkg}")
    print(f"Вихідний каталог сервера: {args.output_dir}")
    if args.input_dir:
        print(f"Вхідний каталог тайлів: {args.input_dir}")
    print(f"Діапазон зумів генерації: {args.max_zoom} -> {args.min_zoom}")

    conn = sqlite3.connect(str(args.gpkg))
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT id, page_url, name, tile_url, bounds_json FROM layers WHERE bounds_json IS NOT NULL;")
    rows = cursor.fetchall()
    conn.close()

    unique_layers = {}
    for r in rows:
        tile_url = r["tile_url"]
        bounds_str = r["bounds_json"]
        if not bounds_str or tile_url in unique_layers:
            continue
        try:
            bounds = json.loads(bounds_str)
        except Exception:
            continue

        area_km2 = calculate_map_area_km2(bounds)
        unique_layers[tile_url] = {
            "name": r["name"],
            "tile_url": tile_url,
            "bounds": bounds,
            "area_km2": area_km2,
        }

    layers_list = list(unique_layers.values())
    layers_list.sort(key=lambda x: x["area_km2"], reverse=True)

    if args.all:
        target_layers = layers_list
    else:
        target_layers = [l for l in layers_list if l["area_km2"] >= args.min_area]

    print(f"Знайдено унікальних шарів: {len(layers_list)}")
    print(f"Обрано для обробки карт: {len(target_layers)} (площа >= {args.min_area:,.0f} км2)")

    for idx, l_info in enumerate(target_layers, 1):
        print(f"\n[{idx}/{len(target_layers)}]")
        process_map_layer(
            l_info,
            input_dir=args.input_dir,
            output_dir=args.output_dir,
            min_zoom=args.min_zoom,
            max_zoom=args.max_zoom,
            max_workers=args.workers,
        )

    print("\nГенерація серверних тайлів успішно завершена!")


if __name__ == "__main__":
    main()
