"""唯讀取樣本機播放器，檢查 FLAC 經 Source Pages 輸出的完成幀。"""

import argparse
from pathlib import Path
import re
import runpy
import time


SCRIPT = Path(__file__).resolve().parents[1] / ".agents/skills/tidal-extreme-tuning/scripts/playback-evidence.py"


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "CHECK invalid_arguments\n")


def main():
    try:
        evidence = runpy.run_path(str(SCRIPT))
    except OSError:
        print("CHECK helper_unavailable")
        return 1
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--device", required=True, metavar="hw:CARD,PCM")
    parser.add_argument("--host", type=evidence["local_ipv4"], default="127.0.0.1", metavar="LOCAL_IPV4")
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()
    if not re.fullmatch(r"hw:[0-9]+,[0-9]+", args.device) or not 1 <= args.port <= 65535:
        parser.error("invalid_arguments")

    targets, samples = {}, []
    for i in range(3):
        if i:
            time.sleep(2)
        samples.append(evidence["sample"](args.host, args.port, args.device, targets))

    for first, last in zip(samples, samples[1:]):
        result = evidence["window"](first, last)["result"]
        if result != "advancing":
            print("CHECK", result)
            return 1
    # window 已核對格式一致、原取樣率和位深，也接受 ALAC。
    if samples[0]["codec"] != "FLAC":
        print("CHECK flac_required")
        return 1
    print("PASS advancing")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
