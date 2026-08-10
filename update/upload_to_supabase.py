# -*- coding: utf-8 -*-
"""
upload_to_supabase.py

Pure Python S3 SigV4 uploader for Railway Object Storage / S3 Storage.
Uploads generated server overview tiles (generated_server_tiles/) to Railway / S3 bucket.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import os
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_RAILWAY_ENV = REPO_ROOT / "RAILWAY.ENV"
DEFAULT_SUPABASE_ENV = REPO_ROOT / "SUPABASE.ENV"
ENV_PATH = DEFAULT_SUPABASE_ENV if DEFAULT_SUPABASE_ENV.exists() else DEFAULT_RAILWAY_ENV
TILES_DIR = REPO_ROOT / "generated_server_tiles"


def parse_env(env_path: Path) -> dict[str, str]:
    config = {}
    if not env_path.exists():
        return config
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                config[k.strip()] = v.strip()
    return config


def get_public_url_base(config: dict[str, str]) -> str:
    public_url = (
        config.get("SUPABASE_PUBLIC_URL")
        or config.get("RAILWAY_PUBLIC_URL")
        or config.get("S3_PUBLIC_URL")
    )
    if public_url:
        return public_url.rstrip("/") + "/"
    endpoint = (
        config.get("SUPABASE_ENDPOINT")
        or config.get("AWS_ENDPOINT_URL_S3")
        or config.get("AWS_ENDPOINT_URL")
        or config.get("AWS_ENDPOINT")
        or config.get("RAILWAY_ENDPOINT")
        or config.get("S3_ENDPOINT")
        or ""
    )
    bucket = (
        config.get("SUPABASE_BUCKET_NAME")
        or config.get("AWS_S3_BUCKET_NAME")
        or config.get("AWS_BUCKET_NAME")
        or config.get("RAILWAY_BUCKET_NAME")
        or config.get("S3_BUCKET_NAME")
        or "oldmaps"
    )
    if "storage.supabase.co" in endpoint:
        base_host = endpoint.replace(".storage.supabase.co/storage/v1/s3", ".supabase.co")
        base_host = base_host.rstrip("/")
        return f"{base_host}/storage/v1/object/public/{bucket}/"

    if endpoint:
        endpoint_str = endpoint if "://" in endpoint else f"https://{endpoint}"
        return f"{endpoint_str.rstrip('/')}/{bucket}/"
    return f"https://oldmapsukraine-production.up.railway.app/"
    if endpoint:
        endpoint_str = endpoint if "://" in endpoint else f"https://{endpoint}"
        parsed = urllib.parse.urlsplit(endpoint_str.rstrip("/"))
        path = parsed.path.rstrip("/")
        return f"{parsed.scheme}://{parsed.netloc}{path}/{bucket.strip('/')}/"
    return "https://aksdhgaczyemtajagiwb.supabase.co/storage/v1/object/public/oldmaps/"


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _get_signature_key(
    key: str, date_stamp: str, region_name: str, service_name: str
) -> bytes:
    k_date = _sign(("AWS4" + key).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region_name)
    k_service = _sign(k_region, service_name)
    k_signing = _sign(k_service, "aws4_request")
    return k_signing


def upload_file_s3(
    file_path: Path, s3_key: str, config: dict[str, str], timeout: float = 30.0
) -> bool:
    access_key = (
        config.get("AWS_ACCESS_KEY_ID")
        or config.get("RAILWAY_ACCESS_KEY_ID")
        or config.get("S3_ACCESS_KEY_ID")
        or config.get("SUPABASE_ACCESS_KEY_ID")
        or ""
    )
    secret_key = (
        config.get("AWS_SECRET_ACCESS_KEY")
        or config.get("RAILWAY_SECRET_ACCESS_KEY")
        or config.get("S3_SECRET_ACCESS_KEY")
        or config.get("SUPABASE_SECRET_KEY_ID")
        or ""
    )
    endpoint = (
        config.get("AWS_ENDPOINT_URL_S3")
        or config.get("AWS_ENDPOINT_URL")
        or config.get("AWS_ENDPOINT")
        or config.get("RAILWAY_ENDPOINT")
        or config.get("S3_ENDPOINT")
        or config.get("SUPABASE_ENDPOINT")
        or ""
    ).rstrip("/")
    bucket = (
        config.get("AWS_S3_BUCKET_NAME")
        or config.get("AWS_BUCKET_NAME")
        or config.get("RAILWAY_BUCKET_NAME")
        or config.get("S3_BUCKET_NAME")
        or config.get("SUPABASE_BUCKET_NAME")
        or "oldmaps"
    )
    region = (
        config.get("AWS_DEFAULT_REGION")
        or config.get("AWS_REGION")
        or config.get("RAILWAY_REGION")
        or config.get("S3_REGION")
        or config.get("SUPABASE_REGION")
        or "us-east-1"
    )
    service = "s3"

    if not access_key or not secret_key or not endpoint:
        print(f"Error: Missing S3 / Railway credentials in environment configuration.")
        return False

    try:
        with open(file_path, "rb") as f:
            payload = f.read()
    except Exception as exc:
        print(f"Error reading file {file_path}: {exc}")
        return False

    payload_hash = hashlib.sha256(payload).hexdigest()

    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    endpoint_str = endpoint if "://" in endpoint else f"https://{endpoint}"
    parsed_endpoint = urllib.parse.urlsplit(endpoint_str)
    scheme = parsed_endpoint.scheme or "https"
    host = parsed_endpoint.netloc
    endpoint_path = parsed_endpoint.path.rstrip("/")

    import re

    clean_s3_key = re.sub(r"[\{\}]", "_", s3_key.lstrip("/"))
    # Encode S3 key path segments for SigV4 canonical URI
    quoted_key_segments = [
        urllib.parse.quote(seg, safe="~_-.") for seg in clean_s3_key.split("/")
    ]
    quoted_s3_key = "/".join(quoted_key_segments)

    canonical_uri = f"{endpoint_path}/{bucket}/{quoted_s3_key}"
    canonical_querystring = ""

    ext = file_path.suffix.lower()
    if ext == ".png":
        content_type = "image/png"
    elif ext in (".jpg", ".jpeg"):
        content_type = "image/jpeg"
    elif ext == ".gpkg":
        content_type = "application/geopackage+sqlite3"
    elif ext == ".json":
        content_type = "application/json"
    else:
        content_type = "application/octet-stream"

    canonical_headers = (
        f"content-type:{content_type}\n"
        f"host:{host}\n"
        f"x-amz-acl:public-read\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "content-type;host;x-amz-acl;x-amz-content-sha256;x-amz-date"

    canonical_request = (
        f"PUT\n"
        f"{canonical_uri}\n"
        f"{canonical_querystring}\n"
        f"{canonical_headers}\n"
        f"{signed_headers}\n"
        f"{payload_hash}"
    )

    algorithm = "AWS4-HMAC-SHA256"
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = (
        f"{algorithm}\n"
        f"{amz_date}\n"
        f"{credential_scope}\n"
        f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )

    signing_key = _get_signature_key(secret_key, date_stamp, region, service)
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    authorization_header = (
        f"{algorithm} Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    headers = {
        "Host": host,
        "Content-Type": content_type,
        "x-amz-acl": "public-read",
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": authorization_header,
    }

    url = f"{scheme}://{host}{canonical_uri}"
    req = urllib.request.Request(url, data=payload, headers=headers, method="PUT")

    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status in (200, 201, 204):
                    return True
        except Exception as exc:
            if attempt == 2:
                print(f"Failed to upload {clean_s3_key}: {exc}")
                return False
            import time

            time.sleep(0.5)

    return False


def upload_tiles_directory(
    tiles_dir: Path = TILES_DIR,
    env_path: Path = ENV_PATH,
    max_workers: int = 16,
) -> int:
    config = parse_env(env_path)
    if not config:
        print(f"Error: Unable to load credentials from {env_path}")
        return 1

    if not tiles_dir.exists():
        print(f"No generated tiles found in {tiles_dir}.")
        return 0

    files_to_upload = [f for f in tiles_dir.rglob("*") if f.is_file()]
    if not files_to_upload:
        print("No tile files found to upload.")
        return 0

    print(
        f"Found {len(files_to_upload)} files in {tiles_dir}. Starting upload to S3 Storage ({env_path.name})..."
    )

    success_count = 0
    fail_count = 0

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {}
        for file_path in files_to_upload:
            s3_key = str(file_path.relative_to(tiles_dir)).replace("\\", "/")
            futures[
                executor.submit(upload_file_s3, file_path, s3_key, config)
            ] = s3_key

        for idx, future in enumerate(as_completed(futures), start=1):
            s3_key = futures[future]
            ok = future.result()
            if ok:
                success_count += 1
            else:
                fail_count += 1

            if idx % 50 == 0 or idx == len(files_to_upload):
                print(
                    f"Progress: [{idx}/{len(files_to_upload)}] Uploaded: {success_count}, Failed: {fail_count}"
                )

    print(
        f"=== Upload Completed: {success_count} succeeded, {fail_count} failed ==="
    )
    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    raise SystemExit(upload_tiles_directory())

