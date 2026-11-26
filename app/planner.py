"""顶层试排规划：组合共用段 BFS 与两条后段 DFS。"""
from __future__ import annotations

from .engine import (
    ContinuationSolver,
    Infeasible,
    initial_state,
    plan_prefix,
    reconstruct_prefix_actions,
    replay,
    screen_snapshot,
    visible_pages,
)
from .models import RehearsalCreate

ROUTE_NAMES = ("repeat", "coda")


def _req_lists(reqs) -> list[list[int]]:
    return [r.pages for r in reqs]


def _state_screens(state: tuple) -> dict:
    """卡点的双屏状态（该拍开始、尚未启动本拍动作时）。"""
    return {
        "screen_a": screen_snapshot(state, "A"),
        "screen_b": screen_snapshot(state, "B"),
        "visible_pages": visible_pages(state),
    }


def plan_rehearsal(payload: RehearsalCreate) -> dict:
    durations = {int(p): d for p, d in payload.durations.items()}
    init = initial_state(payload.start_page_a, payload.start_page_b)
    shared_reqs = _req_lists(payload.shared)
    m = len(shared_reqs)
    fork_req = shared_reqs[-1]  # 分岔首拍的读谱要求（两条路线同一拍、同一要求）

    # 1) 共用段
    prefix = plan_prefix(init, shared_reqs, payload.total_pages, durations)
    if prefix.dead_beat is not None:
        raise Infeasible(
            f"共用段第 {prefix.dead_beat} 拍不存在任何满足读谱要求的换页安排",
            {
                "kind": "prefix_dead_end",
                "beat": prefix.dead_beat,
                "required_pages": shared_reqs[prefix.dead_beat - 1],
                "details": prefix.dead_details,
            },
        )

    fork_states = prefix.layers[m - 1]
    routes_in = {r.name: _req_lists(r.requirements) for r in payload.routes}

    # 2) 一次试排共用一个求解器：跨分岔状态共享“路线 + 拍号 + 状态”记忆，
    #    汇合后的重复子问题只试算、只诊断一轮。按原有顺序取首个可行方案。
    solver = ContinuationSolver(routes_in, fork_req, payload.total_pages, durations)
    route_failures: dict[int, dict[str, dict]] = {}
    chosen = None
    sorted_states = sorted(fork_states)

    for index, st in enumerate(sorted_states):
        per_route = {}
        blocked: dict[str, dict] = {}
        for name in ROUTE_NAMES:
            actions, fail = solver.solve(name, st)
            per_route[name] = actions
            if actions is None:
                blocked[name] = _failure_detail(m, fail)
        if blocked:
            route_failures[index] = blocked
        elif chosen is None:
            chosen = (st, per_route)
            break  # 首个可行方案即最终方案，后续状态无需再试算

    if chosen is None:
        raise Infeasible(
            "共用段可行，但分岔首拍的每个可达状态都无法同时满足两条后段路线",
            {
                "kind": "no_common_fork_state",
                "fork_beat": m,
                "fork_states": [list(st) for st in sorted_states],
                "fork_state_diagnostics": [
                    {
                        "index": index,
                        "state": list(st),
                        **_state_screens(st),
                        "blocked_routes": route_failures[index],
                    }
                    for index, st in enumerate(sorted_states)
                ],
                # 兼容旧字段：状态键 -> 走不通的路线 -> 卡点
                "route_blocking": {
                    _state_key(index, sorted_states[index]): failures
                    for index, failures in route_failures.items()
                },
                "search_stats": dict(solver.stats),
            },
        )

    fork_state, per_route = chosen

    # 3) 回放共用段（动作只到分岔首拍前一拍；分岔首拍动作随路线）
    shared_actions = reconstruct_prefix_actions(init, fork_state, prefix)
    shared_views, end_state = replay(
        init,
        shared_actions,
        shared_reqs[:-1],
        durations,
        section="shared",
        global_start_beat=1,
    )
    assert end_state == fork_state

    route_plans = []
    for name in ROUTE_NAMES:
        full_actions = per_route[name]        # 第 0 项 = 分岔首拍动作
        route_reqs_all = [fork_req] + routes_in[name]
        views, _ = replay(
            fork_state,
            full_actions,
            route_reqs_all,
            durations,
            section=name,
            global_start_beat=m,
            fork_beat=m,
        )
        # 分岔首拍计入共用段；路线自身时间线去掉第 0 拍
        route_views = views[1:]
        action_book = {
            v["beat"]: v["action"] for v in route_views if v["action"]
        }
        route_plans.append(
            {
                "name": name,
                "actions": action_book,
                "timeline": route_views,
                "feasible": True,
                "_fork_action": full_actions[0],
                "_full_actions": full_actions,
                "_fork_view": views[0],
            }
        )

    return {
        "fork_beat": m,
        "init": init,
        "fork_state": fork_state,
        "shared_actions": shared_actions,
        "shared_views": shared_views,
        "routes": route_plans,
        "search_stats": dict(solver.stats),
    }


def _state_key(index: int, state: tuple) -> str:
    return f"{index}:{repr(state)}"


def _failure_detail(fork_beat: int, fail: dict | None) -> dict:
    """把求解器的失败摘要转成对外诊断（拍号为全局拍号）。"""
    if fail is None:  # 防御：调用方只在无解时传入
        return {}
    state = fail["stuck_state"]
    return {
        "beat": fork_beat + fail["stuck_idx"],       # 全局拍号
        "route_beat": fail["stuck_idx"] + 1,         # 路线内拍号，1 = 分岔首拍
        "state": list(state),
        **_state_screens(state),
        "required_pages": fail["required_pages"],
        "reason": fail["reason"],
    }
