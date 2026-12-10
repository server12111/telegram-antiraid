from dataclasses import dataclass
from hashlib import sha256
from math import sqrt
from statistics import median
from urllib.parse import urlsplit

SCAN_ALGORITHM = "rules-1"
BEHAVIOR_ALGORITHM = "rules-2"
DAY = 86400


@dataclass(frozen=True)
class TrafficSignal:
    observed: int
    baseline: float | None
    threshold: float
    risk: int


def traffic_signal(
    count: int, samples: list[int], expected_campaign: float = 0
) -> TrafficSignal:
    if len(samples) < 7:
        threshold = max(25, expected_campaign * 2 + 10)
        return TrafficSignal(count, None, threshold, 60 if count >= threshold else 0)
    centre = median(samples)
    mad = median(abs(value - centre) for value in samples)
    ewma = float(samples[0])
    for value in samples[1:]:
        ewma += 0.2 * (value - ewma)
    baseline = max(centre, ewma, expected_campaign)
    spread = max(1.4826 * mad, sqrt(baseline + 1))
    threshold = max(8, baseline + 5 * spread, baseline * 2)
    risk = (
        min(95, round(60 + 20 * (count - threshold) / threshold))
        if count >= threshold
        else 0
    )
    return TrafficSignal(count, baseline, threshold, risk)


@dataclass(frozen=True)
class Assessment:
    score: int
    confidence: str
    action: str
    reasons: tuple[str, ...]


TELEGRAM_PROFILE_LABEL = "Метки Telegram: "


def profile_assessment(
    *, available: bool, deleted: bool, bot: bool, scam: bool, fake: bool
) -> Assessment:
    if not available:
        return Assessment(0, "low", "recheck", ("Профиль недоступен",))
    if deleted:
        return Assessment(
            0, "high", "deleted", ("Telegram пометил аккаунт как удалённый",)
        )
    if scam or fake:
        labels = [
            label for label, present in (("SCAM", scam), ("FAKE", fake)) if present
        ]
        return Assessment(
            35, "medium", "review", (TELEGRAM_PROFILE_LABEL + ", ".join(labels),)
        )
    if bot:
        return Assessment(0, "high", "allow", ("Официальный бот Telegram",))
    return Assessment(0, "low", "allow", ())


def hash_value(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def blocked_host(url: str, domains: set[str]) -> str | None:
    if "\\" in url or any(
        character.isspace() or ord(character) < 32 for character in url
    ):
        return None
    try:
        parsed = urlsplit(url if "://" in url else "https://" + url)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username is not None
        ):
            return None
        host = parsed.hostname.lower().rstrip(".").encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        return None
    return (
        host
        if any(host == domain or host.endswith("." + domain) for domain in domains)
        else None
    )


def behavior_assessment(host: str | None, distinct_senders: int) -> Assessment:
    if host:
        return Assessment(
            50, "low", "review", (f"Ссылка на домен из списка проверки: {host}",)
        )
    if distinct_senders >= 3:
        return Assessment(
            25, "low", "review", ("Повтор текста у нескольких участников",)
        )
    return Assessment(0, "low", "allow", ())
