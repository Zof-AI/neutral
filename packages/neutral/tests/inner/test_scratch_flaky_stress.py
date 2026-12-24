"""Scratch only: the flaky process tests, many times, with every core busy."""
import os, signal, subprocess, sys, time

import psutil
import pytest

from tests.inner import test_codex_policy_gate as gate
from tests.inner import test_liveness_exec as live
from tests.inner.test_codex_policy_gate import codex  # noqa: F401
from tests.runtime.harnesses.test_process_manager import (  # noqa: F401
    register_test_harness, short_tmp_parent,
    test_runner_subprocess_exits_when_spawning_parent_exits as parent_exits,
)

SESSIONS = []


@pytest.fixture(scope="module", autouse=True)
def burners():
    procs = [subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(4 * os.cpu_count())]
    time.sleep(1)
    print("STRESS load", os.getloadavg(), "cpus", os.cpu_count())
    yield
    for p in procs:
        p.kill()
        p.wait()


@pytest.mark.parametrize("n", range(150))
async def test_codex(codex, n):  # noqa: F811
    seen = {}
    real = gate._stopped

    async def stopped(c):
        s = gate._session(c)
        try:
            await real(c)
        except TimeoutError:
            print("STRESS codex timeout: exit", s._proc.returncode, "unchecked_stop", s.unchecked_stop,
                  "stderr", s._recent_stderr[-2:])
            raise

    gate._stopped = stopped
    try:
        await gate.test_a_command_between_turns_stops_codex_and_the_next_turn_says_so(codex)
    finally:
        gate._stopped = real


def check(fn):
    pids = []
    real = live._run_exec

    def run(*a, **k):
        p = real(*a, **k)
        pids.append(p.pid)
        return p

    live._run_exec = run
    start = time.monotonic()
    try:
        fn()
        print(f"STRESS ok {fn.__name__} {time.monotonic() - start:.1f}s")
    except AssertionError:
        for p in psutil.process_iter():
            try:
                if os.getpgid(p.pid) == pids[-1]:
                    print("STRESS left in group:", p.status(), "child of this pytest:", p.ppid() == os.getpid())
            except (OSError, psutil.Error):
                pass
        raise
    finally:
        live._run_exec = real


LIVE = [live.test_main_reaps_descendants_the_worker_left_behind,
        live.test_main_tears_the_group_down_when_the_liveness_pipe_closes]


@pytest.mark.parametrize("n", range(25))
@pytest.mark.parametrize("fn", LIVE, ids=["reaps", "pipe"])
def test_live_a_before_subreaper(fn, n):
    check(fn)


async def test_live_b_before_subreaper(short_tmp_parent, register_test_harness):  # noqa: F811
    await parent_exits(short_tmp_parent, register_test_harness)


def test_live_c_a_host_test_runs_here():
    from zof_neutral.host.connect import _install_child_subreaper
    assert _install_child_subreaper()


@pytest.mark.parametrize("n", range(5))
@pytest.mark.parametrize("fn", LIVE, ids=["reaps", "pipe"])
def test_live_d_after_subreaper(fn, n):
    check(fn)


async def test_live_e_after_subreaper(short_tmp_parent, register_test_harness):  # noqa: F811
    await parent_exits(short_tmp_parent, register_test_harness)
