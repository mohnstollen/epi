"""Zeichen-Grundlagen: Schriften, Textumbruch, Kopfzeile, Abschnittsüberschriften.

Gezeichnet wird in ein 1-Bit-Bild (Modus "1"), damit das e-Paper scharfe Kanten
ohne Grauraster zeigt. Text wird dafür vierfach vergrößert gezeichnet, verkleinert
und erst dann in Schwarz/Weiß umgewandelt: Das ergibt gleichmäßigere Strichstärken
und Abstände als die direkte 1-Bit-Ausgabe der (nicht für Pixel optimierten) Schrift.
"""
import math
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import icons

W, H = 800, 480
HEADER = 48
PAD = 20
BLACK, WHITE = 0, 255
SS = 4                 # Überabtastung beim Textzeichnen
INK_THRESHOLD = 105    # ab dieser Deckung (0–255) wird ein Pixel schwarz; kleiner = kräftiger
FONT_DIR = Path(__file__).with_name("fonts")

WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
WEEKDAYS_LONG = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


@lru_cache(maxsize=None)
def sans(size, weight="regular"):
    # "regular" nutzt bewusst den Medium-Schnitt: Der echte Regular-Schnitt hat bei
    # 15–20 px nur 1 Pixel breite Striche und wirkt auf dem e-Paper dünn und unruhig.
    name = {"regular": "Medium", "semibold": "SemiBold", "bold": "Bold"}[weight]
    return ImageFont.truetype(str(FONT_DIR / f"IBMPlexSansCondensed-{name}.ttf"), size)


@lru_cache(maxsize=None)
def mono(size, bold=True):
    return ImageFont.truetype(str(FONT_DIR / f"IBMPlexMono-{'Bold' if bold else 'Medium'}.ttf"), size)


@lru_cache(maxsize=None)
def _big(path, size):
    return ImageFont.truetype(path, size * SS)


def _scaled(font):
    return _big(font.path, font.size)


_INK = [255 if v >= INK_THRESHOLD else 0 for v in range(256)]


def de_num(value, decimals=0, sign=False):
    """Zahl im deutschen Format: 24.312 / 1,72 / +0,8."""
    text = f"{value:{'+' if sign else ''},.{decimals}f}"
    text = text.replace(",", " ").replace(".", ",").replace(" ", ".")
    return text.replace("-", "−")


def temp(value):
    return f"{round(value)}°".replace("-", "−")


def until(dt, now):
    """Ende einer Warnung: "18:00", "MORGEN 18:00", "SA 10:00" oder ab einer Woche "02.01."."""
    days = (dt.date() - now.date()).days
    if days >= 7:
        return f"{dt.day:02d}.{dt.month:02d}."
    day = "" if days <= 0 else "MORGEN " if days == 1 else f"{WEEKDAYS[dt.weekday()].upper()} "
    return f"{day}{dt:%H:%M}"


def short_date(d):
    return f"{WEEKDAYS[d.weekday()]} {d.day:02d}.{d.month:02d}."


@dataclass
class Context:
    cfg: dict
    data: object         # sources.Data
    now: datetime
    view: str
    views: list          # aktuelle Rotation (für die Punkte in der Kopfzeile)
    warnings: list       # aktive Warnungen (für die Kopfzeile)
    night: bool = False


class Canvas:
    def __init__(self):
        self.image = Image.new("1", (W, H), WHITE)
        self.draw = ImageDraw.Draw(self.image)
        self.draw.fontmode = "1"

    # --- Text -------------------------------------------------------------------
    def width(self, text, font):
        return self.draw.textlength(text, font=_scaled(font)) / SS

    def text(self, xy, text, font, anchor="la", fill=BLACK):
        """Text überabgetastet zeichnen (siehe Moduldoku)."""
        if not text:
            return
        big = _scaled(font)
        l, t, r, b = big.getbbox(text, anchor=anchor)
        # Ausschnitt auf Vielfache von SS ausrichten, damit die Verkleinerung pixelgenau ist
        ox, oy = math.floor(l / SS) * SS - SS, math.floor(t / SS) * SS - SS
        w = math.ceil((r - ox) / SS + 1) * SS
        h = math.ceil((b - oy) / SS + 1) * SS
        layer = Image.new("L", (w, h), 0)
        ImageDraw.Draw(layer).text((-ox, -oy), text, font=big, fill=255, anchor=anchor)
        mask = layer.resize((w // SS, h // SS), Image.BOX).point(_INK).convert("1")
        x, y = xy
        self.image.paste(fill, (round(x + ox / SS), round(y + oy / SS)), mask)

    def fit(self, text, font, max_width):
        """Kürzt ``text`` mit "…", bis er in ``max_width`` passt."""
        if self.width(text, font) <= max_width:
            return text
        while text and self.width(text + "…", font) > max_width:
            text = text[:-1]
        return text.rstrip(" ,.;:–-") + "…"

    def wrap(self, text, font, max_width, max_lines):
        """Bricht an Wortgrenzen um; die letzte Zeile wird bei Bedarf gekürzt."""
        words, lines, line = text.split(), [], ""
        for i, word in enumerate(words):
            candidate = f"{line} {word}".strip()
            if self.width(candidate, font) <= max_width or not line:
                line = candidate
                continue
            lines.append(line)
            line = word
            if len(lines) == max_lines - 1:
                line = " ".join(words[i:])
                break
        if line:
            lines.append(line)
        lines = [self.fit(l, font, max_width) for l in lines[:max_lines]]
        return lines

    # --- Bausteine --------------------------------------------------------------
    def label(self, x0, y, x1, text, right=None):
        """Abschnittsüberschrift in Versalien mit Unterstrich; liefert die y-Position darunter."""
        f = sans(15, "bold")
        self.text((x0, y), text.upper(), f)
        if right:
            self.text((x1, y), right, sans(15), "ra")
        self.draw.rectangle((x0, y + 21, x1, y + 22), fill=BLACK)
        return y + 30

    def hline(self, x0, x1, y, width=1):
        self.draw.rectangle((x0, y, x1, y + width - 1), fill=BLACK)

    def badge(self, x, y, text, font, pad_x=6, pad_y=2, inverted=True, min_width=0, anchor="l"):
        """Text in einem (schwarzen) Kasten. Liefert die Box."""
        ascent, _ = font.getmetrics()
        w = max(self.width(text, font) + 2 * pad_x, min_width)
        h = ascent + 2 * pad_y
        if anchor == "r":
            x -= w
        box = (x, y, x + w - 1, y + h - 1)
        if inverted:
            self.draw.rectangle(box, fill=BLACK)
        else:
            self.draw.rectangle(box, outline=BLACK, width=2)
        self.text((x + w / 2, y + pad_y + ascent), text, font, "ms", WHITE if inverted else BLACK)
        return box

    def unavailable(self, box, text="keine Daten"):
        x0, y0, x1, y1 = box
        self.text(((x0 + x1) / 2, (y0 + y1) / 2), text, sans(17), "mm")

    # --- Kopfzeile --------------------------------------------------------------
    def header(self, ctx, title, icon, stale=False):
        d = self.draw
        d.rectangle((0, 0, W - 1, HEADER - 1), fill=BLACK)
        icon(d, PAD, 11, 26, WHITE)
        f_title = sans(23, "bold")
        self.text((PAD + 36, HEADER // 2), title.upper(), f_title, "lm", WHITE)
        title_end = PAD + 36 + self.width(title.upper(), f_title)

        date = f"{'! ' if stale else ''}{WEEKDAYS[ctx.now.weekday()]} {ctx.now.day:02d}.{ctx.now.month:02d}."
        f_date = mono(20, True)
        self.text((W - PAD, HEADER // 2), date, f_date, "rm", WHITE)
        date_start = W - PAD - self.width(date, f_date)

        if ctx.warnings and ctx.view != "wetter":
            # Aktive Unwetterwarnung statt der Seitenpunkte, zwischen Titel und Datum
            w = ctx.warnings[0]
            text = short = w.event.upper() or "UNWETTERWARNUNG"
            if w.expires:
                text += f" BIS {until(w.expires, ctx.now)}"
            more = f"  +{len(ctx.warnings) - 1}" if len(ctx.warnings) > 1 else ""
            x0, x1 = title_end + 24, date_start - 24
            d.rectangle((x0 - 10, 6, x1 + 10, HEADER - 7), fill=WHITE)
            f = sans(18, "bold")
            room = x1 - x0 - 32 - self.width(more, f)
            if self.width(text, f) > room:  # lieber ohne Ende als mit abgeschnittener Uhrzeit
                text = short
            text = self.fit(text, f, room) + more
            tw = self.width(text, f) + 32
            x = (x0 + x1) / 2 - tw / 2
            icons.warning(d, x, 12, 24, BLACK)
            self.text((x + 32, HEADER // 2), text, f, "lm", BLACK)
        elif len(ctx.views) > 1 and ctx.view in ctx.views:
            n, r, gap = len(ctx.views), 6, 22
            x = W / 2 + 60 - (n - 1) * gap / 2
            for i, v in enumerate(ctx.views):
                box = (x + i * gap - r, HEADER / 2 - r, x + i * gap + r, HEADER / 2 + r)
                if v == ctx.view:
                    d.ellipse(box, fill=WHITE)
                else:
                    d.ellipse(box, outline=WHITE, width=2)
