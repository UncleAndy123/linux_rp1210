/*
 * rp1210-test: list RP1210 implementations on this Linux machine and exercise one over CAN or J1939.
 *
 *   rp1210-test -l                              list implementations from /rp1210/rp121032.ini
 *   rp1210-test [-n lrp1210] [-p CAN:Baud=Auto] [-t 5] [-x 18EAFF00#00EE00]
 *   rp1210-test -p J1939 -a F9 -x 18EA03F9#DAFE00   claim F9, request software ID from 03
 *
 * Loads /rp1210/so/<name>.so with dlopen(), connects to device 1 (or -d N), prints versions and status, sets all
 * filters to pass, optionally sends one frame (with echo on), then prints received frames for -t seconds.
 *
 * Copyright 2026 UncleAndy123. GPL-3.0-or-later.
 */
#define _GNU_SOURCE
#include <ctype.h>
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <time.h>
#include <unistd.h>

#include "rp1210.h"

#define RP1210_DIR "/rp1210"

typedef short (*fConnect)(HWND, short, const char *, int, int, short);
typedef short (*fDisconnect)(short);
typedef short (*fSend)(short, U8 *, short, short, short);
typedef short (*fRead)(short, U8 *, short, short);
typedef short (*fCommand)(short, short, U8 *, short);
typedef void (*fVersion)(char *, char *, char *, char *);
typedef short (*fDetailed)(short, char *, char *, char *);
typedef short (*fErr)(short, char *, short);
typedef short (*fHwEx)(short, U8 *);

static fErr pErr;

static void show_error(const char *what, int rc) {
    char t[256] = "";
    if (rc < 0) rc = -rc;
    if (pErr) pErr((short)rc, t, 0);
    fprintf(stderr, "%s: error %d %s\n", what, rc, t);
}

/* Value of key in [section] of an INI file (case-insensitive, LF or CRLF); 0 if found. */
static int ini_get(const char *path, const char *section, const char *key, char *out, size_t n) {
    FILE *f = fopen(path, "r");
    if (!f) return -1;
    char line[1024];
    int in = 0, found = -1;
    while (fgets(line, sizeof line, f)) {
        char *s = line;
        while (isspace((unsigned char)*s)) s++;
        s[strcspn(s, "\r\n")] = 0;
        if (*s == ';' || !*s) continue;
        if (*s == '[') {
            char *e = strchr(s, ']');
            if (e) { *e = 0; char *name = s + 1; while (*name == ' ') name++;
                     char *t = name + strlen(name); while (t > name && t[-1] == ' ') *--t = 0;
                     in = !strcasecmp(name, section); }
            continue;
        }
        char *eq = strchr(s, '=');
        if (!in || !eq) continue;
        *eq = 0;
        char *k = s, *ke = eq;
        while (ke > k && isspace((unsigned char)ke[-1])) *--ke = 0;
        if (strcasecmp(k, key)) continue;
        char *v = eq + 1;
        while (isspace((unsigned char)*v)) v++;
        char *ve = v + strlen(v);
        while (ve > v && isspace((unsigned char)ve[-1])) *--ve = 0;
        snprintf(out, n, "%s", v);
        found = 0;
        break;
    }
    fclose(f);
    return found;
}

static int list_implementations(void) {
    char impl[2048];
    if (ini_get(RP1210_DIR "/rp121032.ini", "RP1210Support", "APIImplementations", impl, sizeof impl)) {
        fprintf(stderr, "no RP1210 implementations: %s/rp121032.ini missing\n", RP1210_DIR);
        return 1;
    }
    int n = 0;
    for (char *tok = strtok(impl, ", "); tok; tok = strtok(NULL, ", ")) {   /* tolerate stray commas/spaces */
        char lower[64], ini[256], so[256], name[256] = "?";
        snprintf(lower, sizeof lower, "%s", tok);
        for (char *c = lower; *c; c++) *c = (char)tolower((unsigned char)*c);
        snprintf(ini, sizeof ini, RP1210_DIR "/%s.ini", lower);
        snprintf(so, sizeof so, RP1210_DIR "/so/%s.so", lower);
        ini_get(ini, "VendorInformation", "Name", name, sizeof name);
        printf("%-10s %s%s\n", lower, name, access(so, R_OK) ? "   (shared object missing)" : "");
        n++;
    }
    return n ? 0 : 1;
}

int main(int argc, char **argv) {
    const char *name = "lrp1210", *proto = "CAN:Baud=Auto", *tx = NULL;
    int seconds = 5, opt, claim = -1, device = 1;
    while ((opt = getopt(argc, argv, "a:d:ln:p:t:x:h")) != -1) {
        switch (opt) {
        case 'a': claim = (int)strtol(optarg, NULL, 16); break;
        case 'd': device = atoi(optarg); break;
        case 'l': return list_implementations();
        case 'n': name = optarg; break;
        case 'p': proto = optarg; break;
        case 't': seconds = atoi(optarg); break;
        case 'x': tx = optarg; break;
        default:
            fprintf(stderr, "usage: %s [-l] [-n name|path.so] [-d device] [-p protocol] [-t seconds] [-x ID#HEXDATA] [-a ADDR]\n"
                            "  -d RP1210 device ID (default 1; rp1210-adapter list shows them)\n"
                            "  -p J1939 (or J1939:Baud=Auto) for J1939 mode; -a claims a J1939 address (hex);\n"
                            "  in J1939 mode -x takes a 29-bit ID and up to 1785 data bytes, e.g. 18EA03F9#DAFE00\n",
                    argv[0]);
            return 2;
        }
    }
    int j1939 = strncasecmp(proto, "J1939", 5) == 0;
    char so[512];
    if (strchr(name, '/')) snprintf(so, sizeof so, "%s", name);
    else snprintf(so, sizeof so, RP1210_DIR "/so/%s.so", name);
    void *h = dlopen(so, RTLD_NOW);
    if (!h) { fprintf(stderr, "dlopen %s: %s\n", so, dlerror()); return 1; }
#define SYM(t, v, n) t v = (t)dlsym(h, n); if (!v) { fprintf(stderr, "missing %s\n", n); return 1; }
    SYM(fConnect, pConnect, "RP1210_ClientConnect")
    SYM(fDisconnect, pDisconnect, "RP1210_ClientDisconnect")
    SYM(fSend, pSend, "RP1210_SendMessage")
    SYM(fRead, pRead, "RP1210_ReadMessage")
    SYM(fCommand, pCommand, "RP1210_SendCommand")
    SYM(fVersion, pVersion, "RP1210_ReadVersion")
    SYM(fDetailed, pDetailed, "RP1210_ReadDetailedVersion")
    SYM(fErr, pErr_, "RP1210_GetErrorMsg")
    SYM(fHwEx, pHwEx, "RP1210_GetHardwareStatusEx")
    pErr = pErr_;
    if (!dlsym(h, "RP1210_GetLastErrorMsg") || !dlsym(h, "RP1210_GetHardwareStatus") || !dlsym(h, "RP1210_Ioctl")) {
        fprintf(stderr, "missing RP1210 functions\n");
        return 1;
    }

    char a = 0, b = 0, c = 0, d = 0;
    pVersion(&a, &b, &c, &d);
    printf("library %c.%c, RP1210 API %c.%c\n", a, b, c, d);

    short cid = pConnect(0, (short)device, proto, 0, 0, 0);
    if (cid < 0 || cid > 127) { show_error("RP1210_ClientConnect", cid); return 1; }
    printf("connected \"%s\" to device %d as client %d\n", proto, device, cid);

    char api[17], dll[17], fw[17];
    if (!pDetailed(cid, api, dll, fw)) printf("API %s, library %s, adapter firmware %s\n", api, dll, fw);
    U8 st[256];
    if (!pHwEx(cid, st)) {
        unsigned speed = st[65] | st[66] << 8 | (unsigned)st[67] << 16 | (unsigned)st[68] << 24;
        printf("adapter %s, CAN1 %u bit/s, traffic %s\n", st[0] & 1 ? "ready" : "not ready", speed,
               st[64] & 2 ? "yes" : "no");
    }
    U8 spd[17] = {0};
    if (!pCommand(RP1210_Get_Protocol_Connection_Speed, cid, spd, 17)) printf("connection speed %s\n", spd);
    short rc = pCommand(RP1210_Set_All_Filters_States_to_Pass, cid, NULL, 0);
    if (rc) show_error("Set_All_Filters_States_to_Pass", rc);
    if (j1939 && claim >= 0) {
        /* NAME: arbitrary address capable, function 129 (off-board service tool), identity 0x1210 */
        U8 pa[10] = {(U8)claim, 0x10, 0x12, 0xE0, 0xFF, 0x00, 0x81, 0x00, 0x80, BLOCK_UNTIL_DONE};
        rc = pCommand(RP1210_Protect_J1939_Address, cid, pa, 10);
        if (rc) show_error("Protect_J1939_Address", rc); else printf("claimed J1939 address %02X\n", claim);
    }

    if (tx && j1939) {
        static U8 m[6 + 1785];
        U8 on = ECHO_ON;
        pCommand(RP1210_Echo_Transmitted_Messages, cid, &on, 1);
        unsigned long id = strtoul(tx, NULL, 16);
        unsigned pf = id >> 16 & 0xFF, pgn = (unsigned)(id >> 8 & 0x3FF00) | (pf >= 240 ? (id >> 8 & 0xFF) : 0);
        const char *hex = strchr(tx, '#');
        int n = 0;
        m[n++] = pgn; m[n++] = pgn >> 8; m[n++] = pgn >> 16;
        m[n++] = id >> 26 & 7;                                   /* priority; RTS/CTS for long messages to one address */
        m[n++] = id & 0xFF;                                      /* source */
        m[n++] = pf >= 240 ? 0xFF : (id >> 8 & 0xFF);            /* destination */
        for (const char *p = hex ? hex + 1 : ""; p[0] && p[1] && n < (int)sizeof m; p += 2) {
            char byte[3] = {p[0], p[1], 0};
            m[n++] = (U8)strtoul(byte, NULL, 16);
        }
        rc = pSend(cid, m, (short)n, 0, BLOCKING_IO);
        if (rc) show_error("RP1210_SendMessage", rc); else printf("sent %s\n", tx);
    } else if (tx) {
        U8 on = ECHO_ON, m[16];
        pCommand(RP1210_Echo_Transmitted_Messages, cid, &on, 1);
        unsigned long id = strtoul(tx, NULL, 16);
        const char *hex = strchr(tx, '#');
        int ext = (hex ? hex - tx : (long)strlen(tx)) > 3 || id > 0x7FF, n = 0;
        m[n++] = ext ? EXTENDED_CAN : STANDARD_CAN;
        if (ext) { m[n++] = id >> 24; m[n++] = id >> 16; }
        m[n++] = id >> 8; m[n++] = id;
        for (const char *p = hex ? hex + 1 : ""; p[0] && p[1] && n < 16; p += 2) {
            char byte[3] = {p[0], p[1], 0};
            m[n++] = (U8)strtoul(byte, NULL, 16);
        }
        rc = pSend(cid, m, (short)n, 0, 0);
        if (rc) show_error("RP1210_SendMessage", rc); else printf("sent %s\n", tx);
    }

    time_t end = time(NULL) + seconds;
    static U8 buf[2048];
    int count = 0;
    U8 to[2] = {100, 1};                         /* block up to 100 ms per read */
    pCommand(RP1210_Set_BlockTimeout, cid, to, 2);
    while (time(NULL) < end) {
        short n = pRead(cid, buf, sizeof buf, BLOCKING_IO);
        if (n < 0) { show_error("RP1210_ReadMessage", n); break; }
        if (n == 0) continue;
        count++;
        unsigned ts = (unsigned)buf[0] << 24 | buf[1] << 16 | buf[2] << 8 | buf[3];
        if (j1939) {
            int e = tx ? 1 : 0, o = 4 + e;
            unsigned pgn = buf[o] | buf[o + 1] << 8 | (unsigned)buf[o + 2] << 16;
            printf("%10u  %sPGN %05X  SA %02X  DA %02X  [%d] ", ts, e && buf[4] ? "echo " : "", pgn, buf[o + 4], buf[o + 5],
                   n - o - 6);
            for (int i = o + 6; i < n && i < o + 6 + 32; i++) printf(" %02X", buf[i]);
            printf("%s\n", n - o - 6 > 32 ? " ..." : "");
            if (count >= 20 && !tx && claim < 0) break;
            continue;
        }
        int echo = tx ? 1 : 0, ext = buf[4 + echo] == EXTENDED_CAN, idlen = ext ? 4 : 2, o = 5 + echo;
        unsigned long id = 0;
        for (int i = 0; i < idlen; i++) id = id << 8 | buf[o + i];
        printf("%10u  %s%0*lX  [%d] ", ts, echo && buf[4] ? "echo " : "", ext ? 8 : 3, id, n - o - idlen);
        for (int i = o + idlen; i < n; i++) printf(" %02X", buf[i]);
        printf("\n");
        if (count >= 20 && !tx) break;
    }
    printf("%d %s\n", count, j1939 ? "messages" : "frames");
    rc = pDisconnect(cid);
    if (rc) show_error("RP1210_ClientDisconnect", rc);
    dlclose(h);
    return 0;
}
