#!/usr/bin/env python3
"""The colours of an open session in the dashboard (Chat, live panel, Terminal, tiles).

One file has every hex: lib/palette.json, or the file that CLANKER_PALETTE names. css() makes
CSS variables of it (`--pal-red`, `--pal-bg0`, `--ansi-1`); app.css, utils.js and highlight.js
use only those. Take over a palette of your own (the same shape, or the longer one with
{"hex": ...} entries and `ansi16.colors`):

    python3 lib/palette.py ~/.config/gruvbox-material/palette.json
"""
import json
import logging
import os
import re
import sys

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "palette.json")
_HEX = re.compile(r"#[0-9a-fA-F]{6}")
_NEED = ("red orange yellow green aqua blue purple fg0 grey1 grey2 text text_bright bg0 bg1 bg3 bg5 bg_dim "
         "bg_diff_green bg_diff_red bg_visual_yellow").split()


def read(path):
    """{accents, greys, backgrounds: {name: hex}, ansi16: {colors: [16 hex], foreground, background,
    cursor}}. ValueError when a colour is missing or is not #rrggbb."""
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    try:
        pick = lambda v: v["hex"] if isinstance(v, dict) else v
        out = {g: {k: pick(v) for k, v in d[g].items()} for g in ("accents", "greys", "backgrounds")}
        out["ansi16"] = {"colors": [pick(c) for c in d["ansi16"]["colors"]],
                         **{k: d["ansi16"][k] for k in ("foreground", "background", "cursor")}}
        flat = dict(_flat(out))
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"{path}: not a palette ({type(e).__name__}: {e})")
    bad = [k for k, v in flat.items() if not re.fullmatch(r"[a-z0-9-]+", k) or not _HEX.fullmatch(str(v))]
    bad += [n for n in _NEED if "pal-" + n.replace("_", "-") not in flat]
    if bad or len(out["ansi16"]["colors"]) != 16:
        raise ValueError(f"{path}: missing or not #rrggbb: {', '.join(bad) or '16 ansi colours'}")
    return out


def _flat(p):
    for group in ("accents", "greys", "backgrounds"):
        for name, v in p[group].items():
            yield "pal-" + name.replace("_", "-"), v
    for i, v in enumerate(p["ansi16"]["colors"]):
        yield f"ansi-{i}", v
    for name in ("foreground", "background", "cursor"):
        yield "ansi-" + name, p["ansi16"][name]


def css():
    """The palette as one :root rule. A bad CLANKER_PALETTE is logged, and the repo's file is used."""
    own = os.environ.get("CLANKER_PALETTE")
    try:
        p = read(own or HERE)
    except (OSError, ValueError) as e:
        if not own:
            raise
        logging.getLogger("clanker").warning("CLANKER_PALETTE is not used: %s", e)
        p = read(HERE)
    return ":root{" + ";".join(f"--{k}:{v}" for k, v in _flat(p)) + "}"


def main(argv):
    if len(argv) != 1 or argv[0].startswith("-"):
        print("usage: python3 lib/palette.py <palette.json>   (writes lib/palette.json)", file=sys.stderr)
        return 2
    try:
        p = read(argv[0])
    except (OSError, ValueError) as e:
        print(f"palette: {e}", file=sys.stderr)
        return 1
    with open(HERE, "w", encoding="utf-8") as f:
        json.dump(p, f, indent=1)
        f.write("\n")
    print(f"palette: {HERE} written")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
