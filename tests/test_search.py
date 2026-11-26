"""搜索优化专项测试。

覆盖：
- 汇合后的重复子问题（同路线 + 同拍号 + 同双屏状态）只试算、只诊断一轮；
- 每个记忆项的暂存大小与余下拍数无关；
- 无解 409 对每个可达分岔状态给出走不通的路线、最晚卡点拍号与双屏状态；
- 首个可行方案与原顺序一致，且仍可逐拍试走。
"""
from __future__ import annotations

import pickle

import pytest
from fastapi.testclient import TestClient

from app.engine import (
    ContinuationSolver,
    Infeasible,
    _Fail,
    _Ok,
    initial_state,
    plan_prefix,
    screen_snapshot,
)
from app.main import app
from app.models import BeatRequirement, RehearsalCreate, RouteInput
from app.planner import plan_rehearsal

client = TestClient(app)


# --------------------------------------------------------------------------- #
# 场景构造
#
# 共用段：第 1 拍要求 [1]（锁住 A），第 2 拍为空（B 可自由换页），
# 于是分岔首拍有 6 个可达状态 (1, -, 0, b, -, 0)，b = 1..6。
# 后段：两拍自由（把两屏摆成 5、6），然后稳定要求 [5,6]。
# 所有能走进后段的分岔状态都会汇合到 (5,6) / (6,5)，共享同一段后缀。
# --------------------------------------------------------------------------- #
def _converging_tail(extra_holds: int = 0, final_pages: list[int] | None = None):
    reqs = [
        BeatRequirement(beat=1, pages=[]),
        BeatRequirement(beat=2, pages=[]),
        BeatRequirement(beat=3, pages=[5, 6]),
    ]
    reqs += [BeatRequirement(beat=i, pages=[5, 6]) for i in range(4, 4 + extra_holds)]
    reqs.append(
        BeatRequirement(beat=4 + extra_holds, pages=final_pages or [5, 6])
    )
    return reqs


def converging_payload(extra_holds: int = 0) -> RehearsalCreate:
    """分岔后在第 4+extra_holds 拍要求同拍看见 [2,3]，两块屏已固定在 5、6，
    本拍只来得及换一屏，必然无解。"""
    tail = _converging_tail(extra_holds, final_pages=[2, 3])
    return RehearsalCreate(
        total_pages=6,
        start_page_a=1,
        start_page_b=2,
        durations={p: 1 for p in range(1, 7)},
        shared=[
            BeatRequirement(beat=1, pages=[1]),
            BeatRequirement(beat=2, pages=[]),   # 分岔首拍
        ],
        routes=[
            RouteInput(name="repeat", requirements=tail),
            RouteInput(name="coda", requirements=tail),
        ],
    )


def shallow_infeasible_payload() -> RehearsalCreate:
    """共用段可行，但两条路线都在分岔后第 1 拍要求换入需 3 拍的第 3 页。"""
    return RehearsalCreate(
        total_pages=4,
        start_page_a=1,
        start_page_b=2,
        durations={1: 1, 2: 1, 3: 3, 4: 1},
        shared=[
            BeatRequirement(beat=1, pages=[1]),
            BeatRequirement(beat=2, pages=[]),   # 分岔首拍
        ],
        routes=[
            RouteInput(name="repeat", requirements=[BeatRequirement(beat=1, pages=[3])]),
            RouteInput(name="coda", requirements=[BeatRequirement(beat=1, pages=[3])]),
        ],
    )


def one_route_blocked_payload() -> RehearsalCreate:
    """共用段可行，repeat 走不通、coda 可行。"""
    return RehearsalCreate(
        total_pages=4,
        start_page_a=1,
        start_page_b=2,
        durations={1: 1, 2: 1, 3: 3, 4: 1},
        shared=[
            BeatRequirement(beat=1, pages=[1]),
            BeatRequirement(beat=2, pages=[1]),  # 分岔首拍
        ],
        routes=[
            RouteInput(name="repeat", requirements=[BeatRequirement(beat=1, pages=[3])]),
            RouteInput(name="coda", requirements=[BeatRequirement(beat=1, pages=[1])]),
        ],
    )


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def _routes_of(payload: RehearsalCreate) -> dict[str, list[list[int]]]:
    return {r.name: [q.pages for q in r.requirements] for r in payload.routes}


def _fork_states(payload: RehearsalCreate) -> list[tuple]:
    durations = {int(p): d for p, d in payload.durations.items()}
    prefix = plan_prefix(
        initial_state(payload.start_page_a, payload.start_page_b),
        [r.pages for r in payload.shared],
        payload.total_pages,
        durations,
    )
    assert prefix.dead_beat is None
    return sorted(prefix.layers[len(payload.shared) - 1])


def _solver(payload: RehearsalCreate) -> ContinuationSolver:
    return ContinuationSolver(
        _routes_of(payload),
        payload.shared[-1].pages,
        payload.total_pages,
        {int(p): d for p, d in payload.durations.items()},
    )


def _infeasible_detail(payload: RehearsalCreate) -> dict:
    with pytest.raises(Infeasible) as exc:
        plan_rehearsal(payload)
    return exc.value.diagnostics


def _full_route_reqs(payload: RehearsalCreate) -> dict[str, list[list[int]]]:
    fork_req = payload.shared[-1].pages
    return {
        r.name: [fork_req] + [q.pages for q in r.requirements]
        for r in payload.routes
    }


# --------------------------------------------------------------------------- #
# 汇合后只试算一轮
# --------------------------------------------------------------------------- #
def test_forks_converge_and_suffix_is_tried_once():
    payload = converging_payload()
    states = _fork_states(payload)
    assert len(states) >= 3

    shared = _solver(payload)
    for st in states:
        for name in ("repeat", "coda"):
            shared.solve(name, st)

    naive_trials = 0
    for st in states:
        fresh = _solver(payload)   # 每个分岔状态各用一份记忆
        for name in ("repeat", "coda"):
            fresh.solve(name, st)
        naive_trials += fresh.stats["candidate_trials"]

    assert shared.stats["expanded_states"] == shared.stats["memo_entries"]
    assert shared.stats["candidate_trials"] < naive_trials
    assert shared.stats["memo_hits"] > 0

    # 汇合后最晚卡点的结论复用同一个对象：所有分岔状态、各层记忆项都指向
    # 常数条失败摘要，而不是每个分岔状态各算一遍整条后缀。
    deepest = max(v.idx for v in shared.memo.values() if isinstance(v, _Fail))
    terminal = [v for v in shared.memo.values() if isinstance(v, _Fail) and v.idx == deepest]
    assert len({id(v) for v in terminal}) <= 4
    assert len({(v.idx, v.state, v.required) for v in terminal}) <= 4


def ripe_idx(payload: RehearsalCreate) -> int:
    """后段最后一拍的路线内下标（0 基，含分岔首拍）。"""
    return 1 + len(payload.routes[0].requirements) - 1


def test_converged_suffix_diagnosed_but_not_recomputed():
    """汇合后的公共后缀在求解器里只有常数条失败摘要，而不是每个状态一条。"""
    payload = converging_payload()
    solver = _solver(payload)
    for st in _fork_states(payload):
        for name in ("repeat", "coda"):
            solver.solve(name, st)

    terminal = [
        v for v in solver.memo.values()
        if isinstance(v, _Fail) and v.idx == ripe_idx(payload)
    ]
    assert terminal
    # 只有 (5,6) 与 (6,5) 两种摆法 × 两条路线，且复用同一批对象
    assert len({(v.idx, v.state, v.required) for v in terminal}) <= 4
    assert len({id(v) for v in terminal}) <= 4


def test_dead_end_reasons_not_regenerated_for_shared_states():
    """无解诊断文本只生成常数次，不随分岔状态数量线性增长。"""
    payload = converging_payload()
    solver = _solver(payload)
    states = _fork_states(payload)
    for st in states:
        for name in ("repeat", "coda"):
            solver.solve(name, st)
    assert len(states) >= 3
    # 与“每个分岔状态各用一份记忆”相比，无解原因生成次数显著减少
    naive_diagnoses = 0
    for st in states:
        fresh = _solver(payload)
        for name in ("repeat", "coda"):
            fresh.solve(name, st)
        naive_diagnoses += fresh.stats["dead_end_diagnoses"]
    assert solver.stats["dead_end_diagnoses"] < naive_diagnoses
    assert solver.stats["dead_end_diagnoses"] <= 2 * len(states) * 8


def test_memo_entries_independent_of_remaining_beats():
    """同一路线/拍的记忆项大小与余下拍数无关（只存指针或失败摘要）。"""
    short = converging_payload(extra_holds=0)   # 后段 5 拍
    long = converging_payload(extra_holds=15)   # 后段 20 拍

    def entries(payload: RehearsalCreate) -> list[int]:
        solver = _solver(payload)
        for st in _fork_states(payload):
            for name in ("repeat", "coda"):
                solver.solve(name, st)
        return [len(pickle.dumps((k, v))) for k, v in solver.memo.items()]

    short_entries = entries(short)
    long_entries = entries(long)
    # 单条记忆项上限为常数（含 pickle 开销），不随余下拍数增长
    assert max(short_entries) <= 1024
    assert max(long_entries) <= 1024
    assert max(long_entries) <= max(short_entries)
    # 长后段只是记忆项更多，不是每项更大
    assert len(long_entries) > len(short_entries)


def test_more_fork_states_do_not_multiply_suffix_work():
    """分岔状态数量扩大 6 倍，汇合后的试算与诊断几乎不变。"""
    def make(free_shared: int) -> RehearsalCreate:
        tail = [
            BeatRequirement(beat=1, pages=[]),
            BeatRequirement(beat=2, pages=[]),
            BeatRequirement(beat=3, pages=[5, 6]),
            BeatRequirement(beat=4, pages=[5, 6]),
            BeatRequirement(beat=5, pages=[2, 3]),
        ]
        shared = [BeatRequirement(beat=1, pages=[1])]
        shared += [BeatRequirement(beat=i, pages=[]) for i in range(2, 2 + free_shared)]
        return RehearsalCreate(
            total_pages=6,
            start_page_a=1,
            start_page_b=2,
            durations={p: 1 for p in range(1, 7)},
            shared=shared,
            routes=[
                RouteInput(name="repeat", requirements=tail),
                RouteInput(name="coda", requirements=tail),
            ],
        )

    def stats(free_shared: int) -> tuple[int, dict]:
        payload = make(free_shared)
        solver = _solver(payload)
        states = _fork_states(payload)
        for st in states:
            for name in ("repeat", "coda"):
                solver.solve(name, st)
        return len(states), solver.stats

    small_states, small = stats(1)
    big_states, big = stats(2)
    assert big_states >= 6 * small_states

    # 汇合后的后缀只算一轮：试算轮次不随分岔状态数成倍增长
    assert big["candidate_trials"] < 1.5 * small["candidate_trials"]
    assert big["dead_end_diagnoses"] == small["dead_end_diagnoses"]
    # 记忆命中数则随分岔状态数显著增加（说明确实复用了共享结果）
    assert big["memo_hits"] > 1.4 * small["memo_hits"]


# --------------------------------------------------------------------------- #
# 无解诊断：每个可达分岔状态都列出走不通的路线与最晚卡点
# --------------------------------------------------------------------------- #
def _check_detail(detail: dict, fork_beat: int, full_reqs: list[list[int]]) -> None:
    # route_beat 从 1 开始，1 = 分岔首拍（沿用共用段最后一拍的要求）
    assert 1 <= detail["route_beat"] <= len(full_reqs)
    assert detail["required_pages"] == full_reqs[detail["route_beat"] - 1]
    expected_beat = (
        fork_beat if detail["route_beat"] == 1
        else fork_beat + detail["route_beat"] - 1
    )
    assert detail["beat"] == expected_beat
    state = tuple(detail["state"])
    assert screen_snapshot(state, "A") == detail["screen_a"]
    assert screen_snapshot(state, "B") == detail["screen_b"]
    assert detail["reason"]


def test_409_every_fork_state_lists_blocked_routes_and_stuck_point():
    payload = shallow_infeasible_payload()
    resp = client.post("/rehearsals", json=payload.model_dump())
    assert resp.status_code == 409
    diag = resp.json()["diagnostics"]
    assert diag["kind"] == "no_common_fork_state"
    fork_states = _fork_states(payload)
    assert diag["fork_beat"] == len(payload.shared)
    assert len(diag["fork_state_diagnostics"]) == len(fork_states)

    full_reqs = _full_route_reqs(payload)
    for item, expected_state in zip(
        diag["fork_state_diagnostics"], fork_states
    ):
        assert item["state"] == list(expected_state)
        assert item["blocked_routes"], "每个可达分岔状态都应列出走不通的路线"
        assert set(item["blocked_routes"]) == {"repeat", "coda"}
        for name, detail in item["blocked_routes"].items():
            _check_detail(detail, diag["fork_beat"], full_reqs[name])
            # 第 3 页换入要 3 拍，分岔后第 1 拍（路线内第 2 拍）来不及
            assert detail["route_beat"] == 2
            assert detail["beat"] == diag["fork_beat"] + 1
            assert detail["required_pages"] == [3]
        # 分岔状态本身的双屏快照
        state = tuple(item["state"])
        assert screen_snapshot(state, "A") == item["screen_a"]
        assert screen_snapshot(state, "B") == item["screen_b"]


def test_409_deep_stuck_point_per_fork_state():
    """汇合后的路线在深处卡住：每个分岔状态都给出卡点与当时的双屏状态。"""
    payload = converging_payload()
    resp = client.post("/rehearsals", json=payload.model_dump())
    assert resp.status_code == 409
    diag = resp.json()["diagnostics"]
    full_reqs = _full_route_reqs(payload)
    fork_states = _fork_states(payload)
    assert diag["fork_beat"] == len(payload.shared)
    assert len(diag["fork_state_diagnostics"]) == len(fork_states)

    stuck_states = set()
    for item, expected_state in zip(diag["fork_state_diagnostics"], fork_states):
        assert item["state"] == list(expected_state)
        assert set(item["blocked_routes"]) == {"repeat", "coda"}
        for detail in item["blocked_routes"].values():
            _check_detail(detail, diag["fork_beat"], full_reqs["repeat"])
            assert detail["route_beat"] == 5
            assert detail["beat"] == 6
            assert detail["required_pages"] == [2, 3]
            stuck_states.add(tuple(detail["state"]))
    # 共享后缀只汇合到 (5,6) 或 (6,5) 两种摆法，诊断没有被重复计算
    assert stuck_states <= {(5, -1, 0, 6, -1, 0), (6, -1, 0, 5, -1, 0)}
    assert diag["search_stats"]["memo_hits"] > 0


def test_409_identifies_which_route_is_blocked():
    payload = one_route_blocked_payload()
    resp = client.post("/rehearsals", json=payload.model_dump())
    assert resp.status_code == 409
    diag = resp.json()["diagnostics"]
    full_reqs = _full_route_reqs(payload)
    assert diag["kind"] == "no_common_fork_state"
    for item in diag["fork_state_diagnostics"]:
        assert "repeat" in item["blocked_routes"]
        assert "coda" not in item["blocked_routes"]
        for detail in item["blocked_routes"].values():
            _check_detail(detail, diag["fork_beat"], full_reqs["repeat"])
            assert detail["route_beat"] == 2 and detail["beat"] == 3
            assert detail["required_pages"] == [3]


def test_409_legacy_route_blocking_shape_preserved():
    diag = _infeasible_detail(converging_payload())
    legacy = diag["route_blocking"]
    assert len(legacy) == len(diag["fork_states"])
    assert {int(k.split(":")[0]) for k in legacy} == set(range(len(diag["fork_states"])))
    for failures in legacy.values():
        assert set(failures) == {"repeat", "coda"}


def test_409_diagnostic_for_prefix_dead_end_unchanged():
    payload = RehearsalCreate(
        total_pages=3,
        start_page_a=1,
        start_page_b=2,
        durations={1: 1, 2: 1, 3: 3},
        shared=[
            BeatRequirement(beat=1, pages=[1]),
            BeatRequirement(beat=2, pages=[1, 3]),
        ],
        routes=[
            RouteInput(name="repeat", requirements=[BeatRequirement(beat=1, pages=[1])]),
            RouteInput(name="coda", requirements=[BeatRequirement(beat=1, pages=[1])]),
        ],
    )
    resp = client.post("/rehearsals", json=payload.model_dump())
    assert resp.status_code == 409
    assert resp.json()["diagnostics"]["kind"] == "prefix_dead_end"


# --------------------------------------------------------------------------- #
# 首个可行方案与原顺序一致，且仍可逐拍试走
# --------------------------------------------------------------------------- #
def _inflight_payload() -> RehearsalCreate:
    from tests.test_api import inflight_payload

    return inflight_payload()


def _reference_plan(payload: RehearsalCreate) -> dict:
    """参照实现：每个分岔状态、每条路线各用全新求解器，取排序后首个可行状态。"""
    durations = {int(p): d for p, d in payload.durations.items()}
    init = initial_state(payload.start_page_a, payload.start_page_b)
    shared_reqs = [r.pages for r in payload.shared]
    m = len(shared_reqs)
    prefix = plan_prefix(init, shared_reqs, payload.total_pages, durations)
    assert prefix.dead_beat is None
    routes_in = _routes_of(payload)
    for st in sorted(prefix.layers[m - 1]):
        sequences = {}
        for name in ("repeat", "coda"):
            solver = ContinuationSolver(
                routes_in, shared_reqs[-1], payload.total_pages, durations
            )
            seq, _ = solver.solve(name, st)
            if seq is None:
                break
            sequences[name] = seq
        else:
            return {"fork_state": st, "actions": sequences}
    raise AssertionError("参照实现也应有解")


def test_plan_matches_reference_first_state():
    payload = _inflight_payload()
    plan = plan_rehearsal(payload)
    ref = _reference_plan(payload)
    assert plan["fork_state"] == ref["fork_state"]
    for rp in plan["routes"]:
        assert rp["_full_actions"] == ref["actions"][rp["name"]]
    assert plan["search_stats"]["candidate_trials"] > 0


def test_plan_matches_reference_in_converging_case():
    payload = RehearsalCreate(
        total_pages=6,
        start_page_a=1,
        start_page_b=2,
        durations={p: 1 for p in range(1, 7)},
        shared=[
            BeatRequirement(beat=1, pages=[1]),
            BeatRequirement(beat=2, pages=[]),
        ],
        routes=[
            RouteInput(
                name="repeat",
                requirements=[
                    BeatRequirement(beat=1, pages=[]),
                    BeatRequirement(beat=2, pages=[]),
                    BeatRequirement(beat=3, pages=[5, 6]),
                ],
            ),
            RouteInput(
                name="coda",
                requirements=[BeatRequirement(beat=1, pages=[])],
            ),
        ],
    )
    plan = plan_rehearsal(payload)
    ref = _reference_plan(payload)
    assert plan["fork_state"] == ref["fork_state"]
    for rp in plan["routes"]:
        assert rp["_full_actions"] == ref["actions"][rp["name"]]


def test_optimized_plan_still_walks_beat_by_beat():
    payload = RehearsalCreate(
        total_pages=6,
        start_page_a=1,
        start_page_b=2,
        durations={p: 1 for p in range(1, 7)},
        shared=[
            BeatRequirement(beat=1, pages=[1]),
            BeatRequirement(beat=2, pages=[]),
        ],
        routes=[
            RouteInput(
                name="repeat",
                requirements=[
                    BeatRequirement(beat=1, pages=[]),
                    BeatRequirement(beat=2, pages=[]),
                    BeatRequirement(beat=3, pages=[5, 6]),
                ],
            ),
            RouteInput(
                name="coda",
                requirements=[
                    BeatRequirement(beat=1, pages=[]),
                    BeatRequirement(beat=2, pages=[5, 6]),
                ],
            ),
        ],
    )
    resp = client.post("/rehearsals", json=payload.model_dump())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    rid = data["rehearsal_id"]
    fork_beat = data["fork_beat"]

    def walk(command: str, route_len: int):
        sid = client.post(f"/rehearsals/{rid}/sessions").json()["session_id"]
        history = []
        for _ in range(fork_beat - 1):
            r = client.post(f"/sessions/{sid}/step", json={})
            assert r.status_code == 200, r.text
            history.append(r.json())
        r = client.post(f"/sessions/{sid}/step", json={"command": command})
        assert r.status_code == 200, r.text
        history.append(r.json())
        for _ in range(route_len):
            r = client.post(f"/sessions/{sid}/step", json={})
            assert r.status_code == 200
            history.append(r.json())
        assert history[-1]["finished"] is True
        assert all(h["requirement_satisfied"] for h in history)
        assert all(len(h["turning"]) <= 1 for h in history)
        return history

    rep = walk("repeat", 3)
    coda = walk("coda", 2)
    pre = fork_beat - 1
    # 分岔之前两条路线完全共用同一份动作序列
    assert [h["action"] for h in rep[:pre]] == [h["action"] for h in coda[:pre]]
    assert len(rep) == pre + 1 + 3
    assert len(coda) == pre + 1 + 2
