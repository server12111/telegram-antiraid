import argparse
import sys
from random import Random

from app.detection import traffic_signal


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Synthetic traffic-window scenarios")
    parser.add_argument("--seed", type=int, default=7323)
    parser.add_argument("--windows", type=int, default=50)
    args = parser.parse_args()
    if args.windows < 1:
        parser.error("--windows must be positive")
    random = Random(args.seed)
    scenarios = {
        "Обычная активность": (2, 0, 0),
        "Запланированная реклама": (2, 42, 0),
        "Резкий всплеск": (2, 0, 70),
        "Постепенный прирост за сутки": (60, 0, 72),
        "Реклама со всплеском": (2, 42, 100),
    }
    print(f"Синтетические окна, seed={args.seed}")
    for label, (baseline, campaign, excess) in scenarios.items():
        alerts = 0
        for _ in range(args.windows):
            history = [max(0, baseline + random.randint(-3, 3)) for _ in range(28)]
            observed = max(0, baseline + campaign + excess + random.randint(-4, 4))
            alerts += bool(traffic_signal(observed, history, campaign).risk)
        print(f"{label}: сигналов {alerts} из {args.windows}")


if __name__ == "__main__":
    main()
