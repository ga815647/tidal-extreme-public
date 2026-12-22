# Experiments that shaped the player

[Home](../README.md) · [Measurements](MEASUREMENTS.md) · [Current driver](ARCHITECTURE.en.md)

## Could we work out packet sizes in advance?

At 44.1 kHz the DAC typically consumes five or six stereo frames per microframe. The total track length is known. The order of the five- and six-frame packets depends on rate feedback and the fractional remainder carried into each packet.

On 16 December 2026 we replayed 36 synthetic guest segments offline. Each feedback update selected a row of candidate frame counts and relative PCM offsets. Only one OUT packet was authorized at a time. New feedback could replace unused predictions.

| Candidate row length | Times the OUT path needed another row before fresh feedback |
| ---: | ---: |
| 8 | 4,506 |
| 9 | 1,245 |
| 16 | 0 |

The 16-entry table solved that particular problem. Did it actually save CPU time?

| Compiler | Direct calculation | Reselect 16 on each feedback | Median paired increase |
| --- | ---: | ---: | ---: |
| GCC 13.3 | 9.824 ns/packet | 15.967 ns/packet | 63.08% |
| Clang 18.1.3 | 10.749 ns/packet | 14.097 ns/packet | 31.05% |

**Offline i5-8500 workstation, WSL, CPU 2, -O3, no LTO.** Twenty interleaved rounds, 24 repeats per variant per round. Values are median thread time per packet across the replay including initialization, feedback, submissions and completions. File input and one-time table construction were excluded. Percentages are medians of within-round comparisons.

Table reads and bookkeeping remained, as did position and phase checks. We kept direct arithmetic. These nanosecond-scale CPU costs cannot be compared with the NUC's microsecond-scale host resubmission intervals.

## Could a larger USB batch lower CPU use?

Yes. In the [November comparison](MEASUREMENTS.md#larger-batches), both 16×6 and 24×4 held up to 96 packets. At full depth the first completion left 80 or 72 packets respectively before the refill. With 1×1 it leaves zero.

| OUT geometry | Packets when full | After first completion, before refill | Audio time at full depth |
| --- | ---: | ---: | ---: |
| 16 packets × 6 requests | 96 | 80 | 12 ms |
| 24 packets × 4 requests | 96 | 72 | 12 ms |
| 1 packet × 1 request | 1 | 0 | 125 µs |

I preferred listening to the single-packet version. I didn't record every setting in the listening comparison, including the exact depth and feedback mode for the 24-packet case. That impression motivated more work on 1×1. The CPU data alone can't explain it.

## What could the VM tell us?

The guest tests let us compare PCM contents and exercise completion, cancellation and resource ownership. In one series the guest recorded 14,624 successful OUT submissions and 14,624 OUT empty-ring events. That combination made it hard to infer real controller timing from a virtual USB schedule.

The [physical L3 trial](MEASUREMENTS.md#one-slot-per-direction) used a different build and hardware. Its short windows had zero transfer-time empty-ring events. This was a feasibility check, not a controlled VM versus hardware benchmark.

## Does tracing change the result?

Per-packet tracing added work to the very path being timed. We observed longer refill intervals with tracing enabled. A useful comparison should keep the driver build, workload, clock and event boundaries fixed, alternate tracing modes and report lost events. The earlier driver's return-to-enqueue interval can't directly measure L3's in-handler refill.

Have a better way to observe missed service intervals? [Discuss the experiment](https://github.com/ga815647/tidal-extreme-public/discussions).
