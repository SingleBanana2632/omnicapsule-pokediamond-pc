#!/usr/bin/env python3
"""Static recompiler for the assembly half of Pokemon Diamond / Pearl (PC port).

    python tools/pc_port/recomp/dprecomp.py OUT_DIR [--version diamond|pearl]

pret/pokediamond is a partial decompilation: about 4,000 functions are C, about
22,000 are still ARM/Thumb assembly (arm9/asm, arm9/overlays/*/asm). The PC
port builds the C natively and turns every assembly function into a C function
working on an ARM register file (platform_pc/recomp/cpu.h).

The port is a 32-bit program (i686): pointers are 4 bytes, so the structures
the C code and the translated code share have the DS layout. The translation
is *symbolic*: `ldr r0, =gSystem` becomes the host address of gSystem, `bl
Heap_Alloc` a call of the C function through an adapter, `.word sub_x` in a
table the host address of sub_x. Nothing depends on where the DS linker put
things, so the code of the repository runs with the data of any ROM language.

Outputs in OUT_DIR:
  rc_<file>_<n>.c   translated functions (rc_<name>), per asm file
  rcd_<file>.S      the file's .data/.rodata/.bss for the host assembler
  rc_decls.h        prototypes of the translated functions
  manifest.json     functions, data symbols and external references (for
                    tools/pc_port/recomp/gen_glue.py, which writes the
                    native<->translated adapters and the dispatch table)

Translation model (inherited from the Black 2 recompiler):
  - registers and flags in the global `g`; memory accessed by host address,
    the DS I/O area (0x04xxxxxx) through io_* hooks;
  - bl/blx label -> direct C call; indirect calls -> call_addr(host address);
  - bx lr / pop {..,pc} / ldm ..{..,pc} -> return; branches inside the
    function -> goto; to another function -> tail call;
  - computed jumps (add pc, rN) -> switch over the function's label addresses
    (pc values are the DS addresses given by the labels of the asm);
  - pc-relative reads (Thumb switch tables) read a table of the function's
    in-text data built at translation time;
  - flags are computed only when a later instruction may read them.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict

REGS = {f"r{i}": i for i in range(16)}
REGS.update({"sb": 9, "sl": 10, "fp": 11, "ip": 12, "sp": 13, "lr": 14, "pc": 15})
CONDS = ["eq", "ne", "hs", "cs", "lo", "cc", "mi", "pl", "vs", "vc", "hi", "ls", "ge", "lt", "gt", "le", "al"]
CMAP = {"cs": "hs", "cc": "lo"}

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
ARM9 = os.path.join(ROOT, "arm9")

# Assembly modules the PC port does not translate: the PC layer provides them
# natively (C library, compiler runtime, hardware-level SDK) or they are
# replaced by offline stubs.
NATIVE_PREFIXES = (
    "MSL_",          # C library -> host libc / platform_pc/recomp/rt_native.c
    "RUNTIME_",      # MWCC runtime (division, soft float, 64-bit) -> rt_native.c
    "SPI_",          # touch screen, microphone, power -> PC layer
    "RTC_external",  # real-time clock -> PC layer
    "WM_",           # wireless -> PC layer (empty radio)
    "CTRDG_",        # GBA slot -> PC layer (no cartridge)
)


def native_module(fid):
    return fid.startswith(NATIVE_PREFIXES)


# ---------------------------------------------------------------- parsing

class Insn:
    __slots__ = ("op", "cond", "s", "suf", "args", "comment", "addr", "thumb", "text", "size")


def split_args(s):
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


ALU = ["adc", "add", "and", "bic", "eor", "mov", "mvn", "orr", "rsb", "rsc", "sbc", "sub",
       "cmp", "cmn", "tst", "teq", "neg", "mul", "mla", "lsl", "lsr", "asr", "ror",
       "smull", "umull", "smlal", "umlal", "clz",
       "smulbb", "smulbt", "smultb", "smultt", "smulwb", "smulwt",
       "smlabb", "smlabt", "smlatb", "smlatt", "smlawb", "smlawt",
       "qadd", "qsub", "qdadd", "qdsub"]
MEM = ["ldr", "str"]
OTHERS = ["ldm", "stm", "push", "pop", "swi", "svc", "mrs", "msr", "mcr", "mrc", "nop", "bkpt", "pld"]
_BASES = sorted(ALU + MEM + OTHERS, key=len, reverse=True)


def parse_mnemonic(m):
    """-> (base, cond, s, suffix) or None. Handles pre-UAL (ldreqb, ldmeqia,
    subges) and UAL (ldrbeq) spellings."""
    if m in ("bl", "blx"):
        return m, "al", False, ""
    if m.startswith("bl") and m[2:] in CONDS:
        return "bl", CMAP.get(m[2:], m[2:]), False, ""
    if m.startswith("bx"):
        c = m[2:] or "al"
        return ("bx", CMAP.get(c, c), False, "") if c in CONDS else None
    if m.startswith("b") and (m == "b" or m[1:] in CONDS) and not m.startswith(("bic", "bkpt")):
        c = m[1:] or "al"
        return "b", CMAP.get(c, c), False, ""
    for base in _BASES:
        if not m.startswith(base):
            continue
        rest = m[len(base):]
        for c in [""] + CONDS:
            for order in (0, 1):
                if order == 0 and rest.startswith(c):
                    tail = rest[len(c):]
                elif order == 1 and c and rest.endswith(c):
                    tail = rest[:-len(c)]
                else:
                    continue
                s = False
                suf = ""
                if base in ALU and tail == "s":
                    s, tail = True, ""
                if base in MEM and tail in ("", "b", "h", "sb", "sh", "d", "t", "bt"):
                    suf, tail = tail, ""
                if base in ("ldm", "stm") and tail in ("", "ia", "ib", "da", "db", "fd", "ed", "fa", "ea"):
                    suf, tail = tail or "ia", ""
                if tail == "":
                    cc = c or "al"
                    return base, CMAP.get(cc, cc), s, suf
    return None


DEFINES = {"DIAMOND", "ENGLISH"}
CPP = None   # host C compiler, for the few .s files that use #include (constants)


def read_source(path):
    text = open(path, encoding="utf-8", errors="replace").read()
    # ".include" of a C header (constants/species.h): its #defines apply
    text = re.sub(r'^(\s*)\.include\s+("[^"]+\.h")', r"\1#include \2", text, flags=re.M)
    if re.search(r"^\s*#\s*include", text, re.M):
        # constants from C headers (e.g. MAP_ROUTE_201): the C preprocessor
        # expands them, as mwasmarm did. ';' comments survive (not C syntax).
        args = [CPP, "-E", "-P", "-x", "assembler-with-cpp",
                "-I", os.path.join(ROOT, "include"), "-I", ROOT] + [f"-D{d}" for d in DEFINES] + ["-"]
        body = "\n".join(l for l in text.splitlines() if not l.strip().startswith(".include"))
        p = subprocess.run(args, input=body, capture_output=True, text=True)
        if p.returncode:
            raise SystemExit(f"{path}: preprocessing failed:\n{p.stderr}")
        text = p.stdout
    return text.splitlines()


def split_comment(line):
    """code, comment: ';' starts a comment outside string literals"""
    q = False
    for i, ch in enumerate(line):
        if ch == '"' and (i == 0 or line[i - 1] != "\\"):
            q = not q
        elif ch == ";" and not q:
            return line[:i], line[i + 1:]
        elif ch == "/" and not q and line[i:i + 2] == "//":
            return line[:i], line[i + 2:]
    return line, ""


def label_addr_of(name, comment):
    mm = re.match(r"^_?(?:FUN_|sub_|ov\d+_|MOD\d+_|UNK_|ovy\d+_)?([0-9A-Fa-f]{8})$", name)
    if mm:
        return int(mm.group(1), 16)
    mm = re.search(r"_([0-9A-Fa-f]{8})$", name)
    if mm:
        return int(mm.group(1), 16)
    mc = re.search(r"0x([0-9A-Fa-f]{8})", comment)
    if mc:
        return int(mc.group(1), 16)
    return None


def parse_file(path, fid):
    """-> dict(funcs=[...], data=[...], globals=set())
    funcs: {name, thumb, items: [('label', name, addr) | ('insn', Insn) |
    ('data', text, addr)], addr, local}
    data: [(section_kind, item)] with item ('label', name) | ('dir', text)"""
    funcs = []
    data = []
    globs = set()
    pools = {}
    last_label = None
    cur = None
    mode = None
    addr = None
    section = "text"
    active = [True]
    local_next = False
    for raw in read_source(path):
        code, comment = split_comment(raw)
        s = code.strip()
        comment = comment.strip()
        if not s:
            continue
        # conditional assembly (Diamond / Pearl)
        m = re.match(r"^\.(ifdef|ifndef)\s+(\w+)", s)
        if m:
            on = (m.group(2) in DEFINES) == (m.group(1) == "ifdef")
            active.append(active[-1] and on)
            continue
        if s.startswith(".else"):
            parent = active[-2] if len(active) > 1 else True
            active[-1] = parent and not active[-1]
            continue
        if s.startswith(".endif"):
            active.pop()
            continue
        if not active[-1]:
            continue
        if s.startswith((".include", ".extern", ".size", ".type", ".macro", ".endm")):
            continue
        m = re.match(r"^\.(global|public)\s+(.+)$", s)
        if m:
            for n in m.group(2).split(","):
                globs.add(n.strip())
            continue
        m = re.match(r"^(local_)?(?:non_word_aligned_)?(thumb|arm)_func_start\s+(\w+)", s)
        if m:
            mode = m.group(2) == "thumb"
            if addr is not None and "non_word" not in s:
                addr = (addr + 3) & ~3
            if addr is None:
                # no address known yet in this file (SDK modules without
                # address comments): a synthetic one, unique per file
                addr = 0x0F000000 + (sum(fid.encode()) * 0x1000) % 0x00F00000
            cur = {"name": m.group(3), "thumb": mode, "items": [], "addr": None,
                   "local": bool(m.group(1))}
            funcs.append(cur)
            section = "text"
            continue
        if re.match(r"^(thumb|arm)_func_end", s):
            continue
        if s in (".thumb", ".arm"):
            mode = s == ".thumb"
            continue
        msec = re.match(r"^(?:\.section\s+)?\.(text|rodata|data|bss|sinit|exception\w*|itcm\w*|dtcm\w*)\b", s)
        if msec:
            k = msec.group(1)
            section = ("text" if k in ("text",) or k.startswith("itcm") else
                       k if k in ("rodata", "data", "bss") else
                       "data" if k.startswith("dtcm") else "skip")
            if section != "text":
                cur = None
            continue
        if s.startswith(".previous"):
            section = "text"
            continue
        # label (possibly followed by a directive or instruction)
        m = re.match(r"^([A-Za-z_.$?][\w.$?]*):\s*(.*)$", s)
        if m:
            name, after = m.group(1), m.group(2)
            if section == "text":
                last_label = name
                la = label_addr_of(name, comment)
                if la is not None:
                    addr = la
                if cur is not None:
                    cur["items"].append(("label", name, addr))
                    if cur["addr"] is None and name == cur["name"]:
                        cur["addr"] = addr
            elif section != "skip":
                data.append((section, ("label", name)))
            if after:
                s = after.strip()
            else:
                continue
        if section == "skip":
            continue
        if section != "text":
            if s.startswith("."):
                data.append((section, ("dir", s)))
            continue
        if s.startswith("."):
            mw = re.match(r"^\.word\s+(.+)$", s)
            if mw and last_label and len(split_args(mw.group(1))) == 1:
                pools[last_label] = mw.group(1).strip()
            last_label = None
            size = directive_size(s)
            if cur is not None:
                cur["items"].append(("data", s, addr))
            if addr is not None:
                if s.startswith((".balign", ".align")):
                    n = int(s.split()[1].split(",")[0], 0)
                    n = n if s.startswith(".balign") else (1 << n)
                    addr = (addr + n - 1) & ~(n - 1)
                else:
                    addr += size
            continue
        last_label = None
        if cur is None:
            continue
        m = re.match(r"^([a-z][a-z0-9_.]*)\s*(.*)$", s)
        if not m:
            continue
        ins = Insn()
        ins.text = s
        ins.comment = comment
        ins.thumb = mode
        ins.addr = addr
        pm = parse_mnemonic(m.group(1))
        if pm is None:
            ins.op, ins.cond, ins.s, ins.suf = "?", "al", False, ""
        else:
            ins.op, ins.cond, ins.s, ins.suf = pm
        ins.args = split_args(m.group(2))
        ins.size = 4 if (not mode or ins.op == "bl" or (ins.op == "blx" and ins.args and ins.args[0].lower() not in REGS)) else 2
        cur["items"].append(("insn", ins))
        if addr is not None:
            addr += ins.size
    for f in funcs:
        if f["addr"] is None:
            mm = re.search(r"([0-9A-Fa-f]{8})$", f["name"])
            f["addr"] = int(mm.group(1), 16) if mm else None
        f["global"] = not f["local"]          # the *_func_start macros declare .global
    return {"funcs": funcs, "data": data, "globals": globs, "pools": pools}


def directive_size(s):
    d = s.split()[0]
    rest = s[len(d):].strip()
    if d in (".word", ".4byte", ".long"):
        return 4 * len(split_args(rest))
    if d in (".short", ".hword", ".2byte"):
        return 2 * len(split_args(rest))
    if d == ".byte":
        return len(split_args(rest))
    if d in (".asciz", ".string", ".ascii"):
        m = re.match(r'^"(.*)"$', rest)
        if m:
            return len(unescape(m.group(1))) + (d != ".ascii")
    if d in (".space", ".skip", ".zero"):
        return int(rest.split(",")[0], 0)
    return 0


def unescape(s):
    out = bytearray()
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s):
            n = s[i + 1]
            if n in "01234567":
                j = i + 1
                while j < len(s) and j < i + 4 and s[j] in "01234567":
                    j += 1
                out.append(int(s[i + 1:j], 8) & 0xFF)
                i = j
                continue
            if n == "x":
                j = i + 2
                while j < len(s) and s[j] in "0123456789abcdefABCDEF":
                    j += 1
                out.append(int(s[i + 2:j], 16) & 0xFF)
                i = j
                continue
            out.append({"n": 10, "t": 9, "r": 13, "0": 0, "\\": 92, '"': 34, "'": 39,
                        "a": 7, "b": 8, "f": 12, "v": 11}.get(n, ord(n)))
            i += 2
            continue
        out += ch.encode("latin-1", "replace")
        i += 1
    return bytes(out)


# ---------------------------------------------------------- expressions

class Ctx:
    """Symbols known across the whole program."""
    translated = {}    # function name -> C body name (rc_...)
    native = set()     # names provided by native C (game C, SDK C, PC layer)
    hle = {}           # names with a hand-written body (rt_hle.c): name -> C name
    data_syms = {}     # data symbol -> mangled host name (global data of the asm)
    code_labels = {}   # fid -> {label: DS address} (text labels)
    file_data = {}     # fid -> {local data label: host name}
    pools = {}         # fid -> {pool label: expression}
    refs = defaultdict(set)   # external symbol -> {"call", "addr"}
    local_native = {}  # fid -> {local function: host name of its native entry}
    host_refs = set()  # host names used as addresses by translated code


def host_sym(name, fid):
    """host symbol for an asm symbol used as a value (address)"""
    fl = Ctx.file_data.get(fid, {})
    if name in fl:
        return fl[name]
    ln = Ctx.local_native.get(fid, {})
    if name in ln:
        return ln[name]
    if name in Ctx.data_syms:
        return Ctx.data_syms[name]
    return name


TOK = re.compile(r"\s*(0x[0-9A-Fa-f]+|\d+|[A-Za-z_.$?][\w.$?]*|[-+*/()<>|&~^]{1,2})")


def expr_tokens(e):
    out = []
    pos = 0
    e = e.strip()
    while pos < len(e):
        m = TOK.match(e, pos)
        if not m:
            raise ValueError(f"expression {e!r}")
        out.append(m.group(1))
        pos = m.end()
    return out


def c_expr(e, fid, func_labels=None, usage="addr"):
    """asm expression -> C expression (u32). Symbols become host addresses;
    labels of code (this function or this file) their DS address."""
    toks = expr_tokens(e)
    parts = []
    syms = []
    for t in toks:
        if re.match(r"^[A-Za-z_.$?]", t):
            if func_labels is not None and t in func_labels and func_labels[t] is not None:
                parts.append(f"0x{func_labels[t]:08X}u")
            elif t in Ctx.code_labels.get(fid, {}) and t not in Ctx.translated_names_in(fid):
                parts.append(f"0x{Ctx.code_labels[fid][t]:08X}u")
            else:
                h = host_sym(t, fid)
                syms.append((t, h))
                Ctx.refs[t].add(usage)
                Ctx.host_refs.add(h)
                parts.append(f"SA(rcs_{cid(h)})")
        elif re.match(r"^(0x[0-9A-Fa-f]+|\d+)$", t):
            parts.append(f"0x{int(t, 0) & 0xFFFFFFFF:X}u")
        else:
            parts.append(t)
    return "(u32)(" + " ".join(parts) + ")", syms


def cid(name):
    """C identifier for an asm symbol name"""
    return re.sub(r"[^\w]", "_", name)


def _translated_names_in(fid):
    return Ctx.file_funcs.get(fid, set())


Ctx.translated_names_in = staticmethod(_translated_names_in)
Ctx.file_funcs = {}


# ---------------------------------------------------------- translation

class Untranslatable(Exception):
    pass


def reg(x):
    x = x.strip().rstrip("!").lower()
    if x in REGS:
        return REGS[x]
    raise Untranslatable(f"register {x}")


SVC = {"SVC_SoftReset": 0x00, "SVC_WaitByLoop": 0x03, "SVC_WaitIntr": 0x04, "SVC_WaitVBlankIntr": 0x05,
       "SVC_Halt": 0x06, "SVC_Div": 0x09, "SVC_DivRem": 0x09, "SVC_CpuSet": 0x0B, "SVC_CpuSetFast": 0x0C,
       "SVC_Sqrt": 0x0D, "SVC_GetCRC16": 0x0E, "SVC_IsDebugger": 0x0F, "SVC_UnpackBits": 0x10,
       "SVC_UncompressLZ8": 0x11, "SVC_UncompressLZ16FromDevice": 0x12, "SVC_UncompressHuffmanFromDevice": 0x13,
       "SVC_UncompressRL8": 0x14, "SVC_UncompressRL16FromDevice": 0x15}


CONSTS = {"GAME_VERSION": 10}


def imm(x):
    x = x.strip()
    if x.startswith("#"):
        x = x[1:]
    for k, v in CONSTS.items():
        x = re.sub(r"\b" + k + r"\b", str(v), x)
    if re.fullmatch(r"[0-9a-fA-FxX+\- ()*<>|&~]+", x):
        return eval(x, {"__builtins__": {}}) & 0xFFFFFFFF
    return int(x, 0) & 0xFFFFFFFF


def is_imm(x):
    return x.strip().startswith("#")


def rv(n, ins):
    """value of register n as an operand (pc reads ahead)"""
    if n == 15:
        return f"0x{(ins.addr + (4 if ins.thumb else 8)) & 0xFFFFFFFF:08X}u"
    return f"R({n})"


def local_subroutine_call(ins, target):
    """bl/blx to a label of the calling function: a real call when the target
    is within the reach of a plain branch (else the compiler would have used
    b), a long jump otherwise (Thumb bl as far branch)."""
    if ins.op not in ("bl", "blx") or ins.addr is None or target is None:
        return False
    return not ins.thumb or abs(target - ins.addr) < 2040


class FuncGen:
    continuations = set()    # functions that are the split-off rest of the previous one
    inner_labels = set()     # labels inside functions (not function names)

    def __init__(self, f, cname, fid):
        self.f = f
        self.cname = cname
        self.fid = fid
        self.labels = {}          # name -> addr
        self.label_addr = {}      # addr -> C label
        for it in f["items"]:
            if it[0] == "label":
                self.labels[it[1]] = it[2]
                if it[2] is not None:
                    self.label_addr.setdefault(it[2], "L_" + cid(it[1]))
        self.computed = any(it[0] == "insn" and
                            re.match(r"^add\w*\s+pc\s*,\s*pc\s*,\s*(r\d|ip|sb|sl|fp|lr)", it[1].text.strip())
                            for it in f["items"])
        if self.computed:
            for it in f["items"]:
                if it[0] == "insn" and it[1].addr is not None:
                    self.label_addr.setdefault(it[1].addr, f"L_i_{it[1].addr:08X}")
        self.out = []
        self.unimpl = 0
        self.popped = set()
        self.pcregs = set()       # registers holding a pc-relative address
        self.text_bytes = None    # {DS address: byte} of the function's in-text data
        self.uses_table = False

    # ---- in-text data (switch tables): DS address -> byte
    def build_text_bytes(self):
        tb = {}
        for it in self.f["items"]:
            if it[0] != "data" or it[2] is None:
                continue
            d = it[1]
            w = d.split()[0]
            rest = d[len(w):].strip()
            a = it[2]
            size = {".word": 4, ".4byte": 4, ".long": 4, ".short": 2, ".hword": 2, ".2byte": 2, ".byte": 1}.get(w)
            if size is None:
                continue
            for v in split_args(rest):
                try:
                    val = self.eval_num(v)
                except (ValueError, KeyError, SyntaxError, NameError):
                    val = None
                if val is not None:
                    for k in range(size):
                        tb[a + k] = (val >> (8 * k)) & 0xFF
                a += size
        self.text_bytes = tb

    def eval_num(self, e):
        toks = expr_tokens(e)
        s = ""
        for t in toks:
            if re.match(r"^[A-Za-z_.$?]", t):
                if t in self.labels and self.labels[t] is not None:
                    s += str(self.labels[t])
                elif t in Ctx.code_labels.get(self.fid, {}):
                    s += str(Ctx.code_labels[self.fid][t])
                else:
                    raise KeyError(t)
            else:
                s += t
        return eval(s, {"__builtins__": {}}) & 0xFFFFFFFF

    # ---- flag liveness (backward over the linear code, conservative)
    def liveness(self, insns):
        if self.computed:
            return [ins is not None and self.sets_flags(ins) for ins in insns]
        needed = [False] * len(insns)
        live = False
        for i in range(len(insns) - 1, -1, -1):
            ins = insns[i]
            if ins is None:
                continue
            op = ins.op
            if op in ("bl", "blx") or (op == "bx" and ins.cond == "al"):
                live = False
            elif op == "b" and ins.cond == "al":
                live = True
            sets = self.sets_flags(ins)
            reads = ins.cond != "al" or op in ("adc", "sbc", "rsc") or ("rrx" in ins.text)
            if sets:
                needed[i] = live
                full = op in ("cmp", "cmn", "add", "sub", "adc", "sbc", "rsb", "rsc", "neg") and ins.cond == "al"
                live = reads or (live and not full)
            else:
                live = live or reads
        return needed

    def sets_flags(self, ins):
        op = ins.op
        if op in ("cmp", "cmn", "tst", "teq"):
            return True
        if ins.thumb:
            if op in ("and", "eor", "lsl", "lsr", "asr", "ror", "adc", "sbc", "neg", "orr", "mul", "bic", "mvn"):
                return True
            if op in ("add", "sub", "mov"):
                regs = [a for a in ins.args if a.strip().lower() in REGS]
                hi = any(REGS[a.strip().lower()] >= 8 for a in regs)
                if op == "mov" and len(ins.args) == 2 and not is_imm(ins.args[1]) and hi:
                    return False
                if op in ("add", "sub") and hi:
                    return False
                return True
            return False
        return ins.s

    # ---- emit helpers
    def emit(self, s):
        self.out.append("    " + s)

    def cond_wrap(self, ins, body):
        if ins.cond == "al":
            for b in body:
                self.emit(b)
        else:
            self.emit(f"if (C_{ins.cond.upper()}) {{")
            for b in body:
                self.emit("    " + b)
            self.emit("}")

    def call_expr(self, name):
        """C statement calling the function `name` (translated, HLE or native)"""
        if name in SVC:
            return f"swi_call(0x{SVC[name]:X})"
        local = Ctx.local_funcs.get(self.fid, {})
        if name in local:
            return f"{local[name]}()"
        if name in Ctx.hle:
            return f"{Ctx.hle[name]}()"
        if name in Ctx.translated:
            return f"{Ctx.translated[name]}()"
        Ctx.refs[name].add("call")
        return f"ad_{cid(name)}()"

    def branch_target(self, name, ins):
        if name in self.labels and self.labels[name] is not None and name != self.f["name"]:
            return ("goto", self.label_addr[self.labels[name]])
        return ("call", self.call_expr(name))

    def op2(self, args, ins, f):
        if len(args) == 1:
            a = args[0]
            if is_imm(a):
                return f"0x{imm(a):08X}u"
            return rv(reg(a), ins)
        base = rv(reg(args[0]), ins)
        sh = args[1].strip().lower()
        if sh == "rrx":
            return f"rrx_c({base}, {int(f)})"
        m = re.match(r"^(lsl|lsr|asr|ror)\s+(.+)$", sh)
        if not m:
            # "#imm, #rot": ARM immediate with explicit rotation
            if is_imm(args[0]) and is_imm(args[1]):
                v, r = imm(args[0]), imm(args[1]) & 31
                return f"0x{((v >> r) | (v << (32 - r))) & 0xFFFFFFFF if r else v:08X}u"
            raise Untranslatable("shift " + sh)
        kind, amount = m.group(1), m.group(2)
        if amount.startswith("#"):
            n = imm(amount)
            if kind == "lsl":
                return f"lsl_c({base}, {n}u, {int(f)})" if f else (f"({base} << {n})" if n else base)
            if kind == "lsr":
                return f"lsr_i({base}, {n}u, {int(f)})"
            if kind == "asr":
                return f"asr_i({base}, {n}u, {int(f)})"
            return f"ror_c({base}, {n}u, {int(f)})"
        return f"{kind}_c({base}, {rv(reg(amount), ins)} & 0xff, {int(f)})"

    def mem_addr(self, a, ins):
        a = a.strip()
        m = re.match(r"^\[(\w+)\]$", a)
        if m:
            return rv(reg(m.group(1)), ins), None, reg(m.group(1))
        m = re.match(r"^\[(\w+),\s*(.+?)\](!?)$", a)
        if m:
            rn = reg(m.group(1))
            off = self.offset_expr(m.group(2), ins)
            e = f"({rv(rn, ins)} + {off})"
            return e, (f"R({rn}) = {e};" if m.group(3) else None), rn
        raise Untranslatable("address " + a)

    def offset_expr(self, o, ins):
        o = o.strip()
        if o.startswith("#"):
            v = imm(o) if not o[1:].strip().startswith("-") else (-int(o[1:].strip()[1:], 0)) & 0xFFFFFFFF
            return f"0x{v:X}u"
        neg = o.startswith("-")
        if neg:
            o = o[1:]
        parts = split_args(o)
        e = self.op2(parts, ins, False)
        return f"(u32)-(s32)({e})" if neg else e

    # ---- per instruction
    def translate(self, ins, need_flags):
        op, a = ins.op, ins.args
        f = need_flags
        T = ins.thumb
        # pc-relative registers: any write ends it, except index additions
        written = None
        if op in ALU and a and op not in ("cmp", "cmn", "tst", "teq"):
            try:
                written = reg(a[0])
            except Untranslatable:
                written = None
        if op == "nop" or op == "pld":
            return
        if op == "b":
            kind, t = self.branch_target(a[0].strip(), ins)
            if kind == "goto":
                tgt = self.labels.get(a[0].strip())
                if tgt is not None and ins.addr is not None and tgt <= ins.addr:
                    self.cond_wrap(ins, ["LOOP_TICK();", f"goto {t};"])
                else:
                    self.cond_wrap(ins, [f"goto {t};"])
            else:
                self.cond_wrap(ins, [f"{t}; return;"])
            return
        if op in ("bl", "blx") and a[0].strip().lower() not in REGS:
            ret = (ins.addr + 4) | (1 if T else 0) if ins.addr is not None else 0
            name = a[0].strip()
            if name in self.labels and self.labels[name] is not None and name != self.f["name"] \
                    and name not in Ctx.translated:
                if local_subroutine_call(ins, self.labels[name]):
                    self.cond_wrap(ins, [f"LR = 0x{ret:08X}u;", f"{self.call_expr(name)};"])
                    self.pcregs.clear()
                    return
                self.cond_wrap(ins, [f"LR = 0x{ret:08X}u;", f"goto {self.label_addr[self.labels[name]]};"])
                return
            if T and op == "bl":
                if name == self.f["name"] and name in FuncGen.continuations:
                    self.cond_wrap(ins, [f"LR = 0x{ret:08X}u;", "LOOP_TICK();",
                                         f"goto {self.label_addr[self.labels[name]]};"])
                    return
                target = Ctx.code_labels.get(self.fid, {}).get(name)
                if ((name in FuncGen.inner_labels and name not in self.labels) or name in FuncGen.continuations) \
                        and not local_subroutine_call(ins, target):
                    # out of reach of a plain branch: a far jump, not a call
                    t = self.call_expr(name)
                    self.cond_wrap(ins, [f"LR = 0x{ret:08X}u;", f"{t}; return;"])
                    return
            t = self.call_expr(name)
            self.cond_wrap(ins, [f"LR = 0x{ret:08X}u;", f"{t};"])
            self.pcregs.clear()
            return
        if op == "blx":
            n = reg(a[0])
            ret = ((ins.addr + 2) | 1 if T else ins.addr + 4) if ins.addr is not None else 0
            self.cond_wrap(ins, [f"{{ u32 t_ = R({n}); LR = 0x{ret:08X}u; call_addr(t_); }}"])
            self.pcregs.clear()
            return
        if op == "bx":
            n = reg(a[0])
            if n == 14 or n in self.popped:
                self.cond_wrap(ins, ["return;"])
            else:
                self.cond_wrap(ins, [f"call_addr(R({n})); return;"])
            return
        if op in ("push", "pop") or op in ("ldm", "stm"):
            return self.ldm_stm(ins)
        if op in ("ldr", "str"):
            return self.ldr_str(ins)
        if op in ("swi", "svc"):
            n = imm(a[0]) if a else 0
            if not T:
                n >>= 16 if n > 0xFF else 0
            self.cond_wrap(ins, [f"swi_call(0x{n:X});"])
            return
        if op == "mrs":
            self.cond_wrap(ins, [f"R({reg(a[0])}) = cpsr_read();"])
            return
        if op == "msr":
            field = a[0].strip().lower()
            mask = 0
            if "_" in field:
                for ch in field.split("_")[1]:
                    mask |= {"c": 0xFF, "x": 0xFF00, "s": 0xFF0000, "f": 0xFF000000}[ch]
            else:
                mask = 0xFF0000FF
            if field.startswith("spsr"):
                self.cond_wrap(ins, [f"g.spsr = (g.spsr & ~0x{mask:08X}u) | ({self.op2(a[1:], ins, False)} & 0x{mask:08X}u);"])
            else:
                self.cond_wrap(ins, [f"cpsr_write({self.op2(a[1:], ins, False)}, 0x{mask:08X}u);"])
            return
        if op in ("mcr", "mrc"):
            rd = reg(a[2])
            cn, cm = int(a[3].strip()[1:]), int(a[4].strip()[1:])
            op2 = int(a[5], 0) if len(a) > 5 else 0
            if op == "mcr":
                self.cond_wrap(ins, [f"cp15_write({cn}, {cm}, {op2}, R({rd}));"])
            else:
                self.cond_wrap(ins, [f"R({rd}) = cp15_read({cn}, {cm}, {op2});"])
            return
        if op == "bkpt":
            self.cond_wrap(ins, [f'UNIMPL("{self.cname}", "bkpt");'])
            return
        # pc-relative address (Thumb "add rX, pc", ARM "add rX, pc, #n")
        is_pc_add = (op == "add" and len(a) >= 2 and reg(a[0]) != 15 and
                     ((len(a) == 2 and a[1].strip().lower() == "pc") or
                      (len(a) == 3 and a[1].strip().lower() == "pc")))
        keep = (op == "add" and written in self.pcregs and len(a) == 2) or \
               (op == "add" and written in self.pcregs and len(a) == 3 and reg(a[1]) == written)
        self.alu(ins, f)
        if written is not None:
            if is_pc_add:
                self.pcregs.add(written)
            elif not keep:
                self.pcregs.discard(written)

    def set_pc(self, ins, expr):
        cases = "".join(f"case 0x{ad:08X}u: goto {lb}; " for ad, lb in sorted(self.label_addr.items()))
        return [f"{{ u32 t_ = ({expr}) & ~1u; switch (t_) {{ {cases}default: call_addr(t_ | {1 if ins.thumb else 0}); return; }} }}"]

    def alu(self, ins, f):
        op, a, T = ins.op, ins.args, ins.thumb
        A = len(a)
        body = []
        if op in ("cmp", "cmn", "tst", "teq"):
            x = rv(reg(a[0]), ins)
            y = self.op2(a[1:], ins, op in ("tst", "teq") and f)
            if op == "cmp":
                body.append(f"sub_f({x}, {y});")
            elif op == "cmn":
                body.append(f"add_f({x}, {y});")
            elif op == "tst":
                body.append(f"SET_NZ({x} & {y});")
            else:
                body.append(f"SET_NZ({x} ^ {y});")
            self.cond_wrap(ins, body if f else [])
            return
        if op in ("mul", "mla"):
            if T:
                d, s_ = reg(a[0]), reg(a[1])
                e = f"R({d}) * R({s_})"
            else:
                d = reg(a[0])
                e = f"R({reg(a[1])}) * R({reg(a[2])})" + (f" + R({reg(a[3])})" if op == "mla" else "")
            body.append(f"R({d}) = {e};")
            if f:
                body.append(f"SET_NZ(R({d}));")
            self.cond_wrap(ins, body)
            return
        if op in ("smull", "umull", "smlal", "umlal"):
            lo, hi, x, y = (reg(v) for v in a[:4])
            sgn = op[0] == "s"
            prod = f"((s64)(s32)R({x}) * (s64)(s32)R({y}))" if sgn else f"((u64)R({x}) * (u64)R({y}))"
            if op.endswith("lal"):
                prod = f"({prod} + (s64)(((u64)R({hi}) << 32) | R({lo})))"
            body.append(f"{{ u64 p_ = (u64){prod}; R({lo}) = (u32)p_; R({hi}) = (u32)(p_ >> 32);"
                        + (f" g.n = R({hi}) >> 31; g.z = !p_;" if f else "") + " }")
            self.cond_wrap(ins, body)
            return
        if op == "clz":
            self.cond_wrap(ins, [f"R({reg(a[0])}) = clz32(R({reg(a[1])}));"])
            return
        if op.startswith(("smul", "smla")):
            d = reg(a[0])
            x, y = reg(a[1]), reg(a[2])
            if op in ("smulwb", "smulwt", "smlawb", "smlawt"):
                half = f"(s16)(R({y}) {'>> 16' if op[-1] == 't' else ''})"
                e = f"(u32)(((s64)(s32)R({x}) * {half}) >> 16)"
            else:
                hx = f"(s16)(R({x}) {'>> 16' if op[4] == 't' else ''})"
                hy = f"(s16)(R({y}) {'>> 16' if op[5] == 't' else ''})"
                e = f"(u32)((s32){hx} * (s32){hy})"
            if op.startswith("smla"):
                e = f"({e} + R({reg(a[3])}))"
            self.cond_wrap(ins, [f"R({d}) = {e};"])
            return
        if op in ("qadd", "qsub", "qdadd", "qdsub"):
            d, x, y = reg(a[0]), reg(a[1]), reg(a[2])
            yy = f"(s64)sat32(2 * (s64)(s32)R({y}))" if op.startswith("qd") else f"(s64)(s32)R({y})"
            sign = "+" if "add" in op else "-"
            self.cond_wrap(ins, [f"R({d}) = (u32)sat32((s64)(s32)R({x}) {sign} {yy});"])
            return
        d = reg(a[0])
        if op == "neg":
            src = rv(reg(a[1]), ins)
            e = f"sub_f(0, {src})" if f else f"(u32)-(s32){src}"
        elif T and op in ("lsl", "lsr", "asr", "ror"):
            if A == 3:
                n = imm(a[2])
                fn = {"lsl": "lsl_c", "lsr": "lsr_i", "asr": "asr_i", "ror": "ror_c"}[op]
                e = f"{fn}({rv(reg(a[1]), ins)}, {n}u, {int(f)})"
            else:
                e = f"{op}_c(R({d}), R({reg(a[1])}) & 0xff, {int(f)})"
            if f:
                e = f"({{ u32 r_ = {e}; SET_NZ(r_); r_; }})"
        elif not T and op in ("lsl", "lsr", "asr", "ror"):
            e = self.op2([a[1], f"{op} {a[2]}"], ins, f)
            if f:
                e = f"({{ u32 r_ = {e}; SET_NZ(r_); r_; }})"
        else:
            if op in ("mov", "mvn"):
                src = a[1:]
                x = None
            elif A == 2 and op in ("add", "sub", "adc", "sbc", "and", "orr", "eor", "bic", "rsb"):
                x = rv(d, ins)
                src = a[1:]
            else:
                x = rv(reg(a[1]), ins)
                src = a[2:]
            logical = op in ("mov", "mvn", "and", "orr", "eor", "bic")
            y = self.op2(src, ins, f and logical)
            if op == "add" and T and x is not None and len(a) == 2 and a[1].strip().lower() == "pc":
                pass
            if op == "mov":
                e = y
            elif op == "mvn":
                e = f"~{y}"
            elif op == "and":
                e = f"({x} & {y})"
            elif op == "orr":
                e = f"({x} | {y})"
            elif op == "eor":
                e = f"({x} ^ {y})"
            elif op == "bic":
                e = f"({x} & ~{y})"
            elif op == "add":
                e = f"add_f({x}, {y})" if f else f"({x} + {y})"
            elif op == "sub":
                e = f"sub_f({x}, {y})" if f else f"({x} - {y})"
            elif op == "rsb":
                e = f"sub_f({y}, {x})" if f else f"({y} - {x})"
            elif op == "adc":
                e = f"adc_f({x}, {y})" if f else f"adc({x}, {y})"
            elif op == "sbc":
                e = f"sbc_f({x}, {y})" if f else f"sbc({x}, {y})"
            elif op == "rsc":
                e = f"sbc_f({y}, {x})" if f else f"sbc({y}, {x})"
            else:
                raise Untranslatable(op)
            if f and logical:
                e = f"({{ u32 r_ = {e}; SET_NZ(r_); r_; }})"
        if d == 15:
            if op == "mov" and a[1].strip().lower() == "lr":
                self.cond_wrap(ins, ["return;"])
            else:
                self.cond_wrap(ins, self.set_pc(ins, e))
            return
        if op == "mov" and len(a) == 2 and a[1].strip().lower() == "lr":
            self.popped.add(d)
        elif d in self.popped and d != 14:
            self.popped.discard(d)
        self.cond_wrap(ins, [f"R({d}) = {e};"])

    def literal(self, lab):
        """value of a literal pool entry / =expression -> C expression"""
        pools = Ctx.pools.get(self.fid, {})
        if lab in pools:
            e = pools[lab]
        else:
            e = lab
        if re.fullmatch(r"\s*(-?0x[0-9A-Fa-f]+|-?\d+)\s*", e):
            return f"0x{int(e, 0) & 0xFFFFFFFF:08X}u"
        ce, _ = c_expr(e, self.fid, self.labels)
        return ce

    def ldr_str(self, ins):
        op, a, suf, T = ins.op, ins.args, ins.suf, ins.thumb
        rd = reg(a[0])
        load = op == "ldr"
        size = {"": 32, "b": 8, "h": 16, "sb": 8, "sh": 16, "d": 64, "t": 32, "bt": 8}[suf]
        if suf == "d":
            raise Untranslatable("ldrd/strd")
        signed = suf in ("sb", "sh")
        if load and len(a) == 2 and not a[1].strip().startswith("["):
            lab = a[1].strip()
            if lab.startswith("="):
                val = self.literal(lab[1:])
            else:
                if lab not in Ctx.pools.get(self.fid, {}):
                    raise Untranslatable("literal " + lab)
                val = self.literal(lab)
            body = [f"R({rd}) = {val};"] if rd != 15 else self.set_pc(ins, val)
            self.cond_wrap(ins, body)
            self.pcregs.discard(rd)
            return
        if len(a) >= 3 and re.match(r"^\[\w+\]$", a[1].strip()):
            rn = reg(a[1].strip()[1:-1])
            addr = f"R({rn})"
            wb = f"R({rn}) = R({rn}) + {self.offset_expr(', '.join(a[2:]), ins)};"
        else:
            addr, wb, rn = self.mem_addr(", ".join(a[1:]), ins)
        pcrel = rn in self.pcregs or rn == 15
        if pcrel and load:
            # a table inside this function's code (switch): read at translation
            self.uses_table = True
            rdfn = {32: "tb_rd32", 16: "tb_rds16" if signed else "tb_rd16", 8: "tb_rds8" if signed else "tb_rd8"}[size]
            body = [f"{{ u32 a_ = {addr}; R({rd}) = (u32){rdfn}(RC_TBL, a_); }}"]
            self.cond_wrap(ins, body)
            self.pcregs.discard(rd)
            return
        rdfn = {32: "rd32r" if not T else "rd32", 16: "rds16" if signed else "rd16", 8: "rds8" if signed else "rd8"}[size]
        wrfn = {32: "wr32", 16: "wr16", 8: "wr8"}[size]
        body = []
        if load:
            body.append(f"{{ u32 a_ = {addr}; u32 v_ = (u32){rdfn}(a_);")
            if wb:
                body.append("  " + wb)
            if rd == 15:
                if "sp" in a[1].lower() and wb:
                    body.append("  return; }")
                else:
                    body.extend(["  " + s for s in self.set_pc(ins, "v_")])
                    body.append("}")
            else:
                body.append(f"  R({rd}) = v_; }}")
            self.pcregs.discard(rd)
        else:
            val = rv(rd, ins) if rd != 15 else f"0x{(ins.addr + 12) & 0xFFFFFFFF:08X}u"
            body.append(f"{{ u32 a_ = {addr}; {wrfn}(a_, {val});" + (f" {wb}" if wb else "") + " }")
        self.cond_wrap(ins, body)

    def reglist(self, s):
        s = s.strip()
        if s.endswith("^"):
            s = s[:-1].strip()
        if not (s.startswith("{") and s.endswith("}")):
            raise Untranslatable("reglist " + s)
        out = []
        for p in s[1:-1].split(","):
            p = p.strip()
            if not p:
                continue
            if "-" in p:
                x, y = p.split("-")
                out.extend(range(reg(x), reg(y) + 1))
            else:
                out.append(reg(p))
        return sorted(set(out))

    def ldm_stm(self, ins):
        op, a = ins.op, ins.args
        if op == "push":
            base, wb, mode, regs, load = 13, True, "db", self.reglist(a[0]), False
        elif op == "pop":
            base, wb, mode, regs, load = 13, True, "ia", self.reglist(a[0]), True
        else:
            b = a[0].strip()
            wb = b.endswith("!")
            base = reg(b)
            regs = self.reglist(a[1])
            load = op == "ldm"
            mode = {"fd": "ia" if load else "db", "ea": "db" if load else "ia",
                    "fa": "da" if load else "ib", "ed": "ib" if load else "da"}.get(ins.suf, ins.suf)
        n = len(regs)
        start = {"ia": "0", "ib": "4", "da": f"(u32)-{4 * n - 4}", "db": f"(u32)-{4 * n}"}[mode]
        final = {"ia": f"{4 * n}", "ib": f"{4 * n}", "da": f"(u32)-{4 * n}", "db": f"(u32)-{4 * n}"}[mode]
        body = [f"{{ u32 a_ = R({base}) + {start};"]
        ret = False
        for i, r in enumerate(regs):
            if load:
                if r == 15:
                    ret = True
                    continue
                body.append(f"  R({r}) = rd32(a_ + {4 * i});")
                self.popped.add(r)
                self.pcregs.discard(r)
            else:
                val = f"R({r})" if r != 15 else f"0x{(ins.addr + 12) & 0xFFFFFFFF:08X}u"
                body.append(f"  wr32(a_ + {4 * i}, {val});")
        if wb and not (load and base in regs):
            body.append(f"  R({base}) = R({base}) + {final};")
        if ret:
            body.append("  return;")
        body.append("}")
        self.cond_wrap(ins, body)

    def generate(self):
        items = self.f["items"]
        insns = [it[1] if it[0] == "insn" else None for it in items]
        needed = self.liveness(insns)
        self.build_text_bytes()
        head = []
        a = self.f["addr"]
        head.append(f"void {self.cname}(void) {{")
        head.append(f"    /* {self.f['name']} 0x{a:08X} {'thumb' if self.f['thumb'] else 'arm'} */"
                    if a is not None else f"    /* {self.f['name']} */")
        head.append(f"    FN_ENTER(0x{(a or 0) | (1 if self.f['thumb'] else 0):08X}u);")
        entry = getattr(self, "entry_label", None)
        if entry:
            head.append(f"    goto {self.label_addr[self.labels[entry]]};")
        prev_mov_lr_pc = False
        prev_ldr_lr = False
        emitted = set()
        for idx, it in enumerate(items):
            if it[0] == "label":
                lb = "L_" + cid(it[1])
                if it[2] is not None and self.label_addr.get(it[2]) == lb and lb not in emitted:
                    emitted.add(lb)
                    self.out.append(f"{lb}:;")
                    self.pcregs.clear()
                continue
            if it[0] == "data":
                d = it[1]
                mw = re.match(r"^\.word\s+(0x[0-9A-Fa-f]{8})\s*$", d)
                if mw and not self.f["thumb"]:
                    v = int(mw.group(1), 16)
                    if (v & 0x0FB00FF0) == 0x01000090:      # SWP / SWPB as a raw word
                        rn, rd, rm = (v >> 16) & 15, (v >> 12) & 15, v & 15
                        byte = (v >> 22) & 1
                        rdf, wrf = ("rd8", "wr8") if byte else ("rd32", "wr32")
                        body = f"{{ u32 a_ = R({rn}); u32 t_ = {rdf}(a_); {wrf}(a_, R({rm})); R({rd}) = t_; }}"
                        cond = v >> 28
                        if cond != 0xE:
                            names = ["EQ", "NE", "HS", "LO", "MI", "PL", "VS", "VC", "HI", "LS", "GE", "LT", "GT", "LE"]
                            body = f"if (C_{names[cond]}) " + body
                        self.emit(body)
                continue
            ins = it[1]
            if self.computed and ins.addr is not None:
                lb = self.label_addr.get(ins.addr)
                if lb and lb.startswith("L_i_") and lb not in emitted:
                    emitted.add(lb)
                    self.out.append(f"{lb}:;")
            try:
                if prev_mov_lr_pc and ins.op == "bx" and ins.cond == "al":
                    n = reg(ins.args[0])
                    self.emit(f"{{ u32 t_ = R({n}); LR = 0x{ins.addr + 4:08X}u; call_addr(t_); }}")
                    prev_mov_lr_pc = False
                    continue
                if prev_mov_lr_pc and ins.op == "ldr" and reg(ins.args[0]) == 15:
                    addr, wb, _ = self.mem_addr(", ".join(ins.args[1:]), ins)
                    self.emit(f"{{ u32 t_ = rd32({addr}); LR = 0x{ins.addr + 4:08X}u; call_addr(t_); }}")
                    prev_mov_lr_pc = False
                    continue
                if prev_ldr_lr and ins.op == "bx" and ins.cond == "al" and reg(ins.args[0]) != 14:
                    n = reg(ins.args[0])
                    self.emit(f"{{ u32 r_ = LR; call_addr(R({n})); call_addr(r_); return; }}")
                    prev_ldr_lr = False
                    prev_mov_lr_pc = False
                    continue
                prev_ldr_lr = (ins.op == "ldr" and ins.cond == "al" and len(ins.args) >= 2
                               and ins.args[0].strip() == "lr")
                prev_mov_lr_pc = (ins.op == "mov" and not ins.thumb and len(ins.args) == 2
                                  and ins.args[0].strip() == "lr" and ins.args[1].strip() == "pc")
                if ins.op == "?":
                    raise Untranslatable("mnemonic")
                if ins.addr is None:
                    raise Untranslatable("no address")
                self.translate(ins, needed[idx])
            except (Untranslatable, ValueError, KeyError, IndexError) as e:
                self.unimpl += 1
                txt = ins.text.replace("\\", "\\\\").replace('"', '\\"')
                self.emit(f'UNIMPL("{self.cname}", "{txt}");  /* {e} */')
        nxt = self.f.get("next")
        if nxt:
            self.emit(f"{nxt}();  /* falls through into the next function */")
        self.out.append("}")
        pre = []
        if self.uses_table:
            tb = self.text_bytes
            if tb:
                lo, hi = min(tb), max(tb)
                vals = ",".join(str(tb.get(x, 0)) for x in range(lo, hi + 1))
                pre.append(f"static const u8 tbl_{self.cname}[] = {{{vals}}};")
                pre.append(f"#define RC_TBL tbl_{self.cname}, 0x{lo:08X}u, {hi - lo + 1}u")
            else:
                pre.append(f"#define RC_TBL NULL, 0u, 0u")
            return pre + head + self.out + ["#undef RC_TBL"]
        return head + self.out


# ---------------------------------------------------------------- data

DATA_KIND_SECTION = {"rodata": "rdata", "data": "data", "bss": "data"}

# Read-only data a few bytes before a table: some code indexes a table from
# one entry before its symbol, where the DS linker placed the end of the
# previous object's data (e.g. ov05_021E8310.s reads [ov05_021F78C4 - 4],
# the last word of ov05_021F789C in ov05_021E7C00.s). Host linking does not
# keep that order, so before each file's first read-only symbol we copy the
# last RODATA_TAIL bytes of the read-only data that ends at its DS address.
RODATA_TAIL = 16
RODATA_TAILS = {}   # DS end address -> trailing bytes (numeric data only)


def numeric_bytes(d):
    """bytes of a data directive made of plain numbers, else None"""
    w = d.split()[0]
    rest = d[len(w):].strip()
    width = {".word": 4, ".4byte": 4, ".long": 4, ".short": 2, ".hword": 2, ".2byte": 2, ".byte": 1}.get(w)
    if width is not None:
        out = b""
        for v in split_args(rest):
            v = v.strip()
            if not re.fullmatch(r"-?(0x[0-9A-Fa-f]+|\d+)", v):
                return None
            out += (int(v, 0) & ((1 << (8 * width)) - 1)).to_bytes(width, "little")
        return out
    if w in (".space", ".skip", ".zero"):
        q = [x.strip() for x in rest.split(",")]
        return bytes([int(q[1], 0) if len(q) > 1 else 0]) * int(q[0], 0)
    if w in (".global", ".public", ".type", ".size"):
        return b""
    return None


def collect_rodata_tails(data):
    """record the tail of each run of read-only data whose start is known"""
    start, buf = None, b""
    def close():
        if start is not None and buf is not None and len(buf) >= 4:
            RODATA_TAILS[start + len(buf)] = buf[-RODATA_TAIL:]
    for kind, item in data + [(None, None)]:
        if kind != "rodata":
            close()
            start, buf = None, b""
            continue
        if item[0] == "label":
            if start is None and buf == b"":
                start = label_addr_of(item[1], "")
            continue
        if item[1].startswith((".balign", ".align")):
            if buf is not None and len(buf) % 4:
                close()
                start, buf = None, None   # padding of unknown size: stop here
            continue
        b = numeric_bytes(item[1]) if buf is not None else None
        if b is None:
            buf = None
        else:
            buf += b


def rodata_head(name):
    """bytes to place before read-only symbol `name` (see RODATA_TAILS)"""
    a = label_addr_of(name, "")
    if a is None or a % 4:
        return b""
    t = RODATA_TAILS.get(a, b"")
    return t[len(t) % 4:]


def emit_data(fid, module, data, globs, file_funcs, out_lines, data_syms_out):
    """the asm file's data sections -> host assembly (.S, run through cpp).
    Symbols: global ones keep their name, local labels become rcl_<fid>_<l>.
    `module` = "main" or "ovlNNN": section grouping for the overlay reset."""
    cur_kind = None
    for kind, item in data:
        sec = DATA_KIND_SECTION[kind]
        if kind != cur_kind:
            if sec == "rdata":
                out_lines.append("\t.section .rdata,\"dr\"")
            else:
                out_lines.append(f"\tDATA_SECTION({module})")
            # every object's sections start 4-aligned on the DS (the code
            # reads words from them); another file's data may precede here
            out_lines.append("\t.balign 4")
            cur_kind = kind
            head = rodata_head(item[1]) if kind == "rodata" and item[0] == "label" else b""
            if head:
                out_lines.append("\t.byte " + ",".join(str(x) for x in head) + "  /* DS neighbor, see RODATA_TAILS */")
        if item[0] == "label":
            name = item[1]
            h = data_syms_out[name]
            if name in globs:
                out_lines.append(f"\t.globl SYM({h})")
            else:
                out_lines.append(f"\t.globl SYM({h})")
            out_lines.append(f"SYM({h}):")
            continue
        d = item[1]
        w = d.split()[0]
        rest = d[len(w):].strip()
        if w in (".word", ".4byte", ".long"):
            vals = [data_value(v, fid, data_syms_out) for v in split_args(rest)]
            out_lines.append("\t.long " + ", ".join(vals))
        elif w in (".short", ".hword", ".2byte"):
            vals = [data_value(v, fid, data_syms_out) for v in split_args(rest)]
            out_lines.append("\t.short " + ", ".join(vals))
        elif w == ".byte":
            vals = [data_value(v, fid, data_syms_out) for v in split_args(rest)]
            out_lines.append("\t.byte " + ", ".join(vals))
        elif w in (".asciz", ".string", ".ascii"):
            m = re.match(r'^"(.*)"$', rest)
            bs = unescape(m.group(1)) + (b"\0" if w != ".ascii" else b"")
            if bs:
                out_lines.append("\t.byte " + ",".join(str(b) for b in bs))
        elif w in (".space", ".skip", ".zero"):
            p = [x.strip() for x in rest.split(",")]
            fill = int(p[1], 0) if len(p) > 1 else 0
            out_lines.append(f"\t.fill {int(p[0], 0)}, 1, {fill}")
        elif w == ".balign":
            out_lines.append(f"\t.balign {int(rest.split(',')[0], 0)}")
        elif w == ".align":
            out_lines.append(f"\t.balign {1 << int(rest.split(',')[0], 0)}")
        elif w == ".incbin":
            m = re.match(r'^"(.*)"', rest)
            out_lines.append(f"\t.incbin \"{m.group(1)}\"")
        elif w in (".global", ".public", ".type", ".size"):
            pass
        else:
            raise SystemExit(f"{fid}: unsupported data directive {d}")


def data_value(v, fid, local_syms):
    v = v.strip()
    if re.fullmatch(r"-?(0x[0-9A-Fa-f]+|\d+)", v):
        return v
    toks = expr_tokens(v)
    out = []
    for t in toks:
        if re.match(r"^[A-Za-z_.$?]", t):
            if t in local_syms:
                out.append(f"SYM({local_syms[t]})")
            elif t in Ctx.code_labels.get(fid, {}) and t not in Ctx.translated:
                out.append(f"0x{Ctx.code_labels[fid][t]:08X}")
            else:
                Ctx.refs[t].add("addr")
                out.append(f"SYM({host_sym(t, fid)})")
        else:
            out.append(t)
    return " ".join(out)


# ---------------------------------------------------------------- driver

def ends_open(f):
    for it in reversed(f["items"]):
        if it[0] == "label":
            continue
        if it[0] == "data":
            if it[1].startswith((".balign", ".align")):
                continue
            return False
        ins = it[1]
        if ins.op == "nop":
            continue
        a = [x.strip().lower() for x in ins.args]
        if ins.cond == "al":
            if ins.op in ("b", "bx"):
                return False
            if ins.op in ("pop", "ldm") and "pc" in ins.text.lower().split(",", 1)[-1]:
                return False
            if a and a[0] == "pc":
                return False
        return True
    return False


def write_if_changed(path, text):
    if os.path.exists(path) and open(path, encoding="utf-8").read() == text:
        return
    with open(path, "w", encoding="utf-8", newline="\n") as o:
        o.write(text)


def asm_files():
    """[(fid, path, module)] of the assembly the PC port translates"""
    out = []
    for n in sorted(os.listdir(os.path.join(ARM9, "asm"))):
        if n.endswith(".s"):
            fid = n[:-2]
            out.append((fid, os.path.join(ARM9, "asm", n), "main"))
    ovdir = os.path.join(ARM9, "overlays")
    for ov in sorted(os.listdir(ovdir)):
        ad = os.path.join(ovdir, ov, "asm")
        if not os.path.isdir(ad):
            continue
        for n in sorted(os.listdir(ad)):
            if n.endswith(".s"):
                out.append((n[:-2], os.path.join(ad, n), f"ovl{int(ov):03d}"))
    return out


def main():
    global CPP
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--version", choices=["diamond", "pearl"], default="diamond")
    ap.add_argument("--cpp", default=os.environ.get("CC", "clang"))
    ap.add_argument("--chunk", type=int, default=400)
    ap.add_argument("--protos", default=None,
                    help="protos.json (protos.py): functions the C defines are not translated")
    ap.add_argument("--hle", default=os.path.join(os.path.dirname(__file__), "hle.txt"),
                    help="names with a hand-written body (one per line, '#' comments)")
    a = ap.parse_args()
    CPP = a.cpp
    DEFINES.clear()
    DEFINES.update({"DIAMOND" if a.version == "diamond" else "PEARL", "ENGLISH"})
    CONSTS["GAME_VERSION"] = 10 if a.version == "diamond" else 11
    if os.path.exists(a.hle):
        for l in open(a.hle, encoding="utf-8"):
            l = l.split("#")[0].strip()
            if l:
                Ctx.hle[l] = "hle_" + cid(l)

    native_defs = set()
    if a.protos:
        for fd in json.load(open(a.protos))["files"].values():
            for d in fd.get("defs", []):
                if not d.get("static") and not d.get("in_header"):
                    native_defs.add(d["name"])
    Ctx.native_defs = native_defs
    files = {}
    modules = {}
    for fid, path, module in asm_files():
        files[fid] = parse_file(path, fid)
        if native_module(fid):
            # the PC provides the functions natively; the data stays
            files[fid]["funcs"] = []
        modules[fid] = module

    # symbol tables
    Ctx.local_funcs = {}
    for fid, p in files.items():
        labs = Ctx.code_labels.setdefault(fid, {})
        pools = Ctx.pools.setdefault(fid, {})
        pools.update(p["pools"])
        names = set()
        for f in p["funcs"]:
            names.add(f["name"])
            items = f["items"]
            for k, it in enumerate(items):
                if it[0] == "label" and it[2] is not None:
                    labs.setdefault(it[1], it[2])
                if it[0] == "label" and k + 1 < len(items) and items[k + 1][0] == "data":
                    d = items[k + 1][1]
                    mw = re.match(r"^\.word\s+(.+)$", d)
                    if mw and len(split_args(mw.group(1))) == 1:
                        pools[it[1]] = mw.group(1).strip()
        Ctx.file_funcs[fid] = names
        for f in p["funcs"]:
            if f["global"] and f["name"] in native_defs:
                f["native"] = True
                continue
            if f["global"]:
                if f["name"] in Ctx.translated:
                    print(f"warning: {f['name']} defined twice ({fid})", file=sys.stderr)
                Ctx.translated[f["name"]] = "rc_" + cid(f["name"])
            else:
                Ctx.local_funcs.setdefault(fid, {})[f["name"]] = f"rc_{cid(fid)}__{cid(f['name'])}"
                Ctx.local_native.setdefault(fid, {})[f["name"]] = f"rcn_{cid(fid)}__{cid(f['name'])}"
        for i, f in enumerate(p["funcs"]):
            FuncGen.inner_labels.update(it[1] for it in f["items"] if it[0] == "label" and it[1] != f["name"])
            if i and f["thumb"] and p["funcs"][i - 1]["thumb"] and ends_open(p["funcs"][i - 1]):
                first = next((it[1] for it in f["items"] if it[0] == "insn"), None)
                if first is not None and first.op not in ("push", "stm"):
                    FuncGen.continuations.add(f["name"])
    FuncGen.inner_labels -= set(Ctx.translated)
    # data symbols: globals keep their name; locals get a per-file name
    file_data_syms = {}
    for fid, p in files.items():
        collect_rodata_tails(p["data"])
    for fid, p in files.items():
        m = {}
        for kind, item in p["data"]:
            if item[0] == "label":
                n = item[1]
                m[n] = n if n in p["globals"] else f"rcl_{cid(fid)}_{cid(n)}"
        file_data_syms[fid] = m
        Ctx.file_data[fid] = {n: h for n, h in m.items() if h != n}
        for n, h in m.items():
            if h == n:
                Ctx.data_syms[n] = n

    # labels branched to from another function: secondary entry points
    BR = re.compile(r"^b(l|lx)?(eq|ne|hs|cs|lo|cc|mi|pl|vs|vc|hi|ls|ge|lt|gt|le|al)?$")
    entries = {}
    for fid, p in files.items():
        owner = {}
        for f in p["funcs"]:
            for it in f["items"]:
                if it[0] == "label" and it[2] is not None and it[1] != f["name"]:
                    owner[it[1]] = (f, it[2])
        for f in p["funcs"]:
            for it in f["items"]:
                if it[0] != "insn" or not it[1].args:
                    continue
                if not BR.match(it[1].text.split()[0]):
                    continue
                tgt = it[1].args[0].strip()
                if tgt in owner and owner[tgt][0] is not f:
                    entries.setdefault(fid, {})[tgt] = owner[tgt]
                elif tgt in owner and local_subroutine_call(it[1], owner[tgt][1]):
                    entries.setdefault(fid, {})[tgt] = owner[tgt]
    for fid, es in entries.items():
        for lab, (ef, _) in es.items():
            base = Ctx.translated.get(ef["name"]) or Ctx.local_funcs.get(fid, {}).get(ef["name"])
            Ctx.local_funcs.setdefault(fid, {})[lab] = f"{base}__{cid(lab)}"

    os.makedirs(a.out, exist_ok=True)
    total_ins = total_unimpl = 0
    reasons = defaultdict(int)
    decls = []
    manifest = {"functions": [], "data": [], "files": []}
    for fid, p in files.items():
        fs = p["funcs"]
        loc = Ctx.local_funcs.get(fid, {})
        for i, f in enumerate(fs):
            nx = fs[i + 1]["name"] if i + 1 < len(fs) else None
            f["next"] = (loc.get(nx) or Ctx.translated.get(nx)) if nx and ends_open(f) else None
        chunks = [fs[i:i + a.chunk] for i in range(0, len(fs), a.chunk)] or [[]]
        cfiles = []
        for ci, chunk in enumerate(chunks):
            if not chunk:
                continue
            lines = ['#include "cpu.h"', '#include "rc_decls.h"', ""]
            for f in chunk:
                if f.get("native"):
                    continue
                cn = loc.get(f["name"]) or Ctx.translated[f["name"]]
                gen = FuncGen(f, cn, fid)
                body = gen.generate()
                lines.extend(body)
                lines.append("")
                total_ins += sum(1 for it in f["items"] if it[0] == "insn")
                total_unimpl += gen.unimpl
                for l in body:
                    m = re.search(r"/\* (.+?) \*/$", l)
                    if "UNIMPL(" in l and m:
                        reasons[m.group(1).split(" ")[0]] += 1
                decls.append(f"void {cn}(void);")
                # an HLE function's entry points (C callers, dispatch by address)
                # go to its hand-written body, like the calls from the asm
                manifest["functions"].append({
                    "name": f["name"], "body": Ctx.hle.get(f["name"], cn), "file": fid, "module": modules[fid],
                    "global": f["global"], "thumb": f["thumb"], "addr": f["addr"]})
                for lab, (ef, eaddr) in entries.get(fid, {}).items():
                    if ef is not f:
                        continue
                    ecn = loc[lab]
                    eg = FuncGen(f, ecn, fid)
                    eg.entry_label = lab
                    lines.extend(eg.generate())
                    lines.append("")
                    decls.append(f"void {ecn}(void);")
            name = f"rc_{cid(fid)}_{ci}.c"
            write_if_changed(os.path.join(a.out, name), "\n".join(lines) + "\n")
            cfiles.append(name)
        # data
        dl = []
        if p["data"]:
            dl = ['#include "rcdata.h"', ""]
            emit_data(fid, modules[fid], p["data"], p["globals"], Ctx.file_funcs[fid], dl, file_data_syms[fid])
            for n, h in file_data_syms[fid].items():
                manifest["data"].append({"name": n, "host": h, "file": fid, "module": modules[fid]})
        sname = f"rcd_{cid(fid)}.S" if dl else None
        if sname:
            write_if_changed(os.path.join(a.out, sname), "\n".join(dl) + "\n")
        manifest["files"].append({"fid": fid, "module": modules[fid], "c": cfiles, "s": sname})
    # every symbol a translated file references by name
    ext = sorted(n for n in Ctx.refs)
    decl_syms = set(Ctx.host_refs)
    hdr = ["/* generated by tools/pc_port/recomp/dprecomp.py */", "#pragma once", ""]
    hdr += sorted(set(decls))
    hdr += [f"void {h}(void);" for h in sorted(Ctx.hle.values())]
    calls = sorted(n for n, u in Ctx.refs.items() if "call" in u)
    hdr += [f"void ad_{cid(n)}(void);" for n in calls]
    # symbols used as addresses, declared under an alias so that names like
    # memcpy or abs do not clash with the C library's declarations
    hdr += [f'extern u8 rcs_{cid(s)}[] __asm__(ASM_SYM("{s}"));' for s in sorted(decl_syms | set(Ctx.data_syms))
            if s not in ("",)]
    write_if_changed(os.path.join(a.out, "rc_decls.h"), "\n".join(hdr) + "\n")
    manifest["refs"] = {n: sorted(u) for n, u in Ctx.refs.items()}
    manifest["hle"] = sorted(Ctx.hle)
    write_if_changed(os.path.join(a.out, "manifest.json"), json.dumps(manifest, indent=0))
    pct = 100.0 * (total_ins - total_unimpl) / max(1, total_ins)
    print(f"{len(files)} files, {len(decls)} functions, {total_ins} instructions, "
          f"{total_unimpl} untranslated ({pct:.3f}% translated)")
    for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])[:25]:
        print(f"  {v:6d}  {k}")


if __name__ == "__main__":
    main()
