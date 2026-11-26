"""流量镜像选点求解器。

业务口径
--------
给定最多 12 台路由器的静态路由表与直连邻接，以及两端接入路由器 A、B 和各自
的直连网段 PA、PB：

- 地址对 (a, b)：a 取遍 PA 内地址，b 取遍 PB 内地址；
- 正向 A→B（目的=b）与反向 B→A（目的=a）都按最长前缀匹配（LPM）逐跳转发，
  每一跳都核对直连邻接；
- 两个方向都成功到达对端接入路由器，且途中经过**同一台**采集路由器，
  该地址对才算被这台采集点覆盖；
- 已有采集点覆盖的地址对不计入任何候选的新增量；
- 返回新增覆盖最多的候选与精确对数，并列全部返回；无正增量则无推荐。

为什么不需要逐地址枚举
----------------------
逐跳转发只依赖目的地址在各路由器上的 LPM 结果。把 PA / PB 按**全网所有路由表
出现过的前缀边界**递归二分，切成有限个互不相交的“路由等价类”（canonical
前缀，见 ``ipcore.decompose``）：同一等价类内任意地址在任意设备上的 LPM 结果
完全相同，因而逐跳路径、途经采集点也完全相同。于是：

- 只对每个等价类的一个代表地址做一次逐跳仿真；
- 类内地址数为 2^(32-前缀长)，类对 (X∈PA, Y∈PB) 的地址对数为 |X|×|Y|，
  全部计数都是前缀大小的整数乘加，绝不枚举单个地址，也不把两端前缀分段后
  逐对试配——等价类是 LPM 边界自然切出的符号单元，计数只在类级别聚合。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .ipcore import (
    Prefix,
    RouteTableView,
    contains,
    decompose,
    ip_str,
    parse_prefix,
    prefix_str,
)

MAX_MIRROR_ROUTERS = 12


class MirrorError(ValueError):
    """请求语义非法（区别于 pydantic 的 422 结构错误）。"""


@dataclass
class MirrorHop:
    """一次逐跳转发记录。"""

    node: str
    matched_prefix: str | None
    next_hop: str
    note: str | None = None

    def to_dict(self) -> dict:
        out = {
            "node": self.node,
            "matched_prefix": self.matched_prefix,
            "next_hop": self.next_hop,
        }
        if self.note:
            out["note"] = self.note
        return out


@dataclass
class SimResult:
    """一条单向逐跳仿真的结果。"""

    ok: bool
    reason: str | None  # no_route | loop | bad_next_hop | no_link
    hops: list[MirrorHop] = field(default_factory=list)
    path: list[str] = field(default_factory=list)
    # 途中经过的中间转发路由器（不含起点与终点接入路由器）
    interior: set[str] = field(default_factory=set)


def simulate_to(
    view: RouteTableView,
    source: str,
    target: str,
    dst_addr: int,
    topology: dict[str, set[str]],
) -> SimResult:
    """从 source 向目的地址 dst_addr 逐跳转发，直到到达 target 接入路由器。

    每跳按 LPM 选路，并核对下一跳与当前节点存在直连邻接。返回完整逐跳记录、
    节点路径与途经的中间路由器集合。
    """
    nodes = view.nodes
    hops: list[MirrorHop] = []
    path: list[str] = [source]
    interior: set[str] = set()
    cur = source
    seen: set[str] = set()

    while True:
        if cur in seen:
            hops.append(
                MirrorHop(cur, None, cur, note=f"回到已访问节点 {cur}，形成转发环路")
            )
            return SimResult(False, "loop", hops, path, interior)
        seen.add(cur)

        matched, nh = view.lpm(cur, dst_addr)
        if nh is None:
            hops.append(MirrorHop(cur, prefix_str(matched) if matched else None, ""))
            return SimResult(False, "no_route", hops, path, interior)

        # 下一跳必须是受管路由器：流量在到达对端接入路由器前不得离开园区
        if nh not in nodes:
            hops.append(
                MirrorHop(
                    cur,
                    prefix_str(matched) if matched else None,
                    nh,
                    note=f"下一跳 {nh!r} 不是受管路由器，流量在到达对端接入路由器前离开园区",
                )
            )
            return SimResult(False, "bad_next_hop", hops, path, interior)

        # 核对直连邻接
        if nh not in topology.get(cur, set()):
            hops.append(
                MirrorHop(
                    cur,
                    prefix_str(matched) if matched else None,
                    nh,
                    note=f"{cur} 与 {nh} 无直连邻接",
                )
            )
            return SimResult(False, "no_link", hops, path, interior)

        hops.append(MirrorHop(cur, prefix_str(matched) if matched else None, nh))

        if nh == target:
            path.append(nh)
            return SimResult(True, None, hops, path, interior)

        # nh 是继续转发的中间路由器
        interior.add(nh)
        path.append(nh)
        cur = nh


@dataclass
class ClassInfo:
    """一个路由等价类及其两个方向的仿真结果。"""

    prefix: Prefix
    size: int
    rep_addr: int
    # 以本类为目的网段时：从对端接入路由器朝向本端接入路由器的仿真
    sim: SimResult


def _build_topology(raw: dict[str, list[str]] | None, routers: list[str]) -> dict[str, set[str]]:
    rset = set(routers)
    topo: dict[str, set[str]] = {r: set() for r in routers}
    if not raw:
        raise MirrorError("必须提供 topology 直连邻接关系，否则无法逐跳核对邻接")
    for node, nbrs in raw.items():
        if node not in rset:
            raise MirrorError(f"topology 节点 {node!r} 不在路由表设备列表中")
        for n in nbrs:
            if n not in rset:
                raise MirrorError(
                    f"topology 邻接 {node}->{n} 中 {n!r} 不是受管路由器；"
                    f"镜像选点只在园区路由器之间逐跳，外部名称不能作为邻接"
                )
            topo[node].add(n)
    # 直连链路是双向的：邻接必须双向声明，单向声明视为输入错误而非自动补全
    for u in routers:
        for v in topo[u]:
            if u not in topo[v]:
                raise MirrorError(
                    f"topology 邻接不对称：声明了 {u}->{v}，但缺少反向 {v}->{u}；"
                    f"直连链路须双向声明"
                )
    return topo


def _disjoint(p1: Prefix, p2: Prefix) -> bool:
    return not contains(p1, p2) and not contains(p2, p1)


def evaluate(req) -> dict:
    """执行镜像选点评估，返回可直接序列化的响应字典。"""
    routers = sorted(req.routing_tables)
    if not (1 <= len(routers) <= MAX_MIRROR_ROUTERS):
        raise MirrorError(f"路由器数量必须在 1..{MAX_MIRROR_ROUTERS} 之间")
    rset = set(routers)

    side_a = req.side_a
    side_b = req.side_b
    if side_a.access_router == side_b.access_router:
        raise MirrorError("两端接入路由器必须不同")
    for side in (side_a, side_b):
        if side.access_router not in rset:
            raise MirrorError(f"接入路由器 {side.access_router!r} 不在路由表设备列表中")

    pa = parse_prefix(side_a.connected_prefix)
    pb = parse_prefix(side_b.connected_prefix)
    if not _disjoint(pa, pb):
        raise MirrorError(
            f"两端直连网段 {prefix_str(pa)} 与 {prefix_str(pb)} 必须互不相交"
        )

    # 邻接是逐跳核对的基础，优先校验
    topo = _build_topology(req.topology, routers)

    existing = list(req.existing_collectors)
    if len(set(existing)) != len(existing):
        raise MirrorError("existing_collectors 存在重复采集点")
    for c in existing:
        if c not in rset:
            raise MirrorError(f"已有采集点 {c!r} 不是受管路由器")
        if c in (side_a.access_router, side_b.access_router):
            raise MirrorError(f"采集点 {c!r} 不能是接入路由器")

    candidates = list(req.candidate_mirror_routers)
    if not candidates:
        raise MirrorError("candidate_mirror_routers 至少需要一台候选中间路由器")
    if len(set(candidates)) != len(candidates):
        raise MirrorError("candidate_mirror_routers 存在重复候选")
    for c in candidates:
        if c not in rset:
            raise MirrorError(f"候选镜像路由器 {c!r} 不是受管路由器")
        if c in (side_a.access_router, side_b.access_router):
            raise MirrorError(f"候选 {c!r} 不能是接入路由器，只能是中间路由器")
        if c in existing:
            raise MirrorError(f"候选 {c!r} 已是采集点，不能重复增设")

    tables: dict[str, dict[Prefix, str]] = {
        r: {parse_prefix(p): nh for p, nh in req.routing_tables[r].routes.items()}
        for r in routers
    }
    boundary: set[Prefix] = set()
    for t in tables.values():
        boundary.update(t.keys())
    view = RouteTableView(tables, {r: sorted(v) for r, v in topo.items()})

    # 等价类分解：只按全网路由前缀边界切分，与主机规模无关
    classes_a = decompose(pa, boundary)
    classes_b = decompose(pb, boundary)

    def build_classes(pieces: list[Prefix], src: str, dst_router: str) -> list[ClassInfo]:
        out: list[ClassInfo] = []
        for p in pieces:
            rep = p[0]  # 等价类网络地址作为代表地址
            sim = simulate_to(view, src, dst_router, rep, topo)
            out.append(ClassInfo(prefix=p, size=2 ** (32 - p[1]), rep_addr=rep, sim=sim))
        return out

    # 目的在 A 网段 => 流量从 B 朝 A 转发；目的在 B 网段 => 从 A 朝 B 转发
    info_a = build_classes(classes_a, side_b.access_router, side_a.access_router)
    info_b = build_classes(classes_b, side_a.access_router, side_b.access_router)

    reachable_a = [c for c in info_a if c.sim.ok]
    reachable_b = [c for c in info_b if c.sim.ok]
    bidir_total_pairs = sum(x.size for x in reachable_a) * sum(
        y.size for y in reachable_b
    )

    existing_set = set(existing)

    def pair_covered_by(x: ClassInfo, y: ClassInfo, collector: str) -> bool:
        """类对 (X⊂PA, Y⊂PB) 是否被 collector 双向覆盖。

        正向 A→B 目的=y（存在 y.sim，从 A 出发）；反向 B→A 目的=x（存在 x.sim）。
        """
        fwd = y.sim  # A -> B
        rev = x.sim  # B -> A
        return collector in fwd.interior and collector in rev.interior

    # 已有采集点的并集覆盖（类级别集合运算，不枚举地址）
    existing_pairs: set[tuple[Prefix, Prefix]] = set()
    for x in reachable_a:
        for y in reachable_b:
            if any(pair_covered_by(x, y, c) for c in existing_set):
                existing_pairs.add((x.prefix, y.prefix))
    lookup_a = {c.prefix: c for c in info_a}
    lookup_b = {c.prefix: c for c in info_b}
    existing_covered_pairs = sum(
        lookup_a[xp].size * lookup_b[yp].size for (xp, yp) in existing_pairs
    )

    recommendations: list[dict] = []
    best_new = 0
    for cand in candidates:
        covered_pairs: set[tuple[Prefix, Prefix]] = set()
        for x in reachable_a:
            for y in reachable_b:
                if pair_covered_by(x, y, cand):
                    covered_pairs.add((x.prefix, y.prefix))
        new_pairs = covered_pairs - existing_pairs
        new_count = sum(
            lookup_a[xp].size * lookup_b[yp].size for (xp, yp) in new_pairs
        )
        total_count = sum(
            lookup_a[xp].size * lookup_b[yp].size for (xp, yp) in covered_pairs
        )
        if new_count <= 0:
            continue
        # 取一个新增覆盖类对作为样例（确定性：按前缀数值排序）
        sample_xp, sample_yp = sorted(new_pairs, key=lambda t: (t[0], t[1]))[0]
        sx = lookup_a[sample_xp]
        sy = lookup_b[sample_yp]
        sample = {
            "address_a": ip_str(sx.rep_addr),
            "address_b": ip_str(sy.rep_addr),
            "equivalence_class_a": prefix_str(sx.prefix),
            "equivalence_class_b": prefix_str(sy.prefix),
            # 正向：A -> B，目的地址取 B 类代表地址
            "forward_a_to_b": {
                "destination": ip_str(sy.rep_addr),
                "path": sy.sim.path,
                "hop_by_hop": [h.to_dict() for h in sy.sim.hops],
            },
            # 反向：B -> A，目的地址取 A 类代表地址
            "reverse_b_to_a": {
                "destination": ip_str(sx.rep_addr),
                "path": sx.sim.path,
                "hop_by_hop": [h.to_dict() for h in sx.sim.hops],
            },
        }
        recommendations.append(
            {
                "candidate_router": cand,
                "newly_covered_pairs": new_count,
                "total_covered_pairs": total_count,
                "already_covered_pairs": total_count - new_count,
                "sample_newly_covered_pair": sample,
            }
        )
        best_new = max(best_new, new_count)

    if best_new <= 0:
        return {
            "status": "no_recommendation",
            "router_count": len(routers),
            "equivalence_class_count": {"side_a": len(classes_a), "side_b": len(classes_b)},
            "bidirectional_reachable_pairs": bidir_total_pairs,
            "existing_covered_pairs": existing_covered_pairs,
            "recommendations": [],
            "message": "所有候选镜像路由器都没有正的新增覆盖地址对，无需新增采集点",
            "counting_method": (
                "按全网路由前缀边界将两端网段切分为路由等价类，仅对各类代表地址"
                "逐跳仿真；地址对数按等价类大小（2^(32-前缀长)）的整数乘加聚合，"
                "不逐地址枚举，也不将两端前缀分段逐对试配"
            ),
        }

    # 只保留并列最大值；候选名排序保证输出确定性与并列完整性
    winners = sorted(
        (r for r in recommendations if r["newly_covered_pairs"] == best_new),
        key=lambda r: r["candidate_router"],
    )
    return {
        "status": "ok",
        "router_count": len(routers),
        "equivalence_class_count": {"side_a": len(classes_a), "side_b": len(classes_b)},
        "bidirectional_reachable_pairs": bidir_total_pairs,
        "existing_covered_pairs": existing_covered_pairs,
        "max_newly_covered_pairs": best_new,
        "recommendations": winners,
        "counting_method": (
            "按全网路由前缀边界将两端网段切分为路由等价类，仅对各类代表地址"
            "逐跳仿真；地址对数按等价类大小（2^(32-前缀长)）的整数乘加聚合，"
            "不逐地址枚举，也不将两端前缀分段逐对试配"
        ),
    }
