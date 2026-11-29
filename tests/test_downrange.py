"""Energy in foot-pounds and the transonic heads-up (Rick, 2026-11-28).
Energy is shown on the solution screen and the table, and spoken only when
asked; the heads-up follows a firing solution only near or past the point
where the load goes subsonic."""
from __future__ import annotations

import re

import pytest

from ballistica.atmosphere import AtmosphereConditions
from ballistica.cli import BallisticaCLI, bootstrap_default_profile
from ballistica.downrange import energy_ft_lb, find_subsonic_point, transonic_warning
from ballistica.intent import _TOOLS
from ballistica.profiles import Load, ProfileStore
from ballistica.trajectory import TrajectorySolver

# His example: a 75 grain .223 at 2750 fps, Boise-ish air.
_BOISE = AtmosphereConditions(50, 27.1, 40, 2700)


def _seventy_five(atm=_BOISE):
    return TrajectorySolver(muzzle_velocity_fps=2750, bc=0.200, drag_model="G7",
                            scope_height_in=2.6, atmosphere=atm)


@pytest.fixture
def cli(tmp_path):
    store = ProfileStore(tmp_path / "profiles.json")
    bootstrap_default_profile(store)   # 77gr SMK, 2766 fps, G1 0.362
    return BallisticaCLI(store)


# ------------------------------------------------------------------ energy

def test_energy_matches_the_published_formula():
    # 77 gr at 2766 fps: every reloading manual's 1,308 ft-lb.
    assert round(energy_ft_lb(77, 2766)) == 1308
    assert energy_ft_lb(77, 0) == 0


def test_energy_is_spoken_when_asked(cli):
    muzzle = cli.handle("energy at the muzzle")
    assert muzzle == "At the muzzle, 1,308 foot-pounds, 2,766 feet per second."
    at_500 = cli.handle("what's my energy at 500 yards")
    assert at_500.startswith("At 500 yards, ") and "foot-pounds" in at_500
    assert cli._last_reply_is_readout


def test_energy_drops_with_distance(cli):
    def ft_lb(reply):
        return int(re.search(r"([\d,]+) foot-pounds", reply).group(1).replace(",", ""))
    values = [ft_lb(cli.handle(f"energy at {r} yards")) for r in (100, 300, 500)]
    assert values == sorted(values, reverse=True)


def test_energy_without_a_bullet_weight_asks_for_it(cli):
    rifle = cli.store.get_active_rifle()
    rifle.add_load(Load(name="no weight", bullet_weight_gr=0, bc=0.4, drag_model="G1",
                        muzzle_velocity_fps=2700, zero_distance_yd=100))
    cli.handle("switch to no weight")
    assert rifle.get_active_load().name == "no weight"
    assert "don't have a bullet weight" in cli.handle("energy at 300 yards")


def test_spoken_solution_does_not_include_energy(cli):
    assert "foot-pounds" not in cli.handle("drop at 500 yards")


def test_table_has_an_energy_column(cli):
    lines = cli.handle("table").splitlines()
    assert lines[0].split()[-1] == "ft-lb"
    assert lines[1].split()[-1] == "1308"      # muzzle row


def test_voice_has_an_energy_tool_and_the_solution_tool_points_to_it():
    tools = {t["name"]: t for t in _TOOLS}
    assert tools["get_energy_at_range"]["input_schema"]["required"] == ["range_yd"]
    assert "get_energy_at_range" in tools["get_drop_at_range"]["description"]


def test_energy_tool_dispatches(cli):
    reply = cli._dispatch_intent("get_energy_at_range", {"range_yd": 300}, "how much energy at 300")
    assert reply.startswith("At 300 yards, ")


# ---------------------------------------------------------------- transonic

def test_his_75_grain_example_goes_subsonic_near_950_in_boise_air():
    found = find_subsonic_point(_seventy_five(), 100, 1400)
    assert 900 < found.subsonic_yd < 1000
    assert found.unstable_from_yd < found.subsonic_yd < found.unstable_to_yd


def test_heads_up_wording_and_rounding():
    s = _seventy_five()
    p = s.at_range(100, 950)
    assert transonic_warning(s, 100, 950, p.mach) == (
        "Heads up, this load goes subsonic around 950 yards today. "
        "Expect it to be less stable from about 900 to 1000.")


@pytest.mark.parametrize("range_yd, warned", [(600, False), (800, False), (875, True),
                                              (950, True), (1150, True)])
def test_heads_up_only_within_100_yards_or_past(range_yd, warned):
    s = _seventy_five()
    p = s.at_range(100, range_yd)
    assert bool(transonic_warning(s, 100, range_yd, p.mach)) is warned


def test_cold_dense_air_brings_the_subsonic_point_closer():
    sea_level_cold = AtmosphereConditions(20, 29.92, 50, 0)
    warm_high = AtmosphereConditions(80, 25.0, 30, 5000)
    near = find_subsonic_point(_seventy_five(sea_level_cold), 100, 1400).subsonic_yd
    far = find_subsonic_point(_seventy_five(warm_high), 100, 1400).subsonic_yd
    assert near < far


def test_heads_up_follows_the_spoken_solution(cli):
    reply = cli.handle("drop at 900 yards")
    assert reply.startswith("Solution, 900 yards. Elevation,")
    assert re.search(r"Heads up, this load goes subsonic around \d+ yards today\. "
                     r"Expect it to be less stable from about \d+ to \d+\.$", reply)
    assert "subsonic" not in cli.handle("drop at 500 yards")
