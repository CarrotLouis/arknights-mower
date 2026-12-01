"""运行中主班下限保护及救急交接未完成后的恢复安排。"""

from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from arknights_mower.solvers import emergency
from arknights_mower.tests.automatic_rescue_tests import (
    make_episode,
    setup_startup,
)
from arknights_mower.tests.automatic_rescue_tests import offline as offline
from arknights_mower.tests.automatic_rescue_tests import solver as solver
from arknights_mower.tests.mass_mood_recovery_tests import COVERS, NOW, PRIMARY
from arknights_mower.utils import config
from arknights_mower.utils.emergency_recovery import NativeProjection
from arknights_mower.utils.operators import Operator
from arknights_mower.utils.scheduler_task import SchedulerTask, TaskTypes


def prepare(solver):
    setup_startup(solver)
    config.conf.automatic_rescue_enable = True
    config.conf.automatic_rescue_on_exhaustion = True
    solver._emergency_startup_pending = False
    solver.defer_backup_plan_until_mood_read = False
    for name in PRIMARY:
        solver.op_data.operators[name].mood = 24
    solver.op_data.operators[PRIMARY[0]].mood = 0
    return solver.op_data


def test_runtime_single_exhausted_primary_enters_rescue_with_free_beds(solver):
    data = prepare(solver)
    for name in COVERS:
        data.operators[name].mood = 0
    assert any(not bed.name for bed in data.dorm)
    solver._plan_primary_recovery = MagicMock(
        side_effect=AssertionError("普通规划不再接管")
    )

    assert solver._plan_dorm_recovery(scan_moods=False)

    assert solver._emergency_active()
    assert PRIMARY[0] in solver.emergency_state["targets"]
    episode = solver.emergency_state
    assert not solver._emergency_check_exhaustion()
    assert solver.emergency_state is episode
    solver.enter_room.assert_not_called()


def test_available_normal_rotation_does_not_enter_rescue(solver):
    prepare(solver)
    assert not solver._emergency_check_exhaustion()
    assert not solver._emergency_active()


@pytest.mark.parametrize("exemption", ["disabled", "workaholic", "resting", "unknown"])
def test_runtime_guard_preserves_exceptions(solver, exemption):
    data = prepare(solver)
    for name in COVERS:
        data.operators[name].mood = 0
    op = data.operators[PRIMARY[0]]
    if exemption == "disabled":
        config.conf.automatic_rescue_on_exhaustion = False
    elif exemption == "workaholic":
        op.workaholic = True
    elif exemption == "resting":
        op._current_room, op.current_index = "dormitory_1", 2
    else:
        op.time_stamp = None
    assert not solver._emergency_check_exhaustion()
    assert not solver._emergency_active()


@pytest.mark.parametrize(
    "projection",
    [
        NativeProjection(None, False, "budget_or_unknown"),
        NativeProjection(NOW + timedelta(minutes=20), True),
    ],
)
def test_exhausted_primary_does_not_wait_for_unknown_or_future_rotation(
    solver, monkeypatch, projection
):
    prepare(solver)
    monkeypatch.setattr(
        emergency, "native_opportunity", lambda *args, **kwargs: projection
    )
    assert solver._emergency_check_exhaustion()


def test_positive_personal_floor_protects_before_zero(solver):
    data = prepare(solver)
    op = data.operators[PRIMARY[0]]
    op.lower_limit = op.mood = 3
    for name in COVERS:
        data.operators[name].mood = 0
    assert solver._emergency_check_exhaustion()


def test_sole_exhausted_cover_requires_explicit_zero_mood_permission(solver):
    data = prepare(solver)
    op = data.operators[PRIMARY[0]]
    op.replacement = [COVERS[0]]
    data.operators[COVERS[0]].mood = 0
    assert data.replacement_exhausted(COVERS[0], NOW, operator=op)
    data.config.workaholic.append(COVERS[0])
    assert not data.replacement_exhausted(COVERS[0], NOW, operator=op)


def test_returned_primary_is_relieved_again_without_duplicate_staffing(solver):
    state = make_episode(solver)
    config.conf.automatic_rescue_on_exhaustion = True
    state["takeover_complete"] = True
    data = solver.op_data
    for name in PRIMARY:
        data.operators[name]._current_room, data.operators[name].current_index = "", -1
    for room, row in state["rescue_plan"].items():
        for index, name in enumerate(row):
            data.operators[name]._current_room, data.operators[name].current_index = (
                room,
                index,
            )
    op = data.operators[PRIMARY[0]]
    op._current_room, op.current_index = op.room, op.index
    data.operators[COVERS[0]]._current_room = ""
    data.operators[COVERS[0]].current_index = -1

    assert not solver._emergency_reconcile_staffing()
    assert state["phase"] == "staffing"
    assert state["staffing_plan"] == {op.room: [COVERS[0]]}
    solver._emergency_schedule_staffing()
    task = solver.tasks[0]
    assert task.plan == {op.room: [COVERS[0]]}
    solver._emergency_schedule_staffing()
    assert solver.tasks == [task]
    assert op.current_room == op.room


def test_unfinished_handoff_retains_its_existing_plan(solver):
    state = make_episode(solver)
    config.conf.automatic_rescue_on_exhaustion = True
    state.update(
        phase="returning",
        takeover_complete=True,
        handoff_plan={"room_1_1": [PRIMARY[0]]},
    )
    assert not solver._emergency_reconcile_staffing()
    assert state["phase"] == "returning"
    assert not solver.tasks


def test_runtime_admission_preserves_pending_run_order_restoration(solver):
    prepare(solver)
    task = SchedulerTask(
        time=NOW - timedelta(minutes=2),
        task_plan={"room_1_1": [PRIMARY[0]]},
        task_type=TaskTypes.RUN_ORDER,
    )
    task.run_order_restore_pending = True
    solver.tasks = [task]
    assert not solver._emergency_check_exhaustion()
    assert solver.tasks == [task]
    assert task.time == NOW - timedelta(minutes=2)


def test_runtime_rescue_setting_is_opt_in_and_survives_config_update():
    conf = config.Conf()
    assert not conf.automatic_rescue_on_exhaustion
    updated = conf.updated({"automatic_rescue_on_exhaustion": True})
    assert updated.automatic_rescue_on_exhaustion
    assert config.Conf.model_validate(
        updated.model_dump()
    ).automatic_rescue_on_exhaustion


@pytest.mark.parametrize(
    "case", ["missing", "rotated", "group_changed", "existing", "returning", "invalid"]
)
def test_existing_episode_refreshes_only_missing_unchanged_slot_replacements(
    solver, case
):
    setup_startup(solver)
    state = make_episode(solver)
    config.conf.automatic_rescue_on_exhaustion = True
    room = next(iter(state["rescue_plan"]))
    row = state["rescue_plan"][room]
    state["worker_groups"] = {r: [""] * len(v) for r, v in state["rescue_plan"].items()}
    state["worker_replacements"] = {
        r: [[] for _ in v] for r, v in state["rescue_plan"].items()
    }
    slot = getattr(config.rescue_plan.plan1, room).plans[0]
    slot.replacement = ["调香师"]
    task = SchedulerTask(time=NOW, task_type=TaskTypes.RUN_ORDER)
    solver.tasks = [task]
    if case == "rotated":
        row[0] = "芬"
    elif case == "group_changed":
        state["worker_groups"][room][0] = "旧组"
    elif case == "existing":
        state["worker_replacements"][room][0] = ["末药"]
    elif case == "returning":
        state["phase"] = "returning"
    elif case == "invalid":
        slot.replacement = ["不存在的干员"]
    solver._emergency_startup()
    expected = (
        ["调香师"] if case == "missing" else ["末药"] if case == "existing" else []
    )
    assert state["worker_replacements"][room][0] == expected
    solver._emergency_refresh_missing_replacements()
    assert state["worker_replacements"][room][0] == expected
    assert solver.emergency_state is state
    assert task in solver.tasks and task.time == NOW


def test_rescue_workers_can_rotate_back_after_measured_recovery(solver):
    state = make_episode(solver)
    config.conf.automatic_rescue_on_exhaustion = True
    data = solver.op_data
    room = next(iter(state["rescue_plan"]))
    previous = data.operators[state["rescue_plan"][room][0]]
    for op in data.operators.values():
        if op.current_room == room:
            op._current_room, op.current_index = "", -1
    previous._current_room, previous.current_index = room, 0
    previous.mood = 0
    candidate = Operator("调香师", "", mood=24, time_stamp=NOW)
    data.operators[candidate.name] = candidate
    state["worker_replacements"] = {
        room: [[candidate.name]] + [[] for _ in state["rescue_plan"][room][1:]]
    }
    assert solver._emergency_replace_low_workers()
    assert state["rescue_plan"][room][0] == candidate.name
    assert state["worker_replacements"][room][0] == [previous.name]
    # 实际换人及恢复读回后，才允许原驻员重新接替。
    previous._current_room, previous.current_index, previous.mood = "", -1, 24
    candidate._current_room, candidate.current_index, candidate.mood = room, 0, 0
    assert solver._emergency_replace_low_workers()
    assert state["rescue_plan"][room][0] == previous.name
    assert state["worker_replacements"][room][0] == [candidate.name]


def test_restart_restores_original_candidate_for_already_rotated_slot(solver):
    state = make_episode(solver)
    config.conf.automatic_rescue_on_exhaustion = True
    room = next(iter(state["rescue_plan"]))
    original = state["rescue_plan"][room][0]
    getattr(config.rescue_plan.plan1, room).plans[0].replacement = ["调香师"]
    state["rescue_plan"][room][0] = "调香师"
    state["worker_groups"] = {room: [""] * len(state["rescue_plan"][room])}
    state["worker_replacements"] = {
        room: [["调香师"]] + [[] for _ in state["rescue_plan"][room][1:]]
    }
    solver._emergency_refresh_missing_replacements()
    assert state["worker_replacements"][room][0] == [original]
    solver._emergency_refresh_missing_replacements()
    assert state["worker_replacements"][room][0] == [original]
