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

# 单元测试（共 69 个：寄送 13 + 班次排产 21 + 原纸追溯/召回 15 + 预约兑现 20）
python3 -m unittest discover -s tests -v

# 原纸批次召回端到端演示：两批纸混装分到库存/已发包裹，
# 一条证据同时改判两处，矛盾证据被拒（真实 HTTP 调用）
python3 -I demo/run_recall_demo.py

# 巡回阅览预约兑现端到端演示：3 点/9 本/4 笔外借/8 场预约，12 个刻度
# 含“单场景都能排成、归还点未知时不能承诺”与揭晓后完整兑现、重启续办
python3 -I demo/run_reservation_demo.py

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

## 原纸批次追溯 / 召回域（`app/traceability.py` + `service.py`）

车间把不同供货批次的空白纸拆包合装、换包时可能不保留顺序。本域在不改变
内容版次/压印合格判定的前提下，回答“某张在库纸或某个已寄出包裹是否属于
不合格供货批次”，并在召回生效时强制拦截。

### 1. 数据与操作模型

- **供货批次**（`POST /paper-batches`）：`{id, paper_type_id}`。
- **纸包入库**（`POST /paper-packs`）：登记供货批次、纸型、唯一包号、张数；
  包内张位从**取纸端**起固定编号 `1..size`。
- **换包**（`POST /paper-repacks`）：一次用尽输入包的**在库剩余**张，登记
  新包与各包张数；要求纸型相同、张数守恒（`COUNT_MISMATCH` 拒绝），输入包
  退役（`retired`）但原记录与张位仍可查。
  - `ordered=true`：按提交的旧包次序、包内取纸方向拼接，再按新包次序与
    取纸方向分装，保存确定的张位映射 `output_origins`；
  - `ordered=false`（默认）：输入张可任意排列分进新包，每张只去一处，
    具体去向由“可行去向记录”刻画（容量 1 的二部路由）。
- **领纸**：录入印张 `POST /sheets` 时可带 `draw: {pack_id}`，从该包取纸端
  领一张空白纸，纸型须相符；领纸后来源张位与纸型随印张编号固定
  （`paper_origin`）。无 `draw` 的旧印张保持原接口行为，召回时列为
  `untraceable`（无法追溯）。
- **补录证据**（`POST /paper-evidence`）：可靠批号记录可证实某包某原始张位
  （含已取走的纸、退役旧包位置）属于某批次。证据必须与全部已有记录**同时
  成立**，矛盾时返回 `EVIDENCE_CONFLICT` 拒绝登记，同事实重复补录幂等。
- **召回**（`POST /recalls`、`POST /recalls/{id}/release`）：值班员按供货
  批次发起/解除；多起召回可同时生效，换包不会解除召回。

### 2. 判定算法：单位容量流（`traceability._Dinic` + 节点分裂）

把“入库叶张 → 换包路由 → 终端（在库张位/领纸印张）”建成单位容量 DAG，
每个张位拆 `in -> out`（容量 1，正好表达每张纸只去一处）。按批次分别做
单颜色最大流：

- **确定命中 `definite`**：任意完整可行去向记录中该终端都属于召回批次
  （最小命中数 ≥ 1）；
- **可能命中 `possible`**：存在一份可行去向记录使其属于召回批次；
- **排除 `excluded`**：没有任何可行去向记录能让该批次到达该终端。
- 每个在库纸包 / 已出货包裹给出命中张数**上下界**：
  上界 = 该批次能流进该组终端的最大量；下界 = 批次总量 − 能躲到组外的最大量。
  每个界都由一份完整可行的流量分配达到，因此界是紧的。
- 证据在颜色网络里把对应张位 `in->out` 对异色置 0、对本色加串联探针，
  可行性校验要求每条证据探针都被占满——由此精确捕获“同张位两批次”、
  “与入库批次矛盾”、“证据张数超过该批次实际纸量”等全局矛盾；证据对其
  整条下游链的颜色钉死由流自然传播（一条证据可同时改判在库与已出货两处）。

### 3. 召回拦截（与既有业务正交，版次/压印判定不变）

未解除的召回拦住**所有确定或可能命中**的纸，无来源旧印张按谨慎原则
（`untraceable`）一并拦截：

- 被拦在库纸不得领纸（`POST /sheets` 带 `draw` 返回 `RECALL_HOLD`）；
- 被拦印张不得普通出货（`/shipments/fascicle`）与纠正页补发
  （`/shipments/reissue`）；
- 待发队列 `/queue` 与补发依据 `/reissues` 的候选实时反映拦截结果；
- 在库纸仍可换包以隔开确认无问题的纸，换包不解除召回；
- `GET /recalls/{id}` 对仍可能命中的已出货包裹列出原收件人、涉及印张、
  是否签收及命中上下界；补录证据后历史出货/签收保留，当前通知对象随证据变化。
- 批次、纸包、换包、领纸、证据、召回全部落入 JSON 快照，重启后继续判断办理。

## 巡回阅览预约兑现域（`app/fulfillment.py` + `reservation_service.py`）

居民到巡回服务点预约阅览**同一种**盲文读本，实体读本在各点之间调运；
馆外外借到期可在两个约定点之一归还，出车时归还点未知。本域让中心只
承诺在**每一种尚可能发生的归还结果**下都能兑现的场次。

### 1. 实物与外借模型

- **服务点与路线**：有向调运路线耗时为正整数，Floyd 求点对最短耗时；
  调运一经发出不可改点、提前到达或收回。
- **实物读本**：普通寄件先签收，一件只能登记成一本（重复登记
  `PARCEL_ALREADY_BOOK`），起始服务点取**原收件人标识**；原寄件与签收
  记录继续可查。一本书同一时刻只能在一个点（idle/reading）或一段途中
  （in_transit），馆外借出时为 loan，到期登记前不属于任何点库存。
- **馆外借出**：必须使用本站空闲实物，登记未来归还刻度 due 与两个
  **不同**备选还书点；时钟走到 due、值班员登记实际还到哪个点之前，
  两个备选都仍可能。重复登记同笔归还幂等，冲突内容 `RETURN_CONFLICT`。
- **阅览预约**：点 + 未来 `[start,end)` 半开区间，每场占同种书一本；
  start 在本站领到实物（开席），end 在本站释放，占用期间不得调运/另借。

### 2. 鲁棒可兑现性（核心算法 `fulfillment.robust_feasible`）

接预约或新外借时，必须保证**每种归还结果组合**都能兑现全部已承诺场次：

- 搜索在“信念状态”（一组尚未区分的归还场景）上递归；刻度开始先统一
  应用入站到站与场次释放等确定性事件；
- 遇到到期外借则按各外借的两个备选点枚举归还组合并**分叉**——揭晓之后
  允许区别处理；没有分叉时，本刻度的开席绑定与调运必须是一组所有场景
  **共用**的动作（信息约束），存在一组成立即可；
- 调运只枚举“按最短耗时可达且能赶上某场”的有用候选，同点同种空闲书
  做等价折叠；三态记忆化 + 信息约束必要条件剪枝，题设规模毫秒级完成，
  结果完全确定可复现。
- `POST /rc/scenario-check` 给出**单场景**判定（归还点视为事先已知），
  与鲁棒判定对照，可直接解释“每个结果单独都能排成、合起来却不能承诺”。

### 3. 整数时钟与刻度纪律（逐格推进，一次走一格）

每刻度严格按序处理：**入站调运 → 到点场次释放 → 登记本刻度到期归还 →
（齐全后）新预约/新外借/查询或提交安排 → 整组落定进入下一刻度**。

- 到期归还未登记齐全时，新业务与安排查询/落定一律 `PENDING_RETURNS`；
- `GET /rc/plan` 返回一组本刻度可落定且未来仍鲁棒可行的安排，值班员
  可直接提交，也可提交其他安排；
- `POST /rc/tick/settle` 校验“本刻度全部开席成立、无实物冲突、未来仍
  鲁棒可行”，全部通过才落定并推进时钟，否则状态原样维持；
- 重送已落定刻度的操作（同幂等键）回放首次记录、不重复产生实绩，
  冲突内容拒绝；全部状态落 JSON 快照，重启后接着办。

### 4. 接口一览（预约域，前缀 `/rc`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST/GET | `/rc/points` | 登记/查看服务点 |
| POST/GET | `/rc/routes` | 登记/查看有向调运路线（正整数耗时） |
| POST/GET | `/rc/parcels` | 登记/查看普通寄件（原收件人=起始点标识） |
| POST | `/rc/parcels/sign` | 寄件签收（重复签收幂等） |
| POST/GET | `/rc/books` | 已签收寄件登记实物读本（一件一本）/查看在手状态 |
| POST/GET | `/rc/loans` | 馆外借出（due + 两个不同备选点，鲁棒校验）/查看 |
| POST | `/rc/returns` | 到期登记实际归还点（幂等/冲突拒绝） |
| POST/GET | `/rc/appointments` | 阅览预约（鲁棒可承诺才接办）/查看兑现情况 |
| POST | `/rc/scenario-check` | 单场景可兑现对照（无信息约束） |
| GET | `/rc/clock` | 整数时钟、到期未登记归还、已落定刻度 |
| GET | `/rc/plan` | 查询一组能保住承诺的本刻度调运与开席安排 |
| POST | `/rc/tick/settle` | 落定整组安排并逐格推进时钟 |
| GET | `/rc/state` | 全景：时钟/点/路线/读本/外借/预约/在途与占用 |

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
| POST/GET | `/paper-batches` | 登记/查看供货批次 |
| POST/GET | `/paper-packs` | 原纸纸包入库/查看（GET 列表） |
| GET | `/paper-packs/{id}` | 纸包详情：各张位在库/证据/召回命中 |
| POST/GET | `/paper-repacks` | 换包合装/分装（ordered 选填）/查看换包记录 |
| GET | `/paper-draws` | 领纸记录（来源张位随印张固定） |
| POST/GET | `/paper-evidence` | 补录/查看批号证据（矛盾拒绝） |
| POST/GET | `/recalls` | 发起召回/查看召回 |
| POST | `/recalls/{id}/release` | 解除召回 |
| GET | `/recalls/{id}` | 召回全景：在库/印张判定、上下界、需联系包裹 |
| GET | `/sheets/{id}/trace` | 印张原纸来源与各召回命中（无来源为 untraceable） |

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
完整可执行剧本见 `demo/run_demo.py`（寄送链路）、`demo/run_shop_demo.py`
（车间排产，含进程重启）与 `demo/run_reservation_demo.py`（巡回阅览预约）。

### 巡回阅览预约接口示例

```bash
# 服务点与有向调运路线（耗时为正整数）
curl -s localhost:8080/rc/points -H 'Content-Type: application/json' -d '{"id":"A"}'
curl -s localhost:8080/rc/routes -H 'Content-Type: application/json' \
  -d '{"from":"A","to":"B","duration":2}'

# 普通寄件签收 -> 一件登记一本（起始点取原收件人标识）
curl -s localhost:8080/rc/parcels -H 'Content-Type: application/json' \
  -d '{"id":"PK1","recipient":"A","kind":"K"}'
curl -s -X POST localhost:8080/rc/parcels/sign \
  -H 'Content-Type: application/json' -d '{"parcel_id":"PK1"}'
curl -s localhost:8080/rc/books -H 'Content-Type: application/json' \
  -d '{"id":"BK1","parcel_id":"PK1"}'

# 馆外借出：未来归还刻度 + 两个不同备选还书点（鲁棒校验，否则 NOT_ROBUST）
curl -s localhost:8080/rc/loans -H 'Content-Type: application/json' -d '{
  "book_id":"BK1","due":3,"return_options":["A","B"]}'

# 阅览预约：只承诺每种归还结果下都能兑现的场次
curl -s localhost:8080/rc/appointments -H 'Content-Type: application/json' -d '{
  "point":"A","kind":"K","start":4,"end":5}'
# 单场景对照（归还点视为事先已知），用于解释鲁棒拒绝
curl -s localhost:8080/rc/scenario-check -H 'Content-Type: application/json' \
  -d '{"outcomes":{"LN0001":"A"}}'

# 时钟走到 due：先登记到期归还，再查询/落定本刻度安排
curl -s localhost:8080/rc/returns -H 'Content-Type: application/json' \
  -d '{"loan_id":"LN0001","return_point":"A"}'
curl -s localhost:8080/rc/plan
curl -s -X POST localhost:8080/rc/tick/settle \
  -H 'Content-Type: application/json' -d '{"openings":[],"dispatches":[]}'
```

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

### 原纸批次召回接口示例

```bash
# 供货批次与纸包入库（包内张位从取纸端起 1..n）
curl -s localhost:8080/paper-batches -H 'Content-Type: application/json' \
  -d '{"id":"B1","paper_type_id":"P1"}'
curl -s localhost:8080/paper-packs -H 'Content-Type: application/json' \
  -d '{"id":"K1","batch_id":"B1","size":20}'

# 换包：有序传 "ordered":true；默认无序，张数守恒、纸型相同
curl -s localhost:8080/paper-repacks -H 'Content-Type: application/json' -d '{
  "inputs":["K1","K2"],
  "outputs":[{"id":"M1","size":20},{"id":"M2","size":20}]}'

# 录入印张时同时从 M1 取纸端领一张空白纸（来源张位随印张固定）
curl -s localhost:8080/sheets -H 'Content-Type: application/json' -d '{
  "id":"S1","content_id":"C1","page_order":1,"paper_type_id":"P1","order_no":1,
  "front_dots":[[3,2]],"back_dots":[[2,4]],"draw":{"pack_id":"M1"}}'

# 补录证据（矛盾时 409 EVIDENCE_CONFLICT）
curl -s localhost:8080/paper-evidence -H 'Content-Type: application/json' \
  -d '{"pack_id":"M2","position":1,"batch_id":"B2"}'

# 发起/解除召回，查询判定、上下界与需联系的已出货包裹
curl -s localhost:8080/recalls -H 'Content-Type: application/json' \
  -d '{"id":"RC1","batch_id":"B1"}'
curl -s localhost:8080/recalls/RC1
curl -s -X POST localhost:8080/recalls/RC1/release -d '{}'
```

## 目录结构

```
app/
  geometry.py      坐标变换、留白/越界/曼哈顿排斥、可行定位枚举（纯函数）
  scheduling.py    班次排程纯算法：资源台账、可行链枚举、确定性 DFS 分支定界
  traceability.py  原纸批次追溯/召回：节点分裂单位容量流、证据可行性、命中上下界
  fulfillment.py   巡回预约鲁棒兑现：信念状态搜索、信息分叉、共用动作枚举、剪枝
  reservation_service.py 预约域状态机：寄件/外借/归还/预约/逐格时钟落定/幂等
  storage.py       线程安全内存存储 + 可选 JSON 快照（含时钟/班次/领工/召回/预约）
  service.py       业务服务（寄送状态机 + 车间排产 + 原纸召回拦截）
  http_app.py      HTTP 路由与 JSON 协议
run_server.py      python -I 隔离模式友好的服务启动器
demo/run_demo.py        寄送链路端到端 HTTP 演示
demo/run_shop_demo.py   车间排产端到端演示（含真实进程重启持久化验证）
demo/run_recall_demo.py 原纸批次召回端到端演示（混装/证据改判/矛盾拒绝/拦截）
demo/run_reservation_demo.py 巡回阅览预约端到端演示（鲁棒承诺/揭晓兑现/重启续办）
tests/test_core.py          寄送规则单元测试（13）
tests/test_scheduling.py    班次排产/领工/报工单元测试（21）
tests/test_traceability.py  原纸追溯/召回单元测试（15）
tests/test_fulfillment.py   巡回预约兑现/时钟纪律/幂等/并发/快照单元测试（20）
samples/small_grid.json 小栅格样本数据
```
