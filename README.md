# 气签·调压加臭与标准体积交接演练台

这是离线计量交接训练程序。工况、药剂和阈值采用合成教学定义，适用范围为演算、核账和复盘。运行环境为 Python 3.11+ 与其标准库，进入仓库根目录即可运行。

```bash
work=$(mktemp -d)
db="$work/ledger.sqlite"
python3 -B -m gas_regulator --db "$db" init
python3 -B -m gas_regulator --db "$db" demo --case all
python3 -B -m gas_regulator --db "$db" show --scene meter-recovery
python3 -B -m gas_regulator --db "$db" audit --scene meter-recovery --revision 4
python3 -B -m unittest discover -s tests -v
```

`demo --case all` 运行四个联合训练场景，也可各自指定 `demand-step`、`freeze-reset`、`meter-recovery` 或 `header-manifold`。独立演示名为 `regulate-alone`、`odor-normal`、`odor-failure` 和 `custody-alone`。演示在原库直接重跑，保留原回执及金额。`fixtures/<场景>/case.json` 列出动作顺序和预期值，编号文件可逐份提交。`fixtures/header-manifold/02-blocked.json` 是一份会被见证区间退回的申请（`[225,240]`），需在 `01-seed.json` 之后单独提交，预期退出码 2 且整拍回滚。

```bash
python3 -B -m gas_regulator --db "$db" seed --file fixtures/regulate-alone/01-seed.json
python3 -B -m gas_regulator --db "$db" regulate apply --file fixtures/regulate-alone/02-regulate.json
python3 -B -m gas_regulator --db "$db" seed --file fixtures/odor-normal/01-seed.json
python3 -B -m gas_regulator --db "$db" odorize apply --file fixtures/odor-normal/02-odorize.json
python3 -B -m gas_regulator --db "$db" seed --file fixtures/custody-alone/01-seed.json
python3 -B -m gas_regulator --db "$db" custody apply --file fixtures/custody-alone/04-custody.json
python3 -B -m gas_regulator --db "$db" tick --file fixtures/demand-step/02-tick.json
```

## 请求协议

| 命令 | 公共信封以外的字段 |
| --- | --- |
| `seed` | `mode` 为 `joint`、`regulate`、`odorize`、`custody` 之一，`model_version` 为 `1`。联合与加臭模式额外提供 `inventory` [0,100] mL、`retained` [0,1000000] mg。联合场景可加 `topology: "header"`（等价别名 `header: true`、`manifold: true`）显式启用双支路共用收货汇管；缺省 `fixed` 沿用支路配置固定出口绝压 200 kPa |
| `tick` | `tick`、`demand`、`branches`、`pump`、`refill`、`reading`；汇管场景可另带 `header_witness` 为 `[low, high]` 精确数闭区间（别名 `witness`、`pressure_witness` 等，端点 [100,400] kPa、low≤high），以及可选 `header_settle` 起稳口径 `previous`（默认，上拍工况起稳、首拍从 200 kPa 空管起）、`empty`（一律从 200 kPa 空管代入）、`dispatch`（每拍稳态调度、在相容工况中争取最大合流） |
| `regulate apply` | `action: "step"`、`tick`、`demand`、`branches` |
| `odorize apply` | `action: "step"`、`tick`、`quantity`、`source`、`pump`、`refill` |
| `custody apply` 首读 | `action: "step"`、`tick`、`quantity`、`supply`、`concentration`、`source`、`reading` |
| `custody apply` 更正 | `action: "revise"`、目标 `tick`、当前 `reading_revision`、`reason`、完整替换 `reading`。适用于联合与独立交接 |

公共字段为 `scene_id`、`event_id`、`expected_version`。建场以版本 0 提交，获得版本 1，模式固定。每个接受的事件推进版本一次，只有物理拍推进 `next_tick`，拍号从 1 起至 1000。读数修订由 1 起算。版本、拍号、代次均用 JSON 整数。数值用 JSON 整数或十进制、分数字符串，约分后的分子绝对值和分母最高为百万。范围含端点，输出的精确派生值用约分字符串，未知数值用 `null`。

- `demand` 与独立 `quantity` 范围 [0,20]。`branches` 恰有 A、B，各自提供 `inlet_pressure` [200,400] 绝对 kPa、`inlet_temperature` 与 `ambient_temperature` [250,350] K、`heat` [0,40] K、布尔 `reset`。
- `pump` 包含 `action`，可为 `hold`、`fault`、`repair`。后两者同时提供 `generation`。`refill` 范围 [0,100] mL。
- `reading` 为 `null` 或 `volume` [0,30] m³、`pressure` [100,400] 绝对 kPa、`temperature` [250,350] K 与布尔 `trusted`。独立交接的 `source` 为具名合成证据，`NO_DEMAND` 对应零流，`FULL` 对应正流，`SHORT` 可有流或无流。正流浓度非负，零流浓度为 `null`。

## 计算与账目

1. 每拍一分钟。支路压头为入口绝压减 200 kPa，每 10 kPa 支持 1 Sm³/min。先扣除 `2/25 × 压头` 与 `max(入口温度−环境温度,0)/10` 的温降，再采用候选出口温度判定热态。有需求和正压头时，低于 290 K 的就绪支路锁闭，恢复需要正压头、至少 295 K 和显式复位。在单路 10 Sm³/min 额定和相对上拍 10 Sm³/min 增量限制内，A 先于 B 分配。合流温度按实际流量加权，停流时为空。
2. 泵期初在 `READY`、代次 1。先应用动作，再补液，再按实际气量放出旧剂并抽取新剂。库存上限 100 mL，密度 2 mg/mL，目标 2 mg/Sm³，每拍最多抽 20 mL。库存等于所需量时可抽空，报告和修复各推进代次。槽内旧格在有流时释放，新注入剂量进入下一有流拍。浓度为释放 mg 除以实际 Sm³，合格范围 [3/2,5/2] mg/Sm³，零流时质量原地滞留。
3. 简化状态方程 `P × V / T` 恒定，压缩因子取 1。参考态 100 kPa、300 K，`Vₛ = V × P/100 × 300/T`。供气足额且有流、浓度合格、读数获信且 `|Vₛ−Q|≤1/10` 时可按 `Vₛ` 签收，单价 3 积分/Sm³。其余金额为零，状态为 `HELD` 或 `NO_DELIVERY`，保存所有适用原因。失信读数照样算出诊断量。更正复用原拍证据，追加新旧签收量和金额之差。
4. SQLite `BEGIN IMMEDIATE` 将支路、泵罐、交接和回执放进同一事务。用同一事件键和等值载荷重发会返回原回执，改载荷会冲突。拒收输入回滚，合法停供和扣留均入账。`audit` 在内存从种子和有序事件重演，可指定场景的历史版本，校验持久分录并报告首个差异。金额合计同时展示最新资格之和与差额账之和。

手算示例：300 kPa 入口、310 K 气温、290 K 环境，候选温度 `310−8−2=300 K`。在实际气量 10 Sm³、旧格 20 mg 时浓度为 2。若下拍气量跃至 20 Sm³，浓度临时降至 1，随后新格 40 mg 生效，浓度恢复至 2。三拍签收金额为 30、0、60。冻堵路线依次签收、扣留、扣留、签收，金额合计 60。更正路线初始 30，失信追加 −30，可信量 `99/10` 时追加 `297/10`，续跑下一拍后累计 `597/10`。独立表读数 `22/3` m³、150 kPa、330 K 折算为 10 Sm³，换成 7 m³ 得 `105/11` 并扣留。

### 汇管联合场景（`header-manifold`）

`seed` 带 `topology: "header"` 后，两条支路不再各用配置里的固定出口绝压，而是共用一个待核定出口绝压 `P`（绝对 kPa），训练台关系为精确等式 `P = 200 + 10Q`，其中 `Q` 是 A、B 两路在该压力下按原规则（额定 10、相对拍初流量增量上限 10、`2/25` 压头温降、`1/10` 环境温降、290/295 冻堵复位、A 先 B 后配流）实配的合流量（Sm³/min）。每路压头取 `max(入口绝压−P, 0)`。核定在 `gas_regulator/header.py` 完成：拍内所有试算都从拍初支路账（状态与流量）出发，用 `Fraction` 精确枚举区间内全部满足 `P = 200 + 10Q(P)` 的相容工况并逐点复核，只把最后采用的工况写入支路、调节、加臭、泵罐和交接账；回执 `regulate.header` 记录口径、起稳基点、代入轨迹、全部相容点、采用 `P/Q` 与零残差一致性，`regulate.outlet_pressure` 即采用压力。

- **起稳口径**：缺省 `previous` 可重复——首拍无上拍工况时从 200 kPa 空管做不动点代入；以后每拍从账簿里上拍采用的 `P` 起稳，原工作点仍相容（含当拍见证与拍初冻堵锁）就维持，否则改用见证区间内另一个相容工况并在回执标 `switched`。`empty` 永远从 200 kPa 空管起；`dispatch` 把每拍当稳态调度，在允许的相容工况中取最大 `Q`。三种口径都服从当拍 `header_witness` 闭区间和拍初冻堵锁：拍初 `FROZEN` 且本拍未显式复位的支路，任何候选压力下都保持锁闭零流，不会因复温而改走足额工况。
- **见证退回**：`header_witness: [lo, hi]` 把本拍可采用工况限制在闭区间内；区间内没有精确相容工况时抛 `HEADER_NO_COMPATIBLE_POINT`，整拍事务回滚——拍号不前进、支路状态与泵罐照旧、请求不留痕；换一张带相容区间的申请（新事件键、`expected_version` 不变）可办理同一拍。
- **汇管表核对**：汇管场景的收货表即汇管表，表单 `pressure` 必须与本拍采用的 `P` 精确相等；不等时即使 `Vₛ` 折算恰好等于实配量、浓度合格且读数可信，交接仍以 `HEADER_PRESSURE_MISMATCH` 扣留（`HELD`，签收为 0），但本拍供气与加臭实绩照常入账。读数更正入口复用被更正拍 `delivery_evidence` 中冻结的 `header_pressure` 核对新表单，与重跑/审计口径一致。
- **首拍数例**：两路就绪、入口 300 kPa、入口与环境均 295 K、不加热不复位、需求 `20/3`、库存 100 mL、旧剂 `40/3` mg、可信表单 `5/2` m³、`800/3` kPa、300 K。无见证时空管起稳定于 `P=200,Q=0`：候选温 287 K，双路 `FROZEN`、零供气、零签收（扣留原因含 `SUPPLY_SHORT`、`NO_FLOW`、`VOLUME_MISMATCH`、`HEADER_PRESSURE_MISMATCH`）。足额相容点为 `P=800/3`：压头 `100/3`、温降 `8/3`、候选温 `877/3`，两路各供 `10/3`，合流 `20/3` 精确满足关系；旧剂释放 `40/3` mg 得浓度 2，表单折算 `(5/2)·(800/3)/100·300/300 = 20/3`，签收 `20/3` Sm³、入账 20 积分。见证 `[260,280]` 只含足额点，两种起稳口径都找到它；`[225,240]` 不含任何相容点，整拍退回。续拍把表单改成可信 `8/3` m³、250 kPa、300 K 仍折算 `20/3` 且浓度仍为 2，但压力不符扣留，累计 20；重开账簿后第三拍换回 `5/2`、`800/3` 表单则累计 40，第二拍保持扣留；更正第二拍表单压力为 `800/3` 后追加 20，累计 60。
- 回归见 `tests/test_header.py`（首拍空管锁闭、dispatch 足额、见证矩阵与退回重报、续拍不符扣留、重开第三拍、更正链、复温锁续零流、CLI/demo/audit）。

命令输出 JSON。退出码 `0` 表示成功或业务事实已入账，`2` 表示输入或前置版本被拒绝，`4` 表示存储错误，`5` 表示审计差异。

## 范围

首版固定一个交接口、双支路、一座泵罐、一格输运、单一参考态和固定单价。后续范围为支路间热源配额、多段管容与停流再启动、药剂批次有效含量交接、双泵切换与试泵量核销、双表对照交接、多组分状态折算、分时合同结算、分区表量平衡。
