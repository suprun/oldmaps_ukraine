# -*- coding: utf-8 -*-
"""
Extract Leaflet layer definitions and clean layer labels from oldmaps location pages
"""
import re
import urllib.request
from typing import Any

JS_STRING_RE = r"(['\"])((?:\\.|(?!\1).)*?)\1"
BASE_LAYER_URL_MARKERS = (
    "google.com",
    "openstreetmap.org",
    "opentopomap.org",
    "arcgisonline.com",
    "openaerialmap.org",
    "cartodb",
    "mapbox",
)


class ScriptBlock:
    def __init__(self, content: str, source: str):
        self.content = content
        self.source = source


def read_url_or_file(url_or_path: str, timeout: float = 15.0) -> tuple[str, str]:
    if url_or_path.startswith("http://") or url_or_path.startswith("https://"):
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        req = urllib.request.Request(url_or_path, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content = resp.read().decode("utf-8", errors="ignore")
        return url_or_path, content
    else:
        with open(url_or_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        return url_or_path, content


def extract_script_blocks(
    html: str, page_url: str, inline_only: bool = True
) -> list[ScriptBlock]:
    scripts = []
    pattern = re.compile(r"<script[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
    for match in pattern.finditer(html):
        content = match.group(1).strip()
        if content:
            scripts.append(ScriptBlock(content, page_url))
    return scripts


def clean_label_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    # Remove link text like "(постійне посилання)", "(детальніше)", "(інфо)"
    text = re.sub(r"\(\s*<a[^>]*>.*?</a>\s*\)", "", raw_html, flags=re.IGNORECASE)
    # Remove HTML tags
    text = re.sub(r"<[^>]+>", "", text)
    # Unescape common HTML entities
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    # Clean leading arrows, brackets, bullets
    text = re.sub(r"^[\s>»•\-–]+", "", text)
    # Clean excess spaces
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _unescape_js_string(value: str) -> str:
    if "\\" not in value:
        return value

    result = []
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


def _extract_js_string_property(options: str, property_name: str) -> str:
    pattern = re.compile(
        rf"\b{re.escape(property_name)}\s*:\s*{JS_STRING_RE}",
        re.DOTALL,
    )
    match = pattern.search(options)
    if not match:
        return ""
    return _unescape_js_string(match.group(2))


def _is_base_layer_url(tile_url: str) -> bool:
    lower_url = tile_url.lower()
    return any(marker in lower_url for marker in BASE_LAYER_URL_MARKERS)


def extract_layers_from_page(page_url: str) -> list[dict[str, Any]]:
    url, html = read_url_or_file(page_url)

    # 1. Parse L.tileLayer declarations
    tile_layer_pattern = re.compile(
        r"var\s+([a-zA-Z0-9_]+)\s*=\s*L\.tileLayer\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*(\{.*?\})\s*\);",
        re.DOTALL,
    )

    tile_layers: dict[str, dict[str, Any]] = {}
    for m in tile_layer_pattern.finditer(html):
        var_name = m.group(1)
        tile_url = m.group(2)
        opts_str = m.group(3)

        # Skip standard base layers like Google, OSM, OpenTopoMap, ESRI, OAM.
        if _is_base_layer_url(tile_url):
            continue

        year_match = re.search(r"year\s*:\s*(\d+)", opts_str)
        year = int(year_match.group(1)) if year_match else None

        max_zoom_match = re.search(r"maxZoom\s*:\s*(\d+)", opts_str)
        max_zoom = int(max_zoom_match.group(1)) if max_zoom_match else None

        custom_max_zoom_match = re.search(r"customMaxZoom\s*:\s*(\d+)", opts_str)
        custom_max_zoom = (
            int(custom_max_zoom_match.group(1)) if custom_max_zoom_match else None
        )

        attribution = _extract_js_string_property(opts_str, "attribution")

        tile_layers[var_name] = {
            "var_name": var_name,
            "tile_url": tile_url,
            "year": year,
            "max_zoom": max_zoom,
            "custom_max_zoom": custom_max_zoom,
            "attribution": attribution,
        }

    # 2. Parse L.Control.Layers control dictionaries mapping labels -> var_name
    control_pattern = re.compile(
        r"L\.(?:Control\.)?[Ll]ayers\s*\(\s*\{([^}]+)\}", re.DOTALL
    )
    var_to_label: dict[str, dict[str, str]] = {}
    for cm in control_pattern.finditer(html):
        block = cm.group(1)
        item_pattern = re.compile(
            JS_STRING_RE + r"\s*:\s*([a-zA-Z0-9_]+)",
            re.DOTALL,
        )
        for im in item_pattern.finditer(block):
            label_html = _unescape_js_string(im.group(2)).strip()
            var_name = im.group(3).strip()
            if var_name not in var_to_label:
                clean_name = clean_label_text(label_html)
                var_to_label[var_name] = {
                    "label_html": label_html,
                    "clean_name": clean_name,
                }

    extracted_layers = []
    seen_urls = set()

    for var_name, ldata in tile_layers.items():
        t_url = ldata["tile_url"]
        if t_url in seen_urls:
            continue
        seen_urls.add(t_url)

        label_info = var_to_label.get(var_name, {})
        if label_info.get("clean_name"):
            layer_name = label_info["clean_name"]
        elif ldata.get("year"):
            layer_name = f"Карта {ldata['year']}"
        elif ldata.get("attribution"):
            layer_name = clean_label_text(ldata["attribution"])
        else:
            layer_name = "Шар"
        label_html = label_info.get("label_html") or layer_name

        extracted_layers.append(
            {
                "page_url": page_url,
                "name": layer_name,
                "label_html": label_html,
                "tile_url": t_url,
                "year": ldata["year"],
                "max_zoom": ldata["max_zoom"],
                "custom_max_zoom": ldata["custom_max_zoom"],
                "attribution": ldata["attribution"],
            }
        )

    return extracted_layers


if __name__ == "__main__":
    import sys

    test_url = sys.argv[1] if len(sys.argv) > 1 else "https://oldmaps.com.ua/bilatserkva"
    layers = extract_layers_from_page(test_url)
    print(f"Extracted {len(layers)} layers for {test_url}:")
    for l in layers:
        print(f"  - [{l['name']}] (year={l['year']}) -> {l['tile_url']}")
