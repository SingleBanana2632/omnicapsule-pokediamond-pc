"""Clear the DYNAMIC_BASE / HIGH_ENTROPY_VA flags of a PE executable in place.

The port links at a fixed image base (0x10000000). Linkers that do not accept
--disable-dynamicbase (Zig's) leave the flag set, so this does it after the link.
"""
import struct
import sys

path = sys.argv[1]
d = bytearray(open(path, "rb").read())
pe = struct.unpack_from("<I", d, 0x3C)[0]
off = pe + 24 + 70
flags = struct.unpack_from("<H", d, off)[0]
struct.pack_into("<H", d, off, flags & ~0x60)
open(path, "wb").write(d)
print("dll characteristics %#x -> %#x" % (flags, flags & ~0x60))
