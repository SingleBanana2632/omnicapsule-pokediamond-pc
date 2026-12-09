/*
 * save_pc.c - cartridge backup memory (CARD_*Backup*) -> save.bin.
 *
 * HGSS uses a 512 KiB SPI flash. The whole image is kept in RAM, mirrors the
 * chip semantics (erased = 0xFF) and is written back to disk atomically
 * (temp file + rename) on every flush, so a crash never corrupts save.bin.
 * The file is byte-compatible with DeSmuME/melonDS ".sav" raw dumps
 * (512 KiB), so existing saves can be dropped in.
 *
 * Milestone 2 maps CARD_IdentifyBackup / CARD_ReadBackupAsync /
 * CARD_WriteAndVerifyBackupAsync / CARD_EraseBackupSectorAsync onto this API
 * (completing synchronously, then invoking the callback).
 */
#include "platform_pc.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <windows.h>
#endif

static uint8_t *s_image;
static char     s_path[1024];
static bool     s_dirty;

/*
 * Saves written by the PC builds before 2026-12-08 have the Microsoft x86
 * structure layout: 64-bit integers 8-aligned, so four save arrays were
 * larger than on the DS (struct Pokemon 240 bytes instead of 0xEC, the
 * system info 104 instead of 92...). The game now has the DS layout (see
 * include/nitro/types.h), so such a save is converted once, on load: both
 * slots, both blocks, footers and CRCs rewritten. DS saves are untouched.
 *
 * Block 0 (arrays 0..34) old 0xC12C bytes -> DS 0xC100, block 1 (PC boxes)
 * old 0x121E8 -> DS 0x121E0, each ending with a 20-byte footer
 * (u32 count, u32 offset, u32 size, u32 magic, u8 idx, u8 pad, u16 crc).
 */
#define SAVE_MAGIC   0x20060623u
#define OLD_BLK0     0xC12Cu
#define NEW_BLK0     0xC100u
#define OLD_BLK1     0x121E8u
#define NEW_BLK1     0x121E0u
#define FOOTER       20u

static uint32_t rd32(const uint8_t *p) {
    return p[0] | (p[1] << 8) | (p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint16_t crc16_ccitt(const uint8_t *p, uint32_t n) {   /* MATH_CalcCRC16CCITT */
    uint16_t c = 0xFFFF;
    while (n--) {
        c ^= (uint16_t)(*p++ << 8);
        for (int i = 0; i < 8; i++) {
            c = (c & 0x8000) ? (uint16_t)((c << 1) ^ 0x1021) : (uint16_t)(c << 1);
        }
    }
    return c;
}

/* block at p of `size` bytes (footer included) carries a valid footer */
static bool block_valid(const uint8_t *p, uint32_t size, int idx) {
    const uint8_t *f = p + size - FOOTER;
    return rd32(f + 8) == size && rd32(f + 12) == SAVE_MAGIC && f[16] == idx &&
           (f[18] | (f[19] << 8)) == crc16_ccitt(p, size - FOOTER);
}

static void block_seal(uint8_t *p, uint32_t size, const uint8_t *oldFooter) {
    uint8_t *f = p + size - FOOTER;
    memcpy(f, oldFooter, FOOTER);
    f[8] = (uint8_t)size; f[9] = (uint8_t)(size >> 8); f[10] = (uint8_t)(size >> 16); f[11] = 0;
    uint16_t c = crc16_ccitt(p, size - FOOTER);
    f[18] = (uint8_t)c; f[19] = (uint8_t)(c >> 8);
}

/* copy n bytes, old -> new offsets of the arrays (offsets inside block 0, DS
 * values: 0 system info 96, 1 player 48, 2 party 1428, ... 8 daycare 484) */
#define CP(no, oo, n) memcpy(nb + (no), ob + (oo), (n))
static void convert_block0(uint8_t *nb, const uint8_t *ob) {
    memset(nb, 0, NEW_BLK0);
    /* 0: SaveSysInfo: SysInfo_RTC's two s64 were 8-aligned (+4), struct 8-aligned (+4) */
    CP(0, 0, 52); CP(52, 56, 20); CP(72, 80, 20);
    CP(96, 108, 48);                                   /* 1: player data */
    CP(144, 156, 8);                                   /* 2: party: counts, then 6 x Pokemon 240 -> 236 */
    for (int i = 0; i < 6; i++) CP(152 + 236 * i, 164 + 240 * i, 236);
    CP(1572, 1608, 5148 - 1572);                       /* 3..7: bag, flags, poketch, ?, pokedex */
    for (int i = 0; i < 2; i++) CP(5148 + 236 * i, 5184 + 240 * i, 236);   /* 8: daycare mons */
    CP(5148 + 472, 5184 + 480, 8);                     /* egg pid, egg cycles */
    CP(5632, 5676, NEW_BLK0 - FOOTER - 5632);          /* 9..34 */
}
static void convert_block1(uint8_t *nb, const uint8_t *ob) {
    memset(nb, 0, NEW_BLK1);
    CP(0, 0, 4);                                       /* current box; boxes were 8-aligned */
    CP(4, 8, NEW_BLK1 - FOOTER - 8);
}
#undef CP

static void migrate_pc_layout(void) {
    bool done = false;
    for (uint32_t base = 0; base < PC_SAVE_SIZE; base += 0x40000) {
        uint8_t *s = s_image + base;
        bool old0 = block_valid(s, OLD_BLK0, 0), old1 = block_valid(s + OLD_BLK0, OLD_BLK1, 1);
        if ((!old0 && !old1) || block_valid(s, NEW_BLK0, 0)) {
            continue;
        }
        uint8_t *nb = malloc(NEW_BLK0 + NEW_BLK1);
        if (nb == NULL) {
            return;
        }
        if (old0) {
            convert_block0(nb, s);
            block_seal(nb, NEW_BLK0, s + OLD_BLK0 - FOOTER);
        } else {
            memcpy(nb, s, NEW_BLK0);   /* not a valid block: stays invalid */
        }
        if (old1) {
            convert_block1(nb + NEW_BLK0, s + OLD_BLK0);
            block_seal(nb + NEW_BLK0, NEW_BLK1, s + OLD_BLK0 + OLD_BLK1 - FOOTER);
        } else {
            memset(nb + NEW_BLK0, 0xFF, NEW_BLK1);
        }
        memcpy(s, nb, NEW_BLK0 + NEW_BLK1);
        memset(s + NEW_BLK0 + NEW_BLK1, 0xFF, (OLD_BLK0 + OLD_BLK1) - (NEW_BLK0 + NEW_BLK1));
        free(nb);
        done = true;
    }
    if (done) {
        /* keep the original next to it, then write the converted one */
        char bak[1100];
        snprintf(bak, sizeof bak, "%s.pc-old-layout", s_path);
        FILE *fp = fopen(bak, "rb");
        if (fp == NULL) {
            FILE *src = fopen(s_path, "rb");
            fp = fopen(bak, "wb");
            if (src && fp) {
                uint8_t buf[4096];
                size_t n;
                while ((n = fread(buf, 1, sizeof buf, src)) > 0) fwrite(buf, 1, n, fp);
            }
            if (src) fclose(src);
        }
        if (fp) fclose(fp);
        pc_log("save: converted from the old PC layout to the DS layout (original kept as %s)", bak);
        s_dirty = true;
        pc_save_flush();
    }
}

bool pc_save_init(const char *path) {
    snprintf(s_path, sizeof s_path, "%s", path);
    s_image = malloc(PC_SAVE_SIZE);
    if (s_image == NULL) {
        return false;
    }
    memset(s_image, 0xFF, PC_SAVE_SIZE);
    s_dirty = false;

    FILE *fp = fopen(s_path, "rb");
    if (fp == NULL) {
        pc_log("save: %s not found, starting with a blank (erased) chip", s_path);
        return true;
    }
    size_t got = fread(s_image, 1, PC_SAVE_SIZE, fp);
    fclose(fp);
    if (got != PC_SAVE_SIZE) {
        pc_warn("save: %s is %u bytes (expected %u); remaining bytes left erased",
                s_path, (unsigned)got, (unsigned)PC_SAVE_SIZE);
    }
    pc_log("save: loaded %s", s_path);
    if (got == PC_SAVE_SIZE) {
        migrate_pc_layout();
    }
    return true;
}

void pc_save_shutdown(void) {
    pc_save_flush();
    free(s_image);
    s_image = NULL;
}

static bool in_range(uint32_t offset, uint32_t len) {
    return s_image != NULL && offset <= PC_SAVE_SIZE && len <= PC_SAVE_SIZE - offset;
}

bool pc_save_read(uint32_t offset, void *dst, uint32_t len) {
    if (!in_range(offset, len)) {
        return false;
    }
    memcpy(dst, s_image + offset, len);
    return true;
}

bool pc_save_write(uint32_t offset, const void *src, uint32_t len) {
    if (!in_range(offset, len)) {
        return false;
    }
    memcpy(s_image + offset, src, len);
    s_dirty = true;
    return true;
}

bool pc_save_erase(uint32_t offset, uint32_t len) {
    if (!in_range(offset, len)) {
        return false;
    }
    memset(s_image + offset, 0xFF, len);
    s_dirty = true;
    return true;
}

bool pc_save_flush(void) {
    if (s_image == NULL || !s_dirty) {
        return true;
    }
    char tmp[1100];
    snprintf(tmp, sizeof tmp, "%s.tmp", s_path);
    FILE *fp = fopen(tmp, "wb");
    if (fp == NULL) {
        pc_warn("save: cannot write %s", tmp);
        return false;
    }
    bool ok = fwrite(s_image, 1, PC_SAVE_SIZE, fp) == PC_SAVE_SIZE;
    ok = (fclose(fp) == 0) && ok;
    if (ok) {
#if defined(_WIN32)
        ok = MoveFileExA(tmp, s_path, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH) != 0;
#else
        ok = rename(tmp, s_path) == 0;
#endif
    }
    if (!ok) {
        pc_warn("save: failed to commit %s", s_path);
        return false;
    }
    s_dirty = false;
    return true;
}
