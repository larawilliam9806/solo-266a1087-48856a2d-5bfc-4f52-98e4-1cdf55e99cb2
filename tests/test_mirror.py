"""流量镜像选点求解器、性质（对照逐地址暴力复核）与 API 测试。"""
from __future__ import annotations

import random
import time

import pytest
from fastapi.testclient import TestClient

from app.ipcore import parse_prefix
from app.main import app
from app.mirror import MirrorError, evaluate, simulate_to
from app.mirror_models import MirrorRequest, MirrorRouteTable, MirrorSide

client = TestClient(app)


# ---------- 测试夹具：两条候选路径 C / D，按 /25 分流 ----------

def _two_path_request(existing=None, candidates=("C", "D")):
    tables = {
        "A": MirrorRouteTable(routes={"10.2.0.0/25": "C", "10.2.0.128/25": "D"}),
        "B": MirrorRouteTable(routes={"10.1.0.0/25": "C", "10.1.0.128/25": "D"}),
        "C": MirrorRouteTable(routes={"10.2.0.0/24": "B", "10.1.0.0/24": "A"}),
        "D": MirrorRouteTable(routes={"10.2.0.0/24": "B", "10.1.0.0/24": "A"}),
    }
    topo = {"A": ["C", "D"], "B": ["C", "D"], "C": ["A", "B"], "D": ["A", "B"]}
    return MirrorRequest(
        routing_tables=tables,
        topology=topo,
        side_a=MirrorSide(access_router="A", connected_prefix="10.1.0.0/24"),
        side_b=MirrorSide(access_router="B", connected_prefix="10.2.0.0/24"),
        existing_collectors=list(existing or []),
        candidate_mirror_routers=list(candidates),
    )


def test_tie_both_candidates_returned_with_exact_counts():
    res = evaluate(_two_path_request())
    assert res["status"] == "ok"
    winners = {r["candidate_router"]: r["newly_covered_pairs"] for r in res["recommendations"]}
    # 每个采集点只覆盖 128×128 个地址对（四分之一的四象限），两者并列
    assert winners == {"C": 128 * 128, "D": 128 * 128}
    assert res["max_newly_covered_pairs"] == 128 * 128
    assert res["bidirectional_reachable_pairs"] == 256 * 256
    # 样例地址对与来回逐跳路径齐全
    rec = next(r for r in res["recommendations"] if r["candidate_router"] == "C")
    sp = rec["sample_newly_covered_pair"]
    assert sp["forward_a_to_b"]["path"] == ["A", "C", "B"]
    assert sp["reverse_b_to_a"]["path"] == ["B", "C", "A"]
    assert [h["node"] for h in sp["forward_a_to_b"]["hop_by_hop"]] == ["A", "C"]
    assert all(h["matched_prefix"] for h in sp["forward_a_to_b"]["hop_by_hop"])


def test_existing_collector_pairs_are_excluded_from_new_count():
    # C 已是采集点：它覆盖的 16384 对计入 existing，D 的新增量不受影响
    res = evaluate(_two_path_request(existing=["C"], candidates=["D"]))
    assert res["status"] == "ok"
    assert res["existing_covered_pairs"] == 128 * 128
    d = res["recommendations"][0]
    assert d["candidate_router"] == "D"
    assert d["newly_covered_pairs"] == 128 * 128
    assert d["already_covered_pairs"] == 0
    assert d["total_covered_pairs"] == 128 * 128


def test_no_recommendation_when_no_positive_increment():
    # 每条双向路径都串接 C、D 两台已有采集点，覆盖全部可达对；旁路 E 不在路径上
    tables = {
        "A": MirrorRouteTable(routes={"10.2.0.0/24": "C"}),
        "B": MirrorRouteTable(routes={"10.1.0.0/24": "D"}),
        "C": MirrorRouteTable(routes={"10.2.0.0/24": "D", "10.1.0.0/24": "A"}),
        "D": MirrorRouteTable(routes={"10.2.0.0/24": "B", "10.1.0.0/24": "C"}),
        "E": MirrorRouteTable(routes={"10.2.0.0/24": "B", "10.1.0.0/24": "A"}),
    }
    req = MirrorRequest(
        routing_tables=tables,
        topology={"A": ["C"], "C": ["A", "D"], "D": ["C", "B"], "B": ["D"], "E": []},
        side_a=MirrorSide(access_router="A", connected_prefix="10.1.0.0/24"),
        side_b=MirrorSide(access_router="B", connected_prefix="10.2.0.0/24"),
        existing_collectors=["C", "D"],
        candidate_mirror_routers=["E"],
    )
    res = evaluate(req)
    assert res["status"] == "no_recommendation"
    assert res["recommendations"] == []
    # C、D 都在唯一的双向路径上，已覆盖全部 256×256 个地址对
    assert res["existing_covered_pairs"] == 256 * 256


def test_chain_topology_both_interior_routers_cover_all_pairs():
    """链状 A-C-D-B：C、D 同时出现在正向与反向路径上，各自覆盖全部双向可达对。"""
    # 物理链路：A-C-D-B 一条链；A->B 走 C->D，B->A 走 D->C
    tables = {
        "A": MirrorRouteTable(routes={"10.2.0.0/24": "C"}),
        "B": MirrorRouteTable(routes={"10.1.0.0/24": "D"}),
        "C": MirrorRouteTable(routes={"10.2.0.0/24": "D", "10.1.0.0/24": "A"}),
        "D": MirrorRouteTable(routes={"10.1.0.0/24": "C", "10.2.0.0/24": "B"}),
    }
    topo = {"A": ["C"], "C": ["A", "D"], "D": ["C", "B"], "B": ["D"]}
    req = MirrorRequest(
        routing_tables=tables, topology=topo,
        side_a=MirrorSide(access_router="A", connected_prefix="10.1.0.0/24"),
        side_b=MirrorSide(access_router="B", connected_prefix="10.2.0.0/24"),
        candidate_mirror_routers=["C", "D"],
    )
    res = evaluate(req)
    # 双向都可达；正向 A->B 路径为 A,C,D,B（含 C、D），反向 B->A 为 B,D,C,A（含 D、C），
    # 两台候选其实都同时出现在两向路径上 => 各自覆盖全部对，而不是零覆盖。
    assert res["bidirectional_reachable_pairs"] == 256 * 256
    assert res["status"] == "ok"
    assert {r["candidate_router"] for r in res["recommendations"]} == {"C", "D"}
    assert all(r["newly_covered_pairs"] == 256 * 256 for r in res["recommendations"])


def test_collector_must_be_on_both_directions_to_cover():
    """正向经过 C、反向不经过 C 时，C 不产生任何覆盖。"""
    # A->B: A-C-B；B->A: B-D-A，两台候选各只在一个方向出现
    tables = {
        "A": MirrorRouteTable(routes={"10.2.0.0/24": "C", "10.1.0.0/24": "D"}),
        "B": MirrorRouteTable(routes={"10.1.0.0/24": "D", "10.2.0.0/24": "C"}),
        "C": MirrorRouteTable(routes={"10.2.0.0/24": "B", "10.1.0.0/24": "A"}),
        "D": MirrorRouteTable(routes={"10.1.0.0/24": "A", "10.2.0.0/24": "B"}),
    }
    topo = {"A": ["C", "D"], "B": ["C", "D"], "C": ["A", "B"], "D": ["A", "B"]}
    req = MirrorRequest(
        routing_tables=tables, topology=topo,
        side_a=MirrorSide(access_router="A", connected_prefix="10.1.0.0/24"),
        side_b=MirrorSide(access_router="B", connected_prefix="10.2.0.0/24"),
        candidate_mirror_routers=["C", "D"],
    )
    res = evaluate(req)
    assert res["bidirectional_reachable_pairs"] == 256 * 256
    assert res["status"] == "no_recommendation"


# ---------- 逐跳失败原因 ----------

def _minimal_request(tables, topo, candidates=("C",)):
    return MirrorRequest(
        routing_tables=tables, topology=topo,
        side_a=MirrorSide(access_router="A", connected_prefix="10.1.0.0/24"),
        side_b=MirrorSide(access_router="B", connected_prefix="10.2.0.0/24"),
        candidate_mirror_routers=list(candidates),
    )


def test_no_link_failure_yields_zero_reachable():
    req = _minimal_request(
        {"A": MirrorRouteTable(routes={"10.2.0.0/24": "C"}),
         "B": MirrorRouteTable(routes={}),
         "C": MirrorRouteTable(routes={"10.2.0.0/24": "B"})},
        {"A": [], "B": ["C"], "C": ["B"]},
    )
    res = evaluate(req)
    assert res["status"] == "no_recommendation"
    assert res["bidirectional_reachable_pairs"] == 0


def test_external_next_hop_treated_as_breaking_path():
    req = _minimal_request(
        {"A": MirrorRouteTable(routes={"10.2.0.0/24": "ISP1"}),
         "B": MirrorRouteTable(routes={}),
         "C": MirrorRouteTable(routes={})},
        {"A": [], "B": [], "C": []},
    )
    res = evaluate(req)
    assert res["bidirectional_reachable_pairs"] == 0
    assert res["status"] == "no_recommendation"


def test_loop_failure_yields_zero_reachable():
    req = _minimal_request(
        {"A": MirrorRouteTable(routes={"10.2.0.0/24": "C"}),
         "B": MirrorRouteTable(routes={}),
         "C": MirrorRouteTable(routes={"10.2.0.0/24": "A"})},
        {"A": ["C"], "B": [], "C": ["A"]},
    )
    res = evaluate(req)
    assert res["bidirectional_reachable_pairs"] == 0


def test_simulate_records_loop_closure_note():
    from app.ipcore import RouteTableView
    tables = {"A": {parse_prefix("10.2.0.0/24"): "C"},
              "C": {parse_prefix("10.2.0.0/24"): "A"}}
    topo = {"A": {"C"}, "C": {"A"}}
    view = RouteTableView(tables, {k: list(v) for k, v in topo.items()})
    sim = simulate_to(view, "A", "B", parse_prefix("10.2.0.0/24")[0], topo)
    assert not sim.ok and sim.reason == "loop"
    assert sim.hops[-1].note and "环路" in sim.hops[-1].note


# ---------- 入参校验（400 / 422） ----------

def test_rejects_more_than_12_routers():
    routers = [f"R{i}" for i in range(13)]
    req = MirrorRequest(
        routing_tables={r: MirrorRouteTable(routes={}) for r in routers},
        topology={r: [] for r in routers},
        side_a=MirrorSide(access_router="R0", connected_prefix="10.0.0.0/24"),
        side_b=MirrorSide(access_router="R1", connected_prefix="10.1.0.0/24"),
        candidate_mirror_routers=["R2"],
    )
    with pytest.raises(MirrorError):
        evaluate(req)


def test_rejects_candidate_equal_to_access_router():
    req = _minimal_request(
        {"A": MirrorRouteTable(routes={}), "B": MirrorRouteTable(routes={})},
        {"A": [], "B": []},
        candidates=("A",),
    )
    with pytest.raises(MirrorError):
        evaluate(req)


def test_rejects_overlapping_side_prefixes():
    req = MirrorRequest(
        routing_tables={"A": MirrorRouteTable(routes={}), "B": MirrorRouteTable(routes={}),
                        "C": MirrorRouteTable(routes={})},
        topology={"A": [], "B": [], "C": []},
        side_a=MirrorSide(access_router="A", connected_prefix="10.0.0.0/23"),
        side_b=MirrorSide(access_router="B", connected_prefix="10.0.1.0/24"),
        candidate_mirror_routers=["C"],
    )
    with pytest.raises(MirrorError):
        evaluate(req)


def test_rejects_candidate_already_collector():
    with pytest.raises(MirrorError):
        evaluate(_two_path_request(existing=["C"], candidates=["C"]))


def test_rejects_unknown_topology_neighbor():
    req = MirrorRequest(
        routing_tables={"A": MirrorRouteTable(routes={}), "B": MirrorRouteTable(routes={})},
        topology={"A": ["GHOST"], "B": []},
        side_a=MirrorSide(access_router="A", connected_prefix="10.0.0.0/24"),
        side_b=MirrorSide(access_router="B", connected_prefix="10.1.0.0/24"),
        candidate_mirror_routers=["B"],
    )
    with pytest.raises(MirrorError):
        evaluate(req)


def test_rejects_asymmetric_topology():
    req = MirrorRequest(
        routing_tables={"A": MirrorRouteTable(routes={}), "B": MirrorRouteTable(routes={}),
                        "C": MirrorRouteTable(routes={})},
        topology={"A": ["C"], "B": [], "C": []},  # 缺少 C->A
        side_a=MirrorSide(access_router="A", connected_prefix="10.0.0.0/24"),
        side_b=MirrorSide(access_router="B", connected_prefix="10.1.0.0/24"),
        candidate_mirror_routers=["C"],
    )
    with pytest.raises(MirrorError, match="邻接不对称"):
        evaluate(req)


def test_rejects_missing_topology():
    req = MirrorRequest.model_construct(
        routing_tables={"A": MirrorRouteTable(routes={}), "B": MirrorRouteTable(routes={})},
        topology=None,
        side_a=MirrorSide(access_router="A", connected_prefix="10.0.0.0/24"),
        side_b=MirrorSide(access_router="B", connected_prefix="10.1.0.0/24"),
        existing_collectors=[],
        candidate_mirror_routers=[],
    )
    with pytest.raises(MirrorError, match="topology"):
        evaluate(req)


def test_api_bad_prefix_returns_422():
    r = client.post("/mirror/evaluate", json={
        "routing_tables": {"A": {"routes": {}}},
        "topology": {"A": []},
        "side_a": {"access_router": "A", "connected_prefix": "10.0.0.1/24"},
        "side_b": {"access_router": "B", "connected_prefix": "10.1.0.0/24"},
        "candidate_mirror_routers": ["A"],
    })
    assert r.status_code == 422


def test_api_semantic_error_returns_400():
    r = client.post("/mirror/evaluate", json={
        "routing_tables": {"A": {"routes": {}}, "B": {"routes": {}}},
        "topology": {"A": [], "B": []},
        "side_a": {"access_router": "A", "connected_prefix": "10.0.0.0/24"},
        "side_b": {"access_router": "B", "connected_prefix": "10.1.0.0/24"},
        "candidate_mirror_routers": ["A"],
    })
    assert r.status_code == 400 and r.json()["status"] == "error"


def test_api_end_to_end_ok_and_constraints():
    res = client.post("/mirror/evaluate", json=_two_path_request().model_dump())
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok" and len(body["recommendations"]) == 2
    c = client.get("/constraints").json()
    assert c["mirror_max_routers"] == 12


# ---------- 性质测试：独立逐地址暴力复核（仅小前缀） ----------

def _brute_force_counts(tables, topo, side_a, side_b, collectors):
    """独立实现：枚举小网段内每个地址对，逐跳仿真，返回各采集点精确覆盖对数。"""
    from app.ipcore import RouteTableView

    parsed = {r: {parse_prefix(p): nh for p, nh in t.routes.items()} for r, t in tables.items()}
    topo_sets = {r: set(n) for r, n in topo.items()}
    view = RouteTableView(parsed, {r: list(v) for r, v in topo_sets.items()})

    def addrs(prefix_text):
        net, length = parse_prefix(prefix_text)
        return [net + i for i in range(2 ** (32 - length))]

    def reach(src, target, dst_addr):
        cur, seen = src, set()
        interior = set()
        while cur not in seen:
            seen.add(cur)
            _, nh = view.lpm(cur, dst_addr)
            if nh is None or nh not in parsed:
                return None
            if nh not in topo_sets[cur]:
                return None
            if nh == target:
                return interior
            interior.add(nh)
            cur = nh
        return None  # loop

    counts = {c: 0 for c in collectors}
    for a in addrs(side_a.connected_prefix):
        rev = reach(side_b.access_router, side_a.access_router, a)
        if rev is None:
            continue
        for b in addrs(side_b.connected_prefix):
            fwd = reach(side_a.access_router, side_b.access_router, b)
            if fwd is None:
                continue
            for c in collectors:
                if c in fwd and c in rev:
                    counts[c] += 1
    return counts


def test_symbolic_counts_match_brute_force_randomized():
    rng = random.Random(20261126)
    # 固定四台路由器 A B C D，随机生成只含 /25、/26 边界的小路由表
    for trial in range(30):
        mid = rng.choice([["C"], ["D"], ["C", "D"]])
        routes_a, routes_b = {}, {}
        # B 侧 10.2.0.0/24 随机在 A 上按 /25 或整段指给中间路由器
        if rng.random() < 0.5:
            for nh in mid:
                routes_a[f"10.2.0.{0 if nh == mid[0] else 128}/25"] = nh
        else:
            routes_a["10.2.0.0/24"] = rng.choice(mid)
        if rng.random() < 0.5:
            for nh in mid:
                routes_b[f"10.1.0.{0 if nh == mid[0] else 128}/25"] = nh
        else:
            routes_b["10.1.0.0/24"] = rng.choice(mid)
        for m in mid:
            tables_m = {"10.2.0.0/24": "B", "10.1.0.0/24": "A"}
            tables = {
                "A": MirrorRouteTable(routes=routes_a),
                "B": MirrorRouteTable(routes=routes_b),
                **{m: MirrorRouteTable(routes=tables_m) for m in mid},
            }
        topo = {"A": list(mid), "B": list(mid)}
        for m in mid:
            topo[m] = ["A", "B"]
        side_a = MirrorSide(access_router="A", connected_prefix="10.1.0.0/24")
        side_b = MirrorSide(access_router="B", connected_prefix="10.2.0.0/24")
        collectors = list(mid)
        existing = collectors[: rng.randint(0, len(collectors))]
        candidate_list = [c for c in collectors if c not in existing]
        if not candidate_list:
            continue  # 全部已是采集点时无候选，跳过该随机分支
        req = MirrorRequest(
            routing_tables=tables, topology=topo, side_a=side_a, side_b=side_b,
            existing_collectors=existing,
            candidate_mirror_routers=candidate_list,
        )
        res = evaluate(req)
        brute = _brute_force_counts(tables, topo, side_a, side_b, collectors)
        existing_set = set(existing)
        # 整体复核：暴力并集 vs 服务输出
        brute_existing = _brute_force_union(tables, topo, side_a, side_b, existing_set)
        assert res["existing_covered_pairs"] == brute_existing
        for rec in res["recommendations"]:
            c = rec["candidate_router"]
            brute_c_union = _brute_force_union(
                tables, topo, side_a, side_b, existing_set | {c}
            )
            assert rec["newly_covered_pairs"] == brute_c_union - brute_existing
            assert rec["total_covered_pairs"] == brute[c]


def _brute_force_union(tables, topo, side_a, side_b, collectors):
    """逐地址枚举的并集覆盖暴力实现，仅用于小前缀性质测试的独立对照。"""
    from app.ipcore import RouteTableView

    if not collectors:
        return 0
    parsed = {r: {parse_prefix(p): nh for p, nh in t.routes.items()} for r, t in tables.items()}
    topo_sets = {r: set(n) for r, n in topo.items()}
    view = RouteTableView(parsed, {r: list(v) for r, v in topo_sets.items()})

    def addrs(text):
        net, length = parse_prefix(text)
        return [net + i for i in range(2 ** (32 - length))]

    def reach(src, target, dst_addr):
        cur, seen = src, set()
        interior = set()
        while cur not in seen:
            seen.add(cur)
            _, nh = view.lpm(cur, dst_addr)
            if nh is None or nh not in parsed or nh not in topo_sets[cur]:
                return None
            if nh == target:
                return interior
            interior.add(nh)
            cur = nh
        return None

    total = 0
    for a in addrs(side_a.connected_prefix):
        rev = reach(side_b.access_router, side_a.access_router, a)
        if rev is None:
            continue
        for b in addrs(side_b.connected_prefix):
            fwd = reach(side_a.access_router, side_b.access_router, b)
            if fwd is None:
                continue
            if any(c in fwd and c in rev for c in collectors):
                total += 1
    return total


def test_large_prefixes_counted_symbolically_without_enumeration():
    """/8 × /8 共 2^48 个地址对：等价类仅 2 个，计数精确且亚秒返回。"""
    tables = {
        "A": MirrorRouteTable(routes={"11.0.0.0/8": "C"}),
        "B": MirrorRouteTable(routes={"10.0.0.0/8": "C"}),
        "C": MirrorRouteTable(routes={"11.0.0.0/8": "B", "10.0.0.0/8": "A"}),
    }
    req = MirrorRequest(
        routing_tables=tables,
        topology={"A": ["C"], "B": ["C"], "C": ["A", "B"]},
        side_a=MirrorSide(access_router="A", connected_prefix="10.0.0.0/8"),
        side_b=MirrorSide(access_router="B", connected_prefix="11.0.0.0/8"),
        candidate_mirror_routers=["C"],
    )
    t0 = time.time()
    res = evaluate(req)
    elapsed = time.time() - t0
    assert res["status"] == "ok"
    assert res["max_newly_covered_pairs"] == 2 ** 48
    assert res["equivalence_class_count"] == {"side_a": 1, "side_b": 1}
    assert elapsed < 2.0


def test_twelve_routers_runtime_bounded():
    routers = [f"R{i}" for i in range(12)]
    # 链式 R0(=A) -> R1 ... -> R10 -> R11(=B)，回程对称
    tables = {}
    for i, r in enumerate(routers):
        routes = {}
        if i == 0:
            routes["10.99.0.0/16"] = routers[1]
        elif i == len(routers) - 1:
            routes["10.0.0.0/16"] = routers[-2]
        else:
            routes["10.99.0.0/16"] = routers[i + 1]
            routes["10.0.0.0/16"] = routers[i - 1]
        tables[r] = MirrorRouteTable(routes=routes)
    topo = {}
    for i, r in enumerate(routers):
        nbrs = []
        if i > 0:
            nbrs.append(routers[i - 1])
        if i < len(routers) - 1:
            nbrs.append(routers[i + 1])
        topo[r] = nbrs
    req = MirrorRequest(
        routing_tables=tables, topology=topo,
        side_a=MirrorSide(access_router="R0", connected_prefix="10.0.0.0/16"),
        side_b=MirrorSide(access_router="R11", connected_prefix="10.99.0.0/16"),
        candidate_mirror_routers=routers[1:-1],
    )
    t0 = time.time()
    res = evaluate(req)
    elapsed = time.time() - t0
    assert res["status"] == "ok"
    # 每台中间路由器都在唯一的双向路径上 => 全部并列，覆盖全部 /16×/16 对
    assert len(res["recommendations"]) == 10
    assert all(r["newly_covered_pairs"] == 2 ** 16 * 2 ** 16 for r in res["recommendations"])
    assert elapsed < 5.0


def test_sample_pair_paths_are_consistent_with_counting_classes():
    res = evaluate(_two_path_request())
    for rec in res["recommendations"]:
        sp = rec["sample_newly_covered_pair"]
        # 样例地址必须落在声明的等价类内
        for addr_key, ec_key in (("address_a", "equivalence_class_a"),
                                 ("address_b", "equivalence_class_b")):
            net, length = parse_prefix(sp[ec_key])
            octets = [int(x) for x in sp[addr_key].split(".")]
            addr = sum(o << (8 * (3 - i)) for i, o in enumerate(octets))
            assert (addr >> (32 - length)) == (net >> (32 - length))
        # 来回路径都经过本候选
        assert rec["candidate_router"] in sp["forward_a_to_b"]["path"]
        assert rec["candidate_router"] in sp["reverse_b_to_a"]["path"]
        # 路径首尾分别是两端接入路由器
        assert sp["forward_a_to_b"]["path"][0] == "A"
        assert sp["forward_a_to_b"]["path"][-1] == "B"
        assert sp["reverse_b_to_a"]["path"][0] == "B"
        assert sp["reverse_b_to_a"]["path"][-1] == "A"
