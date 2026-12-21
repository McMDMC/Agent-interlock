"""Render the GIFs in docs/demo from real command output.

    python docs/demo/make_demo.py                # all of them
    python docs/demo/make_demo.py hydraulics     # one

Needs Pillow, and `interlock` with the extras mcp and opcua on PATH.

Every command below is actually run (in a temporary directory) and its real
output is drawn into the frames, so the GIF cannot drift from what the code
does. Re-run after changing the demo or the CLI output.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]

ROBOT_CELL: list[tuple[str, str]] = [
    ("# one tool call, checked against the policy before it runs", ""),
    ("", "interlock check policies/robot_cell.toml --tool move_arm "
         """--args '{"x":0.1,"y":0.1,"z":0.4,"speed":1.5}'"""),
    ("# a scripted agent drives a robot cell: deny -> lockout -> E-stop", ""),
    ("", "python examples/robot_cell_demo.py audit.jsonl"),
    ("# every decision is in a hash-chained audit log", ""),
    ("", "interlock verify-audit audit.jsonl"),
    ("# someone edits the log to hide the over-speed call ...", ""),
    ("", """sed -i 's/"speed": 1.5}/"speed": 0.2}/' audit.jsonl"""),
    ("", "interlock verify-audit audit.jsonl"),
]  # fmt: skip
HYDRAULICS = [
    ("# an agent may reset a fault on a hydraulic axis, but only below 5 bar", ""),
    ("", "python examples/hydraulics/demo.py"),
]
SCENES = {  # name -> steps, ms per line of output, rows on the screen
    "demo": (ROBOT_CELL, 70, 36),
    "hydraulics": (HYDRAULICS, 520, 17),
}

COLS = 112
FONT_SIZE, PAD = 15, 14
BG, FG, DIM, PROMPT = "#0d1117", "#e6edf3", "#7d8590", "#3fb950"
RED, GREEN, YELLOW = "#ff7b72", "#3fb950", "#d29922"


WORDS = (
    r"\b(LOCKOUT|DENY|BROKEN|OK|DANGEROUS|FAIL|PASS)\b|\"deny\""
    r"|(?<=\[)(deny|hold)|the axis jerked.*"
)


HEADLINE = re.compile(r"\d\. ")


def font(bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "JetBrainsMono-Bold.ttf" if bold else "JetBrainsMono-Regular.ttf"
    for d in ("/usr/share/fonts/truetype/jetbrains-mono", "/Library/Fonts"):
        if Path(d, name).exists():
            return ImageFont.truetype(str(Path(d, name)), FONT_SIZE)
    return ImageFont.truetype("DejaVuSansMono.ttf", FONT_SIZE)


REG, BOLD = font(), font(bold=True)
CW = int(REG.getlength("M"))
LH = FONT_SIZE + 5


def colour(line: str) -> list[tuple[str, str, bool]]:
    """Split one line into (text, colour, bold) runs."""
    if line.startswith("$ "):
        return [("$ ", PROMPT, True), (line[2:], FG, False)]
    if HEADLINE.match(line):
        return [(line, FG, True)]
    if line.startswith("#"):
        return [(line, DIM, False)]
    m = re.search(WORDS, line)
    if not m:
        return [(line, FG, False)]
    word = m.group(0)
    col = {"LOCKOUT": YELLOW, "hold": YELLOW, "OK": GREEN, "PASS": GREEN}.get(word, RED)
    return [(line[: m.start()], FG, False), (word, col, True), (line[m.end() :], FG, False)]


def draw(lines: list[str], rows: int) -> Image.Image:
    img = Image.new("RGB", (COLS * CW + 2 * PAD, rows * LH + 2 * PAD + 26), BG)
    d = ImageDraw.Draw(img)
    for i, c in enumerate(("#ff5f57", "#febc2e", "#28c840")):  # window buttons
        d.ellipse((PAD + i * 20, 10, PAD + i * 20 + 11, 21), fill=c)
    for row, line in enumerate(lines[-rows:]):
        x, y = PAD, PAD + 26 + row * LH
        for text, col, bold in colour(line[:COLS]):
            d.text((x, y), text, fill=col, font=BOLD if bold else REG)
            x += CW * len(text)
    return img


def small_palette() -> Image.Image:
    """The colours used here, each in eight steps from the background (for smooth letters)."""
    ground, rgb = ImageColor.getrgb(BG), []
    for name in (FG, DIM, RED, GREEN, YELLOW, "#ff5f57", "#febc2e", "#28c840"):
        for k in range(1, 9):
            ends = zip(ground, ImageColor.getrgb(name), strict=True)
            rgb += [round(a + (b - a) * k / 8) for a, b in ends]
    img = Image.new("P", (1, 1))
    img.putpalette([*ground, *rgb])
    return img


def wrap(text: str) -> list[str]:
    out = []
    for line in text.splitlines() or [""]:
        while len(line) > COLS:
            out.append(line[:COLS])
            line = "  " + line[COLS:]
        out.append(line)
    return out


def main(names: list[str]) -> None:
    if not shutil.which("interlock"):
        sys.exit("interlock is not on PATH: pip install -e . first")
    for name in names or SCENES:
        render(Path(__file__).with_name(f"{name}.gif"), *SCENES[name])


def render(target: Path, steps: list[tuple[str, str]], line_ms: int, rows: int) -> None:
    frames: list[tuple[Image.Image, int]] = []
    screen: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        for d in ("policies", "examples"):
            os.symlink(ROOT / d, Path(tmp, d))
        for comment, cmd in steps:
            if comment:
                screen.append(comment)
                frames.append((draw(screen, rows), 500))
                continue
            typed = "$ "
            screen.append(typed)
            for i in range(0, len(cmd), 3):  # type it, three characters a frame
                screen[-1] = typed + cmd[: i + 3]
                frames.append((draw(screen, rows), 40))
            frames.append((draw(screen, rows), 400))
            env = {**os.environ, "PYTHONUNBUFFERED": "1"}
            r = subprocess.run(cmd, shell=True, cwd=tmp, env=env, capture_output=True, text=True)
            out = (r.stdout + r.stderr).rstrip("\n")
            for line in wrap(out) if out else []:
                if HEADLINE.match(line) and len(screen) > 2:  # a new act on an empty screen
                    frames[-1] = (frames[-1][0], 2600)
                    del screen[2:]
                if line.strip(" -"):
                    screen.append(line)
                    frames.append((draw(screen, rows), line_ms))
            frames.append((draw(screen, rows), 1800))
    frames[-1] = (frames[-1][0], 5000)
    palette = small_palette()
    first, *rest = (f.quantize(palette=palette, dither=Image.Dither.NONE) for f, _ in frames)
    first.save(
        target, save_all=True, append_images=rest, loop=0,
        duration=[ms for _, ms in frames], optimize=True,
    )  # fmt: skip
    print(f"{target} ({target.stat().st_size // 1024} KiB, {len(frames)} frames)")


if __name__ == "__main__":
    main(sys.argv[1:])
