"""Opt-in session worker. Only sealed FLAC input and private RAM output."""
import fcntl
import os
import resource
import signal
import stat
import sys


def _guard_movie_end(Gst, graph, frames, rate):
    # qtdemux can round a fractional duration back down to N-1 ticks.
    # Adjust only that exact endpoint, before flacdec clips the last sample.
    end, fraction = divmod(frames * Gst.SECOND, rate)
    clipped = (frames - 1) * Gst.SECOND // rate
    failed = False
    seen = False

    def on_event(pad, info):
        nonlocal seen, failed
        try:
            event = info.get_event()
            if event.type == Gst.EventType.SEGMENT and not seen:
                seen = True
                seg = event.parse_segment()
                if (fraction and seg.format == Gst.Format.TIME and seg.flags == Gst.SegmentFlags.NONE
                        and seg.start == seg.time == seg.position == seg.offset == seg.base == 0
                        and seg.rate == seg.applied_rate == 1 and seg.stop == clipped):
                    corrected = seg.copy()
                    corrected.stop = end + 1
                    replacement = Gst.Event.new_segment(corrected)
                    replacement.set_seqnum(event.get_seqnum())
                    failed = not pad.send_event(replacement)
                    return Gst.PadProbeReturn.DROP
        except Exception:
            failed = True
        return Gst.PadProbeReturn.OK

    pad = graph.get_by_name('decoder').get_static_pad('sink')
    pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, on_event)
    return lambda: failed


def _decode_ranges(src, dst, limit, rate, depth, gate, index):
    """Feed STREAMINFO + mdat ranges directly to libFLAC, without a second copy."""
    import ctypes as c
    import struct

    length = os.fstat(index).st_size
    if (not 42 < length <= 42 + 4096 * 8 or (length - 42) % 8
            or fcntl.fcntl(index, fcntl.F_GET_SEALS) & 15 != 15
            or not os.readlink(f'/proc/self/fd/{index}').startswith('/memfd:')):
        raise ValueError()
    layout = os.pread(index, length, 0)
    header = layout[:42]
    packed = (rate << 44) | (1 << 41) | ((depth - 1) << 36) | (limit // 8)
    if (len(layout) != length or header[:8] != b'fLaC\x80\x00\x00\x22'
            or int.from_bytes(header[18:26], 'big') != packed or not any(header[26:])):
        raise ValueError()
    extent = os.fstat(src).st_size
    end = 0
    ranges = list(struct.iter_unpack('>II', layout[42:]))
    for start, count in ranges:
        if start <= end or not count or start + count > extent:
            raise ValueError()
        end = start + count

    lib = c.CDLL('libFLAC.so.14')
    ptr, integer = c.c_void_p, c.c_int

    def bind(name, result, *args):
        fn = getattr(lib, 'FLAC__stream_decoder_' + name)
        fn.restype, fn.argtypes = result, args
        return fn

    blocksize = bind('get_blocksize', c.c_uint, ptr)
    channels = bind('get_channels', c.c_uint, ptr)
    bits = bind('get_bits_per_sample', c.c_uint, ptr)
    frequency = bind('get_sample_rate', c.c_uint, ptr)
    spans = iter([(index, 0, 42)] + [(src, start, size) for start, size in ranges])
    fd, pos, left = next(spans)
    failed = False
    written = 0
    shift = (32 - depth) // 8

    @c.CFUNCTYPE(integer, ptr, ptr, c.POINTER(c.c_size_t), ptr)
    def read(_, buffer, requested, user):
        nonlocal fd, pos, left, failed
        try:
            if not left:
                span = next(spans, None)
                if span is None:
                    requested[0] = 0
                    return 1  # END_OF_STREAM
                fd, pos, left = span
            count = min(left, requested[0], 65536)
            if not count or os.preadv(fd, [(c.c_ubyte * count).from_address(buffer)], pos) != count:
                raise ValueError()
            pos += count
            left -= count
            requested[0] = count
            return 0
        except Exception:
            failed = True
            return 2  # ABORT

    @c.CFUNCTYPE(integer, ptr, ptr, c.POINTER(ptr), ptr)
    def write(decoder, frame, planes, user):
        nonlocal failed, written
        try:
            n = blocksize(decoder)
            if (failed or not 0 < n <= 65535 or written + n * 8 > limit
                    or channels(decoder) != 2 or bits(decoder) != depth or frequency(decoder) != rate):
                raise ValueError()
            # libFLAC supplies sign-extended planar int32. Interleave in
            # native words and shift the LE byte stream, dropping sign bytes.
            block = memoryview(bytearray(n * 8))
            for channel in (0, 1):
                plane = (c.c_int32 * n).from_address(planes[channel])
                block.cast('i')[channel::2] = memoryview(plane).cast('B').cast('i')
            for byte in range(1, shift + 1):
                block[4 - byte::4] = bytes(2 * n)
            if os.writev(dst, (bytes(shift), block[:-shift])) != n * 8:
                raise ValueError()
            written += n * 8
            return 0
        except Exception:
            failed = True
            return 1

    @c.CFUNCTYPE(None, ptr, integer, ptr)
    def error(*args):
        nonlocal failed
        failed = True

    init = bind('init_stream', integer, ptr, *([ptr] * 9))
    delete = bind('delete', None, ptr)
    decoder = bind('new', ptr)()
    if not decoder:
        raise ValueError()
    try:
        if (not bind('set_md5_checking', integer, ptr, integer)(decoder, 1)
                or init(decoder, read, None, None, None, None, write, None, error, None)):
            raise ValueError()
        print('ready', flush=True)
        if os.read(gate, 1) != b'1':
            return 1
        os.close(gate)
        ok = bind('process_until_end_of_stream', integer, ptr)(decoder)
        match = bind('finish', integer, ptr)(decoder)
        return int(not ok or not match or failed or written != limit or left or next(spans, None) is not None)
    finally:
        delete(decoder)


def decode(src, dst, limit, rate, depth, wrapped, gate, full_timeline=False, index=None):
    native = index is not None
    if native and (not wrapped or not full_timeline or index < 3 or sys.byteorder != 'little'):
        raise ValueError()
    if (os.geteuid() == 0 or min(src, dst, gate) < 3 or src == dst
            or not 0 < limit <= (4 << 30 if native else 512 << 20) or limit % 8
            or rate not in (44100, 48000, 88200, 96000, 176400, 192000)
            or depth not in (16, 24) or wrapped not in (0, 1)
            or not stat.S_ISFIFO(os.fstat(gate).st_mode)
            or not all(os.readlink(f'/proc/self/fd/{fd}').startswith('/memfd:') for fd in (src, dst))
            or fcntl.fcntl(src, fcntl.F_GET_SEALS) & 15 != 15
            or not 0 < os.fstat(src).st_size <= (4 << 30 if native else 256 << 20) or os.fstat(dst).st_size):
        raise ValueError()
    os.nice(10)
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    if native:
        return _decode_ranges(src, dst, limit, rate, depth, gate, index)
    import gi
    gi.require_version('Gst', '1.0')
    from gi.repository import Gst

    Gst.init(None)
    demux = 'qtdemux ! ' if wrapped else ''
    native = 'S16LE' if depth == 16 else '(string){S24_32LE,S24LE}'
    caps = f'rate={rate},channels=2,layout=interleaved'
    graph = Gst.parse_launch(
        f'filesrc location=/proc/self/fd/{src} ! {demux}flacparse ! flacdec name=decoder ! '
        f'audio/x-raw,format={native},{caps} ! audioconvert dithering=none noise-shaping=none ! '
        f'audio/x-raw,format=S32LE,{caps} ! filesink location=/proc/self/fd/{dst}')
    try:
        failed = _guard_movie_end(Gst, graph, limit // 8, rate) if wrapped and full_timeline else None
        bus = graph.get_bus()
        print('ready', flush=True)
        if os.read(gate, 1) != b'1':
            return 1
        os.close(gate)
        if graph.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            return 1
        while True:
            msg = bus.timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg:
                return int(msg.type != Gst.MessageType.EOS or (failed is not None and failed()))
    finally:
        graph.set_state(Gst.State.NULL)


if __name__ == '__main__':
    try:
        options = sys.argv[7:-2]
        index = None
        if len(options) == 3 and options[:2] == ['--full-timeline', '--ranges']:
            index = int(options.pop())
            options.pop()
        if options not in ([], ['--full-timeline']) or sys.argv[-2] != '--start-fd':
            raise ValueError()
        sys.exit(decode(*map(int, sys.argv[1:7]), int(sys.argv[-1]), full_timeline=bool(options), index=index))
    except Exception:
        sys.exit(1)
