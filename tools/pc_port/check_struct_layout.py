#!/usr/bin/env python3
"""Compare the PC layout of the game's structures with their DS layout.

Many headers of the decomp note the DS offset of each field:
    /* 0x24 */ s64 secondsSinceNitroEpoch;
and some the size of the structure (`// size: 0xEC`). This tool turns every
such note into a static assertion, compiles them with the exact options of
the PC build (from build-pc/compile_commands.json) and lists the fields whose
PC offset differs from the DS one: game data, saves and wireless packets
must have the DS layout (a struct Pokemon of 240 bytes instead of 0xEC broke
the trades: the game sends 0x590 bytes = one DS struct Party).

    python tools/pc_port/check_struct_layout.py [--build build-pc] [header ...]

Without headers: every header of include/ and arm9/overlays/*/include.
Exit status 1 if a mismatch is found.
"""
import argparse
import json
import pathlib
import re
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]

FIELD = re.compile(r"/\*\s*0x([0-9A-Fa-f]+)\s*\*/\s*([^;{}]*?)\b([A-Za-z_]\w*)\s*(\[[^;]*\])?\s*;")
# Notes that are wrong in the headers themselves (checked by hand), not layout bugs:
#  - PartyPokemon: offsets noted from the start of the enclosing struct Pokemon (+0x88);
#  - Pokedex.burmyWormadam: 0x108 written twice, the field is at 0x10A;
#  - u_C9 / party_count: note copied from the neighbouring field.
IGNORE = ("struct PartyPokemon.", "struct Pokedex.burmyWormadam ",
          "struct SaveStruct23_Substruct4_Substruct1.u_C9 ", "struct UnkPlayerStruct2_0205FA2C.party_count ")

STRUCT_OPEN = re.compile(r"\b(typedef\s+)?struct\s+([A-Za-z_]\w*)?\s*\{")


def strip_line_comments(text):
    return re.sub(r"//[^\n]*", "", text)


def parse(header):
    """[(struct tag or typedef, [(offset, field)], size or None)]"""
    text = header.read_text(encoding="utf-8", errors="replace")
    out = []
    for m in STRUCT_OPEN.finditer(text):
        tag = m.group(2)
        depth, i = 1, m.end()
        while i < len(text) and depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        body = text[m.end():i - 1]
        rest = text[i:i + 200]
        name = None
        if m.group(1):
            t = re.match(r"\s*([A-Za-z_]\w*)\s*;", rest)
            name = t.group(1) if t else None
        ref = f"struct {tag}" if tag else name
        if ref is None:
            continue
        # nested structs/unions: only the top level
        flat, d = [], 0
        for line in body.split("\n"):
            if d == 0 and "{" not in line:
                flat.append(line)
            d += line.count("{") - line.count("}")
        fields = []
        for line in flat:
            f = FIELD.search(line)
            if f and ":" not in f.group(2) and "(" not in line:
                fields.append((int(f.group(1), 16), f.group(3)))
        size = None
        s = re.match(r"[^\n]*?//\s*size:?\s*0x([0-9A-Fa-f]+)", rest)
        if s:
            size = int(s.group(1), 16)
        if fields or size:
            out.append((ref, fields, size))
    return out


def compile_flags(build):
    cc = json.load(open(ROOT / build / "compile_commands.json", encoding="utf-8"))
    e = next(x for x in cc if x["file"].endswith("_party_c.c"))
    parts, out, skip = e["command"].split(), [], False
    for p in parts:
        if skip:
            skip = False
            continue
        if p in ("-o", "-MF", "-MT", "-c"):
            skip = True
            continue
        if p.endswith(".c") or p == "-MD":
            continue
        out.append(p)
    return out, e["directory"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", default="build-pc")
    ap.add_argument("headers", nargs="*")
    a = ap.parse_args()
    headers = [pathlib.Path(h).resolve() for h in a.headers] or sorted((ROOT / "include").rglob("*.h")) + sorted(
        (ROOT / "arm9" / "overlays").glob("*/include/*.h"))
    flags, cwd = compile_flags(a.build)
    total = bad = 0
    for h in headers:
        structs = parse(h)
        if not structs:
            continue
        lines = ['#include "global.h"', f'#include "{h.as_posix()}"']
        for ref, fields, size in structs:
            for off, f in fields:
                lines.append(f"_Static_assert(__builtin_offsetof({ref}, {f}) == {off}, \"{ref}.{f} @0x{off:X}\");")
            if size:
                lines.append(f"_Static_assert(sizeof({ref}) == {size}, \"sizeof({ref}) 0x{size:X}\");")
        with tempfile.TemporaryDirectory() as td:
            src = pathlib.Path(td) / "layout.c"
            src.write_text("\n".join(lines) + "\n", encoding="utf-8")
            r = subprocess.run(" ".join(flags + ["-fsyntax-only", "-ferror-limit=0", str(src)]), shell=True,
                               capture_output=True, text=True, cwd=cwd)
        n = sum(len(f) + (1 if s else 0) for _, f, s in structs)
        total += n
        fails, last = [], None
        for line in r.stderr.splitlines():
            m = re.search(r"static assertion failed due to requirement '.*?': (.*)$", line)
            if m:
                last = m.group(1)
                fails.append([last, "?"])
            m = re.search(r"expression evaluates to '([^']*)'", line)
            if m and fails and fails[-1][1] == "?":
                fails[-1][1] = m.group(1).split(" == ")[0]
        other = [l for l in r.stderr.splitlines() if "error:" in l and "static assertion" not in l]
        name = h.relative_to(ROOT) if h.is_relative_to(ROOT) else h
        for what, ev in fails:
            if what.startswith(IGNORE):
                continue
            bad += 1
            print(f"MISMATCH {name}: {what} (PC: {ev})")
        if other:
            print(f"(skipped part of {name}: {other[0].strip()[:160]})")
    print(f"{total} notes checked, {bad} mismatches")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
