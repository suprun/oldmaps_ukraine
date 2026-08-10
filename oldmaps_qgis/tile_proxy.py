# -*- coding: utf-8 -*-
import base64
import binascii
import collections
import concurrent.futures
import os
import pathlib
import socketserver
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer

from qgis.PyQt.QtCore import QBuffer, QByteArray, QIODevice, Qt
from qgis.PyQt.QtGui import QImage

from .dock.assets import remote_cache_dir
from .dock.constants import (
    BLOCK_PROXY_TILES_BELOW_MIN_ZOOM,
    LOAD_SERVER_OVERVIEW_TILES,
    PROXY_MIN_TILE_ZOOM,
)
from .qt_compat import get_enum

REFERER = "https://oldmaps.com.ua"
USER_AGENT = "Mozilla/5.0 (compatible; OldMapsQgisPlugin/0.1; +https://oldmaps.com.ua)"
DEFAULT_PORT = 48731
TILE_PROXY_CACHE_VERSION = "3"
LEGACY_TILE_PROXY_CACHE_VERSIONS = (None, "1", "2")
SUCCESS_CACHE_SECONDS = 86400
FALLBACK_CACHE_SECONDS = 5
MISSING_CACHE_TTL_SECONDS = 120
MAX_REMOTE_WORKERS = 16
MAX_POOL_WORKERS = 32
REMOTE_CONNECT_TIMEOUT = 3
REMOTE_READ_TIMEOUT = 12
REMOTE_WORKER_WAIT_SECONDS = 1.5
RETRY_COUNT = 1
LRU_MAX_ITEMS = 2048
SMALL_TILE_INSPECTION_BYTES = 4096
MISSING_TILE_HTTP_CODES = (400, 403, 404)
ALLOWED_REMOTE_SCHEMES = ("http", "https")
DEBUG_LOG_ENABLED = os.environ.get("OLDMAPS_TILE_PROXY_DEBUG", "").lower() in (
    "1",
    "true",
    "yes",
    "on",
)
LOG_TAG = "OldMaps tile proxy"
SUPABASE_STORAGE_HOST = "aksdhgaczyemtajagiwb.supabase.co"
SUPABASE_MAPS_PATH = "/storage/v1/object/public/oldmaps/maps/"
QIMAGE_FORMAT_RGBA8888 = get_enum(QImage, "Format_RGBA8888", "Format")
QIODEVICE_WRITE_ONLY = get_enum(QIODevice, "WriteOnly", "OpenModeFlag")
QT_IGNORE_ASPECT_RATIO = get_enum(Qt, "IgnoreAspectRatio", "AspectRatioMode")
QT_SMOOTH_TRANSFORMATION = get_enum(
    Qt,
    "SmoothTransformation",
    "TransformationMode",
)


def _debug_log(message):
    if not DEBUG_LOG_ENABLED:
        return

    try:
        from qgis.core import Qgis, QgsMessageLog

        QgsMessageLog.logMessage(
            message,
            LOG_TAG,
            get_enum(Qgis, "Info", "MessageLevel"),
        )
    except Exception:
        print(f"{LOG_TAG}: {message}")


def _png_chunk(kind, payload):
    return (
        len(payload).to_bytes(4, "big")
        + kind
        + payload
        + binascii.crc32(kind + payload).to_bytes(4, "big")
    )


def _transparent_png(width=256, height=256):
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = (
        width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00"
    )
    raw = b"".join(b"\x00" + (b"\x00" * width * 4) for _ in range(height))
    return signature + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(raw)) + _png_chunk(b"IEND", b"")


TRANSPARENT_TILE = _transparent_png()


def _fully_transparent_tile(content):
    if not content or len(content) > SMALL_TILE_INSPECTION_BYTES:
        return False

    image = QImage.fromData(content)
    if image.isNull() or not image.hasAlphaChannel():
        return False

    rgba_image = image.convertToFormat(QIMAGE_FORMAT_RGBA8888)
    byte_count = (
        rgba_image.sizeInBytes()
        if hasattr(rgba_image, "sizeInBytes")
        else rgba_image.byteCount()
    )
    bits = rgba_image.constBits()
    if hasattr(bits, "setsize"):
        bits.setsize(byte_count)
    pixel_bytes = bytes(bits)
    return not any(pixel_bytes[3::4])


def _crop_ancestor_tile(content, zoom_delta, target_x, target_y):
    if not content or zoom_delta <= 0 or zoom_delta > 8:
        return None

    image = QImage.fromData(content)
    if image.isNull():
        return None

    matrix_size = 1 << zoom_delta
    relative_x = int(target_x) & (matrix_size - 1)
    relative_y = int(target_y) & (matrix_size - 1)
    left = (relative_x * image.width()) // matrix_size
    right = ((relative_x + 1) * image.width()) // matrix_size
    top = (relative_y * image.height()) // matrix_size
    bottom = ((relative_y + 1) * image.height()) // matrix_size
    if right <= left or bottom <= top:
        return None

    fallback = image.copy(left, top, right - left, bottom - top).scaled(
        256,
        256,
        QT_IGNORE_ASPECT_RATIO,
        QT_SMOOTH_TRANSFORMATION,
    )
    output = QByteArray()
    buffer = QBuffer(output)
    if not buffer.open(QIODEVICE_WRITE_ONLY):
        return None
    try:
        if not fallback.save(buffer, "PNG"):
            return None
    finally:
        buffer.close()
    return bytes(output)


def _normalized_overview_url(overview_url):
    parsed_url = urllib.parse.urlsplit(overview_url)
    if (
        parsed_url.hostname == SUPABASE_STORAGE_HOST
        and parsed_url.path.startswith(SUPABASE_MAPS_PATH)
    ):
        return overview_url.replace(
            "/{z}/{x}/{y}",
            "/{z}/{y}/{x}",
            1,
        )
    return overview_url


def _is_allowed_remote_url(url):
    try:
        parsed_url = urllib.parse.urlsplit(str(url or "").strip())
    except (TypeError, ValueError):
        return False
    return (
        parsed_url.scheme.casefold() in ALLOWED_REMOTE_SCHEMES
        and bool(parsed_url.hostname)
    )


def _tile_template_token(tile_template, cache_version):
    token_value = (
        tile_template
        if cache_version is None
        else f"{cache_version}\n{tile_template}"
    )
    return (
        base64.urlsafe_b64encode(token_value.encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )


def _tile_cache_path(token, z, x, y):
    cache_dir = remote_cache_dir()
    if cache_dir is None:
        return None
    return cache_dir / "tiles" / token / str(z) / str(x) / f"{y}.png"


def _tile_missing_cache_path(token, z, x, y):
    cache_dir = remote_cache_dir()
    if cache_dir is None:
        return None
    return cache_dir / "tiles_missing" / token / str(z) / str(x) / f"{y}.missing"


class _TileLRUCache:
    """Thread-safe in-memory LRU cache for tile content."""

    def __init__(self, max_items=LRU_MAX_ITEMS):
        self._data = collections.OrderedDict()
        self._lock = threading.Lock()
        self._max_items = max_items

    def get(self, key):
        with self._lock:
            value = self._data.get(key)
            if value is not None:
                self._data.move_to_end(key)
            return value

    def put(self, key, value):
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                self._data[key] = value
            else:
                self._data[key] = value
                while len(self._data) > self._max_items:
                    self._data.popitem(last=False)


class OldMapsTileProxy:
    def __init__(self, port=DEFAULT_PORT):
        self.port = port
        self.server = None
        self.thread = None

    @property
    def is_running(self):
        return self.server is not None

    @property
    def base_url(self):
        if self.server is None:
            return None
        host, port = self.server.server_address
        return f"http://{host}:{port}/oldmaps"

    def start(self):
        if self.server is not None:
            return

        server = None
        for port in (self.port, 0):
            try:
                server = _OldMapsProxyServer(("127.0.0.1", port), _OldMapsProxyHandler)
                break
            except OSError:
                if port == 0:
                    raise

        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, name="OldMapsTileProxy", daemon=True)
        self.thread.start()

    def stop(self):
        if self.server is None:
            return

        self.server.shutdown()
        self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=2)

        self.server = None
        self.thread = None

    def url_for(self, tile_template, bounds=None):
        tile_template = str(tile_template or "").strip()
        if not _is_allowed_remote_url(tile_template):
            raise ValueError("OldMaps tile proxy only accepts HTTP(S) URLs")

        if self.server is None:
            self.start()

        token = _tile_template_token(
            tile_template,
            TILE_PROXY_CACHE_VERSION,
        )
        if self.server is not None:
            self.server.register_template(token, tile_template)
            if bounds:
                self.server.register_bounds(token, bounds)

        return f"{self.base_url}/{token}/{{z}}/{{x}}/{{y}}.png"

    def register_existing_template(self, tile_template):
        tile_template = str(tile_template or "").strip()
        if not _is_allowed_remote_url(tile_template):
            raise ValueError("OldMaps tile proxy only accepts HTTP(S) URLs")

        if self.server is None:
            self.start()

        cache_versions = (
            TILE_PROXY_CACHE_VERSION,
        ) + LEGACY_TILE_PROXY_CACHE_VERSIONS
        for cache_version in cache_versions:
            token = _tile_template_token(tile_template, cache_version)
            self.server.register_template(token, tile_template)


class _OldMapsProxyServer(HTTPServer):
    """HTTP server with a fixed thread pool instead of unbounded thread creation."""

    daemon_threads = True
    request_queue_size = 128
    transparent_tile = TRANSPARENT_TILE
    remote_semaphore = threading.BoundedSemaphore(MAX_REMOTE_WORKERS)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_POOL_WORKERS)
        self.layer_bounds = {}
        self.layer_templates = {}
        self._bounds_lock = threading.Lock()
        self.tile_lru = _TileLRUCache(LRU_MAX_ITEMS)

    def process_request(self, request, client_address):
        self._pool.submit(self._process_request_thread, request, client_address)

    def _process_request_thread(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)

    def server_close(self):
        super().server_close()
        self._pool.shutdown(wait=False)

    def register_bounds(self, token, bounds):
        if not bounds or not isinstance(bounds, dict):
            return

        area_km2 = 0.0
        xmin = bounds.get("xmin")
        ymin = bounds.get("ymin")
        xmax = bounds.get("xmax")
        ymax = bounds.get("ymax")

        if xmin is not None and ymin is not None and xmax is not None and ymax is not None:
            try:
                width_km = abs(float(xmax) - float(xmin)) / 1000.0
                height_km = abs(float(ymax) - float(ymin)) / 1000.0
                area_km2 = width_km * height_km * 0.656
            except (ValueError, TypeError):
                area_km2 = 0.0
        elif bounds.get("tile_count") and bounds.get("zoom"):
            try:
                tc = int(bounds.get("tile_count"))
                z = int(bounds.get("zoom"))
                tile_size_km = (40075.016 / (2 ** z)) * 0.656
                area_km2 = tc * (tile_size_km ** 2)
            except (ValueError, TypeError):
                area_km2 = 0.0

        min_allowed_z = 0
        if area_km2 >= 50000:
            min_allowed_z = 11
        elif area_km2 >= 10000:
            min_allowed_z = 10

        bounds_copy = dict(bounds)
        bounds_copy["min_allowed_z"] = min_allowed_z
        bounds_copy["area_km2"] = area_km2

        with self._bounds_lock:
            self.layer_bounds[token] = bounds_copy

    def register_template(self, token, tile_template):
        if not _is_allowed_remote_url(tile_template):
            raise ValueError("OldMaps tile proxy only accepts HTTP(S) URLs")
        with self._bounds_lock:
            self.layer_templates[token] = tile_template

    def registered_template(self, token):
        with self._bounds_lock:
            return self.layer_templates.get(token)

    def _overview_config(self, bounds):
        if not LOAD_SERVER_OVERVIEW_TILES or not isinstance(bounds, dict):
            return None

        overview_url = _normalized_overview_url(
            str(bounds.get("overview_tile_url") or "").strip()
        )
        try:
            overview_max_z = int(float(bounds.get("overview_max_zoom")))
        except (TypeError, ValueError):
            return None

        if (
            not _is_allowed_remote_url(overview_url)
            or overview_max_z < PROXY_MIN_TILE_ZOOM
        ):
            return None
        return overview_url, overview_max_z

    def mark_overview_failed(self, token, cooldown_seconds=300):
        with self._bounds_lock:
            bounds = self.layer_bounds.get(token)
            if bounds and isinstance(bounds, dict):
                bounds["overview_disabled_until"] = (
                    time.time() + cooldown_seconds
                )

    def _bounds_for_token(self, token):
        with self._bounds_lock:
            return self.layer_bounds.get(token)

    def overview_fallback_candidates(self, token, z, x, y):
        bounds = self._bounds_for_token(token)
        overview_config = self._overview_config(bounds)
        if overview_config is None:
            return []

        try:
            disabled_until = float(
                bounds.get("overview_disabled_until") or 0
            )
            target_z = int(z)
            target_x = int(x)
            target_y = int(y)
        except (AttributeError, TypeError, ValueError):
            return []

        if time.time() < disabled_until:
            return []

        overview_url, overview_max_z = overview_config
        first_ancestor_z = min(target_z - 1, overview_max_z)
        candidates = []
        for ancestor_z in range(
            first_ancestor_z,
            PROXY_MIN_TILE_ZOOM - 1,
            -1,
        ):
            zoom_delta = target_z - ancestor_z
            ancestor_x = target_x >> zoom_delta
            ancestor_y = target_y >> zoom_delta
            ancestor_url = (
                overview_url.replace("{z}", str(ancestor_z))
                .replace("{x}", str(ancestor_x))
                .replace("{y}", str(ancestor_y))
            )
            candidates.append(
                (
                    ancestor_z,
                    ancestor_x,
                    ancestor_y,
                    zoom_delta,
                    ancestor_url,
                )
            )
        return candidates

    def _cached_tile(self, token, z, x, y):
        cache_key = (token, str(z), str(x), str(y))
        content = self.tile_lru.get(cache_key)
        if content is not None:
            return content

        cache_file = _tile_cache_path(token, z, x, y)
        if not cache_file or not cache_file.exists():
            return None

        try:
            if cache_file.stat().st_size <= 0:
                return None
            content = cache_file.read_bytes()
        except OSError:
            return None

        self.tile_lru.put(cache_key, content)
        return content

    def cached_overview_fallback(self, token, z, x, y):
        bounds = self._bounds_for_token(token)
        overview_config = self._overview_config(bounds)
        if overview_config is None:
            return None

        try:
            target_z = int(z)
            target_x = int(x)
            target_y = int(y)
        except (TypeError, ValueError):
            return None

        overview_max_z = overview_config[1]
        first_ancestor_z = min(target_z - 1, overview_max_z)
        for ancestor_z in range(
            first_ancestor_z,
            PROXY_MIN_TILE_ZOOM - 1,
            -1,
        ):
            zoom_delta = target_z - ancestor_z
            ancestor_x = target_x >> zoom_delta
            ancestor_y = target_y >> zoom_delta
            content = self._cached_tile(
                token,
                ancestor_z,
                ancestor_x,
                ancestor_y,
            )
            if content is None:
                continue

            fallback = _crop_ancestor_tile(
                content,
                zoom_delta,
                target_x,
                target_y,
            )
            if fallback is not None:
                return fallback
        return None

    def can_fallback_for_missing_tile(self, token, z):
        bounds = self._bounds_for_token(token)
        overview_config = self._overview_config(bounds)
        if overview_config is None:
            return False

        try:
            target_z = int(z)
        except (TypeError, ValueError):
            return False

        if target_z <= overview_config[1]:
            return True

        try:
            source_min_z = int(float(bounds.get("zoom")))
        except (AttributeError, TypeError, ValueError):
            return False
        return target_z < source_min_z

    def get_tile_url(self, token, z, x, y, default_remote_url):
        bounds = self._bounds_for_token(token)

        overview_config = self._overview_config(bounds)
        if overview_config is not None:
            try:
                disabled_until = float(
                    bounds.get("overview_disabled_until") or 0
                )
            except (AttributeError, TypeError, ValueError):
                disabled_until = 0
            if time.time() < disabled_until:
                return default_remote_url

            overview_url, overview_max_z = overview_config
            try:
                z_val = int(z)
                if z_val <= overview_max_z:
                    return overview_url.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))
            except (TypeError, ValueError):
                return default_remote_url

        return default_remote_url

    def is_zoom_blocked(self, token, z):
        try:
            z_val = int(z)
        except (TypeError, ValueError):
            return True

        min_zoom = None
        if BLOCK_PROXY_TILES_BELOW_MIN_ZOOM:
            min_zoom = PROXY_MIN_TILE_ZOOM

        bounds = self._bounds_for_token(token)

        if bounds and isinstance(bounds, dict):
            overview_config = self._overview_config(bounds)
            if overview_config is not None and z_val <= overview_config[1]:
                return min_zoom is not None and z_val < min_zoom

            try:
                bounds_min_zoom = int(bounds.get("min_allowed_z") or 0)
                if bounds_min_zoom > 0:
                    min_zoom = max(min_zoom or 0, bounds_min_zoom)
            except (TypeError, ValueError):
                pass

        return min_zoom is not None and z_val < min_zoom

    def is_tile_in_bounds(self, token, z, x, y):
        bounds = self._bounds_for_token(token)

        if not bounds or not isinstance(bounds, dict):
            return True

        try:
            ref_z = int(bounds.get("zoom"))
            tr = bounds.get("tile_range")
            if not tr or not isinstance(tr, dict):
                return True

            ref_x_min, ref_x_max = int(tr["x_min"]), int(tr["x_max"])
            ref_y_min, ref_y_max = int(tr["y_min"]), int(tr["y_max"])
            z_val = int(z)
            x_val = int(x)
            y_val = int(y)

            if z_val <= ref_z:
                shift = ref_z - z_val
                x_min_z = ref_x_min >> shift
                x_max_z = ref_x_max >> shift
                y_min_z = ref_y_min >> shift
                y_max_z = ref_y_max >> shift
            else:
                shift = z_val - ref_z
                x_min_z = ref_x_min << shift
                x_max_z = (ref_x_max << shift) | ((1 << shift) - 1)
                y_min_z = ref_y_min << shift
                y_max_z = (ref_y_max << shift) | ((1 << shift) - 1)

            return (x_min_z <= x_val <= x_max_z) and (y_min_z <= y_val <= y_max_z)
        except Exception:
            return True


class _OldMapsProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        remote_info = self._parse_tile_path()
        if not remote_info:
            self._send_empty_tile("invalid proxy request")
            return

        token, z, x, y, remote_url = remote_info
        lru_key = (token, z, x, y)

        # 1. Zoom guard: avoid slow lower-zoom remote/proxy requests.
        if self.server.is_zoom_blocked(token, z):
            self._send_empty_tile("below proxy min zoom", remote_url)
            return

        # 2. Bounding-box filtering
        if not self.server.is_tile_in_bounds(token, z, x, y):
            self._send_empty_tile("out of bounds", remote_url)
            return

        # 3. In-memory LRU cache (fastest path, ~0.01 ms)
        lru_content = self.server.tile_lru.get(lru_key)
        if lru_content is not None:
            if self._send_fallback_for_blank_tile(
                token,
                z,
                x,
                y,
                lru_content,
                "blank LRU tile",
                remote_url,
            ):
                return
            _debug_log(f"LRU HIT {remote_url} ({len(lru_content)} bytes)")
            self._send_tile(lru_content, SUCCESS_CACHE_SECONDS)
            return

        # 4. Local disk tile cache (fast path, ~1-5 ms)
        cache_file = _tile_cache_path(token, z, x, y)
        if cache_file and cache_file.exists() and cache_file.stat().st_size > 0:
            try:
                content = cache_file.read_bytes()
                self.server.tile_lru.put(lru_key, content)
                if self._send_fallback_for_blank_tile(
                    token,
                    z,
                    x,
                    y,
                    content,
                    "blank disk tile",
                    remote_url,
                ):
                    return
                _debug_log(f"CACHE HIT {remote_url} ({len(content)} bytes)")
                self._send_tile(content, SUCCESS_CACHE_SECONDS)
                return
            except OSError:
                pass

        # 5. Negative caching check (with 5-minute TTL expiration)
        missing_file = _tile_missing_cache_path(token, z, x, y)
        if missing_file and missing_file.exists():
            try:
                st = missing_file.stat()
                if (time.time() - st.st_mtime) < MISSING_CACHE_TTL_SECONDS:
                    if self._send_cached_overview_fallback(
                        token,
                        z,
                        x,
                        y,
                        "cached missing",
                        remote_url,
                    ):
                        return
                    self._send_empty_tile("cached missing", remote_url)
                    return
                else:
                    missing_file.unlink(missing_ok=True)
            except OSError:
                pass

        # 6. Remote fetch (optionally uses Supabase overview_tile_url for lower zooms)
        fetch_url = self.server.get_tile_url(token, z, x, y, remote_url)
        is_overview = (fetch_url != remote_url)

        if not self.server.remote_semaphore.acquire(timeout=REMOTE_WORKER_WAIT_SECONDS):
            if self._send_cached_overview_fallback(
                token,
                z,
                x,
                y,
                "proxy busy",
                remote_url,
            ):
                return
            self._send_temporary_error("proxy busy", remote_url)
            return

        try:
            try:
                request = self._make_request(fetch_url)
                content, content_type, status = self._fetch_remote_tile(request, fetch_url)
            except Exception as exc:
                if is_overview:
                    _debug_log(
                        "OVERVIEW FAIL "
                        f"({type(exc).__name__}: {exc}), falling back to "
                        f"direct tile_url: {remote_url}"
                    )
                    if not (
                        isinstance(exc, urllib.error.HTTPError)
                        and exc.code in MISSING_TILE_HTTP_CODES
                    ):
                        self.server.mark_overview_failed(token)
                    fetch_url = remote_url
                    request = self._make_request(fetch_url)
                    content, content_type, status = self._fetch_remote_tile(request, fetch_url)
                else:
                    raise
        except urllib.error.HTTPError as exc:
            can_fallback = self.server.can_fallback_for_missing_tile(token, z)
            is_missing_tile = exc.code == 404 or (
                exc.code in (400, 403) and can_fallback
            )
            if is_missing_tile and missing_file:
                try:
                    missing_file.parent.mkdir(parents=True, exist_ok=True)
                    missing_file.touch()
                except OSError:
                    pass
            if (
                exc.code not in (403, 404)
                or can_fallback
            ) and self._send_cached_overview_fallback(
                token,
                z,
                x,
                y,
                f"HTTP {exc.code}",
                remote_url,
                fetch_remote=True,
            ):
                return

            if is_missing_tile:
                self._send_empty_tile(f"HTTP {exc.code}", remote_url)
            else:
                self._send_temporary_error(f"HTTP {exc.code}", remote_url)
            return
        except Exception as exc:
            if self._send_cached_overview_fallback(
                token,
                z,
                x,
                y,
                type(exc).__name__,
                remote_url,
                fetch_remote=True,
            ):
                return
            self._send_temporary_error(f"{type(exc).__name__}: {exc}", remote_url)
            return
        finally:
            self.server.remote_semaphore.release()

        if self._send_fallback_for_blank_tile(
            token,
            z,
            x,
            y,
            content,
            "blank upstream tile",
            remote_url,
        ):
            return

        # Save to disk cache
        if cache_file and content:
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                temp_file = cache_file.with_name(f"{cache_file.name}.tmp")
                temp_file.write_bytes(content)
                temp_file.replace(cache_file)
            except OSError:
                pass

        # Save to LRU cache
        if content:
            self.server.tile_lru.put(lru_key, content)

        _debug_log(f"OK HTTP {status} {remote_url} ({len(content)} bytes, {content_type})")
        self._send_tile(content, SUCCESS_CACHE_SECONDS, content_type)

    def _make_request(self, url):
        if not _is_allowed_remote_url(url):
            raise ValueError("OldMaps tile proxy only accepts HTTP(S) URLs")
        return urllib.request.Request(
            url,
            headers={
                "Referer": REFERER,
                "User-Agent": USER_AGENT,
                "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
            },
        )

    def _fetch_remote_tile(self, request, remote_url):
        timeout = REMOTE_CONNECT_TIMEOUT + REMOTE_READ_TIMEOUT
        last_error = None
        for attempt in range(RETRY_COUNT + 1):
            try:
                with urllib.request.urlopen(  # nosec B310
                    request,
                    timeout=timeout,
                ) as response:
                    content = response.read()
                    content_type = response.headers.get("Content-Type") or "image/png"
                    status = getattr(response, "status", 200)
                    return content, content_type, status
            except urllib.error.HTTPError:
                raise
            except Exception as exc:
                last_error = exc
                _debug_log(
                    "REMOTE retry "
                    f"{attempt + 1}/{RETRY_COUNT + 1} failed: "
                    f"{type(exc).__name__}: {exc}: {remote_url}"
                )

        raise last_error or RuntimeError("remote tile request failed")

    def _send_fallback_for_blank_tile(
        self,
        token,
        z,
        x,
        y,
        content,
        reason,
        remote_url,
    ):
        if (
            not self.server.can_fallback_for_missing_tile(token, z)
            or not _fully_transparent_tile(content)
        ):
            return False
        return self._send_cached_overview_fallback(
            token,
            z,
            x,
            y,
            reason,
            remote_url,
        )

    def _send_cached_overview_fallback(
        self,
        token,
        z,
        x,
        y,
        reason,
        remote_url,
        fetch_remote=False,
    ):
        content = self.server.cached_overview_fallback(token, z, x, y)
        if content is None and fetch_remote:
            content = self._fetch_remote_overview_fallback(token, z, x, y)
        if content is None:
            return False

        _debug_log(f"FALLBACK {reason}: {remote_url}")
        self._send_temporary_tile(content)
        return True

    def _fetch_remote_overview_fallback(self, token, z, x, y):
        for (
            ancestor_z,
            ancestor_x,
            ancestor_y,
            zoom_delta,
            ancestor_url,
        ) in self.server.overview_fallback_candidates(token, z, x, y):
            content = self.server._cached_tile(
                token,
                ancestor_z,
                ancestor_x,
                ancestor_y,
            )
            if content is None:
                try:
                    request = self._make_request(ancestor_url)
                    content, _content_type, _status = self._fetch_remote_tile(
                        request,
                        ancestor_url,
                    )
                except Exception as exc:
                    _debug_log(
                        "OVERVIEW FALLBACK FAIL "
                        f"({type(exc).__name__}: {exc}): {ancestor_url}"
                    )
                    continue

                cache_file = _tile_cache_path(
                    token,
                    ancestor_z,
                    ancestor_x,
                    ancestor_y,
                )
                if cache_file and content:
                    try:
                        cache_file.parent.mkdir(parents=True, exist_ok=True)
                        temp_file = cache_file.with_name(
                            f"{cache_file.name}.tmp"
                        )
                        temp_file.write_bytes(content)
                        temp_file.replace(cache_file)
                    except OSError:
                        pass
                if content:
                    self.server.tile_lru.put(
                        (
                            token,
                            str(ancestor_z),
                            str(ancestor_x),
                            str(ancestor_y),
                        ),
                        content,
                    )

            fallback = _crop_ancestor_tile(
                content,
                zoom_delta,
                x,
                y,
            )
            if fallback is not None and not _fully_transparent_tile(fallback):
                return fallback
        return None

    def _parse_tile_path(self):
        parsed = urllib.parse.urlsplit(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) != 5 or parts[0] != "oldmaps":
            return None

        token, z, x, y_file = parts[1], parts[2], parts[3], parts[4]
        y = y_file.split(".", 1)[0]
        template = self.server.registered_template(token)
        if template is None:
            return None

        remote_url = template.replace("{z}", z).replace("{x}", x).replace("{y}", y)
        if not _is_allowed_remote_url(remote_url):
            return None
        return token, z, x, y, remote_url

    def _send_tile(self, content, max_age, content_type="image/png"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", f"public, max-age={max_age}")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _send_empty_tile(self, reason=None, remote_url=None):
        if reason:
            _debug_log(f"EMPTY {reason}: {remote_url or self.path}")

        self._send_tile(self.server.transparent_tile, FALLBACK_CACHE_SECONDS)

    def _send_temporary_error(self, reason=None, remote_url=None):
        if reason:
            _debug_log(f"TEMP ERROR {reason}: {remote_url or self.path}")

        content = self.server.transparent_tile
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _send_temporary_tile(self, content):
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format, *args):
        return
