"""Shared HTML-to-PDF rendering for printable reports."""

import os
import re
import shutil
import subprocess
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlparse

from flask import abort, current_app


_CHROME_BINARY = None
_CHROME_BINARY_LOOKED_UP = False


def _strip_server_pdf_scripts(html_text):
    """Remove browser-only scripts from HTML sent to the PDF renderer."""
    return re.sub(
        r"<script\b[^>]*>.*?</script\s*>",
        "",
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )


def _localize_static_assets(html_text):
    """Resolve same-app static files from disk while Chromium renders a PDF.

    Fetching ``/static/...`` back through the public domain turns every PDF
    render into extra HTTP requests.  On a busy deployment those requests can
    queue behind the very worker creating the report.  Only known local static
    paths are converted; external images and links remain untouched.
    """
    static_root = Path(current_app.static_folder).resolve()

    def replace(match):
        quote, raw_path = match.group(1), match.group(2)
        relative_path = unquote(raw_path.split("?", 1)[0].split("#", 1)[0]).lstrip("/")
        if not relative_path.startswith("static/"):
            return match.group(0)
        asset_path = (static_root / relative_path[len("static/"):]).resolve()
        if static_root not in asset_path.parents or not asset_path.is_file():
            return match.group(0)
        return f"={quote}{asset_path.as_uri()}{quote}"

    # Handles href/src attributes produced by url_for, without touching user
    # content or third-party URLs.
    localized = re.sub(
        r"=([\"'])(/static/[^\"']+)\1",
        replace,
        html_text,
        flags=re.IGNORECASE,
    )
    return localized


def _find_chrome_binary():
    """Resolve Chromium once per worker instead of once per PDF request."""
    global _CHROME_BINARY, _CHROME_BINARY_LOOKED_UP
    if _CHROME_BINARY_LOOKED_UP:
        return _CHROME_BINARY

    candidates = [
        os.environ.get("CHROME_BIN"),
        os.environ.get("CHROMIUM_BIN"),
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("msedge"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    _CHROME_BINARY = next(
        (candidate for candidate in candidates if candidate and Path(candidate).exists()),
        None,
    )
    _CHROME_BINARY_LOOKED_UP = True
    return _CHROME_BINARY


def _fallback_html_to_pdf(html_text):
    """Render with xhtml2pdf when Chromium is unavailable or exits early."""
    from xhtml2pdf import pisa

    pdf_buffer = BytesIO()

    def resolve_asset(uri, _relative_to):
        if uri.startswith("data:"):
            return uri
        parsed = urlparse(uri)
        if parsed.scheme in ("http", "https"):
            return uri
        path = unquote(parsed.path).lstrip("/")
        if path.startswith("static/"):
            path = path[len("static/"):]
        else:
            return uri
        static_root = Path(current_app.static_folder).resolve()
        asset_path = (static_root / path).resolve()
        if static_root in asset_path.parents and asset_path.is_file():
            return str(asset_path)
        return uri

    result = pisa.CreatePDF(
        html_text,
        dest=pdf_buffer,
        encoding="UTF-8",
        capacity=100 * 1024 * 1024,
        link_callback=resolve_asset,
    )
    if result.err:
        abort(500, description="PDF-ga warbixinta lama abuuri karin.")
    return pdf_buffer.getvalue()


def html_report_to_pdf(html_text, base_url, fallback_pdf_factory=None):
    """Render HTML as PDF, preferring Chromium for print CSS fidelity.

    ``fallback_pdf_factory`` lets a caller provide a deterministic PDF builder
    for deployments where Chromium is not installed.  This is intentionally
    opt-in so existing report types keep their current renderer behaviour.
    """
    html_text = _strip_server_pdf_scripts(html_text)
    chrome = _find_chrome_binary()
    if chrome:
        html_text = _localize_static_assets(html_text)
        with TemporaryDirectory(prefix="sultaan-report-pdf-") as temp_dir:
            html_path = Path(temp_dir) / "report.html"
            pdf_path = Path(temp_dir) / "report.pdf"
            profile_path = Path(temp_dir) / "chrome-profile"
            html_path.write_text(
                html_text.replace("<head>", f'<head><base href="{base_url}">', 1),
                encoding="utf-8",
            )
            try:
                subprocess.run(
                    [
                        chrome,
                        "--headless=new",
                        "--disable-gpu",
                        "--disable-dev-shm-usage",
                        "--disable-background-networking",
                        "--disable-javascript",
                        "--disable-component-update",
                        "--disable-default-apps",
                        "--disable-extensions",
                        "--no-first-run",
                        "--no-sandbox",
                        "--no-pdf-header-footer",
                        f"--user-data-dir={profile_path}",
                        f"--print-to-pdf={pdf_path}",
                        html_path.as_uri(),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=25,
                )
                return pdf_path.read_bytes()
            except (OSError, subprocess.SubprocessError) as exc:
                current_app.logger.warning(
                    "Chromium PDF renderer failed; using xhtml2pdf fallback: %s",
                    type(exc).__name__,
                )

    if fallback_pdf_factory is not None:
        try:
            return fallback_pdf_factory()
        except Exception:
            current_app.logger.exception("Deterministic PDF fallback failed")

    return _fallback_html_to_pdf(html_text)


def html_report_to_png(html_text, base_url, fallback_pdf_factory=None):
    """Render the canonical report sheet to a PNG with the print CSS intact.

    Client-side html2canvas can race the stylesheet load and produce a raw,
    unstyled document. Use a real Chromium renderer on the server and capture
    a fixed A4-sized viewport instead.
    """
    html_text = _strip_server_pdf_scripts(html_text)
    chrome = _find_chrome_binary()

    html_text = _localize_static_assets(html_text)
    # The report sheet is 202mm x 289mm. Pin the viewport to that sheet so the
    # PNG contains the report only, without the page background or scrollbars.
    capture_css = """
    <style id="server-png-capture">
      html, body { width: 202mm !important; height: 289mm !important; min-height: 0 !important; margin: 0 !important; overflow: hidden !important; background: #fff !important; }
      .sheet { margin: 0 !important; }
    </style>
    """
    html_text = html_text.replace("</head>", capture_css + "</head>", 1)

    with TemporaryDirectory(prefix="sultaan-report-png-") as temp_dir:
        html_path = Path(temp_dir) / "report.html"
        png_path = Path(temp_dir) / "report.png"
        profile_path = Path(temp_dir) / "chrome-profile"
        html_path.write_text(
            html_text.replace("<head>", f'<head><base href="{base_url}">', 1),
            encoding="utf-8",
        )
        if chrome:
            try:
                subprocess.run(
                    [
                        chrome,
                        "--headless=new",
                        "--disable-gpu",
                        "--disable-dev-shm-usage",
                        "--disable-background-networking",
                        "--disable-component-update",
                        "--disable-default-apps",
                        "--disable-extensions",
                        "--no-first-run",
                        "--no-sandbox",
                        "--hide-scrollbars",
                        "--force-device-scale-factor=1",
                        "--window-size=764,1093",
                        "--virtual-time-budget=1200",
                        f"--user-data-dir={profile_path}",
                        f"--screenshot={png_path}",
                        html_path.as_uri(),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                )
                if not png_path.is_file() or png_path.stat().st_size < 1024:
                    raise RuntimeError("Chromium did not produce a valid report PNG")
                return png_path.read_bytes()
            except (OSError, subprocess.SubprocessError) as exc:
                current_app.logger.warning(
                    "System Chromium report PNG capture failed: %s",
                    type(exc).__name__,
                )

        # Render's production service uses the Playwright-managed Chromium
        # binary installed by Procfile. It follows the same CSS layout as the
        # browser print view and avoids the raw html2canvas fallback entirely.
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            sync_playwright = None
        if sync_playwright:
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(
                        headless=True,
                        args=["--no-sandbox", "--disable-dev-shm-usage"],
                    )
                    page = browser.new_page(
                        viewport={"width": 764, "height": 1093},
                        device_scale_factor=1,
                    )
                    page.goto(
                        html_path.as_uri(),
                        wait_until="networkidle",
                        timeout=30_000,
                    )
                    page.screenshot(
                        path=str(png_path),
                        full_page=False,
                        animations="disabled",
                    )
                    browser.close()
                if not png_path.is_file() or png_path.stat().st_size < 1024:
                    raise RuntimeError("Playwright did not produce a valid report PNG")
                return png_path.read_bytes()
            except Exception:
                current_app.logger.exception("Playwright report PNG capture failed")

    # This is only a last-resort renderer for hosts where the managed browser
    # could not be installed. It still returns a real PNG, never HTML content.
    try:
        import pymupdf
    except ImportError as exc:
        raise RuntimeError("A PNG renderer is not installed") from exc
    pdf_data = html_report_to_pdf(
        html_text,
        base_url,
        fallback_pdf_factory=fallback_pdf_factory,
    )
    with pymupdf.open(stream=pdf_data, filetype="pdf") as document:
        if not document.page_count:
            raise RuntimeError("The report PDF has no pages")
        page = document.load_page(0)
        return page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False).tobytes("png")
