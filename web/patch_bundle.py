#!/usr/bin/env python3
"""Make the client's picker list COURSES instead of languages.

Their setup screen asks for your native language from a list hard-coded in the
compiled bundle:

    const languages = ["en","pt-BR","ro-RO","ru-RU","es-ES","uz-UZ"];
    const getLangName = code => ({en:"English", ...})[code] || "My native language";

We keep their UI exactly as it is and change what it lists. Two surgical
replacements turn both literals into runtime lookups that prefer the connected
student's courses and fall back to the originals when nothing is connected, so
the screen still works before a school is attached.

Why patch the bundle rather than rebuild from source: the recovered sources are
complete, but reconstructing their Vite build would mean owning their whole
dependency tree forever. Two string replacements are auditable, reversible, and
survive the next bundle only if the literals still match, which the assertions
below make loud rather than silent.

Idempotent: re-running is a no-op once the marker is present, so it is safe in
a build step that may run many times.
"""

from __future__ import annotations

import pathlib
import sys

MARKER = "__LANGLY_COURSES__"

ASSETS = pathlib.Path(__file__).parent / "public" / "assets"

# 1. The list itself.
OLD_LIST = '["en","pt-BR","ro-RO","ru-RU","es-ES","uz-UZ"]'
NEW_LIST = (
    "(window.__LANGLY_COURSES__&&window.__LANGLY_COURSES__.length"
    "?window.__LANGLY_COURSES__.map(function(c){return c.code}):"
    '["en","pt-BR","ro-RO","ru-RU","es-ES","uz-UZ"])'
)

# 2. The code -> display-name lookup, so a course code renders as its title.
OLD_NAMES = (
    '{en:"English","pt-BR":"Português","ro-RO":"Română",'
    '"ru-RU":"Русский","es-ES":"Español","uz-UZ":"Oʻzbekcha"}'
)
NEW_NAMES = "Object.assign(" + OLD_NAMES + ",window.__LANGLY_COURSE_NAMES__||{})"


def main() -> int:
    bundles = sorted(ASSETS.glob("index-*.js"))
    if not bundles:
        print("no index-*.js bundle found", file=sys.stderr)
        return 1
    js = bundles[0]
    text = js.read_text(encoding="utf-8", errors="surrogatepass")

    if MARKER in text:
        print(f"{js.name}: already patched")
        return 0

    # Loud, not silent: if their bundle changes shape we want a failed build,
    # not a picker that quietly keeps listing languages.
    assert OLD_LIST in text, "language array literal not found; bundle changed"
    assert OLD_NAMES in text, "language names literal not found; bundle changed"

    text = text.replace(OLD_LIST, NEW_LIST, 1)
    text = text.replace(OLD_NAMES, NEW_NAMES, 1)
    js.write_text(text, encoding="utf-8", errors="surrogatepass")
    print(f"{js.name}: picker now reads window.{MARKER}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
