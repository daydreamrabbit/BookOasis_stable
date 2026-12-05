"""Compatibility names for callers of the old media cache module."""

from utils.stream_cache import (
    BASE_DIR,
    DISK_CACHE_DIR,
    DISK_CACHE_MAX_BYTES,
    DISK_CACHE_MAX_FILES,
    IMAGE_CACHE_MAX_BYTES,
    PREFETCH_AHEAD,
    ZIP_CACHE_CAPACITY,
    DiskCacheManager,
    LRUCache,
    SizedLRUCache,
    disk_cache_manager,
    image_cache,
    namelist_cache,
    zip_cache,
)
