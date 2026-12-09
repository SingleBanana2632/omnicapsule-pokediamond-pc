/* cable_pc.h - the launcher's network cable (cable_pc.c) and the radio that
 * uses it (nitro/wm_pc.c). */
#ifndef PDP_CABLE_PC_H
#define PDP_CABLE_PC_H

#include <stdint.h>

/* Version of the radio protocol carried by the cable (wm_pc.c). Both games
 * must have the same: change it with any change of the packet formats. */
#define PC_CABLE_PROTOCOL 1

int pc_cable_wanted(void);                         /* POKEPC_CABLE is set */
void pc_cable_set_identity(const char *gameCode, uint8_t lang);   /* for the hello */
void pc_cable_open(void);                          /* radio on: plug the cable */
void pc_cable_close(void);                         /* radio off: unplug */
void pc_cable_poll(void);                          /* every V-Blank */
int pc_cable_ready(void);                          /* linked, hellos exchanged */
int pc_cable_send(const void *payload, uint16_t len);
const char *pc_cable_friend(void);

/* wm_pc.c */
void pc_wm_cable_linked(void);
void pc_wm_cable_lost(void);
void pc_wm_cable_packet(const uint8_t *p, uint16_t len);

#endif
