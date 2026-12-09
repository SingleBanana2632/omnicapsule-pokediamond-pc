/*
 * cable_pc.c - the launcher's "network cable" (launcher/docs/cable.md).
 *
 * The launcher starts the game with POKEPC_CABLE=127.0.0.1:PORT. When the
 * game switches its radio on (wm_pc.c), we open ONE TCP connection to that
 * address and read a first line:
 *   "POKEPC-CABLE PRET <friend>\n"  linked: raw bytes both ways until closed;
 *   "POKEPC-CABLE AUCUN\n"          no cable plugged in the launcher;
 *   "POKEPC-CABLE ECHEC\n"          the friend did not come (2 min) or refused.
 * The wait for PRET never blocks the game: everything runs from the V-Blank
 * (pc_cable_poll), the window title says "En attente de <friend>..." and the
 * game cancels by switching its radio off (WM_End), which closes the link.
 *
 * Over the link: packets of [uint16_t length, little endian][payload]. The first
 * packet each way is a hello ("PDPW", protocol version, game code, language);
 * the others carry the radio traffic of wm_pc.c (pc_cable_send, and
 * pc_wm_cable_packet for what arrives). Without POKEPC_CABLE nothing here
 * runs: the radio stays empty, as before.
 */
#include "platform_pc.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
typedef SOCKET pc_sock;
#define PC_BAD_SOCK INVALID_SOCKET
#define pc_closesock closesocket
static int sock_wouldblock(void) {
    int e = WSAGetLastError();
    return e == WSAEWOULDBLOCK || e == WSAEINPROGRESS || e == WSAEALREADY;
}
#else
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <unistd.h>
typedef int pc_sock;
#define PC_BAD_SOCK (-1)
#define pc_closesock close
static int sock_wouldblock(void) {
    return errno == EWOULDBLOCK || errno == EAGAIN || errno == EINPROGRESS;
}
#endif

#include "cable_pc.h"

enum { ST_OFF, ST_CONNECTING, ST_LINE, ST_READY, ST_DONE };

#define RX_MAX (256 * 1024)
#define TX_MAX (512 * 1024)

static struct {
    int state;
    pc_sock sock;
    char line[160];
    int lineLen;
    char friendName[96];
    uint8_t rx[RX_MAX];
    uint32_t rxLen;
    uint8_t tx[TX_MAX];
    uint32_t txLen;
    int helloSent, helloOk;
    uint32_t waitFrames;
    char gameCode[5];
    uint8_t lang;
    int titleSet;
} s;

static int s_netInit;

static void net_init(void) {
#ifdef _WIN32
    if (!s_netInit) {
        WSADATA w;
        WSAStartup(MAKEWORD(2, 2), &w);
    }
#endif
    s_netInit = 1;
}

static void set_nonblocking(pc_sock fd) {
#ifdef _WIN32
    u_long one = 1;
    ioctlsocket(fd, FIONBIO, &one);
#else
    fcntl(fd, F_SETFL, fcntl(fd, F_GETFL, 0) | O_NONBLOCK);
#endif
    int on = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, (const char *)&on, sizeof on);
}

int pc_cable_wanted(void) {
    const char *e = getenv("POKEPC_CABLE");
    return e != NULL && e[0] != '\0';
}

static void title(const char *t) {
    pc_gfx_set_title(t != NULL ? t : PC_GAME_TITLE);
    s.titleSet = t != NULL;
}

static void close_link(const char *why) {
    if (s.sock != PC_BAD_SOCK) {
        pc_closesock(s.sock);
        s.sock = PC_BAD_SOCK;
    }
    if (s.state != ST_OFF && s.state != ST_DONE) {
        pc_log("cable: closed (%s)", why);
    }
    int wasReady = s.state == ST_READY && s.helloOk;
    s.state = ST_DONE;
    s.rxLen = s.txLen = 0;
    s.helloSent = s.helloOk = 0;
    if (s.titleSet) {
        title(NULL);
    }
    if (wasReady) {
        pc_wm_cable_lost();
    }
}

void pc_cable_set_identity(const char *gameCode, uint8_t lang) {
    memcpy(s.gameCode, gameCode, 4);
    s.gameCode[4] = '\0';
    s.lang = lang;
}

/* The radio was switched on: plug the cable (once per radio session). */
void pc_cable_open(void) {
    if (!pc_cable_wanted() || s.state == ST_CONNECTING || s.state == ST_LINE || s.state == ST_READY) {
        return;
    }
    const char *e = getenv("POKEPC_CABLE");
    char host[64];
    int port = 0;
    const char *colon = strrchr(e, ':');
    if (colon == NULL || colon - e >= (int)sizeof host) {
        pc_warn("cable: bad POKEPC_CABLE '%s' (expected HOST:PORT)", e);
        s.state = ST_DONE;
        return;
    }
    memcpy(host, e, (size_t)(colon - e));
    host[colon - e] = '\0';
    port = atoi(colon + 1);
    net_init();
    struct sockaddr_in a;
    memset(&a, 0, sizeof a);
    a.sin_family = AF_INET;
    a.sin_port = htons((uint16_t)port);
    if (inet_pton(AF_INET, host, &a.sin_addr) != 1) {
        pc_warn("cable: bad address '%s'", host);
        s.state = ST_DONE;
        return;
    }
    s.sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s.sock == PC_BAD_SOCK) {
        pc_warn("cable: no socket");
        s.state = ST_DONE;
        return;
    }
    set_nonblocking(s.sock);
    if (connect(s.sock, (struct sockaddr *)&a, sizeof a) != 0 && !sock_wouldblock()) {
        close_link("connect refused");
        return;
    }
    s.state = ST_CONNECTING;
    s.lineLen = 0;
    s.rxLen = s.txLen = 0;
    s.helloSent = s.helloOk = 0;
    s.waitFrames = 0;
    s.friendName[0] = '\0';
    pc_log("cable: connecting to %s:%d", host, port);
}

/* The radio was switched off: unplug (cancels a wait for the friend). */
void pc_cable_close(void) {
    if (s.state == ST_CONNECTING || s.state == ST_LINE || s.state == ST_READY) {
        close_link("radio off");
    }
    s.state = ST_OFF;
}

int pc_cable_ready(void) {
    return s.state == ST_READY && s.helloOk;
}

const char *pc_cable_friend(void) {
    return s.friendName;
}

static void tx_raw(const void *p, uint32_t n) {
    if (s.txLen + n > TX_MAX) {
        close_link("send buffer full");
        return;
    }
    memcpy(s.tx + s.txLen, p, n);
    s.txLen += n;
}


static void flush_tx(void) {
    while (s.txLen > 0 && s.sock != PC_BAD_SOCK) {
        int n = (int)send(s.sock, (const char *)s.tx, (int)s.txLen, 0);
        if (n > 0) {
            memmove(s.tx, s.tx + n, s.txLen - (uint32_t)n);
            s.txLen -= (uint32_t)n;
        } else {
            if (n < 0 && !sock_wouldblock()) {
                close_link("send error");
            }
            return;
        }
    }
}

static void send_hello(void) {
    uint8_t h[12] = { 'P', 'D', 'P', 'W', PC_CABLE_PROTOCOL };
    memcpy(h + 5, s.gameCode, 4);
    h[9] = s.lang;
    pc_cable_send(h, 10);
    s.helloSent = 1;
}

static void handle_packet(const uint8_t *p, uint16_t len) {
    if (!s.helloOk) {
        if (len < 10 || memcmp(p, "PDPW", 4) != 0) {
            pc_warn("cable: the other side is not Pokemon Diamond/Pearl on PC");
            close_link("incompatible partner");
            return;
        }
        if (p[4] != PC_CABLE_PROTOCOL) {
            pc_warn("cable: protocol %u on the other side, %u here: update both games", p[4], PC_CABLE_PROTOCOL);
            close_link("protocol mismatch");
            return;
        }
        /* Diamond and Pearl talk to each other (as on DS), any language */
        if (p[5] != 'A' || (p[6] != 'D' && p[6] != 'P') || p[7] != 'A') {
            pc_warn("cable: the other game (%.4s) is not Diamond or Pearl", (const char *)p + 5);
            close_link("other game");
            return;
        }
        s.helloOk = 1;
        pc_log("cable: linked with %s (%.4s, language %u)", s.friendName, (const char *)p + 5, p[9]);
        title(NULL);
        pc_wm_cable_linked();
        return;
    }
    pc_wm_cable_packet(p, len);
}

static void read_line(void) {
    for (;;) {
        char c;
        int n = (int)recv(s.sock, &c, 1, 0);
        if (n == 0) {
            close_link("closed by the launcher");
            return;
        }
        if (n < 0) {
            if (!sock_wouldblock()) {
                close_link("receive error");
            }
            return;
        }
        if (c == '\r') {
            continue;
        }
        if (c != '\n') {
            if (s.lineLen < (int)sizeof s.line - 1) {
                s.line[s.lineLen++] = c;
            }
            continue;
        }
        s.line[s.lineLen] = '\0';
        if (strncmp(s.line, "POKEPC-CABLE PRET", 17) == 0) {
            const char *f = s.line + 17;
            while (*f == ' ') {
                f++;
            }
            snprintf(s.friendName, sizeof s.friendName, "%s", *f ? f : "?");
            s.state = ST_READY;
            pc_log("cable: ready, friend %s", s.friendName);
            send_hello();
            return;
        }
        if (strcmp(s.line, "POKEPC-CABLE AUCUN") == 0) {
            pc_log("cable: no cable plugged in the launcher");
        } else if (strcmp(s.line, "POKEPC-CABLE ECHEC") == 0) {
            pc_log("cable: the friend did not come");
        } else {
            pc_warn("cable: unexpected line '%s'", s.line);
        }
        close_link("no link");
        return;
    }
}

static void read_packets(void) {
    for (;;) {
        if (s.rxLen < RX_MAX) {
            int n = (int)recv(s.sock, (char *)s.rx + s.rxLen, (int)(RX_MAX - s.rxLen), 0);
            if (n == 0) {
                close_link("the other side left");
                return;
            }
            if (n < 0) {
                if (!sock_wouldblock()) {
                    close_link("receive error");
                    return;
                }
            } else {
                s.rxLen += (uint32_t)n;
            }
        }
        uint32_t off = 0;
        while (s.rxLen - off >= 2) {
            uint16_t len = (uint16_t)(s.rx[off] | s.rx[off + 1] << 8);
            if (s.rxLen - off - 2 < len) {
                break;
            }
            handle_packet(s.rx + off + 2, len);
            if (s.state != ST_READY) {
                return;
            }
            off += 2u + len;
        }
        memmove(s.rx, s.rx + off, s.rxLen - off);
        s.rxLen -= off;
        if (off == 0) {
            return;   /* nothing complete: wait for more */
        }
    }
}

/* Sent at once (not at the next V-Blank): the radio's MP cycle waits for
 * the other game's answer, every frame of delay slows it down. */
int pc_cable_send(const void *payload, uint16_t len) {
    if (s.state != ST_READY) {
        return 0;
    }
    uint8_t h[2] = { (uint8_t)len, (uint8_t)(len >> 8) };
    tx_raw(h, 2);
    tx_raw(payload, len);
    if (s.state == ST_READY) {
        flush_tx();
    }
    return s.state == ST_READY;
}

/* Every V-Blank. */
void pc_cable_poll(void) {
    if (s.state == ST_CONNECTING) {
        fd_set w, e;
        FD_ZERO(&w);
        FD_ZERO(&e);
        FD_SET(s.sock, &w);
        FD_SET(s.sock, &e);
        struct timeval tv = { 0, 0 };
        int r = select((int)s.sock + 1, NULL, &w, &e, &tv);
        if (r > 0 && FD_ISSET(s.sock, &e)) {
            close_link("launcher not reachable");
            return;
        }
        if (r > 0 && FD_ISSET(s.sock, &w)) {
            int err = 0;
            socklen_t l = sizeof err;
            getsockopt(s.sock, SOL_SOCKET, SO_ERROR, (char *)&err, &l);
            if (err != 0) {
                close_link("launcher not reachable");
                return;
            }
            s.state = ST_LINE;
            struct sockaddr_in me;
            socklen_t ml = sizeof me;
            getsockname(s.sock, (struct sockaddr *)&me, &ml);
            pc_log("cable: connected to the launcher (local port %u), waiting for the friend", (unsigned)ntohs(me.sin_port));
        }
    }
    if (s.state == ST_LINE) {
        read_line();
        if (s.state == ST_LINE && (s.waitFrames++ % 60) == 0) {
            title("En attente de l'ami (cable)... / Waiting for your friend (cable)...");
        }
    }
    if (s.state == ST_READY) {
        read_packets();
    }
    if (s.state == ST_READY) {
        flush_tx();
    }
}
