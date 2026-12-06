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

`demo --case all` 运行四个联合训练场景，也可各自指定 `demand-step`、`freeze-reset`、`meter-recovery` 或 `staging-batch`。独立演示名为 `regulate-alone`、`odor-normal`、`odor-failure` 和 `custody-alone`。演示在原库直接重跑，保留原回执及金额。`fixtures/<场景>/case.json` 列出动作顺序和预期值，编号文件可逐份提交。

```bash
python3 -B -m gas_regulator --db "$db" seed --file fixtures/regulate-alone/01-seed.json
python3 -B -m gas_regulator --db "$db" regulate apply --file fixtures/regulate-alone/02-regulate.json
python3 -B -m gas_regulator --db "$db" seed --file fixtures/odor-normal/01-seed.json
python3 -B -m gas_regulator --db "$db" odorize apply --file fixtures/odor-normal/02-odorize.json
python3 -B -m gas_regulator --db "$db" seed --file fixtures/custody-alone/01-seed.json
python3 -B -m gas_regulator --db "$db" custody apply --file fixtures/custody-alone/04-custody.json
python3 -B -m gas_regulator --db "$db" tick --file fixtures/demand-step/02-tick.json
python3 -B -m gas_regulator --db "$db" batch apply --file fixtures/staging-batch/05-sign.json
python3 -B -m gas_regulator --db "$db" batch apply --file fixtures/staging-batch/07-pickup-head.json
```

## 暂存、签批与提货

联合场景建场时可显式提交 `"staging": true` 启用暂存（仅联合模式，缺省为关）。启用后每一拍仍按调压、泵罐、旧剂格的顺序留下完整物理实绩，但该拍只隔离成一格：不再产生逐拍签收量、金额、读数修订或差额账。暂存格的气量取调压实际合流量，剂量取本拍实际释放的旧剂质量（新抽剂量留给以后）。仅当供气足额且有正流量、读数获信且按温压折算的标准体积与合流量**精确相等**时才记为可入批（浓度越界也可暂存）；缺表 `MISSING_READING`、失信 `UNTRUSTED_READING`、量不符 `VOLUME_MISMATCH`、短供或零流 `SUPPLY_SHORT` 都保留物理实绩和原因，状态为 `HELD`。未启用暂存的场景完全沿用原逐拍报送与结算。

`batch apply` 支持两个动作：

- `sign`：给出已实报连续拍段 `first_tick`、`last_tick`、每批装车容量上限 `capacity`（正数）和可选 `policy`。段内每拍必须可入批且从未签过批，否则整单退回、不写任何批次。整段按**批数最少**的连续切分办理，每批至少一拍，标准体积之和不超容，且 `Σ释放质量 / Σ标准体积 ∈ [3/2, 5/2] mg/Sm³`（闭区间，分数精确计算）；整段找不到切法时保留全部暂存格，不能先签走其中一批。批数相同时的日常口径为 `FIRST_BATCH_MIN`（优先压小头批装量，便于短车先装）；另有 `MAX_BATCH_MIN`（优先压低最大一批装量）。回执 `first_batch` 直接给出头批绑定的格号和所需车型容量。
- `pickup`：按 `batch_no` 报送装车，附车型 `vehicle` 与车容量 `capacity`。只有容量足够且尚未提走的整批才能成交，成交时按原单价 3 积分/Sm³ 记一次交付。容量不足拒收；换一张请求重提已交批拒收；原成功请求按事件键重放只取原回执，不重复记账。已签格在 `batch_members` 中逐格绑定，覆盖任一格的新签批一律拒绝。

签好的批持久保留成员格号、体积、剂量与浓度；重开账簿后 `show` 的 `batch_ledger` 仍可追查每车实际领走哪几格，`audit` 重演包含暂存、批次、成员与提货全部表。

## 请求协议

| 命令 | 公共信封以外的字段 |
| --- | --- |
| `seed` | `mode` 为 `joint`、`regulate`、`odorize`、`custody` 之一，`model_version` 为 `1`。联合与加臭模式额外提供 `inventory` [0,100] mL、`retained` [0,1000000] mg；联合模式可选布尔 `staging`，显式为 `true` 时启用暂存签批 |
| `tick` | `tick`、`demand`、`branches`、`pump`、`refill`、`reading` |
| `regulate apply` | `action: "step"`、`tick`、`demand`、`branches` |
| `odorize apply` | `action: "step"`、`tick`、`quantity`、`source`、`pump`、`refill` |
| `custody apply` 首读 | `action: "step"`、`tick`、`quantity`、`supply`、`concentration`、`source`、`reading` |
| `custody apply` 更正 | `action: "revise"`、目标 `tick`、当前 `reading_revision`、`reason`、完整替换 `reading`。适用于联合与独立交接，暂存场景不办理逐拍更正 |
| `batch apply` 签批 | `action: "sign"`、`tick`（占版拍号）、`first_tick`、`last_tick`、`capacity`、可选 `policy`（`FIRST_BATCH_MIN` 缺省或 `MAX_BATCH_MIN`） |
| `batch apply` 提货 | `action: "pickup"`、`tick`（占版拍号）、`batch_no`、`vehicle`、`capacity` |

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

命令输出 JSON。退出码 `0` 表示成功或业务事实已入账，`2` 表示输入或前置版本被拒绝，`4` 表示存储错误，`5` 表示审计差异。

## 范围

首版固定一个交接口、双支路、一座泵罐、一格输运、单一参考态和固定单价。后续范围为支路间热源配额、多段管容与停流再启动、药剂批次有效含量交接、双泵切换与试泵量核销、双表对照交接、多组分状态折算、分时合同结算、分区表量平衡。
