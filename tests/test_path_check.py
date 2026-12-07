"""Straight-segment plausibility check against keep-out zones (not path supervision)."""

import math

import pytest

from agent_interlock import Interlock, Policy, PolicyError, ToolCall, Verdict
from agent_interlock.policy import segment_hits_box

POLICY = """
[interlock]
lockout_after = 0

[tools.move_arm]
class = "actuate"
params.x = {{ type = "number", min = -0.6, max = 0.6 }}
params.y = {{ type = "number", min = -0.6, max = 0.6 }}
params.z = {{ type = "number", min = 0.05, max = 0.9 }}

[[tools.move_arm.keepout]]
name = "operator_station"
x = [0.30, 0.60]
y = [-0.20, 0.20]
z = [0.05, 0.90]

[tools.move_arm.path]
motion = "linear"
margin = {margin}
max_pose_age_s = 0.2
inflight_s = 5.0
"""


class Cell:
    """Fake clock + pose feed."""

    def __init__(self, margin=0.0, pose=(0.1, -0.5, 0.4)):
        self.now = 100.0
        self.pose = dict(zip("xyz", pose, strict=True))
        self.pose_ts = self.now
        self.il = Interlock(
            Policy.from_toml(POLICY.format(margin=margin)),
            clock=lambda: self.now,
            pose=lambda call: (self.pose, self.pose_ts),
        )

    def move(self, x, y, z=0.4):
        return self.il.check(ToolCall("planner-01", "move_arm", {"x": x, "y": y, "z": z}))


def test_target_outside_but_path_through_zone_is_denied():
    d = Cell(pose=(0.2, -0.5, 0.4)).move(0.55, 0.5)
    assert d.verdict is Verdict.DENY and d.rule == "path:operator_station"
    assert "plausibility" in d.reason


def test_path_around_the_zone_is_allowed():
    assert Cell().move(0.1, 0.5).verdict is Verdict.ALLOW


def test_margin_inflates_the_zone():
    assert Cell(margin=0.0, pose=(0.25, -0.5, 0.4)).move(0.25, 0.5).verdict is Verdict.ALLOW
    assert Cell(margin=0.1, pose=(0.25, -0.5, 0.4)).move(0.25, 0.5).verdict is Verdict.DENY


@pytest.mark.parametrize(
    "feed, why",
    [
        (None, "no pose source"),
        (lambda c: None, "no current pose"),
        (lambda c: ({"x": 0.1, "y": -0.5}, 100.0), "lacks axes ['z']"),
        (lambda c: ({"x": math.nan, "y": -0.5, "z": 0.4}, 100.0), "non-finite"),
        (lambda c: ({"x": 0.1, "y": -0.5, "z": 0.4}, 99.0), "old"),
        (lambda c: 1 / 0, "pose source failed"),
    ],
)
def test_missing_bad_or_stale_pose_fails_closed(feed, why):
    il = Interlock(Policy.from_toml(POLICY.format(margin=0)), clock=lambda: 100.0, pose=feed)
    d = il.check(ToolCall("planner-01", "move_arm", {"x": 0.1, "y": 0.5, "z": 0.4}))
    assert d.verdict is Verdict.DENY and d.rule == "path:pose" and why in d.reason


def test_robot_already_inside_zone_needs_operator():
    d = Cell(pose=(0.4, 0.0, 0.4)).move(0.1, 0.5)
    assert d.verdict is Verdict.DENY and "inside keep-out zone" in d.reason


def test_previous_move_still_running_is_checked_too():
    cell = Cell(pose=(0.1, -0.5, 0.4))
    assert cell.move(0.5, -0.5).verdict is Verdict.ALLOW  # along y = -0.5: clear
    # The pose feed still shows the start; the arm may already be at (0.5, -0.5).
    # From there, going to (0.1, 0.5) cuts through the zone.
    d = cell.move(0.1, 0.5)
    assert d.verdict is Verdict.DENY and "previous target" in d.reason
    cell.now += 6  # past inflight_s: the previous move is done
    cell.pose_ts = cell.now
    assert cell.move(0.1, 0.5).verdict is Verdict.ALLOW


def test_denied_move_is_not_remembered_as_inflight():
    cell = Cell(pose=(0.2, -0.5, 0.4))
    assert cell.move(0.55, 0.5).verdict is Verdict.DENY
    assert "move_arm" not in cell.il._inflight


@pytest.mark.parametrize(
    "path, msg",
    [
        ('motion = "joint"\nmax_pose_age_s = 0.2', "needs margin > 0"),
        ('motion = "spline"\nmax_pose_age_s = 0.2', "motion must be"),
        ('motion = "linear"', "max_pose_age_s is required"),
        ('motion = "linear"\nmax_pose_age_s = 0.2\nspeed = 1', "unknown keys"),
    ],
)
def test_policy_validation(path, msg):
    text = POLICY.format(margin=0).split("[tools.move_arm.path]")[0]
    with pytest.raises(PolicyError, match=msg):
        Policy.from_toml(text + "[tools.move_arm.path]\n" + path)


def test_path_needs_a_keepout_zone():
    text = """
[tools.conveyor]
class = "actuate"
params.speed = { type = "number", min = 0, max = 1 }
[tools.conveyor.path]
motion = "linear"
max_pose_age_s = 0.2
"""
    with pytest.raises(PolicyError, match="needs at least one keepout"):
        Policy.from_toml(text)


def test_segment_box_edges():
    box = {"x": (0.0, 1.0), "y": (0.0, 1.0)}
    assert segment_hits_box({"x": -1, "y": 0.5}, {"x": 2, "y": 0.5}, box)  # straight through
    assert segment_hits_box({"x": -1, "y": 1.0}, {"x": 2, "y": 1.0}, box)  # grazes the edge
    assert not segment_hits_box({"x": -1, "y": 1.1}, {"x": 2, "y": 1.1}, box)
    assert not segment_hits_box({"x": -1, "y": 0.5}, {"x": -0.1, "y": 0.5}, box)  # stops short
    assert segment_hits_box({"x": 0.5, "y": 0.5}, {"x": 0.5, "y": 0.5}, box)  # zero length, inside
