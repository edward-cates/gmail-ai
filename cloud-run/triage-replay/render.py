"""Draw the day's email triage as an animated tree GIF.

Pure drawing code (Pillow only) so it can be tested without Google APIs.
Each email is a dot that flies from the root down its path and lands in a
unit grid in its bin: Decisions kept, Opus kept, Opus archived, Decisions
archived. The last frame holds still with the counts.
"""

import io

from PIL import Image, ImageDraw, ImageFont

W, H = 720, 400
BG = (255, 255, 255)
INK = (18, 18, 18)
MUTE = (91, 100, 105)
KEEP = (46, 111, 142)
ARCH = (170, 180, 186)
OPUS = (227, 18, 11)
BAND_ALPHA = 0.20

# bin index -> (title, colour)
BINS = [
    ("Inbox", "kept by Decisions", KEEP),
    ("Inbox", "kept by Opus 5.5", KEEP),
    ("Archive", "archived by Opus 5.5", ARCH),
    ("Archive", "archived by Decisions", ARCH),
]
ROUTE_BIN = {"decisions-keep": 0, "opus-keep": 1, "opus-archive": 2, "decisions-archive": 3}


def _font(size, bold=False):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def _mix(c, a):
    return tuple(int(BG[i] + (c[i] - BG[i]) * a) for i in range(3))


def _bez(a, b, t):
    mx = (a[0] + b[0]) / 2
    u = 1 - t
    x = u**3 * a[0] + 3 * u * u * t * mx + 3 * u * t * t * mx + t**3 * b[0]
    y = u**3 * a[1] + 3 * u * u * t * a[1] + 3 * u * t * t * b[1] + t**3 * b[1]
    return x, y


def _band(d, a, b, width, colour):
    """Thick bezier band drawn as overlapping circles (Pillow has no stroked curves)."""
    r = max(1.5, width / 2)
    steps = max(30, int(abs(b[0] - a[0]) / 2))
    c = _mix(colour, BAND_ALPHA)
    for i in range(steps + 1):
        x, y = _bez(a, b, i / steps)
        d.ellipse((x - r, y - r, x + r, y + r), fill=c)


def render_gif(bins: list[int], date_label: str) -> bytes:
    """bins: one bin index (0-3) per email, in arrival order."""
    n = len(bins)
    counts = [bins.count(i) for i in range(4)]
    opus = counts[1] + counts[2]

    # Layout: unit grids on the right, stacked.
    gx = 430
    cell = 9 if n <= 300 else 6
    pitch = cell + 2
    cols = max(8, (W - gx - 16) // pitch)
    head = 22
    top = 62
    rows = [max(1, -(-c // cols)) for c in counts]
    total_h = sum(head + r * pitch for r in rows) + 3 * 16
    scale = min(1.0, (H - top - 12) / total_h)
    if scale < 1.0:  # too many emails: shrink cells
        cell = max(3, int(cell * scale))
        pitch = cell + 1
        cols = (W - gx - 16) // pitch
        rows = [max(1, -(-c // cols)) for c in counts]
    ys, y = [], top
    for r in rows:
        ys.append(y)
        y += head + r * pitch + 16
    bottom = y
    mid = [ys[i] + head + rows[i] * pitch / 2 for i in range(4)]

    root = (40, (top + y) / 2)
    nk, nu, na = (190, mid[0]), (190, (mid[1] + mid[2]) / 2), (190, mid[3])
    ok, oa = (320, mid[1]), (320, mid[2])
    paths = {0: [root, nk], 1: [root, nu, ok], 2: [root, nu, oa], 3: [root, na]}
    ends = [(gx - 6, m) for m in mid]
    k = min(0.35, 60 / max(n, 1))

    # cell positions per email
    seen = [0, 0, 0, 0]
    cells = []
    for b in bins:
        j = seen[b]
        seen[b] += 1
        cells.append((gx + (j % cols) * pitch, ys[b] + head + (j // cols) * pitch))

    f13, f15, f22 = _font(13), _font(15), _font(22)

    base = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(base)
    d.text((16, 14), f"{n} emails sorted {date_label}", font=f22, fill=INK)
    d.text((16, 40), f"Decisions settled {n - opus}, Opus 5.5 read {opus}", font=f13, fill=MUTE)
    _band(d, root, nk, counts[0] * k + 2, KEEP)
    _band(d, root, nu, opus * k + 2, OPUS)
    _band(d, root, na, counts[3] * k + 2, ARCH)
    _band(d, nu, ok, counts[1] * k + 2, KEEP)
    _band(d, nu, oa, counts[2] * k + 2, ARCH)
    for node, e, c, col in ((nk, ends[0], counts[0], KEEP), (ok, ends[1], counts[1], KEEP),
                            (oa, ends[2], counts[2], ARCH), (na, ends[3], counts[3], ARCH)):
        _band(d, node, e, c * k + 2, col)
    for p, r in ((root, 5), (nk, 3), (nu, 4), (na, 3), (ok, 3), (oa, 3)):
        d.ellipse((p[0] - r, p[1] - r, p[0] + r, p[1] + r), fill=INK)
    d.text((nu[0] - 30, nu[1] - 30), f"Unsure: {opus} to Opus", font=f13, fill=INK)
    d.text((nk[0] - 20, nk[1] - 22), "Sure it matters", font=f13, fill=MUTE)
    d.text((na[0] - 20, na[1] + 10), "Sure it's junk", font=f13, fill=MUTE)
    for i, (t, w, _) in enumerate(BINS):
        d.text((gx, ys[i]), f"{t} {counts[i]}", font=f15, fill=INK)
        tw = d.textlength(f"{t} {counts[i]} ", font=f15)
        d.text((gx + tw, ys[i] + 2), w, font=f13, fill=MUTE)

    # Animation timing: dots launch staggered over ~2.4s, travel 1.2s, 12 fps.
    fps, travel = 12, 14
    stagger = min(1.5, 28 / max(n, 1))
    nframes = int((n - 1) * stagger) + travel + 2
    frames = []
    for f in range(nframes):
        im = base.copy()
        dd = ImageDraw.Draw(im)
        for i, b in enumerate(bins):
            t = (f - i * stagger) / travel
            if t < 0:
                continue
            cx, cy = cells[i]
            col = OPUS if b in (1, 2) else BINS[b][2]
            if t >= 1:
                dd.rectangle((cx, cy, cx + cell - 1, cy + cell - 1), fill=BINS[b][2],
                             outline=OPUS if b in (1, 2) else None)
                continue
            t = 2 * t * t if t < 0.5 else 1 - (-2 * t + 2) ** 2 / 2
            pts = paths[b] + [(cx, cy + cell / 2)]
            seg = len(pts) - 1
            fi = t * seg
            si = min(seg - 1, int(fi))
            x, y = _bez(pts[si], pts[si + 1], fi - si)
            dd.ellipse((x - 3, y - 3, x + 3, y + 3), fill=col)
        frames.append(im)

    # Trim unused height below the last bin.
    hh = min(H, int(max(bottom + 14, root[1] + 40)))
    frames = [im.crop((0, 0, W, hh)) for im in frames]
    buf = io.BytesIO()
    durations = [1000 // fps] * (len(frames) - 1) + [6000]
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   duration=durations, loop=0, optimize=True)
    return buf.getvalue()


if __name__ == "__main__":
    import random
    random.seed(3)
    demo = random.choices([0, 1, 2, 3], weights=[38, 3, 9, 50], k=80)
    open("/tmp/triage_demo.gif", "wb").write(render_gif(demo, "on Dec 1"))
