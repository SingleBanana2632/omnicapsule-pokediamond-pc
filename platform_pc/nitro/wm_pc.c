/*
 * wm_pc.c - the DS wireless manager (WM) of the PC port.
 *
 * Without the launcher's network cable (POKEPC_CABLE unset, or nobody at the
 * other end) the radio is empty, as on a DS with nobody around: every request
 * succeeds, a parent beacons for nobody, a scan never finds a parent.
 *
 * With the cable (cable_pc.c), the two games form a two-DS radio network at
 * the level of the WM API, which is what the game's wireless code (the
 * NitroSDK "WH" helper, arm9/asm/unk_0202C198.s, under the Union Room /
 * Colosseum communication layer) uses: a parent's beacon (its game info) is
 * sent to the other game, whose scans then find it; a child's connection
 * request is answered by the other game's parent (AID 1 for the child); MP
 * data written to a port (WM_SetMPDataToPortEx) is delivered to the other
 * game's port callback. Requests answer through their callback
 * asynchronously, like the ARM7 does: callbacks are queued and run at the next
 * V-Blank (pc_wm_vblank), some after a delay (scans).
 *
 * Callback argument layouts are those the SDK of Diamond/Pearl delivers
 * (WmReceiveFifo, arm9/asm/WM_system.s, and the WH callbacks):
 *   parent  (apiid 8):  state +8, mac +0xA, aid +0x10, reason +0x12,
 *                       ssid (24 bytes) +0x14, parentSize +0x2C, childSize +0x2E
 *   connect (apiid 12): state +8, aid +0xA, reason +0xC, mac +0x10,
 *                       parentSize +0x16, childSize +0x18
 *   scan    (apiid 10): state +8, mac +0xA, channel +0x10, linkLevel +0x12,
 *                       ssidLength +0x14, ssid +0x16, gameInfoLength +0x36,
 *                       gameInfo +0x38 (and the WMBssDesc in the scan buffer)
 *   MP      (apiid 14): state +4
 *   port receive / notice (apiid 0x82): state +4, port +6, recvBuf +8,
 *                       data +0xC, length +0x10, aid +0x12, mac +0x14,
 *                       seqNo +0x1A, arg +0x1C, myAid +0x20, connected +0x22,
 *                       ssid +0x24, reason +0x3C, sizes +0x40/+0x42
 *   port send (apiid 15): errcode +2, port +6, callback +0x1C, arg +0x20
 *
 * Cable packets (after the hellos of cable_pc.c), first byte = type:
 *   'B' beacon: mac[6], channel u16, gameInfoLength u16, gameInfo (WMGameInfo)
 *   'b' no beacon (the parent stopped)
 *   'C' connect request: mac[6], ssid[24]
 *   'A' connect answer: ok u8, aid u16, parentSize u16, childSize u16, mac[6]
 *   'D' disconnect
 *   'M' MP data: port u16, aid of the sender u16, seqNo u16, data
 *   'K' empty answer of a child to the parent's MP packet (see "MP cycle")
 */
#include "nitro_pc.h"

#include <stdlib.h>
#include <string.h>

#include "cable_pc.h"


typedef void (*WmCallback)(void *arg);

extern unsigned char gPcGameLanguage;   /* nitro_pc.c: LANGUAGE_* of the game */

enum { WM_SUCCESS = 0, WM_FAILED = 1, WM_OPERATING = 2, WM_ILLEGAL_STATE = 3 };

/* WM API ids of this SDK (WMi_SetCallbackTable / WMi_SendCommand in the asm) */
enum {
    APIID_INITIALIZE = 0, APIID_RESET = 1, APIID_END = 2, APIID_SET_P_PARAM = 7,
    APIID_START_PARENT = 8, APIID_END_PARENT = 9, APIID_START_SCAN = 10, APIID_END_SCAN = 11,
    APIID_START_CONNECT = 12, APIID_DISCONNECT = 13, APIID_START_MP = 14, APIID_SET_MP_DATA = 15,
    APIID_END_MP = 16, APIID_SET_GAMEINFO = 24, APIID_SET_LIFETIME = 29, APIID_MEASURE_CHANNEL = 30,
    APIID_SET_ENTRY = 33, APIID_PORT_RECV = 0x82,
};

/* WMStateCode */
enum {
    ST_PARENT_START = 0, ST_BEACON_SENT = 2, ST_SCAN_START = 3, ST_PARENT_NOT_FOUND = 4,
    ST_PARENT_FOUND = 5, ST_CONNECT_START = 6, ST_CONNECTED = 7, ST_DISCONNECTED = 9,
    ST_MP_START = 10, ST_PORT_SEND = 20, ST_PORT_RECV = 21,
};

#define WM_PORTS 16
#define DATA_MAX 0x600

/* ------------------------------------------------------------ callbacks */

#define WM_QUEUE 256
typedef struct {
    WmCallback cb;
    u32 due;              /* frame number when it may run */
    u16 dataLen;
    u16 dataPtrAt[2];     /* offsets in arg of pointers to fix to data (0: none) */
    u8 arg[0x100] __attribute__((aligned(4)));
    u8 data[DATA_MAX] __attribute__((aligned(4)));
} WmPending;

static WmPending s_queue[WM_QUEUE];
static int s_head, s_count;
static u32 s_frame;
static u16 s_tgid = 1;

static WmPending *queue_at(WmCallback cb, u16 apiid, u32 delay) {
    if (cb == NULL || s_count >= WM_QUEUE) {
        return NULL;
    }
    WmPending *p = &s_queue[(s_head + s_count++) % WM_QUEUE];
    memset(p->arg, 0, sizeof p->arg);
    p->cb = cb;
    p->due = s_frame + delay;
    p->dataLen = 0;
    p->dataPtrAt[0] = p->dataPtrAt[1] = 0;
    *(u16 *)(p->arg + 0) = apiid;
    *(u16 *)(p->arg + 2) = WM_SUCCESS;
    return p;
}

static u8 *queue(WmCallback cb, u16 apiid) {
    WmPending *p = queue_at(cb, apiid, 0);
    return p != NULL ? p->arg : NULL;
}

/* ------------------------------------------------------------ radio state */

static struct {
    int initialized;
    u8 mac[6];
    /* parent */
    int parent;
    WmCallback parentCb;
    u8 gameInfo[0x80];        /* WMGameInfo of the beacon */
    u16 gameInfoLen;
    u16 channel, parentMax, childMax, beaconFrames, beaconTimer, beaconResend;
    /* child */
    int connecting;
    WmCallback connectCb;
    u32 connectDeadline;
    /* link */
    u16 myAid;
    u16 connected;            /* connectedAids: bit per AID linked to us */
    int mp;
    WmCallback mpCb;
    WmCallback portCb[WM_PORTS];
    void *portArg[WM_PORTS];
    u16 seqNo;
    /* the other game */
    int peerBeacon;
    u8 peerMac[6];
    u16 peerChannel;
    u8 peerGameInfo[0x80];
    u16 peerGameInfoLen;
    u16 peerAid;
    u16 peerParentMax, peerChildMax;
    u8 peerSsid[24];
    /* radio switched off: unplug the cable a little later (the game may
     * switch it on again at once) */
    u32 closeAt;
    /* the other game left: noticed only after a while, as on the DS (a
     * parent sees a child gone after the link lifetime, not at once). Two
     * games that end a session together (to switch the communication
     * mode, e.g. from the Union Room to a trade) must not see each other
     * leave first: that is a communication error for the game. */
    u32 peerGoneAt;
} w;

/* PDP_WM_DEBUG=1: one log line per radio request (tests of the cable) */
static int wm_debug(void) {
    static int d = -1;
    if (d < 0) {
        const char *e = getenv("PDP_WM_DEBUG");
        d = e != NULL && e[0] == '1';
    }
    return d;
}
#define WMDBG(...) do { if (wm_debug()) pc_log(__VA_ARGS__); } while (0)

static void put16(u8 *p, u16 v) {
    p[0] = (u8)v;
    p[1] = (u8)(v >> 8);
}

static u16 get16(const u8 *p) {
    return (u16)(p[0] | p[1] << 8);
}

static void send_beacon(void) {
    u8 b[1 + 6 + 2 + 2 + 0x80];
    b[0] = 'B';
    memcpy(b + 1, w.mac, 6);
    put16(b + 7, w.channel);
    put16(b + 9, w.gameInfoLen);
    memcpy(b + 11, w.gameInfo, w.gameInfoLen);
    pc_cable_send(b, (u16)(11 + w.gameInfoLen));
    w.beaconResend = 0;
}

static void send_no_beacon(void) {
    u8 b = 'b';
    pc_cable_send(&b, 1);
}

/* the connection notice every port callback gets (WmReceiveFifo) */
static void port_notices(u16 state, u16 aid, const u8 *mac, const u8 *ssid, u16 reason) {
    for (int port = 0; port < WM_PORTS; port++) {
        if (w.portCb[port] == NULL) {
            continue;
        }
        u8 *a = queue(w.portCb[port], APIID_PORT_RECV);
        if (a == NULL) {
            return;
        }
        put16(a + 4, state);
        put16(a + 6, (u16)port);
        put16(a + 0x12, aid);
        if (mac != NULL) {
            memcpy(a + 0x14, mac, 6);
        }
        put16(a + 0x1A, 0xFFFF);
        memcpy(a + 0x1C, &w.portArg[port], 4);
        put16(a + 0x20, w.myAid);
        put16(a + 0x22, w.connected);
        if (ssid != NULL) {
            memcpy(a + 0x24, ssid, 24);
        }
        put16(a + 0x3C, reason);
        put16(a + 0x40, w.myAid == 0 ? w.parentMax : w.peerParentMax);
        put16(a + 0x42, w.myAid == 0 ? w.childMax : w.peerChildMax);
    }
}

/* the link with the other game ended (its disconnect, or the cable) */
static void mp_out_flush(void);   /* MP cycle, below */

static void link_ended(void) {
    if (w.connected == 0 && !w.connecting) {
        return;
    }
    u16 peerAid = w.peerAid;
    int wasParent = w.myAid == 0;
    w.connected = 0;
    mp_out_flush();
    if (w.connecting) {
        w.connecting = 0;
        u8 *a = queue(w.connectCb, APIID_START_CONNECT);
        if (a != NULL) {
            put16(a + 2, WM_FAILED);
        }
        return;
    }
    if (wasParent) {
        u8 *a = queue(w.parentCb, APIID_START_PARENT);
        if (a != NULL) {
            put16(a + 8, ST_DISCONNECTED);
            memcpy(a + 0xA, w.peerMac, 6);
            put16(a + 0x10, peerAid);
        }
    } else {
        u8 *a = queue(w.connectCb, APIID_START_CONNECT);
        if (a != NULL) {
            put16(a + 8, ST_DISCONNECTED);
            put16(a + 0xA, w.myAid);
            memcpy(a + 0x10, w.peerMac, 6);
        }
    }
    port_notices(ST_DISCONNECTED, peerAid, w.peerMac, NULL, 0);
    pc_log("wm: link with the other game ended");
}

/* ------------------------------------------------------------ cable side */

void pc_wm_cable_linked(void) {
    if (w.parent) {
        send_beacon();
    }
}

void pc_wm_cable_lost(void) {
    w.peerBeacon = 0;
    link_ended();
}

static void got_connect_request(const u8 *p, u16 len) {
    u8 ans[1 + 1 + 2 + 2 + 2 + 6];
    int ok = w.parent && len >= 1 + 6 + 24 && w.connected == 0 && (w.gameInfo[11] & 1);   /* entry flag */
    ans[0] = 'A';
    ans[1] = (u8)ok;
    put16(ans + 2, 1);
    put16(ans + 4, w.parentMax);
    put16(ans + 6, w.childMax);
    memcpy(ans + 8, w.mac, 6);
    pc_cable_send(ans, sizeof ans);
    if (!ok) {
        pc_log("wm: connection request refused (parent %d, entry %d, linked %u)", w.parent, w.gameInfo[11] & 1, w.connected);
        return;
    }
    memcpy(w.peerMac, p + 1, 6);
    memcpy(w.peerSsid, p + 7, 24);
    w.peerAid = 1;
    w.myAid = 0;
    w.peerGoneAt = 0;
    w.connected |= 1u << 1;
    u8 *a = queue(w.parentCb, APIID_START_PARENT);
    if (a != NULL) {
        put16(a + 8, ST_CONNECTED);
        memcpy(a + 0xA, w.peerMac, 6);
        put16(a + 0x10, 1);
        memcpy(a + 0x14, w.peerSsid, 24);
        put16(a + 0x2C, w.parentMax);
        put16(a + 0x2E, w.childMax);
    }
    port_notices(ST_CONNECTED, 1, w.peerMac, w.peerSsid, 0);
    pc_log("wm: child connected (AID 1)");
}

static void got_connect_answer(const u8 *p, u16 len) {
    if (!w.connecting || len < 14) {
        return;
    }
    w.connecting = 0;
    if (!p[1]) {
        u8 *a = queue(w.connectCb, APIID_START_CONNECT);
        if (a != NULL) {
            put16(a + 2, WM_FAILED);
        }
        return;
    }
    w.myAid = get16(p + 2);
    w.peerParentMax = get16(p + 4);
    w.peerChildMax = get16(p + 6);
    memcpy(w.peerMac, p + 8, 6);
    w.peerAid = 0;
    w.peerGoneAt = 0;
    w.connected |= 1u << 0;
    u8 *a = queue(w.connectCb, APIID_START_CONNECT);
    if (a != NULL) {
        put16(a + 8, ST_CONNECTED);
        put16(a + 0xA, w.myAid);
        memcpy(a + 0x10, w.peerMac, 6);
        put16(a + 0x16, w.peerParentMax);
        put16(a + 0x18, w.peerChildMax);
    }
    port_notices(ST_CONNECTED, 0, w.peerMac, NULL, 0);
    pc_log("wm: connected to the other game (AID %u)", w.myAid);
}

/* ---------------------------------------------------------- MP cycle
 *
 * On the DS, MP communication is a cycle driven by the parent: the parent
 * sends its packet, each child answers with the data its game queued before
 * (WM_SetMPDataToPortEx), or with nothing, and the parent's send only
 * completes once the answers are in. The game builds each packet from what
 * it received in the previous cycle (the parent marks a child that did not
 * answer as gone: in a trade, the child then stops with a communication
 * error). Emulated here over the cable:
 *   - a child keeps its data until the parent's next packet arrives, then
 *     answers with one queued packet ('M') or an empty answer ('K');
 *   - a parent's send completes when the child's answer arrives (or after
 *     30 frames without one);
 *   - at most one packet is delivered per frame, as over the air (the cable
 *     can bring several at once and the game's receive ring would overflow).
 */
#define MP_OUT_MAX 64
typedef struct {
    WmCallback cb;
    void *arg;
    u16 port, len;
    u8 data[DATA_MAX];
} MpOut;
static MpOut s_mpOut[MP_OUT_MAX];   /* child: waiting for a poll; parent: waiting for the answer */
static int s_mpOutN;
static u32 s_mpWaitSince, s_recvDue;

/* frames from now when the next received packet may be delivered */
static u32 recv_delay(int take) {
    u32 due = s_recvDue > s_frame ? s_recvDue : s_frame;
    if (take) {
        s_recvDue = due + 1;
    }
    return due - s_frame;
}

static void send_done(WmCallback cb, void *arg, u16 port, u32 delay) {
    WmPending *q = queue_at(cb, APIID_SET_MP_DATA, delay);
    if (q != NULL) {
        put16(q->arg + 4, ST_PORT_SEND);
        put16(q->arg + 6, port);
        memcpy(q->arg + 0x1C, &cb, 4);
        memcpy(q->arg + 0x20, &arg, 4);
    }
}

static void mp_out_pop(u32 delay) {
    if (s_mpOutN == 0) {
        return;
    }
    MpOut o = s_mpOut[0];
    memmove(s_mpOut, s_mpOut + 1, sizeof(MpOut) * (size_t)(s_mpOutN - 1));
    s_mpOutN--;
    s_mpWaitSince = s_frame;
    send_done(o.cb, o.arg, o.port, delay);
}

/* the link ended: complete what is waiting (the game would wait forever) */
static void mp_out_flush(void) {
    while (s_mpOutN > 0) {
        mp_out_pop(0);
    }
}

static void send_mp(u16 port, const void *data, u16 length) {
    u8 pkt[7 + DATA_MAX];
    pkt[0] = 'M';
    put16(pkt + 1, port);
    put16(pkt + 3, w.myAid);
    put16(pkt + 5, w.seqNo++);
    memcpy(pkt + 7, data, length);
    pc_cable_send(pkt, (u16)(7 + length));
}

static void deliver_mp(u16 port, u16 aid, u16 seq, const u8 *data, u16 n, u32 delay) {
    if (port >= WM_PORTS || w.portCb[port] == NULL || n > DATA_MAX) {
        return;
    }
    WmPending *q = queue_at(w.portCb[port], APIID_PORT_RECV, delay);
    if (q == NULL) {
        return;
    }
    u8 *a = q->arg;
    memcpy(q->data, data, n);
    q->dataLen = n;
    q->dataPtrAt[0] = 8;      /* recvBuf */
    q->dataPtrAt[1] = 0xC;    /* data */
    put16(a + 4, ST_PORT_RECV);
    put16(a + 6, port);
    put16(a + 0x10, n);
    put16(a + 0x12, aid);
    memcpy(a + 0x14, w.peerMac, 6);
    put16(a + 0x1A, seq);
    memcpy(a + 0x1C, &w.portArg[port], 4);
    put16(a + 0x20, w.myAid);
    put16(a + 0x22, w.connected);
}

/* 'M' (data) or 'K' (empty answer of a child) from the other game */
static void got_mp_data(const u8 *p, u16 len) {
    if (w.connected == 0) {
        return;
    }
    int empty = p[0] == 'K';
    if (!empty && len < 7) {
        return;
    }
    u32 delay;
    if (!empty) {
        u16 port = get16(p + 1), aid = get16(p + 3), seq = get16(p + 5);
        u16 n = (u16)(len - 7);
        static u32 dbgCount;
        if (wm_debug() && dbgCount++ < 200000) {
            pc_log("wm: f=%u recv port %u from AID %u, %u bytes, seq %u, callback %s, mp %d", (unsigned)s_frame, port, aid,
                   n, seq, port < WM_PORTS && w.portCb[port] ? "yes" : "NO", w.mp);
        }
        delay = recv_delay(1);
        deliver_mp(port, aid, seq, p + 7, n, delay);
    } else {
        delay = recv_delay(0);
    }
    if (w.myAid == 0) {
        /* parent: the child's answer completes the oldest send */
        mp_out_pop(delay);
    } else if (!empty) {
        /* child: polled by the parent: answer with one queued packet */
        if (s_mpOutN > 0) {
            send_mp(s_mpOut[0].port, s_mpOut[0].data, s_mpOut[0].len);
            mp_out_pop(delay);
        } else {
            u8 k = 'K';
            pc_cable_send(&k, 1);
        }
    }
}

void pc_wm_cable_packet(const uint8_t *p, uint16_t len) {
    if (len == 0) {
        return;
    }
    switch (p[0]) {
    case 'B':
        if (len >= 11 && get16(p + 9) <= 0x80 && len >= 11 + get16(p + 9)) {
            if (!w.peerBeacon) {
                pc_log("wm: the other game is a parent");
            }
            w.peerBeacon = 1;
            memcpy(w.peerMac, p + 1, 6);
            w.peerChannel = get16(p + 7);
            w.peerGameInfoLen = get16(p + 9);
            memcpy(w.peerGameInfo, p + 11, w.peerGameInfoLen);
        }
        break;
    case 'b':
        w.peerBeacon = 0;
        break;
    case 'C':
        got_connect_request(p, len);
        break;
    case 'A':
        got_connect_answer(p, len);
        break;
    case 'D':
        if (w.connected != 0 || w.connecting) {
            w.peerGoneAt = s_frame + 60;
        }
        break;
    case 'M':
    case 'K':
        got_mp_data(p, len);
        break;
    default:
        break;
    }
}

/* ------------------------------------------------------------ V-Blank */

static void wvr_vblank(void);

void pc_wm_vblank(void) {
    s_frame++;
    wvr_vblank();
    pc_cable_poll();
    if (w.closeAt != 0 && s_frame >= w.closeAt) {
        w.closeAt = 0;
        pc_cable_close();
    }
    if (w.parent && w.parentCb != NULL) {
        /* the beacon goes out every beacon period (the game counts them) */
        if (++w.beaconTimer >= w.beaconFrames) {
            w.beaconTimer = 0;
            u8 *a = queue(w.parentCb, APIID_START_PARENT);
            if (a != NULL) {
                put16(a + 8, ST_BEACON_SENT);
            }
        }
        if (pc_cable_ready() && ++w.beaconResend >= 60) {
            send_beacon();   /* keeps the other game's view fresh */
        }
    }
    if (w.myAid == 0 && s_mpOutN > 0 && s_frame - s_mpWaitSince > 30) {
        mp_out_pop(0);   /* the child did not answer: the send still completes */
    }
    if (w.peerGoneAt != 0 && s_frame >= w.peerGoneAt) {
        w.peerGoneAt = 0;
        link_ended();
    }
    if (w.connecting && s_frame >= w.connectDeadline) {
        pc_log("wm: no answer to the connection request");
        link_ended();
    }
    /* Run the callbacks due now that were queued before this V-Blank;
     * those they queue run at the next one. */
    int n = s_count;
    for (int i = 0; i < n; i++) {
        WmPending *p = &s_queue[s_head];
        if (p->due > s_frame) {
            /* not yet: put it back at the end */
            WmPending tmp = *p;
            s_head = (s_head + 1) % WM_QUEUE;
            s_count--;
            WmPending *q = queue_at(tmp.cb, 0, 0);
            if (q != NULL) {
                *q = tmp;
            }
            continue;
        }
        WmPending run = *p;
        s_head = (s_head + 1) % WM_QUEUE;
        s_count--;
        /* Received data stays valid after the callback, as the DS receive
         * buffer does until later packets overwrite it (the game may read it
         * after the callback): a ring of persistent buffers, not the copy
         * on this function's stack. */
        static u8 s_rxRing[32][DATA_MAX] __attribute__((aligned(4)));
        static int s_rxNext;
        if (run.dataPtrAt[0] != 0 || run.dataPtrAt[1] != 0) {
            u8 *d = s_rxRing[s_rxNext];
            s_rxNext = (s_rxNext + 1) % 32;
            memcpy(d, run.data, run.dataLen);
            for (int k = 0; k < 2; k++) {
                if (run.dataPtrAt[k] != 0) {
                    memcpy(run.arg + run.dataPtrAt[k], &d, 4);
                }
            }
        }
        run.cb(run.arg);
    }
}

/* ------------------------------------------------------------ WVR */

/* Before using the radio the game asks the ARM7 to load its wireless module
 * into VRAM (WVR_StartUpAsync, PXI tag 15; arm9/asm/unk_0208AC14.s) and to
 * unload it afterwards (WVR_TerminateAsync). There is no ARM7 here: both
 * answer "operating" (1) and call back with success at the next V-Blank
 * (hand-written bodies hle_sub_02090DB8 / hle_sub_02090CC8 in
 * platform_pc/recomp/rt_native.c, tools/pc_port/recomp/hle.txt). */
typedef void (*WvrCallback)(void *arg, u32 result);
static struct { WvrCallback cb; void *arg; } s_wvr[4];
static int s_wvrCount;

void pc_wvr_request(u32 cb, u32 arg) {
    if (cb != 0 && s_wvrCount < 4) {
        s_wvr[s_wvrCount].cb = (WvrCallback)(uintptr_t)cb;
        s_wvr[s_wvrCount].arg = (void *)(uintptr_t)arg;
        s_wvrCount++;
    }
}

static void wvr_vblank(void) {
    int n = s_wvrCount;
    s_wvrCount = 0;
    for (int i = 0; i < n; i++) {
        s_wvr[i].cb(s_wvr[i].arg, 0);   /* WVR_RESULT_SUCCESS */
    }
}

void pc_wm_reset(void) {
    s_wvrCount = 0;
    s_count = 0;
    s_head = 0;
    memset(&w, 0, sizeof w);
    pc_cable_close();
}

static int async(WmCallback cb, u16 apiid) {
    queue(cb, apiid);
    return WM_OPERATING;
}

/* ------------------------------------------------------------ WM API */

static void radio_on(void) {
    w.initialized = 1;
    w.closeAt = 0;
    if (w.mac[0] == 0 && w.mac[5] == 0) {
        /* a locally administered address, different for each game */
        u32 r = (u32)pc_os_ticks() * 2654435761u ^ (u32)(pc_os_ticks() >> 32) ^ (u32)rand();
        u8 m[6] = { 0x02, 0x09, (u8)(r >> 24), (u8)(r >> 16), (u8)(r >> 8), (u8)(r | 1) };
        memcpy(w.mac, m, 6);
    }
    if (pc_cable_wanted()) {
        /* game code ADA? / APA?, region letter from the game language */
        static const char regions[] = "?JEFIDSK";
        char code[5] = PC_GAME_CODE3 "?";
        code[3] = gPcGameLanguage < sizeof regions - 1 ? regions[gPcGameLanguage] : '?';
        pc_cable_set_identity(code, (u8)gPcGameLanguage);
        pc_cable_open();
    }
}

static void radio_idle(void) {
    w.peerGoneAt = 0;
    if (w.connected != 0) {
        u8 d = 'D';
        pc_cable_send(&d, 1);
    }
    if (w.parent) {
        send_no_beacon();
    }
    w.parent = 0;
    w.connecting = 0;
    w.connected = 0;
    w.mp = 0;
    s_mpOutN = 0;
}

int WM_Initialize(void *buffer, WmCallback callback, u32 dma) {
    (void)buffer, (void)dma;
    radio_on();
    return async(callback, APIID_INITIALIZE);
}

int WM_InitializeForListening(void *buffer, WmCallback callback, u32 dma, BOOL unk) {
    (void)buffer, (void)dma, (void)unk;
    radio_on();
    return async(callback, APIID_INITIALIZE);
}

int WM_SetIndCallback(WmCallback callback) {
    (void)callback;
    return WM_SUCCESS;
}

int WM_SetPortCallback(u16 port, WmCallback callback, void *arg) {
    if (port < WM_PORTS) {
        w.portCb[port] = callback;
        w.portArg[port] = arg;
    }
    return WM_SUCCESS;
}

int WM_SetLifeTime(WmCallback callback, u16 a, u16 b, u16 c, u16 d) {
    (void)a, (void)b, (void)c, (void)d;
    return async(callback, APIID_SET_LIFETIME);
}

/* WmParentParam (WmCheckParentParameter): gameInfo +0, gameInfoLength +4,
 * ggid +8, tgid +0xC, entryFlag +0xE, maxEntry +0x10, multiBootFlag +0x12,
 * KS_Flag +0x14, CS_Flag +0x16, beaconPeriod +0x18, channel +0x32,
 * parentMaxSize +0x34, childMaxSize +0x36 */
static void build_game_info(const u8 *user, u16 userLen, u32 ggid, u16 tgid, u8 attr) {
    if (userLen > 0x70) {
        userLen = 0x70;
    }
    u8 *g = w.gameInfo;
    memset(g, 0, sizeof w.gameInfo);
    put16(g + 0, 1);          /* magicNumber */
    g[2] = 1;                 /* version */
    g[3] = 0;                 /* platform: DS */
    memcpy(g + 4, &ggid, 4);
    put16(g + 8, tgid);
    g[10] = (u8)userLen;
    g[11] = attr;
    put16(g + 12, w.parentMax);
    put16(g + 14, w.childMax);
    if (user != NULL && userLen > 0) {
        memcpy(g + 16, user, userLen);
    }
    w.gameInfoLen = (u16)(16 + userLen);
}

int WM_SetParentParameter(WmCallback callback, void *param) {
    const u8 *p = param;
    const u8 *user;
    memcpy(&user, p + 0, 4);
    u16 userLen = get16(p + 4);
    u32 ggid;
    memcpy(&ggid, p + 8, 4);
    u16 tgid = get16(p + 0xC), entry = get16(p + 0xE), mb = get16(p + 0x12);
    u16 ks = get16(p + 0x14), cs = get16(p + 0x16), period = get16(p + 0x18);
    w.channel = get16(p + 0x32);
    w.parentMax = get16(p + 0x34);
    w.childMax = get16(p + 0x36);
    w.beaconFrames = (u16)(period * 60 / 1000);
    if (w.beaconFrames < 1) {
        w.beaconFrames = 1;
    }
    build_game_info(user, userLen, ggid, tgid,
                    (u8)((entry ? 1 : 0) | (mb ? 2 : 0) | (ks ? 4 : 0) | (cs ? 8 : 0)));
    return async(callback, APIID_SET_P_PARAM);
}

int WM_StartParent(WmCallback callback) {
    WMDBG("wm: f=%u StartParent (beacon every %u frames, entry %u)", (unsigned)s_frame, w.beaconFrames, w.gameInfo[11] & 1);
    w.parent = 1;
    w.parentCb = callback;
    w.myAid = 0;
    w.beaconTimer = 0;
    u8 *a = queue(callback, APIID_START_PARENT);
    if (a != NULL) {
        put16(a + 8, ST_PARENT_START);
    }
    send_beacon();
    return WM_OPERATING;
}

int WM_EndParent(WmCallback callback) {
    w.peerGoneAt = 0;
    WMDBG("wm: f=%u EndParent", (unsigned)s_frame);
    if (w.connected != 0) {
        u8 d = 'D';
        pc_cable_send(&d, 1);
        w.connected = 0;
    }
    if (w.parent) {
        send_no_beacon();
    }
    w.parent = 0;
    return async(callback, APIID_END_PARENT);
}

int WM_StartMP(WmCallback callback, void *recvBuf, u16 recvSize, void *sendBuf, u16 sendSize, u16 frequency) {
    (void)recvBuf, (void)recvSize, (void)sendBuf, (void)sendSize, (void)frequency;
    w.mp = 1;
    w.mpCb = callback;
    u8 *a = queue(callback, APIID_START_MP);
    if (a != NULL) {
        put16(a + 4, ST_MP_START);
    }
    return WM_OPERATING;
}

int WM_EndMP(WmCallback callback) {
    w.mp = 0;
    return async(callback, APIID_END_MP);
}

/* WmScanParam: scanBuf +0, channel +4, maxChannelTime +6, bssid +8 */
int WM_StartScan(WmCallback callback, void *param) {
    const u8 *sp = param;
    u8 *buf;
    memcpy(&buf, sp, 4);
    u16 channel = get16(sp + 4), time = get16(sp + 6);
    u32 delay = (u32)time * 60 / 1000;
    WmPending *q = queue_at(callback, APIID_START_SCAN, delay > 0 ? delay : 1);
    if (q == NULL) {
        return WM_OPERATING;
    }
    u8 *a = q->arg;
    WMDBG("wm: f=%u StartScan ch %u, %u frames: %s", (unsigned)s_frame, channel, (unsigned)delay,
          w.peerBeacon && pc_cable_ready() ? "found" : "nothing");
    if (!(w.peerBeacon && pc_cable_ready())) {
        put16(a + 8, ST_PARENT_NOT_FOUND);
        put16(a + 0x10, channel);
        return WM_OPERATING;
    }
    /* the other game's beacon: callback fields and the scan buffer's
     * WMBssDesc (game info at +0x40, 0xC0 bytes in all) */
    put16(a + 8, ST_PARENT_FOUND);
    memcpy(a + 0xA, w.peerMac, 6);
    put16(a + 0x10, channel);
    put16(a + 0x12, 3);                     /* link level: excellent */
    put16(a + 0x36, w.peerGameInfoLen);
    memcpy(a + 0x38, w.peerGameInfo, w.peerGameInfoLen);
    if (buf != NULL) {
        memset(buf, 0, 0xC0);
        put16(buf + 0, (u16)((0x40 + w.peerGameInfoLen) / 2));
        put16(buf + 2, 3);
        memcpy(buf + 4, w.peerMac, 6);
        put16(buf + 0x34, channel);
        put16(buf + 0x3C, w.peerGameInfoLen);
        memcpy(buf + 0x40, w.peerGameInfo, w.peerGameInfoLen);
    }
    return WM_OPERATING;
}

int WM_EndScan(WmCallback callback) {
    return async(callback, APIID_END_SCAN);
}

int WM_StartConnectEx(WmCallback callback, const u16 *bssDesc, const void *data, u32 unk, u16 unk2) {
    WMDBG("wm: f=%u StartConnect (peer parent %d)", (unsigned)s_frame, w.peerBeacon);
    (void)bssDesc, (void)unk, (void)unk2;
    if (!(w.peerBeacon && pc_cable_ready())) {
        u8 *a = queue(callback, APIID_START_CONNECT);
        if (a != NULL) {
            put16(a + 2, WM_FAILED);   /* there is nobody to connect to */
        }
        return WM_OPERATING;
    }
    w.connecting = 1;
    w.connectCb = callback;
    w.connectDeadline = s_frame + 5 * 60;
    u8 req[1 + 6 + 24];
    req[0] = 'C';
    memcpy(req + 1, w.mac, 6);
    memset(req + 7, 0, 24);
    if (data != NULL) {
        memcpy(req + 7, data, 24);
    }
    pc_cable_send(req, sizeof req);
    u8 *a = queue(callback, APIID_START_CONNECT);
    if (a != NULL) {
        put16(a + 8, ST_CONNECT_START);
    }
    return WM_OPERATING;
}

int WM_Disconnect(WmCallback callback, u16 aid) {
    w.peerGoneAt = 0;
    (void)aid;
    if (w.connected != 0) {
        u8 d = 'D';
        pc_cable_send(&d, 1);
        w.connected = 0;
    }
    return async(callback, APIID_DISCONNECT);
}

int WM_Reset(WmCallback callback) {
    WMDBG("wm: f=%u Reset", (unsigned)s_frame);
    s_count = 0;
    s_head = 0;
    radio_idle();
    return async(callback, APIID_RESET);
}

int WM_End(WmCallback callback) {
    WMDBG("wm: f=%u End", (unsigned)s_frame);
    radio_idle();
    w.initialized = 0;
    w.peerBeacon = 0;
    w.closeAt = s_frame + 5 * 60;   /* unplug unless the radio comes back */
    return async(callback, APIID_END);
}

int WM_SetMPDataToPortEx(WmCallback callback, void *arg, const void *data, u16 length, u16 aidBitmap, u16 port,
                         u16 priority) {
    (void)priority;
    static u32 dbgCount;
    if (wm_debug() && w.connected != 0 && dbgCount++ < 200000) {
        pc_log("wm: f=%u send port %u, %u bytes, AIDs %04X, linked %u, mp %d", (unsigned)s_frame, port, length, aidBitmap,
               w.connected, w.mp);
    }
    if (!w.mp) {
        return WM_ILLEGAL_STATE;
    }
    int linked = w.connected != 0 && (aidBitmap & (1u << w.peerAid)) && pc_cable_ready() && length <= DATA_MAX;
    if (linked && s_mpOutN >= MP_OUT_MAX) {
        pc_warn("wm: MP send queue full (%d): a packet is lost", s_mpOutN);
    }
    if (!linked || s_mpOutN >= MP_OUT_MAX) {
        /* as on the DS, a parent sends with or without children (to nobody) */
        send_done(callback, arg, port, 0);
        return WM_OPERATING;
    }
    MpOut *o = &s_mpOut[s_mpOutN++];
    o->cb = callback;
    o->arg = arg;
    o->port = port;
    o->len = length;
    memcpy(o->data, data, length);
    if (s_mpOutN == 1) {
        s_mpWaitSince = s_frame;
    }
    if (w.myAid == 0) {
        send_mp(port, data, length);   /* the parent polls now; completes on the answer */
    }
    /* a child sends when the parent polls (got_mp_data) */
    return WM_OPERATING;
}

int WM_MeasureChannel(WmCallback callback, u16 a, u16 b, u16 channel, u16 d) {
    (void)a, (void)b, (void)d;
    u8 *e = queue(callback, APIID_MEASURE_CHANNEL);
    if (e != NULL) {
        put16(e + 8, channel);
        put16(e + 10, 0);  /* ccaBusyRatio: a quiet channel */
    }
    return WM_OPERATING;
}

int WM_SetGameInfo(WmCallback callback, const void *gameInfo, u16 size, u32 ggid, u16 tgid, u8 attr) {
    build_game_info(gameInfo, size, ggid, tgid, attr);
    if (w.parent) {
        send_beacon();
    }
    return async(callback, APIID_SET_GAMEINFO);
}

int WM_SetEntry(WmCallback callback, u32 flag) {
    w.gameInfo[11] = (u8)((w.gameInfo[11] & ~1) | (flag ? 1 : 0));
    if (w.parent) {
        send_beacon();
    }
    return async(callback, APIID_SET_ENTRY);
}

u16 WM_GetAllowedChannel(void) {
    return (1u << 0) | (1u << 6) | (1u << 12);   /* channels 1, 7, 13 */
}

/* As on the DS, scan and beacon periods are dispersed at random: two games
 * that enter the Union Room together would otherwise switch between parent
 * and child in step, always scanning while the other scans too, and never
 * find each other. The generator is seeded differently in each game. */
static u32 wm_random(void) {
    static u32 seed;
    if (seed == 0) {
        seed = (u32)pc_os_ticks() ^ (u32)(uintptr_t)&seed ^ 0x9E3779B9u ^ ((u32)w.mac[4] << 8 | w.mac[5]);
        seed ^= (u32)rand() << 16;
        if (seed == 0) {
            seed = 1;
        }
    }
    seed ^= seed << 13;
    seed ^= seed >> 17;
    seed ^= seed << 5;
    return seed;
}

u16 WM_GetDispersionScanPeriod(void) {
    return (u16)(30 + wm_random() % 31);    /* 30..60 ms */
}

u16 WM_GetDispersionBeaconPeriod(void) {
    return (u16)(180 + wm_random() % 61);   /* 180..240 ms */
}

u16 WM_GetNextTgid(void) {
    return s_tgid++;
}

/* WM status block shared with the ARM7 (the game clears a word at +0x198). */
void *WMi_GetStatusAddress(void) {
    static u8 status[0x800] __attribute__((aligned(32)));
    return status;
}

u16 WM_GetLinkLevel(void) {
    return w.connected != 0 ? 3 : 0;
}

u16 WM_GetAID(void) {
    return w.myAid;
}

u16 WM_GetConnectedAIDs(void) {
    return w.connected;
}

u16 WMi_GetMPReadyAIDs(void) {
    return w.connected;
}

/* for the scripted tests (pd_test_hooks_pc.c): linked to the other game */
int pc_wm_linked(void) {
    return w.connected != 0;
}
