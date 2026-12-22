import cloudinary
import cloudinary.uploader
from flask import current_app
from urllib.parse import unquote, urlsplit, urlunsplit
from pathlib import Path
from uuid import uuid4
from werkzeug.utils import secure_filename


def cloudinary_thumbnail_url(image_url, width=320, height=320):
    """Return a lightweight Cloudinary crop without changing the stored URL."""
    value = str(image_url or "").strip()
    if not value:
        return ""

    parsed = urlsplit(value)
    if parsed.netloc.lower() != "res.cloudinary.com":
        return value

    marker = "/image/upload/"
    if marker not in parsed.path:
        return value

    prefix, remainder = parsed.path.split(marker, 1)
    first_segment = remainder.split("/", 1)[0]
    if first_segment.startswith(("c_", "w_", "h_", "q_", "f_", "t_")):
        return value

    transform = f"c_fill,w_{int(width)},h_{int(height)},q_auto,f_auto"
    path = f"{prefix}{marker}{transform}/{remainder}"
    return urlunsplit(parsed._replace(path=path))


def upload_image(file, folder):
    """Upload file to Cloudinary with error handling"""
    try:
        # Check that Cloudinary has a complete configuration, not just a
        # cloud name left over from an incomplete local environment file.
        cloudinary_configured = all(
            current_app.config.get(key)
            for key in ("CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET")
        )
        if not cloudinary_configured:
            # Local development must remain usable without a third-party
            # storage account. Production still requires Cloudinary so that
            # uploaded assets are not lost on an ephemeral filesystem.
            if not current_app.config.get("AUTO_INIT_DB", True):
                raise ValueError("Cloudinary is not configured")
            original_name = secure_filename(getattr(file, "filename", "") or "upload")
            suffix = Path(original_name).suffix.lower()
            if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
                raise ValueError("Unsupported image type")
            clean_folder = "/".join(
                part for part in str(folder or "uploads").replace("\\", "/").split("/")
                if part and part not in {".", ".."}
            )
            upload_root = Path(current_app.static_folder) / "uploads" / clean_folder
            upload_root.mkdir(parents=True, exist_ok=True)
            destination = upload_root / f"{uuid4().hex}{suffix}"
            file.stream.seek(0)
            file.save(destination)
            return f"/uploads/{clean_folder}/{destination.name}"
        
        cloudinary.config(
            cloud_name=current_app.config["CLOUDINARY_CLOUD_NAME"],
            api_key=current_app.config["CLOUDINARY_API_KEY"],
            api_secret=current_app.config["CLOUDINARY_API_SECRET"],
            secure=True,
        )

        # Determine resource type based on file content type
        content_type = getattr(file, 'content_type', 'application/octet-stream')
        if content_type.startswith('image'):
            resource_type = 'image'
        elif content_type.startswith('video'):
            resource_type = 'video'
        elif content_type.startswith('audio'):
            resource_type = 'video'  # Cloudinary uses 'video' for audio too
        else:
            resource_type = 'auto'  # Let Cloudinary auto-detect

        result = cloudinary.uploader.upload(
            file,
            folder=folder,
            resource_type=resource_type
        )

        return result["secure_url"]
    except Exception as e:
        # Log the error but don't crash the application
        current_app.logger.error(f"Cloudinary upload failed: {str(e)}")
        raise


def delete_image(image_url):
    """Delete an image uploaded by this app from Cloudinary."""
    if not image_url or not current_app.config.get("CLOUDINARY_CLOUD_NAME"):
        return False

    parsed = urlsplit(image_url)
    if parsed.netloc.lower() != "res.cloudinary.com":
        return False

    marker = "/image/upload/"
    if marker not in parsed.path:
        return False
    public_id = parsed.path.split(marker, 1)[1].strip("/")
    parts = public_id.split("/")
    if parts and parts[0].startswith("v") and parts[0][1:].isdigit():
        parts.pop(0)
    public_id = unquote("/".join(parts))
    if "." in public_id.rsplit("/", 1)[-1]:
        public_id = public_id.rsplit(".", 1)[0]
    if not public_id:
        return False

    cloudinary.config(
        cloud_name=current_app.config["CLOUDINARY_CLOUD_NAME"],
        api_key=current_app.config["CLOUDINARY_API_KEY"],
        api_secret=current_app.config["CLOUDINARY_API_SECRET"],
        secure=True,
    )
    result = cloudinary.uploader.destroy(public_id, resource_type="image", invalidate=True)
    return result.get("result") in {"ok", "not found"}
