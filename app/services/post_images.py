"""Miniaturas locales de portadas reales, generadas una sola vez por versión."""

import os
import re
import tempfile
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PIL import Image, ImageOps, UnidentifiedImageError

from app.services.facebook_graph import graph_get


GENERIC_COVERS = {"default_cover.jpg", "ig_cover_comuna6.jpg", "ig_cover_malecon.jpg", "ig_cover_ceibas.jpg", "ig_cover_salud.jpg"}
COVERS = Path("static/covers")
THUMBNAILS = Path("static/thumbnails")
META_CDN_DOMAINS = ("fbcdn.net", "cdninstagram.com")
MAX_COVER_BYTES = 8 * 1024 * 1024


class _NoCoverRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_cover_opener = build_opener(_NoCoverRedirects())


def real_image_url(url):
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.path.rsplit("/", 1)[-1].lower() in GENERIC_COVERS or (parsed.hostname or "").endswith("unsplash.com"):
        return None
    if not parsed.scheme:
        safe_local = re.fullmatch(r"/assets/(?:static/(?:covers|thumbnails)/[A-Za-z0-9_-]+\.jpg|api/v1/meta/post-(?:image|thumbnail)/[A-Za-z0-9_-]+)", parsed.path)
        return url if safe_local and not parsed.netloc and not parsed.fragment else None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return url


def post_image_urls(post_id, cover, asset_base):
    """Use only the exact post's cached image or its recorded real URL."""
    cover = real_image_url(cover)
    source = cached_cover(post_id)
    if source is not None:
        try:
            return (f"{asset_base}/static/covers/{source.name}",
                    f"{asset_base}/api/v1/meta/post-thumbnail/{post_id}?v={source.stat().st_mtime_ns}")
        except OSError:
            pass
    return cover, None


def _cover_path(post_id):
    if not post_id or not re.fullmatch(r"[A-Za-z0-9_-]+", post_id) or f"{post_id.lower()}.jpg" in GENERIC_COVERS:
        return None
    return COVERS / f"{post_id}.jpg"


def cached_cover(post_id):
    path = _cover_path(post_id)
    try:
        return path if path and path.is_file() and path.stat().st_size > 500 else None
    except OSError:
        return None


def cache_cover(post_id, url):
    """Save a bounded image from Meta's CDN as an atomic JPEG."""
    cached = cached_cover(post_id)
    if cached is not None:
        return cached
    target = _cover_path(post_id)
    if target is None or not isinstance(url, str):
        return None

    temporary = None
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        is_meta_cdn = any(host == domain or host.endswith("." + domain) for domain in META_CDN_DOMAINS)
        if parsed.scheme != "https" or not is_meta_cdn or parsed.username or parsed.password or parsed.port not in (None, 443):
            return None
        request = Request(url, headers={"Accept": "image/*"})
        with _cover_opener.open(request, timeout=10) as response:
            if response.headers.get_content_maintype() != "image":
                return None
            content = response.read(MAX_COVER_BYTES + 1)
        if len(content) > MAX_COVER_BYTES:
            return None
        with Image.open(BytesIO(content)) as image:
            if image.width * image.height > 24_000_000:
                return None
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".jpg", delete=False) as output:
                temporary = Path(output.name)
                image.save(output, format="JPEG", quality=85)
        os.replace(temporary, target)
        return target
    except (OSError, ValueError, HTTPException, Image.DecompressionBombError):
        return None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def recover_cover(post_id, network, token):
    """Resolve the original media URL again when a local cover is missing."""
    cached = cached_cover(post_id)
    if cached is not None or not token:
        return cached

    network = (network or "").strip().lower()
    try:
        if network == "facebook" and re.fullmatch(r"\d+(?:_\d+)?", post_id):
            media = graph_get(post_id, token, fields="id,full_picture")
            return cache_cover(post_id, media.get("full_picture")) if media.get("id") == post_id else None
        if network == "instagram" and re.fullmatch(r"IG_\d+", post_id):
            media_id = post_id.removeprefix("IG_")
            media = graph_get(media_id, token, fields="id,media_type,media_url,thumbnail_url")
            field = "thumbnail_url" if media.get("media_type") == "VIDEO" else "media_url"
            return cache_cover(post_id, media.get(field)) if media.get("id") == media_id else None
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def get_thumbnail(post_id):
    source = cached_cover(post_id)
    if source is None:
        return None
    target = THUMBNAILS / f"{post_id}.jpg"
    temporary = None
    try:
        if target.is_file() and target.stat().st_mtime_ns >= source.stat().st_mtime_ns:
            return target
        THUMBNAILS.mkdir(parents=True, exist_ok=True)
        with Image.open(source) as image:
            image = ImageOps.exif_transpose(image).convert("RGB")
            image = ImageOps.fit(image, (480, 300), method=Image.Resampling.LANCZOS)
            with tempfile.NamedTemporaryFile(dir=THUMBNAILS, suffix=".jpg", delete=False) as output:
                temporary = Path(output.name)
                image.save(output, format="JPEG", quality=72, optimize=True)
        os.replace(temporary, target)
        return target
    except (OSError, UnidentifiedImageError):
        return None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
