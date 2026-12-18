"""Read-side XP progression using the same thresholds as the award SQL."""

from dataclasses import dataclass
from math import isqrt


@dataclass(frozen=True)
class LevelProgress:
    total_xp: int

    def __post_init__(self) -> None:
        # Match the award SQL's level-zero floor, including legacy negative totals.
        object.__setattr__(self, 'total_xp', max(0, self.total_xp))

    @property
    def level(self) -> int:
        return isqrt(self.total_xp // 100)

    @property
    def next_level_xp(self) -> int:
        return (self.level + 1) ** 2 * 100

    @property
    def earned(self) -> int:
        return self.total_xp - self.level**2 * 100

    @property
    def span(self) -> int:
        return self.earned + self.remaining

    @property
    def remaining(self) -> int:
        return self.next_level_xp - self.total_xp

    def filled(self, width: int) -> int:
        return self.earned * width // self.span

    @property
    def progress_text(self) -> str:
        return f'{self.earned:,} / {self.span:,} XP toward level {self.level + 1:,}'

    @property
    def remaining_text(self) -> str:
        return f'{self.remaining:,} XP to go'
