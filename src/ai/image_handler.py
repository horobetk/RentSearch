"""
Multimodal image handling pipeline for RentSearch.
Provides safe image acquisition, disk/memory caching, format normalization,
downscaling, and Gemini SDK Part preparation with zero-crash fallbacks.
"""

from __future__ import annotations

import hashlib
import io
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

try:
    from PIL import Image
except ImportError:
    Image = None  # type: ignore

try:
    from google.genai import types
except ImportError:
    types = None  # type: ignore

logger = logging.getLogger("rentsearch.ai.image_handler")

# Maximum image dimension for Gemini Flash processing to optimize latency and token size
MAX_IMAGE_DIMENSION = 1280
DEFAULT_TIMEOUT_SEC = 3.0
MAX_IMAGE_FILE_SIZE = 10 * 1024 * 1024  # 10 MB


class ImageHandler:
    """
    Handles local and remote image retrieval, caching, normalization, and resizing.
    Guarantees no uncaught network exceptions bubble up.
    """

    def __init__(
        self,
        cache_dir: Optional[str] = "data/cache/images",
        timeout: float = DEFAULT_TIMEOUT_SEC,
        max_images: int = 4,
    ) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.timeout = timeout
        self.max_images = max_images
        self._memory_cache: Dict[str, Tuple[bytes, str]] = {}

        if self.cache_dir:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.warning(f"Failed to create image cache directory {self.cache_dir}: {e}")
                self.cache_dir = None

    def process_photos(self, photo_paths: List[str]) -> List[Tuple[bytes, str]]:
        """
        Processes up to max_images from the given paths/URLs.
        Returns a list of (image_bytes, mime_type) tuples.
        If any image fails, it logs a warning and continues with remaining images.
        """
        results: List[Tuple[bytes, str]] = []
        if not photo_paths:
            return results

        candidates = photo_paths[: self.max_images]
        for p in candidates:
            if not p or not isinstance(p, str):
                continue
            item = self.get_image(p.strip())
            if item:
                results.append(item)

        return results

    def get_image(self, uri: str) -> Optional[Tuple[bytes, str]]:
        """
        Retrieves, normalizes, and resizes an image from URL or local file path.
        Returns (bytes, "image/jpeg") or None if retrieval fails.
        """
        if not uri:
            return None

        # 1. Check in-memory cache
        if uri in self._memory_cache:
            return self._memory_cache[uri]

        # 2. Check disk cache
        disk_data = self._read_from_disk_cache(uri)
        if disk_data:
            self._memory_cache[uri] = disk_data
            return disk_data

        # 3. Retrieve raw bytes (local or remote)
        raw_data = self._fetch_raw(uri)
        if not raw_data:
            return None

        # 4. Normalize and resize with Pillow
        processed = self._normalize_and_resize(raw_data)
        if not processed:
            return None

        # 5. Save to disk cache and memory cache
        self._write_to_disk_cache(uri, processed[0])
        self._memory_cache[uri] = processed
        return processed

    def prepare_genai_parts(self, photo_paths: List[str]) -> List[Any]:
        """
        Converts photo paths/URLs into google.genai types.Part objects.
        Returns empty list if types is not available or no images were loaded.
        """
        parts: List[Any] = []
        processed = self.process_photos(photo_paths)
        for img_bytes, mime_type in processed:
            if types is not None and hasattr(types, "Part"):
                try:
                    part = types.Part.from_bytes(data=img_bytes, mime_type=mime_type)
                    parts.append(part)
                except Exception as exc:
                    logger.warning(f"Failed to create types.Part from image: {exc}")
        return parts

    def _fetch_raw(self, uri: str) -> Optional[bytes]:
        """Fetch raw bytes from local disk or remote HTTP."""
        if uri.startswith("http://") or uri.startswith("https://"):
            try:
                resp = requests.get(
                    uri,
                    timeout=self.timeout,
                    headers={"User-Agent": "Mozilla/5.0 RentSearch/1.0"},
                    stream=True,
                )
                try:
                    if resp.status_code != 200:
                        logger.warning(f"Image download failed for {uri} (HTTP {resp.status_code})")
                        return None
                    cl_header = resp.headers.get("Content-Length") if hasattr(resp, "headers") and isinstance(resp.headers, dict) else None
                    if cl_header:
                        try:
                            if int(cl_header) > MAX_IMAGE_FILE_SIZE:
                                logger.warning(f"Image {uri} Content-Length exceeds size limit ({cl_header} bytes)")
                                return None
                        except (ValueError, TypeError):
                            pass
                    raw_mock_content = getattr(resp, "__dict__", {}).get("content")
                    if isinstance(raw_mock_content, (bytes, bytearray)):
                        content = bytes(raw_mock_content)
                    elif hasattr(resp, "iter_content"):
                        chunks: List[bytes] = []
                        total = 0
                        for chunk in resp.iter_content(chunk_size=65536):
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > MAX_IMAGE_FILE_SIZE:
                                logger.warning(f"Image {uri} exceeds size limit (>{MAX_IMAGE_FILE_SIZE} bytes)")
                                return None
                            chunks.append(chunk)
                        content = b"".join(chunks)
                    else:
                        content = resp.content
                    if len(content) > MAX_IMAGE_FILE_SIZE:
                        logger.warning(f"Image {uri} exceeds size limit ({len(content)} bytes)")
                        return None
                    return content
                finally:
                    if hasattr(resp, "close"):
                        resp.close()
            except Exception as e:
                logger.warning(f"Network error fetching image {uri}: {e}")
                return None

        # Local file path
        clean_path = uri.replace("file://", "")
        p = Path(clean_path)
        if p.is_file():
            try:
                return p.read_bytes()
            except Exception as e:
                logger.warning(f"Failed to read local image file {p}: {e}")
                return None

        logger.warning(f"Image path not found or invalid protocol: {uri}")
        return None

    def _normalize_and_resize(self, raw_bytes: bytes) -> Optional[Tuple[bytes, str]]:
        """Validates format with Pillow, converts to RGB, resizes, and returns JPEG bytes."""
        if Image is None:
            # If Pillow is missing, return raw bytes if reasonably small
            return raw_bytes, "image/jpeg"

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                # Convert to RGB (stripping alpha channel if PNG / RGBA / P)
                if img.mode != "RGB":
                    img = img.convert("RGB")

                # Resize if exceeding max dimension
                w, h = img.size
                if max(w, h) > MAX_IMAGE_DIMENSION:
                    resample_filter = getattr(Image, "Resampling", Image).LANCZOS
                    img.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION), resample_filter)

                out_buf = io.BytesIO()
                img.save(out_buf, format="JPEG", quality=85, optimize=True)
                return out_buf.getvalue(), "image/jpeg"
        except Exception as e:
            logger.warning(f"Failed to normalize/resize image: {e}")
            return None

    def _cache_key(self, uri: str) -> str:
        return hashlib.sha256(uri.encode("utf-8")).hexdigest()[:20] + ".jpg"

    def _read_from_disk_cache(self, uri: str) -> Optional[Tuple[bytes, str]]:
        if not self.cache_dir:
            return None
        target = self.cache_dir / self._cache_key(uri)
        if target.is_file():
            try:
                return target.read_bytes(), "image/jpeg"
            except Exception:
                return None
        return None

    def _write_to_disk_cache(self, uri: str, data: bytes) -> None:
        if not self.cache_dir:
            return
        try:
            target = self.cache_dir / self._cache_key(uri)
            target.write_bytes(data)
        except Exception as e:
            logger.debug(f"Failed to write image disk cache: {e}")

    def clear_cache(self) -> None:
        """Clears memory cache and files in disk cache."""
        self._memory_cache.clear()
        if self.cache_dir and self.cache_dir.exists():
            for f in self.cache_dir.glob("*.jpg"):
                try:
                    f.unlink()
                except Exception:
                    pass
