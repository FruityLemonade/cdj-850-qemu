# SPDX-License-Identifier: GPL-2.0-or-later
"""CDJ-400 tempo, MASTER TEMPO, CUE, manual loop, BACK and source select,
end to end on a live board (the harness of test_cdj400_controls.py, with a
boot of its own so the stored loops and effects of those tests are not in
the way). The tone stick is the media.

The board runs with CDJ850_DSP_DEBUG=1, whose 500 ms ESAI counters show
how much PCM the DSP56371 takes in for what it plays out. Source select
checks what the firmware does with the USB/DISC keys (docs/cdj400.md,
"Source keys"): USB toggles between the stick and the disc, and DISC is ignored with no
disc mechanism modelled.
"""
import os
import re
import time

import pytest

from test_cdj400_controls import (
    _DIGITS, FLASH, LOOP_ACTIVE, LOOP_OUT, MAIN, PLAY, QEMU, RELOOP, STICK, Deck, _wraps)


@pytest.fixture(scope="module")
def deck(tmp_path_factory):
    if not (QEMU.is_file() and FLASH.is_file() and MAIN.is_file() and STICK.is_file()):
        pytest.skip("qemu-system-m68k, the CDJ-400 firmware or the tone stick is missing")
    old = os.environ.get("CDJ850_DSP_DEBUG")
    os.environ["CDJ850_DSP_DEBUG"] = "1"
    try:
        d = Deck(tmp_path_factory.mktemp("cdj400keys"))
    finally:
        if old is None:
            del os.environ["CDJ850_DSP_DEBUG"]
        else:
            os.environ["CDJ850_DSP_DEBUG"] = old
    deadline = time.monotonic() + 90            # slower on a busy host
    while time.monotonic() < deadline:          # boot, mount, autoplay
        if d.frames and d.last()[105] & 0x10 and d.seconds(d.last()):
            break
        time.sleep(0.5)
    else:
        d.close()
        pytest.fail("the tone stick did not autoplay")
    time.sleep(1)
    yield d
    d.close()

MASTER_TEMPO, TEMPO_RANGE = (0x10, 0x01), (0x10, 0x02)
LOOP_IN, CUE = (0x0E, 0x10), (0x0E, 0x40)
BACK = (0x11, 0x08)
SRC_USB, SRC_DISC = (0x0F, 0x01), (0x0F, 0x02)
ACTIVE_SOURCE, SOURCE_USB = 0x311155E4, 0x311155E8   # 0 disc, 2 USB
CUE_IN_SET = 0x311155F1
DSP_SPEED = 0x31ED4DD4                               # 0x80000 = 1.0x
RANGES = {0xB5: 10, 0xB9: 16, 0xB3: 6}               # tx[102] -> +/- %


def _rd(deck, addr, size="b"):
    """deck.rd, again when a busy host lets the monitor reply time out."""
    for _ in range(3):
        v = deck.rd(addr, size)
        if v is not None:
            return v
    return None


def _slider(deck, word, settle=1.2):
    """w2 the wiper, w3 its centre reference (docs/cdj400.md); below w3 is +."""
    for off, val in ((0x06, 0x80), (0x07, 0x00), (0x04, word >> 8), (0x05, word & 0xFF)):
        deck.send(f"{off:#04x}:{val}:0:lvl")
    time.sleep(settle)


def _tempo(f):
    """The TEMPO readout in %: leading 1 tx[103] 0x80, digits tx[68], tx[67],
    tx[66] (units, tenths, hundredths), sign tx[103] 0x03 '+' / 0x02 '-'."""
    d = [int(_DIGITS[f[i] & 0x7F]) for i in (68, 67, 66)]
    v = 10 * bool(f[103] & 0x80) + d[0] + d[1] / 10 + d[2] / 100
    return -v if f[103] & 0x03 == 0x02 else v


def test_master_tempo(deck):
    """MASTER TEMPO: panel lamp tx[105] 0x80 and the VFD's MT tx[103] 0x08."""
    mt = deck.last()[105] & 0x80
    deck.press(MASTER_TEMPO, ms=300)
    f = deck.last()
    assert f[105] & 0x80 != mt and bool(f[103] & 0x08) == (not mt)
    deck.press(MASTER_TEMPO, ms=300)
    f = deck.last()
    assert f[105] & 0x80 == mt and bool(f[103] & 0x08) == bool(mt)


def test_tempo_range_and_slider_readout(deck):
    """TEMPO RANGE cycles +/-10 -> 16 -> 6 (tx[102]); the slider's ends read
    the range and its midpoint about half of it, in every range."""
    seen = []
    try:
        for _ in range(3):
            rng = RANGES[deck.last()[102]]
            seen.append(rng)
            _slider(deck, 0x0000)
            assert _tempo(deck.last()) == pytest.approx(rng), (rng, deck.last()[66:69])
            _slider(deck, 0xFFFF)
            assert _tempo(deck.last()) == pytest.approx(-rng), rng
            _slider(deck, 0x4000)
            assert _tempo(deck.last()) == pytest.approx(rng / 2, abs=0.25), rng
            deck.press(TEMPO_RANGE, ms=300)
    finally:
        _slider(deck, 0x8000)
    assert sorted(seen) == [6, 10, 16] and RANGES[deck.last()[102]] == seen[0]
    assert _tempo(deck.last()) == 0


def test_slider_sets_dsp_speed(deck):
    """The firmware turns the readout into the DSP speed word (0x80000 = 1x)."""
    try:
        for word in (0x0000, 0xFFFF, 0x4000):
            _slider(deck, word)
            pct = _tempo(deck.last())
            assert _rd(deck, DSP_SPEED, "w") / 0x80000 == pytest.approx(1 + pct / 100, abs=0.002), pct
    finally:
        _slider(deck, 0x8000)
    assert _rd(deck, DSP_SPEED, "w") == 0x80000


def _esai(deck):
    """(PCM words the FPGA has fed the DSP, words the DSP has played)."""
    found = re.findall(r"ESAI RX=(\d+) TX0=(\d+)", deck.log.read_text())
    return tuple(map(int, found[-1])) if found else (0, 0)


@pytest.mark.parametrize("word", [0x0000, 0xFFFF], ids=["plus", "minus"])
def test_slider_changes_playback_rate(deck, word):
    """At tempo t the DSP plays one frame for every 1 + t/100 it takes in.
    These are counts, so a busy host only makes the test slower. With 384
    instructions a slot the varispeed program fell behind at any tempo but
    0 (0.74 at +10 %, 0.61 at -10 %); the board now gives it 512."""
    try:
        _slider(deck, word)
        end = time.monotonic() + 30
        while True:                             # readout, then speed word
            want = 1 + _tempo(deck.last()) / 100
            if want != 1 and abs(_rd(deck, DSP_SPEED, "w") / 0x80000 - want) < 0.003:
                break
            assert time.monotonic() < end, "the speed word did not follow the slider"
            time.sleep(0.5)
        time.sleep(1.0)
        rx0, tx0 = _esai(deck)
        end = time.monotonic() + 90
        while True:
            time.sleep(1.0)
            rx1, tx1 = _esai(deck)
            if tx1 - tx0 >= 100000 or time.monotonic() > end:
                break
        assert tx1 - tx0 >= 20000, "the DSP played almost nothing"
        assert (rx1 - rx0) / (tx1 - tx0) == pytest.approx(want, abs=0.02), (want, rx1 - rx0, tx1 - tx0)
    finally:
        _slider(deck, 0x8000)


def test_manual_loop_in_out(deck):
    """LOOP IN sets the cue point (lights CUE), LOOP OUT closes a loop as
    long as the time between the two presses; RELOOP/EXIT leaves it."""
    assert _rd(deck, LOOP_ACTIVE) == 0
    deck.mid_track()   # TRACK02 is ~20 s, too short to wait for 16 s left
    t_in, at_in = time.monotonic(), deck.seconds(deck.last())
    deck.press(LOOP_IN, settle=0.5)
    try:
        assert _rd(deck, CUE_IN_SET) == 1 and deck.last()[105] & 0x08
        time.sleep(max(0.0, 2.5 - (time.monotonic() - t_in)))
        at_out = deck.seconds(deck.last())
        deck.press(LOOP_OUT, settle=0.3)
        assert _rd(deck, LOOP_ACTIVE) == 1 and deck.last()[104] & 0x04
        # in play time, which falls behind the wall clock on a busy host
        want = at_in - at_out
        wraps = _wraps(deck.times(6.0))
        assert len(wraps) >= 2 and all(abs(w - want) < 0.2 for w in wraps), (want, wraps)
    finally:
        if _rd(deck, LOOP_ACTIVE):
            deck.press(RELOOP)
    assert _rd(deck, LOOP_ACTIVE) == 0

def test_cue_returns_to_the_cue_point(deck):
    """CUE while playing jumps back to the LOOP IN point and waits there;
    PLAY starts from it."""
    deck.mid_track()   # TRACK02 is ~20 s, too short to wait for 16 s left
    cue_at = deck.seconds(deck.last())         # REMAIN counts down: the cue
    deck.press(LOOP_IN, settle=0.3)            # lands up to a press later
    end = time.monotonic() + 20                 # play on 1.5 s past the cue
    while cue_at - (deck.seconds(deck.last()) or cue_at) < 1.5:
        assert time.monotonic() < end, "play did not move on from LOOP IN"
        time.sleep(0.2)
    deck.press(CUE, settle=0.5)
    ts = deck.times(1.5)
    assert ts and max(ts) - min(ts) < 0.05 and 0 <= cue_at - ts[-1] < 0.6, (cue_at, ts)
    deck.press(PLAY, settle=0.3)
    ts = deck.times(2.0)
    assert ts[0] - ts[-1] > 1.5 and 0 <= cue_at - ts[0] < 0.8, (cue_at, ts)


def test_back_shows_the_folder(deck):
    """BACK goes up to the stick's ROOT folder. This blanks the time display,
    so it runs after every test that needs the play position."""
    deck.press(BACK, settle=0.3)
    assert "ROOT" in deck.text()


def _until(cond, secs=20.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.25)
    return False


def test_source_select(deck):
    """USB toggles between the stick and the disc; DISC needs a disc.

    The emulator has no disc mechanism, so DISC (0x0f:0x02) is ignored: the
    key handler FUN_31022fc4 switches only when the disc state 0x31ED59A4[0]
    is 4 or 5. With a stick mounted (0x31115636 = 1), USB (0x0f:0x01) on the
    USB source queues request 6, which parks the USB deck (state 10) and
    selects the disc (source 0); pressed again it queues request 3, back to
    USB. See docs/cdj400.md, "Source keys".
    """
    assert _rd(deck, ACTIVE_SOURCE) == 2 and deck.last()[105] & 0x01
    deck.press(SRC_DISC, ms=300, settle=3.0)
    assert _rd(deck, ACTIVE_SOURCE) == 2, "DISC switched source with no disc"
    try:
        deck.press(SRC_USB, ms=300, settle=0.5)
        assert _until(lambda: _rd(deck, ACTIVE_SOURCE) == 0), "USB did not leave the stick"
        assert _until(lambda: not deck.last()[105] & 0x01), "USB lamp stayed on"
    finally:
        deck.press(SRC_USB, ms=300, settle=0.5)
        back = _until(lambda: _rd(deck, ACTIVE_SOURCE) == 2 and _rd(deck, SOURCE_USB) == 1, 30)
    assert back, "USB did not return to the stick"
    assert _until(lambda: deck.last()[105] & 0x01), "USB lamp did not come back"
