/*
 * rt_symbols.S - symbols the DS linker defines (linker script), with the
 * values the PC layer uses.
 */
#if defined(_WIN32)
#define SYM(x) _##x
#else
#define SYM(x) x
#endif
	.globl SYM(SDK_AUTOLOAD_DTCM_START)
	.set SYM(SDK_AUTOLOAD_DTCM_START), 0x027E0000
