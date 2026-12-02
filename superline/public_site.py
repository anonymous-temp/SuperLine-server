"""Public downloads, release metadata and legal documents."""
import io
import json
import logging
import re
from datetime import datetime
from html import escape
from urllib.parse import urljoin, urlsplit

import segno
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .config import CONFIG, ROOT

LEGAL_VERSION = "2026-12-02.2"
TEMPLATES = ROOT / "superline" / "site_templates"
ASSETS = ROOT / "web" / "site"
DOWNLOAD_PATH = re.compile(r"/download/[a-zA-Z0-9._-]+\.apk")
log = logging.getLogger(__name__)


def release():
    try:
        record = json.loads(CONFIG.release_manifest.read_text(encoding="utf-8"))
        fields = ("version_name", "version_code", "min_supported_code", "url", "sha256", "size_bytes", "notes",
                  "published_at", "legal_version")
        if not isinstance(record, dict):
            raise ValueError
        record = {key: record[key] for key in fields}
        if record["version_code"] == 0 and not record["url"]:
            return None  # The checked-in manifest declares that no artifact is published.
        for key in ("version_name", "url", "sha256", "published_at", "legal_version"):
            if not isinstance(record[key], str) or not record[key].strip():
                raise ValueError
        for key in ("version_code", "min_supported_code", "size_bytes"):
            if type(record[key]) is not int or record[key] <= 0:
                raise ValueError
        if (record["min_supported_code"] > record["version_code"] or record["legal_version"] != LEGAL_VERSION
                or not re.fullmatch(r"[a-fA-F0-9]{64}", record["sha256"])
                or not isinstance(record["notes"], list) or any(not isinstance(note, str) for note in record["notes"])):
            raise ValueError
        if datetime.fromisoformat(record["published_at"]).utcoffset() is None:
            raise ValueError
        url = urlsplit(record["url"])
        if (not DOWNLOAD_PATH.fullmatch(url.path) or url.query or url.fragment
                or (url.scheme or url.netloc) and f"{url.scheme}://{url.netloc}" not in CONFIG.public_bases
                or (not url.netloc and record["url"] != url.path)):
            raise ValueError
        return record
    except (OSError, ValueError, KeyError, RecursionError):
        log.warning("Release manifest is missing or invalid")
        return None


def _unpublished():
    return JSONResponse({"error": {"code": "release_unavailable", "message": "下载暂未开放。"}},
                        status_code=503, headers={"Cache-Control": "no-store"})


async def version(request):
    record = release()
    return JSONResponse(record, headers={"Cache-Control": "no-cache"}) if record else _unpublished()


async def legal_version(request):
    # Android 1.0.1 reads version; retain legal_version for existing API consumers.
    return JSONResponse({"version": LEGAL_VERSION, "legal_version": LEGAL_VERSION}, headers={"Cache-Control": "no-cache"})


async def download_qr(request):
    record = release()
    if not record:
        return _unpublished()
    url = urljoin(CONFIG.public_base_for(request) + "/", record["url"])
    image = io.BytesIO()
    segno.make_qr(url, error="m").save(image, kind="svg", scale=4, light="white", xmldecl=False)
    return Response(image.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})


async def home(request):
    record = release()
    if record:
        download = f"""
        <div>
          <a class="button" href="{escape(record['url'])}">下载 Android 安装包</a>
          <p class="version">版本 {escape(record['version_name'])} · {record['size_bytes'] / 1024**2:.2f} MiB</p>
        </div>
        <figure class="scan">
          <img src="/download-qr.svg" width="120" height="120" alt="Android 安装包下载二维码">
          <figcaption>用手机扫码下载</figcaption>
        </figure>"""
        checksum = f'<p class="checksum">SHA-256 <code>{record["sha256"]}</code></p>'
    else:
        download = '<p class="version" role="status">Android 安装包暂未发布。</p>'
        checksum = ""
    if CONFIG.site_media_at_edge or (ASSETS / "super-line.mp4").is_file():
        poster = ' poster="/static/site/super-line-poster.jpg"' if CONFIG.site_media_at_edge or (ASSETS / "super-line-poster.jpg").is_file() else ""
        video = f'<video controls playsinline preload="metadata"{poster} aria-label="SuperLine 产品视频">' \
                '<source src="/static/site/super-line.mp4" type="video/mp4">你的浏览器暂时无法播放此视频。</video>'
    else:
        video = '<div class="video-placeholder">产品视频暂未上线</div>'
    template = (TEMPLATES / "index.html").read_text(encoding="utf-8")
    # Use one pass so data read from the manifest cannot introduce template markers.
    slots = {"video": video, "download": download, "checksum": checksum}
    return HTMLResponse(re.sub(r"<!-- (video|download|checksum) -->", lambda match: slots[match[1]], template),
                        headers={"Cache-Control": "no-cache"})


SMS_PROVIDER_NAMES = {"tencent": "腾讯云", "aliyun": "阿里云"}


def _sms_slots():
    """The privacy text on sign-in by mobile number, present only while that sign-in is offered.

    TODO(release): this text appears without a new LEGAL_VERSION; bump the version (and the release manifest's
    legal_version) in the release that switches a provider on, so people consent to the text that names it.
    """
    from . import phone_login

    if not phone_login.available():
        return {"sms-login": "", "sms-processor": ""}
    provider = SMS_PROVIDER_NAMES.get(CONFIG.sms_provider, "短信服务商")
    return {
        "sms-login": "<li><strong>手机号。</strong>你用手机号登录或绑定手机号时，我们把验证码短信发到这个号码。服务端不保存"
                     "手机号原文，只保存用于登录查找的加密摘要和打码后的号码（例如 138****1234）；验证码只保存摘要，5 分钟后"
                     "失效。注销账号时一并删除。</li>",
        "sms-processor": f"验证码短信由{provider}短信服务发送，发送时提供手机号和验证码。",
    }


def _legal_page(name):
    async def page(request):
        template = (TEMPLATES / f"{name}.html").read_text(encoding="utf-8").replace("{{legal_version}}", LEGAL_VERSION)
        if name == "privacy":
            slots = _sms_slots()
            template = re.sub(r"<!-- (sms-login|sms-processor) -->", lambda match: slots[match[1]], template)
        return HTMLResponse(template, headers={"Cache-Control": "no-cache"})
    return page


def routes():
    return [Route("/", home), Route("/download-qr.svg", download_qr), Route("/app/v1/version", version),
            Route("/legal/version", legal_version), Route("/legal/privacy", _legal_page("privacy")),
            Route("/legal/terms", _legal_page("terms"))]
