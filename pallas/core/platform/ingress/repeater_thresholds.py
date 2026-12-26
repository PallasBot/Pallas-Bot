"""在线筛选与历史回放共用的次数门槛。"""


def passes_count(count: int, threshold: int, *, drunk: bool = False) -> bool:
    return drunk or count >= threshold


def base_thresholds(discount: bool) -> list[int]:
    return [base - int(discount) for base in range(1, 5)]


def threshold_flags(count: int, thresholds: list[int]) -> list[int]:
    return [int(count > 0 and passes_count(count, threshold)) for threshold in thresholds]
