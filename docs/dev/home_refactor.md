# 家园操作与调度

[家园终端](../../src/gui/home_terminal_tab.py)是原生 Qt 页面，包含
「道具」「装备」「制作详情」「请求管理」四个页签。
普通生产按建筑和配方填写数量，终端可直接登记新增件数。看板和补货规则也能产生制作需求。
这些入口共用开工核验，每个入口保留自己的完成条件。普通方案累计确认排入的件数，
终端制作跟踪收取，看板另行确认交付。打开页面、搜索和预览只读本地数据。

常规排产和交单按需查料。只有显式执行「更新背包库存」才会完整盘点常规背包。
「检查补货规则」只读启用规则涉及的物品。装备仍按目标部位单独计数。

## 调用关系

```mermaid
flowchart TD
    GUI[家园终端] -->|确认下单| Store[终端账本]
    GUI -->|更新背包库存或检查补货规则| Inventory[HomeInventoryTask]
    GUI -->|制作| Manual[HomeProductionTask]
    Manual -->|有限预设| Queue[SuperQueueTask]
    Queue -->|终端下单| Store
    Queue -->|手动制作或随队制作| Runner[TerminalRunner]
    Queue -->|一键家园订单| Order[HomeOrderTask]
    Order --> Harvest[一键收集]
    Order --> Board[看板读取与交付]
    Order -->|已选订单| Runner
    Queue -->|生产队列或单轮补产| Production[ProductionScheduler]
    Inventory -->|完整盘点| Full[refresh]
    Full --> Harvest
    Full --> Store
    Inventory -->|仅检查规则| Rules[check_rules]
    Rules --> Lookup[按物品查背包]
    Rules --> Store
    Runner --> Store
    Runner --> Planner[plan_demand]
    Planner -->|按需读取| Material[生产面板与材料详情]
    Material -->|未确定的物品| Lookup
    Runner --> Workshop[选料与工位核验]
    Workshop --> Panel[ProductionPanel]
    Panel --> Nav[建筑导航]
    Panel --> Start[BatchStart 开工核验]
    Production --> Start
    Runner -->|仅手动预设| ForgeRunner[装备锻造]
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
| [home_inventory_task.py](../../src/tasks/onetime/home_inventory_task.py) | `HomeInventoryTask` 区分全量盘点和规则检查。隐藏的 `HomeProductionTask` 从「制作」按钮启动有限预设，借用宿主的执行位置 |
| [terminal.py](../../src/home/terminal.py) | `TerminalState` 保存盘点结果、请求、批次分配、交付预留和装备进度。`TerminalStore` 校验和原子写入账号账本 |
| [demand.py](../../src/home/demand.py) 与 [planner.py](../../src/home/planner.py) | `plan_demand` 按需请求未知材料的数量，复用配方规划器分配原料、展开前置材料、选取可交付的整单 |
| [materials.py](../../src/home/materials.py) | 核对当前配方和固定材料格，按需打开材料详情。只返回可精确识别的物品和数量 |
| [scheduler.py](../../src/home/scheduler.py) | `TerminalRunner.advance` 负责常规道具或订单的一次访问，`manual_visit` 在手动预设中衔接常规道具与锻造 |
| [workshop.py](../../src/home/workshop.py) | `Workshop` 核实材料、品质、原工位与产物，在目标建筑内领取，确认工位变化 |
| [execution.py](../../src/home/execution.py) | `BatchStart` 供普通生产和终端共用。绑定预览、原空槽、点击前记录及确认条件 |
| [conflicts.py](../../src/tasks/home_production/conflicts.py) | 将原方案映射到配方，逐行检查在制建筑、待核对产品和交付预留，判断能否一键收取 |
| [buildings.py](../../src/home/buildings.py) | `BuildingNavigator` 进入列表、检查遮挡、识别可见建筑、双向翻页、打开和关闭详情 |
| [production.py](../../src/home/production.py) | `ProductionPanel` 绑定导航器与目标建筑，查找配方、切换页签和品质、读槽位、设置数量、核对开工结果 |
| [forge.py](../../src/home/forge.py) | `ForgePanel` 与 `ForgeRunner` 先复用 `claim_home` 一键收集并盘点背包目标部位锁定起始基准 `baseline`，未满新增件数时按候选配方优先级排产、只读观察槽位完成后退回 `page_home` 经 `claim_home` 收取并回背包重数直至新增入包满 `quantity` 件 |
| [harvest.py](../../src/home/harvest.py) | `claim_home(task)` 退出建筑列表、关闭升级弹窗、收取建筑和牧场产物。终端、家园每日、订单和装备锻造共用 |
| [hatch.py](../../src/home/hatch.py) | `HatchCollector` 遍历孵化柱、避开通知遮挡、处理误入讨伐后的恢复。领取结果无法核实时抛出 `HatchClaimFailed` |
| [incubate.py](../../src/home/incubate.py) | `HatchIncubator` 复用领取流程，在离开每座桩之前按顺序补蛋，处理星结卡提示并核实入队 |
| [reading.py](../../src/home/reading.py) | 批量 OCR、简繁与空白归一化、比例解析、画面读取异常 `HomeReadError` |
| [inventory.py](../../src/home/inventory.py) | `scan()` 显式盘点，`read_counts(items)` 只查相关常规分类，`count_equipment(target)` 按目标部位数装备 |
| [orders/board.py](../../src/home/orders/board.py) 与 [home_order_task.py](../../src/tasks/onetime/home_order_task.py) | 读取卡片与现货，按物品、需求数量和卡片张数复核原单，按剩余订单数确认交付 |

## 库存与请求

### 每次访问按需查料

1. `plan_demand` 先用本次看板读数，按物品 ID 和星级合并需求。普通请求指定新增件数，
   看板要求持有的总数。计算可用量时扣除其他用途的预留，每份库存或批次只分配一次。
2. `_read_inputs` 在能定位的建筑上调用 `read_recipe_counts`。只有一个产物时可读持有量，
   只有一种选料的普通材料核对图标、用量分母和预览数量。缩写或不可信读数需打开详情，
   核实图标和数量后回到原配方。建筑或配方无法重新确认时停止本次访问。
3. 对仍缺读数的物品退出建筑，调用 `HomeInventory.read_counts`。
   参数须为非空的物品 ID 真子集。
   命中所需物品即可停止翻页。只有确认完整覆盖、没有跳页时，目标缺失才记为零。
   页面切换、连续滚动不动或无法确认数量时抛出 `HomeReadError`，不自动扩大为全量扫描。
4. 当前访问只保留已确认的局部数量。发现材料不足才沿配方继续查找前置材料。
   固定原料先分配，再考虑可选木材、草药或其他星级。元素石炉转换沿用请求设置，
   元素微粒在选料页核对。无法完成一个请求时，其余能完成的请求仍可独立规划。
5. 开工后更新本次可用量，交接或离开建筑时丢弃页面坐标。回访从工位和当前画面重新判断，
   不把当前读数写成完整库存。例如做一个苗鸡木雕需要 5 块软木板，现场已有 3 块，
   只需用 6 份软木再做 2 块。收取后重新核实木雕所需材料。

### 主动盘点与补货

- `HomeInventoryTask` 默认调用 `refresh()`，先收取再完整扫描常规分类。成功后调用
  `snapshot(..., reconcile_only=True)`，保留两次完整扫描的差值供展示，并可核对按旧格式跟踪的在制批次。
  其他库存增加不会自动抵扣新请求。新工位仍在跟踪或开工未确认时，先处理工位，避免全局收取破坏证据。
- 终端「请求管理」的「检查补货规则」按钮或任务配置「仅检查补货规则」调用 `check_rules()`。
  只查已启用且无对应待办的物品，合并同物品各星级的查询，不收取也不替换完整快照。
  两个终端按钮各自指定本次模式，不改写持久任务配置。
- 两种操作按库存严格小于阈值触发固定数量。已有同一请求键的待办、在制或待核对数量时跳过，
  同次检查每个目标最多触发一次。页面刷新、订单处理和常规收取都不会主动触发补货检查。
- 背包识别在目标分类稳定至少 0.18 秒后执行，按每批最多 4 格、间隔 0.06 秒滚动。
  定向查询会保留衔接行，用于确认翻页覆盖范围。完整扫描失败时保留上次盘点数并标记过期。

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
  新批次按确认收取的工位数量记入相应请求，不将不限星级的产出当作某一指定星级的订单现货。
  仅在核对旧批次的库存增量时，按允许的实际成品 ID 分配增量。

## 建筑与批次

`BuildingNavigator` 进入列表并定位候选格。打开详情后在同一帧核对建筑与槽位。位置只在本轮访问中有效。满槽时优先换同类空闲建筑，已开工批次留在原建筑观察。

### 开工和领取

[普通方案](../../src/tasks/home_production/interface.py)和 `ProductionPanel.start_batch` 使用同一个 `BatchStart`。
确认配方、选料、缺料标记和空槽。定量还要确认数量预览，点击前记录原空槽，点击后只认可这个工位。
只有连续观察到原空位、配方和预览均未改变时，才允许按间隔补发定量点击。
MAX 交给游戏选量，不能沿用定量的重发条件。工位已占用但件数未知时只记占位，不能推算产出。

- 普通生产按行检查占用的建筑、同品在制和预留材料。可能挪用预留材料且无法可靠限量时，
  跳过冲突行。终端只有一笔未开工的木板请求时，磨坊仍可制盐。
  存在误收其他批次风险时，跳过一键收取。定量进度仍以确认入队量为准。
- 旧生产方案的开工结果待核对时，终端避开相关建筑和产品，暂缓完整盘点及装备锻造。
  日常收菜和自动切号也会检查待核记录。历史定量记录缺少账号时，按产品可能所在的建筑保护。
  先在游戏里查看对应批次。定量方案通过「重置定量进度」处理，其他模式通过「核对上次开工」逐笔处理。
- 终端用 `reserve_start` 保存 `starting` 及原工位。`start_slot` 记录确认开工，
  通过 `allocations` 将本批数量分配给相符的请求 ID，扣除其他工位已分配的份额。
  同名新请求不能认领旧工位。`cancel_pending` 取消请求和预留，保留新工位及待确认开工证据。
- 同一建筑按工位串行估时，不同建筑可以并行。若某个建筑的中间材料会解锁后续制作，
  提前安排该建筑的回访。其他批次以最晚完成估计合并回访。详见[交接规则](super_queue.md#在等待生产时交出操作权)。
- `_restore_wave` 重新定位，逐栋匹配原工位、物品图标和数量。仅有一个候选也要核实。
  `Workshop.collect_ready` 在同一建筑内核对已完成槽位，领取后以连续空槽证据确认收取，
  只给本次跟踪的工位记进度。原有其他完成行即使一起被收取，也不重复计入本请求。
- 领取前标记 `review`，成功后 `credit_slots` 按工位 ID 和请求分配记录更新。
  计时到期、出现篮子或一次空槽均不能单独确认入包。领取结果不明时保留待核对状态。
  在终端点击「制作」可重新查找工位，仍无法核实则先在游戏内检查，再按[用户指南](../index.md#中断和核对)手动处理。

### 看板共用产出

`BoardScan.counts` 记录本次看板核实的持有量，相同物品只扣一次现货。
两张卡各显示 `3/5` 时合计需要 10 件，现货为 3 件，缺口为 7 件。
`TerminalState.order` 按同账号下的物品、品质和元素石炉转换设置匹配已有请求。
未完成量已经包括分配到工位的数量，不能再减一次 `running`。
只为尚未覆盖的缺口新增 `board` 请求。

例如手动下单 10 块软木板，现货为零，订单只需 5 块。
单独启动看板时只制作并交付这 5 块，手动请求的剩余数量变成 5 块。
收取工位记一次制作进度，交付时再释放卡片预留。两项都完成后共制作 10 块。

`delivery` 保存汇总预留，`delivery_orders` 保存需自动跟进的卡片，
`deliver_after` 表示剩余跟进数。
回访只跟进原卡。`recheck_reserved` 在重新开工前核对剩余卡片，已消失的卡片在完整复核后解除预留，
不计作成功交付。`deliver_reserved` 只提交符合预留的卡片。每次确认订单数减少一张才记录该张交付。
中断后保留剩余预留，复查不追逐新卡。关闭随队制作的队列首访只登记缺口，后续交付需显式再运行看板。

### 账本迁移和回退

`user_data/home/terminal.json` 使用 v3。`TerminalStore` 兼容读取 v1、v2，
仅打开页面不会改写旧文件。首次写入新版前先校验并保留旧版原文到同目录的
`terminal.json.pre-v3.bak`。已有备份不会被覆盖。写入时持有文件锁，验证可重新读取后以临时文件原子替换。
保留旧账号、规则、装备请求、在制和交付预留。只有回访数量而没有原卡信息的旧预留不会自动交单。
旧批次缺少新工位证据时，按提示核实后执行「更新背包库存」。

回退前停止任务，保存当前账本、升级备份和 `user_data/configs/production_progress/`。
逐项核对升级后已开的工位与未交订单，先处理不能由旧版表达的待核对记录。
原备份只代表升级前的状态。不要将旧文件直接覆盖到正在运行的实例，也不要依靠回退重放已完成的操作。

账本只有一个活跃账号。`saved_rules` 按账号保存非活跃规则，当前规则仍在 `rules`。
切号前检查未完成业务，换绑时清除旧库存。编辑窗口提交时核对打开时的账号，
避免把旧窗口的请求写进新账号。

## 家园每日和装备制作

家园每日通过 `DailyFeature` 选择只领取或领取后补蛋，再按需买种子。孵化桩从当前屏向下按行列倒序检查，误退到外层时丢弃旧坐标，只重扫一次。买种子、地图传送和页面拓扑仍由原模块负责。

### 自动孵蛋

孵化桩按五列展示奇波蛋。`src/image/home_hatch.py` 通过巢右下角的麦秆定位，滚动后只读完整格子。
本桩的蛋会移到列表前部并出现状态条或完成标记。其他桩的蛋仍在原位置，列表上可能没有标记。
任务会跳过本轮已放入的蛋，遇到无法从列表判断的蛋时查看右页。只有选中光圈、特殊标志设置、星结卡用量、
「开始孵化」和空位数都符合预期，才允许点击开始。原状态未变时按间隔重试，弹窗或槽位变化后停止点开始。右页显示「取消孵化」时不会提交。

只有点击开始后，任务才检查弹窗的孵化和星结卡消耗文字。先勾选「本次登录不再提示」，在新帧看到已勾选才确认。
连续两帧确认空位恰好减少一格后，再从重排后的列表取下一颗。超时后保留现场，不重复提交。

### 装备制作与新增件数达标闭环

终端按新增件数 `+N` 登记装备请求。点击「制作」后，`HomeProductionTask` 启动有限预设，
由 `TerminalRunner.manual_visit` 先处理常规请求，再通过 `_forge_one` 推进装备。
仅有装备请求且无冲突时，先一键收取，再盘点目标部位。自动随队制作不会启动锻造。

1. 常规「更新背包库存」不访问装备页，也不清空 `equip_stock` 或 `equip_requests`。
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
   `TerminalRunner._forge_one` 通过 `on_progress` 将最新盘点数、基准、
   已完成数、在途槽位、当前配方与状态写回 `TerminalStore`，供终端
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

实机检查重点包括已定位配方的精确读数与缩写弹窗、定向翻页覆盖、同类建筑定位、品质选择、
工位收取中断、手动与看板共用产出、重复卡片和交付回访。分别记录全量扫描、定向查询、
弹窗与页面切换次数，单列等待生产的时间。
