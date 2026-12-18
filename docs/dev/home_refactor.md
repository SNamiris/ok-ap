# 家园操作与调度

[家园终端](../../src/gui/home_terminal_tab.py)是原生 Qt 页面，包含
「道具」「装备」「制作详情」「请求管理」四个页签。
常规道具制作、低库存补货、家园订单与目标装备锻造统一在此排队，
由顶部「制作」按钮启动 `HomeProductionTask` 执行。
终端工具栏（在「装备」页隐藏）和生产计划弹窗的「更新背包库存」都通过 ok-script 的
`start_task` 启动一次性任务 `HomeInventoryTask`（仅扫描常规背包，不访问装备页）。
两个页面共用同一个任务实例，等待游戏启动时也能停止。
普通的界面刷新只读本地文件。

## 调用关系

```mermaid
flowchart TD
    GUI[家园终端] --> Store[库存、装备请求与规则]
    GUI -->|更新背包库存| Inventory[HomeInventoryTask]
    GUI -->|确认下单| Store
    GUI -->|制作| Manual[HomeProductionTask]
    Inventory -->|refresh| Runner[TerminalRunner]
    Manual -->|run| Runner
    Queue[SuperQueueTask] -->|advance| Runner
    Queue -->|终端下单| Store
    Order[HomeOrderTask] --> Harvest[一键收集]
    Order --> Board[看板读取与提交]
    Order --> Runner
    Runner --> Harvest
    Runner --> Scan[扫描常规背包]
    Runner --> Store
    Runner --> Planner[物品规划]
    Runner --> Workshop[选料与批次核对]
    Workshop --> Panel[生产面板]
    Panel --> Nav[建筑导航]
    Runner -->|_run_equipment| ForgeRunner[装备锻造调度]
    ForgeRunner --> Harvest
    ForgeRunner --> EquipCount[背包装备部位计数]
    ForgeRunner --> ForgePanel[锻造面板]
    ForgeRunner --> Nav
    ForgePanel --> Nav
    Daily[HomeDailyTask] --> Harvest
    Daily -.-> Hatch[HomeHatchTask]
    Daily -.-> Incubate[HomeIncubateTask]
    Hatch --> Collector[孵化领取]
    Incubate --> Refill[逐桩补蛋]
    Refill --> Collector
    Collector --> Nav
```

## 模块分工

| 模块 | 职责 |
|---|---|
| [home_item_grid.py](../../src/gui/home_item_grid.py) | `ItemGrid` 按常规物品 ID 显示库存、变化和可制作标记；`EquipmentGrid` 按装备 ID 展示 132 件可锻造装备、部位/待办角标与上次盘点数。中文界面支持混合汉字、全拼和首字母搜索 |
| [home_terminal_tab.py](../../src/gui/home_terminal_tab.py) | 「道具 / 装备 / 制作详情 / 请求管理」四页签、道具数量与生产计划弹窗、装备新增数量与候选配方弹窗、规则管理及启动/停止操作 |
| [home_inventory_task.py](../../src/tasks/onetime/home_inventory_task.py) | `HomeInventoryTask` 只调用 `refresh()` 扫描常规背包。隐藏的 `HomeProductionTask` 由终端「制作」按钮启动，调用 `TerminalRunner.run()` 依次执行道具波次与装备锻造 |
| [terminal.py](../../src/home/terminal.py) | `TerminalState` 记录常规库存快照、道具请求、已盘点装备 `equip_stock`、装备新增请求 `equip_requests` 和补货规则。`TerminalStore` 用短事务原子保存到 `user_data/home/terminal.json` |
| [planner.py](../../src/home/planner.py) | `plan_items` 递归计算常规物品缺口，`plan_orders` 选择可完整交付的订单组合。只依赖静态数据和标准库 |
| [scheduler.py](../../src/home/scheduler.py) | `TerminalRunner.advance()` 处理单轮常规道具并行批次（供超级队列随队制作复用）；`run()` 先在存在常规工作时完成道具波次，再由 `_run_equipment()` 逐条调度装备请求 |
| [workshop.py](../../src/home/workshop.py) | `Workshop` 核对木材、草药、微粒、星级和指定槽位的生产进度 |
| [buildings.py](../../src/home/buildings.py) | `BuildingNavigator` 进入列表、检查遮挡、识别可见建筑、双向翻页、打开和关闭详情 |
| [production.py](../../src/home/production.py) | `ProductionPanel` 绑定导航器与目标建筑，查找配方、切换页签和品质、读槽位、设置数量、核对开工结果 |
| [forge.py](../../src/home/forge.py) | `ForgePanel` 与 `ForgeRunner` 先复用 `claim_home` 一键收集并盘点背包目标部位锁定起始基准 `baseline`，未满新增件数时按候选配方优先级排产、只读观察槽位完成后退回 `page_home` 经 `claim_home` 收取并回背包重数直至新增入包满 `quantity` 件 |
| [harvest.py](../../src/home/harvest.py) | `claim_home(task)` 退出建筑列表、关闭升级弹窗、收取建筑和牧场产物。终端、家园每日、订单和装备锻造共用 |
| [hatch.py](../../src/home/hatch.py) | `HatchCollector` 遍历孵化柱、避开通知遮挡、处理误入讨伐后的恢复。领取结果无法核实时抛出 `HatchClaimFailed` |
| [incubate.py](../../src/home/incubate.py) | `HatchIncubator` 复用领取流程，在离开每座桩之前按顺序补蛋，处理星结卡提示并核实入队 |
| [reading.py](../../src/home/reading.py) | 批量 OCR、简繁与空白归一化、比例解析、画面读取异常 `HomeReadError` |
| [inventory.py](../../src/home/inventory.py) | `HomeInventory.scan(items)` 只访问常规堆叠分类并按物品 ID 去重。`count_equipment(target)` 独立访问装备页单部位子页签，比对同部位相似图标并跳过滚动重叠行计数 |
| [orders/board.py](../../src/home/orders/board.py) | 读取订单、复核提交按钮，按看板剩余数量确认交单 |

## 库存与请求

1. 第一次完整扫描只建立基准。
   此后每个物品的变化等于新数量减去旧数量，未持有的堆叠按 0 计算。
   打开背包或切换分类时，只有新帧仍能确认入口或原分类才重试点击。
   翻页滚屏按每批 4 格、间隔 0.06 秒分批发送，
   避免冲穿虚拟列表预加载缓冲触发中段弹性回滚，
   并按底行位置将下一未读行对准 `y = 250` 附近。
   切换和滚动后，目标标签必须保持选中，物品网格连续稳定至少 0.18 秒后才读取数量。
   扫描失败保留上一次快照，标记过期。
   预览和排产使用库存副本。
2. 制作中和待核对的数量只在观察到净增长后释放。先核销批次，再按同一请求键的下单顺序分配，每件只抵一次。净减少保留在变化记录中，已确认的进度不会倒退。全部入包的请求自动删除，部分入包的请求保留进度。旧文件中的完成记录在读取时过滤，下次保存时移除。
3. 规则仅在成功更新后检查。库存严格小于阈值时请求固定数量。同一物品有未完成请求或未核销批次时跳过。一次运行跨多轮扫描时，每条规则最多下单一次。
4. 终端按新增件数规划。看板先提交已备齐的订单，再复用这次一键收集，扫描背包并按整单预留成品。扣除库存和已有请求后，把缺口直接加入终端。回看板交单前标记快照过期，推迟下次扫描。
5. 首先预留固定材料，再分配可替换的木材和草药。启用元素石炉转换后可自动补制低阶材料能转换的中间物。元素微粒不在背包中，只在需要时打开选料页确认。

例如已有 3 块软木板，雕刻需要 5 块。
计划先用 6 份软木做 2 块板，同时可以开工独立的石砖。
全部槽位就绪后只收集和扫描一次。
看到木板净增 2 块且库存足够后，再开工雕刻。
若只净增 1 块，另一块保留为待核实的在制批次，防止重复开工。

## 食物星级与选料

- 只有 `affects_quality` 为真的槽参与计算。每个槽一次只选一个堆叠，按每份用量加权。
  指定目标星级时要求 `Σ((原料星级 − 目标星级) × 用量) = 0`。
  例如暖洋洋炖菜的四槽用量是 2、4、2、2，选 5、3、4、5 星时加权均值为 4，
  选 2、4、5、3 星时为 3.6，后者预览显示 3 星并有升星概率，不能用于指定 3 星。
- 先尝试同星，再用精确混星补齐。按库存拆批，必要时回溯调整组合。
  为保证大额缺料请求的界面响应，组合搜索有上限，未找到完整方案时按目标星级列出缺口。
  预估磨坊用料时合并同一作物的直接消耗和加工消耗。无星辅料仍按实际用量扣除。
- 指定星级逐槽比较计划和星标，必要时手动选料。开工前两帧都要核对原料星级、成品星级和升星概率为无。
  不限星级使用游戏的高或低品质优先开关。手选后按钮文字可能不变，已在目标档位时先切走再切回。
  只检查选料方向、各槽实际星级与计划一致且能读出成品星级，允许概率升星。核对失败不点击开工。
- 不限星级的请求键为 `-(2 × 配方 ID + 方向)`，高品质方向为 0，低品质为 1。
  背包、增量和看板只使用真实物品 ID。补货阈值使用同一配方的各星级库存合计。
  与指定配方或其他自动选料批次共用原料或成品时分轮执行，避免抢料或重复核销。
  只为已开工或待核对的不限星级批次合并各星级正增量，超过批次数量的部分不计入该批次。
  回访时仍需合计增量与在制数量完全相符。

## 建筑与批次

`BuildingNavigator` 进入列表并定位候选格。打开详情后在同一帧核对建筑与槽位。位置只在本轮访问中有效。满槽时优先换同类空闲建筑，已开工批次留在原建筑观察。

`ProductionPanel.start_batch` 在点击前复核配方、选择的原料、数量、缺料红字和空槽数。
游戏下调数量时，只有读数确实变化并稳定，且无法由漏输目标数字得到该值时，才采用实际预览。否则重新输入，超时不提交。
通过 `before_start` 只持久化一次待核对数量。仅在原配方、选料、数量和空槽仍一致时节流补发，出现槽位变化立即停止补发。
空槽恰好减少一格且新增槽位总量匹配时转为制作中。
点击结果不明时停止，保留待核对数量。

同一轮不同时生产和消耗同一物品，以免净变化掩盖入包数量。
槽位进度只用来安排下次检查，所有可并行批次就绪后才统一收集和扫描。
等待用宿主的 `loop` 和 `active_time`。
用户停止后，游戏中已开工的批次继续运行。

[超级队列](super_queue.md)每次调用 `advance()` 最多处理一轮常规道具并行批次（不调度装备锻造）。
v2 账本兼容读取 v1，并可选持久化 `equip_stock` 与 `equip_requests`。每个已确认批次记录建筑、槽位、数量、开工时间、库存基准时间与最近观察的完成量。
同一建筑按槽位顺序估算，多个建筑取最晚完成时间。超过阈值退出面板，保存一个回访时刻。
回访时重新索引建筑和槽位。遇到多座同类建筑时，逐座打开详情，在稳定画面中核对本批全部槽位的物品图标和数量。
只有一座完全匹配时才继续观察。没有匹配、存在多个匹配或无法读清待核对的数量时，保留批次并停止本次回访。
离开过家园的批次要求对应物品的净增量与在制数量完全匹配。
证据不足保留未结数量，不自动补开。普通刷新不能触发制作。

启用随队制作时，`delivery_orders` 逐单保存物品和需求数量，`delivery` 保存汇总预留。
回访前将 `deliver_after` 置零并标记库存过期，避免异常退出后自动重交。每次点击前用新帧核对可提交按钮、图标和需求数量。
只有订单数按预期减少才从账本移除一张匹配的订单。部分成功时保留其余预留并停止派发，等待用户核对。
旧账本若只有回访数量，保留预留供人工处理。换绑账号要求所有道具与装备待办、批次和预留已处理，换绑后必须重新扫描库存。

一次成功的看板重算会替换旧的 `board` 请求。库存和其余来源的待办先抵扣需求，剩余缺口才创建新请求。
有未核实批次时拒绝替换。缺料退避使库存过期，下一次调度重新检查背包。已满足交付条件的快照保留到回访看板。

账本只有一个活跃账号。`saved_rules` 按账号保管非活跃补货规则，当前规则仍在 `rules`。
多账号日常切号前检查终端待办并将已盘点的库存标记为过期。确认换绑时清除旧库存。
编辑窗口提交时核对打开时的账号，避免把旧窗口的请求写进新账号。

家园每日通过 `DailyFeature` 选择只领取或领取后补蛋，再按需买种子。孵化桩从当前屏向下按行列倒序检查，误退到外层时丢弃旧坐标，只重扫一次。买种子、地图传送和页面拓扑仍由原模块负责。

### 自动孵蛋

孵化桩按五列展示奇波蛋。`src/image/home_hatch.py` 通过巢右下角的麦秆定位，滚动后只读完整格子。
本桩的蛋会移到列表前部并出现状态条或完成标记。其他桩的蛋仍在原位置，列表上可能没有标记。
任务会跳过本轮已放入的蛋，遇到无法从列表判断的蛋时查看右页。只有选中光圈、特殊标志设置、星结卡用量、
「开始孵化」和空位数都符合预期，才允许点击开始。原状态未变时按间隔重试，弹窗或槽位变化后停止点开始。右页显示「取消孵化」时不会提交。

只有点击开始后，任务才检查弹窗的孵化和星结卡消耗文字。先勾选「本次登录不再提示」，在新帧看到已勾选才确认。
连续两帧确认空位恰好减少一格后，再从重排后的列表取下一颗。超时后保留现场，不重复提交。

### 装备制作与新增件数达标闭环

锻造铺产出随机掉落且不可堆叠的装备，在家园终端「装备」页按新增制作数量
`+N`（`EquipRequest.quantity`）下单，与常规 `HomeInventory.scan()` 解耦，
由 `TerminalRunner._run_equipment()`、`HomeInventory.count_equipment`、
`ForgePanel` 与 `ForgeRunner` 形成达标闭环：

1. 背包装备页与常规 `HomeInventory.scan()` 完全隔离：常规「更新背包库存」
   不访问装备页，也不清空 `equip_stock` 或 `equip_requests`；
   若仅下装备单并点击「制作」，`TerminalRunner.run()` 直接跳过常规五页签扫描。
   `count_equipment(target)` 仅切入目标装备所属的单个部位子页签
   （武器、上装、下装、头饰、手饰，无「全部」页签），
   使用避开元素标、锁标与穿戴角色头像的 `94×94` 双掩码匹配目标图标，低置信度命中须领先同部位其他图标，
   按 5 行整页自适应步进翻页（与容器 5 行页高对齐避免越界回弹），
   并结合 `y = 865` 视口底界与相邻页局部块及右上品阶端帽色差跳过滚动重叠行，精确统计当前持有件数。
2. 先将常规库存标记为过期，再调用 `claim_home(task)` 收取已完成建筑产物并盘点目标部位。
   首次盘点锁定起始基准 `baseline = have`。
   之后按 `max(0, have - current)` 累加 `done`，
   并将 `current` 更新为本次持有数。即使中途熔炼至零，下次新入包的装备也能计入进度。
   新增入包数 `done` 达到 `quantity` 时直接完成，更新 `equip_stock` 并从
   `equip_requests` 自动移除请求，全程不进入建筑管理或锻造铺。
   未达标时进入锻造铺连续多帧核验空闲槽与完成篮子。续跑发现任何槽位被占用时，
   先等在途批次全部完成，退出至 `page_home` 收取并重数，再决定是否继续投料。
3. 未达标时按 `EquipmentTarget.candidates`（按掉率降序、元素微粒消耗升序、难度升序）
   依次尝试候选配方：选定套装竖卡与左对齐难度胶囊后，校验 `-`/`+` 数量控件存在且定向槽为空，
   拦截未解锁状态下的「前往委托」按钮且绝不消耗织造图谱；
   多选一原料红字不足时在选料弹窗切换替代原料，当前配方未解锁或原料不足时自动回退下一候选配方。
   若配方原料与 `delivery` 重叠，每批只扫描相关堆叠，按扣除预留后的余量限制数量。
   确认数量后再次核对实际选料，无法确认余量时跳过该配方。局部扫描不替代常规库存快照。
4. 按空闲槽位和原料上限点击 `MAX`（或 `MIN` 加 `+`）设置数量。点击开始前核对请求和预留，
   保存配方、数量与「批次待核对」状态，确认空槽减少后转为「制作中」。
   仅在同一配方、数量、材料和空槽都未改变时补发。超时或开工结果不明时禁止重开批次，需用户检查游戏并在终端点击「已核对」。
   排产后参考 `TerminalRunner._wait_for_wave` 先按半程预计耗时暂停感知休眠，
   再在锻造铺面板只读观察槽位至在途批次全部变为完成篮子
   （适配奇波工作加速，绝不在建筑内点击篮子，也不以面板篮子记入持有进度），
   立即退出到 `page_home` 调用 `claim_home(task)` 一键收取，
   并回背包对应部位重数核验新增入包件数。
   `TerminalRunner._run_equipment()` 通过 `on_progress` 将最新盘点数、基准、
   已完成数、在途槽位、当前配方与状态实时写回 `TerminalStore`，供终端
   「制作详情」与「装备」网格即时展示。写回和销单前重新核对请求，防止覆盖其他实例的改动。
   缺料或未解锁的请求保留在列表中，退出锻造详情并核对家园主页后再尝试下一条请求。

## 扩展与回归

[依赖测试](../../tests/test_home_architecture.py)检查模块导入方向。
共享组件不导入任务入口、GUI 或业务调度。
单帧识别放在 `src/image/`，跨帧操作放在 `src/home/`。
新增资源遵守[目录职责](development.md#目录职责)和[配方提取约定](development.md#家园配方和家园终端)。

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
uv run --locked python -m unittest discover -s tests -p "test_home*.py"
uv run --locked python -m unittest `
    tests.test_daily_feature tests.test_task_login_patch `
    tests.test_seed_shop_task tests.test_extract_home tests.test_extract_recipes
```

实机检查重点包括收集弹窗、跨页建筑定位、品质和选料切换、并行批次结束后的扫描次数、停止恢复和看板交单。
