"""Omega is a rotor: every absolute target is reached the shortest way.

The sequence is the unattended collect's after the zoom-2 centring, as
PX1XrayCentring and PX1Collect command it: 2 centrings of 3 x 120° have left
the readback 2 turns past the mount angle (-40°).
"""

import pytest

from mxcubecore.HardwareObjects.SOLEIL.PX1.px1_wait import nearest


@pytest.mark.parametrize("angle, current, expected", [(-40, 680, 680), (0, 1040, 1080), (200, -40, -160), (-40, 100, -40)])
def test_nearest_is_the_same_angle_within_half_a_turn(angle, current, expected):
    assert nearest(angle, current) == expected


def test_no_move_after_the_grid_turns_more_than_half_a_turn():
    omega = saved = -40 + 2 * 360  # the grid is drawn here
    moves = []

    def go(target):
        nonlocal omega
        moves.append(target - omega)
        omega = target

    go(omega + 120)  # report snapshots, relative
    go(omega + 120)
    go(nearest(saved, omega))  # back to the grid's angle
    go(nearest(saved, omega))  # mesh start
    for line in (1, 2):  # line scans
        go(nearest(saved + 120 * line, omega))
    go(nearest(saved, omega))  # finalize: the centred position
    go(nearest(0, omega))  # collect start
    go(omega + 360)  # the collect itself
    go(nearest(-40, omega))  # back to the mount angle
    assert max(abs(move) for move in moves[:-2] + moves[-1:]) <= 180
    assert sum(abs(move) for move in moves) == 120 * 6 + 40 + 360 + 40
    assert omega % 360 == -40 % 360
