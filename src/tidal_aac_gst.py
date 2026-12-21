"""Stopped-session worker for a single MPEG-4 AAC stream in sealed RAM."""
import fcntl
import json
import os
import resource
import signal
import stat
import sys
from contextlib import nullcontext


def input_shape(current):
    # Debian's Gst override wraps a borrowed Structure in a context manager.
    # Bare introspection returns the Structure itself.
    item = current.get_structure(0)
    with (item if hasattr(item, '__enter__') else nullcontext(item)) as caps:
        rate = caps.get_int('rate')[1]
        channels = caps.get_int('channels')[1]
    # The decoder's native stereo caps must still agree before publication.
    if rate in (22050, 24000):
        rate *= 2
    if rate not in (44100, 48000, 88200, 96000) or channels not in (1, 2):
        raise ValueError()
    return rate


def probe(Gst, src):
    # Preroll the demuxer only. No decoder runs before PCM admission.
    graph = Gst.parse_launch(f'{src} ! fakesink name=metadata')
    try:
        graph.set_state(Gst.State.PAUSED)
        if graph.get_state(5 * Gst.SECOND)[0] != Gst.StateChangeReturn.SUCCESS:
            raise ValueError()
        demux = graph.get_by_name('demux')
        if demux.get_static_pad('audio_1') is not None:
            raise ValueError()
        pad = graph.get_by_name('metadata').get_static_pad('sink')
        rate = input_shape(pad.get_current_caps())
        valid, duration = graph.query_duration(Gst.Format.TIME)
        frames = (Gst.util_uint64_scale_ceil(duration, rate, Gst.SECOND)
                  if valid and 0 < duration < Gst.CLOCK_TIME_NONE else 0)
        tags = pad.get_sticky_event(Gst.EventType.TAG, 0)
        bitrate = tags.parse_tag().get_uint(Gst.TAG_BITRATE)[1] if tags else 0
        print(json.dumps([rate, frames, bitrate]))
    finally:
        graph.set_state(Gst.State.NULL)


def decode(Gst, src, dst, rate, gate, limit):
    if (min(dst, gate) < 3 or not stat.S_ISFIFO(os.fstat(gate).st_mode)
            or not os.readlink(f'/proc/self/fd/{dst}').startswith('/memfd:')
            or os.fstat(dst).st_size or rate not in (44100, 48000, 88200, 96000)
            or not 0 < limit <= 4 << 30 or limit % 8):
        raise ValueError()
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    # A downstream rate filter propagates back to qtdemux, rejecting HE-AAC
    # with a 22.05 kHz core even though FAAD produces 44.1 kHz. Check the
    # actual negotiated rate here before the sealed output can be published.
    caps = 'channels=2,layout=interleaved'
    graph = Gst.parse_launch(
        f'{src} ! faad name=decoder max-errors=0 ! audio/x-raw,format=S16LE,{caps} ! '
        f'audioconvert dithering=none noise-shaping=none ! audio/x-raw,format=S32LE,{caps} ! '
        f'filesink location=/proc/self/fd/{dst}')
    expected = None
    failed = False
    verified = False
    required = Gst.Caps.from_string(f'audio/x-raw,format=S16LE,rate={rate},{caps}')

    def on_output(pad, info):
        nonlocal verified, failed
        try:
            event = info.get_event()
            if event.type == Gst.EventType.CAPS:
                actual = event.parse_caps()
                verified = actual.is_fixed() and actual.is_subset(required)
                if not verified:
                    failed = True
        except Exception:
            failed = True
        return Gst.PadProbeReturn.OK

    def on_segment(pad, info):
        nonlocal expected, failed
        event = info.get_event()
        if event.type == Gst.EventType.SEGMENT:
            try:
                seg = event.parse_segment()
                # FAAD already consumes one AAC-LC priming packet without
                # producing samples. Do not cut those 1024 frames twice.
                if (seg.format == Gst.Format.TIME and seg.start == seg.position
                        and seg.time == seg.base == seg.offset == 0
                        and seg.rate == seg.applied_rate == 1
                        and abs(seg.start * rate - 1024 * Gst.SECOND) <= rate
                        and seg.start < seg.stop < Gst.CLOCK_TIME_NONE):
                    corrected = seg.copy()
                    corrected.start = corrected.position = 0
                    corrected.stop -= seg.start
                    expected = Gst.util_uint64_scale_round(corrected.stop, rate, Gst.SECOND)
                    replacement = Gst.Event.new_segment(corrected)
                    replacement.set_seqnum(event.get_seqnum())
                    failed = not pad.send_event(replacement)
                    return Gst.PadProbeReturn.DROP
            except Exception:
                failed = True
        return Gst.PadProbeReturn.OK

    try:
        decoder = graph.get_by_name('decoder')
        decoder.get_static_pad('src').add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, on_output)
        pad = decoder.get_static_pad('sink')
        pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, on_segment)
        bus = graph.get_bus()
        print('ready', flush=True)
        if os.read(gate, 1) != b'1':
            raise ValueError()
        os.close(gate)
        if graph.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise ValueError()
        timeout = max(120, limit // (8 * rate * 10))
        msg = bus.timed_pop_filtered(timeout * Gst.SECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
        if failed or not verified or not msg or msg.type != Gst.MessageType.EOS:
            raise ValueError()
    finally:
        graph.set_state(Gst.State.NULL)
    # Gst can include one extra frame when clipping at a fractional
    # nanosecond. Never pad a short decode with manufactured silence.
    if expected is not None:
        size = os.fstat(dst).st_size
        if size == (expected + 1) * 8:
            os.ftruncate(dst, expected * 8)
        elif abs(size - expected * 8) > 1024 * 8:
            raise ValueError()


def main():
    src = int(sys.argv[1])
    if (os.geteuid() == 0 or src < 3 or not 0 < os.fstat(src).st_size <= 4 << 30
            or not os.readlink(f'/proc/self/fd/{src}').startswith('/memfd:')
            or fcntl.fcntl(src, fcntl.F_GET_SEALS) & 15 != 15):
        raise ValueError()
    os.nice(10)
    os.environ['GST_REGISTRY_UPDATE'] = 'no'
    import gi
    gi.require_version('Gst', '1.0')
    from gi.repository import Gst
    # Even with updates disabled Gst writes a new registry if absent.
    # Use a read-only view of a provisioned registry or scan in memory.
    registry = os.environ.get('GST_REGISTRY_1_0') or os.environ.get('GST_REGISTRY')
    if not registry and os.environ.get('XDG_CACHE_HOME'):
        registry = os.path.join(os.environ['XDG_CACHE_HOME'], 'gstreamer-1.0',
                                f'registry.{os.uname().machine}.bin')
    try:
        fd = os.open(registry, os.O_RDONLY | os.O_CLOEXEC) if registry else None
    except OSError:
        fd = None
    os.environ['GST_REGISTRY_1_0'] = f'/proc/self/fd/{fd}' if fd is not None else '/proc/self/gst-registry'
    try:
        Gst.init(None)
    finally:
        if fd is not None:
            os.close(fd)
    source = (f'filesrc location=/proc/self/fd/{src} ! qtdemux name=demux ! '
              'audio/mpeg,mpegversion=4,stream-format=raw,framed=true')
    if len(sys.argv) == 2:
        probe(Gst, source)
    elif len(sys.argv) == 7 and sys.argv[5] == '--start-fd':
        decode(Gst, source, int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[6]), int(sys.argv[4]))
    else:
        raise ValueError()


if __name__ == '__main__':
    try:
        main()
    except Exception:
        sys.exit(1)
