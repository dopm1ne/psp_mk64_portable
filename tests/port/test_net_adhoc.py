#!/usr/bin/env python3
"""Exercise net_adhoc.c init/teardown rollback and retry invariants.

Requires Python 3 and a host C compiler (CC, default clang), no PSP SDK.
Extracts net_adhoc.c functions verbatim and runs them against a strict stateful
PSPSDK net/adhocctl/pdp mock that fails on double-init, double-unload, or leak.
"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_mirror_collision import function

ROOT = Path(__file__).resolve().parents[2]


def harness_source():
    adhoc = (ROOT / "src/port/net/net_adhoc.c").read_text()

    code = r'''
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <assert.h>
typedef uint8_t u8; typedef uint32_t u32;
#define UNUSED
#define NET_ID_LEN 6
#define NET_ROLE_HOST 1
#define PSP_NET_MODULE_COMMON 1
#define PSP_NET_MODULE_ADHOC  2
#define ADHOC_PORT 0x4D4B
#define ADHOC_BUFSIZE 0x2000
#define ADHOC_GROUP "MK64"
static void PORT_LOG(const char* fmt, ...) { (void) fmt; }
struct productStruct { int unknown; char product[9]; char unk[3]; };

/* Strict stateful PSPSDK mock */
static int mock_wlan = 1;
static int mock_mod_common, mock_mod_adhoc;
static int mock_net, mock_adhoc, mock_ctl, mock_ctl_conn, mock_pdp_open;
static int mock_fail_step; /* 1..9 to inject failure at each init stage */
static int mock_ctl_state_poll;

static u32 sceKernelTotalFreeMemSize(void) { return 1500 * 1024; }
static u32 sceKernelMaxFreeMemSize(void) { return 1200 * 1024; }
static void sceKernelDelayThread(int us) { (void) us; }
static int sceWlanGetSwitchState(void) { return mock_wlan; }
static void sceWlanGetEtherAddr(u8* mac) {
    static const u8 addr[6] = { 0x00, 0x11, 0x22, 0x33, 0x44, 0x55 };
    memcpy(mac, addr, 6);
}
static int sceUtilityLoadNetModule(int mod) {
    if (mod == PSP_NET_MODULE_COMMON) {
        if (mock_fail_step == 2) return -1;
        assert(!mock_mod_common);
        mock_mod_common = 1;
        return 0;
    }
    if (mod == PSP_NET_MODULE_ADHOC) {
        if (mock_fail_step == 3) return -2;
        assert(mock_mod_common && !mock_mod_adhoc);
        mock_mod_adhoc = 1;
        return 0;
    }
    assert(0);
    return -1;
}
static int sceUtilityUnloadNetModule(int mod) {
    if (mod == PSP_NET_MODULE_ADHOC) { assert(mock_mod_adhoc); mock_mod_adhoc = 0; return 0; }
    if (mod == PSP_NET_MODULE_COMMON) { assert(mock_mod_common && !mock_mod_adhoc); mock_mod_common = 0; return 0; }
    assert(0);
    return -1;
}
static int sceNetInit(int a, int b, int c, int d, int e) {
    (void)a; (void)b; (void)c; (void)d; (void)e;
    if (mock_fail_step == 4) return -3;
    assert(mock_mod_common && mock_mod_adhoc && !mock_net);
    mock_net = 1;
    return 0;
}
static int sceNetTerm(void) { assert(mock_net && !mock_adhoc); mock_net = 0; return 0; }
static int sceNetAdhocInit(void) {
    if (mock_fail_step == 5) return -4;
    assert(mock_net && !mock_adhoc);
    mock_adhoc = 1;
    return 0;
}
static int sceNetAdhocTerm(void) { assert(mock_adhoc && !mock_ctl && !mock_pdp_open); mock_adhoc = 0; return 0; }
static int sceNetAdhocctlInit(int a, int b, struct productStruct* p) {
    (void)a; (void)b; assert(p != NULL);
    if (mock_fail_step == 6) return -5;
    assert(mock_adhoc && !mock_ctl);
    mock_ctl = 1;
    return 0;
}
static int sceNetAdhocctlTerm(void) { assert(mock_ctl && !mock_ctl_conn); mock_ctl = 0; return 0; }
static int sceNetAdhocctlConnect(const char* g) {
    (void)g;
    if (mock_fail_step == 7) return -6;
    assert(mock_ctl && !mock_ctl_conn);
    mock_ctl_conn = 1;
    mock_ctl_state_poll = 0;
    return 0;
}
static int sceNetAdhocctlDisconnect(void) { assert(mock_ctl_conn); mock_ctl_conn = 0; return 0; }
static int sceNetAdhocctlGetState(int* state) {
    if (!mock_ctl) { *state = -1; return -1; }
    if (mock_fail_step == 8) { *state = 0; return 0; }
    *state = (++mock_ctl_state_poll >= 2) ? 1 : 0;
    return 0;
}
static int sceNetAdhocPdpCreate(u8* mac, int port, int bufsize, int unk) {
    (void)mac; (void)port; (void)bufsize; (void)unk;
    if (mock_fail_step == 9) return -7;
    assert(mock_adhoc && mock_ctl_conn && !mock_pdp_open);
    mock_pdp_open = 1;
    return 42;
}
static int sceNetAdhocPdpDelete(int fd, int unk) { (void)unk; assert(mock_pdp_open && fd == 42); mock_pdp_open = 0; return 0; }
static int sceNetAdhocPdpSend(int fd, u8* dst, int port, void* pkt, unsigned len, int to, int nb) {
    (void)dst; (void)port; (void)pkt; (void)to; (void)nb;
    assert(mock_pdp_open && fd == 42);
    return (int) len;
}
static int sceNetAdhocPdpRecv(int fd, u8* from, unsigned short* port, void* buf, int* len, int to, int nb) {
    (void)buf; (void)to; (void)nb;
    assert(mock_pdp_open && fd == 42);
    memset(from, 0xAA, 6); *port = ADHOC_PORT; *len = 4;
    return 0;
}
static void assert_all_clean(void) {
    assert(!mock_mod_common && !mock_mod_adhoc && !mock_net && !mock_adhoc && !mock_ctl && !mock_ctl_conn && !mock_pdp_open);
}
'''
    decls = adhoc[adhoc.index("static int sPdp = -1;"):adhoc.index("static void log_mem(")]
    code += decls + "\n"
    for sig in (
        "static void log_mem(",
        "static void fail(",
        "static void adhoc_teardown(",
        "int net_transport_init(",
        "void net_transport_term(",
        "const u8* net_transport_local_id(",
        "int net_transport_send(",
        "int net_transport_recv(",
        "const char* net_transport_status(",
        "const char* net_transport_stats(",
    ):
        code += function(adhoc, sig) + "\n"

    code += r'''
int main(void) {
    u8 buf[16], from[6];
    /* 1. Every failure stage rolls back cleanly and allows immediate retry */
    for (int step = 1; step <= 9; step++) {
        mock_wlan = (step == 1) ? 0 : 1;
        mock_fail_step = step;
        assert(net_transport_init(NET_ROLE_HOST, "MK64") == 0);
        assert_all_clean();
        assert(strlen(net_transport_status()) > 0);
        /* Calling term() again (like lobby_cancel from LOBBY_ERROR) must be a safe no-op */
        net_transport_term();
        assert_all_clean();
        /* Send/recv while closed must fail safely without touching invalid PDP handle */
        assert(net_transport_send(buf, 4) < 0);
        assert(net_transport_recv(buf, sizeof(buf), from) == 0);
    }

    /* 2. Recovery after failures: full init, traffic, clean term, then WLAN-off error */
    mock_wlan = 1;
    mock_fail_step = 0;
    assert(net_transport_init(NET_ROLE_HOST, "MK64") == 1);
    assert(net_transport_send(buf, 8) == 8);
    assert(net_transport_recv(buf, sizeof(buf), from) == 4);
    assert(strstr(net_transport_stats(), "tx 1 rx 1") != NULL);
    net_transport_term();
    assert_all_clean();

    /* Second session resets stats and handles WLAN-off -> term() cleanly */
    mock_wlan = 0;
    assert(net_transport_init(NET_ROLE_HOST, "MK64") == 0);
    assert_all_clean();
    net_transport_term();
    assert_all_clean();

    /* Third session succeeds after previous error */
    mock_wlan = 1;
    assert(net_transport_init(NET_ROLE_HOST, "MK64") == 1);
    assert(strstr(net_transport_stats(), "tx 0 rx 0") != NULL);
    net_transport_term();
    assert_all_clean();
    return 0;
}
'''
    return code


class NetAdhocTests(unittest.TestCase):
    def test_init_rollback_and_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "harness.c"
            bin_path = Path(tmp) / "harness"
            src.write_text(harness_source())
            cc = os.environ.get("CC", shutil.which("clang") or "gcc")
            subprocess.run([cc, "-Wall", "-Wextra", "-Werror", "-Wno-unused-parameter",
                            "-O2", str(src), "-o", str(bin_path)], check=True)
            subprocess.run([str(bin_path)], check=True)


if __name__ == "__main__":
    unittest.main()
