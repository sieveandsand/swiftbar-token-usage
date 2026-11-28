#!/usr/bin/env python3
"""Render the README showcase GIFs from the plugin's own output.

    python3 docs/tools/render_showcase.py            # writes docs/assets/*.gif

Development only. The plugin never imports this file, and nothing here is a
runtime dependency. It needs Google Chrome (headless, for screenshots) and
ImageMagick 7 (`magick`, to assemble the GIFs).

Every number is deterministic sample data, so the GIFs show no real account.
The menu-bar title images come straight from the plugin's `menu_title()`, and
the dropdown rows come from its `render()`. Only the surrounding desktop,
menu bar and menu chrome are drawn here, in HTML, as a stand-in for macOS.
No network, Keychain, Codex CLI or usage cache is touched.
"""

import argparse
import base64
import html
import importlib.machinery
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PLUGIN = os.path.join(ROOT, "swiftbar-token-usage.5m.py")
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

# Reset times print in local time, so pin the zone for reproducible frames.
os.environ["TZ"] = "America/Los_Angeles"
time.tzset()


def load_plugin(path=PLUGIN):
    loader = importlib.machinery.SourceFileLoader("swiftbar_token_usage_plugin", path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


P = load_plugin()  # replaced by --plugin, before any frame is built

# Fri Nov 27 2026, 9:41 AM local time.
NOW = time.mktime((2026, 11, 27, 9, 41, 0, 0, 0, -1))
MIN, HOUR, DAY = 60, 3600, 86400


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


# --------------------------------------------------------------------------- sample readings
#
# Each reading is shaped like the real API payload and goes through the
# plugin's own parsers, so labels, ordering and plan names match real use.


def claude_reading(observed, five_hour, weekly, fable=None, five_hour_reset=None):
    payload = {
        "five_hour": {"utilization": five_hour,
                      "resets_at": iso(five_hour_reset or NOW + 2 * HOUR + 19 * MIN)},
        "seven_day": {"utilization": weekly, "resets_at": iso(NOW + 4 * DAY + 7 * HOUR + 19 * MIN)},
    }
    if fable is not None:
        payload["limits"] = [{"kind": "weekly_scoped", "percent": fable,
                              "resets_at": iso(NOW + 5 * DAY + 2 * HOUR + 19 * MIN),
                              "scope": {"model": {"display_name": "Fable"}}}]
    return {"data": {"observed_at": observed, "plan": "max", "source": "live",
                     "windows": P.parse_claude_usage(payload)}}


def codex_reading(observed, five_hour, weekly):
    snap = {"limitId": "codex", "planType": "pro",
            "primary": {"usedPercent": five_hour, "windowDurationMins": 300,
                        "resetsAt": int(NOW + 3 * HOUR + 4 * MIN)},
            "secondary": {"usedPercent": weekly, "windowDurationMins": 10080,
                          "resetsAt": int(NOW + 2 * DAY + 11 * HOUR + 49 * MIN)}}
    plan, windows = P.parse_codex_rate_limits({"rateLimitsByLimitId": {"codex": snap}})
    return {"data": {"observed_at": observed, "plan": plan, "source": "live", "windows": windows}}


def state(claude, codex):
    return {"claude": claude, "codex": codex}


# --------------------------------------------------------------------------- SwiftBar output -> HTML


def title_images(st, now):
    """Light and dark PNG data URIs from the plugin's real title line."""
    line = P.menu_title(st, now)
    prefix = "| image="
    if not line.startswith(prefix):
        raise SystemExit("expected an image title, got %r" % line)
    light, dark = line[len(prefix):].split(",")
    return {"light": light, "dark": dark}


def png_width(b64):
    raw = base64.b64decode(b64)
    return int.from_bytes(raw[16:20], "big")


_ANSI_RE = re.compile(r"^\x1b\[38;5;(\d+)m(.*)\x1b\[0m$")
_ANSI_BASIC = ("000000 800000 008000 808000 000080 800080 008080 c0c0c0 "
               "808080 ff0000 00ff00 ffff00 0000ff ff00ff 00ffff ffffff").split()


def xterm256(index):
    """Hex color of an xterm-256 palette index, as SwiftBar draws `38;5;N`."""
    if index < 16:
        return "#" + _ANSI_BASIC[index]
    if index < 232:
        levels = (0, 95, 135, 175, 215, 255)
        index -= 16
        rgb = (levels[index // 36], levels[index // 6 % 6], levels[index % 6])
    else:
        rgb = (8 + 10 * (index - 232),) * 3
    return "#%02x%02x%02x" % rgb


def parse_line(line):
    text, _, params = line.partition(" | ")
    if line.startswith("| "):
        text, params = "", line[2:]
    out = {}
    for token in params.split():
        key, _, value = token.partition("=")
        out[key] = value
    match = _ANSI_RE.match(text) if out.get("ansi") == "true" else None
    if match:  # a row colored with an ANSI escape instead of `color=`
        out["color"] = xterm256(int(match.group(1)))
        text = match.group(2)
    return text, out


def menu_items(st, now, refreshing=False, appearance="dark"):
    """Dropdown rows from the plugin's real render() output (title line dropped)."""
    os.environ["OS_APPEARANCE"] = appearance.title()  # as SwiftBar sets it for plugins
    lines = P.render(st, now, refreshing, title="-").splitlines()[2:]
    items = []
    for line in lines:
        if line == "---":
            items.append({"kind": "sep"})
            continue
        text, params = parse_line(line)
        items.append({"kind": "item", "text": text, "params": params})
    while items and items[-1]["kind"] == "sep":
        items.pop()
    return items


def pick_color(value, appearance):
    if not value:
        return None
    parts = value.split(",")
    return parts[0] if appearance == "light" or len(parts) == 1 else parts[1]


def menu_html(items, appearance, hover=None):
    rows = []
    for index, item in enumerate(items):
        if item["kind"] == "sep":
            rows.append('<div class="sep"></div>')
            continue
        params = item["params"]
        classes = ["row"]
        if params.get("font") == "Menlo":
            classes.append("mono")
        if params.get("size") == "11":
            classes.append("small")
        if params.get("disabled") == "true":
            classes.append("disabled")
        if hover is not None and item["text"] == hover:
            classes.append("hover")
        style = ""
        color = pick_color(params.get("color"), appearance)
        if color:
            style = ' style="color:%s"' % color
        rows.append('<div class="%s"%s>%s</div>' % (" ".join(classes), style, html.escape(item["text"]) or "&nbsp;"))
    return '<div class="menu">%s</div>' % "".join(rows)


CURSOR = ('<svg class="cursor" data-dx="%d" data-dy="%d" width="17" height="25" viewBox="0 0 17 25">'
          '<path d="M1.5 1.5 L1.5 19.5 L6 15.3 L9.2 22.6 L12 21.4 L8.9 14.3 L14.8 14.3 Z" '
          'fill="#111" stroke="#fff" stroke-width="1.4" stroke-linejoin="round"/></svg>')

STATUS_ICONS = (
    # Generic stand-ins for other menu-bar items; not any real app's icon.
    '<svg width="18" height="14" viewBox="0 0 18 14"><rect x="1" y="2.5" width="16" height="9" rx="4.5" '
    'fill="none" stroke="currentColor" stroke-width="1.4"/><circle cx="12.5" cy="7" r="2.6" fill="currentColor"/></svg>',
    '<svg width="16" height="14" viewBox="0 0 16 14"><circle cx="8" cy="7" r="5.6" fill="none" '
    'stroke="currentColor" stroke-width="1.4"/><path d="M8 3.6 V7 L10.4 8.6" fill="none" stroke="currentColor" '
    'stroke-width="1.4" stroke-linecap="round"/></svg>',
)

CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
html, body { width: %(w)dpx; height: %(h)dpx; overflow: hidden; }
body { font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Helvetica Neue", sans-serif;
       -webkit-font-smoothing: antialiased; position: relative; }
.desk { position: absolute; inset: 0; }
.desk.dark { background:
    radial-gradient(120%% 90%% at 12%% 110%%, rgba(123, 63, 228, .55), transparent 60%%),
    radial-gradient(90%% 80%% at 95%% 105%%, rgba(217, 102, 31, .50), transparent 62%%),
    linear-gradient(160deg, #191b2e 0%%, #232036 55%%, #2b1f2c 100%%); }
.desk.light { background:
    radial-gradient(120%% 90%% at 10%% 115%%, rgba(183, 140, 255, .55), transparent 60%%),
    radial-gradient(90%% 85%% at 96%% 110%%, rgba(255, 159, 90, .55), transparent 62%%),
    linear-gradient(160deg, #eef1f8 0%%, #f3eef6 55%%, #f8efe8 100%%); }
.bar { position: absolute; left: 0; right: 0; height: 24px; display: flex; align-items: center;
       justify-content: flex-end; gap: 4px; padding: 0 10px; font-size: 13px; }
.dark .bar { background: rgba(14, 14, 22, .55); color: rgba(255, 255, 255, .92); }
.light .bar { background: rgba(255, 255, 255, .55); color: rgba(0, 0, 0, .85); }
.item { height: 22px; display: flex; align-items: center; padding: 0 6px; border-radius: 5px; }
.item svg { display: block; }
.dark .item.open { background: rgba(255, 255, 255, .20); }
.light .item.open { background: rgba(0, 0, 0, .11); }
.title img { display: block; height: 18px; }
.clock { padding-left: 8px; letter-spacing: .1px; }
.menu { position: absolute; padding: 5px; border-radius: 10px; min-width: 240px;
        backdrop-filter: blur(24px) saturate(160%%); -webkit-backdrop-filter: blur(24px) saturate(160%%); }
.dark .menu { background: rgba(38, 37, 44, .86); color: rgba(255, 255, 255, .88);
              box-shadow: 0 0 0 .5px rgba(255, 255, 255, .16) inset, 0 0 0 .5px rgba(0, 0, 0, .7),
                          0 14px 40px rgba(0, 0, 0, .45); }
.light .menu { background: rgba(244, 243, 246, .90); color: rgba(0, 0, 0, .86);
               box-shadow: 0 0 0 .5px rgba(0, 0, 0, .14), 0 14px 40px rgba(40, 30, 60, .22); }
.row { height: 22px; line-height: 22px; padding: 0 12px 0 14px; font-size: 13.5px; white-space: pre;
       border-radius: 5px; }
.row.mono { font-family: Menlo, monospace; font-size: 12px; height: 18px; line-height: 18px; }
.row.small { font-size: 11px; height: 19px; line-height: 19px; }
.dark .row.disabled:not([style]) { color: rgba(255, 255, 255, .40); }
.light .row.disabled:not([style]) { color: rgba(0, 0, 0, .36); }
.row.hover { background: #2f6fde; color: #fff !important; }
.sep { height: 11px; margin: 0 9px; position: relative; }
.sep::after { content: ""; position: absolute; left: 0; right: 0; top: 5px; height: 1px; }
.dark .sep::after { background: rgba(255, 255, 255, .12); }
.light .sep::after { background: rgba(0, 0, 0, .10); }
.cursor { position: absolute; filter: drop-shadow(0 1px 1.5px rgba(0, 0, 0, .45)); }
.strip { position: absolute; left: 0; right: 0; overflow: hidden; }
.strip .bar { position: absolute; top: 0; zoom: 2; }
.strip .title img { image-rendering: pixelated; }
.tag { position: absolute; font-size: 10.5px; font-weight: 600; letter-spacing: .6px;
       text-transform: uppercase; left: 16px; top: 60px; }
.dark .tag { color: rgba(255, 255, 255, .55); }
.light .tag { color: rgba(0, 0, 0, .45); }
.caption { position: absolute; left: 0; right: 0; bottom: 0; height: 52px; display: flex;
           align-items: center; justify-content: center; gap: 10px; font-size: 15px; font-weight: 600;
           color: #24212c; background: #fbfaf8; border-top: 1px solid rgba(0, 0, 0, .07); }
.caption .note { font-weight: 500; font-size: 13px; color: #8a8494; }
"""


def page(width, height, body):
    return ("<!doctype html><html><head><meta charset='utf-8'><style>%s</style></head>"
            "<body>%s</body></html>" % (CSS % {"w": width, "h": height}, body))


def menu_bar(title_b64, appearance, open_=False, clock="Fri Nov 27  9:41 AM", icons=STATUS_ICONS):
    icons = "".join('<div class="item">%s</div>' % icon for icon in icons)
    return ('<div class="bar"><div class="item title%s"><img src="data:image/png;base64,%s" '
            'width="%d"></div>%s<div class="clock">%s</div></div>'
            % (" open" if open_ else "", title_b64, png_width(title_b64) // P.TITLE_SCALE,
               icons, html.escape(clock).replace("  ", "&nbsp;&nbsp;")))


# --------------------------------------------------------------------------- scenes

HERO_W, HERO_H = 580, 432

# Status menus open under their item, nudged left to stay on screen, as on macOS.
# Cursor positions are relative to the title item, so they follow its width.
PLACE_JS = """<script>
const item = document.querySelector('.title').getBoundingClientRect();
const menu = document.querySelector('.menu');
if (menu) menu.style.left = Math.min(item.left, innerWidth - menu.offsetWidth - 6) + 'px';
const cursor = document.querySelector('.cursor');
cursor.style.left = (item.left + +cursor.dataset.dx) + 'px';
cursor.style.top = (item.top + +cursor.dataset.dy) + 'px';
</script>"""


def hero_frames():
    """Opening the menu starts a refresh (refreshOnOpen); the worker finishes,
    the title updates, and reopening the menu shows the fresh reading."""
    before_at = NOW - 5 * MIN - 20
    before = state(claude_reading(before_at, 36, 12, fable=78), codex_reading(before_at, 14, 31))
    after = state(claude_reading(NOW + 8, 41, 13, fable=79), codex_reading(NOW + 6, 16, 32))
    later = NOW + 25

    def frame(st, now, open_=False, refreshing=False, cursor=(0, 0), hover=None):
        titles = title_images(st, now)
        bar = menu_bar(titles["dark"], "dark", open_)
        menu = ""
        if open_:
            menu = menu_html(menu_items(st, now, refreshing, "dark"), "dark", hover)
            menu = menu.replace('class="menu"', 'class="menu" style="top:27px"', 1)
        body = '<div class="desk dark">%s%s%s</div>%s' % (bar, menu, CURSOR % cursor, PLACE_JS)
        return page(HERO_W, HERO_H, body)

    on_title = (2, 14)
    away = (-40, 150)
    # The first frame is the one shown before the GIF plays, so it has the menu open.
    return [
        (frame(before, NOW, open_=True, refreshing=True, cursor=on_title), 280),
        (frame(before, NOW + 4, cursor=away), 60),
        (frame(after, NOW + 10, cursor=away), 160),
        (frame(after, later, cursor=(10, 70)), 20),
        (frame(after, later, cursor=on_title), 35),
        (frame(after, later, open_=True, cursor=on_title), 400),
        (frame(after, later + 5, cursor=away), 70),
    ]


STRIP_W, STRIP_H = 600, 236
STRIP_ROW = 92  # each strip: the menu bar at 2x (48 px) over a band of wallpaper


def title_frames():
    """The always-visible title across a working day, on light and dark menu bars."""
    def at(hours):
        return NOW + hours * HOUR

    reset_5h = at(6.5)  # the 5-hour window in the sample resets mid-afternoon
    steps = [
        ("Morning: plenty of headroom", at(0),
         state(claude_reading(at(0) - 60, 8, 21, five_hour_reset=reset_5h), codex_reading(at(0) - 60, 3, 12))),
        ("Busy afternoon", at(3),
         state(claude_reading(at(3) - 60, 47, 26, five_hour_reset=reset_5h), codex_reading(at(3) - 60, 22, 15))),
        ("Close to the 5-hour limit", at(6),
         state(claude_reading(at(6) - 60, 92, 33, five_hour_reset=reset_5h), codex_reading(at(6) - 60, 41, 18))),
        ("The 5-hour window just reset", reset_5h + 60,
         state(claude_reading(reset_5h - 120, 94, 33, five_hour_reset=reset_5h),
               codex_reading(reset_5h - 60, 41, 18))),
        ("Fresh reading after the reset", at(6.7),
         state(claude_reading(at(6.7) - 60, 2, 34, five_hour_reset=at(11.6)), codex_reading(at(6.7) - 60, 43, 18))),
        ("Offline: last reading kept, marked *", at(7.3),
         state(claude_reading(at(6.7) - 60, 2, 34, five_hour_reset=at(11.6)), codex_reading(at(6.7) - 60, 43, 18))),
    ]
    frames = []
    for caption, now, st in steps:
        titles = title_images(st, now)
        clock = time.strftime("%I:%M %p", time.localtime(now)).lstrip("0")
        strips = ""
        for i, appearance in enumerate(("light", "dark")):
            bar = menu_bar(titles[appearance], appearance, clock=clock, icons=())
            strips += ('<div class="strip desk %s" style="top:%dpx;height:%dpx">%s'
                       '<div class="tag">%s menu bar · magnified 2×</div></div>'
                       % (appearance, i * STRIP_ROW, STRIP_ROW, bar, appearance.title()))
        body = strips + '<div class="caption">%s<span class="note">sample data</span></div>' % html.escape(caption)
        frames.append((page(STRIP_W, STRIP_H, body), 170))
    return frames


# --------------------------------------------------------------------------- capture & assembly


def capture(chrome, html_path, png_path, width, height, scale, profile):
    subprocess.run([chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
                    "--no-default-browser-check", "--user-data-dir=" + profile,
                    "--force-device-scale-factor=%g" % scale, "--window-size=%d,%d" % (width, height),
                    "--screenshot=" + png_path, "file://" + html_path],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)


def build_gif(name, frames, width, height, args, workdir, profile):
    pngs = []
    for index, (doc, delay) in enumerate(frames):
        html_path = os.path.join(workdir, "%s-%02d.html" % (name, index))
        png_path = os.path.join(workdir, "%s-%02d.png" % (name, index))
        with open(html_path, "w", encoding="utf-8") as fh:
            fh.write(doc)
        capture(args.chrome, html_path, png_path, width, height, args.scale, profile)
        pngs.append((png_path, delay))
    out = os.path.join(args.out, name + ".gif")
    cmd = [args.magick]
    for png_path, delay in pngs:
        cmd += ["-delay", str(delay), png_path]
    # Ordered dithering is positional, so unchanged regions stay identical between frames
    # (small files) while the wallpaper gradients avoid visible banding.
    cmd += ["-loop", "0", "-ordered-dither", "o8x8,16", "-colors", "255", "+remap",
            "-layers", "OptimizePlus", out]
    subprocess.run(cmd, check=True)
    print("%s  %d frames  %.0f KB" % (os.path.relpath(out, ROOT), len(pngs), os.path.getsize(out) / 1024.0))


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", default=os.path.join(ROOT, "docs", "assets"))
    parser.add_argument("--plugin", default=PLUGIN, help="plugin file to render (default: this checkout's)")
    parser.add_argument("--chrome", default=os.environ.get("CHROME", CHROME))
    parser.add_argument("--magick", default=shutil.which("magick") or "magick")
    parser.add_argument("--scale", type=float, default=2.0, help="device pixels per CSS pixel")
    parser.add_argument("--frames", help="keep the HTML and PNG frames in this folder")
    args = parser.parse_args(argv[1:])
    global P
    P = load_plugin(args.plugin)
    os.makedirs(args.out, exist_ok=True)
    workdir = args.frames or tempfile.mkdtemp(prefix="swiftbar-token-usage-showcase-")
    os.makedirs(workdir, exist_ok=True)
    profile = tempfile.mkdtemp(prefix="swiftbar-token-usage-showcase-chrome-")
    try:
        build_gif("showcase", hero_frames(), HERO_W, HERO_H, args, workdir, profile)
        build_gif("title-states", title_frames(), STRIP_W, STRIP_H, args, workdir, profile)
    finally:
        shutil.rmtree(profile, ignore_errors=True)
        if not args.frames:
            shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
