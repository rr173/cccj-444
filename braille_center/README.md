# 公共阅读中心 · 盲文分册寄送后端

纯 Python 标准库实现的 HTTP 后端（`http.server.ThreadingHTTPServer`，无第三方依赖），
覆盖：编辑录入 → 定位选择 → 双面核验 → 压印确认 → 拼册 → 待发队列重算 →
出货/签收 → 纠正补发依据的完整链路。

## 运行

```bash
# 启动服务（可选 --snapshot 做 JSON 快照持久化）
python3 -m app --host 127.0.0.1 --port 8080 [--snapshot ./state.json]

# 单元测试（13 个）
python3 -m unittest discover -s tests -v

# 端到端演示：进程内起真实 HTTP 服务，复现同版换页与压印冲突
python3 -I demo/run_demo.py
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
| POST | `/sheets/{id}/emboss` | 生产端确认实际压印点位与夹具姿态 |
| POST | `/sheets/{id}/scrap` | 印张报废，触发队列重算 |
| POST | `/pair-check` | 两张印张能否同册 |
| POST/GET | `/subscriptions` | 住户分册偏好（文字版次要求、纸型） |
| PUT | `/subscriptions/{id}` | 变更订制（要求页/纸型/停用） |
| GET | `/queue`、`/queue/{sub_id}` | 实时待发队列 |
| POST | `/shipments/fascicle` | 整册出货 |
| POST | `/shipments/reissue` | 纠正页补发 |
| GET | `/shipments` | 出货单列表 |
| POST | `/receipts` | 登记实际签收 |
| GET | `/reissues`、`/reissues/{sub_id}` | 补发依据与可发候选 |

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
完整可执行剧本见 `demo/run_demo.py`。

## 目录结构

```
app/
  geometry.py    坐标变换、留白/越界/曼哈顿排斥、可行定位枚举（纯函数）
  storage.py     线程安全内存存储 + 可选 JSON 快照
  service.py     业务服务（状态机、拼册、队列、出货、补发依据）
  http_app.py    HTTP 路由与 JSON 协议
demo/run_demo.py 端到端 HTTP 演示
tests/test_core.py 规则单元测试
samples/small_grid.json 小栅格样本数据
```
