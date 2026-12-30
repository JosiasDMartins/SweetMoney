# finances/github_utils.py

import re
import time
import requests
import zipfile
import shutil
import os
from pathlib import Path
from typing import Optional, Dict, Tuple
from django.conf import settings
from datetime import datetime

from .version_utils import Version, needs_update

# Default GitHub repository configuration
GITHUB_OWNER = "JosiasDMartins"
GITHUB_REPO = "SweetMoney"
GITHUB_RELEASES_URL = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases"
GITHUB_RAW_CONTENT_URL = f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/main"

# Cache for container update version (to avoid multiple GitHub requests)
_cached_container_version = None

# TTL cache for GitHub releases API responses (prevents blocking every page load)
DEFAULT_RELEASE_CACHE_TTL = 3600  # 1 hour
DEFAULT_RELEASE_ERROR_CACHE_TTL = 300  # 5 minutes
_release_cache = {}


def clear_github_release_cache():
    """Clear the in-memory GitHub release TTL cache."""
    _release_cache.clear()


def _get_releases_url() -> str:
    return getattr(settings, 'UPDATE_RELEASES_URL', GITHUB_RELEASES_URL)


def _get_raw_content_url() -> str:
    return getattr(settings, 'UPDATE_RAW_CONTENT_URL', GITHUB_RAW_CONTENT_URL)


def _get_auth_headers() -> dict:
    token = getattr(settings, 'UPDATE_REPO_TOKEN', None)
    if token:
        return {'Authorization': f'token {token}'}
    return {}


def get_latest_github_release(force_refresh: bool = False) -> Optional[Dict]:
    """
    Fetches the latest release from the configured repository.
    Since /latest endpoint doesn't exist, fetch all releases and get the first one.
    Results are cached in memory per releases URL to avoid blocking page loads.

    Args:
        force_refresh: If True, bypasses the TTL cache and fetches from GitHub.

    Returns:
        Dict with release info or None if failed
    """
    releases_url = _get_releases_url()
    now = time.monotonic()

    if not force_refresh:
        cached = _release_cache.get(releases_url)
        if cached is not None and now < cached['expires_at']:
            return cached['release']

    cache_ttl = getattr(settings, 'GITHUB_UPDATE_CHECK_CACHE_SECONDS', DEFAULT_RELEASE_CACHE_TTL)

    try:
        headers = _get_auth_headers()
        print(f"Fetching releases from: {releases_url}")
        response = requests.get(releases_url, headers=headers, timeout=5)
        
        if response.status_code == 200:
            releases = response.json()
            
            # Check if we got any releases
            if releases and len(releases) > 0:
                # The first release in the list is the most recent
                latest_release = releases[0]
                print(f"Latest release found: {latest_release.get('tag_name', 'unknown')}")
                _release_cache[releases_url] = {
                    'release': latest_release,
                    'expires_at': now + cache_ttl,
                }
                return latest_release
            else:
                print("No releases found in repository")
                _release_cache[releases_url] = {
                    'release': None,
                    'expires_at': now + DEFAULT_RELEASE_ERROR_CACHE_TTL,
                }
                return None
        else:
            print(f"Failed to fetch releases. Status code: {response.status_code}")
            _release_cache[releases_url] = {
                'release': None,
                'expires_at': now + DEFAULT_RELEASE_ERROR_CACHE_TTL,
            }
            return None
            
    except Exception as e:
        print(f"Error fetching GitHub releases: {str(e)}")
        _release_cache[releases_url] = {
            'release': None,
            'expires_at': now + DEFAULT_RELEASE_ERROR_CACHE_TTL,
        }
        return None


def get_min_container_version_from_github(force_refresh: bool = False) -> Optional[str]:
    """
    Fetches the minimum version that requires container update from GitHub.
    Reads the need_container_update.txt file from the main branch.

    Args:
        force_refresh: If True, bypasses cache and fetches fresh data from GitHub

    Returns:
        Version string (e.g., "1.0.0-alpha4") or None if failed
    """
    global _cached_container_version

    # Return cached version if available and not forcing refresh
    if not force_refresh and _cached_container_version is not None:
        print(f"Using cached container version requirement: {_cached_container_version}")
        return _cached_container_version

    try:
        raw_url = _get_raw_content_url()
        url = f"{raw_url}/need_container_update.txt"
        headers = _get_auth_headers()
        print(f"Fetching container version requirement: {url}")

        response = requests.get(url, headers=headers, timeout=5)

        if response.status_code == 200:
            # Read version from file (trim whitespace, newlines, and 'v' prefix)
            version = response.text.strip().lstrip('v')

            if version:
                print(f"Container update required for versions < {version}")
                _cached_container_version = version
                return version
            else:
                print("Empty version in need_container_update.txt")
                return None
        else:
            print(f"Failed to fetch need_container_update.txt. Status: {response.status_code}")
            return None

    except Exception as e:
        print(f"Error fetching container version requirement: {str(e)}")
        return None


def check_github_update(current_version: str, force_refresh: bool = False) -> Tuple[bool, Optional[Dict]]:
    """
    Checks if a newer version is available on GitHub.
    
    Args:
        current_version: Current version string (e.g., "1.0.0-alpha3")
        force_refresh: If True, bypasses the release TTL cache.
    
    Returns:
        Tuple of (has_update: bool, release_info: dict or None)
    """
    try:
        release = get_latest_github_release(force_refresh=force_refresh)
        
        if not release:
            return False, None
        
        # Extract version from tag_name (remove 'v' prefix if present)
        tag_name = release.get('tag_name', '')
        # Normalize separators: a tag like 'v1.7,2' (comma typo) must compare
        # as 1.7.2, otherwise the ValueError fallback below advertises a
        # bogus update to every admin on every page load.
        github_version = tag_name.lstrip('v').replace(',', '.')
        
        if not github_version:
            return False, None
        
        # Compare versions
        try:
            has_update = needs_update(current_version, github_version)
        except ValueError:
            # If version comparison fails, assume update is available
            has_update = True
    
        if has_update:
            # Format release info
            release_info = {
                'version': github_version,
                'tag_name': tag_name,
                'name': release.get('name', tag_name),
                'body': release.get('body', ''),
                'html_url': release.get('html_url', ''),
                'published_at': release.get('published_at', ''),
                'zipball_url': release.get('zipball_url', ''),
                'tarball_url': release.get('tarball_url', ''),
            }
            return True, release_info
        
        return False, None
        
    except Exception as e:
        print(f"Error checking GitHub update: {str(e)}")
        return False, None


def requires_container_update(current_version: str, target_version: str) -> bool:
    """
    Determines if the update requires a container rebuild.

    Checks the need_container_update.txt file on GitHub to get the minimum version
    that supports web updates. If current version is below this minimum, container
    update is required.

    Can be bypassed for testing using FORCE_CONTAINER_UPDATE_SKIP flag.

    Args:
        current_version: Current version string
        target_version: Target version string (not used, kept for compatibility)

    Returns:
        bool: True if container update is required
    """
    try:
        # Check if testing flag is enabled
        from .version_utils import FORCE_CONTAINER_UPDATE_SKIP

        if FORCE_CONTAINER_UPDATE_SKIP:
            print(f"[TESTING] FORCE_CONTAINER_UPDATE_SKIP is enabled - allowing web update")
            return False

        # Get minimum version from GitHub - ALWAYS fetch fresh data
        # force_refresh=True ensures we always check the latest requirement from GitHub
        min_web_update_version_str = get_min_container_version_from_github(force_refresh=True)

        if min_web_update_version_str:
            # Parse versions
            current_ver = Version(current_version)
            min_web_update_version = Version(min_web_update_version_str)

            # If current version is older than minimum, container update is required
            if current_ver < min_web_update_version:
                print(f"Container update required: {current_version} < {min_web_update_version_str}")
                return True
            else:
                print(f"Web update OK: {current_version} >= {min_web_update_version_str}")
                return False
        else:
            # If we can't fetch the file, use fallback version
            print("Could not fetch container version requirement, using fallback")
            fallback_version = Version("1.0.0-alpha4")
            current_ver = Version(current_version)

            if current_ver < fallback_version:
                return True
            return False

    except ValueError as e:
        # If version parsing fails, assume container update is needed for safety
        print(f"Version parsing error: {e}")
        return True
    except Exception as e:
        # Any other error, assume container update is needed for safety
        print(f"Error checking container update requirement: {e}")
        return True


def _read_archive_version(extracted_dir: Path) -> Optional[str]:
    """
    Read the code VERSION declared inside an extracted release archive,
    without importing anything: parse the VERSION assignment in the archived
    finances/context_processors.py. Returns None when the file is missing or
    the declaration is malformed.
    """
    context_file = extracted_dir / 'finances' / 'context_processors.py'
    try:
        text = context_file.read_text(encoding='utf-8')
    except OSError:
        return None
    match = re.search(r'^\s*VERSION\s*=\s*["\']([^"\']+)["\']', text, flags=re.MULTILINE)
    if not match:
        return None
    return match.group(1).strip()


def download_and_extract_release(zipball_url: str, expected_version: Optional[str] = None,
                                 base_dir: Optional[Path] = None) -> Tuple[bool, str, list]:
    """
    Downloads and extracts a GitHub release zipball to the project directory.

    The archive content is verified BEFORE any file is copied: a release cut
    from the wrong branch/ref must fail loudly instead of silently installing
    a no-op and re-advertising the same update forever (issue #47, comment 476).

    Args:
        zipball_url: URL to the zipball archive
        expected_version: Version the release is supposed to deliver; the
            archive's declared VERSION must match it exactly.
        base_dir: Project root override (tests); defaults to settings.BASE_DIR.

    Returns:
        Tuple of (success: bool, message: str, logs: list)
    """
    temp_dir = None
    temp_zip = None
    logs = []  # Capture all logs for frontend

    def _cleanup_temp():
        if temp_dir and temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
        if temp_zip and temp_zip.exists():
            try:
                temp_zip.unlink()
            except OSError:
                pass

    try:
        import tempfile
        from urllib.parse import urlparse

        parsed_url = urlparse(zipball_url or '')
        if parsed_url.scheme != 'https' or not parsed_url.netloc:
            error_msg = "Invalid release download URL: HTTPS URL required."
            logs.append(f"ERROR: {error_msg}")
            return False, error_msg, logs

        base_dir = Path(base_dir) if base_dir else Path(settings.BASE_DIR)
        temp_dir = Path(tempfile.mkdtemp(prefix='sweetmoney_upd_'))
        temp_zip = temp_dir / 'release.zip'
        max_download_bytes = 100 * 1024 * 1024
        max_uncompressed_bytes = 250 * 1024 * 1024
        max_zip_entries = 10000

        logs.append(f"Starting download from: {zipball_url}")
        logs.append(f"Base directory: {base_dir}")
        logs.append(f"Temp directory: {temp_dir}")
        print(f"[UPDATE] Starting download from: {zipball_url}")
        print(f"[UPDATE] Base directory: {base_dir}")
        print(f"[UPDATE] Temp directory: {temp_dir}")

        # Download the zipball
        logs.append(f"Downloading release...")
        print(f"[UPDATE] Downloading release...")
        response = requests.get(zipball_url, headers=_get_auth_headers(), stream=True, timeout=60)

        logs.append(f"Response status: {response.status_code}")
        print(f"[UPDATE] Response status: {response.status_code}")
        if response.status_code != 200:
            error_msg = f"Failed to download release. Status code: {response.status_code}"
            logs.append(f"ERROR: {error_msg}")
            print(f"[UPDATE ERROR] {error_msg}")
            _cleanup_temp()
            return False, error_msg, logs

        # Save to temp file with size cap
        logs.append(f"Saving to: {temp_zip}")
        print(f"[UPDATE] Saving to: {temp_zip}")
        total_size = 0
        with open(temp_zip, 'wb') as f:
            for chunk in response.iter_content(chunk_size=8192):
                total_size += len(chunk)
                if total_size > max_download_bytes:
                    error_msg = "Downloaded archive exceeds maximum allowed size (100 MB)."
                    logs.append(f"ERROR: {error_msg}")
                    _cleanup_temp()
                    return False, error_msg, logs
                f.write(chunk)

        logs.append(f"Download complete. Size: {total_size} bytes")
        print(f"[UPDATE] Download complete. Size: {total_size} bytes")

        # Verify zip file
        if not temp_zip.exists():
            error_msg = "Downloaded file not found"
            logs.append(f"ERROR: {error_msg}")
            _cleanup_temp()
            return False, error_msg, logs

        logs.append(f"Extracting archive...")
        print(f"[UPDATE] Extracting archive...")

        # Extract zipball with decompression bomb protection
        try:
            with zipfile.ZipFile(temp_zip, 'r') as zip_ref:
                infos = zip_ref.infolist()
                if len(infos) > max_zip_entries:
                    error_msg = "Release archive contains too many entries."
                    logs.append(f"ERROR: {error_msg}")
                    _cleanup_temp()
                    return False, error_msg, logs
                total_uncompressed = sum(info.file_size for info in infos)
                if total_uncompressed > max_uncompressed_bytes:
                    error_msg = "Release archive uncompressed size exceeds limit (250 MB)."
                    logs.append(f"ERROR: {error_msg}")
                    _cleanup_temp()
                    return False, error_msg, logs
                zip_ref.extractall(temp_dir)
            logs.append(f"Extraction complete")
            print(f"[UPDATE] Extraction complete")
        except zipfile.BadZipFile as e:
            error_msg = f"Downloaded file is not a valid ZIP archive: {str(e)}"
            logs.append(f"ERROR: Bad zip file: {e}")
            print(f"[UPDATE ERROR] Bad zip file: {e}")
            _cleanup_temp()
            return False, error_msg, logs

        # Find the extracted directory (GitHub creates a directory with repo name + commit hash)
        extracted_dirs = [d for d in temp_dir.iterdir() if d.is_dir()]
        logs.append(f"Found {len(extracted_dirs)} directories in extracted archive")
        print(f"[UPDATE] Found {len(extracted_dirs)} directories in extracted archive")

        if not extracted_dirs:
            error_msg = "No directory found in extracted archive"
            logs.append(f"ERROR: {error_msg}")
            _cleanup_temp()
            return False, error_msg, logs

        extracted_dir = extracted_dirs[0]
        logs.append(f"Using extracted directory: {extracted_dir.name}")
        print(f"[UPDATE] Using extracted directory: {extracted_dir.name}")

        # ---- Pre-copy verification (issue #47): the archive must declare a
        # code version, match the target version and never downgrade the
        # system. Any failure aborts BEFORE the live tree is touched.
        archive_version = _read_archive_version(extracted_dir)
        if archive_version is None:
            error_msg = ("Release archive does not declare a code version "
                         "(finances/context_processors.py missing or malformed). "
                         "Update aborted; no files were changed.")
            logs.append(f"ERROR: {error_msg}")
            print(f"[UPDATE ERROR] {error_msg}")
            _cleanup_temp()
            return False, error_msg, logs

        try:
            archive_ver = Version(archive_version)
        except ValueError:
            error_msg = (f"Release archive declares an invalid version "
                         f"('{archive_version}'). Update aborted; no files were changed.")
            logs.append(f"ERROR: {error_msg}")
            print(f"[UPDATE ERROR] {error_msg}")
            _cleanup_temp()
            return False, error_msg, logs

        if expected_version:
            try:
                expected_ver = Version(expected_version)
            except ValueError:
                expected_ver = None
            if expected_ver is None or expected_ver != archive_ver:
                error_msg = (f"Release archive contains version {archive_version}, but the "
                             f"target version is {expected_version}. The release was likely "
                             f"built from the wrong branch/ref. Update aborted; no files "
                             f"were changed.")
                logs.append(f"ERROR: {error_msg}")
                print(f"[UPDATE ERROR] {error_msg}")
                _cleanup_temp()
                return False, error_msg, logs

        # Downgrade guard compares against the code on disk (the tree the
        # server will serve after the restart), not an in-memory constant.
        running_version = _read_archive_version(base_dir)
        if running_version:
            try:
                if archive_ver < Version(running_version):
                    error_msg = (f"Refusing to downgrade: archive version {archive_version} is "
                                 f"older than the running version {running_version}. Update "
                                 f"aborted; no files were changed.")
                    logs.append(f"ERROR: {error_msg}")
                    print(f"[UPDATE ERROR] {error_msg}")
                    _cleanup_temp()
                    return False, error_msg, logs
            except ValueError:
                # Unparseable running version: skip the downgrade guard, the
                # expected-version match above is the authoritative check.
                pass

        logs.append(f"Archive version verified: {archive_version} "
                    f"(target: {expected_version or 'n/a'})")
        print(f"[UPDATE] Archive version verified: {archive_version}")
        # ---- Verification passed

        # Copy files from extracted directory to project root
        # Skip runtime config, secrets, flags, logs, staticfiles, DB/WAL, and VCS files
        skip_patterns = {
            '.git', '__pycache__', 'db.sqlite3', 'db.sqlite3-wal', 'db.sqlite3-shm',
            '.env', '.secret_key', 'config', 'flags', 'logs', 'staticfiles',
            'backups', 'venv', 'env',
        }

        files_updated = 0
        logs.append(f"Starting file copy...")
        print(f"[UPDATE] Starting file copy...")

        for item in extracted_dir.rglob('*'):
            # Skip if matches skip patterns
            if any(pattern in item.parts for pattern in skip_patterns):
                continue

            # Skip .pyc files
            if item.suffix == '.pyc':
                continue

            # Calculate relative path
            rel_path = item.relative_to(extracted_dir)
            dest_path = base_dir / rel_path

            if item.is_file():
                # Create parent directories if they don't exist
                dest_path.parent.mkdir(parents=True, exist_ok=True)

                # Copy file
                shutil.copy2(item, dest_path)
                files_updated += 1
                if files_updated <= 10:  # Print first 10 files
                    logs.append(f"Updated: {rel_path}")
                    print(f"[UPDATE] Updated: {rel_path}")

        logs.append(f"Total files updated: {files_updated}")
        print(f"[UPDATE] Total files updated: {files_updated}")

        # Cleanup
        logs.append(f"Cleaning up temporary files...")
        print(f"[UPDATE] Cleaning up temporary files...")
        shutil.rmtree(temp_dir)
        temp_zip.unlink()

        logs.append(f"Update completed successfully!")
        print(f"[UPDATE] Update completed successfully")
        return True, f"Release files updated successfully ({files_updated} files)", logs

    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        logs.append(f"ERROR: Exception occurred: {str(e)}")
        logs.append(f"Traceback:\n{error_trace}")
        print(f"[UPDATE ERROR] Exception occurred: {str(e)}")
        print(f"[UPDATE ERROR] Traceback:\n{error_trace}")

        # Cleanup on error
        try:
            if temp_dir and temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
            if temp_zip and temp_zip.exists():
                temp_zip.unlink()
            logs.append(f"Cleanup completed after error")
        except Exception as cleanup_error:
            logs.append(f"ERROR: Cleanup failed: {cleanup_error}")
            print(f"[UPDATE ERROR] Cleanup failed: {cleanup_error}")

        return False, f"Error during update: {str(e)}", logs


def create_database_backup():
    """
    Creates a backup of the database.

    DEPRECATED: This function is deprecated and kept only for backwards compatibility.
    Use finances.utils.db_backup.create_database_backup() instead, which supports
    both SQLite and PostgreSQL with proper transactional backups.

    Returns:
        Tuple of (success: bool, message: str, backup_path: Path or None)
    """
    # Import the new, complete implementation
    from finances.utils.db_backup import create_database_backup as new_create_backup

    print("[DEPRECATED] github_utils.create_database_backup() is deprecated")
    print("[DEPRECATED] Using finances.utils.db_backup.create_database_backup() instead")

    # Call the new implementation
    result = new_create_backup()

    if result['success']:
        backup_path = Path(result['backup_path'])
        return True, result.get('message', 'Backup created successfully'), backup_path
    else:
        return False, result.get('error', 'Unknown error'), None