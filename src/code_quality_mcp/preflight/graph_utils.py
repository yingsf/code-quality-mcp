"""架构依赖图通用算法工具（Tarjan 强连通分量、有界环路提取与外部路径字面量检测）"""

from __future__ import annotations

from collections.abc import Mapping

DEFAULT_MAX_CYCLE_DEPTH = 8
DEFAULT_MAX_CYCLE_STEPS = 5000
DEFAULT_MAX_CYCLES = 50

_USER_OR_TEMP_ROOT_SEGMENTS: frozenset[str] = frozenset({"Users", "home", "tmp"})


def is_external_path_token(candidate: str) -> bool:
    """判断单个字符串片段是否疑似硬编码个人主目录、临时目录或下载目录绝对路径"""
    normalized = candidate.replace("\\", "/")
    is_posix_abs = normalized.startswith("/")
    is_win_abs = len(normalized) >= 3 and normalized[1:3] == ":/"
    if not (is_posix_abs or is_win_abs):
        return False

    parts = [seg for seg in normalized.split("/") if seg]
    if is_posix_abs and len(parts) >= 2 and parts[0] in _USER_OR_TEMP_ROOT_SEGMENTS:
        return True
    if is_win_abs and len(parts) >= 3 and parts[1] in _USER_OR_TEMP_ROOT_SEGMENTS:
        return True
    return "Downloads" in parts[1:]


def extract_external_path_sample(text: str) -> str | None:
    """从文本字面量中提取首个疑似外部硬编码绝对路径样本（最长截断至 80 字符）"""
    for raw_line in text.splitlines():
        for chunk in raw_line.replace('"', " ").replace("'", " ").split():
            cleaned = chunk.strip("(),;[]{}")
            if is_external_path_token(cleaned):
                return cleaned[:80]
    return None


def _pop_scc_component(
    root_node: str,
    tarjan_stack: list[str],
    on_stack: set[str],
) -> list[str]:
    comp: list[str] = []
    while True:
        member = tarjan_stack.pop()
        on_stack.discard(member)
        comp.append(member)
        if member == root_node:
            return sorted(comp)


def _tarjan_visit_component(
    start: str,
    adj: Mapping[str, set[str]],
    *,
    indices: dict[str, int],
    lowlink: dict[str, int],
    tarjan_stack: list[str],
    on_stack: set[str],
    counter: list[int],
    sccs: list[list[str]],
) -> None:
    call_stack: list[tuple[str, list[str], int]] = [(start, sorted(adj.get(start, ())), 0)]
    indices[start] = counter[0]
    lowlink[start] = counter[0]
    counter[0] += 1
    tarjan_stack.append(start)
    on_stack.add(start)

    while call_stack:
        node, neighbors, next_idx = call_stack[-1]
        if next_idx < len(neighbors):
            call_stack[-1] = (node, neighbors, next_idx + 1)
            nbr = neighbors[next_idx]
            if nbr not in indices:
                indices[nbr] = counter[0]
                lowlink[nbr] = counter[0]
                counter[0] += 1
                tarjan_stack.append(nbr)
                on_stack.add(nbr)
                call_stack.append((nbr, sorted(adj.get(nbr, ())), 0))
            elif nbr in on_stack:
                lowlink[node] = min(lowlink[node], indices[nbr])
            continue

        call_stack.pop()
        if call_stack:
            parent = call_stack[-1][0]
            lowlink[parent] = min(lowlink[parent], lowlink[node])
        if lowlink[node] == indices[node]:
            sccs.append(_pop_scc_component(node, tarjan_stack, on_stack))


def find_strongly_connected_components(adj: Mapping[str, set[str]]) -> list[list[str]]:
    """使用迭代版 Tarjan 算法在 O(V + E) 时间内求有向图的全部强连通分量

    采用显式工作栈实现，避免深链图触发 Python 递归深度限制。

    Args:
        adj: 节点到出边邻居集合的邻接表。

    Returns:
        强连通分量列表，每个分量按节点字典序排列。
    """
    all_nodes: set[str] = set(adj.keys())
    for targets in adj.values():
        all_nodes.update(targets)

    counter = [0]
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    tarjan_stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    for start in sorted(all_nodes):
        if start not in indices:
            _tarjan_visit_component(
                start,
                adj,
                indices=indices,
                lowlink=lowlink,
                tarjan_stack=tarjan_stack,
                on_stack=on_stack,
                counter=counter,
                sccs=sccs,
            )

    return sccs


def _canonical_cycle_key(path: list[str]) -> tuple[str, ...]:
    min_idx = min(range(len(path)), key=lambda idx: path[idx])
    return tuple(path[min_idx:] + path[:min_idx])


def _expand_cycle_neighbors(
    start: str,
    path: list[str],
    in_path: set[str],
    neighbors: list[str],
    *,
    seen_canonical: set[tuple[str, ...]],
    cycles_out: list[list[str]],
    stack: list[tuple[str, list[str], set[str]]],
    max_depth: int,
    max_cycles: int,
) -> bool:
    truncated = False
    for nxt in neighbors:
        if nxt == start:
            rotated = _canonical_cycle_key(path)
            if rotated not in seen_canonical:
                seen_canonical.add(rotated)
                cycles_out.append([*rotated, rotated[0]])
                if len(cycles_out) >= max_cycles:
                    return True
        elif nxt not in in_path:
            if len(path) >= max_depth:
                truncated = True
            else:
                stack.append((nxt, [*path, nxt], in_path | {nxt}))
    return truncated


def _search_scc_cycles(
    start: str,
    sub_adj: dict[str, list[str]],
    *,
    seen_canonical: set[tuple[str, ...]],
    cycles_out: list[list[str]],
    budget: list[int],
    max_depth: int,
    max_cycles: int,
) -> bool:
    truncated = False
    # 使用当前路径集合判重而非全局访问集合，避免共享中间节点的两条环路漏报
    stack: list[tuple[str, list[str], set[str]]] = [(start, [start], {start})]

    while stack:
        if len(cycles_out) >= max_cycles or budget[0] <= 0:
            return True
        curr, path, in_path = stack.pop()
        budget[0] -= 1
        hit = _expand_cycle_neighbors(
            start,
            path,
            in_path,
            sub_adj.get(curr, []),
            seen_canonical=seen_canonical,
            cycles_out=cycles_out,
            stack=stack,
            max_depth=max_depth,
            max_cycles=max_cycles,
        )
        truncated = truncated or hit
    return truncated


def _extract_scc_representative_cycles(
    comp: list[str],
    adj: Mapping[str, set[str]],
    target_nodes: set[str],
    *,
    seen_canonical: set[tuple[str, ...]],
    cycles_out: list[list[str]],
    budget: list[int],
    max_depth: int,
    max_cycles: int,
) -> bool:
    comp_set = set(comp)
    touched = sorted(comp_set & target_nodes)
    if not touched:
        return False
    has_self_loop = len(comp) == 1 and comp[0] in adj.get(comp[0], ())
    if len(comp) < 2 and not has_self_loop:
        return False

    sub_adj: dict[str, list[str]] = {
        node: sorted(nbr for nbr in adj.get(node, ()) if nbr in comp_set) for node in comp
    }
    truncated = False
    for start in touched:
        hit_limit = _search_scc_cycles(
            start,
            sub_adj,
            seen_canonical=seen_canonical,
            cycles_out=cycles_out,
            budget=budget,
            max_depth=max_depth,
            max_cycles=max_cycles,
        )
        truncated = truncated or hit_limit
        if len(cycles_out) >= max_cycles or budget[0] <= 0:
            return True
    return truncated


def extract_bounded_cycles(
    adj: Mapping[str, set[str]],
    target_nodes: set[str],
    *,
    max_depth: int = DEFAULT_MAX_CYCLE_DEPTH,
    max_steps: int = DEFAULT_MAX_CYCLE_STEPS,
    max_cycles: int = DEFAULT_MAX_CYCLES,
) -> tuple[list[list[str]], bool]:
    """基于 Tarjan SCC 在有界工作量内提取触及目标节点的代表性循环依赖链

    仅对包含目标节点且规模 >= 2（或存在自环）的强连通分量执行搜索，
    彻底规避无环高分支图的指数路径爆炸，并施加深度、步数与结果数三重硬上限。

    Args:
        adj: 全图有向邻接表。
        target_nodes: 需重点关注的变更节点集合。
        max_depth: 单条简单环的最大节点深度。
        max_steps: 全部环路搜索共享的最大栈展开步数预算。
        max_cycles: 最多返回的唯一代表环路数量。

    Returns:
        二元组 (代表环路列表, 是否触及任一搜索上限而截断)。
    """
    if not adj or not target_nodes:
        return [], False

    sccs = find_strongly_connected_components(adj)
    cycles: list[list[str]] = []
    seen_canonical: set[tuple[str, ...]] = set()
    budget = [max(1, max_steps)]
    truncated = False

    for comp in sccs:
        hit = _extract_scc_representative_cycles(
            comp,
            adj,
            target_nodes,
            seen_canonical=seen_canonical,
            cycles_out=cycles,
            budget=budget,
            max_depth=max_depth,
            max_cycles=max_cycles,
        )
        truncated = truncated or hit
        if len(cycles) >= max_cycles or budget[0] <= 0:
            return cycles, True

    return cycles, truncated
