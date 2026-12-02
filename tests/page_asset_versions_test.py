"""Page assets are served `immutable` for a year under `?v=<version>`, so a phone's web view keeps the old file until the
version moves. Changing an asset without moving its version is invisible to everyone who opened the page before
(seen 2026-12-02: the course map's new button stayed hidden behind a cached course.js?v=1; api.js and memory.js had
changed on 11-29 under the same v=6). The pins below hold each asset's version with its content; update both together.
"""
import hashlib
import json
import re

from superline import pages
from superline.config import ROOT

PINS = ROOT / "tests" / "data" / "page_asset_digests.json"
ASSETS = ROOT / "web" / "m"


def test_an_asset_changes_only_with_its_version():
    pins = json.loads(PINS.read_text())
    stale, moved = [], []
    for path in sorted(ASSETS.iterdir()):
        if path.suffix not in (".js", ".css"):
            continue
        version = pages.ASSET_VERSIONS.get(path.name, pages.ASSET_VERSION)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        pin = pins.get(path.name)
        if pin is None or pin["version"] != version:
            moved.append(f"{path.name}: version {version} has no pin; set it to {{version: {version}, sha256: {digest}}}")
        elif pin["sha256"] != digest:
            stale.append(f"{path.name}: content changed under v={version}; move its version (and every ?v= that names it)")
    assert not stale, "\n".join(stale)
    assert not moved, "\n".join(moved)


def test_every_reference_names_the_served_version():
    wanted = {name: pages.ASSET_VERSIONS.get(name, pages.ASSET_VERSION)
              for name in (p.name for p in ASSETS.iterdir() if p.suffix in (".js", ".css"))}
    wrong = []
    for path in sorted(ASSETS.iterdir()):
        if path.suffix not in (".html", ".js"):
            continue
        for name, version in re.findall(r"([\w-]+\.(?:js|css))\?v=(\w+)", path.read_text()):
            if name in wanted and version != wanted[name]:
                wrong.append(f"{path.name} names {name}?v={version}, served as v={wanted[name]}")
    assert not wrong, "\n".join(wrong)
