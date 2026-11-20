"""Authenticated document storage and machine-readable lab extraction."""
import re
import uuid
import zlib

from .. import clock, db, ledger, points
from ..config import CONFIG

MAX_UPLOAD = 10 * 1024 * 1024
SIGNATURES = {
    "application/pdf": b"%PDF-", "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff", "image/webp": b"RIFF",
}
PATTERNS = {
    "x_tpsa": r"总\s*PSA|tPSA|total\s+PSA|PSA",
    "x_testosterone": r"睾酮|testosterone",
    "x_glucose": r"空腹血糖|FPG|GLU|fasting\s+(?:blood\s+)?glucose",
    "point_288": r"肌酐|CR|creatinine",
    "point_289": r"尿素|UREA",
    "point_290": r"尿酸|UA|uric\s+acid",
    "point_278": r"谷丙转氨酶|丙氨酸氨基转移酶|ALT",
    "point_277": r"谷草转氨酶|天门冬氨酸氨基转移酶|AST",
    "point_272": r"总胆固醇|TC|total\s+cholesterol",
    "point_273": r"甘油三酯|TG|triglycerides",
}


def save(patient, mime, content):
    signature = SIGNATURES.get(mime)
    if (signature is None or not content.startswith(signature)
            or (mime == "image/webp" and content[8:12] != b"WEBP")):
        raise ledger.RuleError("invalid_argument", "请上传 PDF、PNG、JPEG 或 WebP 报告")
    if len(content) > MAX_UPLOAD:
        raise ledger.RuleError("invalid_argument", "单个文件最多 10 MB")
    doc_id = "doc_" + uuid.uuid4().hex
    folder = CONFIG.home / "uploads"
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / doc_id
    path.write_bytes(content)
    try:
        db.connect().execute("INSERT INTO uploads VALUES(?,?,?,?,?)", (doc_id, patient, str(path), mime, clock.real.iso()))
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return doc_id


def _pdf_strings(content):
    # Limit extraction to PDF text operators with a direct, unambiguous string encoding.
    for match in re.finditer(rb"(<<[^\r\n]*?>>)?[ \t]*\r?\n?stream\r?\n(.*?)\r?\nendstream", content, re.DOTALL):
        options, stream = match.groups()
        if options and b"/Image" in options:
            continue
        if options and b"/Filter" in options:
            if b"/FlateDecode" not in options:
                continue
            try:
                stream = zlib.decompressobj().decompress(stream, 256 * 1024)
            except zlib.error:
                continue
        for block in re.findall(rb"\bBT\b(.*?)\bET\b", stream, re.DOTALL):
            for string in re.findall(rb"\(((?:\\.|[^\\()])*)\)\s*Tj", block):
                string = re.sub(rb"\\([()\\])", rb"\1", string)
                try:
                    yield string.decode("utf-16" if string.startswith(b"\xfe\xff") else "utf-8")
                except UnicodeError:
                    continue


def extract(path, mime):
    if mime != "application/pdf":
        raise ledger.RuleError("unavailable", "现在无法识别图片中的文字")
    return "\n".join(_pdf_strings(path.read_bytes()))


def recognize(patient, doc_id):
    row = db.connect().execute("SELECT mime FROM uploads WHERE patient=? AND id=?", (patient, doc_id)).fetchone()
    if row is None:
        raise ledger.RuleError("not_found", "找不到这份上传的报告")
    try:
        text = extract(CONFIG.home / "uploads" / doc_id, row["mime"])
    except OSError as exc:
        raise ledger.RuleError("unavailable", "现在读不到这份报告") from exc
    date_match = re.search(
        r"(?:采样日期|采集日期|标本日期|collection\s+date)\s*[:：]?\s*(\d{4}-\d{2}-\d{2})",
        text, re.IGNORECASE,
    )
    collected = ledger.observed(date_match[1]) if date_match else None
    values = []
    text = text.replace("µmol", "umol").replace("μmol", "umol")
    for point, label in PATTERNS.items():
        unit = points.ALL[point].unit
        pattern = rf"(?:^|\n)\s*(?:{label})\s*[:：]?\s*(\d+(?:\.\d+)?)\s*{re.escape(unit)}\b"
        matches = {float(match) for match in re.findall(pattern, text, re.IGNORECASE)}
        if len(matches) == 1:
            value = matches.pop()
            ledger.validate(point, value)
            values.append({"point": point, "value": value, "unit": unit, "observed_at": collected})
    if not values:
        raise ledger.RuleError("unavailable", "现在读不到有明确数值和单位的检验项目")
    return values
