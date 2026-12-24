from __future__ import annotations

import pytest

from cogs.slots import BASE_COPY, LUCK_COPY, PAYOUTS


def _win_chance(copy_chance: float) -> float:
    # Walze 2 und 3 treffen das erste Symbol durch Kopieren oder zufällig.
    return (copy_chance + (1 - copy_chance) / len(PAYOUTS)) ** 2


def _return(copy_chance: float) -> float:
    return _win_chance(copy_chance) * sum(PAYOUTS.values()) / len(PAYOUTS)


def test_normal_spin_keeps_win_chance_and_returns_about_90_percent():
    assert _win_chance(BASE_COPY) == pytest.approx(0.0434, abs=0.0001)
    assert _return(BASE_COPY) == pytest.approx(0.90, abs=0.01)


def test_lucky_charm_helps_but_never_creates_coins():
    assert _return(BASE_COPY) + 0.05 < _return(LUCK_COPY) < 1
    assert _return(LUCK_COPY) == pytest.approx(0.99, abs=0.005)
