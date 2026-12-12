"""Draws Agora's logos from shapes and Montserrat ExtraBold (ytclip/fonts, SIL Open Font License), so the
wordmark is paths and looks the same everywhere. Writes them into ytclip/server/web/static/brand/.

    pip install fonttools cairosvg
    python packaging/server/brand/make_logos.py [folder]
"""
import sys
from pathlib import Path

from fontTools.ttLib import TTFont
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
import cairosvg
ROOT = Path(__file__).resolve().parents[3]
OUT = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "ytclip" / "server" / "web" / "static" / "brand")
FONT = str(ROOT / "ytclip" / "fonts" / "Montserrat-ExtraBold.ttf")

GRAD = '''<linearGradient id="ag" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#6c5cff"/><stop offset=".55" stop-color="#b44dff"/><stop offset="1" stop-color="#ff7a59"/>
    </linearGradient>'''

def mark_body(x=0, y=0, s=1.0):
    return f'''<g transform="translate({x} {y}) scale({s})">
    <rect x="2" y="2" width="60" height="60" rx="16" fill="url(#ag)"/>
    <path d="M16.5 47.5 L32 15 L47.5 47.5" fill="none" stroke="#fff" stroke-width="6.2" stroke-linecap="round" stroke-linejoin="round"/>
    <path d="M30 31 L30 44 L39 37.5 Z" fill="#fff" stroke="#fff" stroke-width="2" stroke-linejoin="round"/>
  </g>'''

def word(text, size, x0, base):
    f = TTFont(FONT); gs = f.getGlyphSet(); cmap = f.getBestCmap(); upm = f["head"].unitsPerEm
    hmtx = f["hmtx"]; sc = size / upm; x = x0; paths = []
    kern = -0.02 * size
    for ch in text:
        g = cmap[ord(ch)]
        pen = SVGPathPen(gs)
        tp = TransformPen(pen, (sc, 0, 0, -sc, x, base))
        gs[g].draw(tp)
        paths.append(pen.getCommands())
        x += hmtx[g][0] * sc + kern
    return " ".join(paths), x

def svg(w, h, body):
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">\n  <defs>\n    {GRAD}\n  </defs>\n  {body}\n</svg>\n'

mark = svg(64, 64, mark_body())
open(f"{OUT}/agora-mark.svg", "w").write(mark)
for color, name in (("#ffffff", "agora-logo-light.svg"), ("#14162a", "agora-logo.svg")):
    d, end = word("agora", 46, 80, 49)
    body = mark_body() + f'\n  <path d="{d}" fill="{color}"/>'
    open(f"{OUT}/{name}", "w").write(svg(int(end) + 6, 64, body))
# monochrome mark (for dark/print)
mono = svg(64, 64, '''<g><path d="M16.5 47.5 L32 15 L47.5 47.5" fill="none" stroke="currentColor" stroke-width="6.2" stroke-linecap="round" stroke-linejoin="round"/>
    <path d="M30 31 L30 44 L39 37.5 Z" fill="currentColor" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/></g>''')
open(f"{OUT}/agora-mark-mono.svg", "w").write(mono)
for size, name in ((32, "favicon-32.png"), (180, "apple-touch-icon.png"), (192, "icon-192.png"), (512, "icon-512.png")):
    cairosvg.svg2png(bytestring=mark.encode(), write_to=f"{OUT}/{name}", output_width=size, output_height=size)
# social card 1200x630
d, end = word("agora", 150, 0, 0)
tw = end
og = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630" width="1200" height="630">
  <defs>{GRAD}
    <radialGradient id="glow" cx=".25" cy=".2" r=".9"><stop offset="0" stop-color="#2a2160"/><stop offset="1" stop-color="#0b0c12"/></radialGradient>
  </defs>
  <rect width="1200" height="630" fill="url(#glow)"/>
  {mark_body(140, 175, 3.0)}
  <path transform="translate(380 360)" d="{d}" fill="#fff"/>
  <path transform="translate(384 450)" d="{word("AI videos, made to order", 40, 0, 0)[0]}" fill="#b9bddb"/>
</svg>'''
cairosvg.svg2png(bytestring=og.encode(), write_to=f"{OUT}/og-image.png", output_width=1200, output_height=630)
open(f"{OUT}/og-image.svg", "w").write(og)
print("ok", tw)
