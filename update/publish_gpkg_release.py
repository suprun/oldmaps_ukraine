#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Publish a versioned OldMaps GeoPackage release to Supabase.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import upload_to_supabase

DEFAULT_GPKG_PATH = REPO_ROOT / "data" / "oldmaps.gpkg"
DEFAULT_STAGING_DIR = REPO_ROOT / "upload"
DEFAULT_RAILWAY_ENV = REPO_ROOT / "RAILWAY.ENV"
DEFAULT_SUPABASE_ENV = REPO_ROOT / "SUPABASE.ENV"
DEFAULT_STORAGE_ENV = (
    DEFAULT_SUPABASE_ENV if DEFAULT_SUPABASE_ENV.exists() else DEFAULT_RAILWAY_ENV
)
DEFAULT_PUBLIC_BASE_URL = upload_to_supabase.get_public_url_base(
    upload_to_supabase.parse_env(DEFAULT_STORAGE_ENV)
)
VERSIONS_DIR_NAME = "versions"
MANIFEST_FILE_NAME = "oldmaps.json"


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def utc_timestamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace(
        "+00:00",
        "Z",
    )


def read_gpkg_metadata(gpkg_path: Path) -> dict[str, str]:
    conn = sqlite3.connect(str(gpkg_path))
    try:
        rows = conn.execute("SELECT key, value FROM metadata").fetchall()
    finally:
        conn.close()
    return {str(key): str(value) for key, value in rows}


def safe_file_version(metadata: dict[str, str]) -> str:
    file_version = str(metadata.get("file_version", "")).strip()
    if not file_version:
        raise RuntimeError("GeoPackage metadata has no file_version.")
    if not file_version.replace(".", "").replace("-", "").replace("_", "").isalnum():
        raise RuntimeError(f"Unsafe file_version: {file_version}")
    return file_version


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(
    metadata: dict[str, str],
    versioned_key: str,
    versioned_name: str,
    content_file: Path,
    public_base_url: str,
) -> dict[str, Any]:
    file_version = safe_file_version(metadata)
    public_base = public_base_url.rstrip("/")
    versioned_url = f"{public_base}/{versioned_key}"
    return {
        "schema": 1,
        "file_version": file_version,
        "version_date": metadata.get("version_date"),
        "version_sequence": metadata.get("version_sequence"),
        "updated_at": metadata.get("updated_at"),
        "published_at": utc_timestamp(),
        "metadata": {
            "total_pages": metadata.get("total_pages"),
            "total_layers": metadata.get("total_layers"),
        },
        "gpkg": {
            "key": versioned_key,
            "url": versioned_url,
            "filename": versioned_name,
            "size": content_file.stat().st_size,
            "sha256": sha256_file(content_file),
        },
    }


def prepare_release_files(args: argparse.Namespace) -> dict[str, Any]:
    metadata = read_gpkg_metadata(args.gpkg_path)
    file_version = safe_file_version(metadata)
    versions_dir = args.staging_dir / VERSIONS_DIR_NAME
    versions_dir.mkdir(parents=True, exist_ok=True)

    versioned_name = f"oldmaps_{file_version}.gpkg"
    versioned_file = versions_dir / versioned_name
    manifest_file = versions_dir / MANIFEST_FILE_NAME
    versioned_key = f"{VERSIONS_DIR_NAME}/{versioned_name}"
    manifest_key = f"{VERSIONS_DIR_NAME}/{MANIFEST_FILE_NAME}"

    if not args.dry_run:
        shutil.copy2(args.gpkg_path, versioned_file)

    content_file = versioned_file if versioned_file.exists() else args.gpkg_path

    manifest = build_manifest(
        metadata,
        versioned_key,
        versioned_name,
        content_file,
        args.public_base_url,
    )

    if not args.dry_run:
        manifest_file.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return {
        "metadata": metadata,
        "file_version": file_version,
        "versioned_file": versioned_file,
        "versioned_key": versioned_key,
        "manifest_file": manifest_file,
        "manifest_key": manifest_key,
        "manifest": manifest,
    }


def upload_release_files(release: dict[str, Any], env_path: Path) -> dict[str, bool]:
    config = upload_to_supabase.parse_env(env_path)
    if not config:
        raise RuntimeError(f"Unable to load Supabase credentials from {env_path}")

    gpkg_ok = upload_to_supabase.upload_file_s3(
        release["versioned_file"],
        release["versioned_key"],
        config,
    )
    manifest_ok = False
    if gpkg_ok:
        manifest_ok = upload_to_supabase.upload_file_s3(
            release["manifest_file"],
            release["manifest_key"],
            config,
        )

    return {
        "gpkg": gpkg_ok,
        "manifest": manifest_ok,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpkg-path", type=Path, default=DEFAULT_GPKG_PATH)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument(
        "--railway-env",
        "--storage-env",
        "--supabase-env",
        type=Path,
        default=DEFAULT_STORAGE_ENV,
        dest="storage_env",
    )
    parser.add_argument("--public-base-url", default=DEFAULT_PUBLIC_BASE_URL)
    parser.add_argument("--upload", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--report-json", type=Path)
    return parser


def main() -> int:
    configure_stdio()
    args = build_parser().parse_args()

    if not args.gpkg_path.exists():
        print(f"GeoPackage not found: {args.gpkg_path}", file=sys.stderr)
        return 1

    release = prepare_release_files(args)
    upload_summary = None
    if args.upload and not args.dry_run:
        upload_summary = upload_release_files(release, args.storage_env)

    summary = {
        "file_version": release["file_version"],
        "versioned_file": str(release["versioned_file"]),
        "versioned_key": release["versioned_key"],
        "manifest_file": str(release["manifest_file"]),
        "manifest_key": release["manifest_key"],
        "manifest": release["manifest"],
        "upload": upload_summary,
    }
    summary_json = json.dumps(summary, ensure_ascii=False, indent=2)
    print(summary_json)

    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(summary_json + "\n", encoding="utf-8")

    if upload_summary and not all(upload_summary.values()):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
