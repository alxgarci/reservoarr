"""Immediate discard below the connection's highest PCR."""
import time

import pytest

PID = 0x100
PAYLOAD = b"\x47\x01\x01\x10" + b"y" * 184


def packet(pcr, disc=False, pid=PID):
    base = round(pcr * 90000) % (1 << 33)
    clock = bytes([base >> 25 & 255, base >> 17 & 255, base >> 9 & 255,
                   base >> 1 & 255, (base & 1) << 7 | 0x7e, 0])
    return bytes([0x47, pid >> 8, pid & 255, 0x30, 7, 0x90 if disc else 0x10]) + clock + b"x" * 176


def output(stream):
    return b"".join(stream.reservoir.chunks)


def test_disabled_is_byte_exact(resv, stream):
    incoming = packet(100) + packet(95) + PAYLOAD
    stream.upstream.pass_rewind(incoming)
    assert output(stream) == incoming


@pytest.mark.parametrize("packets_per_read", [1, 3, 10])
@pytest.mark.parametrize("older_pcr", [799.9, 795, 200])
def test_discards_immediately_until_pcr_equals_maximum(resv, stream, tmp_path, packets_per_read, older_pcr):
    resv.REWIND_SKIP = True
    normal = packet(799) + PAYLOAD + packet(800)
    older = packet(older_pcr) + PAYLOAD + packet(older_pcr + 0.04) + PAYLOAD
    fresh = packet(800) + PAYLOAD + packet(801)
    size = 188 * packets_per_read
    for part in (normal, older, fresh):
        for i in range(0, len(part), size):
            stream.upstream.pass_rewind(part[i:i + size])
        if part is older:
            assert output(stream) == normal
            assert stream.upstream.rewind.dropped_total == len(older)
            assert stream.upstream.rewind.pcr_dropped == 2
    assert output(stream) == normal + fresh
    assert stream.upstream.rewind.discard_since is None
    assert stream.upstream.rewind.pcr_dropped == 2
    assert stream.parser.pcr_back == 0
    journal = (tmp_path / "delaybuf.log").read_text()
    assert "discarding PCR overlap" in journal
    assert "PCR caught up at 800.000s" in journal
    assert f"discarded={len(older)}B" in journal


def test_keeps_the_live_prefix_and_suffix_in_one_read(resv, stream):
    resv.REWIND_SKIP = True
    before, after = packet(200) + PAYLOAD, packet(200.1) + PAYLOAD
    # The unrelated PCR PID must not break the discard run.
    repeat = packet(195) + packet(500, pid=PID + 1) + PAYLOAD
    stream.upstream.pass_rewind(before + repeat + after)
    assert output(stream) == before + after
    assert stream.upstream.rewind.pcr_dropped == 1


def test_source_discontinuity_resets_maximum(resv, stream):
    resv.REWIND_SKIP = True
    normal = packet(140) + PAYLOAD
    flagged = packet(1, disc=True) + PAYLOAD + packet(2)
    stream.upstream.pass_rewind(normal + packet(120) + PAYLOAD + flagged)
    assert output(stream) == normal + flagged
    assert stream.upstream.rewind.max_pcr == 2


def test_jump_just_over_ten_minutes_ends_an_active_discard(resv, stream, tmp_path):
    resv.REWIND_SKIP = True
    data = packet(800) + packet(795) + PAYLOAD + packet(199.999) + packet(200.079)
    stream.upstream.pass_rewind(data)
    assert output(stream) == packet(800) + packet(800.040) + packet(800.120)
    assert stream.upstream.rewind.dropped_total == 2 * 188
    assert stream.upstream.rewind.pcr_dropped == 1
    assert stream.upstream.rewind.discard_since is None
    journal = (tmp_path / "delaybuf.log").read_text()
    assert "clock reset: back=600.001s exceeds 600s" in journal
    assert "discard ended: clock reset; discarded=376B" in journal


def test_new_connection_preserves_the_discard_count(resv, stream, tmp_path):
    resv.REWIND_SKIP = True
    stream.upstream.pass_rewind(packet(140) + PAYLOAD + packet(120))
    stream.upstream.rewind.finish_discard("connection ended")
    stream.upstream.rewind.on_reconnect()
    stream.parser.on_reconnect()
    stream.upstream.pass_rewind(packet(5) + PAYLOAD + packet(6) + packet(4))
    assert output(stream) == packet(140) + PAYLOAD + packet(5) + PAYLOAD + packet(6)
    level = resv.Pacer(stream.parser, stream.reservoir).measure(0)
    stream.report(level, 0)
    stats = (tmp_path / "delaybuf.log").read_text().splitlines()[-1]
    assert "pcr_back=0" in stats
    assert [field for field in stats.split() if field.startswith("rewind_")] == ["rewind_pcr_dropped=2"]


def test_pcr_wrap_and_replay_across_wrap(resv, stream):
    resv.REWIND_SKIP = True
    before_wrap = packet(resv.TS_WRAP_S - 1)
    after_wrap = packet(1)
    stream.upstream.pass_rewind(before_wrap + after_wrap + before_wrap + PAYLOAD + packet(2))
    assert output(stream) == before_wrap + after_wrap + packet(2)


def test_dry_exit_can_act_when_all_new_arrivals_are_discarded(resv, stream, monkeypatch):
    resv.REWIND_SKIP = True
    resv.DRY_EXIT_S = 5
    stream.upstream.pass_rewind(packet(139) + PAYLOAD + packet(140))
    started = time.monotonic()
    monkeypatch.setattr(resv.time, "monotonic", lambda: started)
    stream.upstream.pass_rewind(packet(1) + PAYLOAD + packet(2))
    assert stream.upstream.rewind.discard_since == started
    monkeypatch.setattr(resv.time, "monotonic", lambda: started + 6)
    stream.upstream.last_arrival = started + 6
    stream.reservoir.flush()
    assert stream.dry_exit_due() == 6
