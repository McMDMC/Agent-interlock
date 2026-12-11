"""Render docs/demo/demo.gif from real command output.

    python docs/demo/make_demo.py            # needs `interlock` on PATH and Pillow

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

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).with_name("demo.gif")

STEPS: list[tuple[str, str]] = [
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

COLS, ROWS = 112, 36
FONT_SIZE, PAD = 15, 14
BG, FG, DIM, PROMPT = "#0d1117", "#e6edf3", "#7d8590", "#3fb950"
RED, GREEN, YELLOW = "#ff7b72", "#3fb950", "#d29922"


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
    if line.startswith("#"):
        return [(line, DIM, False)]
    m = re.search(r'\b(LOCKOUT|DENY|BROKEN|OK)\b|"deny"', line)
    if not m:
        return [(line, FG, False)]
    word = m.group(0)
    col = {"LOCKOUT": YELLOW, "OK": GREEN}.get(word, RED)
    return [(line[: m.start()], FG, False), (word, col, True), (line[m.end() :], FG, False)]


def draw(lines: list[str]) -> Image.Image:
    img = Image.new("RGB", (COLS * CW + 2 * PAD, ROWS * LH + 2 * PAD + 26), BG)
    d = ImageDraw.Draw(img)
    for i, c in enumerate(("#ff5f57", "#febc2e", "#28c840")):  # window buttons
        d.ellipse((PAD + i * 20, 10, PAD + i * 20 + 11, 21), fill=c)
    for row, line in enumerate(lines[-ROWS:]):
        x, y = PAD, PAD + 26 + row * LH
        for text, col, bold in colour(line[:COLS]):
            d.text((x, y), text, fill=col, font=BOLD if bold else REG)
            x += CW * len(text)
    return img


def wrap(text: str) -> list[str]:
    out = []
    for line in text.splitlines() or [""]:
        while len(line) > COLS:
            out.append(line[:COLS])
            line = "  " + line[COLS:]
        out.append(line)
    return out


def main() -> None:
    if not shutil.which("interlock"):
        sys.exit("interlock is not on PATH: pip install -e . first")
    frames: list[tuple[Image.Image, int]] = []
    screen: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        for d in ("policies", "examples"):
            os.symlink(ROOT / d, Path(tmp, d))
        for comment, cmd in STEPS:
            if comment:
                screen.append(comment)
                frames.append((draw(screen), 500))
                continue
            typed = "$ "
            screen.append(typed)
            for i in range(0, len(cmd), 3):  # type it, three characters a frame
                screen[-1] = typed + cmd[: i + 3]
                frames.append((draw(screen), 40))
            frames.append((draw(screen), 400))
            env = {**os.environ, "PYTHONUNBUFFERED": "1"}
            r = subprocess.run(cmd, shell=True, cwd=tmp, env=env, capture_output=True, text=True)
            out = (r.stdout + r.stderr).rstrip("\n")
            for line in wrap(out) if out else []:
                if line.strip():
                    screen.append(line)
                    frames.append((draw(screen), 70))
            frames.append((draw(screen), 1800))
    frames[-1] = (frames[-1][0], 5000)
    first, rest = frames[0][0], [f for f, _ in frames[1:]]
    first.save(
        OUT, save_all=True, append_images=rest, loop=0,
        duration=[ms for _, ms in frames], optimize=True,
    )  # fmt: skip
    print(f"{OUT} ({OUT.stat().st_size // 1024} KiB, {len(frames)} frames)")


if __name__ == "__main__":
    main()
