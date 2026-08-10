# -*- coding: utf-8 -*-
"""
Scan tile availability via HTTP probing to find map bounding boxes
"""
import io
import math
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, List, Optional

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


DEFAULT_SCAN_ZOOMS = [13, 14]
DEFAULT_SEED_RADIUS = 16
DEFAULT_MAX_REQUESTS = 20000


class TileGroupRef:
    def __init__(
        self,
        page_name: str,
        layer_name: str,
        center: Optional[dict[str, Any]] = None,
    ):
        self.page_name = page_name
        self.layer_name = layer_name
        self.center = center


class TileGroup:
    def __init__(self, tile_url: str, label: str, refs: List[TileGroupRef]):
        self.tile_url = tile_url
        self.label = label
        self.refs = refs


def collect_groups(
    page_groups: List[dict[str, Any]], overwrite: bool = False
) -> List[TileGroup]:
    groups_dict = {}
    for page in page_groups:
        p_name = page.get("name", "")
        for layer in page.get("layers", []):
            tile_url = layer.get("tile_url", "")
            if not tile_url:
                continue
            map_view = page.get("map_view") or {}
            center = map_view.get("center") if isinstance(map_view, dict) else None
            ref = TileGroupRef(p_name, layer.get("name", ""), center=center)
            if tile_url not in groups_dict:
                groups_dict[tile_url] = TileGroup(
                    tile_url, f"{p_name} - {layer.get('name', '')}", [ref]
                )
            else:
                groups_dict[tile_url].refs.append(ref)
    return list(groups_dict.values())


def deg2num(lat_deg: float, lon_deg: float, zoom: int) -> tuple[int, int]:
    lat_rad = math.radians(lat_deg)
    n = 2.0**zoom
    xtile = int((lon_deg + 180.0) / 360.0 * n)
    ytile = int(
        (1.0 - math.log(math.tan(lat_rad) + (1.0 / math.cos(lat_rad))) / math.pi)
        / 2.0
        * n
    )
    return xtile, ytile


def probe_tile(url: str, timeout: float = 5.0) -> bool:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = resp.read()
                if HAS_PIL and data:
                    try:
                        img = Image.open(io.BytesIO(data))
                        return img.size[0] > 0
                    except Exception:
                        return len(data) > 0
                return len(data) > 0
    except Exception:
        pass
    return False


def parse_scan_zooms(value: Any) -> list[int]:
    if value is None:
        return list(DEFAULT_SCAN_ZOOMS)
    if isinstance(value, int):
        return [value]

    zooms: list[int] = []
    for part in str(value).split(","):
        part = part.strip()
        if not part:
            continue
        zoom = int(part)
        if zoom not in zooms:
            zooms.append(zoom)

    if not zooms:
        raise ValueError("No scan zoom levels provided.")
    return zooms


def _add_unique_zoom(zooms: list[int], zoom: int) -> None:
    if zoom not in zooms:
        zooms.append(zoom)


def scan_zooms_for_group(group: TileGroup, default_zooms: list[int]) -> list[int]:
    zooms: list[int] = []
    for ref in group.refs:
        text = getattr(ref, "layer_name", "") or ""
        for match in re.finditer(
            r"zoom\s*(\d+)(?:\s*[-–]\s*(\d+))?",
            text,
            flags=re.IGNORECASE,
        ):
            prefix = text[max(0, match.start() - 4):match.start()].lower()
            if "max" in prefix:
                continue
            _add_unique_zoom(zooms, int(match.group(1)))

    for zoom in default_zooms:
        _add_unique_zoom(zooms, int(zoom))
    return zooms


def scan_group(
    group: TileGroup,
    scan_zoom: int = 13,
    seed_radius: int = DEFAULT_SEED_RADIUS,
    timeout: float = 8.0,
    workers: int = 16,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    request_delay: float = 0.0,
    progress_interval: float = 5.0,
) -> dict[str, Any] | None:
    tile_url = group.tile_url
    requests_made = 0
    last_progress = time.monotonic()

    def probe_xy(x: int, y: int) -> Optional[bool]:
        nonlocal requests_made, last_progress

        if max_requests > 0 and requests_made >= max_requests:
            return None

        if request_delay > 0 and requests_made > 0:
            time.sleep(request_delay)

        requests_made += 1
        try:
            url = tile_url.format(z=scan_zoom, x=x, y=y)
        except Exception:
            return False

        result = probe_tile(url, timeout=timeout)
        now = time.monotonic()
        if progress_interval > 0 and now - last_progress >= progress_interval:
            print(
                f"   probes={requests_made} tile={group.label}",
                file=sys.stderr,
            )
            last_progress = now
        return result

    seed_centers: list[tuple[float, float]] = []
    seen_centers = set()
    for ref in group.refs:
        center = getattr(ref, "center", None)
        if not isinstance(center, dict):
            continue
        try:
            lat = float(center.get("lat"))
            lng = float(center.get("lng"))
        except (TypeError, ValueError):
            continue
        center_key = (round(lat, 6), round(lng, 6))
        if center_key in seen_centers:
            continue
        seen_centers.add(center_key)
        seed_centers.append((lat, lng))

    if not seed_centers:
        seed_centers.append((48.5, 35.0))

    seed_found = None
    for lat, lng in seed_centers:
        center_x, center_y = deg2num(lat, lng, scan_zoom)
        for r in range(seed_radius + 1):
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    tx = center_x + dx
                    ty = center_y + dy
                    probe_result = probe_xy(tx, ty)
                    if probe_result is None:
                        return None
                    if probe_result:
                        seed_found = (tx, ty)
                        break
                if seed_found:
                    break
            if seed_found:
                break
        if seed_found:
            break

    if not seed_found:
        return None

    sx, sy = seed_found
    min_x, max_x = sx, sx
    min_y, max_y = sy, sy

    for x in range(sx - 1, sx - 200, -1):
        probe_result = probe_xy(x, sy)
        if probe_result is None:
            return None
        if probe_result:
            min_x = x
        else:
            break

    for x in range(sx + 1, sx + 200):
        probe_result = probe_xy(x, sy)
        if probe_result is None:
            return None
        if probe_result:
            max_x = x
        else:
            break

    for y in range(sy - 1, sy - 200, -1):
        probe_result = probe_xy(sx, y)
        if probe_result is None:
            return None
        if probe_result:
            min_y = y
        else:
            break

    for y in range(sy + 1, sy + 200):
        probe_result = probe_xy(sx, y)
        if probe_result is None:
            return None
        if probe_result:
            max_y = y
        else:
            break

    bounds = {
        "zoom": scan_zoom,
        "tile_range": {
            "x_min": min_x,
            "x_max": max_x,
            "y_min": min_y,
            "y_max": max_y,
        },
    }
    return {"tile_url": tile_url, "bounds": bounds}


def scan_group_any_zoom(
    group: TileGroup,
    scan_zooms: list[int] | None = None,
    seed_radius: int = DEFAULT_SEED_RADIUS,
    timeout: float = 8.0,
    workers: int = 16,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    request_delay: float = 0.0,
    progress_interval: float = 5.0,
) -> dict[str, Any] | None:
    default_zooms = scan_zooms or list(DEFAULT_SCAN_ZOOMS)
    zooms = scan_zooms_for_group(group, default_zooms)
    for scan_zoom in zooms:
        result = scan_group(
            group,
            scan_zoom=scan_zoom,
            seed_radius=seed_radius,
            timeout=timeout,
            workers=workers,
            max_requests=max_requests,
            request_delay=request_delay,
            progress_interval=progress_interval,
        )
        if result:
            return result
    return None


def apply_bounds_for_tile_url(
    page_groups: List[dict[str, Any]], result: dict[str, Any]
) -> None:
    tile_url = result.get("tile_url")
    bounds = result.get("bounds")
    if not tile_url or not bounds:
        return
    for page in page_groups:
        for layer in page.get("layers", []):
            if layer.get("tile_url") == tile_url:
                layer["bounds"] = bounds
