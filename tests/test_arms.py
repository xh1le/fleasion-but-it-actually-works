"""The looks for the first-person arms: the setting, the meshes and the cache rules."""

from __future__ import annotations

import os

import numpy as np
import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from fleasion.cache import arms, mesh_restyle
from fleasion.cache.arms import ArmsChoice, Look
from fleasion.cache.cache_applier import CacheApplier
from fleasion.gui.arms_picker import arm_labels
from mesh_samples import example_arm as _arm


class _Config:
    proxy_features_enabled = True
    uses_cache_injection = True
    custom_sky = ''
    custom_sky_in_games = False

    def __init__(self, choice: ArmsChoice, rules: tuple | None = None) -> None:
        self.arms = choice
        self.rules = rules or ({}, set(), {}, {})

    def get_all_replacements(self):
        return self.rules


def _applier(config: _Config) -> CacheApplier:
    applier = CacheApplier.__new__(CacheApplier)
    applier.config_manager = config  # type: ignore[assignment]
    return applier


@pytest.mark.parametrize('name', arms.CHOICES)
def test_choice_survives_saving(name: str) -> None:
    choice = ArmsChoice(name, arms.PRESETS.get(name, Look()))

    assert ArmsChoice.load(choice.save()) == choice
    assert arm_labels()[name]


def test_own_look_survives_saving() -> None:
    choice = ArmsChoice(arms.CUSTOM, Look('outline', '#12ab34', 120, 70))

    assert ArmsChoice.load(choice.save()) == choice
    assert arms.look_from_value(choice.value) == choice.look


@pytest.mark.parametrize(
    'raw', [None, 'x', {}, {'name': 'gone'}, {'name': 'custom'}, {'name': 'custom', 'style': 'x'}]
)
def test_broken_setting_means_normal_arms(raw: object) -> None:
    assert ArmsChoice.load(raw) == ArmsChoice()


def test_adjusting_a_preset_makes_it_custom() -> None:
    choice = ArmsChoice('outline', arms.PRESETS['outline'])

    thicker = choice.adjusted(size=130)

    assert thicker.name == arms.CUSTOM
    assert thicker.look.style == 'outline'
    # Stays custom, so the settings do not disappear while they are being changed
    assert thicker.adjusted(size=100).name == arms.CUSTOM


@pytest.mark.parametrize('name', arms.PRESETS)
def test_every_look_makes_a_mesh_roblox_can_read(name: str) -> None:
    body = mesh_restyle.write_mesh(_arm())

    made = mesh_restyle.read_mesh(mesh_restyle.restyled_body(body, arms.PRESETS[name]))

    assert len(made.faces)
    assert made.faces.max() < len(made.positions)
    assert np.isfinite(made.positions).all()
    # The arm stays where it was: nothing sticks out further than a line's width
    low, high = _arm().positions.min(axis=0), _arm().positions.max(axis=0)
    assert (made.positions.min(axis=0) > low - 0.2).all()
    assert (made.positions.max(axis=0) < high + 0.2).all()


def test_looks_differ_in_what_is_left_of_the_surface() -> None:
    def area(mesh: mesh_restyle.Mesh) -> float:
        a, b, c = (mesh.positions[mesh.faces[:, i]] for i in range(3))
        return float(np.linalg.norm(np.cross(b - a, c - a), axis=1).sum())

    whole = area(_arm())
    clear = area(mesh_restyle.restyle(_arm(), Look('see_through', strength=30)))
    denser = area(mesh_restyle.restyle(_arm(), Look('see_through', strength=80)))

    assert clear < denser < whole
    slim = mesh_restyle.restyle(_arm(), Look(size=65)).positions
    assert np.ptp(slim[:, 0]) < np.ptp(_arm().positions[:, 0]) * 0.8


def test_colour_is_put_on_the_mesh() -> None:
    white = mesh_restyle.restyle(_arm(), Look(color='#ff0000'))
    assert (white.colours[:, :3] == (255, 0, 0)).all()
    rainbow = mesh_restyle.restyle(_arm(), Look(color=arms.RAINBOW))
    assert len(np.unique(rainbow.colours[:, :3], axis=0)) > 10


def test_picked_arms_win_over_a_config() -> None:
    arm = arms.PHANTOM_FORCES_ARMS[0]
    rules = ({}, {arm, 4242424242}, {}, {})

    jobs, _, _ = _applier(_Config(ArmsChoice(), rules))._concrete_jobs()
    assert {job[0]: job[1] for job in jobs} == {arm: 'remove', 4242424242: 'remove'}

    look = ArmsChoice('rainbow', arms.PRESETS['rainbow'])
    jobs, _, _ = _applier(_Config(look, rules))._concrete_jobs()
    modes = {job[0]: job[1] for job in jobs}
    assert len(jobs) == len(modes) == len(arms.PHANTOM_FORCES_ARMS) + 1
    assert modes[arm] == 'arms'
    assert modes[4242424242] == 'remove'

    jobs, _, _ = _applier(_Config(ArmsChoice(arms.HIDDEN)))._concrete_jobs()
    assert {job[1] for job in jobs} == {'remove'}
    assert len(jobs) == len(arms.PHANTOM_FORCES_ARMS)


def test_arm_is_downloaded_and_redrawn(monkeypatch: pytest.MonkeyPatch) -> None:
    applier = _applier(_Config(ArmsChoice()))
    arm = arms.PHANTOM_FORCES_ARMS[0]
    asked: list[int] = []

    def fetch(asset_id: int, *, ktx2: bool) -> bytes | None:
        asked.append(asset_id)
        return mesh_restyle.write_mesh(_arm()) if asset_id == arm else b'not a mesh'

    monkeypatch.setattr(applier, '_fetch_asset', fetch)
    choice = ArmsChoice('white', arms.PRESETS['white'])

    made = applier._restyled_arm(f'{arm}|{choice.value}')

    assert made is not None
    assert (mesh_restyle.read_mesh(made).colours[:, :3] == 255).all()
    # A mesh that cannot be read leaves that arm as it is
    assert applier._restyled_arm(f'5|{choice.value}') is None
    assert asked == [arm, 5]


def test_arms_are_asked_for_as_their_own_game() -> None:
    applier = _applier(_Config(ArmsChoice()))
    applier._place_override = None
    applier._active_place = 777

    assert applier._asset_place(arms.PHANTOM_FORCES_ARMS[0]) == arms.PHANTOM_FORCES_PLACE
    assert applier._asset_place(5) == 777
