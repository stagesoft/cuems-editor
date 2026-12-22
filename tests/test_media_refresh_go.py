# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""A GO during the media check before a load ends its work (ClickUp 1amfwm7kc5g).

The check runs over a project that is loaded and stopped (D1), so the show
being replaced is still armed while it works. The import's GO watcher asks the
engine for as long as the check works, whatever the engine said first (D3); at
its first ``running`` the program in hand is killed and nothing after it
starts (D2, "Go tiene preferencia total"). A killed program is not a file's
failure: nothing is marked, no row and no sidecar is written after the GO, and
the indexer's ``.tmp`` goes (its old ``.idx`` stays). The report says
``engine_running`` (D6). No answer during the work stops nothing (D7). The work
and the programs it starts run at the lowest priority, in a thread made for
the check (D4).

Real child programs are used where something is killed: a ``sleep`` stands for
``ffprobe`` and a script for ``cuems-videoindexer``.

Plan: cuems-RELATIONS Plans/2026-12-09-editor-media-check-loaded-1amfwm7kc5g.md
(AC3, AC3b, AC4).
"""
import asyncio
import importlib
import os
import subprocess
import sys
import threading
import time
from unittest import mock

import pytest

import cuemseditor.CuemsDBProject as p
import cuemseditor.CuemsMediaRefresh as r
from cuemseditor.CuemsDBMedia import (PROBE_FAILED, MediaProbe, run_video_indexer,
                                      video_index_path)
from cuemsutils.tools import media_sidecars as ms

import test_media_refresh as t                     # noqa: E402  (tests/ is on sys.path)
from test_loop_period_sidecar import _fake_period  # noqa: E402

#: How long a child program would run if nothing killed it.
NEVER_KILLED_S = 20


@pytest.fixture(autouse=True)
def _fresh_marks():
    p.reset_refresh_marks()
    r.reset_refresh_state()
    yield
    p.reset_refresh_marks()
    r.reset_refresh_state()


@pytest.fixture
def fast_watch(monkeypatch):
    """The shared GO watcher (D5), asking every 50 ms instead of every second."""
    gw = importlib.import_module('cuemseditor.CuemsGoWatch')
    monkeypatch.setattr(gw, 'WATCH_S', 0.05)
    return gw


class Engine:
    """The engine's word as the check reads it. ``go()`` makes it say
    ``running`` (from any thread); an answer of ``running`` can be delayed, and
    every answer after the first can be none at all."""

    def __init__(self, word='none', delay_running=0.0, silent_after_first=False):
        self.word = word
        self.delay = delay_running
        self.silent = silent_after_first
        self.calls = 0
        self.went_at = None
        self.answered_running = []
        self.trigger = None

    def go(self):
        if self.went_at is None:
            self.went_at = time.monotonic()
        self.word = 'running'

    async def status(self):
        self.calls += 1
        if self.trigger is not None and self.trigger():
            self.go()
        if self.silent and self.calls > 1:
            return None
        word = self.word
        if word == 'running':
            if self.delay:
                await asyncio.sleep(self.delay)
            self.answered_running.append(time.monotonic())
        return word


def _child(seconds=60):
    """A program of the calling thread, as ``ffprobe`` is: ``(returncode, when it ended)``."""
    try:
        rc = subprocess.run(['sleep', str(seconds)], timeout=NEVER_KILLED_S).returncode
    except subprocess.TimeoutExpired:
        rc = 'not killed'
    return rc, time.monotonic()


def _until(condition, timeout):
    end = time.monotonic() + timeout
    while not condition() and time.monotonic() < end:
        time.sleep(0.02)
    return condition()


def _alive(pid):
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[0] != 'Z'
    except FileNotFoundError:
        return False


def _priority_of(tid):
    io = subprocess.run(['ionice', '-p', str(tid)], capture_output=True, text=True).stdout.strip()
    return os.getpriority(os.PRIO_PROCESS, tid), io


def _check(library, engine):
    return asyncio.run(t.call_refresh(t._mgr(library), t._uuid(library), engine.status))


def _killed_probe():
    return MediaProbe(duration_state=PROBE_FAILED, picture_state=PROBE_FAILED)


def _needs_a_period(library, name='take.wav'):
    """A library in line with its project but for one audio file with no loop period."""
    t._in_line(library)
    t._add_row(library, name, 'AUDIO', duration=t.tc(10.0), file_size=10)
    t._set_xml_media(library, 'file_video.ext', rename=name)
    return t._write(library, name, 10)


def _a_replaced_video(library):
    """``clip.mp4`` replaced by hand (same size): it is measured, then indexed again;
    returns its path and its old ``.idx``."""
    t._in_line(library)
    t._add_row(library, 'clip.mp4', 'MOVIE', duration=t.tc(90.0), file_size=10,
               pixel_width=1920, pixel_height=1080)
    t._set_xml_media(library, 'file_video.ext', rename='clip.mp4')
    clip = t._write(library, 'clip.mp4', 10)
    old_idx = t._valid_idx(clip)
    t._write(library, 'clip.mp4', 10, fill=b'z')
    os.utime(clip, (5, 5))
    return clip, old_idx


def _slow_indexer(tmp_path, monkeypatch):
    """A ``cuems-videoindexer`` that writes ``<idx>.tmp`` as the real one does
    (``VideoFileInput.cpp``: temp file, then rename), then takes a minute; it
    leaves its pid and its niceness next to the library."""
    bindir = tmp_path / 'bin'
    bindir.mkdir(exist_ok=True)
    script = bindir / 'cuems-videoindexer'
    script.write_text(f'''#!{sys.executable}
import os, sys, time
path = sys.argv[1]
d = os.path.join(os.path.dirname(path), 'indexes')
os.makedirs(d, exist_ok=True)
open({str(tmp_path / 'indexer.pid')!r}, 'w').write(str(os.getpid()))
open({str(tmp_path / 'indexer.nice')!r}, 'w').write(str(os.nice(0)))
with open(os.path.join(d, os.path.basename(path) + '.idx.tmp'), 'wb') as f:
    f.write(b'partial')
time.sleep(60)
os.replace(os.path.join(d, os.path.basename(path) + '.idx.tmp'),
           os.path.join(d, os.path.basename(path) + '.idx'))
''')
    script.chmod(0o755)
    monkeypatch.setenv('PATH', f'{bindir}{os.pathsep}{os.environ.get("PATH", "")}')
    return tmp_path / 'indexer.pid', tmp_path / 'indexer.nice'


# ---------------------------------------------------------------------------
# AC3: a GO while a program works
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('first', ['none', 'loaded'])
def test_a_go_kills_the_probe_in_hand_marks_nothing_and_probes_nothing_else(
        library, fast_watch, first):
    t._in_line(library)
    t._write(library, 'file_video.ext', 11)                  # both files replaced by hand
    t._write(library, 'file.ext', 21)
    engine = Engine(first)
    probed, ended = [], []

    def probe(path, timeout=None):
        probed.append(os.path.basename(path))
        engine.go()                                          # the GO, with ffprobe in hand
        ended.append(_child())
        return _killed_probe()

    started = time.monotonic()
    with mock.patch.object(p, 'probe_media', probe):
        report = _check(library, engine)
    assert len(probed) == 1, probed
    rc, end = ended[0]
    assert rc == -9, rc
    assert end - engine.answered_running[0] < 1.0
    assert time.monotonic() - started < NEVER_KILLED_S
    assert not p._FAILED_MARKS, p._FAILED_MARKS
    assert t._row(library, 'file_video.ext').file_size == 10
    assert t._row(library, 'file.ext').file_size == 20
    mr = report['media_report']
    assert (mr['complete'], mr['reason']) == (False, 'engine_running')
    assert report['show_running'] is True


def test_a_probe_that_ends_as_the_go_comes_writes_nothing(library, fast_watch):
    t._in_line(library)
    t._write(library, 'file_video.ext', 11)
    engine = Engine('loaded')

    def probe(path, timeout=None):
        engine.go()
        assert _until(lambda: engine.answered_running, 5)
        time.sleep(0.2)                                      # the watcher has seen it
        return t.probe(120.0, (1280, 720))

    with mock.patch.object(p, 'probe_media', probe):
        report = _check(library, engine)
    row = t._row(library, 'file_video.ext')
    assert (row.file_size, row.duration) == (10, t.tc(90.0))
    assert not p._FAILED_MARKS and not p._VERIFIED_MARKS
    assert report['media_report']['reason'] == 'engine_running'


def test_a_go_kills_the_loop_periods_ffprobe_and_marks_nothing(library, fast_watch):
    path = _needs_a_period(library)
    engine = Engine('loaded')
    ended = []

    def period(media_path, budget_s=None):
        engine.go()
        rc, end = _child()
        ended.append((rc, end))
        raise ms.PeriodError(f'ffprobe failed (rc={rc})')    # what a killed ffprobe gives

    with mock.patch.object(ms, 'loop_period', side_effect=period):
        report = _check(library, engine)
    assert ended and ended[0][0] == -9, ended
    assert report['period_failed'] == 0
    assert not p._PERIOD_FAILED_MARKS, p._PERIOD_FAILED_MARKS
    assert ms.read_period(path) is None
    assert report['media_report']['reason'] == 'engine_running'


def test_a_period_that_ends_as_the_go_comes_is_not_written(library, fast_watch):
    path = _needs_a_period(library)
    engine = Engine('loaded')

    def period(media_path, budget_s=None):
        engine.go()
        assert _until(lambda: engine.answered_running, 5)
        time.sleep(0.2)
        return _fake_period(media_path)

    with mock.patch.object(ms, 'loop_period', side_effect=period):
        report = _check(library, engine)
    assert ms.read_period(path) is None
    assert report['periods'] == 0
    assert report['media_report']['reason'] == 'engine_running'


def test_a_go_kills_the_indexer_removes_its_tmp_and_keeps_the_old_index(
        library, tmp_path, monkeypatch, fast_watch):
    pid_file, nice_file = _slow_indexer(tmp_path, monkeypatch)
    clip, old_idx = _a_replaced_video(library)
    with open(old_idx, 'rb') as f:
        old = f.read()
    tmp = video_index_path(clip) + '.tmp'
    engine = Engine('loaded')
    engine.trigger = lambda: os.path.exists(tmp)             # the GO, with the indexer in hand
    started = time.monotonic()
    with mock.patch.object(p, 'probe_media', t.FakeProbe({'clip.mp4': t.probe(90.0, (1920, 1080))})), \
            mock.patch.object(ms, 'loop_period') as period:
        report = _check(library, engine)
    assert time.monotonic() - started < NEVER_KILLED_S
    pid = int(pid_file.read_text())
    assert not _alive(pid)
    assert not os.path.exists(tmp)
    with open(old_idx, 'rb') as f:
        assert f.read() == old
    assert (report['indexed'], report['index_failed']) == (0, 0)
    assert not p._INDEX_FAILED_MARKS, p._INDEX_FAILED_MARKS
    period.assert_not_called()                               # nothing starts after the GO
    assert report['media_report']['reason'] == 'engine_running'
    assert int(nice_file.read_text()) == 19                  # D4: the indexer at the lowest priority


# ---------------------------------------------------------------------------
# AC3b: the cut follows the engine's answer, not the question
# ---------------------------------------------------------------------------

def test_the_cut_follows_the_engines_answer_not_the_question(library, fast_watch):
    t._in_line(library)
    t._write(library, 'file_video.ext', 11)
    engine = Engine('none', delay_running=2.0)
    ended = []

    def probe(path, timeout=None):
        engine.go()
        ended.append(_child())
        return _killed_probe()

    with mock.patch.object(p, 'probe_media', probe):
        _check(library, engine)
    rc, end = ended[0]
    assert rc == -9, rc
    answered = engine.answered_running[0]
    assert end >= answered - 0.05                            # nothing killed before the answer
    assert end - engine.went_at >= 1.5                       # the slow question was waited for
    assert end - answered < 1.0


# ---------------------------------------------------------------------------
# AC4: no answer during the work stops nothing (D7)
# ---------------------------------------------------------------------------

def test_no_answer_during_the_work_stops_nothing(library, fast_watch):
    t._in_line(library)
    t._write(library, 'file_video.ext', 11)
    engine = Engine('loaded', silent_after_first=True)
    ran = []

    def probe(path, timeout=None):
        rc, _ = _child(0.6)
        ran.append(rc)
        return t.probe(120.0, (1280, 720))

    with mock.patch.object(p, 'probe_media', probe), \
            mock.patch.object(r.Logger, 'warning') as warning, \
            mock.patch.object(r.Logger, 'info') as info:
        report = _check(library, engine)
    assert ran == [0]
    assert engine.calls >= 3                                 # asked while the probe ran
    assert t._row(library, 'file_video.ext').file_size == 11
    assert report['media_report']['complete'] is True
    said = [str(c.args[0]) for c in warning.call_args_list + info.call_args_list]
    assert len([s for s in said if 'answer' in s and 'media check' in s]) == 1, said


# ---------------------------------------------------------------------------
# D4: the lowest priority, in a thread made for the check
# ---------------------------------------------------------------------------

def test_the_checks_work_runs_at_the_lowest_priority_in_its_own_thread(library, fast_watch):
    t._in_line(library)
    t._write(library, 'file_video.ext', 11)
    mine = _priority_of(threading.get_native_id())
    seen = []

    def probe(path, timeout=None):
        child = subprocess.run(['sh', '-c', 'nice; ionice -p $$'], capture_output=True, text=True)
        seen.append((_priority_of(threading.get_native_id()), child.stdout.split('\n')[:2],
                     threading.current_thread()))
        return t.probe(120.0, (1280, 720))

    with mock.patch.object(p, 'probe_media', probe):
        _check(library, Engine('none'))
    assert len(seen) == 1
    own, child, thread = seen[0]
    assert own == (19, 'best-effort: prio 7')
    assert child == ['19', 'best-effort: prio 7']
    assert _priority_of(threading.get_native_id()) == mine
    thread.join(10)
    assert not thread.is_alive()


# ---------------------------------------------------------------------------
# D8: a `running` the check has read is never lost (change review, 2026-12-22)
# ---------------------------------------------------------------------------

def test_a_running_answered_after_the_work_ended_still_refuses_the_load(library, fast_watch):
    t._in_line(library)
    t._write(library, 'file_video.ext', 11)
    engine = Engine('loaded', delay_running=0.6)

    def probe(path, timeout=None):
        engine.go()
        asked = engine.calls
        assert _until(lambda: engine.calls > asked, 5)       # the question is out, unanswered
        return t.probe(120.0, (1280, 720))

    with mock.patch.object(p, 'probe_media', probe):
        report = _check(library, engine)
    assert len(engine.answered_running) == 1
    assert t._row(library, 'file_video.ext').file_size == 11  # the work ended before the answer
    assert report['media_report']['complete'] is True
    assert report['show_running'] is True


def test_a_failed_report_does_not_lose_the_running_show(library):
    t._in_line(library)
    t._write(library, 'file_video.ext', 11)
    with mock.patch.object(p.CuemsDBProject, 'media_report', side_effect=OSError('unreadable')):
        report = _check(library, Engine('running'))
    assert report is not None
    assert (report['show_running'], report['media_report']) == (True, None)


def test_an_indexer_that_fails_as_the_go_comes_is_not_a_failure(library, tmp_path, monkeypatch):
    clip, old_idx = _a_replaced_video(library)
    bindir = tmp_path / 'failing'
    bindir.mkdir()
    script = bindir / 'cuems-videoindexer'
    script.write_text(f'''#!{sys.executable}
import os, sys
path = sys.argv[1]
open(os.path.join(os.path.dirname(path), 'indexes', os.path.basename(path) + '.idx.tmp'), 'wb').close()
sys.exit(1)
''')
    script.chmod(0o755)
    monkeypatch.setenv('PATH', f'{bindir}{os.pathsep}{os.environ.get("PATH", "")}')
    tmp = video_index_path(clip) + '.tmp'
    real_wait = asyncio.wait
    left = []

    async def run():
        stop = asyncio.Event()

        async def both_end(tasks, timeout=None, return_when=None):
            """The indexer's end and the GO, both before the coroutine resumes."""
            await asyncio.sleep(0)
            while not os.path.exists(tmp):
                await asyncio.sleep(0.01)
            left.append(tmp)
            stop.set()
            return await real_wait(tasks, timeout=10, return_when=asyncio.ALL_COMPLETED)

        monkeypatch.setattr(asyncio, 'wait', both_end)
        try:
            return await run_video_indexer(clip, stop=stop)
        finally:
            monkeypatch.setattr(asyncio, 'wait', real_wait)

    assert asyncio.run(run()) is None                        # neither a success nor a failure
    assert left and not os.path.exists(tmp)
    assert os.path.exists(old_idx)
