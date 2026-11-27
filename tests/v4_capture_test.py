import json
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts.capture_line import capture_frames, ffmpeg_command, parse_args


BASE = ["--url", "http://localhost:8791/line/?mode=2d&k=operator-test-value", "--out", "clip.mp4"]


def test_seconds_defaults_and_action_parsing():
    actions = [
        {"t": 3, "do": "flyTo", "arg": "P000043"},
        {"t": 1, "do": "click", "arg": [30, 40]},
        {"t": 1, "do": "eval", "arg": "window.someAction()"},
    ]
    args = parse_args([*BASE, "--seconds", "1.5", "--actions", json.dumps(actions)])
    assert args.size == (1280, 720)
    assert args.fps == 30
    assert args.seconds == 1.5
    assert [action["do"] for action in args.actions] == ["click", "eval", "flyTo"]
    assert parse_qs(urlsplit(args.url).query) == {
        "mode": ["2d"], "k": ["operator-test-value"], "capture": ["1"],
    }


def test_replay_adjusts_url_and_reads_operator_token_file(tmp_path):
    token = tmp_path / "test-token.txt"
    token.write_text("salt+with&chars\n", encoding="utf-8")
    args = parse_args([*BASE, "--operator-token-file", str(token), "--replay", "seven-motions"])
    url = urlsplit(args.url)
    assert url.path == "/static/line/space/dev/replay.html"
    assert parse_qs(url.query) == {"k": ["salt+with&chars"], "capture": ["1"], "script": ["seven-motions"]}


@pytest.mark.parametrize("extra", [[], ["--tour", "--seconds", "2"], ["--seconds", "nan"],
                                   ["--tour", "--size", "1279x720"], ["--tour", "--fps", "0"],
                                   ["--tour", "--actions", '{"t":-1,"do":"eval","arg":"1"}'],
                                   ["--tour", "--actions", '{"t":0,"do":"click","arg":[true,0]}']])
def test_invalid_args_keep_operator_token_out_of_errors(extra, capsys):
    with pytest.raises(SystemExit) as raised:
        parse_args([*BASE, *extra])
    assert raised.value.code == 2
    assert "operator-test-value" not in capsys.readouterr().err


def test_ffmpeg_reads_pngs_from_stdin_and_writes_h264():
    assert ffmpeg_command(30, "video.mp4") == [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "image2pipe", "-framerate", "30",
        "-c:v", "png", "-i", "pipe:0", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "16",
        "-movflags", "+faststart", "video.mp4",
    ]


class FakePage:
    def __init__(self, finish=None):
        self.frames = 0
        self.log = []
        self.finish = finish
        self.status = "idle"
        self.mouse = self

    def wait_for_function(self, expression, **kwargs):
        assert expression == "() => Boolean(window.__lineCapture)"

    def evaluate(self, expression, arg=None):
        api = "window.__lineCapture."
        if f"{api}ready()" in expression:
            self.log.append("ready")
        elif f"{api}step(" in expression:
            self.frames += 1
            self.log.append(("step", arg))
            if self.frames == 2 and self.finish:
                self.status = "complete"
        elif f"{api}state()" in expression:
            return {"tour": self.status, "replay": self.status}
        elif f"{api}tour()" in expression:
            self.log.append("tour")
            self.status = "running"
        elif f"{api}flyTo(" in expression:
            self.log.append(("flyTo", arg))
        else:
            assert "eval" in expression
            self.log.append(("eval", arg))

    def click(self, x, y):
        self.log.append(("click", x, y))

    def screenshot(self, **kwargs):
        assert kwargs == {"type": "png", "scale": "device"}
        self.log.append("screenshot")
        return f"png-{self.frames}".encode()


def test_capture_steps_before_each_png_and_dispatches_timed_actions():
    actions = '[{"t":0,"do":"flyTo","arg":"P000043"},{"t":0.75,"do":"click","arg":{"x":3,"y":4}},' \
              '{"t":0.75,"do":"eval","arg":"window.foo = true"}]'
    args = parse_args([*BASE, "--fps", "2", "--seconds", "1.1", "--actions", actions])
    page = FakePage()
    frames = []
    assert capture_frames(page, args, frames.append) == 3
    assert frames == [b"png-1", b"png-2", b"png-3"]
    assert page.log == ["ready", ("flyTo", "P000043"), ("step", 500), "screenshot",
                        ("click", 3, 4), ("eval", "window.foo = true"), ("step", 500), "screenshot",
                        ("step", 500), "screenshot"]


@pytest.mark.parametrize("selector", [["--tour"], ["--replay", "seven-motions"]])
def test_capture_records_the_final_tour_or_replay_frame(selector):
    args = parse_args([*BASE, *selector])
    page = FakePage(finish=True)
    if args.replay:
        page.status = "running"
    frames = []
    assert capture_frames(page, args, frames.append) == 2
    assert frames[-1] == b"png-2"
    assert ("tour" in page.log) == args.tour
