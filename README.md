# DTB 槽位派生与核验服务（v17 Flat Device Tree）

机箱按槽位派生 v17 `.dtb` 时，坏包、块越界/重叠、令牌错配、字符串未闭合、断尾以及
总线启停导致的地址冲突都会让下游拿到非法或冲突的设备树。本项目提供一个**零第三方依赖**
（仅 Python 3.11 标准库）的设备树核验与槽位派生 HTTP 服务，并可用 **Docker Compose** 一键启动。

- 内置 8 个确定性样本（目录共 10 个 ID，其中规模样本有 3 个别名）：
  1 个丰富合法机箱底座、1 个最小合法样本、**1 个同规格规模样本 `valid-v17-16bus-128dev`
  （16 总线 × 128 外设 = 2048 个启用 reg、唯一非零 phandle、不重叠 reg、启用 `/memory`
  2 GiB 内含启用的 2 MiB firmware 区，按 32 槽并发负载布局共享/独占保留区）**，以及 5 类坏样本。
  规模样本同时由 `scripts/gen_large_sample.py` 导出为 `samples/valid-v17-16bus-128dev.dtb`（附 spec JSON）。
- 校验头部与三个块（memory reservation / structure / strings）的对齐、越界、重叠；
  节点闭合；同级节点名唯一；属性名唯一；`phandle` 合法（u32 非 0）且全局唯一。
- 所有诊断都带**绝对字节偏移 `offset` 与原因 `reason`**；校验/订单失败时**原状态不变**，
  服务进程继续运行；多线程并发下绑解槽、查询、订单零 5xx。
- 按父节点 `#address-cells/#size-cells`（1 或 2 单元，缺省按 libfdt 约定为 1/1）
  解码子节点 `reg` 的正长、无溢出区间；节点自身与任一祖先 `status` 恰为 `disabled` 时停用。
- 槽位绑定底座后，可在**单个原子订单**内增/改属性、改 `status`、登记带名
  `shared`/`exclusive` 保留区；任一规则冲突则**整单拒收**；跨槽仲裁在同一把
  串行化临界区内完成“检查 + 提交”，并发冲突不会有两个区域同时落库。
- 跨槽仲裁：同名共享区跨槽必须完全一致（同区间同模式）；异名或含独占的区域跨槽不得重叠；
  槽内保留区必须落在启用的 `/memory` reg 内，且不得与其余启用节点 reg 重叠。
- 解绑即释放；在用底座禁止删除（409）。
- 导出合法 v17 `.dtb`：未改项**原序原字节**保留（token 跨度直接拷贝），改项就地重编码、
  新属性名追加到 strings 块；无改动槽位直接回传底座原始字节；导出物重建底座后逻辑一致、
  可再次导出且字节稳定。工作集只持有底座原始字节与槽位的少量变更描述，
  不会按属性值大小为每个槽位复制整棵树。
- **双引擎热切换**：默认 `baseline`（原始直算实现，性能与行为基准）；`optimized`
  以不可变提交快照、预序列化视图、内容寻址校验缓存与扫描线地址图加速读/订单/导出。
  两引擎共用同一份 Store 状态与同一套编解码/校验/仲裁代码，因此对 status/reg/phandle
  改删产生的报错偏移与导出 `.dtb` **逐字节一致**；`POST /api/v1/diagnostics/mode`
  可在不重启（PID 不变）、在途请求不失败、已提交状态延续的前提下热切或回退。
- **只读诊断 API** `GET /api/v1/diagnostics` 返回 PID、当前模式、在途数、请求/5xx/拒单计数、
  解析/仲裁/导出（及订单/视图/底座详情）耗时的 count/avg/p50/p95/max、RSS 与状态计数；
  `POST /api/v1/diagnostics/reclaim` 可触发 GC + `malloc_trim` 归还空闲堆页。

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000
curl -s http://localhost:8000/healthz
# {"status":"ok","service":"dtb-slot-derive","version":"1.0.0"}
```

- 主机端口可用 `PORT=8080 docker compose up --build` 改映射（容器内始终监听 8000）。
- 浏览器打开 `http://localhost:8000/ui` 得到可视化核验/派生控制台；`/` 是自描述 API 目录，
  `/openapi.json` 是 OpenAPI 描述。
- 内置冒烟脚本（容器起来后在宿主机运行）：`python3 scripts/smoke.py http://localhost:8000`。

### 本地直接运行（无需安装依赖）

```bash
python3 -m dtbsvc.cli serve --host 0.0.0.0 --port 8000
# 或：PORT=8000 DTB_MAX_BODY_MB=128 python3 -m dtbsvc.cli serve
```

其他 CLI：

```bash
python3 -m dtbsvc.cli samples --json          # 列出内置样本
python3 -m dtbsvc.cli check-samples           # 对全部样本跑核验（CI 用，退出码非 0 即失败）
python3 -m dtbsvc.cli validate path/to/x.dtb  # 命令行核验单个文件（坏文件退出码 2）
python3 -m dtbsvc.cli export-samples ./samples # 把内置样本写成 .dtb 文件
```

### 测试

```bash
python3 -m unittest tests.test_all -v        # 34 个用例：编解码/偏移/地址语义/导出保持/全 API 与冲突矩阵
python3 -m unittest tests.test_optimized -v   # 规模样本、诊断/热切换、双模式等价、32 槽并发一致性
python3 -m unittest discover -s tests -v      # 全部用例
```

规模性能基准（对运行中的服务，默认打 8000；可分别指向 baseline/optimized 两个实例做比值）：

```bash
python3 scripts/bench_large.py http://127.0.0.1:8012 \
  --baseline-url http://127.0.0.1:8011
```

`scripts/smoke.py` 在容器起来后做端到端冒烟（含 `/diagnostics` 契约与幂等模式调用）：

```bash
python3 scripts/smoke.py http://localhost:8000
```

离线生成同规格样本文件：

```bash
python3 scripts/gen_large_sample.py samples   # 生成 samples/valid-v17-16bus-128dev.dtb + .spec.json
```

## API 约定

- 规范前缀 `/api/v1`；同时支持不带前缀的等价路由（如 `/bases`）与 `/api/...`。
- 请求/响应默认 JSON；`.dtb` 下载端点返回 `application/octet-stream`。
- 错误统一形状：

```json
{ "ok": false,
  "error": { "code": "order_rejected", "message": "order rejected as a whole; slot state is unchanged" },
  "errors": [ { "code": "shared_region_inconsistent", "offset": 1234, "reason": "...", "details": { } } ] }
```

HTTP 状态：`200/201` 成功；`400` 请求格式错误；`404` 资源不存在；`409` 底座在用；
`413` 体过大；`422` DTB 核验失败或订单冲突（`errors` 给出全部已收集问题）。

### 1. 内置样本

| sample_id | 类别 | 预期主要诊断码 |
|---|---|---|
| `valid-v17` | 合法丰富机箱底座（2/1 单元 reg、status 链、7 个唯一 phandle、mem-rsv） | 无 |
| `valid-minimal` | 最小合法 v17 | 无 |
| `bad-magic` | 坏魔数（offset 0 被改成 `0x12345678`） | `bad_magic` @0 |
| `bad-block-overlap` | strings 块落入 structure 块且越界 | `block_overlap`、`block_out_of_bounds` |
| `bad-token` | 结构流出现非法令牌 `0x00000007` | `invalid_token` @64、`node_not_closed` |
| `bad-string-unterminated` | strings 块属性名无 NUL | `string_unterminated` @88 |
| `bad-truncated-tail` | 结构块中途断尾（总长仍在头里） | `blob_truncated` @82、`truncated_token` @80、`node_not_closed` |

```bash
curl -s http://localhost:8000/api/v1/samples | python3 -m json.tool
curl -s http://localhost:8000/api/v1/samples/bad-magic/report | python3 -m json.tool
curl -OJ http://localhost:8000/api/v1/samples/valid-v17/dtb
```

### 2. 无状态核验（不建底座）

三种入参：原始字节、multipart 文件、JSON（`sample_id` / `data_b64` / `data_hex` / `data[]`）。

```bash
curl -s -X POST http://localhost:8000/api/v1/validate \
  --data-binary @bad-magic.dtb -H 'Content-Type: application/octet-stream' | python3 -m json.tool

curl -s -X POST http://localhost:8000/api/v1/validate -H 'Content-Type: application/json' \
  -d '{"sample_id":"bad-token"}'
```

### 3. 建底座 / 管理底座

```bash
# 选样本建底座
curl -s -X POST http://localhost:8000/api/v1/bases -H 'Content-Type: application/json' \
  -d '{"sample_id":"valid-v17","name":"chassis-main"}'

# 上传文件建底座（multipart）
curl -s -X POST http://localhost:8000/api/v1/bases -F 'file=@my.dtb' -F 'name=my-base'

# 原始字节上传
curl -s -X POST 'http://localhost:8000/api/v1/bases?name=my-base' \
  --data-binary @my.dtb -H 'Content-Type: application/octet-stream'

curl -s http://localhost:8000/api/v1/bases            # 列表（含 slot_count/in_use）
curl -s http://localhost:8000/api/v1/bases/<base_id>  # 详情：header/三块/树/地址图/phandle
curl -OJ http://localhost:8000/api/v1/bases/<base_id>/dtb
curl -X DELETE http://localhost:8000/api/v1/bases/<base_id>   # 在用 -> 409 base_in_use
```

`POST /bases` 只有在完整核验通过后才落库；坏样本返回 422 且不会产生底座。

### 4. 绑定槽位与原子订单

```bash
curl -s -X POST http://localhost:8000/api/v1/bases/<base_id>/slots \
  -H 'Content-Type: application/json' -d '{"slot_id":"slot-0"}'
```

订单端点：`POST /api/v1/slots/<slot_id>/orders`（提交）与 `/dry-run`（只预检不提交）。
`operations` 支持：

- `set_property`：`{op, node:"/绝对路径", name:"属性名", value:<值描述符>}`（存在即改、不存在即增）。
- `set_status`：`{op:"set_status", node, status:"okay|disabled|..."}`。
- `remove_property`：删除底座原有属性（导出时跳过其原始 token 跨度）或本槽新增属性。
- `put_reservation`：`{op, name, mode:"shared|exclusive", start, size}`（也可用 `end` 代替 `size`；
  整数支持十进制或 `0x` 十六进制字符串）。
- `remove_reservation`、`reset`（清空本槽全部变更与保留区）。

值描述符：字符串直接给 JSON 字符串（按 DT 约定补 NUL）；整数列表为 u32 单元；
也支持 `{"type":"u32","values":[...]}`、`{"type":"u64",...}`、
`{"type":"string","value":"..."}`、`{"type":"strings","values":[...]}`、
`{"type":"bytes","hex":"..."}` 或 `{"base64":"..."}`。

完整示例：

```bash
curl -s -X POST http://localhost:8000/api/v1/slots/slot-0/orders \
  -H 'Content-Type: application/json' -d '{
  "operations": [
    {"op":"set_status","node":"/soc@10000000/i2c@10030000","status":"disabled"},
    {"op":"set_property","node":"/","name":"chassis-policy",
     "value":{"type":"string","value":"dual-slot"}},
    {"op":"put_reservation","name":"dma-pool","mode":"shared",
     "start": 3523215360, "size": 16777216}
  ]}'
# 0x82000000 = 3523215360 ; 0x01000000 = 16777216
```

冲突判定（在候选状态上一次性收集全部错误，任一错误即 422 且不提交）：

| 规则 | 错误码 |
|---|---|
| 保留区区间非法（size≤0、u64 回绕等） | `reservation_non_positive` / `reservation_overflow` |
| 父单元宽度不是 1/2 或 reg 长度/项非法 | `unsupported_cell_width` / `malformed_reg` / `reg_zero_length` / `reg_overflow` |
| 无启用 `/memory` 或保留区不在其 reg 并集内 | `no_enabled_memory` / `reservation_outside_memory` |
| 与其他启用节点 reg 重叠 | `reservation_overlaps_node_reg`（带节点路径与 reg 偏移） |
| 同槽异名区重叠 | `slot_reservation_overlap` |
| 同名共享跨槽区间不一致 | `shared_region_inconsistent` |
| 异名跨槽重叠 | `different_named_region_overlap` |
| 独占区与任何跨槽区域重叠（含同名/模式不一致） | `exclusive_region_overlap` |

查看与导出：

```bash
curl -s http://localhost:8000/api/v1/slots/slot-0                 # 变更/保留区/有效地址图
curl -s http://localhost:8000/api/v1/bases/<base_id>/reservations # 全槽保留区与冲突视图
curl -OJ http://localhost:8000/api/v1/slots/slot-0/dtb           # 导出派生 .dtb
curl -s http://localhost:8000/api/v1/slots/slot-0/export | python3 -m json.tool  # base64 + sha256
curl -X DELETE http://localhost:8000/api/v1/slots/slot-0         # 解绑释放
```

### 5. 只读诊断与模式热切换

```bash
curl -s http://localhost:8000/api/v1/diagnostics | python3 -m json.tool
```

返回（节选）：

```json
{
  "pid": 2469,
  "mode": "optimized",
  "available_modes": ["baseline", "optimized"],
  "in_flight": 0,
  "requests_total": 1284,
  "status_counts": {"2xx": 1200, "4xx": 80, "5xx": 0},
  "errors": {"server_5xx": 0, "order_rejected_422": 74,
             "validation_rejected_422": 3, "total_error_responses": 83},
  "error_count": 0,
  "timings_ms": {
    "parse":       {"count": 53, "avg_ms": 147.1, "p95_ms": 558.4, "max_ms": 901.9},
    "arbitration": {"count": 104, "avg_ms": 26.5,  "p95_ms": 99.2,  "max_ms": 395.3},
    "export":      {"count": 104, "avg_ms": 10.8,  "p95_ms": 24.2,  "max_ms": 297.6}
  },
  "stages_by_mode_ms": { "baseline": { ... }, "optimized": { ... } },
  "state": {"bases": 1, "slots": 32, "samples": 10},
  "memory": {"rss_bytes": 168_548_352, "rss_mib": 160.7},
  "uptime_seconds": 412.3
}
```

切换引擎（无需重启；`rollback`/`revert`/`default` 是 `baseline` 的别名，
`fast`/`opt`/`turbo` 是 `optimized` 的别名）：

```bash
curl -s -X POST http://localhost:8000/api/v1/diagnostics/mode \
  -H 'Content-Type: application/json' -d '{"mode":"optimized"}'
curl -s -X POST http://localhost:8000/api/v1/diagnostics/mode \
  -H 'Content-Type: application/json' -d '{"mode":"rollback"}'
```

响应含 `previous_mode`、`mode`、`pid`（与进程 PID 一致，切换前后不变）、
`in_flight` 与切换后的完整诊断快照。非法模式返回 `400 bad_mode`。

- 两个引擎共用同一个 `Store`（底座/槽位/保留区）与同一套
  `_apply_operations` / `render_derived` / `parse_document` / 冲突规则；
  `optimized` 只替换：扫描线地址图（输出与朴素 O(N²) 逐对扫描同序等价）、
  候选校验的内容寻址 LRU、槽位提交版本的预序列化视图与导出字节缓存、
  读路径的短临界区。因此同一订单在两模式下的 `errors[].code/offset/reason/details`
  与导出 `.dtb` 逐字节相同（`tests/test_optimized.py::TestModeEquivalenceLarge`
  对 status/reg/phandle 改删矩阵与 32 槽全量工作负载做了断言）。
- 并发正确性：订单在**每槽锁**内做候选准备；跨槽仲裁与 COW 提交在共享
  `Store.lock` 同一临界区内完成，并发冲突整单拒收且跨槽不可能同时落库；
  读端点返回不可变版本快照，单次 GET/导出只见一个已提交版本。
- 内存卫生：Docker 镜像/compose 设置 `MALLOC_ARENA_MAX=2` 抑制多线程 glibc
  arena 膨胀；`GET /diagnostics` 会先做 `gc.collect()` + `malloc_trim(0)`
  再读 RSS；`POST /diagnostics/reclaim` 可手动回收。

### 6. 规模样本与验收性能（本机 2 vCPU 配额环境实测）

`valid-v17-16bus-128dev`：257 KiB、2069 节点、10354 属性、2065 个唯一 phandle、
2050 个 reg 区间（16×128 外设 + 2 GiB `/memory` + 2 MiB firmware），全部合法。

在同一台 2-CPU 配额、与压测客户端同容器的环境中，`scripts/bench_large.py`
对该样本绑 32 槽并并发提交“停一条总线 + 同一 shared 池 + 每槽一个独占区”：

| 指标 | baseline | optimized | 目标 |
|---|---:|---:|---:|
| 32 并发订单整批墙钟 / 单请求最大 | ~26.8 s / ~26.8 s | ~2.4–2.8 s / ≤ ~2.8 s | 单 ≤3 s 且 ≤ 基线 1/10 |
| 查单槽 `GET /slots/{id}` | ~0.81 s（缓存重算） | ~1.1 ms（版本快照） | ≤120 ms |
| 预检 `POST /slots/{id}/dry-run` | ~0.83 s | ~9–20 ms（命中候选缓存更低） | ≤120 ms |
| 导出 `GET /slots/{id}/dtb` | ~5.5 ms | ~1 ms（提交版本字节） | ≤120 ms |
| 槽列表 `GET /slots?base_id=`（32 完整视图，~18.7 MiB） | ~26.4 s | ~0.25–0.4 s | ≤1 s |
| 底座详情 `GET /bases/{id}` | ~0.98 s | ~0.06–0.09 s（建底座时预热） | ≤200 ms |

压测期间两模式均 `server_5xx=0`；混合绑解槽/读写/热切换压力下零 5xx、
导出 sha256 与 `/export` 一致且导出物始终可解析。内存：空闲进程 RSS ~23 MiB；
optimized 工作集加速缓存（32 槽视图/导出字节、内容校验 LRU、底座详情）约数十 MiB，
诊断读取触发回收后压测后 RSS 可回落到 ~100 MiB 量级（含解释器与分配器保留），
增量在 64 MiB 预算内由有界缓存 + arena 限制 + 回收保证。

## 内置样本底座的地址布局（用于手工验证）

`valid-v17`（根 `#address-cells=<2> #size-cells=<2>`）：

- `/memory@80000000`：`reg = <0x0 0x80000000 0x0 0x40000000>` → 启用区间 `[0x80000000, 0xc0000000)`（1 GiB）。
- `/firmware@80000000`：`[0x80000000, 0x80200000)`，启用——保留区若压到该区域会被拒。
- `/cpus` 为 1 地址单元、0 大小单元；`cpu@0` okay（phandle 1），`cpu@1` **disabled**（phandle 2，不产生区间）。
- `/soc@10000000`（1/1 单元）下：`uart@10000000 [0x10000000,0x10001000)` okay、
  `ethernet@10010000 [0x10010000,0x10012000)` okay、`spi@10020000` **disabled**、
  `i2c@10030000 [0x10030000,0x10031000)` okay、`intc@10040000` phandle `0x20`（uart 的
  `interrupt-parent` 指向它，引用完整）。
- `/slot-bays`（1/1）：`slot@0 [0,0x10000)`、`slot@1 [0x10000,0x20000)`，均 okay。
- mem-rsv 块含一条 `(0x80000000, 0x200000)` 条目加 `(0,0)` 终止符。

推荐的正向保留区示例：`dma-pool` shared `start=0x82000000 size=0x01000000`
（位于空闲 RAM，避开 firmware）；第二个槽以**相同名称相同区间**加入即一致放行。

## 实现要点

```
dtbsvc/
  dtbformat.py  FDT 常量/大端编解码、值描述符、声明式 Builder、块装配、字节保持重写导出器
  dtbparse.py   韧性解析器 + 头/三块校验 + 闭合/命名/phandle 校验 + reg 地址图与启用判定
  addrfast.py   optimized 模式的扫描线地址图（与朴素 O(N²) 同序等价的重叠对）
  samples.py    10 个确定性样本 ID（7 类内容，含 16×128 规模样本与别名）
  engine.py     基线 Store、底座/槽位生命周期、候选态原子订单、跨槽冲突仲裁、视图序列化
  fastengine.py optimized 引擎：每槽锁、内容寻址校验 LRU、不可变版本快照/预序列化视图
  runtime.py    Service 门面：baseline/optimized 分派、热切换、请求指标生命周期、RawJson
  metrics.py    线程安全计数器与阶段耗时统计（avg/p50/p95/max）、RSS 读取与堆回收
  api.py        stdlib ThreadingHTTPServer 路由、JSON/原始字节/multipart、错误契约、/ui 控制台
  cli.py        serve / validate / samples / export-samples / check-samples（serve 支持 --mode）
  web/index.html 无外部依赖的单页核验控制台（含诊断/模式切换面板）
tests/test_all.py        34 个 unittest（含真实 HTTP 服务器与完整冲突矩阵）
tests/test_optimized.py  规模样本、诊断/热切换、双模式等价、32 槽并发与快照一致性
scripts/smoke.py         对运行中服务的端到端冒烟（含诊断契约）
scripts/bench_large.py   16×128 样本 32 槽并发性能基准（可对比两模式实例）
scripts/gen_large_sample.py  导出规模样本 .dtb + spec.json 到 samples/
Dockerfile / docker-compose.yml / .dockerignore / requirements.txt
```

- **偏移可复现**：坏样本由字节级构造，例如 `bad-token` 的非法令牌固定在结构块偏移 8
  （文件偏移 64），`bad-string-unterminated` 的未闭合名字固定在 strings 块起点（文件偏移 88）。
- **原子性**：订单先在候选 `changes/reservations` 副本上完成编码、渲染、重解析与全部规则校验；
  只有零错误才替换槽位状态。失败请求不触碰 Store，也不保留候选对象。
- **双引擎等价**：`baseline` 直接走 `engine._process_order`（全局可重入锁覆盖整单，
  每次重解析 + O(N²) 地址图 + 即时视图），是性能与行为基准；`optimized` 复用完全相同的
  操作应用、渲染器、解析器与规则函数，仅以 `addrfast` 扫描线、内容校验 LRU、
  每槽锁 + 全局仲裁临界区、提交版本缓存替换热点。两模式产出的错误字典与导出字节由
  `tests/test_optimized.py` 差分断言。
- **字节保持**：导出器按原始 token 流逐项遍历；未改的 `FDT_BEGIN_NODE` 名字域、`FDT_PROP`
  完整跨度（token+len+nameoff+value+padding）、`FDT_END_NODE/FDT_END/NOP` 均从原 blob 切片复制；
  改名不需要（属性名是键的一部分），新名字追加到原 strings 块之后，因此旧 `nameoff` 全部不变。
- **内存策略**：底座字节只存一份；槽位只存变更值（通常很小）；大属性的值在 API 描述中
  单元数组按 64 项截断（`hex` 仍为完整载荷）；导出用单个 `bytearray` 顺序装配，
  测试 `test_large_property_does_not_break_export_and_preserves_bytes` 用 4 MiB 属性验证。
  optimized 的读缓存为有界 LRU/按版本字节缓存，Docker 设 `MALLOC_ARENA_MAX=2`，
  诊断接口可触发堆回收。
- 服务为多线程 HTTP（`ThreadingHTTPServer` 子类，listen backlog 256，daemon 线程）；
  注册表增删与跨槽仲裁由可重入锁/每槽锁保护，读路径使用不可变快照，
  单个请求内的解析异常被捕获并返回 500 JSON（压测中实际 5xx 为 0），不会终止进程。
- 所有请求经过统一的在途计数与状态码/错误码统计，阶段耗时写入线程安全的
  `Metrics`（按模式分表，含 p50/p95/max 与最近样本），由 `/diagnostics` 只读暴露。

## 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `PORT` | `8000` | 容器内/`cli serve` 监听端口（compose 映射 `"${PORT:-8000}:8000"`，注意宿主变量与容器内环境分别插值） |
| `HOST` | `0.0.0.0` | 监听地址 |
| `DTB_MAX_BODY_MB` | `128` | 上传请求体上限，超限返回 413 |
| `DTB_DEFAULT_MODE` / `DTB_MODE` | `baseline` | 进程启动时的引擎模式（`baseline`/`optimized`）；运行期可用 `/diagnostics/mode` 热切，compose 默认 `baseline` 并允许宿主覆盖 |
| `MALLOC_ARENA_MAX` | 镜像内 `2` | 限制 glibc 每线程 arena，抑制并发负载下的 RSS 碎片（仅 Linux/glibc） |

也可以 `python3 -m dtbsvc.cli serve --mode optimized` 直接以优化模式启动。
状态保存在进程内存中，重启即清空；内置样本与全部校验逻辑不依赖磁盘或外部服务
（`scripts/gen_large_sample.py` 与 `samples/` 下的 .dtb 仅为离线附件，服务运行不需要它们）。
