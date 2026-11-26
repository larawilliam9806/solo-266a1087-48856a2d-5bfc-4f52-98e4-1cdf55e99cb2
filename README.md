# 园区路由器静态路由整表切换排程服务 / 流量镜像选点评估服务

本服务包含两个相互独立、共用同一套 IPv4/LPM 内核的 API：

1. **整表切换排程**（`POST /plan`）：提交新旧两份静态路由表与保通要求，排出批数最少的切换计划。
2. **流量镜像选点**（`POST /mirror/evaluate`）：在候选中间路由器中选出能补上最多**新增双向会话**的镜像采集点。

---

# 一、整表切换排程

值班员提交园区路由器的**新旧两份 IPv4 静态路由表**和一组**保通要求**，服务排出
**批数最少**的整表切换下发计划。

## 业务约束

| 约束 | 取值 |
| --- | --- |
| 换表设备数 | 1 ~ 12 台 |
| 切换粒度 | 每台设备**整表原子切换**（旧表 → 新表，不做条目级增删） |
| 每批设备数 | ≤ 3 台（可通过 `max_batch_size` 收紧） |
| 保通要求 | 每条含：入口路由器、目的 IPv4 网段、指定出口 |
| 正确性口径 | 从开始到完成，**无论同批内哪些设备先换表**，目的网段内**每个地址**都必须按当时的**最长前缀匹配（LPM）**从入口逐跳到达指定出口 |
| 校验方式 | **路由等价类**分解，每个等价类只验一个代表地址，**不逐地址穷举** |
| 无解输出 | 可复现的换表状态、目的地址、失效原因（断路/环路/错误出口/无邻接）与逐跳路径 |

## 为什么“批内任意顺序”是可判定的

一批设备 S 在状态 A 上切换时，S 内设备无论按什么顺序换表，过程中经过的状态
恰好是 `A ∪ T`，其中 T 是 S 的任意子集。因此批次 `A → A∪S` 安全，当且仅当
`A∪S` 的全部子集状态都满足所有保通要求。求解器对每个子集状态都做可行性校验。

## 为什么不用逐地址穷举

把每条保通要求的目的网段，按**全网所有路由表里出现过的前缀边界**递归二分，
切成有限个互不相交的“路由等价类”：

- 同一等价类内不存在任何路由表前缀的边界，因此类内任意地址在任意设备上的
  LPM 结果完全相同；
- 每个等价类只抽一个代表地址做逐跳仿真，即可代表该类内全部地址；
- 等价类数量只与前缀条目数有关（≤ 约 2 × 前缀数 × 32），与网段主机数无关，
  `/8` 这样的大网段也不会放大校验成本。

## 求解算法

1. 位掩码表示换表状态（第 i 位 = 设备 i 已用新表），共 `2^n`（n ≤ 12，即 ≤ 4096）个状态；
2. 状态可行性按掩码缓存，每个状态只仿真一次；
3. BFS 在“批次转移图”上按批数搜索最短路径，同层优先尝试大批次；
4. 起点（全旧表）或终点（全新表）本身不可行时立即返回证据；
5. 搜索不可达时，选取 popcount 最小的不可行状态生成最易复现的证据。

## 目录结构

```
app/
  models.py        排程请求/响应 Pydantic 模型与入参校验
  ipcore.py        IPv4 前缀、LPM、等价类分解、逐跳仿真、证据结构（两 API 共用）
  planner.py       批计划 BFS 求解器
  mirror_models.py 镜像选点请求 Pydantic 模型与入参校验
  mirror.py        镜像选点求解器（等价类双向覆盖计数）
  main.py          FastAPI 路由
tests/             单元/性质/API 测试
examples/          可直接调用的请求样例
Dockerfile, docker-compose.yml, requirements.txt
```

## 启动方式

### docker compose（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000
```

### 本地 Python

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API

- `GET /health` 健康检查
- `GET /constraints` 返回规模与校验口径约束（含两个服务的上限）
- `POST /plan` 提交排程请求
- `POST /mirror/evaluate` 提交流量镜像选点评估请求

### 请求字段

| 字段 | 说明 |
| --- | --- |
| `old_tables` / `new_tables` | 设备名 → 路由表（`{目的网段: 下一跳}`），两边设备集合必须一致 |
| `requirements` | 保通要求数组：`entry_router` / `dst_prefix` / `exit_node` |
| `topology` | 可选，路由器直连邻接；提供后会校验下一跳是否有直连链路。出口名（非路由器）不要写进 topology |
| `max_batch_size` | 可选，1~3，默认 3 |

下一跳取值约定：值为受管路由器名时表示转发到该路由器；否则视为直连出口/接口名
（如 `ISP1`），流量在该跳离开园区。

### 可行响应示例

```bash
curl -s -X POST http://localhost:8000/plan \
  -H 'Content-Type: application/json' \
  -d @examples/solvable.json
```

```json
{
  "status": "ok",
  "device_count": 2,
  "batch_count": 2,
  "max_batch_size": 3,
  "batches": [
    {"batch": 1, "devices": ["B"]},
    {"batch": 2, "devices": ["A"]}
  ],
  "equivalence_class_count": 1,
  "states_checked": 4,
  "note": "批次内任意先后换表顺序均满足全部保通要求；每等价类只验证一个代表地址"
}
```

### 无解响应示例（环路）

```bash
curl -s -X POST http://localhost:8000/plan \
  -H 'Content-Type: application/json' \
  -d @examples/unsat-loop.json
```

`witness` 给出复现所需的全部信息：

- `switched_devices`：切到新表的设备（其余保持旧表）
- `dst_address` + `dst_equivalence_class`：发流目的地址及其所属等价类
- `reason`：`loop` / `no_route` / `wrong_exit` / `no_link`
- `hop_by_hop`：每跳节点、命中的 LPM 前缀、下一跳；环路附闭合说明
- `reproduction`：三步中文复现指引

---

# 二、流量镜像选点评估

园区准备再开一处流量镜像，运维要知道在哪台候选中间路由器上增设采集点，能补上
最多的**新增双向会话**。服务按全网静态路由与直连邻接做逐跳仿真，返回新增覆盖
最多的候选与**精确地址对数**；并列候选全部返回，没有正增量则报告无推荐。

## 覆盖口径

- 从两端直连网段各取一个地址组成地址对 `(a∈PA, b∈PB)`；
- **正向 A→B**（目的=b）与**反向 B→A**（目的=a）都按最长前缀匹配逐跳转发，
  每一跳都核对下一跳与当前路由器存在**直连邻接**；
- 两个方向都成功到达对端接入路由器，且途中经过**同一台**采集路由器，
  该地址对才算被这台采集点覆盖；
- 已有采集点覆盖的地址对（多台采集点取并集）**不计入**任何候选的新增量；
- 转发途中若出现无匹配路由、环路、下一跳不是受管路由器（流量提前出园）、
  或下一跳无直连邻接，则该方向失败，相应地址对不计入覆盖。

## 为什么不需要逐地址枚举

逐跳转发只依赖目的地址在各路由器上的 LPM 结果。把两端网段 `PA`、`PB` 按
**全网所有路由表里出现过的前缀边界**递归二分，切成有限个互不相交的
“路由等价类”（canonical 前缀，复用 `ipcore.decompose`）：

- 同一等价类内任意地址在任意设备上的 LPM 结果完全相同，逐跳路径与途经采集点也相同；
- 每个等价类只抽一个代表地址做一次逐跳仿真；
- 类内地址数为 `2^(32-前缀长)`，类对 `(X⊂PA, Y⊂PB)` 的地址对数为 `|X|×|Y|`，
  所有计数都是前缀大小的**整数乘加聚合**。

因此既不逐地址枚举，也不把两端前缀分段后逐对试配——等价类是 LPM 边界自然切出
的符号单元，计数只在类级别进行。`/8 × /8`（2^48 对）这类大网段也只产生 2 个
等价类，亚秒返回精确值。

## 请求字段（`POST /mirror/evaluate`）

| 字段 | 说明 |
| --- | --- |
| `routing_tables` | 路由器名 → 路由表（`{目的 IPv4 网段: 下一跳路由器名}`），1 ~ 12 台 |
| `topology` | 路由器直连邻接（`节点: [邻居...]`），逐跳每一跳都会核对；直连链路按无向语义处理，须双向声明，单向声明返回 `400` |
| `side_a` / `side_b` | 各含 `access_router`（接入路由器）与 `connected_prefix`（其直连 IPv4 网段），两网段须互不相交 |
| `existing_collectors` | 已有采集点路由器名数组（可为空），不能是接入路由器 |
| `candidate_mirror_routers` | 可增设镜像的中间路由器数组（至少 1 台），不能是接入路由器、也不能与已有采集点重复 |

语义非法（未知路由器、候选=接入路由器、网段重叠、邻接引用外部名称等）返回 `400`；
结构/网段格式非法由 pydantic 返回 `422`。

## 响应

### 有正增量（并列候选全部返回）

```bash
curl -s -X POST http://localhost:8000/mirror/evaluate \
  -H 'Content-Type: application/json' \
  -d @examples/mirror-tie.json
```

```json
{
  "status": "ok",
  "router_count": 4,
  "equivalence_class_count": {"side_a": 2, "side_b": 2},
  "bidirectional_reachable_pairs": 65536,
  "existing_covered_pairs": 0,
  "max_newly_covered_pairs": 16384,
  "recommendations": [
    {
      "candidate_router": "C",
      "newly_covered_pairs": 16384,
      "total_covered_pairs": 16384,
      "already_covered_pairs": 0,
      "sample_newly_covered_pair": {
        "address_a": "10.1.0.0",
        "address_b": "10.2.0.0",
        "equivalence_class_a": "10.1.0.0/25",
        "equivalence_class_b": "10.2.0.0/25",
        "forward_a_to_b": {
          "destination": "10.2.0.0",
          "path": ["A", "C", "B"],
          "hop_by_hop": [
            {"node": "A", "matched_prefix": "10.2.0.0/25", "next_hop": "C"},
            {"node": "C", "matched_prefix": "10.2.0.0/24", "next_hop": "B"}
          ]
        },
        "reverse_b_to_a": {
          "destination": "10.1.0.0",
          "path": ["B", "C", "A"],
          "hop_by_hop": [
            {"node": "B", "matched_prefix": "10.1.0.0/25", "next_hop": "C"},
            {"node": "C", "matched_prefix": "10.1.0.0/24", "next_hop": "A"}
          ]
        }
      }
    }
  ],
  "counting_method": "按全网路由前缀边界将两端网段切分为路由等价类……不逐地址枚举，也不将两端前缀分段逐对试配"
}
```

每个推荐都附一对**新覆盖地址**及其**来回逐跳路径**（含每跳命中的 LPM 前缀与下一跳）。

### 无正增量

```bash
curl -s -X POST http://localhost:8000/mirror/evaluate \
  -H 'Content-Type: application/json' \
  -d @examples/mirror-no-recommendation.json
```

```json
{
  "status": "no_recommendation",
  "router_count": 5,
  "equivalence_class_count": {"side_a": 1, "side_b": 1},
  "bidirectional_reachable_pairs": 65536,
  "existing_covered_pairs": 65536,
  "recommendations": [],
  "message": "所有候选镜像路由器都没有正的新增覆盖地址对，无需新增采集点"
}
```

## 测试

```bash
python -m pytest tests/ -q
```

排程部分覆盖：等价类分解的随机性质（类内 LPM 恒等、并集全覆盖）、批次全部内部
子集的独立复核、最短批数、批大小上限、12 台规模性能（< 10s）、断路/环路/错误
出口/无邻接证据、证据可独立重放、FastAPI 端到端与 400/422 校验。

镜像选点部分覆盖：并列候选与精确计数、已有采集点并集剔除、无正增量报告、
正反向路径不对称时的覆盖判定、断路/环路/无邻接/出园失败原因、`/8 × /8`
（2^48 对）符号化计数与 12 台规模性能、以及用**逐地址暴力枚举**对小网段做的
随机性质对照（符号计数必须与暴力结果完全一致）、FastAPI 端到端与 400/422 校验。
