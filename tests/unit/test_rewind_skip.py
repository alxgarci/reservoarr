"""PCR-only in-connection rewind gate: byte-exact simulations."""
import pytest

PID = 0x100


def packet(pcr, disc=False):
    base = round(pcr * 90000)
    clock = bytes([base >> 25 & 255, base >> 17 & 255, base >> 9 & 255,
                   base >> 1 & 255, (base & 1) << 7 | 0x7e, 0])
    return bytes([0x47, 1, 0, 0x30, 7, 0x90 if disc else 0x10]) + clock + b"x" * 176


def span(start, end, step=0.1, disc=False):
    count = round((end - start) / step)
    filler = (b"\x47\x01\x00\x10" + b"y" * 184) * 70
    return b"".join(packet(round(start + n * step, 3), disc and n == 0) + filler
                    for n in range(count + 1))


def feed(stream, data, chunk=94000):
    for i in range(0, len(data), chunk):
        stream.upstream.pass_rewind(data[i:i + chunk])


def output(stream):
    return b"".join(stream.reservoir.chunks)


def test_disabled_is_byte_exact(resv, stream, tmp_path):
    resv.REWIND_SKIP = False
    incoming = span(100, 140) + span(120, 145)
    feed(stream, incoming)
    assert output(stream) == incoming
    assert "rewind in connection:" not in (tmp_path / "delaybuf.log").read_text()


@pytest.mark.parametrize("chunk", [94000, 188 * 17])
def test_small_overlap_drops_only_prefix_and_keeps_same_burst_suffix(
        resv, stream, tmp_path, chunk):
    resv.REWIND_SKIP = True
    normal = span(100, 140)
    replay = span(119.2, 145)
    first_new = replay.index(packet(140.1))
    feed(stream, normal, chunk)
    feed(stream, replay, chunk)
    assert output(stream) == normal + replay[first_new:]
    assert stream.parser.pcr_back == 0
    assert stream.upstream.rewind.seam is None
    assert stream.upstream.rewind.seen_bytes == len(normal) + len(replay)
    journal = (tmp_path / "delaybuf.log").read_text()
    assert "holding 20.8s PCR overlap" in journal
    assert "previous_pcr=140.000 current_pcr=119.200" in journal
    assert "hold progress new_input=" in journal
    assert "skipped 20.8s" in journal
    assert "kept post-seam tail" in journal
    assert "resume_pcr=140.100" in journal
    assert "forwarded=" in journal


@pytest.mark.parametrize("overlap_s", [20.1, 100.0])
def test_overlap_uses_fixed_cushion_threshold_instead_of_overlap_length(
        resv, stream, tmp_path, overlap_s):
    resv.REWIND_SKIP = True
    resv.REWIND_MIN_CUSHION_S = 15.0
    stream.upstream.rewind._cushion_s = lambda: 31.7
    normal = span(100, 140)
    replay = span(140 - overlap_s, 142)
    first_new = replay.index(packet(140.1))
    feed(stream, normal)
    feed(stream, replay)
    assert output(stream) == normal + replay[first_new:]
    journal = (tmp_path / "delaybuf.log").read_text()
    assert f"holding {overlap_s:.1f}s PCR overlap" in journal
    assert f"skipped {overlap_s:.1f}s" in journal


@pytest.mark.parametrize("cushion", [14.9, 15.0])
def test_overlap_at_or_below_fixed_cushion_threshold_passes_through(
        resv, stream, tmp_path, cushion):
    resv.REWIND_SKIP = True
    resv.REWIND_MIN_CUSHION_S = 15.0
    stream.upstream.rewind._cushion_s = lambda: cushion
    incoming = span(100, 140) + span(119.9, 142)
    feed(stream, incoming)
    assert output(stream) == incoming
    journal = (tmp_path / "delaybuf.log").read_text()
    assert "minimum_start_cushion=15.0s" in journal


@pytest.mark.parametrize("reset_at", [0, 286.9])
def test_backward_jump_beyond_limit_is_passed_through(resv, stream, tmp_path, reset_at):
    resv.REWIND_SKIP = True
    normal, reset = span(360, 387), span(reset_at, reset_at + 2)
    feed(stream, normal + reset)
    assert output(stream) == normal + reset
    journal = tmp_path / "delaybuf.log"
    assert "reason=beyond 100s gate" in journal.read_text()
    assert "holding" not in journal.read_text()


def test_flagged_discontinuity_is_passed_through(resv, stream, tmp_path):
    resv.REWIND_SKIP = True
    normal, reset = span(100, 140), span(120, 122, disc=True)
    feed(stream, normal + reset)
    assert output(stream) == normal + reset
    journal = tmp_path / "delaybuf.log"
    assert "reason=source flag" in journal.read_text()
    assert "holding" not in journal.read_text()


def test_unresolved_overlap_releases_when_connection_ends(resv, stream, tmp_path):
    resv.REWIND_SKIP = True
    normal, replay = span(100, 140), span(120, 125)
    feed(stream, normal + replay)
    assert stream.upstream.rewind.seam is not None
    feed(stream, stream.upstream.rewind.release_held())
    assert output(stream) == normal + replay
    assert "connection ended before the seam" in (tmp_path / "delaybuf.log").read_text()


def test_short_ts_slip_during_hold_can_recover_across_reads(resv, stream, tmp_path):
    resv.REWIND_SKIP = True
    normal = span(100, 140)
    after_slip = span(130.1, 142)
    first_new = after_slip.index(packet(140.1))
    feed(stream, normal)
    feed(stream, span(120, 130))
    # The first read ends inside the damaged area. The next can establish
    # alignment again and confirm that the original PCR still applies.
    stream.upstream.pass_rewind(b"\x00" * 64 + after_slip[:124])
    assert stream.upstream.rewind.seam == 140
    feed(stream, after_slip[124:])
    assert output(stream) == normal + after_slip[first_new:]
    journal = (tmp_path / "delaybuf.log").read_text()
    assert "TS sync recovered while holding after 64B" in journal
    assert "skipped 20.0s" in journal


@pytest.mark.parametrize("damage, next_pcr, reason", [
    (3 * 188, 130.1, "no bounded resync"),
    (188, 151.0, "PCR stopped advancing through overlap"),
])
def test_uncertain_resync_forwards_the_whole_hold(resv, stream, tmp_path, damage, next_pcr, reason):
    resv.REWIND_SKIP = True
    normal = span(100, 140)
    replay = span(120, 130) + b"\x00" * damage + span(next_pcr, next_pcr + 1)
    feed(stream, normal)
    feed(stream, replay)
    assert output(stream) == normal + replay
    assert reason in (tmp_path / "delaybuf.log").read_text()


def test_unresolved_overlap_fails_open_at_reserve(resv, stream, tmp_path):
    resv.REWIND_SKIP = True
    normal, replay = span(100, 140), span(120, 125)
    feed(stream, normal + replay)
    while stream.reservoir.bytes > len(normal) / 5:
        data, _ = stream.reservoir.take(timeout=0)
        assert data is not None
    feed(stream, span(125.1, 126))
    assert stream.upstream.rewind.bypass
    assert "10s safety reserve" in (tmp_path / "delaybuf.log").read_text()
    assert "filter cooling down; will rearm in this connection" in (tmp_path / "delaybuf.log").read_text()
    stream.upstream.rewind._cushion_s = lambda: 25.0
    feed(stream, span(126.1, 129))
    assert not stream.upstream.rewind.bypass
    assert "filter rearmed in same connection" in (tmp_path / "delaybuf.log").read_text()


def test_rewind_stats_join_periodic_report_without_separate_heartbeat(resv, stream, tmp_path):
    resv.REWIND_SKIP = True
    rewind = stream.upstream.rewind
    rewind.on_reconnect(announce=True)
    feed(stream, span(100, 101))
    feed(stream, span(101.1, 102))
    level = resv.Pacer(stream.parser, stream.reservoir).measure(0)
    stream.report(level, 0)
    lines = (tmp_path / "delaybuf.log").read_text().splitlines()
    assert any("connection armed; awaiting PCR lock" in line for line in lines)
    assert any("PCR lock pid=256 first_pcr=100.000" in line for line in lines)
    stats = [line for line in lines if "cushion=" in line and "maxgap=" in line]
    assert len(stats) == 1
    assert "rewind_state=watching" in stats[0]
    assert "rewind_packets=" in stats[0]
    assert "rewind_held=0.0MB" in stats[0]
    assert "rewind_events=" in stats[0]
    assert not any("rewind in connection: status=" in line for line in lines)
    rewind.bypass = True
    assert "rewind_state=cooldown" in rewind.stats()


def test_fail_open_rearms_on_recovered_cushion_and_new_pcr_progress(resv, stream, tmp_path):
    resv.REWIND_SKIP = True
    normal = span(100, 140)
    feed(stream, normal)
    rewind = stream.upstream.rewind
    rewind._enter_cooldown()
    feed(stream, span(140.1, 145))
    assert not rewind.bypass
    assert rewind.seam is None
    assert "filter rearmed in same connection" in (tmp_path / "delaybuf.log").read_text()
    replay = span(125, 150)
    feed(stream, replay)
    assert "skipped 20.0s" in (tmp_path / "delaybuf.log").read_text()


def test_low_cushion_passes_overlap_without_starting_doomed_hold(resv, stream, tmp_path):
    resv.REWIND_SKIP = True
    feed(stream, span(100, 140))
    stream.upstream.rewind._cushion_s = lambda: 5.0
    replay = span(120, 125)
    feed(stream, replay)
    assert stream.upstream.rewind.seam is None
    assert not stream.upstream.rewind.bypass
    assert "PCR overlap passed through without hold" in (tmp_path / "delaybuf.log").read_text()
