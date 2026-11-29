# Builds substashen.ico and docs/icon.png: the app's one-line diagram as a glyph, in the panel's own palette:
# a steel busbar feeding two lines through hollow breakers to cyan loads. No amber or red: those mean caution
# and alarm inside the app, so the icon never looks like a fault. Drawn at 4x and downsampled at every size.
import os
from PIL import Image, ImageDraw

BG, EDGE = (11, 12, 14, 255), (35, 39, 44, 255)
BUS, LINE, LOAD = (196, 204, 212, 255), (142, 154, 166, 255), (92, 200, 238, 255)
SS = 4


def glyph(n):
    N = n * SS
    im = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    u = N / 16  # design grid: 16 x 16
    P = lambda v: round(v * u)
    d.rounded_rectangle([0, 0, N - 1, N - 1], radius=P(3.2), fill=BG, outline=EDGE if n >= 32 else None,
                        width=max(1, P(0.35)))
    small = n < 24
    bw, lw, ring = (2.3, 1.5, 0.95) if small else (1.9, 1.1, 0.75)  # heavier strokes so tiny sizes survive
    bx = 3.0                                                        # content spans 3.0-13.0: centred
    d.rectangle([P(bx), P(2.6), P(bx + bw), P(13.4)], fill=BUS)                         # busbar
    for y in (5.6, 10.4):
        d.rectangle([P(bx + bw), P(y - lw / 2), P(11.6), P(y + lw / 2)], fill=LINE)     # feeder
        d.rectangle([P(6.4), P(y - 1.5), P(9.4), P(y + 1.5)], fill=BG, outline=BUS,     # breaker
                    width=max(1, P(ring)))
        d.rectangle([P(11.6), P(y - 1.35), P(13.0), P(y + 1.35)], fill=LOAD)            # load
    return im.resize((n, n), Image.LANCZOS)


root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
out = os.path.join(root, "substashen.ico")
sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
imgs = [glyph(s) for s in sizes]
imgs[-1].save(out, format="ICO", sizes=[(s, s) for s in sizes], append_images=imgs[:-1])
imgs[-1].save(os.path.join(root, "docs", "icon.png"))  # the README's icon
print("wrote", out)
