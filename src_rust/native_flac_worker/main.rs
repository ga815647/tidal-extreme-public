#![deny(unsafe_op_in_unsafe_fn)]

//! Optional subprocess for validated native stereo FLAC. The player owns the fds
//! and publishes the output only after successful decode and length checks.

use std::env;
use std::ffi::{c_char, c_int, c_uint, c_void, CString};
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::ptr::{self, NonNull};
use std::slice;

const BYTES_PER_FRAME: u64 = 8;
const CONTINUE: c_int = 0;
const ABORT: c_int = 1;

#[repr(C)]
struct StreamDecoder {
    _opaque: [u8; 0],
}

type WriteCallback = extern "C" fn(
    *const StreamDecoder,
    *const c_void,
    *const *const i32,
    *mut c_void,
) -> c_int;
type ErrorCallback = extern "C" fn(*const StreamDecoder, c_int, *mut c_void);

#[link(name = "FLAC")]
extern "C" {
    fn FLAC__stream_decoder_new() -> *mut StreamDecoder;
    fn FLAC__stream_decoder_delete(decoder: *mut StreamDecoder);
    fn FLAC__stream_decoder_init_file(
        decoder: *mut StreamDecoder,
        filename: *const c_char,
        write: WriteCallback,
        metadata: *const c_void,
        error: ErrorCallback,
        data: *mut c_void,
    ) -> c_int;
    fn FLAC__stream_decoder_process_until_end_of_metadata(decoder: *mut StreamDecoder) -> c_int;
    fn FLAC__stream_decoder_process_until_end_of_stream(decoder: *mut StreamDecoder) -> c_int;
    fn FLAC__stream_decoder_finish(decoder: *mut StreamDecoder) -> c_int;
    fn FLAC__stream_decoder_get_total_samples(decoder: *const StreamDecoder) -> u64;
    fn FLAC__stream_decoder_get_channels(decoder: *const StreamDecoder) -> c_uint;
    fn FLAC__stream_decoder_get_bits_per_sample(decoder: *const StreamDecoder) -> c_uint;
    fn FLAC__stream_decoder_get_sample_rate(decoder: *const StreamDecoder) -> c_uint;
    fn FLAC__stream_decoder_get_blocksize(decoder: *const StreamDecoder) -> c_uint;
}

struct Decoder(NonNull<StreamDecoder>);

impl Drop for Decoder {
    fn drop(&mut self) {
        unsafe { FLAC__stream_decoder_delete(self.0.as_ptr()) };
    }
}

#[derive(Debug)]
enum Failure {
    Invalid(&'static str),
    Codec(c_int),
    Capacity(u64),
    Io(io::Error),
}

impl From<io::Error> for Failure {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Format {
    rate: u32,
    depth: u32,
}

fn pcm_bytes(frames: u64) -> Result<u64, Failure> {
    frames
        .checked_mul(BYTES_PER_FRAME)
        .filter(|bytes| *bytes > 0)
        .ok_or(Failure::Invalid("Invalid native FLAC frame count"))
}

fn stereo_s32le(left: &[i32], right: &[i32], depth: u32, output: &mut [u8]) {
    let shift = 32 - depth;
    for ((&l, &r), frame) in left.iter().zip(right).zip(output.chunks_exact_mut(8)) {
        frame[..4].copy_from_slice(&(l << shift).to_le_bytes());
        frame[4..].copy_from_slice(&(r << shift).to_le_bytes());
    }
}

struct Output {
    file: File,
    limit: u64,
    bytes: u64,
    format: Format,
    scratch: Vec<u8>,
    failure: Option<Failure>,
}

impl Output {
    fn append(&mut self, left: &[i32], right: &[i32]) -> Result<(), Failure> {
        let count = left.len() as u64 * BYTES_PER_FRAME;
        let total = self
            .bytes
            .checked_add(count)
            .ok_or(Failure::Invalid("Native FLAC bytes overflowed"))?;
        if total > self.limit {
            return Err(Failure::Capacity(total));
        }
        self.scratch.resize(count as usize, 0);
        stereo_s32le(left, right, self.format.depth, &mut self.scratch);
        self.file.write_all(&self.scratch)?;
        self.bytes = total;
        Ok(())
    }
}

extern "C" fn write_frame(
    decoder: *const StreamDecoder,
    _frame: *const c_void,
    buffers: *const *const i32,
    data: *mut c_void,
) -> c_int {
    // libFLAC invokes this synchronously with two planar buffers and our Output.
    let output = unsafe { &mut *data.cast::<Output>() };
    if output.failure.is_some() {
        return ABORT;
    }
    let (channels, format, count) = unsafe {
        (
            FLAC__stream_decoder_get_channels(decoder),
            Format {
                rate: FLAC__stream_decoder_get_sample_rate(decoder),
                depth: FLAC__stream_decoder_get_bits_per_sample(decoder),
            },
            FLAC__stream_decoder_get_blocksize(decoder) as usize,
        )
    };
    let result = if channels == 2 && format == output.format && (1..=65_535).contains(&count) {
        let channels = unsafe { slice::from_raw_parts(buffers, 2) };
        let left = unsafe { slice::from_raw_parts(channels[0], count) };
        let right = unsafe { slice::from_raw_parts(channels[1], count) };
        output.append(left, right)
    } else {
        Err(Failure::Invalid("Native FLAC frame shape changed"))
    };
    match result {
        Ok(()) => CONTINUE,
        Err(error) => {
            output.failure = Some(error);
            ABORT
        }
    }
}

extern "C" fn decode_error(_decoder: *const StreamDecoder, code: c_int, data: *mut c_void) {
    let output = unsafe { &mut *data.cast::<Output>() };
    if output.failure.is_none() {
        output.failure = Some(Failure::Codec(code));
    }
}

fn decode(source: &str, destination: &str, limit: u64, format: Format, frames: u64) -> Result<(), Failure> {
    let planned = pcm_bytes(frames)?;
    if planned > limit {
        return Err(Failure::Capacity(planned));
    }
    let mut magic = [0u8; 4];
    File::open(source)?.read_exact(&mut magic)?;
    if &magic != b"fLaC" {
        return Err(Failure::Invalid("Expected a native FLAC stream"));
    }
    let filename = CString::new(source).map_err(|_| Failure::Invalid("Invalid input path"))?;
    let file = OpenOptions::new().write(true).open(destination)?;
    if file.metadata()?.len() != 0 {
        return Err(Failure::Invalid("Expected an empty PCM destination"));
    }
    let mut output = Output {
        file,
        limit: planned,
        bytes: 0,
        format,
        scratch: Vec::new(),
        failure: None,
    };
    let decoder = Decoder(
        NonNull::new(unsafe { FLAC__stream_decoder_new() })
            .ok_or(Failure::Invalid("Could not allocate a FLAC decoder"))?,
    );
    let instance = decoder.0.as_ptr();
    let state = ptr::from_mut(&mut output).cast::<c_void>();
    // libFLAC's default decode path checks frame CRC without a second STREAMINFO MD5 pass.
    let initialized = unsafe {
        FLAC__stream_decoder_init_file(
            instance,
            filename.as_ptr(),
            write_frame,
            ptr::null(),
            decode_error,
            state,
        ) == 0
    };
    if !initialized {
        return Err(Failure::Invalid("Could not initialize the native FLAC decoder"));
    }
    let metadata_ok = unsafe { FLAC__stream_decoder_process_until_end_of_metadata(instance) != 0 };
    let stream_frames = unsafe { FLAC__stream_decoder_get_total_samples(instance) };
    if !metadata_ok || stream_frames != frames {
        return Err(Failure::Invalid("FLAC STREAMINFO frame count changed"));
    }
    let complete = unsafe { FLAC__stream_decoder_process_until_end_of_stream(instance) != 0 };
    let finished = unsafe { FLAC__stream_decoder_finish(instance) != 0 };
    if let Some(error) = output.failure {
        return Err(error);
    }
    if !complete || !finished || output.bytes != planned {
        return Err(Failure::Invalid("Incomplete native FLAC decode"));
    }
    Ok(())
}

fn fd_path(text: &str) -> Result<String, Failure> {
    let fd = text
        .parse::<u32>()
        .map_err(|_| Failure::Invalid("Expected an inherited fd number"))?;
    Ok(format!("/proc/self/fd/{fd}"))
}

fn run() -> Result<(), Failure> {
    let args: Vec<_> = env::args().skip(1).collect();
    let [source, destination, limit, rate, depth, frames] = args.as_slice() else {
        return Err(Failure::Invalid("Usage: srova-native-flac-worker SOURCE_FD PCM_FD BYTE_LIMIT RATE DEPTH FRAMES"));
    };
    let limit = limit.parse().map_err(|_| Failure::Invalid("Invalid PCM byte limit"))?;
    let frames = frames.parse().map_err(|_| Failure::Invalid("Invalid PCM frame count"))?;
    let rate = rate.parse().map_err(|_| Failure::Invalid("Invalid native sample rate"))?;
    let depth = depth.parse().map_err(|_| Failure::Invalid("Invalid native sample depth"))?;
    if rate == 0 || !matches!(depth, 16 | 24) {
        return Err(Failure::Invalid("Expected native 16- or 24-bit FLAC"));
    }
    decode(
        &fd_path(source)?,
        &fd_path(destination)?,
        limit,
        Format { rate, depth },
        frames,
    )
}

fn main() {
    let status = match run() {
        Ok(()) => 0,
        Err(Failure::Capacity(required)) => {
            println!("{required}");
            75
        }
        Err(error) => {
            match error {
                Failure::Invalid(message) => eprintln!("{message}"),
                Failure::Codec(code) => eprintln!("libFLAC reported decoder error {code}"),
                Failure::Io(error) => eprintln!("{error}"),
                Failure::Capacity(_) => unreachable!(),
            }
            1
        }
    };
    std::process::exit(status);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn signed_extremes_preserve_channel_order_and_little_endian_s32() {
        let mut bytes = [0; 16];
        for depth in [16, 24] {
            let max = (1_i32 << (depth - 1)) - 1;
            stereo_s32le(&[-max - 1, 1], &[max, -2], depth, &mut bytes);
            let words: Vec<_> = bytes
                .chunks_exact(4)
                .map(|bytes| i32::from_le_bytes(bytes.try_into().unwrap()))
                .collect();
            let shift = 32 - depth;
            assert_eq!(words, [i32::MIN, max << shift, 1 << shift, -2 << shift]);
        }
    }

    #[test]
    fn pcm_bytes_require_positive_frames_and_keep_64_bit_lengths() {
        assert!(pcm_bytes(0).is_err());
        assert!(pcm_bytes(u64::MAX).is_err());
        assert_eq!(pcm_bytes(404_750_001).unwrap(), 3_238_000_008);
    }
}
