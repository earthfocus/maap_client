"""Authenticated file downloads from MAAP."""

from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse
import logging
import os
import time
import requests

from maap_client.auth import TokenManager, get_auth_headers
from maap_client.constants import DEFAULT_CHUNK_SIZE, DEFAULT_MISSION
from maap_client.exceptions import BatchDownloadAborted, DownloadError
from maap_client.missions import mission_for_filename
from maap_client.paths import (
    extract_sensing_time,
    generate_data_path,
    local_relpath,
)

logger = logging.getLogger(__name__)

# Type for progress callback: (bytes_downloaded, total_bytes)
ProgressCallback = Callable[[int, int], None]


def _url_filename(url: str) -> str:
    return os.path.basename(urlparse(url).path)


def find_other_version(url: str, search_dir: Path) -> Optional[Path]:
    """
    A file in search_dir, or in a product folder directly under it, holding
    another version of the URL's granule, per its mission's dedup_pattern;
    None when the product is not deduplicated or no other version is there.
    Same-stem files (other extensions of this very version) and .part files
    do not count. Deeper trees are not searched: a user's --out-dir may hold
    unrelated copies of the granule.
    """
    mission = mission_for_filename(url)
    filename = _url_filename(url)
    pattern = mission.dedup_pattern(filename) if mission else None
    if not pattern:
        return None
    our_stem = Path(filename).stem
    for glob in (pattern, f"*/{pattern}"):
        for f in search_dir.glob(glob):
            if f.stem != our_stem and f.suffix != ".part":
                return f
    return None


def _sort_versions(urls: list[str]) -> list[str]:
    """
    Reorder the URLs so that the versions of each deduplicated granule come
    earliest creation time first (unknown creation time last). Each group
    keeps the list positions it had; other URLs do not move. Dedup keeps the
    first version that reaches disk, so this makes the kept one the earliest.
    """
    groups: dict[str, list[int]] = {}
    for i, url in enumerate(urls):
        mission = mission_for_filename(url)
        pattern = mission.dedup_pattern(_url_filename(url)) if mission else None
        if pattern:
            groups.setdefault(pattern, []).append(i)

    def creation_key(url: str) -> tuple[bool, datetime]:
        created = mission_for_filename(url).parse(url).creation_time
        return (created is None, created or datetime.min)

    ordered = list(urls)
    for positions in groups.values():
        versions = sorted((urls[i] for i in positions), key=creation_key)
        for i, url in zip(positions, versions):
            ordered[i] = url
    return ordered


class DownloadManager:
    """Handles authenticated file downloads from MAAP."""

    def __init__(
        self,
        token_manager: TokenManager,
        data_dir: Path,
        mission: str = DEFAULT_MISSION,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        product_dir: bool = False,
    ):
        """
        Initialize download manager.

        Args:
            token_manager: OAuth2 token manager
            data_dir: Base directory for downloads
            mission: Mission name for path generation
            chunk_size: Download chunk size in bytes
            product_dir: If True, place each file inside a folder named after its product
        """
        self._token_manager = token_manager
        self._data_dir = data_dir
        self._mission = mission
        self._chunk_size = chunk_size
        self._product_dir = product_dir

    def download_file(
        self,
        url: str,
        output_path: Optional[Path] = None,
        progress_callback: Optional[ProgressCallback] = None,
    ) -> Path:
        """
        Download a single file with authentication.

        Args:
            url: Product URL
            output_path: Optional explicit output path (if None, uses filename from URL)
            progress_callback: Optional callback for progress updates

        Returns:
            Path to downloaded file

        Raises:
            DownloadError: If download fails or size verification fails
        """
        if output_path is None:
            # Extract filename from URL
            parsed = urlparse(url)
            filename = os.path.basename(parsed.path)
            output_path = self._data_dir / filename

        # Ensure parent directory exists
        output_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = output_path.with_name(output_path.name + ".part")

        logger.info(f"Downloading: {url}")
        logger.debug(f"  -> {output_path}")

        for attempt in (1, 2):
            headers = get_auth_headers(self._token_manager)
            try:
                try:
                    t0 = time.monotonic()
                    with requests.get(url, headers=headers, stream=True, timeout=60) as r:
                        r.raise_for_status()

                        # Get total size if available
                        total_size = int(r.headers.get("content-length", 0))
                        downloaded = 0

                        # "wb" truncates any stale .part left by a previous crash
                        with open(part_path, "wb") as f:
                            for chunk in r.iter_content(chunk_size=self._chunk_size):
                                f.write(chunk)
                                downloaded += len(chunk)

                                if progress_callback and total_size:
                                    progress_callback(downloaded, total_size)

                    elapsed = time.monotonic() - t0

                    if total_size and downloaded != total_size:
                        raise DownloadError(
                            url, f"incomplete: {downloaded}/{total_size} bytes"
                        )

                except requests.HTTPError as e:
                    raise DownloadError(url, str(e), e.response.status_code if e.response is not None else None)
                except requests.RequestException as e:
                    raise DownloadError(url, str(e))
            except DownloadError as e:
                part_path.unlink(missing_ok=True)
                if e.status_code in (401, 403) and attempt == 1:
                    logger.warning(
                        f"HTTP {e.status_code}, refreshing token and retrying once: {url}"
                    )
                    self._token_manager.invalidate()
                    continue
                raise
            except BaseException:
                part_path.unlink(missing_ok=True)
                raise
            break

        # Complete and verified: move into place atomically
        try:
            os.replace(part_path, output_path)
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise

        # Log transfer rate
        if elapsed > 0 and downloaded > 0:
            rate_mbps = (downloaded / (1024 * 1024)) / elapsed
            size_mb = downloaded / (1024 * 1024)
            logger.info(f"Download complete: {output_path} ({size_mb:.1f} MB, {rate_mbps:.1f} MB/s, {elapsed:.1f} s)")
        else:
            logger.info(f"Download complete: {output_path}")
        return output_path

    def batch_download(
        self,
        urls: list[str],
        collection: str,
        product_type: str,
        baseline: str,
        skip_existing: bool = True,
        on_download: Optional[Callable[[str, Path], None]] = None,
        verbose: bool = False,
        max_consecutive_failures: Optional[int] = None,
        all_versions: bool = False,
        on_skip: Optional[Callable[[str, Path], None]] = None,
    ) -> dict[str, Path]:
        """
        Download multiple files.

        Args:
            urls: List of product URLs
            collection: Collection name
            product_type: Product type name
            baseline: Baseline version
            skip_existing: Skip files that already exist
            on_download: Optional callback called after each successful download
                         with (url, local_path). Used for incremental state updates.
            verbose: Print progress messages
            max_consecutive_failures: Abort with BatchDownloadAborted after this many consecutive DownloadErrors (None = never abort, current behavior).
            all_versions: Download every version of a deduplicated granule
                          instead of keeping only the earliest-created one.
            on_skip: Optional callback called with (url, local_path) for each URL
                     skipped because its file, or another version of its
                     granule, is already on disk.

        Returns:
            Dictionary mapping URL to local path (successful downloads and
            skipped URLs, the latter mapped to the file found on disk)
        """
        results = {}
        consecutive_failures = 0
        dedup = skip_existing and not all_versions
        if dedup:
            urls = _sort_versions(urls)
        total = len(urls)
        width = len(str(total))

        for i, url in enumerate(urls, 1):
            logger.info(f"[{i:>{width}}/{total}] Processing: {url}")

            # Determine output path
            parsed = urlparse(url)
            filename = os.path.basename(parsed.path)
            # from the URL: Biomass internal files are not named after their product
            dt = extract_sensing_time(url)

            if dt is None:
                logger.warning("  Skipping - cannot extract datetime from filename")
                continue

            try:
                relpath = local_relpath(url, self._product_dir)
            except ValueError as e:
                logger.warning(f"  Skipping - {e}")
                continue

            # The day folder keeps the caller's product_type/baseline (as
            # before); the part below it is the URL's local_relpath.
            output_path = generate_data_path(
                data_dir=self._data_dir,
                mission=self._mission,
                collection=collection,
                product_type=product_type,
                baseline=baseline,
                dt=dt,
                filename=str(relpath),
            )

            # Skip if exact file exists
            if skip_existing and output_path.exists():
                logger.info(f"  Skipping - already exists: {output_path}")
                if verbose:
                    logger.info(f"[{i:>{width}}/{total}] Already exists: {filename}")
                results[url] = output_path
                # Still call callback for existing files (state tracking)
                if on_download:
                    on_download(url, output_path)
                if on_skip:
                    on_skip(url, output_path)
                continue

            # Skip if a different version of this granule already exists
            if dedup:
                date_dir = output_path.parent.parent if self._product_dir else output_path.parent
                other = find_other_version(url, date_dir)
                if other:
                    logger.info(f"  Skipping - duplicate granule exists: {other.stem}")
                    if verbose:
                        logger.info(f"[{i:>{width}}/{total}] Duplicate exists: {other.stem}")
                    results[url] = other
                    if on_download:
                        on_download(url, other)
                    if on_skip:
                        on_skip(url, other)
                    continue

            if verbose:
                logger.info(f"[{i:>{width}}/{total}] Downloading: {filename}")

            try:
                path = self.download_file(url, output_path)
                results[url] = path
                # Call callback after successful download
                if on_download:
                    on_download(url, path)
                consecutive_failures = 0
            except DownloadError as e:
                consecutive_failures += 1
                logger.error(f"  Download failed: {e}")
                if verbose:
                    logger.error(f"[{i:>{width}}/{total}] Error: {e}")
                if (
                    max_consecutive_failures is not None
                    and consecutive_failures >= max_consecutive_failures
                ):
                    raise BatchDownloadAborted(len(results), consecutive_failures, e)
                continue

        return results


def download_single_file(
    url: str,
    output_path: Path,
    token_manager: TokenManager,
) -> Path:
    """
    Convenience function to download a single file.

    Args:
        url: Product URL
        output_path: Output file path
        token_manager: OAuth2 token manager

    Returns:
        Path to downloaded file
    """
    manager = DownloadManager(
        token_manager=token_manager,
        data_dir=output_path.parent,
    )
    return manager.download_file(url, output_path)
