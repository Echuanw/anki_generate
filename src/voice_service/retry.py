"""公共重试工具（F21/T21：网络调用重试机制）。

对「超时 / 网络不可达」类异常做指数退避 + 对称抖动重试：
  - 最多 max_retries + 1 次尝试（默认 2 次重试，共 3 次）；
  - 第 k 次重试前等待 base_delay * backoff_factor**(k-1) * (1 + U(-jitter, jitter))，
    默认 5s / 10s，±20% 抖动（即 ~[4,6]s、[8,12]s）；
  - 仅捕获 retry_exceptions 中的异常并重试；其余异常立即原样上抛（不等待）；
  - 重试耗尽抛出最后一次异常。

模块级默认钩子 _default_sleep / _default_uniform 供测试 monkeypatch，
避免真实等待与随机抖动带来的不确定性。
"""
from __future__ import annotations

import random
import time

__all__ = [
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_BASE_DELAY",
    "DEFAULT_BACKOFF_FACTOR",
    "DEFAULT_JITTER_RATIO",
    "compute_delay",
    "call_with_retry",
]

DEFAULT_MAX_RETRIES = 2
DEFAULT_BASE_DELAY = 5.0
DEFAULT_BACKOFF_FACTOR = 2.0
DEFAULT_JITTER_RATIO = 0.2


def _default_sleep(seconds: float) -> None:
    """默认等待钩子（测试可 monkeypatch 以捕获等待序列）。"""
    time.sleep(seconds)


def _default_uniform(a: float, b: float) -> float:
    """默认抖动钩子（测试可 monkeypatch 以固定抖动）。"""
    return random.uniform(a, b)


def compute_delay(
    retry_index: int,
    *,
    base_delay: float = DEFAULT_BASE_DELAY,
    backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
    jitter_ratio: float = DEFAULT_JITTER_RATIO,
    uniform=None,
) -> float:
    """计算第 retry_index 次重试前的等待秒数（retry_index 从 1 开始）。

    base = base_delay * backoff_factor**(retry_index-1)；
    返回 base * (1 + U(-jitter_ratio, jitter_ratio))。
    """
    base = base_delay * (backoff_factor ** (retry_index - 1))
    u = (uniform or _default_uniform)(-jitter_ratio, jitter_ratio)
    return base * (1 + u)


def call_with_retry(
    fn,
    *,
    retry_exceptions,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_delay: float = DEFAULT_BASE_DELAY,
    backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
    jitter_ratio: float = DEFAULT_JITTER_RATIO,
    sleep=None,
    uniform=None,
):
    """执行 fn()，仅对 retry_exceptions 中的异常做指数退避重试。

    最多执行 max_retries + 1 次；第 k 次重试（k=1..max_retries）前等待
    compute_delay(k, ...)；非 retry_exceptions 立即原样上抛（不等待）；
    重试耗尽抛出最后一次异常；成功返回首次成功的 fn() 结果。
    """
    last_exc: BaseException | None = None
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except retry_exceptions as exc:
            last_exc = exc
            if attempt < max_retries:
                (sleep or _default_sleep)(
                    compute_delay(
                        attempt + 1,
                        base_delay=base_delay,
                        backoff_factor=backoff_factor,
                        jitter_ratio=jitter_ratio,
                        uniform=uniform,
                    )
                )
    raise last_exc