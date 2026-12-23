#!/usr/bin/env python3
"""Function prototypes of the C half of the PC build, from Clang's AST.

    python tools/pc_port/recomp/protos.py --cc CLANG --list SOURCES.txt OUT.json [-j N]

SOURCES.txt: one line per C file: <path>\t<flag>\t<flag>... (the flags the
build compiles it with). For every file: the functions it defines (static or
not) and the functions it declares without defining. gen_glue.py turns that
into the adapters between native C and translated assembly.

Each type is reduced to an ABI class:
  v void   p pointer   i8/u8/i16/u16/i32/u32 integers   i64/u64
  f32 f64 floating point   S:<spelling>:<canonical> structure or union by value
A per-file cache (next to OUT.json) keeps unchanged files from being parsed again.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

VERSION = "2"   # bump to invalidate the cache

INT_CLASSES = {
    "_Bool": "u8", "char": "i8", "signed char": "i8", "unsigned char": "u8",
    "short": "i16", "signed short": "i16", "unsigned short": "u16",
    "int": "i32", "signed int": "i32", "unsigned int": "u32", "signed": "i32", "unsigned": "u32",
    "long": "i32", "signed long": "i32", "unsigned long": "u32",
    "long int": "i32", "unsigned long int": "u32",
    "short int": "i16", "unsigned short int": "u16",
    "long long": "i64", "signed long long": "i64", "unsigned long long": "u64",
    "long long int": "i64", "unsigned long long int": "u64",
    "float": "f32", "double": "f64", "long double": "f64", "void": "v",
    "wchar_t": "u16", "__wchar_t": "u16",
}


import threading
_tl = threading.local()   # .td: typedef name -> its type, for the file being parsed


def resolve_typedefs(t):
    for _ in range(16):
        base = re.sub(r"\b(const|volatile)\b", "", t).strip()
        td = getattr(_tl, "td", {})
        if base in td:
            t = td[base]
        else:
            break
    return t


def classify(canon, spelled):
    t = resolve_typedefs(canon.strip())
    t = re.sub(r"\b(const|volatile|restrict|__restrict)\b", "", t).strip()
    t = re.sub(r"\s+", " ", t)
    if "*" in t or "[" in t or "(" in t or t.startswith("__builtin_va_list") or t == "va_list":
        return "p"
    if t.startswith("enum "):
        return "i32"
    if t in INT_CLASSES:
        return INT_CLASSES[t]
    if t.startswith(("struct ", "union ")):
        return f"S:{spelled.strip()}:{t}"
    return f"?:{t}"


def split_params(s):
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def return_type(ftype):
    """'void *(unsigned int, int)' -> 'void *'; function-pointer returns -> '(*)'"""
    depth = 0
    for i, ch in enumerate(ftype):
        if ch == "(":
            if depth == 0:
                rest = ftype[i + 1:].lstrip()
                if rest.startswith("*"):
                    return "void (*)(void)"
                return ftype[:i].strip()
            depth += 1
        elif ch == ")":
            depth -= 1
    return ftype


def proto_of(node):
    ty = node.get("type", {})
    canon = ty.get("desugaredQualType", ty.get("qualType", ""))
    spelled = ty.get("qualType", "")
    params = []
    for c in node.get("inner", []):
        if c.get("kind") == "ParmVarDecl":
            pt = c.get("type", {})
            params.append(classify(pt.get("desugaredQualType", pt.get("qualType", "")), pt.get("qualType", "")))
    ret_c = return_type(canon)
    ret_s = return_type(spelled)
    variadic = canon.rstrip().endswith("...)")
    noproto = "(" in canon and not node.get("inner") and canon.rstrip().endswith("()")
    return {"ret": classify(ret_c, ret_s), "params": params, "variadic": variadic,
            "noproto": noproto, "type": spelled}


def parse_file(cc, path, flags, cache_dir):
    key = hashlib.sha1((VERSION + path + "\0" + "\0".join(flags)).encode()).hexdigest()[:16]
    cache = os.path.join(cache_dir, key + ".json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return path, None, f"missing {path}"
    if os.path.exists(cache):
        c = json.load(open(cache))
        if c.get("mtime") == mtime:
            return path, c["data"], None
    args = [cc, "-fsyntax-only", "-Xclang", "-ast-dump=json", "-w", "-ferror-limit=0"] + flags + [path]
    p = subprocess.run(args, capture_output=True)
    if not p.stdout:
        return path, None, p.stderr.decode(errors="replace")[-2000:]
    tu = json.loads(p.stdout)
    defs, decls = [], []
    _tl.td = {}
    for n in tu.get("inner", []):
        if n.get("kind") == "TypedefDecl" and "name" in n:
            ty = n.get("type", {})
            _tl.td[n["name"]] = ty.get("desugaredQualType", ty.get("qualType", ""))
            # typedef of an anonymous enum: some clang versions desugar it to the typedef
            # name itself, which would leave the type unclassified
            if any(c.get("kind") == "ElaboratedType" and (c.get("ownedTagDecl") or {}).get("kind") == "EnumDecl"
                   for c in n.get("inner", [])):
                _tl.td[n["name"]] = "enum " + n["name"]
    for n in tu.get("inner", []):
        if n.get("kind") != "FunctionDecl" or "name" not in n:
            continue
        if n.get("isImplicit"):
            continue
        pr = proto_of(n)
        pr["name"] = n["name"]
        loc = n.get("loc", {})
        has_body = any(c.get("kind") == "CompoundStmt" for c in n.get("inner", []))
        if has_body:
            pr["static"] = n.get("storageClass") == "static"
            pr["inline"] = bool(n.get("inline"))
            # defined in this file, or in a header it includes (static inline)
            f = loc.get("file") or loc.get("expansionLoc", {}).get("file")
            pr["in_header"] = bool(f) and not os.path.samefile(f, path) if f and os.path.exists(f) else False
            defs.append(pr)
        else:
            if n.get("isUsed") or n.get("isReferenced"):
                decls.append(pr)
    # zig cc reports "error: FileNotFound" after -ast-dump (it expects an object file that is
    # never written); with that as the only error the dump is complete.
    err_txt = p.stderr.decode(errors="replace")
    zig_only = err_txt.count("error:") == 1 and err_txt.rstrip().endswith("error: FileNotFound")
    failed = p.returncode != 0 and not zig_only
    data = {"defs": defs, "decls": decls, "errors": failed}
    json.dump({"mtime": mtime, "data": data}, open(cache, "w"))
    return path, data, (err_txt[-2000:] if failed else None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--cc", required=True)
    ap.add_argument("--list", required=True)
    ap.add_argument("-j", type=int, default=os.cpu_count() or 4)
    a = ap.parse_args()
    items = []
    for line in open(a.list, encoding="utf-8"):
        line = line.rstrip("\n")
        if line:
            parts = line.split("\t")
            items.append((parts[0], parts[1:]))
    cache_dir = os.path.join(os.path.dirname(os.path.abspath(a.out)), "protos_cache")
    os.makedirs(cache_dir, exist_ok=True)
    with ThreadPoolExecutor(a.j) as ex:
        res = list(ex.map(lambda it: parse_file(a.cc, it[0], it[1], cache_dir), items))
    out = {"files": {}}
    bad = 0
    for path, data, err in res:
        if data is None or (data and data.get("errors")):
            bad += 1
            print(f"protos: {path}: {err}", file=sys.stderr)
        if data is not None:
            out["files"][path] = data
    tmp = a.out + ".tmp"
    json.dump(out, open(tmp, "w"))
    os.replace(tmp, a.out)
    print(f"protos: {len(res)} files, {bad} with errors")
    if bad:
        sys.exit(1)


if __name__ == "__main__":
    main()
