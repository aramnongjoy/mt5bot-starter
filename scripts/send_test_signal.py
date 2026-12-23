# scripts/send_test_signal.py
"""Push a signal to the EA by hand, to prove the bridge works."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import BRIDGE_NAMESPACE, COMMON_FILES
from mt5bot.bridge import Envelope, FileBridge


def main() -> int:
    parser = argparse.ArgumentParser(description="send one test signal")
    parser.add_argument("--symbol", default="EURUSD")
    parser.add_argument("--side", choices=["buy", "sell"], default="buy")
    parser.add_argument("--volume", type=float, default=0.01)
    parser.add_argument("--sl", type=float, default=300)
    parser.add_argument("--tp", type=float, default=600)
    args = parser.parse_args()

    bridge = FileBridge(COMMON_FILES, BRIDGE_NAMESPACE)
    envelope = Envelope(type="signal", payload={
        "symbol": args.symbol,
        "side": args.side,
        "volume": args.volume,
        "sl_points": args.sl,
        "tp_points": args.tp,
        "strategy": "manual_test",
    })

    path = bridge.send(envelope)
    print(f"sent {envelope.id[:8]} to {path.name}")
    print("waiting up to 20 seconds for the EA to reply...")

    for _ in range(40):
        time.sleep(0.5)
        replies = bridge.receive()
        for reply in replies:
            print("reply:", reply.get("payload", reply))
        if replies:
            return 0

    print("no reply. Check that the EA is attached and AutoTrading is on.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
