/*
 * lrp1210.so - RP1210 API for the Cummins INLINE 6 on Linux (talks to the rp1210d daemon).
 *
 * The daemon owns the adapter; this library is a thin client. Received frames are pushed by the daemon
 * into per-client queues here, so RP1210_ReadMessage() is a local operation (blocking reads included).
 * Requests (connect, send, commands, status) are synchronous round trips over a Unix socket.
 * Wire format: see lrp1210/ipc.py.
 *
 * Copyright 2026 UncleAndy123. GPL-3.0-or-later.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#include "rp1210.h"

#define EXPORT __attribute__((visibility("default")))
#ifndef LRP1210_VERSION
#define LRP1210_VERSION "0.0.0"
#endif
#define DEFAULT_SOCKET "/run/rp1210d/api.sock"
#define MAX_CLIENTS 128

enum { T_CONNECT = 1, T_DISCONNECT, T_SEND, T_COMMAND, T_HWSTATUS, T_VERSION };
enum { REPLY = 0x80, E_RX = 0x40, E_LOST = 0x41 };

typedef struct msg {
    struct msg *next;
    unsigned len;
    unsigned char data[];
} msg_t;

typedef struct {
    int used;
    int lost;             /* nonzero: error code while the adapter / daemon is unavailable */
    int overflow;         /* receive queue overflowed: next read reports it once */
    msg_t *head, *tail;
    size_t bytes, cap;
    unsigned block_ms;    /* RP1210_Set_BlockTimeout; 0 = forever */
    unsigned max_err;     /* RP1210_Set_MaxErrorMsgSize */
    pthread_cond_t cv;
} client_t;

typedef struct {
    uint32_t seq;
    int done;
    int32_t rc;
    unsigned char *out;   /* reply data */
    size_t out_len;
} pending_t;

static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;     /* clients, socket state, pending list */
static pthread_mutex_t wmu = PTHREAD_MUTEX_INITIALIZER;    /* socket writes */
static pthread_cond_t reply_cv = PTHREAD_COND_INITIALIZER;
static client_t clients[MAX_CLIENTS];
static int clients_init;
static int sock = -1;
static uint32_t next_seq = 1;
static pending_t *pending[64];
static __thread char last_detail[160];

/* ------------------------------------------------------------------------------------------------ utils */
static void init_clients(void) {
    if (clients_init) return;
    for (int i = 0; i < MAX_CLIENTS; i++) pthread_cond_init(&clients[i].cv, NULL);
    clients_init = 1;
}

static void put_u16(unsigned char *p, unsigned v) { p[0] = v & 0xFF; p[1] = (v >> 8) & 0xFF; }
static void put_u32(unsigned char *p, uint32_t v) { for (int i = 0; i < 4; i++) p[i] = (v >> (8 * i)) & 0xFF; }
static uint32_t get_u32(const unsigned char *p) {
    return p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static void deadline(struct timespec *ts, unsigned ms) {
    clock_gettime(CLOCK_REALTIME, ts);
    ts->tv_sec += ms / 1000;
    ts->tv_nsec += (long)(ms % 1000) * 1000000L;
    if (ts->tv_nsec >= 1000000000L) { ts->tv_sec++; ts->tv_nsec -= 1000000000L; }
}

static int read_full(int fd, unsigned char *b, size_t n) {
    while (n) {
        ssize_t r = recv(fd, b, n, 0);
        if (r == 0) return -1;
        if (r < 0) { if (errno == EINTR) continue; return -1; }
        b += r; n -= (size_t)r;
    }
    return 0;
}

static int write_full(int fd, const unsigned char *b, size_t n) {
    while (n) {
        ssize_t r = send(fd, b, n, MSG_NOSIGNAL);
        if (r < 0) { if (errno == EINTR) continue; return -1; }
        b += r; n -= (size_t)r;
    }
    return 0;
}

static void queue_clear(client_t *c) {
    msg_t *m = c->head;
    while (m) { msg_t *n = m->next; free(m); m = n; }
    c->head = c->tail = NULL;
    c->bytes = 0;
}

/* --------------------------------------------------------------------------------------------- reader */
/* caller holds mu */
static void daemon_gone(void) {
    if (sock >= 0) { close(sock); sock = -1; }
    for (int i = 0; i < MAX_CLIENTS; i++)
        if (clients[i].used) { clients[i].lost = ERR_HARDWARE_NOT_RESPONDING; pthread_cond_broadcast(&clients[i].cv); }
    for (int i = 0; i < 64; i++)
        if (pending[i] && !pending[i]->done) { pending[i]->done = 1; pending[i]->rc = ERR_HARDWARE_NOT_RESPONDING; }
    pthread_cond_broadcast(&reply_cv);
}

static void *reader(void *arg) {
    int fd = (int)(intptr_t)arg;
    unsigned char hdr[4];
    for (;;) {
        if (read_full(fd, hdr, 4)) break;
        uint32_t n = get_u32(hdr);
        if (n < 7 || n > (1u << 20)) break;
        unsigned char *b = malloc(n);
        if (!b || read_full(fd, b, n)) { free(b); break; }
        unsigned typ = b[0];
        uint32_t seq = get_u32(b + 1);
        int cid = (int16_t)(b[5] | b[6] << 8);
        unsigned char *p = b + 7;
        size_t plen = n - 7;
        pthread_mutex_lock(&mu);
        if (typ & REPLY) {
            for (int i = 0; i < 64; i++) {
                pending_t *q = pending[i];
                if (q && q->seq == seq && !q->done) {
                    q->rc = plen >= 4 ? (int32_t)get_u32(p) : ERR_INVALID_COMMAND;
                    if (plen > 4) {
                        q->out = malloc(plen - 4);
                        if (q->out) { memcpy(q->out, p + 4, plen - 4); q->out_len = plen - 4; }
                    }
                    q->done = 1;
                    pthread_cond_broadcast(&reply_cv);
                    break;
                }
            }
        } else if (cid >= 0 && cid < MAX_CLIENTS && clients[cid].used) {
            client_t *c = &clients[cid];
            if (typ == E_RX) {
                if (c->bytes + plen > c->cap) {         /* full: drop the whole queue to catch up in time */
                    queue_clear(c);
                    c->overflow = 1;
                } else {
                    msg_t *m = malloc(sizeof(msg_t) + plen);
                    if (m) {
                        m->next = NULL; m->len = (unsigned)plen; memcpy(m->data, p, plen);
                        if (c->tail) c->tail->next = m; else c->head = m;
                        c->tail = m;
                        c->bytes += plen;
                    }
                }
                pthread_cond_broadcast(&c->cv);
            } else if (typ == E_LOST && plen >= 4) {
                c->lost = (int)get_u32(p);
                pthread_cond_broadcast(&c->cv);
            }
        }
        pthread_mutex_unlock(&mu);
        free(b);
    }
    pthread_mutex_lock(&mu);
    if (sock == fd) daemon_gone(); else close(fd);
    pthread_mutex_unlock(&mu);
    return NULL;
}

/* caller holds mu */
static int ensure_connected(void) {
    if (sock >= 0) return 0;
    const char *path = getenv("LRP1210_SOCKET");
    if (!path || !*path) path = DEFAULT_SOCKET;
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    struct sockaddr_un a;
    memset(&a, 0, sizeof a);
    a.sun_family = AF_UNIX;
    snprintf(a.sun_path, sizeof a.sun_path, "%s", path);
    if (connect(fd, (struct sockaddr *)&a, sizeof a) < 0) {
        snprintf(last_detail, sizeof last_detail, "cannot reach rp1210d at %s (%s): is the service running?",
                 path, strerror(errno));
        close(fd);
        return -1;
    }
    pthread_t t;
    pthread_attr_t at;
    pthread_attr_init(&at);
    pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
    if (pthread_create(&t, &at, reader, (void *)(intptr_t)fd)) {
        pthread_attr_destroy(&at);
        close(fd);
        return -1;
    }
    pthread_attr_destroy(&at);
    sock = fd;
    return 0;
}

/* Round trip to the daemon. Returns the daemon's rc; reply data (if any) copied to out (up to out_cap). */
static int request(int typ, int cid, const unsigned char *payload, size_t plen, unsigned char *out, size_t out_cap,
                   size_t *out_len, unsigned timeout_ms) {
    unsigned char *f = malloc(11 + plen);
    if (!f) return ERR_NOT_ENOUGH_MEMORY;
    pending_t q = {0};
    int slot = -1, rc;
    pthread_mutex_lock(&mu);
    init_clients();
    if (ensure_connected()) {
        pthread_mutex_unlock(&mu);
        free(f);
        return ERR_HARDWARE_NOT_RESPONDING;
    }
    for (int i = 0; i < 64; i++) if (!pending[i]) { slot = i; break; }
    if (slot < 0) { pthread_mutex_unlock(&mu); free(f); return ERR_NOT_ENOUGH_MEMORY; }
    q.seq = next_seq++;
    if (!next_seq) next_seq = 1;
    pending[slot] = &q;
    int fd = sock;
    pthread_mutex_unlock(&mu);

    put_u32(f, (uint32_t)(7 + plen));
    f[4] = (unsigned char)typ;
    put_u32(f + 5, q.seq);
    put_u16(f + 9, (unsigned)(cid & 0xFFFF));
    if (plen) memcpy(f + 11, payload, plen);
    pthread_mutex_lock(&wmu);
    int werr = write_full(fd, f, 11 + plen);
    pthread_mutex_unlock(&wmu);
    free(f);

    pthread_mutex_lock(&mu);
    if (werr) {
        if (sock == fd) daemon_gone();
    }
    struct timespec ts;
    deadline(&ts, timeout_ms);
    while (!q.done) {
        if (pthread_cond_timedwait(&reply_cv, &mu, &ts) == ETIMEDOUT) {
            q.done = 1;
            q.rc = ERR_HARDWARE_NOT_RESPONDING;
            snprintf(last_detail, sizeof last_detail, "rp1210d did not answer in time");
        }
    }
    pending[slot] = NULL;
    rc = q.rc;
    pthread_mutex_unlock(&mu);
    if (out && q.out) {
        size_t n = q.out_len < out_cap ? q.out_len : out_cap;
        memcpy(out, q.out, n);
        if (out_len) *out_len = n;
    } else if (out_len) {
        *out_len = 0;
    }
    free(q.out);
    return rc;
}

/* caller holds mu; returns 0 if cid is a connected client */
static int check_client(int cid) {
    if (cid < 0 || cid >= MAX_CLIENTS || !clients_init || !clients[cid].used) return ERR_INVALID_CLIENT_ID;
    return 0;
}

/* -------------------------------------------------------------------------------------------- API */
EXPORT short RP1210_ClientConnect(HWND hwndClient, short nDeviceID, const char *fpchProtocol, int nTxBufferSize,
                                  int nRcvBufferSize, short nIsAppPacketizingIncomingMsgs) {
    (void)hwndClient;
    const char *proto = fpchProtocol ? fpchProtocol : "";
    size_t n = strnlen(proto, 1024);
    unsigned char *p = malloc(12 + n + 1);
    if (!p) return ERR_NOT_ENOUGH_MEMORY;
    put_u16(p, (unsigned)nDeviceID);
    put_u32(p + 2, (uint32_t)nTxBufferSize);
    put_u32(p + 6, (uint32_t)nRcvBufferSize);
    put_u16(p + 10, (unsigned)nIsAppPacketizingIncomingMsgs);
    memcpy(p + 12, proto, n);
    p[12 + n] = 0;
    int rc = request(T_CONNECT, -1, p, 13 + n, NULL, 0, NULL, 30000);   /* Baud=Auto can take seconds */
    free(p);
    if (rc < 0 || rc >= MAX_CLIENTS) return (short)(rc < 0 ? ERR_HARDWARE_NOT_RESPONDING : rc);
    pthread_mutex_lock(&mu);
    client_t *c = &clients[rc];
    queue_clear(c);
    c->used = 1;
    c->lost = 0;
    c->overflow = 0;
    size_t cap = nRcvBufferSize <= 0 ? 8192 : (size_t)nRcvBufferSize;
    if (cap < 8192) cap = 8192;
    if (cap > (1u << 20)) cap = 1u << 20;
    c->cap = cap;
    c->block_ms = 0;
    c->max_err = 80;
    pthread_mutex_unlock(&mu);
    return (short)rc;
}

static void release_client(int cid) {
    client_t *c = &clients[cid];
    queue_clear(c);
    c->used = 0;
    pthread_cond_broadcast(&c->cv);
}

EXPORT short RP1210_ClientDisconnect(short nClientID) {
    pthread_mutex_lock(&mu);
    int e = check_client(nClientID);
    int lost = e ? 0 : clients[nClientID].lost;
    pthread_mutex_unlock(&mu);
    if (e) return (short)e;
    int rc = request(T_DISCONNECT, nClientID, NULL, 0, NULL, 0, NULL, 5000);
    pthread_mutex_lock(&mu);
    release_client(nClientID);
    pthread_mutex_unlock(&mu);
    if (rc == ERR_HARDWARE_NOT_RESPONDING || (lost && rc)) return 0;   /* daemon already forgot it */
    return (short)rc;
}

EXPORT short RP1210_SendMessage(short nClientID, U8 *fpchClientMessage, short nMessageSize, short nNotifyStatusOnTx,
                                short nBlockOnSend) {
    (void)nNotifyStatusOnTx;
    pthread_mutex_lock(&mu);
    int e = check_client(nClientID);
    int lost = e ? 0 : clients[nClientID].lost;
    pthread_mutex_unlock(&mu);
    if (e) return (short)e;
    if (lost) return (short)lost;
    if (!fpchClientMessage || nMessageSize <= 0) return ERR_INVALID_COMMAND;
    /* flags byte, then the message. Blocking J1939 multi-packet sends wait for the adapter's transport result. */
    unsigned char *p = malloc(1 + (size_t)nMessageSize);
    if (!p) return ERR_NOT_ENOUGH_MEMORY;
    p[0] = nBlockOnSend ? 0x01 : 0x00;
    memcpy(p + 1, fpchClientMessage, (size_t)nMessageSize);
    int rc = request(T_SEND, nClientID, p, 1 + (size_t)nMessageSize, NULL, 0, NULL, nBlockOnSend ? 120000 : 5000);
    free(p);
    return (short)rc;
}

EXPORT short RP1210_ReadMessage(short nClientID, U8 *fpchAPIMessage, short nBufferSize, short nBlockOnRead) {
    pthread_mutex_lock(&mu);
    int e = check_client(nClientID);
    if (e) { pthread_mutex_unlock(&mu); return (short)-e; }
    client_t *c = &clients[nClientID];
    if (nBlockOnRead != NON_BLOCKING_IO) {
        struct timespec ts;
        if (c->block_ms) deadline(&ts, c->block_ms);
        while (c->used && !c->head && !c->overflow && !c->lost) {
            if (c->block_ms) {
                if (pthread_cond_timedwait(&c->cv, &mu, &ts) == ETIMEDOUT) break;
            } else {
                pthread_cond_wait(&c->cv, &mu);
            }
        }
        if (!c->used) { pthread_mutex_unlock(&mu); return -ERR_CLIENT_DISCONNECTED; }
    }
    if (c->overflow) {
        c->overflow = 0;
        pthread_mutex_unlock(&mu);
        return -ERR_RX_QUEUE_FULL;
    }
    msg_t *m = c->head;
    if (!m) {
        int lost = c->lost;
        pthread_mutex_unlock(&mu);
        return (short)(lost ? -lost : 0);
    }
    c->head = m->next;
    if (!c->head) c->tail = NULL;
    c->bytes -= m->len;
    pthread_mutex_unlock(&mu);
    short r;
    if (!fpchAPIMessage || nBufferSize < 0 || m->len > (unsigned)nBufferSize) {
        r = -ERR_MESSAGE_TOO_LONG;
    } else {
        memcpy(fpchAPIMessage, m->data, m->len);
        r = (short)m->len;
    }
    free(m);
    return r;
}

EXPORT short RP1210_SendCommand(short nCommandNumber, short nClientID, U8 *fpchClientCommand, short nMessageSize) {
    pthread_mutex_lock(&mu);
    int e = check_client(nClientID);
    if (e) { pthread_mutex_unlock(&mu); return (short)e; }
    client_t *c = &clients[nClientID];
    int size = nMessageSize < 0 ? 0 : nMessageSize;
    const U8 *buf = fpchClientCommand;
    if (!buf) size = 0;
    switch (nCommandNumber) {
    case RP1210_Set_BlockTimeout:
        if (size < 2) { pthread_mutex_unlock(&mu); return ERR_INVALID_COMMAND; }
        c->block_ms = (unsigned)buf[0] * (unsigned)buf[1];
        pthread_mutex_unlock(&mu);
        return 0;
    case RP1210_Set_MaxErrorMsgSize: {
        if (size < 2) { pthread_mutex_unlock(&mu); return ERR_INVALID_COMMAND; }
        unsigned v = buf[0] | (unsigned)buf[1] << 8;
        if (v < 81) { pthread_mutex_unlock(&mu); return ERR_INVALID_COMMAND; }
        c->max_err = v;
        pthread_mutex_unlock(&mu);
        return 0;
    }
    case RP1210_Flush_Tx_Rx_Buffers:
        queue_clear(c);
        c->overflow = 0;
        break;
    default:
        break;
    }
    pthread_mutex_unlock(&mu);

    unsigned char *p = malloc(2 + (size_t)size);
    if (!p) return ERR_NOT_ENOUGH_MEMORY;
    put_u16(p, (unsigned)nCommandNumber);
    if (size) memcpy(p + 2, buf, (size_t)size);
    static __thread unsigned char out[4096];
    size_t out_len = 0;
    int rc = request(T_COMMAND, nClientID, p, 2 + (size_t)size, out, sizeof out, &out_len, 10000);
    free(p);
    if (fpchClientCommand && out_len) {
        size_t n = out_len;
        /* commands whose reply is defined by the spec write their full result; others stay in the buffer */
        if (nCommandNumber != RP1210_Get_Protocol_Connection_Speed && nCommandNumber != RP1210_Get_Wireless_State &&
            nCommandNumber != RP1210_Set_Broadcast_For_CAN && nCommandNumber != RP1210_Set_Broadcast_For_J1939 &&
            n > (size_t)size)
            n = (size_t)size;
        memcpy(fpchClientCommand, out, n);
    }
    if (rc == 0 && nCommandNumber == RP1210_Reset_Device) {     /* same effect as a disconnect */
        pthread_mutex_lock(&mu);
        release_client(nClientID);
        pthread_mutex_unlock(&mu);
    }
    return (short)rc;
}

EXPORT void RP1210_ReadVersion(char *fpchDLLMajorVersion, char *fpchDLLMinorVersion, char *fpchAPIMajorVersion,
                               char *fpchAPIMinorVersion) {
    /* one character each: library version, then the RP1210 revision followed (E = "6", "0") */
    const char *v = LRP1210_VERSION;
    const char *dot = strchr(v, '.');
    if (fpchDLLMajorVersion) *fpchDLLMajorVersion = v[0];
    if (fpchDLLMinorVersion) *fpchDLLMinorVersion = dot && dot[1] ? dot[1] : '0';
    if (fpchAPIMajorVersion) *fpchAPIMajorVersion = '6';
    if (fpchAPIMinorVersion) *fpchAPIMinorVersion = '0';
}

static void copy16(char *dst, const char *src) {
    if (!dst) return;
    snprintf(dst, 17, "%s", src ? src : "");
}

EXPORT short RP1210_ReadDetailedVersion(short nClientID, char *fpchAPIVersionInfo, char *fpchDLLVersionInfo,
                                        char *fpchFWVersionInfo) {
    pthread_mutex_lock(&mu);
    int e = check_client(nClientID);
    pthread_mutex_unlock(&mu);
    if (e) return (short)e;
    char fw[17] = "";
    size_t n = 0;
    int rc = request(T_VERSION, nClientID, NULL, 0, (unsigned char *)fw, 16, &n, 5000);
    fw[n < 16 ? n : 16] = 0;
    copy16(fpchAPIVersionInfo, LRP1210_VERSION);
    copy16(fpchDLLVersionInfo, LRP1210_VERSION);
    copy16(fpchFWVersionInfo, rc == 0 ? fw : "");
    return (short)rc;
}

static const struct { int code; const char *text; } errors[] = {
    {0, "No error"},
    {128, "The RP1210 library was not initialized"},
    {129, "Invalid client ID"},
    {130, "A client is already connected to this device"},
    {131, "Maximum number of client connections reached"},
    {132, "Error freeing memory"},
    {133, "Not enough memory"},
    {134, "Invalid device ID (see: rp1210-adapter list)"},
    {135, "Device in use"},
    {136, "Invalid or unsupported protocol string"},
    {137, "Transmit queue full (frames not acknowledged on the bus?)"},
    {138, "Transmit queue corrupt"},
    {139, "Receive queue full: queued messages were dropped"},
    {140, "Receive queue corrupt"},
    {141, "Message too long"},
    {142, "Adapter not responding (unplugged or removed, or rp1210d not running)"},
    {143, "Command not supported"},
    {144, "Invalid command or parameters"},
    {145, "Message transmit status error"},
    {146, "J1939 address claim failed"},
    {148, "Client disconnected"},
    {151, "CAN bus off"},
    {154, "Error code not found"},
    {156, "More than one client is connected"},
    {157, "J1939 address never claimed (Protect_J1939_Address first for RTS/CTS)"},
    {159, "Message not sent (J1939 transport failed or timed out)"},
    {161, "Too many filters"},
    {224, "Cannot set the CAN bit rate (the INLINE 6 follows the bus rate)"},
    {225, "Cannot claim the J1939 global address"},
    {226, "No more J1939 addresses available"},
    {227, "J1939 address was not claimed by this client"},
    {453, "Adapter not responding"},
    {454, "Another application has set a non-standard CAN bit rate"},
    {455, "Further connections are not allowed right now"},
    {457, "Cannot set the J1939 bit rate (the INLINE 6 follows the bus rate)"},
    {603, "Could not determine the bus bit rate (is the bus active?)"},
};

static const char *error_text(int code) {
    for (size_t i = 0; i < sizeof errors / sizeof errors[0]; i++)
        if (errors[i].code == code) return errors[i].text;
    return NULL;
}

EXPORT short RP1210_GetErrorMsg(short ErrorCode, char *fpchDescription, short nClientID) {
    (void)nClientID;                        /* UNIX prototype has a third parameter; unused */
    int code = ErrorCode < 0 ? -ErrorCode : ErrorCode;
    const char *t = error_text(code);
    if (!t) { if (fpchDescription) fpchDescription[0] = 0; return ERR_CODE_NOT_FOUND; }
    if (fpchDescription) snprintf(fpchDescription, 80, "%s", t);
    return 0;
}

EXPORT short RP1210_GetLastErrorMsg(short ErrorCode, int *SubErrorCode, char *fpchDescription, short nClientID) {
    int code = ErrorCode < 0 ? -ErrorCode : ErrorCode;
    const char *t = error_text(code);
    unsigned size = 80;
    pthread_mutex_lock(&mu);
    if (!check_client(nClientID)) size = clients[nClientID].max_err;
    pthread_mutex_unlock(&mu);
    if (SubErrorCode) *SubErrorCode = -1;
    if (!t) { if (fpchDescription) fpchDescription[0] = 0; return ERR_CODE_NOT_FOUND; }
    if (fpchDescription) {
        if (code == ERR_HARDWARE_NOT_RESPONDING && last_detail[0])
            snprintf(fpchDescription, size, "%s: %s", t, last_detail);
        else
            snprintf(fpchDescription, size, "%s", t);
    }
    return 0;
}

EXPORT short RP1210_GetHardwareStatus(short nClientID, U8 *fpchClientInfo, short nInfoSize, short nBlockOnRequest) {
    (void)nBlockOnRequest;
    int size = nInfoSize < 0 ? 0 : nInfoSize;
    if (fpchClientInfo && size) memset(fpchClientInfo, 0, (size_t)size);
    pthread_mutex_lock(&mu);
    int e = check_client(nClientID);
    pthread_mutex_unlock(&mu);
    if (e) return (short)e;
    unsigned char p[3] = {0, (unsigned char)(size & 0xFF), (unsigned char)(size >> 8)};
    unsigned char out[64];
    size_t n = 0;
    int rc = request(T_HWSTATUS, nClientID, p, 3, out, sizeof out, &n, 5000);
    if (rc == ERR_HARDWARE_NOT_RESPONDING) return 0;           /* buffer stays zero: nothing located */
    if (rc == 0 && fpchClientInfo) memcpy(fpchClientInfo, out, n < (size_t)size ? n : (size_t)size);
    return (short)rc;
}

EXPORT short RP1210_GetHardwareStatusEx(short nClientID, U8 *fpchClientInfo) {
    if (fpchClientInfo) memset(fpchClientInfo, 0, 256);
    pthread_mutex_lock(&mu);
    int e = check_client(nClientID);
    pthread_mutex_unlock(&mu);
    if (e) return (short)e;
    unsigned char p[3] = {1, 0, 1};
    unsigned char out[256];
    size_t n = 0;
    int rc = request(T_HWSTATUS, nClientID, p, 3, out, sizeof out, &n, 5000);
    if (rc == ERR_HARDWARE_NOT_RESPONDING) return 0;
    if (rc == 0 && fpchClientInfo) memcpy(fpchClientInfo, out, n);
    return (short)rc;
}

EXPORT short RP1210_Ioctl(short nClientID, int nIoctlID, void *pInput, void *pOutput) {
    (void)nIoctlID; (void)pInput; (void)pOutput;
    pthread_mutex_lock(&mu);
    int e = check_client(nClientID);
    pthread_mutex_unlock(&mu);
    return (short)(e ? e : ERR_COMMAND_NOT_SUPPORTED);
}
