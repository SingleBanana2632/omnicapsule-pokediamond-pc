/*
 * rt_native.c - register-level bodies (ad_<name>) of the library functions
 * the translated code calls but the PC build does not translate: the
 * Metrowerks runtime (division, 64-bit and soft-float helpers) and the C
 * library (MSL). Arguments in r0-r3 then on the DS stack, result in r0
 * (r0:r1 for 64-bit values), floats and doubles as raw bits.
 * See dprecomp.py NATIVE_PREFIXES.
 */
#include "cpu.h"

#include <ctype.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

void OS_WaitVBlankIntr(void);

void rc_bios_wait_vblank(void) {
    OS_WaitVBlankIntr();
}

#define P(i) ((void *)(uintptr_t)R(i))
static inline u32 arg(int i) { return i < 4 ? R(i) : rd32(SP + 4u * (u32)(i - 4)); }

static inline float u2f(u32 u) { float f; memcpy(&f, &u, 4); return f; }
static inline u32 f2u(float f) { u32 u; memcpy(&u, &f, 4); return u; }
static inline double u2d(u32 lo, u32 hi) { u64 u = (u64)hi << 32 | lo; double d; memcpy(&d, &u, 8); return d; }
static inline void ret_d(double d) { u64 u; memcpy(&u, &d, 8); R(0) = (u32)u; R(1) = (u32)(u >> 32); }
static inline void ret64(u64 v) { R(0) = (u32)v; R(1) = (u32)(v >> 32); }
#define A64(i) ((u64)R(i) | (u64)R((i) + 1) << 32)

/* ------------------------------------------------- integer division */

void ad__s32_div_f(void) {
    s32 n = (s32)R(0), d = (s32)R(1);
    if (d == 0) { R(0) = 0; R(1) = (u32)n; return; }
    if (n == INT32_MIN && d == -1) { R(0) = (u32)n; R(1) = 0; return; }
    R(0) = (u32)(n / d);
    R(1) = (u32)(n % d);
}

void ad__u32_div_f(void) {
    u32 n = R(0), d = R(1);
    if (d == 0) { R(0) = 0; R(1) = n; return; }
    R(0) = n / d;
    R(1) = n % d;
}

/* the address of _s32_div_f / _u32_div_f is taken (function tables):
 * native stand-ins registered with call_addr */
#include "rcglue.h"
void _s32_div_f(void) { ad__s32_div_f(); }
void _u32_div_f(void) { ad__u32_div_f(); }
static const RcDispatch s_div_tab[] = {
    { (unsigned)(uintptr_t)_s32_div_f, ad__s32_div_f },
    { (unsigned)(uintptr_t)_u32_div_f, ad__u32_div_f },
};
__attribute__((constructor)) static void rt_native_reg(void) { rc_register(s_div_tab, 2); }

void ad__ll_mul(void) { ret64(A64(0) * A64(2)); }
void ad__ll_sdiv(void) { s64 d = (s64)A64(2); ret64(d ? (u64)((s64)A64(0) / d) : 0); }
void ad__ll_udiv(void) { u64 d = A64(2); ret64(d ? A64(0) / d : 0); }
void ad__ull_mod(void) { u64 d = A64(2); ret64(d ? A64(0) % d : A64(0)); }

/* ---------------------------------------------------- soft float */

/* comparisons: result in r0 and in the flags, as "cmp a, b" would set them
 * for ordered values (callers use either) */
static void fcmp_result(int lt, int eq, int res) {
    g.z = eq;
    g.c = !lt;
    g.n = lt;
    g.v = 0;
    R(0) = (u32)res;
}
#define FCMP(name, expr) void ad_##name(void) { float a = u2f(R(0)), b = u2f(R(1)); fcmp_result(a < b, a == b, (expr)); }
FCMP(_feq, a == b)
FCMP(_fls, a < b)
FCMP(_fleq, a <= b)
FCMP(_fgr, a > b)
FCMP(_fgeq, a >= b)
void ad__dleq(void) { double a = u2d(R(0), R(1)), b = u2d(R(2), R(3)); fcmp_result(a < b, a == b, a <= b); }

void ad__fadd(void) { R(0) = f2u(u2f(R(0)) + u2f(R(1))); }
void ad__fsub(void) { R(0) = f2u(u2f(R(0)) - u2f(R(1))); }
void ad__fmul(void) { R(0) = f2u(u2f(R(0)) * u2f(R(1))); }
void ad__fdiv(void) { R(0) = f2u(u2f(R(0)) / u2f(R(1))); }
void ad__fflt(void) { R(0) = f2u((float)(s32)R(0)); }
void ad__ffltu(void) { R(0) = f2u((float)R(0)); }
void ad__ffix(void) { float f = u2f(R(0)); R(0) = (u32)(s32)(f != f ? 0 : f >= 2147483648.0f ? 2147483647 : f <= -2147483648.0f ? (-2147483647 - 1) : (s32)f); }
void ad__ffixu(void) { float f = u2f(R(0)); R(0) = f <= 0.0f || f != f ? 0 : f >= 4294967296.0f ? 0xFFFFFFFFu : (u32)f; }
void ad__f2d(void) { ret_d((double)u2f(R(0))); }
void ad__d2f(void) { R(0) = f2u((float)u2d(R(0), R(1))); }
void ad__dadd(void) { ret_d(u2d(R(0), R(1)) + u2d(R(2), R(3))); }
void ad__dsub(void) { ret_d(u2d(R(0), R(1)) - u2d(R(2), R(3))); }
void ad__dmul(void) { ret_d(u2d(R(0), R(1)) * u2d(R(2), R(3))); }
void ad__dflt(void) { ret_d((double)(s32)R(0)); }
void ad__dfix(void) { double d = u2d(R(0), R(1)); R(0) = (u32)(s32)(d != d ? 0 : d >= 2147483647.0 ? 2147483647 : d <= -2147483648.0 ? (-2147483647 - 1) : (s32)d); }

/* ---------------------------------------- structure results (SDK) */

/* struct SNDInstPos SND_GetFirstInstDataPos(const struct SNDBankData *):
 * the caller passes the result's address in r0, the argument in r1 */
typedef struct { u32 program, index; } PdInstPos;
PdInstPos SND_GetFirstInstDataPos(const void *bank);
void ad_SND_GetFirstInstDataPos(void) {
    PdInstPos p = SND_GetFirstInstDataPos(P(1));
    memcpy(P(0), &p, sizeof p);
}

/* ------------------------------------------------------ C library */

void ad_memcpy(void) { memcpy(P(0), P(1), R(2)); }
void ad_memmove(void) { memmove(P(0), P(1), R(2)); }
void ad_memset(void) { memset(P(0), (int)R(1), R(2)); }
void ad_memcmp(void) { R(0) = (u32)memcmp(P(0), P(1), R(2)); }
void ad_strlen(void) { R(0) = (u32)strlen(P(0)); }
void ad_strcpy(void) { strcpy(P(0), P(1)); }
void ad_strncpy(void) { strncpy(P(0), P(1), R(2)); }
void ad_strcat(void) { strcat(P(0), P(1)); }
void ad_strncat(void) { strncat(P(0), P(1), R(2)); }
void ad_strcmp(void) { R(0) = (u32)strcmp(P(0), P(1)); }
void ad_strncmp(void) { R(0) = (u32)strncmp(P(0), P(1), R(2)); }
void ad_strchr(void) { R(0) = SA(strchr(P(0), (int)R(1))); }
void ad_strstr(void) { R(0) = SA(strstr(P(0), P(1))); }
void ad_strspn(void) { R(0) = (u32)strspn(P(0), P(1)); }
void ad_strnicmp(void) {
    const unsigned char *a = P(0), *b = P(1);
    u32 n = R(2);
    int r = 0;
    for (u32 i = 0; i < n; i++) {
        int x = tolower(a[i]), y = tolower(b[i]);
        if (x != y || x == 0) { r = x - y; break; }
    }
    R(0) = (u32)r;
}
void ad_strtol(void) { R(0) = (u32)strtol(P(0), (char **)P(1), (int)R(2)); }
void ad_strtoul(void) { R(0) = (u32)strtoul(P(0), (char **)P(1), (int)R(2)); }
void ad_atol(void) { R(0) = (u32)atol(P(0)); }
void ad_atod(void) { ret_d(atof(P(0))); }
void ad_wcslen(void) { const u16 *s = P(0); u32 n = 0; while (s[n]) n++; R(0) = n; }

/* printf family: the variadic words are passed on as they are (i686 cdecl
 * lays them out on the stack like the DS lays them out in r2.. / its stack) */
#define VA12(k) arg(k), arg(k + 1), arg(k + 2), arg(k + 3), arg(k + 4), arg(k + 5), \
    arg(k + 6), arg(k + 7), arg(k + 8), arg(k + 9), arg(k + 10), arg(k + 11)
void ad_sprintf(void) { R(0) = (u32)sprintf(P(0), P(1), VA12(2)); }
void ad_snprintf(void) { R(0) = (u32)snprintf(P(0), R(1), P(2), VA12(3)); }
void ad_sscanf(void) { R(0) = (u32)sscanf(P(0), P(1), VA12(2)); }
void ad_swprintf(void) {
    /* wide formatting is only used by online features: an empty string */
    u16 *d = P(0);
    if (d != NULL && R(1) > 0) d[0] = 0;
    R(0) = 0;
}

/* MSL files: no host files behind the game's FILE handles */
void ad_fclose(void) { R(0) = (u32)-1; }
void ad_fread(void) { R(0) = 0; }
void ad_fseek(void) { R(0) = (u32)-1; }
void ad_ftell(void) { R(0) = (u32)-1; }
void ad_rewind(void) {}

/* the translated code also takes the address of library functions (tables,
 * "ldr r3, =memmove ; bx r3"): their host address leads to the ad_ form */
static const RcDispatch s_libc_tab[] = {
    { (unsigned)(uintptr_t)memcpy, ad_memcpy },   { (unsigned)(uintptr_t)memmove, ad_memmove },
    { (unsigned)(uintptr_t)memset, ad_memset },   { (unsigned)(uintptr_t)memcmp, ad_memcmp },
    { (unsigned)(uintptr_t)strlen, ad_strlen },   { (unsigned)(uintptr_t)strcpy, ad_strcpy },
    { (unsigned)(uintptr_t)strncpy, ad_strncpy }, { (unsigned)(uintptr_t)strcat, ad_strcat },
    { (unsigned)(uintptr_t)strncat, ad_strncat }, { (unsigned)(uintptr_t)strcmp, ad_strcmp },
    { (unsigned)(uintptr_t)strncmp, ad_strncmp }, { (unsigned)(uintptr_t)strchr, ad_strchr },
    { (unsigned)(uintptr_t)strstr, ad_strstr },   { (unsigned)(uintptr_t)strspn, ad_strspn },
    { (unsigned)(uintptr_t)strtol, ad_strtol },   { (unsigned)(uintptr_t)strtoul, ad_strtoul },
    { (unsigned)(uintptr_t)atol, ad_atol },       { (unsigned)(uintptr_t)sprintf, ad_sprintf },
    { (unsigned)(uintptr_t)snprintf, ad_snprintf }, { (unsigned)(uintptr_t)sscanf, ad_sscanf },
};
__attribute__((constructor)) static void rt_native_reg_libc(void) {
    rc_register(s_libc_tab, sizeof s_libc_tab / sizeof s_libc_tab[0]);
}

/* ------------------------------------------- hand-written bodies (hle.txt) */

/* DWC firmware NVRAM (Wi-Fi connection settings) through the ARM7: the PC
 * has no firmware flash, so a 256 KiB image in memory stands in for it
 * (erased at start: "no settings"; what the game writes reads back, which
 * its write-then-verify loops need). NVRAMm_ExecuteCommand(cmd, offset,
 * size, buffer): 1 read, 2 write; every command completes at once. */
static u8 s_nvram[0x40000];
static int s_nvram_init;
/* WVR_StartUpAsync(vram banks, callback, arg) / WVR_TerminateAsync(callback,
 * arg): the ARM7 wireless module needs no loading on PC; "operating" (1),
 * success called back at the next V-Blank (platform_pc/nitro/wm_pc.c). */
void pc_wvr_request(u32 cb, u32 arg);

void hle_sub_02090DB8(void) {
    pc_wvr_request(R(1), R(2));
    R(0) = 1;
}

void hle_sub_02090CC8(void) {
    pc_wvr_request(R(0), R(1));
    R(0) = 1;
}

void hle_NVRAMm_ExecuteCommand(void) {
    if (!s_nvram_init) {
        memset(s_nvram, 0xFF, sizeof s_nvram);
        s_nvram_init = 1;
    }
    u32 cmd = R(0), off = R(1) & (sizeof s_nvram - 1), size = R(2) & 0xFFFF;
    if (off + size > sizeof s_nvram) {
        size = sizeof s_nvram - off;
    }
    if (cmd == 1 && R(3) != 0) {
        memcpy(P(3), s_nvram + off, size);
    } else if (cmd == 2 && R(3) != 0) {
        memcpy(s_nvram + off, P(3), size);
    }
    R(0) = 1;
}
