# -*- coding: utf-8 -*-
import binascii
import threading
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from qgis.core import (
    QgsApplication,
    QgsCubicRasterResampler,
    QgsMapRendererParallelJob,
    QgsMapSettings,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
)
from qgis.PyQt.QtCore import QSize
from qgis.PyQt.QtGui import QColor

from oldmaps_qgis.dock.layers import LayersMixin
from oldmaps_qgis.dock.assets import RemoteCacheMixin
from oldmaps_qgis.dock.catalog import CatalogMixin
from oldmaps_qgis.tile_proxy import OldMapsTileProxy
import oldmaps_qgis.tile_proxy as tile_proxy_module


def _png_chunk(kind, payload):
    return (
        len(payload).to_bytes(4, "big")
        + kind
        + payload
        + binascii.crc32(kind + payload).to_bytes(4, "big")
    )


def _opaque_tile():
    width = height = 256
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = (
        width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00"
    )
    row = b"\x00" + (b"\xd0\x50\x30\xff" * width)
    raw = row * height
    return (
        signature
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw))
        + _png_chunk(b"IEND", b"")
    )


OPAQUE_TILE = _opaque_tile()


class _TileHandler(BaseHTTPRequestHandler):
    requests = []

    def do_GET(self):
        self.requests.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(OPAQUE_TILE)))
        self.end_headers()
        self.wfile.write(OPAQUE_TILE)

    def log_message(self, *args):
        return


class _FallbackTileHandler(BaseHTTPRequestHandler):
    requests = []
    source_response = "error"

    def do_GET(self):
        self.requests.append(self.path)
        if self.path.startswith("/source/12/"):
            if self.source_response == "error":
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            content = tile_proxy_module.TRANSPARENT_TILE
        else:
            content = OPAQUE_TILE

        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        return


class _MissingOverviewTileHandler(BaseHTTPRequestHandler):
    requests = []

    def do_GET(self):
        self.requests.append(self.path)
        if self.path in (
            "/overview/11/2/4.png",
            "/source/11/2/4.png",
        ):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(OPAQUE_TILE)))
        self.end_headers()
        self.wfile.write(OPAQUE_TILE)

    def log_message(self, *args):
        return


class _Canvas:
    def __init__(self):
        self.refresh_count = 0

    def refresh(self):
        self.refresh_count += 1


class _Iface:
    def __init__(self):
        self.canvas = _Canvas()

    def mapCanvas(self):
        return self.canvas


class _ProxyStub:
    def url_for(self, tile_url, bounds=None):
        return "http://127.0.0.1:48731/oldmaps/token/{z}/{x}/{y}.png"


class _LayersHarness(LayersMixin):
    def __init__(self):
        self.iface = _Iface()
        self.tile_proxy = _ProxyStub()
        self.pages = []


class _RemoteAssetHarness(RemoteCacheMixin, CatalogMixin):
    def __init__(self, cache_dir):
        self.cache_dir = Path(cache_dir)
        self._asset_manifest = {"files": {}}

    def _remote_cache_dir(self):
        return self.cache_dir

    def _write_cache_manifest(self):
        return


class _FakeRenderer:
    def __init__(self, opacity):
        self._opacity = opacity

    def opacity(self):
        return self._opacity

    def setOpacity(self, opacity):
        self._opacity = opacity


class _FakeResampleFilter:
    def zoomedOutResampler(self):
        return None


class _FakeServerProperties:
    def __init__(self):
        self._attribution = "Attribution"
        self._attribution_url = "https://example.test/attribution"

    def attribution(self):
        return self._attribution

    def attributionUrl(self):
        return self._attribution_url

    def setAttribution(self, value):
        self._attribution = value

    def setAttributionUrl(self, value):
        self._attribution_url = value


class _FailingLayer:
    def __init__(self):
        self._source = "valid-source"
        self._valid = True
        self._name = "Rollback layer"
        self._properties = {"oldmaps:test": "preserved"}
        self._renderer = _FakeRenderer(0.42)
        self._server_properties = _FakeServerProperties()

    def source(self):
        return self._source

    def providerType(self):
        return "wms"

    def name(self):
        return self._name

    def setName(self, value):
        self._name = value

    def renderer(self):
        return self._renderer

    def resampleFilter(self):
        return _FakeResampleFilter()

    def serverProperties(self):
        return self._server_properties

    def customPropertyKeys(self):
        return list(self._properties)

    def customProperty(self, key):
        return self._properties.get(key)

    def setCustomProperty(self, key, value):
        self._properties[key] = value

    def removeCustomProperty(self, key):
        self._properties.pop(key, None)

    def setDataSource(self, source, name, provider, options, load_default_style):
        self._source = source
        self._valid = source != "invalid-source"
        self._name = name
        self._properties = {}
        self._renderer.setOpacity(1.0)

    def isValid(self):
        return self._valid


class ZoomBehaviorTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls._owns_qgis = QgsApplication.instance() is None
        if cls._owns_qgis:
            cls._qgis = QgsApplication([], False)
            cls._qgis.initQgis()

    @classmethod
    def tearDownClass(cls):
        QgsProject.instance().clear()
        if cls._owns_qgis:
            cls._qgis.exitQgis()

    def setUp(self):
        QgsProject.instance().clear()
        self.layers = _LayersHarness()

    def test_min_zoom_uses_only_complete_overview_metadata(self):
        self.assertEqual(
            self.layers._layer_min_zoom(
                {
                    "bounds": {
                        "zoom": 13,
                        "overview_tile_url": "https://overview/{z}/{x}/{y}.png",
                        "overview_max_zoom": 11,
                    }
                }
            ),
            8,
        )
        self.assertEqual(
            self.layers._layer_min_zoom(
                {"bounds": {"zoom": 13, "overview_tile_url": "https://overview"}}
            ),
            13,
        )
        self.assertEqual(
            self.layers._layer_min_zoom(
                {"bounds": {"zoom": 13, "overview_max_zoom": 11}}
            ),
            13,
        )
        self.assertEqual(
            self.layers._layer_min_zoom(
                {"custom_min_zoom": 10, "bounds": {"zoom": 13}}
            ),
            10,
        )
        self.assertEqual(
            self.layers._layer_min_zoom(
                {
                    "tile_url": (
                        "https://s.oldmaps.dp.ua/maps/test/"
                        "Z{z}/{y}/{x}.png"
                    ),
                    "max_zoom": 17,
                }
            ),
            13,
        )
        self.assertEqual(
            self.layers._layer_min_zoom(
                {
                    "tile_url": "https://tiles.example.test/{z}/{x}/{y}.png",
                    "max_zoom": 17,
                }
            ),
            8,
        )

    def test_downloaded_gpkg_keeps_gpkg_suffix_during_validation(self):
        local_gpkg = (
            Path(__file__).resolve().parents[1]
            / "oldmaps_qgis"
            / "data"
            / "oldmaps.gpkg"
        )
        with TemporaryDirectory() as cache_dir:
            harness = _RemoteAssetHarness(cache_dir)
            installed = harness._install_remote_asset(
                {
                    "key": "data/oldmaps.gpkg",
                    "type": "gpkg",
                },
                {
                    "url": "https://example.test/oldmaps.gpkg",
                    "version_key": "test-version",
                },
                local_gpkg.read_bytes(),
            )

            self.assertTrue(installed)
            self.assertTrue(
                (Path(cache_dir) / "data" / "oldmaps.gpkg").exists()
            )
            self.assertFalse(
                (Path(cache_dir) / "data" / "oldmaps.download.gpkg").exists()
            )

    def test_tile_range_is_converted_to_precise_web_mercator_extent(self):
        extent = self.layers._layer_bounds_extent(
            {
                "bounds": {
                    "zoom": 13,
                    "tile_range": {
                        "x_min": 4775,
                        "x_max": 4784,
                        "y_min": 2780,
                        "y_max": 2789,
                    },
                }
            }
        )
        self.assertIsNotNone(extent)
        self.assertAlmostEqual(extent.xMinimum(), 3321647.501161, places=3)
        self.assertAlmostEqual(extent.yMinimum(), 6388912.572188, places=3)
        self.assertAlmostEqual(extent.xMaximum(), 3370567.199263, places=3)
        self.assertAlmostEqual(extent.yMaximum(), 6437832.270291, places=3)

    def test_large_overview_bypasses_area_zoom_guard(self):
        proxy = OldMapsTileProxy(port=0)
        proxy.start()
        try:
            template = "https://origin/{z}/{x}/{y}.png"
            proxy.url_for(
                template,
                bounds={
                    "xmin": 0,
                    "ymin": 0,
                    "xmax": 500000,
                    "ymax": 500000,
                    "zoom": 13,
                    "tile_range": {
                        "x_min": 4096,
                        "x_max": 4196,
                        "y_min": 4096,
                        "y_max": 4196,
                    },
                    "overview_tile_url": "https://overview/{z}/{x}/{y}.png",
                    "overview_max_zoom": 11,
                },
            )
            token = next(iter(proxy.server.layer_bounds))
            self.assertTrue(proxy.server.is_zoom_blocked(token, 7))
            self.assertFalse(proxy.server.is_zoom_blocked(token, 8))
            self.assertFalse(proxy.server.is_zoom_blocked(token, 11))
            self.assertEqual(
                proxy.server.get_tile_url(token, 8, 1, 2, template),
                "https://overview/8/1/2.png",
            )
            self.assertEqual(
                proxy.server.get_tile_url(token, 12, 1, 2, template),
                template,
            )
            proxy.server.mark_overview_failed(token, cooldown_seconds=60)
            self.assertEqual(
                proxy.server.get_tile_url(token, 8, 1, 2, template),
                template,
            )

            supabase_template = "https://origin/supabase/{z}/{x}/{y}.png"
            proxy.url_for(
                supabase_template,
                bounds={
                    "zoom": 15,
                    "tile_range": {
                        "x_min": 18532,
                        "x_max": 18734,
                        "y_min": 11049,
                        "y_max": 11334,
                    },
                    "overview_tile_url": (
                        "https://aksdhgaczyemtajagiwb.supabase.co/"
                        "storage/v1/object/public/oldmaps/maps/fonmig/"
                        "{z}/{x}/{y}.png"
                    ),
                    "overview_max_zoom": 11,
                },
            )
            supabase_token = next(
                key
                for key in proxy.server.layer_bounds
                if key not in (token,)
            )
            self.assertEqual(
                proxy.server.get_tile_url(
                    supabase_token,
                    8,
                    145,
                    87,
                    supabase_template,
                ),
                (
                    "https://aksdhgaczyemtajagiwb.supabase.co/"
                    "storage/v1/object/public/oldmaps/maps/fonmig/"
                    "8/87/145.png"
                ),
            )

            incomplete_template = "https://origin/incomplete/{z}/{x}/{y}.png"
            proxy.url_for(
                incomplete_template,
                bounds={
                    "xmin": 0,
                    "ymin": 0,
                    "xmax": 500000,
                    "ymax": 500000,
                    "zoom": 13,
                    "overview_tile_url": "https://overview/{z}/{x}/{y}.png",
                },
            )
            incomplete_token = next(
                key
                for key, value in proxy.server.layer_bounds.items()
                if value.get("overview_max_zoom") is None
            )
            self.assertTrue(proxy.server.is_zoom_blocked(incomplete_token, 8))
            self.assertEqual(
                proxy.server.get_tile_url(
                    incomplete_token,
                    8,
                    1,
                    2,
                    incomplete_template,
                ),
                incomplete_template,
            )
        finally:
            proxy.stop()

    def test_existing_layer_migration_is_idempotent_and_preserves_state(self):
        tile_url = "https://origin/{z}/{x}/{y}.png"
        page_url = "https://oldmaps.example/location"
        layer_data = {
            "tile_url": tile_url,
            "max_zoom": 18,
            "bounds": {
                "zoom": 13,
                "tile_range": {
                    "x_min": 4775,
                    "x_max": 4784,
                    "y_min": 2780,
                    "y_max": 2789,
                },
                "overview_tile_url": "https://overview/{z}/{x}/{y}.png",
                "overview_max_zoom": 11,
            },
        }
        self.layers.pages = [
            {"page_url": page_url, "layers": [layer_data]}
        ]

        old_source = (
            "type=xyz&url=http://127.0.0.1:48731/oldmaps/token/"
            "{z}/{x}/{y}.png&zmin=11&zmax=18&crs=EPSG:3857"
        )
        layer = QgsRasterLayer(old_source, "Preserved name", "wms")
        self.assertTrue(layer.isValid())
        original_id = layer.id()
        layer.setCustomProperty("oldmaps:tile_url", tile_url)
        layer.setCustomProperty("oldmaps:page_url", page_url)
        layer.setCustomProperty("user:test", "preserved")
        self.layers._set_oldmaps_layer_attribution(
            layer,
            "Preserved attribution",
            "https://example.test/attribution",
        )
        layer.renderer().setOpacity(0.37)
        QgsProject.instance().addMapLayer(layer)

        self.assertEqual(
            self.layers._refresh_project_oldmaps_layers(),
            (1, 1),
        )
        self.assertIn("zmin=8", layer.source())
        self.assertEqual(layer.id(), original_id)
        self.assertEqual(layer.name(), "Preserved name")
        self.assertEqual(layer.customProperty("user:test"), "preserved")
        attribution, attribution_url = self.layers._oldmaps_layer_attribution(layer)
        self.assertEqual(attribution, "Preserved attribution")
        self.assertEqual(
            attribution_url,
            "https://example.test/attribution",
        )
        self.assertAlmostEqual(layer.renderer().opacity(), 0.37)
        self.assertIsNotNone(layer.resampleFilter().zoomedOutResampler())
        self.assertEqual(
            self.layers._refresh_project_oldmaps_layers(),
            (0, 0),
        )

    def test_existing_custom_zoomed_out_resampler_is_preserved(self):
        tile_url = "https://origin/custom/{z}/{x}/{y}.png"
        page_url = "https://oldmaps.example/custom"
        layer_data = {
            "tile_url": tile_url,
            "max_zoom": 18,
            "bounds": {
                "zoom": 13,
                "tile_range": {
                    "x_min": 4775,
                    "x_max": 4784,
                    "y_min": 2780,
                    "y_max": 2789,
                },
                "overview_tile_url": "https://overview/{z}/{x}/{y}.png",
                "overview_max_zoom": 11,
            },
        }
        self.layers.pages = [
            {"page_url": page_url, "layers": [layer_data]}
        ]
        old_source = (
            "type=xyz&url=http://127.0.0.1:48731/oldmaps/token/"
            "{z}/{x}/{y}.png&zmin=11&zmax=18&crs=EPSG:3857"
        )
        layer = QgsRasterLayer(old_source, "Custom resampler", "wms")
        layer.setCustomProperty("oldmaps:tile_url", tile_url)
        layer.setCustomProperty("oldmaps:page_url", page_url)
        layer.resampleFilter().setZoomedOutResampler(
            QgsCubicRasterResampler()
        )
        QgsProject.instance().addMapLayer(layer)

        self.assertEqual(
            self.layers._refresh_project_oldmaps_layers(),
            (1, 0),
        )
        self.assertEqual(
            layer.resampleFilter().zoomedOutResampler().type(),
            "cubic",
        )

    def test_invalid_migrated_source_is_rolled_back(self):
        layer = _FailingLayer()

        self.assertFalse(
            self.layers._replace_oldmaps_layer_source(
                layer,
                "invalid-source",
            )
        )
        self.assertTrue(layer.isValid())
        self.assertEqual(layer.source(), "valid-source")
        self.assertEqual(layer.name(), "Rollback layer")
        self.assertEqual(layer.customProperty("oldmaps:test"), "preserved")
        self.assertAlmostEqual(layer.renderer().opacity(), 0.42)
        self.assertEqual(
            layer.serverProperties().attribution(),
            "Attribution",
        )

    def test_qgis_pins_source_zoom_and_limits_requests_to_layer_extent(self):
        _TileHandler.requests = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), _TileHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            source = (
                f"type=xyz&url=http://127.0.0.1:{port}/"
                "{z}/{x}/{y}.png&zmin=13&zmax=18&crs=EPSG:3857"
            )
            layer = QgsRasterLayer(source, "Pinned", "wms")
            layer.setExtent(
                QgsRectangle(
                    3321647.501161,
                    6388912.572188,
                    3370567.199263,
                    6437832.270291,
                )
            )
            self.layers._configure_oldmaps_resampling(layer)

            world_half = 20037508.342789244
            tile_span = (world_half * 2) / (1 << 5)
            x, y = 18, 10
            view_extent = QgsRectangle(
                -world_half + x * tile_span,
                world_half - (y + 1) * tile_span,
                -world_half + (x + 1) * tile_span,
                world_half - y * tile_span,
            )
            settings = QgsMapSettings()
            settings.setLayers([layer])
            settings.setDestinationCrs(layer.crs())
            settings.setExtent(view_extent)
            settings.setOutputSize(QSize(256, 256))
            settings.setBackgroundColor(QColor(0, 0, 0, 0))

            job = QgsMapRendererParallelJob(settings)
            job.start()
            job.waitForFinished()
            image = job.renderedImage()

            self.assertGreater(len(_TileHandler.requests), 0)
            unique_requests = set(_TileHandler.requests)
            self.assertLessEqual(len(unique_requests), 144)
            self.assertLessEqual(len(_TileHandler.requests), 288)
            self.assertEqual(
                {path.split("/")[1] for path in _TileHandler.requests},
                {"13"},
            )
            requested_x = {int(path.split("/")[2]) for path in unique_requests}
            requested_y = {
                int(path.split("/")[3].split(".", 1)[0])
                for path in unique_requests
            }
            self.assertGreaterEqual(min(requested_x), 4774)
            self.assertLessEqual(max(requested_x), 4785)
            self.assertGreaterEqual(min(requested_y), 2779)
            self.assertLessEqual(max(requested_y), 2790)
            self.assertTrue(
                any(
                    image.pixelColor(px, py).alpha() > 0
                    for px in range(image.width())
                    for py in range(image.height())
                )
            )
        finally:
            server.shutdown()
            server.server_close()

    def test_qgis_pins_overview_zoom_below_z8(self):
        _TileHandler.requests = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), _TileHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            source = (
                f"type=xyz&url=http://127.0.0.1:{port}/"
                "{z}/{x}/{y}.png&zmin=8&zmax=18&crs=EPSG:3857"
            )
            layer = QgsRasterLayer(source, "Pinned overview", "wms")
            world_half = 20037508.342789244
            tile_span_z8 = (world_half * 2) / (1 << 8)
            layer.setExtent(
                QgsRectangle(
                    -world_half + 146 * tile_span_z8,
                    world_half - 86 * tile_span_z8,
                    -world_half + 150 * tile_span_z8,
                    world_half - 82 * tile_span_z8,
                )
            )
            self.layers._configure_oldmaps_resampling(layer)

            tile_span_z5 = (world_half * 2) / (1 << 5)
            view_extent = QgsRectangle(
                -world_half + 18 * tile_span_z5,
                world_half - 11 * tile_span_z5,
                -world_half + 19 * tile_span_z5,
                world_half - 10 * tile_span_z5,
            )
            settings = QgsMapSettings()
            settings.setLayers([layer])
            settings.setDestinationCrs(layer.crs())
            settings.setExtent(view_extent)
            settings.setOutputSize(QSize(256, 256))
            settings.setBackgroundColor(QColor(0, 0, 0, 0))

            job = QgsMapRendererParallelJob(settings)
            job.start()
            job.waitForFinished()
            image = job.renderedImage()

            self.assertGreater(len(_TileHandler.requests), 0)
            self.assertEqual(
                {path.split("/")[1] for path in _TileHandler.requests},
                {"8"},
            )
            self.assertTrue(
                any(
                    image.pixelColor(px, py).alpha() > 0
                    for px in range(image.width())
                    for py in range(image.height())
                )
            )
        finally:
            server.shutdown()
            server.server_close()

    def test_proxy_reuses_cached_source_tile(self):
        _TileHandler.requests = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _TileHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        proxy = OldMapsTileProxy(port=0)
        try:
            template = (
                f"http://127.0.0.1:{upstream.server_address[1]}/"
                "{z}/{x}/{y}.png"
            )
            with TemporaryDirectory() as cache_dir, patch.object(
                tile_proxy_module,
                "remote_cache_dir",
                return_value=Path(cache_dir),
            ):
                proxy_url = proxy.url_for(template)
                tile_url = (
                    proxy_url.replace("{z}", "13")
                    .replace("{x}", "4779")
                    .replace("{y}", "2784")
                )
                first = urllib.request.urlopen(tile_url, timeout=10).read()
                second = urllib.request.urlopen(tile_url, timeout=10).read()

            self.assertEqual(first, OPAQUE_TILE)
            self.assertEqual(second, OPAQUE_TILE)
            self.assertEqual(len(_TileHandler.requests), 1)
        finally:
            proxy.stop()
            upstream.shutdown()
            upstream.server_close()

    def test_proxy_rejects_non_http_tile_templates(self):
        proxy = OldMapsTileProxy(port=0)
        try:
            for tile_template in (
                "file:///tmp/{z}/{x}/{y}.png",
                "data:image/png;base64,AAAA",
                "ftp://tiles.example.test/{z}/{x}/{y}.png",
                "",
            ):
                with self.subTest(tile_template=tile_template):
                    with self.assertRaises(ValueError):
                        proxy.url_for(tile_template)
            self.assertFalse(proxy.is_running)
        finally:
            proxy.stop()

    def test_proxy_rejects_unregistered_tokens(self):
        proxy = OldMapsTileProxy(port=0)
        proxy.start()
        try:
            response = urllib.request.urlopen(
                f"{proxy.base_url}/unregistered/8/1/2.png",
                timeout=10,
            ).read()
            self.assertEqual(response, tile_proxy_module.TRANSPARENT_TILE)
        finally:
            proxy.stop()

    def test_proxy_registers_legacy_tokens_for_saved_project_layers(self):
        _TileHandler.requests = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _TileHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        proxy = OldMapsTileProxy(port=0)
        try:
            template = (
                f"http://127.0.0.1:{upstream.server_address[1]}/"
                "{z}/{x}/{y}.png"
            )
            proxy.register_existing_template(template)
            legacy_token = tile_proxy_module._tile_template_token(
                template,
                "2",
            )
            legacy_url = (
                f"{proxy.base_url}/{legacy_token}/13/4779/2784.png"
            )

            with TemporaryDirectory() as cache_dir, patch.object(
                tile_proxy_module,
                "remote_cache_dir",
                return_value=Path(cache_dir),
            ):
                response = urllib.request.urlopen(
                    legacy_url,
                    timeout=10,
                ).read()

            self.assertEqual(response, OPAQUE_TILE)
            self.assertEqual(_TileHandler.requests, ["/13/4779/2784.png"])
        finally:
            proxy.stop()
            upstream.shutdown()
            upstream.server_close()

    def test_proxy_uses_cached_overview_when_source_replaces_preview_with_blank(self):
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _FallbackTileHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        proxy = OldMapsTileProxy(port=0)
        try:
            port = upstream.server_address[1]
            source_template = (
                f"http://127.0.0.1:{port}/source/{{z}}/{{x}}/{{y}}.png"
            )
            bounds = {
                "zoom": 13,
                "tile_range": {
                    "x_min": 8,
                    "x_max": 11,
                    "y_min": 16,
                    "y_max": 19,
                },
                "overview_tile_url": (
                    f"http://127.0.0.1:{port}/overview/"
                    "{z}/{x}/{y}.png"
                ),
                "overview_max_zoom": 11,
            }

            with TemporaryDirectory() as cache_dir, patch.object(
                tile_proxy_module,
                "remote_cache_dir",
                return_value=Path(cache_dir),
            ):
                proxy_template = proxy.url_for(source_template, bounds=bounds)
                parent_url = (
                    proxy_template.replace("{z}", "11")
                    .replace("{x}", "2")
                    .replace("{y}", "4")
                )
                child_url = (
                    proxy_template.replace("{z}", "12")
                    .replace("{x}", "4")
                    .replace("{y}", "8")
                )
                parent = urllib.request.urlopen(parent_url, timeout=10).read()
                self.assertEqual(parent, OPAQUE_TILE)

                for response_type in ("error", "blank"):
                    with self.subTest(response_type=response_type):
                        _FallbackTileHandler.requests = []
                        _FallbackTileHandler.source_response = response_type
                        child = urllib.request.urlopen(child_url, timeout=10).read()
                        child_image = tile_proxy_module.QImage.fromData(child)

                        self.assertFalse(child_image.isNull())
                        self.assertGreater(
                            child_image.pixelColor(128, 128).alpha(),
                            0,
                        )
                        self.assertTrue(
                            any(
                                path.startswith("/source/12/")
                                for path in _FallbackTileHandler.requests
                            )
                        )
        finally:
            proxy.stop()
            upstream.shutdown()
            upstream.server_close()

    def test_missing_overview_tile_uses_remote_ancestor_without_disabling_layer(self):
        _MissingOverviewTileHandler.requests = []
        upstream = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            _MissingOverviewTileHandler,
        )
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        proxy = OldMapsTileProxy(port=0)
        try:
            port = upstream.server_address[1]
            source_template = (
                f"http://127.0.0.1:{port}/source/{{z}}/{{x}}/{{y}}.png"
            )
            bounds = {
                "zoom": 13,
                "tile_range": {
                    "x_min": 8,
                    "x_max": 15,
                    "y_min": 16,
                    "y_max": 19,
                },
                "overview_tile_url": (
                    f"http://127.0.0.1:{port}/overview/"
                    "{z}/{x}/{y}.png"
                ),
                "overview_max_zoom": 11,
            }

            with TemporaryDirectory() as cache_dir, patch.object(
                tile_proxy_module,
                "remote_cache_dir",
                return_value=Path(cache_dir),
            ):
                proxy_template = proxy.url_for(source_template, bounds=bounds)
                missing_url = (
                    proxy_template.replace("{z}", "11")
                    .replace("{x}", "2")
                    .replace("{y}", "4")
                )
                sibling_url = (
                    proxy_template.replace("{z}", "11")
                    .replace("{x}", "3")
                    .replace("{y}", "4")
                )

                missing_tile = urllib.request.urlopen(
                    missing_url,
                    timeout=10,
                ).read()
                sibling_tile = urllib.request.urlopen(
                    sibling_url,
                    timeout=10,
                ).read()

            missing_image = tile_proxy_module.QImage.fromData(missing_tile)
            self.assertFalse(missing_image.isNull())
            self.assertGreater(
                missing_image.pixelColor(128, 128).alpha(),
                0,
            )
            self.assertEqual(sibling_tile, OPAQUE_TILE)
            self.assertIn(
                "/overview/10/1/2.png",
                _MissingOverviewTileHandler.requests,
            )
            self.assertIn(
                "/overview/11/3/4.png",
                _MissingOverviewTileHandler.requests,
            )
        finally:
            proxy.stop()
            upstream.shutdown()
            upstream.server_close()


if __name__ == "__main__":
    main()
