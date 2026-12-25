"""GitHub Releases auto-updater for EDLogistics (Windows PyInstaller --onedir).

Checks ``https://api.github.com/repos/<owner>/<repo>/releases/latest`` for a newer
release, downloads the release zip into ``%TEMP%\\EDLogistics_update\\``, verifies
``EDLogistics.exe`` is present, and spawns a detached PowerShell swapper script
that waits for the current process to exit before replacing ``EDLogistics.exe``,
``_internal\\``, and documentation while preserving user config, logs, and caches.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("EDLogisticsWebView2.Updater")

# Set to "<github-owner>/<repo-name>" (e.g. "YourName/EDLogistics") before publishing.
DEFAULT_GITHUB_REPO = "SmokeyRooster/EDLogistics"

# Mutable local user files/directories inside app_dir that MUST NEVER be overwritten.
PRESERVED_NAMES = frozenset({
    "user_config.json",
    "carrier_timers.json",
    "navigation_state.json",
    "navigation_bodies_cache.json",
    "station_market_cache.json",
    "window_geometry.json",
    "logs",
    "plugins",
})


def parse_version(ver: Any) -> Tuple[int, ...]:
    """Parse a version string like 'v2.5.2' or '2.6.0-beta' into an integer tuple."""
    raw = str(ver or "").strip().lstrip("vV")
    nums = re.findall(r"\d+", raw)
    if not nums:
        return (0,)
    return tuple(int(n) for n in nums[:4])


def is_newer_version(latest: Any, current: Any) -> bool:
    """Return True if ``latest`` is strictly greater than ``current``."""
    a = parse_version(latest)
    b = parse_version(current)
    max_len = max(len(a), len(b))
    a_pad = a + (0,) * (max_len - len(a))
    b_pad = b + (0,) * (max_len - len(b))
    return a_pad > b_pad


def _pick_zip_asset(assets: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(assets, list):
        return None
    zips = [
        a for a in assets
        if isinstance(a, dict) and str(a.get("name") or "").lower().endswith(".zip")
        and str(a.get("browser_download_url") or "").startswith("https://")
    ]
    if not zips:
        return None
    for a in zips:
        if "edlogistics" in str(a.get("name") or "").lower():
            return a
    return zips[0]


def check_for_updates(
    current_version: str,
    repo: str = "",
    skipped_version: str = "",
    timeout: float = 12.0,
) -> Dict[str, Any]:
    """Check GitHub Releases for a newer version of EDLogistics."""
    slug = str(repo or DEFAULT_GITHUB_REPO or "").strip().strip("/")
    if not slug or "/" not in slug:
        logger.debug("Updater check skipped: GitHub repository not configured")
        return {
            "ok": False,
            "configured": False,
            "error": "GitHub repository is not configured yet (set DEFAULT_GITHUB_REPO in updater.py or github_repo in user_config.json).",
            "current_version": str(current_version or ""),
        }

    api_url = f"https://api.github.com/repos/{slug}/releases/latest"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"EDLogistics/{current_version}",
        },
        method="GET",
    )
    logger.info("Checking GitHub Releases for updates: %s (current=%s)", slug, current_version)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        msg = "No published releases found on GitHub yet." if code == 404 else f"GitHub API returned HTTP {code}."
        logger.warning("Update check failed (%s): %s", slug, msg)
        return {"ok": False, "configured": True, "error": msg, "current_version": str(current_version or "")}
    except Exception as exc:
        logger.warning("Update check failed (%s): %s", slug, exc)
        return {"ok": False, "configured": True, "error": str(exc), "current_version": str(current_version or "")}

    tag = str(data.get("tag_name") or "").strip()
    latest = tag.lstrip("vV") or str(data.get("name") or "").strip()
    newer = is_newer_version(latest, current_version)
    skipped = bool(skipped_version and latest and parse_version(latest) == parse_version(skipped_version))
    asset = _pick_zip_asset(data.get("assets"))
    logger.info(
        "Update check result: current=%s latest=%s newer=%s skipped=%s has_zip=%s",
        current_version, latest, newer, skipped, bool(asset),
    )
    return {
        "ok": True,
        "configured": True,
        "update_available": bool(newer),
        "skipped": bool(skipped),
        "current_version": str(current_version or ""),
        "latest_version": latest,
        "tag_name": tag,
        "release_name": str(data.get("name") or tag or latest),
        "release_notes": str(data.get("body") or "").strip(),
        "html_url": str(data.get("html_url") or f"https://github.com/{slug}/releases"),
        "download_url": str((asset or {}).get("browser_download_url") or ""),
        "asset_name": str((asset or {}).get("name") or ""),
        "asset_size": int((asset or {}).get("size") or 0),
        "is_frozen": bool(getattr(sys, "frozen", False)),
    }


def _find_staged_root(extract_dir: str) -> str:
    """Locate the directory containing EDLogistics.exe inside the extracted release archive."""
    if os.path.isfile(os.path.join(extract_dir, "EDLogistics.exe")):
        return extract_dir
    for entry in os.listdir(extract_dir):
        sub = os.path.join(extract_dir, entry)
        if os.path.isdir(sub) and os.path.isfile(os.path.join(sub, "EDLogistics.exe")):
            return sub
    return ""


def _dir_is_writable(path: str) -> bool:
    test_file = os.path.join(path, f".edl_write_test_{os.getpid()}.tmp")
    try:
        with open(test_file, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(test_file)
        return True
    except Exception:
        return False


def download_and_stage_update(
    download_url: str,
    asset_name: str,
    app_dir: str,
    current_version: str = "2.5.1",
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """Download the release zip to %TEMP%\\EDLogistics_update and stage it for swapping."""
    url = str(download_url or "").strip()
    if not url.startswith("https://"):
        return {"ok": False, "error": "Invalid release download URL."}

    stage_base = os.path.join(tempfile.gettempdir(), "EDLogistics_update")
    try:
        if os.path.isdir(stage_base):
            shutil.rmtree(stage_base, ignore_errors=True)
        os.makedirs(stage_base, exist_ok=True)
        zip_name = os.path.basename(asset_name or "EDLogistics-update.zip")
        zip_path = os.path.join(stage_base, zip_name)
        extract_dir = os.path.join(stage_base, "extracted")
        os.makedirs(extract_dir, exist_ok=True)

        logger.info("Downloading update archive: %s", zip_name)
        req = urllib.request.Request(url, headers={"User-Agent": f"EDLogistics/{current_version}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(zip_path, "wb") as out:
            shutil.copyfileobj(resp, out, length=65536)

        with zipfile.ZipFile(zip_path, "r") as zf:
            # Guard against zip-slip path traversal
            base_abs = os.path.abspath(extract_dir)
            for member in zf.infolist():
                target = os.path.abspath(os.path.join(extract_dir, member.filename))
                if not (target == base_abs or target.startswith(base_abs + os.sep)):
                    return {"ok": False, "error": "Update archive contains an unsafe path."}
            zf.extractall(extract_dir)

        staged_root = _find_staged_root(extract_dir)
        if not staged_root:
            return {"ok": False, "error": "Update archive does not contain EDLogistics.exe."}

        can_self_update = bool(getattr(sys, "frozen", False)) and sys.platform == "win32" and _dir_is_writable(app_dir)
        logger.info("Staged update at %s (can_self_update=%s)", staged_root, can_self_update)
        return {
            "ok": True,
            "staged_dir": staged_root,
            "stage_base": stage_base,
            "can_self_update": can_self_update,
        }
    except Exception as exc:
        logger.warning("Failed to download/stage update: %s", exc)
        return {"ok": False, "error": str(exc)}


def launch_updater_and_exit(staged_dir: str, app_dir: str, pid: Optional[int] = None) -> Dict[str, Any]:
    """Write a detached PowerShell swapper script, launch it, and prepare for app exit."""
    if sys.platform != "win32":
        return {"ok": False, "error": "Self-update swapper is only supported on Windows."}
    target_pid = int(pid or os.getpid())
    stage_base = os.path.join(tempfile.gettempdir(), "EDLogistics_update")
    os.makedirs(stage_base, exist_ok=True)
    script_path = os.path.join(stage_base, "apply_update.ps1")
    preserved_ps = ", ".join(f"'{n}'" for n in sorted(PRESERVED_NAMES))

    ps_script = f"""$ErrorActionPreference = 'Stop'
$targetPid = {target_pid}
$stagedDir = '{staged_dir.replace("'", "''")}'
$appDir = '{app_dir.replace("'", "''")}'
$stageBase = '{stage_base.replace("'", "''")}'
$preserved = @({preserved_ps})

try {{
    $proc = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
    if ($proc) {{ $proc.WaitForExit(30000) | Out-Null }}
}} catch {{}}
Start-Sleep -Milliseconds 700

$oldInternal = Join-Path $appDir '_internal'
if (Test-Path $oldInternal) {{
    Remove-Item -Path $oldInternal -Recurse -Force -ErrorAction SilentlyContinue
}}

Get-ChildItem -Path $stagedDir -Force | ForEach-Object {{
    if ($preserved -contains $_.Name) {{ return }}
    $dest = Join-Path $appDir $_.Name
    if ($_.PSIsContainer) {{
        Copy-Item -Path $_.FullName -Destination $appDir -Recurse -Force
    }} else {{
        Copy-Item -Path $_.FullName -Destination $dest -Force
    }}
}}

Get-ChildItem -Path $appDir -Recurse -File -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue

$exePath = Join-Path $appDir 'EDLogistics.exe'
if (Test-Path $exePath) {{
    Start-Process -FilePath $exePath -WorkingDirectory $appDir
}}
Start-Sleep -Milliseconds 500
Remove-Item -Path $stageBase -Recurse -Force -ErrorAction SilentlyContinue
"""
    with open(script_path, "w", encoding="utf-8-sig") as f:
        f.write(ps_script)

    # A hidden console: with DETACHED_PROCESS PowerShell has none and the script may never run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    logger.info("Launching updater swapper for PID %d: %s", target_pid, script_path)
    if getattr(sys, "frozen", False):
        # PyInstaller points the DLL search at _internal and children inherit it; the swapper replaces that folder
        try:
            import ctypes
            ctypes.windll.kernel32.SetDllDirectoryW(None)
        except Exception as exc:
            logger.debug("Could not reset the DLL folder: %s", exc)
    proc = subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script_path],
        creationflags=flags,
        close_fds=True,
        cwd=tempfile.gettempdir(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    logger.debug("Updater swapper started as PID %d", proc.pid)
    return {"ok": True, "script_path": script_path}
