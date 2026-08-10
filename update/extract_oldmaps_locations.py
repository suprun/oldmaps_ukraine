# -*- coding: utf-8 -*-
"""
Extract location pages from oldmaps.com.ua (specifically from div.locations-grid)
"""
import re
import urllib.request

SOURCE_URL = "https://oldmaps.com.ua/"
EXCLUDED_PATH_PREFIXES = ("/blog", "/instruction", "/contact", "/donate", "/about")


def extract_locations(source_url: str = SOURCE_URL) -> list[dict[str, str]]:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    req = urllib.request.Request(source_url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        html = resp.read().decode("utf-8", errors="ignore")

    grid_match = re.search(
        r'class=["\']locations-grid["\']>(.*)', html, re.DOTALL | re.IGNORECASE
    )
    grid_html = grid_match.group(1) if grid_match else html

    card_pattern = re.compile(
        r'<div\s+class=["\']([^"\']*\blocation-card\b[^"\']*)["\']>\s*'
        r'<a\s+href=["\']([^"\']+)["\']>\s*</a>\s*'
        r'<div\s+class=["\']card-text["\']>(.*?)</div>',
        re.DOTALL | re.IGNORECASE,
    )

    locations = []
    seen = set()
    for m in card_pattern.finditer(grid_html):
        card_classes, path, raw_name = m.group(1), m.group(2), m.group(3)
        class_names = {class_name.lower() for class_name in card_classes.split()}
        if "yellow" in class_names:
            continue

        name = re.sub(r"<[^>]+>", "", raw_name).strip()
        name = re.sub(r"\s+", " ", name)
        name = re.sub(r"^Перейти\s+до\s+(?:локації|перегляду)\s*:?\s*", "", name, flags=re.IGNORECASE).strip()

        if any(path.startswith(prefix) for prefix in EXCLUDED_PATH_PREFIXES):
            continue

        if not path.startswith("http"):
            full_url = "https://oldmaps.com.ua" + (
                path if path.startswith("/") else "/" + path
            )
        else:
            if not path.startswith("https://oldmaps.com.ua"):
                continue
            full_url = path

        full_url = full_url.rstrip("/")
        if full_url in seen or not name:
            continue

        seen.add(full_url)
        locations.append({"name": name, "url": full_url})

    return locations


if __name__ == "__main__":
    locs = extract_locations()
    print(f"Extracted {len(locs)} locations from locations-grid:")
    for l in locs:
        print(f"  {l['name']}: {l['url']}")
