# Telemetry

`{RESV_LOG_DIR}/delaybuf.log` (self-rotates at 10 MB, keeps one `.1`; checked at stream start and every ~512 log lines while running). One stats line every 15s per active stream — also while the reservoir is empty (6.4.0; before, an outage that drained it went silent) — plus lifecycle events.

## Stats line

```
2026-06-14T10:03:33+0200 [44828a7580cd99fcb36245c327889c47f34b457f] cushion=27s(pcr) buf=15.5MB out=4.66Mbps in=4.96Mbps crate=4.80Mbps in_total=1843MB reconnects=0 ccerr=0 pcrrej=0 disc=0 sync=0 pcr_back=0 vholes=0% aholes=0% dry=0.0s maxgap=0.2s
```

The value in brackets is `STREAM_ID`. Normally it is the URL's final path segment. For an p2p gateway URL such as `/ace/getstream?id=44828a…`, the path segment `getstream` is generic, so reservoarr instead uses the validated 40-character hexadecimal `id` hash. Query parameters from other URLs are never copied into the log tag.

| Field | Meaning |
|---|---|
| `cushion=Ns(pcr)` | Seconds of media buffered ahead of the player. `(pcr)` = measured off the PCR clock (good); `(byte)` = fallback while PCR is unlocked. |
| `buf=…MB` | Reservoir size in bytes. |
| `out=…Mbps` | Output byte rate to ffmpeg. |
| `in=…Mbps` | Byte rate ingested from upstream. It is also the pacing reference while PCR is unlocked, so duplicate bytes dropped by `RESV_REPLAY_SKIP` or `RESV_REWIND_SKIP` are not counted. |
| `crate=…Mbps` | PCR-derived content rate: the bytes per second of content over the last ~90s of content. The pacer charges each slice its byte-rate time at this rate and trues it up to the content time it carries at every PCR (6.6.0; before, it paced on this rate alone). A steady slide over 90s with `vholes=0%` is the channel's own bitrate changing, not the feed slowing down. |
| `in_total=…MB` | Lifetime bytes ingested. Bytes dropped by either replay-skip gate, and the partial packets dropped at a connection seam, are not counted. |
| `reconnects=N` | Upstream reconnects this session. |
| `ccerr/pcrrej/disc/sync` | TS continuity-counter errors / rejected PCR samples (garbage timestamps) / spec-legal discontinuities / sync losses. Healthy = flat zero. |
| `pcr_back=N` | Backward PCR jumps > 0.5s without `discontinuity_indicator` (possible in-connection overlap signal; N counts PCR regressions, not seconds of video). Each event also emits a `pcr backward jump: -Xs (last=… cur=…)` log line. A backward PCR carrying that flag increments `disc` instead; the in-connection gate deliberately ignores flagged jumps. With `RESV_REWIND_SKIP=1`, a successfully filtered unflagged overlap never reaches this parser and does not increment `pcr_back`. Healthy = both flat. |
| `vholes=N%` `aholes=N%` | Share of the window's content that the video, and the sound, is missing: for each the gaps longer than 0.5s between consecutive timestamps (DTS for video when present, else PTS), over the span those timestamps cover since the previous line. The PIDs come from the PAT and PMT (audio: MPEG audio, AAC, AC-3, E-AC-3, or private data with an AC-3, E-AC-3 or AAC descriptor). A track that sends nothing in the window while the other one covers at least 5s of content reads `100`; a shorter sliver, as around a reconnect, does not count. The PAT and PMT are put back together when a section spans packets, sections not yet current are ignored, and a track that a complete PMT no longer lists is dropped; a PES header split over two packets is read whole. A reconnect seam, a discontinuity flag (on the PCR PID or either track, it excuses the next timestamp of both tracks) and a jump of 10s or more are not counted. A source that arrives at full rate but drops whole segments shows up here and nowhere else: `in` matches `crate` because the PCR jumps with the content. Measured on the input, so `RESV_AUDIO_FILL_GAPS` does not hide it. Healthy = flat zero; `0` also while a track has no timestamps yet. |
| `dry=…s` | 6.7.0: how long the reservoir sat empty in this window, with the release having nothing to send. Only spells of at least 0.5s and over twice one read's time at the channel's bitrate count (see `maxgap`), since a channel with no cushion is empty between two reads however healthy it is. Healthy = `0.0s`. |
| `maxgap=…s` | 6.7.0: the longest wait between two upstream reads in this window. A wait still going is reported at its length so far, so one long gap shows in several lines, growing. Reconnects fall inside it. Each read returns once it has 94KB, so the healthy value is about one read's time: 0.2s at 4 Mbps, 0.75s at 1 Mbps. |

To place a freeze the player showed: find its time on the same stream. `dry` or `maxgap` above their healthy values in that window means delivery from upstream; both flat means the release or something downstream. The 15s `out`, `in` and `crate` averages cannot show a sub-second hole.

## Lifecycle events

Same file, free-form lines:

| Event | When |
|---|---|
| `upstream connected edge=<host>` | Each successful upstream HTTP connect. Includes the CDN edge `host[:port]` so you can correlate problems with a specific edge; any `user:password@` in the URL is left out (6.4.0). |
| `upstream EOF` | Upstream closed the connection cleanly. Not logged when a forced reconnect cut the connection. |
| `upstream connection ended: dropped AB before its first TS packet and BB of an unfinished last packet` | 6.4.0: the connection started (A) or ended (B) mid-packet. Those bytes are kept out of the reservoir, so the writes to ffmpeg stay on the 188-byte grid across the seam. File only. Seen on every reconnect means the edge cuts connections mid-packet; harmless either way. |
| `upstream connection: no TS sync in its first NKB; passing it on unaligned` | The connection's first chunk holds no MPEG-TS at all; it goes to ffmpeg as before 6.4.0, padded with `0xFF` to the next packet boundary when the connection ends, and ffmpeg's own error follows. Set `RESV_REJECT_MP4=1` if it is a provider's MP4 clip. |
| `upstream error <type>: <msg>; retry in Ns` | Upstream read/connect failed; exponential backoff active. |
| `upstream down and reservoir dry (no data Ns); exiting so Dispatcharr can retry or fail over` | Everything this process had was released and nothing has arrived for `RESV_DRY_EXIT_S`. Each dry process exits, including retries of the same URL. Dispatcharr counts each attempt and switches after its configured retry limit. `stream wrapper exit (ffmpeg rc=N)` below reports the internal ffmpeg process, not this wrapper's exit code. |
| `output timestamps start on the wall clock (offset Xs)` | 6.7.0, once per process with no `RESV_TS_CHANNEL`: `RESV_TS_WALLCLOCK` is on, and this is the offset handed to ffmpeg. |
| `source audio track priority is 1,5,6; starting with track 1` | `RESV_AUDIO_TRACK` is a startup priority list. Automatic startup selection is restricted to those entries and that order. |
| `startup audio probe: priority track 5 is absent; ignoring` | The PMT contains fewer audio tracks than that priority index. The absent entry is skipped; other listed tracks are still tested. |
| `startup audio probe: track N has X audio timestamp discontinuities (threshold Y)` | `RESV_AUDIO_START_ERRORS=Y`: result for one permitted track on the non-consuming startup sample. A following `selected track N` line identifies the first healthy choice; `all … permitted tracks … falling back` means every choice reached the threshold. |
| `upstream stalled (no data Ns) - reconnecting, buffer kept` | #4 watchdog: no byte has arrived from upstream for `RESV_STALL_S`; reconnect WITHOUT flushing. Since 6.4.0 a silent connection is cut at once; before, the reconnect waited for the 30s socket timeout. A connect that hangs before the first byte still waits out urlopen's 30s. Bytes held or dropped by either replay-skip gate count as arriving, so a slow replay never trips it; a full reservoir (`RESV_MAX_BYTES`, reading paused on purpose) is not a stall. |
| `corrupt-loop detected in stream (dts=N x3) - forcing upstream reconnect + buffer flush` | ffmpeg-stderr-side detector: same `dts` reported 3× in 120s. |
| `TS corruption detected (...)` | #5 ingest-side detector, ARMED (`RESV_TS_RECONNECT=1`). |
| `would-fire: TS corruption detected (...)` | #5 ingest-side detector, log-only (`RESV_TS_RECONNECT=0` — default). |
| `decode monitor on (log-only)` | `RESV_DECODE_MONITOR=1`: the analyzer ffmpeg started for this tune. File only. `decode monitor: analyzer did not start (...); off for this tune` if it could not. |
| `would-fire: decoded picture corruption (N bursts in Xs; last: <decoder line>; reconnects=N ccerr=N sync=N); RESV_DECODE_MONITOR is log-only` | `RESV_DECODE_MONITOR=1`: the decoded copy of the released video hit 3 error bursts within 60s. The counts are the totals for the tune, as on the stats line. A reconnect seam or a flush breaks the decode too: `reconnects`/`ccerr`/`sync` that moved since the previous stats line point there; all flat with `in` at full rate means the damage is inside the picture, not in the TS. File only. |
| `decode monitor: N decoder error lines this window` | `RESV_DECODE_MONITOR=1`: right after a stats line whose window had any, the raw count of decoder error lines, including the ones the would-fire rule ignores (tune-in grace, after a drop). The evidence to check a threshold against. File only. |
| `decode monitor: analyzer exited on its own (rc=N; last: <line>); off for this tune` | `RESV_DECODE_MONITOR=1`: the analyzer ffmpeg ended mid-tune, e.g. `Stream map '0:v:0' matches no streams` on a channel with no video. The copy stops; the stream is not affected. File only. |
| `decode monitor: errors=N would-fire=N dropped=N` | `RESV_DECODE_MONITOR=1`, on exit: decoder error lines counted, would-fire lines, and copy chunks dropped because the analyzer fell behind (a steady count means the host is short of CPU for it). Chunks after the analyzer exited are not counted as dropped. File only. |
| `pcr backward jump: -Xs (last=A cur=B)` | Upstream PCR went backward by more than 0.5s; this can indicate overlapping content, but the timestamp alone does not prove it. The corresponding telemetry-line counter is `pcr_back=N`. With `RESV_REPLAY_SKIP=1` a replay after a plain reconnect is dropped before the parser sees it; with `RESV_REWIND_SKIP=1`, a confirmed rewind inside the same connection is likewise dropped before this line. |
| `ts timeline: channel <id> starts at Xs (output offset Ys)` | `RESV_TS_CHANNEL` set: the absolute point the output timeline resumes from, and the 33-bit offset handed to ffmpeg. Consecutive processes of one channel should show X a few seconds past where the previous one ended. |
| `ts timeline: ignored N output PTS more than 30s ahead of the wall clock` | On exit, `RESV_TS_CHANNEL` set: N PES timestamps landed too far ahead of the expected position to be real and were left out of the saved timeline. Occasional ones are corrupt headers; a steady count means the output timeline itself runs ahead. |
| `replay after reconnect: skipped Xs (YMB) already delivered` | `RESV_REPLAY_SKIP=1`: the new connection started X seconds behind where the old one ended; those Y MB were dropped up to the last PCR before the seam, and the stream resumes on the first packet past it. |
| `replay after reconnect: <reason>; passing through` | `RESV_REPLAY_SKIP=1`, but the seam could not be placed, so everything held since the reconnect is released, as with `=0`. `<reason>` is one of `Ns back is beyond RESV_REPLAY_MAX_S`, `discontinuity flag`, `PCR not advancing through the replay`, `lost TS sync`, `no TS sync within the hold limit`, `no PCR within the hold limit`, `replay does not fit in the reservoir`, `reservoir running low`, `connection ended before the seam`. A connection that lands ahead of the seam passes through without a line. |
| `in-connection rewind skip enabled; detailed PCR gate telemetry …` | Startup confirmation that `RESV_REWIND_SKIP=1` reached the process. All subsequent `rewind in connection:` details are written to `delaybuf.log` only. The absence of this line means the gate is off. |
| `rewind in connection: connection armed; awaiting PCR lock; …` | A new HTTP connection reset the gate state; the line lists the eligible raw backward jump, memory limit and player reserve. This also appears on later reconnects. |
| `rewind in connection: PCR lock pid=P first_pcr=X; …` | First PCR of this connection was found. Until this point no regression can be assessed. |
| `rewind_state=watching rewind_input=… rewind_packets=… rewind_pcrs=… rewind_pid=… rewind_last_pcr=… rewind_held=… rewind_events=…` | Appended to the ordinary 15s `cushion=` line while `RESV_REWIND_SKIP=1`, including while input is idle. `rewind_state=holding` means bytes are pending; `cooldown` means the gate is passing through and waiting to rearm. Input, packet and PCR counters restart on each upstream connection; `rewind_events` counts separate gate event messages across the process lifetime. `rewind_held` is MB pending in the gate and is not part of `buf`. No separate periodic rewind log line is emitted. |
| `rewind in connection: PCR jump ignored: raw=X … reason=source flag/beyond 100s gate` | A raw PCR jump was examined but is outside the narrow gate. The line gives both PCR values and the discontinuity flag; those bytes pass through. |
| `rewind in connection: PCR sample rejected: …` / `PCR anchor updated after N rejected samples: …` | A clock step did not meet the gate's accepted progression rule; it is passed through. The first rejection and eventual anchor change are logged, rather than every rejected packet. |
| `rewind in connection: no three-packet TS sync …` / `TS sync lost …` / `TS sync recovered …` | Diagnostic information about input TS alignment and whether a PCR scan could continue. A no-sync read is logged once per run until sync returns. |
| `rewind in connection: holding Xs PCR overlap …` | An eligible unflagged 0.5–100s raw PCR regression began a hold. The line names the PCR PID, previous and current PCR, offset within the read, bytes already forwarded, bytes initially held, current cushion and seam PCR to reach. No skip is confirmed yet. |
| `rewind in connection: TS sync recovered while holding after NB …` | Three packets aligned again within the 376-byte search window. The filter keeps holding while it checks whether PCR progression still reaches the previous seam. |
| `rewind in connection: hold progress …` | About every 1 MiB held, reports incoming and held bytes, bytes scanned, first/latest/seam PCR, seconds still behind the seam and remaining cushion. This is emitted only while an overlap remains unresolved. |
| `rewind in connection: skipped Xs (YMB repeated); kept post-seam tail …` | PCR passed the previous seam. The line records first, seam and resume PCR; bytes dropped, tail bytes examined, bytes forwarded, hold duration and cushion. Only the held prefix before that first post-seam TS packet was discarded. `pcr_back` does not rise for dropped packets. |
| `rewind in connection: PCR overlap passed through without hold: …` | An eligible PCR regression arrived with cushion at or below `RESV_REWIND_MIN_CUSHION_S` (15s by default). The logged minimum is a fixed entry threshold, independent of the overlap length. No bytes are held or dropped. |
| `rewind in connection: <reason>; passing through N held bytes; … filter cooling down` | A hold could not be resolved; all held bytes were ingested. The line includes first/latest/seam PCR, cushion and hold duration. Reasons include low reserve, memory limit, lost sync, non-advancing or missing PCR, source discontinuity and connection end. Normal `pcr backward jump` lines may then appear. |
| `rewind in connection: filter rearmed in same connection …` | After a fail-open, 2s of stable new PCR progression and at least 20s cushion restored filtering without an HTTP reconnect. The recovery read itself passed through. |
| `rewind in connection: flush requested; discarding N pending bytes …` | A flush-requesting reconnect discarded the pending hold along with the reservoir. Zero bytes means there was no active hold. |
| `flushed reservoir after corrupt-loop reconnect` | Confirms the buffer was emptied (poisoned content discarded). Emitted after any flush-requesting reconnect — the corrupt-loop detector or an armed #5 firing. |
| `ffmpeg timestamp discontinuities persisted for Ns … exiting so Dispatcharr can retry or fail over` | The current episode of FFmpeg audio or video timestamp corrections reached `RESV_TS_DISCONTINUITY_EXIT_MIN`. A gap of at least 10s between warnings starts a fresh episode. The exit log includes the last PID and signed correction in seconds. |
| `ffmpeg: <line>` | ffmpeg's stderr, relayed line-by-line (this is what the `grep -v "ffmpeg:"` recipes strip). |
| `stream consumer gone (<Type>); shutting down` | Dispatcharr closed our stdout (viewer stopped the channel); clean exit follows. |
| `prefill done: NMB in Ns, releasing stream to ffmpeg` | Once-per-stream startup line. |
| `starting at the first video keyframe: dropped NMB ahead of it, Ns into the tune` | `RESV_START_AT_KEYFRAME=1`, once per process: the release starts at the first keyframe, behind the last PAT and PMT; N MB that came before it were dropped. |
| `no video keyframe Ns into the tune; releasing from the start` | `RESV_START_AT_KEYFRAME=1`, but no video packet with `random_access_indicator` and an SPS arrived 6s into the tune (or the fetcher ended first): the release starts where the prefill ends, as with the tunable off. |
| `no data before the fetcher gave up (Ns); exiting without ffmpeg` | `RESV_GIVEUP_TRIES` fired before any byte arrived: the process ends here, without the prefill wait and without ffmpeg, so Dispatcharr counts the failed attempt at once. |
| `upstream sent an MP4 file, not a live TS; counted as an attempt without data` | `RESV_REJECT_MP4=1` and the edge answered with an MP4 file: nothing was ingested from this connection. With `RESV_GIVEUP_TRIES` set, `giving up` follows. |
| `upstream sent an HLS playlist, not a live TS; counted as an attempt without data` (or `an HTML page` / `an XML document`) | Always on (6.3.9): the edge answered with something ffmpeg can never play as live TS — typically the stream URL is an `.m3u8` playlist or the edge returned an error page. Nothing was ingested; the backoff keeps growing. With `RESV_GIVEUP_TRIES` set, `giving up` follows. For an HLS playlist the line adds `(reservoarr needs a raw MPEG-TS URL, see README)`. |
| `ffmpeg exited on its own (rc=N); shutting down` | 6.4.0: ffmpeg ended without being asked to (OOM kill, crash, or its output pipe closed under it); the process ends so Dispatcharr can retry or fail over. `rc=-9` is a SIGKILL. Before, with the reservoir empty, nothing noticed and the channel sat on dead air. |
| `stream wrapper exit (ffmpeg rc=N)` | Final line on shutdown. |

## What healthy looks like

After the first ~60s of a stream:

- `cushion=` should reach `~25–30s(pcr)` and hold there, on a CDN that front-loads that much plus the 5s headstart; one that front-loads less leaves it lower (README, "Cushion never reaches the target"). `(byte)` is OK during the first 15s; if it stays `(byte)` for minutes the PCR clock never locked — check `pcrrej`.
- `out=` ≈ `crate=` on average over several minutes while the cushion is at or under the target. Since 6.6.0 `out` follows the content, so on a channel whose bitrate varies a single line can sit well over or under `crate`: over while the bitrate runs above its 90s average, under while it runs below. On a constant-bitrate channel they match within a percent or two. Over several minutes, `out` higher than `crate` means the controller is bleeding the cushion (transient OK after reconnect; sustained = misconfigured), and `out` held a few percent under means the player is fed below realtime to bank cushion, which a client with a small live buffer shows as stutters: ~3% with `RESV_FLOOR=0.97` since 6.5.0, and 3–5% on every release before it while the cushion was under the target after the first 45s (the 0.97 floor plus the pacer's lost oversleep). Releases before 6.6.0 also fed a channel below realtime while its bitrate ran above the average, with `out` matching `crate`: there, a cushion that falls to 0 while `crate` slides over 90s is followed by the player starving when the bitrate comes back.
- `ccerr`, `pcrrej`, `disc`, `sync`, `pcr_back` flat at 0. Any non-zero is a corruption signal worth investigating. `pcr_back` specifically points at CDN overlap-replay (some edges send the same N seconds twice); the player perceives this as a "rewind".
- `reconnects=0` for the first hour or so unless your provider is one of the unreliable ones; an occasional reconnect is fine, a reconnect every few minutes is not.

## Reading the log in production

```bash
# Last 60 lines, ffmpeg noise stripped:
tail -60 /data/scripts/logs/delaybuf.log | grep -v "ffmpeg:"

# Live stats for the active stream:
tail -F /data/scripts/logs/delaybuf.log | grep "cushion="
```

For ops-level smoke-testing through a running Dispatcharr instance, see `tools/smoke_channel.sh`.
