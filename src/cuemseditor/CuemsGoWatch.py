# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""A GO has total priority: the watcher that ends the editor's own long work when
the engine refuses it (1amfwm7kcjp D19), shared by the project import and the
media check before a load (1amfwm7kc5g D5).

* :func:`watch` asks the engine every :data:`WATCH_S` seconds while the work
  runs; at the first refusal it sets :attr:`Cut.reason` and kills the program
  the work's thread waits for, again every :data:`KILL_S` until the work is
  over. No answer stops nothing.
* :class:`Cut` carries that refusal to the work: :meth:`Cut.check` between
  steps, :meth:`Cut.programs` around a program that may be killed.
* :func:`lowest_priority` is the initializer of the one thread the work runs
  in, and :func:`then_close_db` wraps each piece of work given to it.

Each user passes a *label* that starts its log lines (``import``, ``media
check``).
"""
import asyncio
import contextlib
import os
import signal
import subprocess
import threading

from cuemsutils.log import Logger

from cuemseditor.CuemsDBModel import Media

# Module constants, read at call time (tests patch them).

#: The engine is asked this often for as long as the work runs; once it refuses,
#: the program the work is waiting for is killed, and again every :data:`KILL_S`
#: until the work is over.
WATCH_S = 1
KILL_S = 0.1
#: The work, and the programs it starts, run at the lowest priority: CPU
#: niceness 19, and the last level of the best-effort I/O class (not ``idle``: a
#: starved builder runs into its timeout and leaves a media without its sidecars).
NICE = 19
IONICE = ('-c', '2', '-n', '7')


class Stop(Exception):
    """A refusal: the work stops there."""


def children_of(tid, label):
    """The processes one thread of this process started and has not reaped (Linux)."""
    try:
        with open(f'/proc/self/task/{tid}/children') as f:
            return [int(pid) for pid in f.read().split()]
    except OSError as e:
        Logger.warning(f'{label}: cannot list the programs to stop ({type(e).__name__}: {e})')
        return []


class Cut:
    """The refusal that ends the work as soon as it is seen (a GO has total
    priority), and the two ways to end the work in hand: :meth:`check`, called
    between steps and between pieces, and :meth:`kill_programs`, for the program
    the work's thread is waiting for. Only inside :meth:`programs` is anything
    killed, and only what that thread started: never another upload's builder."""

    def __init__(self, label):
        self.label = label
        self.reason = None
        self._thread = None
        self._lock = threading.Lock()

    def check(self):
        if self.reason is not None:
            raise Stop(self.reason)

    @contextlib.contextmanager
    def programs(self):
        """While inside, what the calling thread starts may be killed. The code
        run inside must call :meth:`check` before it commits: a killed builder
        only logs its failure."""
        with self._lock:
            self._thread = threading.get_native_id()
        try:
            yield
        finally:
            with self._lock:
                self._thread = None

    def kill_programs(self):
        with self._lock:
            if self._thread is None:
                return
            for pid in children_of(self._thread, self.label):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    continue
                Logger.info(f'{self.label}: killed the program {pid}')


def lowest_priority(label):
    """For the calling thread only: Linux keeps the niceness and the I/O
    priority per thread, and what the thread starts inherits both. A thread
    without privileges cannot raise them again, so it must die with its work.
    A failure is logged and the work runs at the usual priority."""
    tid = threading.get_native_id()
    try:
        os.setpriority(os.PRIO_PROCESS, tid, NICE)
        subprocess.run(['ionice', *IONICE, '-p', str(tid)], check=True, capture_output=True,
                       timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        Logger.warning(f'{label}: the priority was not lowered ({type(e).__name__}: {e})')


def then_close_db(work):
    """*work*, then the database connection this thread opened for itself
    (peewee keeps one per thread, and this thread ends with its work)."""
    try:
        return work()
    finally:
        database = Media._meta.database
        if not database.is_closed():
            database.close()


async def watch(ask, refusal, cut, over, label):
    """Asks the engine (*ask*, a coroutine function giving its status or
    ``None``) every :data:`WATCH_S` seconds for as long as the work runs. At the
    first refusal (*refusal(status)* gives its text, or ``None`` when the work
    may go on) it ends the work in hand: the work's thread sees :attr:`Cut.reason`
    at its next check, and the program that thread waits for is killed, again
    every :data:`KILL_S` until the work is over (a registration starts more than
    one). No answer stops nothing here. Ended by *over*, never cancelled in the
    middle of a question."""
    wait = WATCH_S
    while True:
        try:
            await asyncio.wait_for(over.wait(), wait)
            return
        except asyncio.TimeoutError:
            pass
        if cut.reason is None:
            try:
                status = await ask()
            except Exception as e:
                Logger.warning(f'{label}: no answer from the engine ({type(e).__name__}: {e})')
                continue
            if status is None or over.is_set():
                continue
            cut.reason = refusal(status)
            if cut.reason is None:
                continue
            Logger.info(f'{label}: stopping now: {cut.reason}')
            wait = KILL_S
        cut.kill_programs()
