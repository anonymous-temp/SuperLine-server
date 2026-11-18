"""Lab screenshot helper: shot.py <url> <out.png> [--wait S] [--click X,Y] [--wait2 S] [--out2 out2.png] [--size WxH] [--fps]
Software WebGL (SwiftShader). Prints console errors and, with --fps, the page's FPS text if present."""
import argparse, asyncio, sys
from playwright.async_api import async_playwright
ap = argparse.ArgumentParser(); ap.add_argument("url"); ap.add_argument("out"); ap.add_argument("--wait", type=float, default=6)
ap.add_argument("--click"); ap.add_argument("--wait2", type=float, default=4); ap.add_argument("--out2"); ap.add_argument("--size", default="1920x1080")
ap.add_argument("--eval", default=None); ap.add_argument("--mobile", action="store_true")
a = ap.parse_args()
async def main():
    w, h = map(int, a.size.split("x"))
    async with async_playwright() as p:
        b = await p.chromium.launch(args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"])
        ctx = await b.new_context(viewport={"width": w, "height": h}, device_scale_factor=(2 if a.mobile else 1), is_mobile=a.mobile, has_touch=a.mobile)
        pg = await ctx.new_page(); errs = []
        pg.on("console", lambda m: errs.append(f"{m.type}: {m.text}") if m.type in ("error", "warning") else None)
        pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
        await pg.goto(a.url, wait_until="load"); await asyncio.sleep(a.wait)
        await pg.screenshot(path=a.out)
        if a.eval: print("EVAL:", await pg.evaluate(a.eval))
        if a.click:
            x, y = map(float, a.click.split(",")); await pg.mouse.click(x, y); await asyncio.sleep(a.wait2)
            if a.out2: await pg.screenshot(path=a.out2)
            if a.eval: print("EVAL2:", await pg.evaluate(a.eval))
        for e in errs[:15]: print(e)
        await b.close()
asyncio.run(main())
