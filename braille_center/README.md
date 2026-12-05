# 公共阅读中心 · 盲文分册寄送后端

纯 Python 标准库实现的 HTTP 后端（`http.server.ThreadingHTTPServer`，无第三方依赖），
覆盖两条主线：

1. 编辑录入 → 定位选择 → 双面核验 → 压印确认 → 拼册 → 待发队列重算 →
   出货/签收 → 纠正补发依据的完整寄送链路；
2. 盲文压印车间的**班次排产 → 领工 → 报工 → 停机重排 → 夹具占用**闭环
   （可控整数时钟、有限班次、JSON 快照持久化，重启后班次/领工身份/占用可续）。

## 运行

```bash
# 启动服务（可选 --snapshot 做 JSON 快照持久化；隔离模式用启动器）
python3 -m app --host 127.0.0.1 --port 8080 [--snapshot ./state.json]
python3 -I run_server.py --host 127.0.0.1 --port 8080 --snapshot ./state.json

# 单元测试（30 个：13 寄送域 + 17 班次排产域）
python3 -m unittest discover -s tests -v

# 寄送链路端到端演示：进程内起真实 HTTP 服务，复现同版换页与压印冲突
python3 -I demo/run_demo.py

# 车间排产端到端演示：24 刻度班次/3 印机/3 夹具/6 张纸，含真实进程重启
python3 -I demo/run_shop_demo.py
```

## 业务规则与实现位置

### 1. 统一纸坐标与两面读向（`app/geometry.py`）

纸张宽 W、高 H，整数格点 x∈[0,W-1]、y∈[0,H-1]。

- 正面：按该面读向加整数横向偏移。LTR：`x' = x + offset`；RTL：`x' = x - offset`。
- 背面：先镜像横坐标 `W-1-x`，再按**背面自己的读向**加**背面自己的偏移**，
  纵坐标不变。同一夹具两面不要求使用同一偏移。
- 每面在**尚未压印时**可独立选择纸型 `allowed_offsets` 中的整数偏移；
  已压印面的实际偏移（夹具姿态）固定，再改返回 `OFFSET_LOCKED`。

### 2. 双面核验（`geometry.verify_faces`）

- 任一点越界 → `OUT_OF_BOUNDS`；
- 任一点落入四边装订留白矩形 → `BINDING_MARGIN`；
- 正面任一凸点与背面任一凸点在统一纸坐标中的**曼哈顿距离**低于纸型
  `min_distance` → `DOT_REPULSION`；**等于最小值允许**。
- 任一问题存在即整面不合格，压印接口直接拒绝（`VERIFY_FAILED`，HTTP 422），
  不合格半成品不能入库、不能发货，只能 `scrap`。

### 3. 三类可改性分清（`app/service.py`）

| 对象 | 偏移字段 | 可改性 |
| --- | --- | --- |
| 已压印的面 | `actual_offset` | 锁定，不可改；枚举方案时只核验该姿态 |
| 未压印的面（纸型已定） | `selected_offset` | 运行时可在当前纸型允许定位中改选 |
| 两面均未压印的纸张 | `paper_type_id` | 尚可改纸型，可对候选纸型批量枚举 |

`POST /sheets/{id}/plan-offsets` 返回每个候选纸型下的全部可行两面偏移组合；
任一面压印后 `paper_type_changeable=false`，且已压印面不再参与枚举。

### 4. 拼册条件（`service.check_pair`，`POST /pair-check`）

两张印张可同册当且仅当：纸型相同、`order_no` 相邻（差为 1）、
同属本分册要求的内容版（`content_id` 与 `revision` 都相同）、
两张各自通过双面与装订留白核验、且都处于在库状态。
**两个合格印张的实际横向定位可以不同**，偏移不参与比较（接口返回中显式注明）。

### 5. 待发队列实时重算（`service.build_queue`，`GET /queue`）

队列不落地、每次查询实时重算：订制变更（`PUT /subscriptions/{id}`）或
印张报废（`POST /sheets/{id}/scrap`）后自动反映新结果；已签收明细
（`store.receipts`）与出货单只追加、不删除。相邻两页存在合格配对时按同册分组，
否则单张可发，缺料给出原因。

### 6. 出货与签收

- `POST /shipments/fascicle`：整册出货。校验页次集合与订制完全一致、
  纸型一致、印张版次等于当前最新版（旧版返回 `REVISION_MISMATCH`）、
  全部合格且未被其它出货单占用、相邻页满足同册条件。
- `POST /receipts`：登记住户实际签收，签收明细按单张记录版次。
- 已出货/报废印张不可重用；同一出货单支持 `idempotency_key` 幂等。

### 7. 同版换页与补发依据（`service.reissue_basis`，`GET /reissues`）

编辑对影响读者的页重新录入（`POST /pages` 使 revision 递增）并登记纠正
（`POST /corrections`）后，补发对象**同时**满足：

1. 该页在住户订制要求内；
2. 住户实际签收过该页的旧版（有旧签收明细）；
3. 住户仍缺纠正后的新版（无新版签收明细）。

从未收过旧页的住户不在补发列表（走正常待发队列）。补件出货
（`POST /shipments/reissue`）以 `订阅:页:目标版次` 为占用键写入
`reissue_taken`，已发出的补件不能重复占用（`REISSUE_OCCUPIED`），
签收新版后该住户自动从补发依据中消失。

## 班次排产 / 领工 / 报工域（`app/scheduling.py` + `service.py`）

### 1. 时间与资源模型

- **可控整数时钟**（`POST /clock/advance`）：只能向前走、不可回拨；所有时间
  区间半开 `[start, end)`，端点相接不冲突，**恰好到期算按时**。
- **班次**（`POST /shift`）：有限的 `[start, end)`；排程只覆盖当前时刻到班次结束。
- **印机**：登记可加工纸型、可用横向偏移集合与停机区间；每台印机同一时段只做一面。
- **夹具**：编号独立，登记适用纸型；**从正面开工到背面实绩确认期间整张纸独占
  同一夹具**，等待或转机也不外借；背面完工或印张报废才释放。
- **生产单**（`POST /orders`）：以尚未压印的现有印张登记，纸型登记后固定；含
  最早开工、最迟完工、两面工时、正面完工到背面开工的最短等待。

### 2. 排程目标与确定性（`scheduling.Scheduler`）

- 先正面后背面，两面可不同印机、不同定位；每张入选单必须把**剩余工序一次排齐**。
- 硬约束：最迟完工（等于 due 算按时）、班次边界、印机停机区间、印机/夹具时段
  独占、最短等待、面偏移必须同时属于纸型允许定位与承做印机的可用偏移。
- 已压正面的单重排时：正面使用**实绩定位**只核验不改，夹具锁定原夹具，背面
  等待期从正面实绩确认时刻起算。
- 目标：最大化本班按期做完整张纸的数量。EDD（最迟完工优先）顺序 DFS +
  分支定界；结构链先按“资源三元组（夹具×正面机×背面机）”无损折叠——同三元组
  下不同偏移的时间与资源占用等价，使分支因子与偏移对数量解耦。并列方案按
  完全确定的字典序择优，**同一状态结果可复现**，题设规模毫秒级完成。

### 3. 领工与报工（面作业身份 `assignment`）

- 工人只能在排定时刻凭**当前代次**安排领工（`POST /assignments/{id}/claim`）：
  实时核对印机/夹具占用、停机区间与前序实绩（背面需正面已压且等待期已到）。
  领工成功即实际占用印机与夹具；到预计结束未报工，资源仍实际占用。
- 回报（`POST /assignments/{id}/report`）：不得早于领工时给出的预计结束时刻；
  按领工身份确认该面及其定位，过完整双面核验后才写实绩。**重复回报幂等只生效
  一次；偏移与领工指令不一致的冲突回报拒绝**。
- 正面实绩确认后释放印机（夹具继续留住）；背面实绩确认后整单完成、夹具释放。

### 4. 重排与失效规则

- 调度员登记新停机区间：该印机上**尚未领工**的安排立即置 `invalid`。
- 重新发布（`POST /schedule/publish`）：排程代次 +1，全部未领工安排失效并被
  新代次替换；**已领工身份保留原 ID 与原指令**，可继续按原指令回报。
- 正在压一面（已领工未回报）的印张不参与重排，其印机本代不安排任何新工作。
- 正面已压但本班排不上背面的单，仍留住原夹具（开放持有，重排时不外借）。

### 5. 与既有印张状态的一致性

- 生产单登记的印张不能直接 `/emboss`（`PRODUCTION_SHEET_LOCKED`），压印实绩
  只能由领工/报工写入；纸型登记后不可改投。
- 正在压印（有 `claimed` 面作业）的纸不能报废；报废释放夹具并作废未领工安排。
- 两面完工前不能出货（`PRODUCTION_NOT_FINISHED`）；未登记生产的印张原有
  emboss/scrap/出货等操作完全不变。
- 时钟、班次、印机、夹具、生产单、领工身份、排程代次全部落入快照，重启后续用。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST/GET | `/paper-types` | 录入/查看纸型（栅格尺寸、允许偏移、最小距离、留白） |
| POST/GET | `/pages` | 编辑录入页次（同 content_id+page_order 再次录入即出新修订版） |
| POST | `/corrections` | 登记页次纠正（影响读者的换页） |
| POST/GET | `/sheets` | 录入/查看印张（两面点位栅格、读向、顺序号、纸型） |
| GET | `/sheets/{id}` | 印张详情（含两面压印状态与历史） |
| POST | `/sheets/{id}/plan-offsets` | 枚举/选择可压印定位 |
| POST | `/sheets/{id}/verify` | 给定两面偏移做只读双面核验 |
| POST | `/sheets/{id}/emboss` | 生产端确认实际压印点位与夹具姿态（生产单印张禁用） |
| POST | `/sheets/{id}/scrap` | 印张报废，触发队列重算（在途印张禁报） |
| POST | `/pair-check` | 两张印张能否同册 |
| POST/GET | `/subscriptions` | 住户分册偏好（文字版次要求、纸型） |
| PUT | `/subscriptions/{id}` | 变更订制（要求页/纸型/停用） |
| GET | `/queue`、`/queue/{sub_id}` | 实时待发队列 |
| POST | `/shipments/fascicle` | 整册出货 |
| POST | `/shipments/reissue` | 纠正页补发 |
| GET | `/shipments` | 出货单列表 |
| POST | `/receipts` | 登记实际签收 |
| GET | `/reissues`、`/reissues/{sub_id}` | 补发依据与可发候选 |
| POST/GET | `/clock` 相关 | `POST /clock/advance` 推进整数时钟；`GET /clock` 查时钟与班次 |
| POST | `/shift` | 登记有限班次 `[start,end)` |
| POST/GET | `/machines` | 录入/查看印机（纸型、可用偏移、停机区间） |
| POST | `/machines/{id}/downtimes` | 登记停机区间，未领工安排立即失效 |
| POST/GET | `/jigs` | 录入/查看独立编号夹具及适用纸型 |
| POST/GET | `/orders` | 登记/查看生产单（工时、窗口、等待期、两面状态） |
| POST | `/schedule/publish` | 发布当前时刻到班次结束的排程（替换未领工安排） |
| GET | `/schedule` | 查看当前排程、面作业清单与未排入原因 |
| GET | `/occupancy` | 印机/夹具实时占用视图 |
| GET | `/assignments` | 全部面作业身份（含已失效/已回报历史） |
| POST | `/assignments/{id}/claim` | 工人按排定时刻领工，实际占用资源 |
| POST | `/assignments/{id}/report` | 按领工身份回报完工（幂等/冲突拒绝） |

## 请求示例

```bash
curl -s localhost:8080/paper-types -H 'Content-Type: application/json' -d '{
  "id":"P1","width":8,"height":6,"allowed_offsets":[-1,0,1],
  "min_distance":2,"binding_margin":{"left":1,"right":0,"top":0,"bottom":0}}'

curl -s localhost:8080/sheets/S1/plan-offsets -H 'Content-Type: application/json' -d '{}'

curl -s localhost:8080/sheets/S1/emboss -H 'Content-Type: application/json' -d '{
  "front":{"offset":1},"back":{"offset":-1}}'
```

小栅格样本（含同版换页 rev1/rev2 点集与无解冲突点集）见 `samples/small_grid.json`；
完整可执行剧本见 `demo/run_demo.py`（寄送链路）与 `demo/run_shop_demo.py`
（车间排产，含进程重启）。

### 车间排产接口示例

```bash
# 可控时钟与 24 刻度班次
curl -s localhost:8080/shift -H 'Content-Type: application/json' \
  -d '{"id":"SH1","start":0,"end":24}'
curl -s localhost:8080/clock/advance -H 'Content-Type: application/json' -d '{"tick":3}'

# 印机（可加工纸型、可用横向偏移、停机区间）与独立编号夹具
curl -s localhost:8080/machines -H 'Content-Type: application/json' -d '{
  "id":"M1","paper_types":["P1"],"offsets":[-1,0,1],
  "downtimes":[[10,12]]}'
curl -s localhost:8080/jigs -H 'Content-Type: application/json' \
  -d '{"id":"J1","paper_types":["P1"]}'

# 以尚未压印的印张 S1 登记生产单
curl -s localhost:8080/orders -H 'Content-Type: application/json' -d '{
  "id":"O1","sheet_id":"S1","earliest_start":0,"latest_finish":24,
  "front_duration":2,"back_duration":2,"min_wait":1}'

# 发布排程，查看每面的印机/夹具/定位/起止与未排入单
curl -s -X POST localhost:8080/schedule/publish

# 到点领工 -> 到预计结束时刻或之后回报
curl -s -X POST localhost:8080/assignments/1-O1-F/claim
curl -s -X POST localhost:8080/assignments/1-O1-F/report   # 可带 {"offset":-1}
```

## 目录结构

```
app/
  geometry.py    坐标变换、留白/越界/曼哈顿排斥、可行定位枚举（纯函数）
  scheduling.py  班次排程纯算法：资源台账、可行链枚举、确定性 DFS 分支定界
  storage.py     线程安全内存存储 + 可选 JSON 快照（含时钟/班次/领工身份）
  service.py     业务服务（寄送状态机 + 车间排产/领工/报工状态机）
  http_app.py    HTTP 路由与 JSON 协议
run_server.py    python -I 隔离模式友好的服务启动器
demo/run_demo.py      寄送链路端到端 HTTP 演示
demo/run_shop_demo.py 车间排产端到端演示（含真实进程重启持久化验证）
tests/test_core.py        寄送规则单元测试（13）
tests/test_scheduling.py  班次排产/领工/报工单元测试（17）
samples/small_grid.json 小栅格样本数据
```
