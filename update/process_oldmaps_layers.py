# -*- coding: utf-8 -*-
"""
Process map views and layer metadata for OldMaps
"""
import re
from typing import Any, List


def _parse_center_value(value: str, centers: dict[str, dict[str, float]]) -> dict[str, float] | None:
    value = value.strip()
    direct_match = re.match(
        r"\[\s*([\d\.-]+)\s*,\s*([\d\.-]+)\s*\]",
        value,
    )
    if direct_match:
        return {
            "lat": float(direct_match.group(1)),
            "lng": float(direct_match.group(2)),
        }

    return centers.get(value)


def extract_map_view(page_url: str, scripts: List[Any]) -> dict[str, Any] | None:
    for script in scripts:
        content = getattr(script, "content", "")
        m = re.search(
            r"setView\s*\(\s*\[\s*([\d\.-]+)\s*,\s*([\d\.-]+)\s*\]\s*,\s*(\d+)\s*\)",
            content,
        )
        if m:
            return {
                "center": {"lat": float(m.group(1)), "lng": float(m.group(2))},
                "zoom": int(m.group(3)),
            }

        centers = {}
        for center_match in re.finditer(
            r"(?:var|let|const)\s+([A-Za-z_$][\w$]*)\s*=\s*"
            r"\[\s*([\d\.-]+)\s*,\s*([\d\.-]+)\s*\]",
            content,
        ):
            centers[center_match.group(1)] = {
                "lat": float(center_match.group(2)),
                "lng": float(center_match.group(3)),
            }

        for map_match in re.finditer(
            r"L\.map\s*\([^;]+?\{(?P<options>.*?)\}\s*\)",
            content,
            flags=re.DOTALL,
        ):
            options = map_match.group("options")
            center_match = re.search(
                r"center\s*:\s*(?P<center>\[[^\]]+\]|[A-Za-z_$][\w$]*)",
                options,
            )
            zoom_match = re.search(r"zoom\s*:\s*(\d+)", options)
            if not center_match or not zoom_match:
                continue
            center = _parse_center_value(center_match.group("center"), centers)
            if center:
                return {
                    "center": center,
                    "zoom": int(zoom_match.group(1)),
                    "center_variable": center_match.group("center").strip(),
                }

        m2 = re.search(
            r"center\s*:\s*\[\s*([\d\.-]+)\s*,\s*([\d\.-]+)\s*\]",
            content,
        )
        z2 = re.search(r"zoom\s*:\s*(\d+)", content)
        if m2 and z2:
            return {
                "center": {"lat": float(m2.group(1)), "lng": float(m2.group(2))},
                "zoom": int(z2.group(1)),
            }
    return None
