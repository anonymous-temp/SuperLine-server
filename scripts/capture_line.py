#!/usr/bin/env python3
"""Render Line frames with the lab's Playwright Chromium and pipe them to ffmpeg."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


REPLAY_PATH = "/static/line/space/dev/replay.html"
MEMORY_PATH = "/m/ring"


class CaptureError(Exception):
    """A fixed diagnostic safe to display when the input URL contains a token."""


class CaptureParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse can echo the supplied values, including the navigation URL.
        self.print_usage(sys.stderr)
        self.exit(2, "参数有误，请用 --help 查看参数格式。\n")


def capture_url(url, token_file, replay, *, memory_patient=None):
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            raise ValueError
        _ = parts.port
        query = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        raise CaptureError("--url 需要有效的 HTTP 或 HTTPS 地址。") from None
    token = next((value for key, value in query if key == "k"), "")
    if token_file is not None:
        try:
            token = token_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise CaptureError("无法读取操作员令牌文件。") from None
    if not token:
        raise CaptureError("请在网址中提供 k 参数，或使用 --operator-token-file。")
    remove = {"k", "capture"}
    if memory_patient is not None:
        if not re.fullmatch(r"P[0-9]{6}", memory_patient):
            raise CaptureError("--patient 需要形如 P000001 的编号。")
        remove.add("patient")
        parts = parts._replace(path=MEMORY_PATH)
    if replay:
        remove.update(("mode", "script"))
    query = [(key, value) for key, value in query if key not in remove]
    query.extend((("k", token), ("capture", "1")))
    if memory_patient is not None:
        query.append(("patient", memory_patient))
    if replay:
        query.append(("script", replay))
    return urlunsplit(parts._replace(path=REPLAY_PATH if replay else parts.path, query=urlencode(query)))


def finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def load_actions(raw):
    if raw is None:
        return []
    try:
        if not raw.lstrip().startswith(("[", "{")):
            raw = Path(raw).read_text(encoding="utf-8")
        rows = json.loads(raw)
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            raise ValueError
        actions = []
        for row in rows:
            at, action, arg = row["t"], row["do"], row["arg"]
            if not finite_number(at) or at < 0:
                raise ValueError
            if action == "click":
                if isinstance(arg, dict):
                    arg = [arg["x"], arg["y"]]
                if not isinstance(arg, list) or len(arg) != 2 or not all(finite_number(x) and x >= 0 for x in arg):
                    raise ValueError
            elif action == "flyTo":
                if not isinstance(arg, str) or not re.fullmatch(r"P[0-9]{6}", arg):
                    raise ValueError
            elif action != "eval" or not isinstance(arg, str) or not arg.strip():
                raise ValueError
            actions.append({"t": at, "do": action, "arg": arg})
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, OverflowError):
        raise CaptureError("--actions 需要包含有效时间和操作的 JSON 对象或数组。") from None
    return sorted(actions, key=lambda action: action["t"])


def parse_args(argv=None):
    parser = CaptureParser(description="逐帧录制 Line 星图并合成 MP4。", allow_abbrev=False)
    parser.add_argument("--url", required=True, help="Line 星图网址，可包含操作员令牌")
    parser.add_argument("--page", choices=("line", "memory"), default="line", help="录哪一页：星图或记忆星环")
    parser.add_argument("--patient", help="记忆星环要看的患者编号（--page memory 时必填）")
    parser.add_argument("--operator-token-file", type=Path, help="操作员令牌文件")
    parser.add_argument("--size", default="1280x720", help="输出宽度与高度，均为偶数")
    parser.add_argument("--fps", default=30, type=int, help="输出帧率，默认为 30")
    parser.add_argument("--scale", default=1, type=int, choices=(1, 2, 3),
                        help="像素密度：页面按 输出尺寸÷倍数 排版、按倍数出图（例如 --size 3840x2160 --scale 2 即 1920 版式的 4K 画面）")
    duration = parser.add_mutually_exclusive_group(required=True)
    duration.add_argument("--seconds", type=float, help="录制时长，单位为秒")
    duration.add_argument("--tour", action="store_true", help="从启动一键巡游录到结束")
    duration.add_argument("--replay", choices=("seven-motions", "guided-tour", "world"), help="录制指定回放脚本")
    parser.add_argument("--actions", help="定时操作 JSON，可传文本或文件路径")
    parser.add_argument("--out", type=Path, required=True, help="输出 MP4 路径")
    args = parser.parse_args(argv)
    try:
        size = re.fullmatch(r"([0-9]+)x([0-9]+)", args.size)
        if not size:
            raise CaptureError("--size 格式为 1280x720，宽高均须为正偶数。")
        args.size = tuple(int(side) for side in size.groups())
        if any(side < 2 or side % 2 for side in args.size):
            raise CaptureError("--size 的宽高均须为正偶数。")
        if any(side % (2 * args.scale) for side in args.size):
            raise CaptureError("--size 的宽高须能被 2×--scale 整除。")
        if args.fps < 1:
            raise CaptureError("--fps 须为正整数。")
        if args.seconds is not None and (args.seconds <= 0 or not math.isfinite(args.seconds * args.fps)):
            raise CaptureError("--seconds 须为有限正数。")
        if args.out.suffix.lower() != ".mp4":
            raise CaptureError("--out 须指定 .mp4 文件。")
        args.actions = load_actions(args.actions)
        if args.page == "memory" and (args.patient is None or args.replay or args.tour):
            raise CaptureError("--page memory 需要 --patient，并用 --seconds 指定时长。")
        args.url = capture_url(args.url, args.operator_token_file, args.replay,
                               memory_patient=args.patient if args.page == "memory" else None)
    except CaptureError as error:
        parser.exit(2, f"{error}\n")
    except (ValueError, OverflowError):
        parser.error("invalid number")
    return args


def ffmpeg_command(fps, output):
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "image2pipe", "-framerate", str(fps),
        "-c:v", "png", "-i", "pipe:0", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "16",
        "-movflags", "+faststart", str(output),
    ]


def timed_call(page, expression, arg=None):
    return page.evaluate(f"""async (arg) => {{
        let timer;
        try {{
            await Promise.race([{expression}, new Promise((_, reject) => {{
                timer = setTimeout(() => reject(new Error('Capture timed out')), 120000);
            }})]);
        }} finally {{
            clearTimeout(timer);
        }}
    }}""", arg)


def perform_action(page, action):
    operation, arg = action["do"], action["arg"]
    if operation == "click":
        page.mouse.click(*arg)
    elif operation == "flyTo":
        page.evaluate("(id) => { void window.__lineCapture.flyTo(id); }", arg)
    else:
        page.evaluate("(source) => { (0, eval)(source); }", arg)


def capture_frames(page, args, write_frame):
    page.wait_for_function("() => Boolean(window.__lineCapture)", polling=50, timeout=300_000)
    timed_call(page, "window.__lineCapture.ready()")
    if args.tour:
        page.evaluate("() => { void window.__lineCapture.tour(); }")
    status_key = "tour" if args.tour else "replay" if args.replay else None
    frame_limit = max(1, math.ceil(args.seconds * args.fps)) if args.seconds is not None else None
    duration = 1000 / args.fps
    frame_count = 0
    action_index = 0
    marks = []
    while frame_limit is None or frame_count < frame_limit:
        frame_time = (frame_count + 1) / args.fps
        while action_index < len(args.actions) and args.actions[action_index]["t"] <= frame_time:
            perform_action(page, args.actions[action_index])
            action_index += 1
        timed_call(page, "window.__lineCapture.step(arg)", duration)
        write_frame(page.screenshot(type="png", scale="device"))
        frame_count += 1
        if status_key:
            state = page.evaluate("() => window.__lineCapture.state()")
            step = state.get("replayStep")
            if step is not None and (not marks or marks[-1]["step"] != step):
                marks.append({"step": step, "frame": frame_count, "seconds": round(frame_count / args.fps, 3)})
            status = state.get(status_key)
            if status == "complete":
                break
            if status not in {"loading", "running"}:
                raise CaptureError("巡游或回放提前中断。")
    if marks:
        # Where each replay step starts, so a recording can be cut into one clip per motion.
        Path(str(args.out) + ".steps.json").write_text(json.dumps(marks), encoding="utf-8")
    return frame_count


def record(args):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise CaptureError("无法导入 Playwright，请使用实验机的录制虚拟环境。") from None
    if args.out.exists():
        raise CaptureError("输出文件已存在，请更换 --out 路径。")
    with tempfile.TemporaryDirectory(dir=args.out.parent) as directory:
        staging = Path(directory, "capture.mp4").absolute()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(args=[
                "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
            ])
            try:
                width, height = args.size
                page = browser.new_page(viewport={"width": width // args.scale, "height": height // args.scale},
                                        device_scale_factor=args.scale)
                # The operator entry sets the session cookie that the page's own scripts and styles need.
                parts = urlsplit(args.url)
                token = next((value for key, value in parse_qsl(parts.query) if key == "k"), "")
                page.goto(urlunsplit(parts._replace(path="/line", query=urlencode({"k": token}), fragment="")),
                          wait_until="domcontentloaded")
                page.goto(args.url, wait_until="domcontentloaded")
                try:
                    encoder = subprocess.Popen(ffmpeg_command(args.fps, staging), stdin=subprocess.PIPE)
                except FileNotFoundError:
                    raise CaptureError("找不到系统 ffmpeg。") from None
                with encoder:
                    try:
                        frames = capture_frames(page, args, encoder.stdin.write)
                        encoder.stdin.close()
                        if encoder.wait():
                            raise CaptureError("ffmpeg 合成失败。")
                    except BaseException:
                        encoder.kill()
                        raise
            finally:
                browser.close()
        os.link(staging, args.out)
    return frames


def main(argv=None):
    args = parse_args(argv)
    started = time.monotonic()
    try:
        frames = record(args)
    except CaptureError as error:
        print(error, file=sys.stderr)
        return 1
    except BrokenPipeError:
        print("ffmpeg 在录制结束前关闭了输入。", file=sys.stderr)
        return 1
    except Exception:
        # Playwright may include the full navigation URL in exceptions.
        print("录制失败，请检查星图地址、操作员授权和输出路径。", file=sys.stderr)
        return 1
    print(f"共录制 {frames} 帧，用时 {time.monotonic() - started:.2f} 秒。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
