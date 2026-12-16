#!/usr/bin/env python3
"""Save your browser's YouTube login for running Swiphie on this Mac.

Pulls the youtube.com cookies out of a local Chromium browser
(Brave, Chrome, Edge, Chromium, Arc), decrypts them with the macOS Keychain
"safe storage" password, then fetches VISITOR_DATA and DATASYNC_ID from
youtube.com so the values match the logged-in session.

Writes innertube_cookie.txt in the Swiphie folder, which Swiphie reads when run
from there. Git ignores that file; never share it, as it holds your login.

Usage:
    python3 scripts/export_yt_secrets.py [--browser brave|chrome|edge|chromium|arc]

The first run may show a macOS Keychain prompt asking to allow access to the
browser's "Safe Storage" password — click "Always Allow" to avoid repeats.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

APP_SUPPORT = Path.home() / "Library" / "Application Support"

BROWSERS = {
    "brave": (APP_SUPPORT / "BraveSoftware" / "Brave-Browser", "Brave Safe Storage"),
    "chrome": (APP_SUPPORT / "Google" / "Chrome", "Chrome Safe Storage"),
    "edge": (APP_SUPPORT / "Microsoft Edge", "Microsoft Edge Safe Storage"),
    "chromium": (APP_SUPPORT / "Chromium", "Chromium Safe Storage"),
    "arc": (APP_SUPPORT / "Arc" / "User Data", "Arc Safe Storage"),
}

# The hosts whose cookies a browser sends to YouTube Music
COOKIE_HOSTS = (".youtube.com", "music.youtube.com")
COOKIE_FILE = Path(__file__).resolve().parent.parent / "innertube_cookie.txt"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def safe_storage_password(service: str) -> str:
    result = subprocess.run(
        ["security", "find-generic-password", "-w", "-s", service],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"could not read Keychain item '{service}': {result.stderr.strip()}"
        )
    return result.stdout.strip()


def aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes | None:
    """AES-CBC decrypt via the openssl CLI (no Python crypto deps)."""
    proc = subprocess.run(
        [
            "openssl", "enc", "-d", "-aes-128-cbc", "-nopad",
            "-K", key.hex(), "-iv", iv.hex(),
        ],
        input=data,
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    out = proc.stdout
    if not out:
        return None
    pad = out[-1]
    if 1 <= pad <= 16 and out.endswith(bytes([pad]) * pad):
        out = out[:-pad]
    return out or None


def decrypt_cookie_value(encrypted: bytes, password: str, host: str) -> str | None:
    if not encrypted:
        return None
    if encrypted[:3] in (b"v10", b"v11"):
        encrypted = encrypted[3:]
    key = hashlib.pbkdf2_hmac("sha1", password.encode(), b"saltysalt", 1003, 16)
    iv = b" " * 16
    plain = aes_cbc_decrypt(key, iv, encrypted)
    if plain is None:
        return None
    # Newer Chromium prefixes plaintext with SHA256(host_key); strip it.
    for candidate in (host, host.lstrip(".")):
        digest = hashlib.sha256(candidate.encode()).digest()
        if plain.startswith(digest):
            plain = plain[len(digest):]
            break
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError:
        return None


def profile_dirs(browser_dir: Path) -> list[Path]:
    profiles = [browser_dir / "Default"]
    profiles += sorted(browser_dir.glob("Profile *"))
    return [p for p in profiles if p.is_dir()]


def cookie_db_path(profile: Path) -> Path | None:
    for rel in ("Cookies", "Network/Cookies"):
        candidate = profile / rel
        if candidate.is_file():
            return candidate
    return None


def read_cookies(db_path: Path, password: str) -> dict[tuple[str, str], str]:
    """Return {(host_key, name): value} for YouTube cookies."""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        local_db = tmpdir / "Cookies"
        shutil.copy2(db_path, local_db)
        for suffix in ("-wal", "-shm"):
            side = Path(str(db_path) + suffix)
            if side.is_file():
                shutil.copy2(side, Path(str(local_db) + suffix))
        conn = sqlite3.connect(f"file:{local_db}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT host_key, name, value, encrypted_value FROM cookies"
            ).fetchall()
        finally:
            conn.close()

    cookies: dict[tuple[str, str], str] = {}
    for host, name, plain, encrypted in rows:
        if host not in COOKIE_HOSTS:
            continue
        value = plain or ""
        if not value and encrypted:
            value = decrypt_cookie_value(encrypted, password, host) or ""
        if value:
            cookies[(host, name)] = value
    return cookies


def pick_profile(browser: str) -> tuple[str, Path, dict[tuple[str, str], str]]:
    browser_dir, service = BROWSERS[browser]
    if not browser_dir.is_dir():
        raise RuntimeError(f"{browser_dir} does not exist")

    password = safe_storage_password(service)
    best: tuple[int, str, Path, dict] | None = None
    for profile in profile_dirs(browser_dir):
        db = cookie_db_path(profile)
        if not db:
            continue
        try:
            cookies = read_cookies(db, password)
        except (sqlite3.Error, RuntimeError) as exc:
            print(f"  ! {profile.name}: {exc}", file=sys.stderr)
            continue
        if not cookies:
            continue
        score = sum(1 for (_, n) in cookies if n == "SAPISID") * 1000 + len(cookies)
        candidate = (score, profile.name, profile, cookies)
        if best is None or score > best[0]:
            best = candidate

    if best is None:
        raise RuntimeError(f"no YouTube cookies found in any {browser} profile")
    _, profile_name, profile, cookies = best
    return service, profile, cookies


def fetch_ytcfg(cookie_header: str) -> dict[str, str]:
    request = urllib.request.Request(
        "https://www.youtube.com/",
        headers={
            "User-Agent": USER_AGENT,
            "Cookie": cookie_header,
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        html = response.read().decode("utf-8", "replace")

    out: dict[str, str] = {}
    for key in ("VISITOR_DATA", "DATASYNC_ID"):
        match = re.search(rf'"{key}"\s*:\s*"([^"\\]+)"', html)
        if match:
            out[key] = match.group(1)
    out["LOGGED_IN"] = "yes" if re.search(r'"LOGGED_IN"\s*:\s*true', html) else ""
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--browser",
        choices=sorted(BROWSERS),
        help="browser to read cookies from (default: auto-detect)",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        help="also write the values to a JSON file (e.g. for CRED_URL)",
    )
    args = parser.parse_args()

    browsers = [args.browser] if args.browser else list(BROWSERS)
    errors = []
    for browser in browsers:
        if not BROWSERS[browser][0].is_dir():
            continue
        try:
            service, profile, cookies = pick_profile(browser)
        except RuntimeError as exc:
            errors.append(f"{browser}: {exc}")
            continue

        cookie_header = "; ".join(f"{name}={value}" for (_, name), value in cookies.items())
        if not any(name == "SAPISID" for _, name in cookies):
            errors.append(f"{browser}: not logged in to youtube.com")
            continue

        print(f"source: {browser} / {profile.name} ({service})", file=sys.stderr)
        print(f"cookies: {len(cookies)} for youtube.com", file=sys.stderr)

        try:
            ytcfg = fetch_ytcfg(cookie_header)
        except Exception as exc:
            print(f"warning: could not fetch ytcfg ({exc}); leaving visitor fields empty", file=sys.stderr)
            ytcfg = {}
        else:
            if not ytcfg["LOGGED_IN"]:
                errors.append(f"{browser}: YouTube no longer accepts this login, log in again")
                continue

        visitor_data = ytcfg.get("VISITOR_DATA", "")
        datasync_id = ytcfg.get("DATASYNC_ID", "")
        if args.json_out:
            args.json_out.write_text(json.dumps({
                "cookie": cookie_header,
                "visitorData": visitor_data,
                "dataSyncId": datasync_id,
            }, indent=2) + "\n")
            print(f"wrote {args.json_out}", file=sys.stderr)

        COOKIE_FILE.touch(mode=0o600)
        COOKIE_FILE.write_text(
            f"***INNERTUBE COOKIE***={cookie_header}\n"
            f"***VISITOR DATA***={visitor_data}\n"
            f"***DATASYNC ID***={datasync_id}\n"
        )
        print(f"saved your login to {COOKIE_FILE}")
        return 0

    for err in errors:
        print(f"! {err}", file=sys.stderr)
    print("No usable browser profile found.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
