"""What the bullet is still carrying downrange: energy in foot-pounds, and
where a supersonic load drops through the speed of sound (Rick, 2026-11-28:
"energy at 500 yards", and a heads-up near the subsonic point).

Both come straight from the velocity and Mach the trajectory already
computes -- nothing here changes drop or windage."""
from __future__ import annotations

from dataclasses import dataclass

from .trajectory import TrajectoryPoint, TrajectorySolver

# E = 1/2 m v^2 with m in grains: 7000 grains per pound and g = 32.174 ft/s^2
# give 2 * 32.174 * 7000 = 450,436. The shooting world (and every published
# ballistic table) uses 450,240 (g taken as 32.16); kept so his numbers match
# the box and the chart in the reloading manual.
_FT_LB_DIVISOR = 450_240.0

# The band either side of Mach 1 where a bullet is most likely to wobble.
# Rick's example: subsonic "around 900", "less stable from about 875 to 975".
# Mach 1.05 to 0.95 is about that wide for a rifle bullet near 1,100 fps.
TRANSONIC_HIGH_MACH = 1.05
TRANSONIC_LOW_MACH = 0.95
# How close the target has to be to the subsonic point to warn (or past it).
WARN_WITHIN_YD = 100.0
# Spoken yardages are rounded to this: "around 900 yards", not 913.
_ROUND_YD = 25.0
# How far past the target to look for the far end of the band.
_SEARCH_PAST_YD = 400.0


def energy_ft_lb(bullet_weight_gr: float, velocity_fps: float) -> float:
    return bullet_weight_gr * velocity_fps * velocity_fps / _FT_LB_DIVISOR


@dataclass(frozen=True)
class SubsonicPoint:
    subsonic_yd: float               # where Mach drops below 1.0
    unstable_from_yd: float          # where Mach drops below TRANSONIC_HIGH_MACH
    unstable_to_yd: float | None     # below TRANSONIC_LOW_MACH; None = not tracked that far


def _first_range_below(points: list[TrajectoryPoint], mach: float) -> float | None:
    """Range (yd) where Mach first falls below `mach`, interpolated between
    the two trajectory steps either side of it."""
    for prev, p in zip(points, points[1:]):
        if p.mach < mach <= prev.mach:
            span = prev.mach - p.mach
            frac = 0.0 if span <= 0 else (prev.mach - mach) / span
            return prev.range_yd + frac * (p.range_yd - prev.range_yd)
    return None


def find_subsonic_point(solver: TrajectorySolver, zero_distance_yd: float,
                        search_to_yd: float) -> SubsonicPoint | None:
    """None when the load never reaches Mach 1 within search_to_yd (still
    supersonic there, or it never was)."""
    points = solver.trajectory(zero_distance_yd, search_to_yd)
    subsonic = _first_range_below(points, 1.0)
    if subsonic is None:
        return None
    start = _first_range_below(points, TRANSONIC_HIGH_MACH)
    return SubsonicPoint(
        subsonic_yd=subsonic,
        unstable_from_yd=start if start is not None else 0.0,
        unstable_to_yd=_first_range_below(points, TRANSONIC_LOW_MACH),
    )


def _rounded(yd: float) -> int:
    return int(round(yd / _ROUND_YD) * _ROUND_YD)


def transonic_warning(solver: TrajectorySolver, zero_distance_yd: float, range_yd: float,
                      mach_at_target: float) -> str:
    """One spoken sentence pair when the target is within WARN_WITHIN_YD of
    where the load goes subsonic, or past it; "" otherwise. Uses the
    solver's own atmosphere, so it reflects the day's weather. The caller
    decides whether the load counts as supersonic at the muzzle."""
    # Well inside the supersonic range: no trajectory run needed. Mach 1.25
    # is roughly 250+ yards short of Mach 1 for any rifle bullet.
    if mach_at_target > 1.25:
        return ""
    found = find_subsonic_point(solver, zero_distance_yd, range_yd + _SEARCH_PAST_YD)
    if found is None or range_yd < found.subsonic_yd - WARN_WITHIN_YD:
        return ""
    sub = _rounded(found.subsonic_yd)
    start = min(_rounded(found.unstable_from_yd), sub - int(_ROUND_YD))
    if found.unstable_to_yd is None:
        band = f"from about {start} yards on"
    else:
        end = max(_rounded(found.unstable_to_yd), sub + int(_ROUND_YD))
        band = f"from about {start} to {end}"
    return (f"Heads up, this load goes subsonic around {sub} yards today. "
            f"Expect it to be less stable {band}.")
