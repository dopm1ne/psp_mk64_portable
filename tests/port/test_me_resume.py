#!/usr/bin/env python3
"""Exercise the production ME suspend/resume and job-wait recovery paths.

Requires Python 3 and a host C compiler (CC, default clang), no PSP SDK.
Extracts verbatim functions from me.c, me_audio.c, mix_jobs.c, and psp_main.c
against a simulated MeShare line and mk64k.prx watch/ME model.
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
    me_share = (ROOT / "src/port/psp/me_share.h").read_text()
    me = (ROOT / "src/port/psp/me.c").read_text()
    me_audio = (ROOT / "src/port/psp/me_audio.c").read_text()
    mix_jobs = (ROOT / "src/port/audio/mix_jobs.c").read_text()
    psp_main = (ROOT / "src/port/psp/psp_main.c").read_text()

    code = r'''
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <assert.h>
typedef uint8_t u8; typedef uint32_t u32; typedef int32_t s32;
#define UNUSED
#define PORT_ME_AUDIO 1
#define PSP_POWER_CB_RESUME_COMPLETE 0x00040000
#define PSP_POWER_CB_RESUMING        0x00020000
#define PSP_POWER_CB_SUSPENDING      0x00010000
#define MIXJ_JOBS 8
#define MIXJ_WORDS 16
typedef struct { uint32_t nwords; uint32_t words[MIXJ_WORDS]; } MixJob;
typedef struct { volatile uint32_t submitted, completed; } MixShared;
''' + me_share + r'''
static MixJob gMixJobs[MIXJ_JOBS];
static MixShared gMixShared;
static struct MeShare sMeShareMem;
static volatile struct MeShare* sMe = &sMeShareMem;
static int sMeAvailable = 1;
static volatile int sSuspending;
static volatile int sResumeHandled;
static u32 sLastLoggedReboot;
static int sUseMe = 1;
static u32 sim_time_us;
static int sim_prx_reboots;
static int sim_prx_alive = 1;
static int sim_me_halted;
static int sim_cpu_execs, sim_me_execs;
static int sim_auto_service_prx = 1;
static u32 sim_prx_latency_us = 10000;
static u32 sim_prx_req_seen_at;
static int sim_prx_pending;
static int sim_log_calls;

static void PORT_LOG(const char* fmt, ...) { (void) fmt; sim_log_calls++; }
static u32 port_time_us(void) { return sim_time_us; }
static void sceKernelDcacheWritebackAll(void) {}
static void me_dcache_wbinv_all(void) {}
static int me_ping(int x);
static int me_mix_run(int unused);
static int port_me_wait(u32 timeout_us);
static void mix_job_execute(const MixJob* job, uint32_t m) {
    (void) job;
    if (m == 0 && !sUseMe) sim_cpu_execs++;
    else sim_me_execs++;
}
static void prx_step(void) {
    if (!sim_prx_alive) return;
    if (sMe->reboot_req != sMe->reboot_done) {
        if (!sim_prx_pending) {
            sim_prx_pending = 1;
            sim_prx_req_seen_at = sim_time_us;
        }
        if (sim_time_us - sim_prx_req_seen_at >= sim_prx_latency_us) {
            u32 req = sMe->reboot_req;
            sMe->start = 0;
            sMe->done = 1;
            sMe->result = 0;
            sMe->init = 1;
            sMe->alive = 0;
            sMe->spins = 0;
            sMe->boot_status = 1;
            sMe->reboot_done = req;
            sim_prx_pending = 0;
            sim_me_halted = 0;
            sim_prx_reboots++;
        }
    }
    if (!sim_me_halted && sMe->init && sMe->start) {
        sMe->start = 0;
        if (sMe->func == (u32)(uintptr_t)me_ping) {
            sMe->result = me_ping((int)sMe->param);
        } else {
            /* Simulated ME executor */
            MixShared* sh = &gMixShared;
            while (sh->completed != sh->submitted) {
                mix_job_execute(&gMixJobs[sh->completed % MIXJ_JOBS], 0x40000000u);
                sh->completed++;
            }
            sMe->result = 1;
        }
        sMe->alive++;
        sMe->done = 1;
    }
}
static int sceKernelDelayThread(unsigned int us) {
    sim_time_us += us;
    if (sim_auto_service_prx) prx_step();
    return 0;
}
'''
    # Rewrite 0x40000000u uncached alias and (u32) func cast for 64-bit host pointer testing.
    me_funcs = "\n".join(function(me, sig) for sig in (
        "static int me_ping(",
        "int port_me_available(",
        "int port_me_done(",
        "int port_me_rebooting(",
        "void port_me_poll_log(",
        "void port_me_park(",
        "int port_me_begin(",
        "int port_me_wait(u32 timeout_us) {",
        "void port_me_disable(",
        "void port_me_on_suspend(",
        "void port_me_on_resume(",
        "int port_me_recover(",
    ))
    me_funcs = me_funcs.replace('__asm__ volatile ("sync");', '')
    me_funcs = me_funcs.replace('(u32) func', '(u32)(uintptr_t) func')
    code += me_funcs + "\n"

    me_audio_funcs = "\n".join(function(me_audio, sig) for sig in (
        "static int me_mix_run(",
        "void port_me_kick(",
        "void port_me_stop(",
    ))
    me_audio_funcs = me_audio_funcs.replace("((uintptr_t) &gMixShared | 0x40000000u)", "(&gMixShared)")
    code += me_audio_funcs + "\n"

    wait_fn = function(mix_jobs, "static void wait_for(")
    wait_fn = wait_fn.replace("SHARED", "(&gMixShared)")
    wait_fn = wait_fn.replace("extern int sceKernelDelayThread(unsigned int us);", "")
    code += wait_fn + "\n"

    code += function(psp_main, "static int power_callback(") + "\n"

    code += r'''
static void reset_sim(void) {
    memset(&sMeShareMem, 0, sizeof(sMeShareMem));
    sMe->done = 1;
    sMe->init = 1;
    sMe->boot_status = 1;
    sMeAvailable = 1;
    sSuspending = 0;
    sResumeHandled = 0;
    sLastLoggedReboot = 0;
    sUseMe = 1;
    memset(&gMixShared, 0, sizeof(gMixShared));
    sim_time_us = 0;
    sim_prx_reboots = 0;
    sim_prx_alive = 1;
    sim_me_halted = 0;
    sim_cpu_execs = 0;
    sim_me_execs = 0;
    sim_auto_service_prx = 1;
    sim_prx_latency_us = 10000;
    sim_prx_pending = 0;
    sim_log_calls = 0;
}

int main(int argc, char** argv) {
    assert(argc == 2);
    const char* tc = argv[1];
    reset_sim();
    if (!strcmp(tc, "normal_resume")) {
        /* In-flight job finishes during SUSPENDING; RESUMING triggers one reboot;
         * RESUME_COMPLETE is deduplicated; pending job executes on rebooted ME. */
        gMixShared.submitted = 1;
        assert(port_me_begin(me_mix_run, 0) == 0);
        power_callback(0, PSP_POWER_CB_SUSPENDING, NULL);
        assert(gMixShared.completed == 1 && sim_me_execs == 1);

        /* Hardware sleep halts ME and leaves a new job queued on wake */
        sim_me_halted = 1;
        gMixShared.submitted = 2;
        power_callback(0, PSP_POWER_CB_RESUMING, NULL);
        assert(sMe->reboot_req == 1);
        /* Main thread cannot start a job while PRX reboot is pending */
        assert(port_me_begin(me_mix_run, 0) == -1);
        /* Duplicate RESUME_COMPLETE for the same wake must not bump reboot_req again */
        power_callback(0, PSP_POWER_CB_RESUME_COMPLETE, NULL);
        assert(sMe->reboot_req == 1);

        wait_for(2);
        assert(sim_prx_reboots == 1);
        assert(sUseMe == 1 && sMeAvailable == 1);
        assert(gMixShared.completed == 2 && sim_me_execs == 2 && sim_cpu_execs == 0);
    } else if (!strcmp(tc, "resume_complete_only")) {
        /* Firmware that emits RESUME_COMPLETE without RESUMING bit */
        sim_me_halted = 1;
        gMixShared.submitted = 1;
        power_callback(0, PSP_POWER_CB_RESUME_COMPLETE, NULL);
        assert(sMe->reboot_req == 1);
        wait_for(1);
        assert(sim_prx_reboots == 1 && sUseMe == 1 && sim_me_execs == 1 && sim_cpu_execs == 0);
    } else if (!strcmp(tc, "multiple_cycles")) {
        /* Three consecutive suspend/resume cycles keep ME online */
        for (int c = 1; c <= 3; c++) {
            sim_me_halted = 1;
            power_callback(0, PSP_POWER_CB_SUSPENDING, NULL);
            power_callback(0, PSP_POWER_CB_RESUMING, NULL);
            power_callback(0, PSP_POWER_CB_RESUME_COMPLETE, NULL);
            gMixShared.submitted = (uint32_t)c;
            wait_for((uint32_t)c);
            assert(sim_prx_reboots == c && sUseMe == 1 && sim_me_execs == c);
        }
    } else if (!strcmp(tc, "missed_callback_recover")) {
        /* No power_callback fires; wait_for hits 250ms and port_me_recover() revives ME */
        sim_me_halted = 1;
        gMixShared.submitted = 1;
        wait_for(1);
        assert(sim_prx_reboots == 1 && sUseMe == 1 && sim_me_execs == 1 && sim_cpu_execs == 0);
    } else if (!strcmp(tc, "dead_prx_fallback")) {
        /* If PRX stops answering, recovery fails cleanly and falls back to CPU mixing */
        sim_me_halted = 1;
        sim_prx_alive = 0;
        gMixShared.submitted = 2;
        wait_for(2);
        assert(sUseMe == 0 && sMeAvailable == 0);
        assert(gMixShared.completed == 2 && sim_cpu_execs == 2);
    } else if (!strcmp(tc, "slow_prx_reboot_budget")) {
        /* PRX takes 480ms to finish reboot; wait_for must still let the ME run the job */
        sim_me_halted = 1;
        sim_prx_latency_us = 480000;
        gMixShared.submitted = 1;
        power_callback(0, PSP_POWER_CB_RESUMING, NULL);
        wait_for(1);
        assert(sim_prx_reboots == 1 && sUseMe == 1 && sim_me_execs == 1 && sim_cpu_execs == 0);
    } else {
        return 2;
    }
    return 0;
}
'''
    return code


class MeResumeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        src = Path(cls.tmp.name) / "harness.c"
        cls.bin = Path(cls.tmp.name) / "harness"
        src.write_text(harness_source())
        cc = os.environ.get("CC", shutil.which("clang") or "gcc")
        subprocess.run([cc, "-Wall", "-Wextra", "-Werror", "-Wno-unused-parameter",
                        "-Wno-unused-function", "-O2", str(src), "-o", str(cls.bin)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_all_cases(self):
        for case in ("normal_resume", "resume_complete_only", "multiple_cycles",
                     "missed_callback_recover", "dead_prx_fallback", "slow_prx_reboot_budget"):
            with self.subTest(case=case):
                subprocess.run([str(self.bin), case], check=True)


if __name__ == "__main__":
    unittest.main()
