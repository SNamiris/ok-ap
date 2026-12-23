# 开发指南（DEVELOPMENT）

## 架构

本项目基于 [ok-script](https://github.com/ok-oldking/ok-script)。应用配置集中在 `src/config.py`，任务与 Tab 均在此注册。

Python 模块文件统一用 `snake_case.py`，`tests/` 中的测试文件用 `test_*.py`；
类名保持 `PascalCase`。

**框架版本锁定 `ok-script==3.0.27`**（`pyproject.toml` + `uv.lock` 为唯一来源）。

### 目录职责

| 目录 | 职责 |
|------|------|
| `main.py` / `main_debug.py` | 正式和调试入口。框架通过 `src/globals.py` 的 `my_app` 钩子安装其余启动补丁，CLI 共用此入口 |
| `src/config.py` | 在框架初始化前安装语言、窗口捕获和时间戳补丁，配置窗口、OCR、模板匹配、任务与 Tab |
| `cloud/browser.py` | 云游戏专用浏览器会话，默认使用 Edge，支持指定 Chromium 内核浏览器。复用框架 WebRTC 取帧，在浏览器事件循环内启动和关闭项目的 Playwright 驱动 |
| `src/core/base_game_task.py` | **任务基类**：暂停感知计时、临时睡眠检查、配置迁移、异常处理、配置分组 |
| `src/core/base_mixin/runtime_mixin.py` | 通用能力库，负责分辨率映射、单帧识别、识别器绑定和键鼠输入 |
| `src/core/base_mixin/map_mixin.py` | 区域地图与世界地图导航、玩家定位、传送和到达验证 |
| `src/core/base_mixin/framework_override_mixin.py` | 用同名覆写扩展框架方法，复用 `super()` 做模板和坐标分派。键鼠输入透传设备拒绝信号，保留校验、调试框和场景缓存重置 |
| `src/core/detector/` | **识别层**：把四类识别源（模板 / YOLO / OCR / 按钮）归一成统一判据 `Hit` / `Detector`，供截图状态循环逐帧调用 |
| `src/core/config_migration.py` | 配置键迁移工具（改键名时使用，防丢用户配置） |
| `src/core/i18n.py` | 支持的语言列表、界面翻译模块的读写和校验，以及用 Python 标准库实现的 gettext 编译器 |
| `src/core/game_window.py` | 定位游戏窗口，手动截图前后核对捕获目标，仅在子会话内处理截图焦点 |
| `src/core/gathering.py` | 自动收集和路线收集共用的 F 提示定位、选中行图标与名称检查 |
| `src/core/user_data.py` | 角色模板、战斗方案、路线及其调度配置、路线方案、账号记录、按键映射和日常汇总的持久化路径 |
| `src/core/strategies.py`、`strategy_migration.py` | [路线与巡游的内置策略](route_strategy_refactor.md)、重试与闪光风险、旧默认模板识别和可回退迁移 |
| `src/core/local_meta.py` | 路线、巡游和战斗方案共用的静态名称读取、工坊快照、可选 Python 包加载和清理 |
| `src/account/` | `store.py` 管理账号登记和任务设置，`context.py` 生成账号快照，`override_mixin.py` 将快照绑定到当前执行的任务，`login.py` 负责游戏登录页的账号切换和核对 |
| `src/char/` | 角色身份、专属动作 `BaseChar.do_perform()` 和切入条件 |
| `src/combat/` | `meta.py` 提供默认战斗方案，`registry.py` 管理本地方案、选择与元数据校验。`Combat` 校验实机队伍，管理战斗生命周期和切人。`CombatState` 保存全队状态，`BaseScheduler` 定义调度接口，`DefaultScheduler` 决定默认行动和轮换，`TeamManager` 与 `CharFactory` 识别和实例化队员 |
| `src/image/team_portraits.py` | 客户区队伍槽位、出战标记和角色头像提取与匹配 |
| `src/image/numeric_ocr.py` | 工位与委托体力共用的数字裁切、斜线判断、批量 OCR 和位数校验，含委托体力白字分割 |
| `src/image/production_queue.py` | 检测工位的取消或领取按钮，定位进度行的金色斜杠，分离完成数和总数 |
| `src/image/map_location.py`、`src/data/game_map.py` | 地形配准与箭头测向、地图目录、传送点及原图像素与世界 X/Z 的双向换算 |
| `src/data/map_images.py` | 下载社区彩色地图、检查地形对齐并缓存，供巡游编辑器、报告和工坊封面使用 |
| `src/image/combat_hud.py`、`src/image/element_marks.py` | 战斗与技能 HUD、首领架势状态、全队元素印记计数 |
| `src/data/char_templates.py` | 本机角色头像与绑定索引 |
| `src/interaction/` | 窗口与键鼠：`GameInteraction`、`CloudInteraction`、`GameChildSessionInteraction`、`child_session_agent`（子会话独立 Agent 入口：单 STA 线程 WGC 捕获、无边框 1080p 窗口贴合、前台保活与 `SendInput` 相对鼠标）、`ChildSessionLogonGuard`（子会话登录防护：Run/RunOnce 策略、StartupApproved 启动目录与 Run/Run32、UWP 启动项、含隐藏项的登录/会话切换计划任务以及 MuMu/UU 远程服务暂避与崩溃恢复）、`Mouse`、`ScreenPosition`。各输入后端与自动冲刺共用 `key_mapping.py`，任务传入原始键名，由发送端映射一次 |
| `src/image/` | 图像算法：`rotated_template`（旋转模板匹配）、`stability`（图像指纹）、`frame_processes`、`hsv_config`、`button_detector`（固定 Box 按钮检测，无 OCR）、`glow_target_detector`（可射击光圈，HSV+圆弧拟合）、`treasure_band_detector`（开锁颜色带，HSV+连通域）、`rhythm_detector`（音游音符及长条头尾）、`jenga_detector`（祖赞卡之梯的悬挂图腾与塔顶） |
| `src/yolo/` | YOLO 模型注册（`models.py`）与 OpenVINO 推理 |
| `src/tasks/onetime/` | 一次性任务 |
| `src/home/` | [家园操作与调度](home_refactor.md)。收菜、孵化、库存盘点、建筑导航、耗时识别、批次调度、装备锻造和共用 OCR。每次运行由宿主任务提供取帧、输入和活跃时间 |
| `src/home/terminal.py`、`src/gui/home_rule_table.py` | 终端账本保存有序规则及结果、请求、锻造进度和工位。规则表按行 ID 编辑和调序 |
| `src/home/materials.py`、`src/home/demand.py` | 读取面板数量、计算材料缺口和分配预留，复用 `planner.py` 的配方算法 |
| `src/home/replenishment.py`、`src/home/grouping.py` | 依据终端配方和直接原料拆批，按可用建筑分组。纯规划不读取游戏画面 |
| `src/home/scheduler.py`、`src/home/dispatch.py`、`src/home/stations.py` | 单轮制作、按建筑实例分配工位、跨轮核对和估时 |
| `src/home/execution.py` | 开工前记录、点击重试和原空槽核验 |
| `src/home/orders/` | 订单看板识别、持有量与卡片需求读取、原卡复核和交单确认 |
| `src/super_queue/` | [超级队列](super_queue.md)的方案、日历、定时与冷却记录和本次运行的调度状态。游戏调用与任务配置隔离放在 `src/tasks/` |
| `src/super_queue/wake.py`、`control.py` | [离线时间查询与到期校验](super_queue.md#定时拉起与远控)，以及桌面和远控共用的启动、取消和暂停操作 |
| `src/remote/` | 可选的本机桥 v2。提供任务目录、方案预览、定时编辑、运行控制和闪光事件，由现有执行器操作游戏 |
| `src/route/` | 路线与运行方案存储、分段录制、导航回放、每条路线的配置加载与调度器（刷闪、收集） |
| `src/patrol/` | 巡游计划存储、飞行调度、发现定位、进度快照和报告。复用路线的定位、转向、停稳和按键释放 |
| `src/tasks/trigger/` | 触发式任务 |
| `src/tasks/test/` | 调试/测试任务 |
| `src/tasks/daily/` | 展开单账号日常步骤、处理依赖与结算、生成任务汇总 |
| `src/tasks/account_batch.py`、`account_batch_store.py` | 校验有序块、冻结方案与配置、登录核验、单账号队列交接和结果汇总 |
| `src/tasks/account_session.py`、`src/home/account_ledger.py` | 提供本次执行的配置、计时、保护和账本，检查交接条件 |
| `src/gui/` | 按键映射、账号、角色、战斗、超级队列、家园终端、路线、巡游和创意工坊。编辑器管理方案草稿，业务调度留在执行器线程 |
| `src/workshop/` | [创意工坊](../workshop.md)的包校验、地图预览、HTTP 客户端、发布签名验证、安装、回退、撤销检查和逐版本信任 |
| `src/patches/` | 启动补丁。**是对框架内部实现的猴子补丁，升级 ok-script 前必须逐个复核** |
| `src/data/feature_list.py` | 模板名枚举（**由标注自动生成**，代码里不要写裸字符串模板名） |
| `src/data/home_buildings.py` | 家园建筑枚举、游戏 ID、模板索引和矿场预览图 |
| `src/data/home_recipe_ids.py` | 提取工具和配方索引共用的配置键与游戏 ID |
| `src/data/home_recipes.py` | 家园配方、原料、产物与基础生产时间的模型，完整配方表和按建筑索引的已适配配方 |
| `src/data/home_orders.py` | 背包物品、订单需求、按产物和建筑查找的配方索引 |
| `src/data/home_replenishment.py` | 路线和日常共用的「自动生产」开关键，以及路线的补产间隔键 |
| `src/data/home_forging.py` | 锻造铺 132 件目标装备与候选配方优先级模型、部位/套装/品质三级级联选项、左对齐难度槽位和原料槽重排 |
| `src/image/home_buildings.py` | 建筑模板编解码、管理列表和详情页的单帧识别、翻页遮挡检查 |
| `src/image/home_items.py` | 家园物品纹理缓存、图标匹配、矿场预览图和画面缩放 |
| `src/image/home_recipes.py` | 生产卡片、已选产物、同图配方的原料、选料弹窗和缺料红字的单帧识别 |
| `src/image/home_materials.py` | 材料详情弹窗和物品图标核验 |
| `src/image/home_forge.py` | 锻造铺套装竖卡、左对齐难度胶囊、4 格原料与红字及数量控件防呆的单帧识别 |
| `src/image/home_inventory.py`、`src/image/home_order_board.py` | 常规背包分类、物品格、订单行与卡片的单帧识别 |
| `src/image/home_hatch.py` | 孵化桩的蛋格位置、特殊标志、占用与选中状态、滚动条和星结卡用量区域 |
| `src/data/lang/` | `assets/lang/*.json` 的读取器 |
| `ok_templates/` | 内置模板页截取的完整游戏画面和源标注 `coco_annotations.json` |
| `assets/templates/` | 随应用发布的拆分模板，每个 PNG 保存一个标注区域 |
| `assets/home/items/` | 家园物品的无损 WebP 图标，供配方、矿场预览、背包和订单共用 |
| `assets/home/recipes/` | 完整配方表（含基础生产时间） |
| `assets/home/buildings/` | 建筑表和预计算二进制模板 |
| `assets/home/orders/` | 订单需求和背包物品索引 |
| `assets/map/` | 每个区域的灰度定位底图 `reference.jpg` 和保存原始坐标系、地图投影与传送点的 `map.json` |
| `ok-script-toolkit.json` | VS Code 的 ok 开发插件使用的源目录、标签枚举路径与类名 |
| `assets/lang/` | **OCR 匹配文本**（不是 UI 文案） |
| `i18n_src/` | **UI 文案**的唯一维护源，按功能分为多个 JSON 文件，同一条目汇集各语言的译文 |
| `i18n/` | gettext 编译产物 `<语言>/LC_MESSAGES/ok.mo`，Git 忽略，发布包使用 |
| `scripts/` `tools/` | 发布、OCR 类型桩生成、更新 CDN 下载、地图和家园资产提取等工具 |
| `tools/i18n.py` | [维护 UI 翻译](#维护-ui-翻译)的命令行入口，提供扫描、格式化、校验、编译和修复命令 |
| `tools/extract_home.py` | 家园资产统一入口，选择区服、版本和输出目录，一次更新全部家园资产 |
| `tools/home/` | 家园表解析、建筑和配方关联、订单和背包索引、纹理导出与文件发布 |
| `tools/sync_game_text.py` | 按游戏 ID 核对国服、日服和台服文本，更新界面译文、地图名称和 OCR 回归样本 |
| `tests/` | unittest 测试 |

## 页面导航与加载

本机客户端待机期间，`WindowDevices` 保留设备选择和启动路径，停止游戏窗口枚举、截图和后台输入监听。
主页开始按钮和一次性任务使用同一条启动流程。普通设备刷新、调整触发任务开关和手动打开游戏都不会唤醒它。
启动取消或失败后回到待机。运行中窗口消失时，清理捕获、缓存帧和按键状态，停止当前及排队的一次性任务。
触发任务保留开关，下次连接成功后再按开关恢复。切到其他应用或窗口被遮挡不会触发待机。

选择「官方云游戏」时只准备设备。启动请求经 [WindowDevices](../../cloud/launcher.py) 打开或复用浏览器，
在[官网大厅](../../cloud/stream_recovery.py)区分「继续游戏」和「开始游戏」。新开串流需要显式开启设置，
断线恢复还受循环方案限制。等待串流期间允许取消，排队时不刷新。已在串流中时直接校验设备。
从大厅进入时，登录页、主界面、小月卡或领奖弹窗均可作为就绪画面，后续导航由任务和账号编排接管。

脚本拉起本机游戏后会先校验首帧和分辨率，再等待 `page_login`。
`src/patches/start_login_page_patch.py` 会检查资源下载和更新后重启两种弹窗。
只有同一帧的确认按钮和弹窗正文都匹配才点击。游戏已打开时也会检查设备校验的首帧。
两种提示分别计时，同一种提示至少间隔 5 秒才重试。下载和校验不占用任务导航时间，用户可以随时取消启动。

本机确认「检测到更新内容，游戏即将重启」后，旧窗口关闭时释放捕获和输入，保留待启动任务。
客户端自行重启，脚本沿用常规启动的窗口稳定检查和超时，再校验新窗口的首帧和分辨率。
识别到 `page_login` 后才继续调度。取消启动、确认失败或新窗口再次关闭时，正常的退出处理仍然生效。

显式点击开始或运行本机任务时，若捕获未连接或窗口位置异常，会按进程名和窗口类重新查找游戏。
最小化的窗口会还原，越界的游戏画面会在最近的显示器上居中，前提是当前分辨率能放下。
这一步不抢焦点，也不改变分辨率。窗口暂时找不到时，还会检查当前 Windows 会话中的国服和日服进程。
游戏仍在运行时只重试连接，超时或取消都不会再启动一个客户端。

窗口被其他应用遮挡时无需移动。本机后台识别、手动截图和截图测试任务不会为了截图激活或恢复游戏。
子会话和云游戏沿用各自的捕获与输入方式。

本机键鼠输入由 `src/interaction/game_interaction.py` 和
`src/interaction/mouse.py` 检查前台窗口。
普通输入需要时恢复并激活游戏，已在前台时无需等待切换。真实点击还会核对光标位置和该位置所属窗口。
拖拽使用左键并移动系统光标。失焦时中断后续拖拽，仍允许释放已经按下的键和鼠标按钮。
路线、音游等调用 `send_key_down(..., activate=False)` 或被动转向时
只核对焦点，失焦返回 `False`。
输入恢复最小化窗口时会重建该窗口的 WGC 会话。仅关闭旧会话会导致执行器的
`connected()` 检查失败，无法继续取帧。框架仍可能因最小化暂停任务。

本机仅提供 `WGC` 和 `BitBlt_RenderFull`，默认优先 WGC。`src/config.py` 在框架筛选后端前安装
`src/patches/window_capture_patch.py`，升级 ok-script 时需复核两个入口。

- Windows 构建号 19041 至 20347 可使用带系统边框的 WGC。启动和连接都会检查捕获接口，连接时仍由框架验证首帧。更新的系统沿用框架的无边框支持判断。
- `BitBlt_RenderFull` 让 `PrintWindow` 直接绘制到内存位图，
  按框架提供的窗口坐标裁出客户区。调用失败时丢弃本帧，避免误读遮挡窗口。
  若日志显示拒绝访问（错误 5），请检查脚本与游戏的权限等级。

2026-12-10 通过项目 MCP 在 Windows 10 19045、日服 1920×1080 上复测。用前台窗口完全覆盖游戏，
交替调用手动截图和执行器取帧。两个后端各采集 24 帧，均识别到主界面，中央场景在相邻帧间均有变化，
每次取帧前后的前台窗口保持不变。
同一轮取帧耗时中位数分别为 WGC 12.45 ms、RenderFull 38.60 ms。
普通权限下 WGC 也能取帧，RenderFull 对本次运行的游戏返回错误 5，程序拒绝该帧。

首次进入主界面时，导航等待主界面连续可见 1.5 秒，避免在每日登录弹窗出现前提前操作。
两次取帧间隔达到 1.5 秒时重新计时，防止漏掉两帧之间的弹窗。
小月卡通过卡框顶部的宝石识别。每帧先看“获得”弹窗，弹窗仍在就重试关闭。仅当小月卡仍可见时才补点卡框底部。
动画自行结束时，导航也能直接识别“获得”弹窗。等待期间沿用导航的总超时。

“牵绊提升”可能遮住任意页面。[识别器](../../src/image/bond_level_up.py)检查蓝色等级条、
新旧等级之间的双箭头和底部关闭提示的笔画，不依赖区服文案、角色立绘或“前往查看”按钮。
导航优先处理遮挡，只点底部空白处。新帧仍显示同类弹窗时至少间隔 0.5 秒重试，
关闭后重新识别当前页面。超级队列也会在[成员异常后](super_queue.md#失败重试与跳过)检查这种弹窗。

`src/patches/task_login_patch.py` 在执行器运行一次性任务前重置登录状态，并按任务的
`should_ensure_main_on_start()` 自动执行 `ensure_main()` 完成登录、领取小月卡并回到主界面。
一键日常和超级队列由各步骤确认起始页面，启动时跳过自动归位。仅调试当前画面的任务也可以关闭该前置步骤。
日常组内的步骤共用同一个执行器，由日常适配器决定是否需要返回主界面。

终端「单轮制作」、超级队列同名成员与随队制作、路线和日常的「自动生产」共用
[同一个单轮操作](super_queue.md#6-家园终端)。命令行 `-t 7` 只启动一轮。
「循环制作」使用只含一个单轮步骤的内置任务组，按需调度下一轮。随队制作不等待出炉或预约生产回访。

仅启动游戏或仅运行触发任务时，执行器会在首次调度前检查是否刚拉起游戏或处于登录、加载、小月卡阶段，
仅在这些状态下完成登录并返回主界面，避免在游戏内误触返回。

任务可用 `self.is_loading_screen()` 判断当前画面是否正在加载。
在 `self.loop()` 中调用 `self.is_loading_screen(frame)` 可复用本次取帧。
识别依据是底部徽标两侧分段装饰线的轮廓。切换页面时，每次识别到加载画面都会清零未知页面计时，并等待下一帧。
加载结束后，连续未识别页面的时间超过 `page_not_found_tolerance` 才会触发
`PageNotFoundError`。加载耗时仍计入导航总时限 `time_out`。

## 地图定位与传送

`BaseGameTask` 已包含 `MapMixin`。以下调用均使用当前连接的游戏窗口。

```python
pos = self.get_player_position()
print(pos.area_id, pos.map_name, pos.x, pos.z, pos.heading_deg)

arrival = self.teleport_to(100000, 1000001)  # 新芽山谷，狼嚎平原·星脉节点
view = self.open_region_map(101000)  # 保持弗利斯城邦的区域地图打开
```

定位会从主界面按 M 打开玩家所在区域，配准可见地形，读取金色箭头，连续两帧一致后回到主界面。
区域边缘可能限制平移，因此箭头可以偏离屏幕中心。地图标题、任务标记、详情卡和部分迷雾盖住地形时，配准使用其余可见地标。
箭头或地标证据不足时，任务会先平移、再放大重测。
连续两帧仍无法确认位置和朝向时抛出 `MapLocalizationError`。
已取得区域地图帧的调用方可以直接用 `src.image.map_location.locate_player(frame)`
读取单帧结果。证据不足时返回 `None`。

| 字段 | 坐标约定 |
|------|------|
| `x`、`z` | 游戏水平面上的世界坐标。地图只提供平面信息 |
| `pixel` | 原始地图纹理上的浮点位置，原点在左上，向右、向下递增 |
| `heading_deg` | 角色世界朝向，+Z 为 0°，+X 为 90° |
| `map_heading_deg` | 从画面正上方顺时针计算的箭头角度，单位为度 |
| `inliers`、`residual_px` | 地形配准采用的地标数及其中位拟合残差，残差单位为客户区像素 |

`teleport_to(area_id, waypoint)` 接受区域内的传送点整数 ID 或目录中的完整名称，调用方可用
`src.data.game_map.map_catalog()[area_id].waypoints` 枚举。进入家园经主界面 H 和确认框，家园内的四个目的地通过实体路牌交互。
普通跨图传送经 M、右下角世界地图、区域入口、目标详情卡与传送按钮。脚本会在加载后重新测量玩家位置，核对目标场景和出生点。

传送循环在 65 秒活跃时间内逐帧核对目标。
只有同一目的地和可用传送按钮或路牌仍可见时才重试，
加载后停止补发，直至主界面连续可见 1 秒。
期间取帧超时会重置连续计时，路线仍检查每张有效画面中的闪光标记。移动时取帧失败仍会中止导航。
从地图返回时通常等待 9 秒。若识别到加载页，脚本会继续等待传送完成，期间不按 Esc。
等待到达超时抛出 `MapArrivalTimeout`。

拖图时，脚本记录传送点到可点击区域的最短距离。
距离比上次记录缩短至少 8 像素（按 1080p 等比换算）时，重新计算 18 秒的等待时间。
来回拖动或持续丢失地形定位不会延长等待。单次定位最多用 90 秒，暂停时间不计。
若依次更换拖动起点并缩放后地图仍未移动，脚本会提前报错。

调试版任务列表中的「传送测试」提供按地图分组的「目标传送点」菜单。
选定点位后运行，任务日志会显示实际到达的地图、X/Z 和朝向。

可以分别捕获 `MapLockedError`（游戏明确提示区域未解锁）、`WaypointLockedError`（目标已核实，详情提示未解锁或只提供追踪）、
`MapLocalizationError`（可见地形或箭头不足）。三者均继承 `MapUnavailableError`。
入口缺失、按钮被遮挡、无法靠近路牌或落点核对失败时也会抛出
`MapUnavailableError`。

### 从更新 CDN 提取地图和家园资产

地图和家园资产提取工具共用 `tools/game_cdn.py` 下载 PC 热更新资源，由 `tools/game_assets.py`
解析清单、配置表和纹理。生成时不需要安装游戏，应用运行时只读仓库中的生成结果。
默认使用 `RELEASES` 中锁定的国服资源，`--server jp` 选择日服，`--server tw` 选择台服。
地图和家园每次各从一个区服提取。三个区服分别使用 `chs`、`jp`、`cht` 语言表。
台服 PC 的字符串池、配置表和纹理清单均锁定为 `3384957`，清单前缀为 `0release`。
同包的 `en` 表含带 `[AI]` 标记的文本，繁中同步只读取 `cht`。
字符串池和配置表共用 `--version`。若同次更新的纹理清单 `default_package` 单独编号，
用 `--texture-version` 一起指定。试用未锁定的表版本时，省略纹理号会按表版本查找纹理，
缺包时会报错。工具不会自动追踪新版本或回退到旧包。

12 月 17 日的日服客户端使用表 `35107086` 和纹理 `3510739`。
国服表已更新到 `35102511`。因国服本次纹理号尚未确认，显式锁定国服 `3403586`。
家园和地图引用的 619 个纹理资源在新表中都能按原路径定位，
且与新版日服对应资源的 SHA-256 逐项一致。
此核对只覆盖项目用到的资源。

清单按对应的 `.hash` 校验，按需下载包含所选资源的 `.r` 包，核对文件大小、CRC 和切片。
缓存位于 `cache/game_cdn/<区服>/<实际包版本>/<包名>/`，可用 `--cache` 改位置。
清单缺失或资源校验持续失败时，先确认区服和版本。要复查新版本，先用
`--version` 和单独的 `--output` 目录试导出，核对产物后再更新 `RELEASES` 和回归测试。

在仓库根目录运行 `uv run --locked python tools/extract_maps.py`
可重新生成地图资源。
`--area-ids 200000` 可只更新指定区域。提取器按瓦片转换亮度并缩小到最长边 1536
像素，传送点和投影继续使用原图的 8192 或 2048 像素坐标。
`--verify-overlay tmp/map-preview` 可生成开发用坐标核对图。
台服默认输出到 `<缓存目录>/tw/<表版本>/map/`。国服和日服沿用 `assets/map/`，
试提取日服地图时可用 `--output tmp/map_jp` 保留项目中的简中名称。
简中、繁中和日文区域及点位名称的 OCR 对照保存在 `assets/lang/map_names.json`。
更新各服译名只需[同步游戏文本](#同步游戏文本)，无需下载纹理。

#### 家园配方和家园终端

在仓库根目录运行以下命令即可更新 `assets/home/` 下的配方、建筑、订单和物品图标。
首次提取时可以从空目录开始。提交时一起检查四个子目录的改动。

```powershell
uv run --locked python tools/extract_home.py
```

国服默认写入项目目录。日服和台服默认写入 `<缓存目录>/<区服>/<表版本>/home/`，保留家园终端用作
gettext 原文的中文名称。`--output` 指定四个子目录的共同父目录，`--csv` 可另存配方清单。
以下命令演示导出国服核对数据、试提取日服和台服资产以及运行回归测试。

```powershell
uv run --locked python tools/extract_home.py --output tmp/home_cn --csv tmp/home_recipes.csv
uv run --locked python tools/extract_home.py --server jp `
    --version 35107086 --texture-version 3510739 --output tmp/home_jp
uv run --locked python tools/extract_home.py --server tw
uv run --locked python tools/extract_maps.py --server tw
uv run --locked python -m unittest discover -s tests -p "test_extract*.py"
uv run --locked python -m unittest discover -s tests -p "test_home*.py"
```

整批更新共用一个 `GameResources`。订单直接使用本轮生成的配方，旧索引只用于识别可清理的文件。
各模块的分工如下。

| `tools/home/` 模块 | 职责 |
|---|---|
| `tables.py` | 按 ID 索引配置表，解析奖励、物品、原始图标路径和本地化名称 |
| `buildings.py` | 关联管理页建筑、工作动画、矿场预览和生产组 |
| `recipes.py` | 按生产组生成普通配方、品质分支、锻造掉落和基础生产时间，导出 CSV |
| `orders.py` | 汇总订单需求和背包物品 |
| `textures.py` | 去重并导出物品图标，检查图集尺寸和每帧透明通道，编译建筑模板并回读验证 |
| `output.py` | 追踪各索引引用的文件，发布已校验的产物，清理失效引用，写入失败时回滚 |

所有图标和模板在临时目录中生成并通过解码校验后，才会替换内容有变化的文件。
仅清理旧表引用且已无任何表使用的资源。

- `items/` 按原始纹理名存放家园物品图标，同一纹理只导出一份。
  配方和背包的 `icon`、矿场的 `preview_icon` 都只保存文件名，
  运行时通过 `ITEM_DIR` 定位。
- `buildings/buildings.json` 按游戏 ID 收录整张 `home_building` 表，包括没有生产配方的建筑。
  通过 `home_building_group.type` 关联 `home_building_type`，
  仅为 `homeManageTab` 非零的建筑提取图片。
  `buildingPixelIcon` 指向静态图。`frameTexture` 通过 `frame_texture` 取得动画图集、列数、行数和有效帧数。
  两者在内存中合成 `buildings/templates/<摘要>.bin`，建筑表的 `template` 和 `animation_frames`
  分别记录模板文件名和有效动画帧数。共用外观的建筑只生成一份模板。
  生产建筑另存生产类型、生产组、卡片布局和分类页签。
  采集建筑从 `home_building_homecollection` 读取采集方案。若建筑贴图重复，
  再按 `home_building_collectionplan.products` 的第一项查 `products_collection.dropShow`，
  将对应物品的图标文件名写入 `preview_icon`。
- `recipes/recipes.json` 中的 `recipes` 由游戏的 `products` 表生成。
  `RECIPE_IDS` 中的配方图标和矿场预览图去重后导出到 `items/`。
  同一 `products_multi_quality` 组按最小生产 ID 合并，
  `outputs` 保留每条原始 `product_id`、品质、物品类型、ID、名称和数量。
  无产出的占位行单列在 `skipped_empty_product_rows`。
- `groups` 通过 `home_building_production.groupId` 关联 `home_building`，一条配方可以有多栋建筑。
  `portable` 对应 `isQuickProduct`。组 0 没有可确认的生产建筑，保留空列表。
- `ingredients` 中每项都是一项需求。单一原料直接记录数量，`options` 表示可选原料，
  分别来自 `products_material_group` 和 `food_material_group`。料理另存原料品质和
  `affects_quality`，区分是否参与成品品质计算。
- `forging_recipes` 来自游戏的 `accessory_product` 表，保存锻造铺套装卡面 `icon`，
  并为 `ingredients`（常规材料与元素微粒）、`targeting_cost`（定向材料，如织造图谱）和
  `possible_outputs`（展开嵌套掉落表所得装备，含部位 `slot`、品质 `rarity`、
  套装 `set_id`/`set_name` 与万分比掉率 `weight_bps`）分别导出物品 `icon` 到 `items/`。
  两类配方均以 `seconds` 记录单次基础生产秒数
  （`accessory_product` 的分钟耗时换算为秒）。`batch_limit` 记录单次生产上限（`numberLimit`），
  `satiety_cost` 记录饱腹值消耗（`satietyScore`）。同组各品质的这三项数值必须一致。

普通配方按 `recipe_id` 查询 `RECIPES_BY_ID`，锻造配方单独查询 `FORGING_RECIPES_BY_ID`。
两个来源表各自编号。物品用 `(item_type, item_id)` 唯一标识，不同配方可以产出同一物品。

- `HomeRecipe` 表示一张配方卡，包含生产建筑、分类页签、原料需求和可能的品质版本。
- `ingredients` 中的每个 `IngredientSlot` 都必须满足。固定原料也表示为只有一个选项的槽位。
  每个选项是一个 `Ingredient`，保留所需物品、数量和品质。
- `products` 中的每个 `Product` 表示一种产物，保留产量、品质和来源行 `product_id`。
  同一卡片的多个品质对应不同结果，不能把各品质的数量相加。
  例如金麦面粉的配方 ID 是 400101。
  优质金麦面粉的生产行 ID 是 400102，物品 ID 是 1400102。
  磨坊每次产出 1 份，金麦面包的一组原料需要 6 份面粉。
- `ForgingRecipe` 保存套装卡面 `icon`，`possible_products` 只记录可能掉落的装备。
  定向锻造的 `targeting_cost` 和日常锻造所需的 `ingredients` 分开计算；
  加载时两张配方表共用 `(item_type, item_id)` 单例，原料、元素微粒、定向材料与掉落装备的
  `Item.icon` 均可直接读取。`FORGING_RECIPES_BY_ID` 不进入 `RECIPES_BY_BUILDING`
  与家园终端的 `ITEM_RECIPES`。

代码中统一用 `HomeBuilding` 指代已知家园建筑。`HomeBuilding.from_id(20231)` 和
`HomeBuilding("workshop")` 都返回 `HomeBuilding.WORKSHOP`。界面显示名取自
`display_name`，交给 gettext 翻译。引用建筑的配置只写入 `.value`，它是枚举成员名的小写形式。
不要随意重命名已有成员。

##### 家园订单和背包

- `orders/orders.json` 从 `home_exchange_order`、`home_exchange_item`、
  `common_item` 以及本轮普通与锻造配方生成，一并收录锻造原料与定向材料等可入包常规物品
  （如织造图谱），保留订单等级与需求、背包物品 ID、分类、星级、品质和图标。
  背包物品复用同版本配方、锻造和矿场预览图标，其余物品图标补充到 `items/`。
  更新数据时运行家园订单回归，检查所有中高级需求的产物和图标。
- 在家园终端点「更新背包库存」会先收取并完整扫描常规分类，再更新规则结果。手动任务页不再提供此入口。
  盘点不创建制作候选。单轮制作按本轮读数重新评估规则。
- `HomeInventory(task).scan()` 不接收物品列表。每次遍历所有常规分类，以物品 ID 为键返回数量，不访问装备页。
  完整扫描成功后，未出现的物品按零库存处理。扫描失败时不将库存清零，也不按配方拆分重试。
  滚动重叠按 ID 去重，同图的作物和食材按星级或品质条区分，两个相同图标的罗盘通过详情标题区分。
- 看板每行最多四张。首次查看缺料的中高级订单时，按等级、数量和图标确定所需物品。普通订单只交现货。
  `BoardScan.counts` 保留本次可靠的持有量。相同物品只抵一次现货，实际交付用看板剩余订单数减少确认。
- `HomeOrderTask` 先交现货，按整单预留与共用产出登记净缺口。独立预设只跟进原卡，不顺带执行无关规则或锻造。
  「一键日常」中的 `home_order` 步骤沿用订单任务的设置。不同启动方式的补制和回访规则见[看板交付](super_queue.md#看板交付)。
- `TerminalState.snapshot` 只接收完整扫描结果，按相邻快照计算库存变化。
  常规制作与锻造共用本轮库存，按已确认的消耗扣减可用量。元素微粒在选料页核对。
  账本归属和交接条件见[账号账本与交接](home_refactor.md#账号账本与交接)。

##### 家园建筑识别与生产

家园建筑编号识别与批次核验参考了
[Pelom777 的 PR #253](https://github.com/longer-sausage/ok-ap/pull/253)，
基于 [18a3c5e](https://github.com/Pelom777/ok-ap/tree/18a3c5e1ca981601826516a93ac8953d633973a8)。

游戏新增建筑时，在 `src/data/home_buildings.py` 补充对应游戏 ID 并重新提取资源。
提取工具把静态图和每个有效动画帧缩放到 62×56，逐像素保存三个 BGR 通道的总和（uint16）
及稳定性权重（float32），用 zlib 压缩。权重取决于各帧中的不透明程度和颜色变化，火花等动态区域的权重较低。
模板头按小端序记录版本 `HBT1`、宽高、含静态图的样本数和源素材摘要。
摘要取版本、帧尺寸及各帧 BGRA 像素的 SHA-256 前 16 字节。改变预处理算法或文件布局时，
同步更新 `src/image/home_buildings.py` 的 `_VERSION` 并重新提取。
运行时按模板加载一次，校验文件头、解压长度和数值范围，恢复平均颜色并缓存用于匹配的轮廓和权重。

二进制模板无法还原动画。逐帧回归直接从 `cache/game_cdn/` 读取国服资源包，只在内存中解码。
测试期间不会下载资源。缺少缓存时，依赖原始帧的用例会跳过，先运行上面的国服提取命令即可补齐。
实机截图、遮挡物干扰和模板完整性测试始终使用仓库中的资源。

家园的 `Page` 导航只保留家园主页和订单。
自动孵化、家园订单、家园终端和装备制作
都通过 `BuildingNavigator` 进入建筑管理。
已在列表时直接扫描。仍在家园主页就重试管理入口，仍在生产详情就重试返回。
详情面板尚未完全消失时，列表页签可能已经出现。等卡片间的纸面露出后再识别和点击。
列表按列定位，根据可见区域核对局部明暗和颜色，避免奇波和收获图标主导结果。
普通生产、装备制作和采集的详情页分别有自己的建筑位置。

手动单、队列单、锻造单和已接受的看板缺口可以逐级规划可制作的前置。单轮默认先收取再完整盘点一次常规背包，
同轮换建筑、拆批或重算缺口时复用这份快照。关闭轮前开关后不自动收取或访问背包，只用面板可核实的数量。
[补货规则](home_refactor.md#主动盘点与补货)使用 `TERMINAL_RECIPES`。
数字目标按本轮背包实数加兼容在制、扣除交付预留后计算缺口。
尚未开工的请求不计入库存。MAX 忽略成品数量。
两者只用现有直接原料，通过 [plan_batches](../../src/home/replenishment.py) 拆批，最小下单数量按同一规则本轮合计判断。

详情预览与排产共用 [group_by_building](../../src/home/grouping.py)。
[Dispatch](../../src/home/dispatch.py) 按组遍历，同类建筑逐座核实空位，组内多条 MAX 轮转。
某个配方缺料或未解锁时继续检查其他配方。已满的实例在本轮内复用满位结果。
同轮同款可以跨槽、跨建筑拆批。上一轮同款仍在制时跳过该物品，其他配方继续。
[建筑实例](../../src/home/stations.py)用于本轮定位和分配，后续不按旧工位图标和数量重新匹配。

[ProductionPanel](../../src/home/production.py) 和锻造面板在选定数量后[识别本批总耗时](../../src/home/reading.py)。
点击前保存数量、耗时和请求分配。普通道具用 [BatchStart](../../src/home/execution.py) 校验原空槽的即时变化，
锻造按空槽减少量确认。确认后累计建筑队列时间，定量请求按开工量扣减一次。
开工核对超时会冻结对应物品，页面恢复后其他物品继续。[全局收取](../../src/home/collection.py)只结束已确认且到期的在制记录。见[开工和领取](home_refactor.md#开工和领取)。

生产任务在同一帧核对建筑和队列。工作台与防具台共用贴图，详情页按生产类型区分布局。
风铜、闪锡、镜铁、空铁矿场也共用贴图，列表只能定位候选格，详情页还要核对采集清单的首项。
收获图标有时显示副产物，无法据此判断矿种。

终端「道具」页指定星级时按常规背包物品 ID 下单。`ITEM_RECIPES` 关联可生产的常规物品和配方，不同星级各占一项。
`TERMINAL_RECIPES` 另为多星级配方提供高、低品质优先两种请求。
`FOOD_PRIORITIES` 记录游戏选料方向，`output_ids` 将请求映射到可核销的实际成品。
不限星级的请求键不进入背包、库存差值或看板。选料和核销规则见[家园终端](home_refactor.md#食物星级与选料)。
`CRAFTS_BY_BUILDING` 按建筑和配方 ID 去重，供生产面板核对候选卡片。
从 `RECIPES_BY_ID` 提取配方时请检查建筑映射、页签、品质控件、每次产量和物品译名。
同图物品需要额外核对星级或原料。锻造掉落和建筑等其他类型不进入 `ITEM_RECIPES`。

终端「装备」页使用 [home_forging.py](../../src/data/home_forging.py) 的
`EQUIPMENT_TARGETS_BY_ID`、`EQUIPMENT_OPTION_GROUPS` 与 `FORGING_RECIPES`，
提供部位、套装和品质筛选、拼音搜索、候选配方说明和锻造次数下单。该页不启动制作。
锻造配方单独索引，不并入 `RECIPES_BY_BUILDING`。

[锻造面板](../../src/home/forge.py)核对套装竖卡、难度、原料、数量预览与空槽变化，禁止消耗织造图谱。
[锻造请求](home_refactor.md#装备按锻造次数结单)只按实际确认开工的次数计入进度，不盘点装备或统计掉落。
旧版按目标件数登记的请求必须重新填写次数，不能自动投料。

配方和矿场预览图统一为 252×252 RGBA 无损 WebP。提取时启用 `exact=True`，
并用 OpenCV 与源图逐像素比对，确保全透明像素的 RGB 也不会改变。
识别时按游戏画面高度统一缩放。
1080p 下紧凑卡、宽卡和右侧成品图分别为 78、116 和 144 像素。
两种星律罗盘共用一张图，工作室中还要核对原料才能确认选择。
物品图和二进制建筑模板由提取工具维护。建筑管理入口、页签、队列和领取按钮等控件仍按内置模板流程维护。
`tests/fixtures/home_recipes.json` 只记录原始整屏截图上各卡片的预期中心位置，用于回归测试。

### 彩色显示地图

`src/data/map_images.py` 按区域选择社区地图，每次直接下载一张无标记的 WebP 全图。
新增来源时，在 `_sources` 中按优先级提供图片地址，并核对整图范围、方向和主要地形。
社区图的分辨率、配色、压缩质量和局部细节可以不同。

下载和读取缓存时，先检查图片尺寸、宽高比和颜色。将彩色图和内置参考图缩到 192 × 192，
比较灰度分布及去除平滑背景后的地形细节。两项空间相关系数分别达到 0.80 和 0.55 即可使用。
通过后将原始 WebP 原子写入 `cache/maps/<区域 ID>.webp`。缓存损坏时重新下载。

编辑器与调度器共享后台加载。报告和工坊封面只使用就绪的内存地图或本地缓存，不等待网络。
定位始终使用随程序分发的灰度参考图，显示时按原图投影范围缩放社区图片。

## 用户数据与实机配队

### 巡游调度器

`SuperQueueTask` 从 `user_data/patrol/<目录>/` 加载一条巡游。普通巡游仅保存 `patrol.json`，
使用内置 `PatrolScheduler`。需要扩展回调时，在该目录添加自定义 `meta.py`，支持同包相对导入。
工坊加载前核对安装登记、撤销状态和实际文件。含脚本作品另需逐版本确认。
工坊的代码和数据来自同一份临时副本，需要长期保存的结果写到作品目录外。

`patrol.json` 使用版本 1，支持单起点和多子路线两种兼容格式。
单起点格式在顶层声明整数地图 ID `area`、传送点 ID `waypoint`、
可选 `start_height` 与 `points`；
多子路线格式用非空 `subroutes` 数组替代顶层
`area`/`waypoint`/`start_height`/`points`，
每条子路线可从同一张或不同地图的传送点出发，
独立配置可选 `name`、`area`、`waypoint`、`start_height`、`points` 和 `options`。
起点取实际传送落点，可选的 `start_height` 是起飞后、第一段出发前的相对升降米数，
缺省使用调度器的 `launch_height`。
各点按数组顺序连接，`x` 和 `z` 是世界坐标，`height` 是停稳后的相对升降米数。
起点和途径点均支持 −1000 到 1000 米，0 表示保持高度。
全程、子路线和单点均可携带 `options` 对象。编辑、调序、合并和分享会保留这些参数。
内置巡游的 `launch_height`、`ascent_speed`、`descent_speed`、`cruise_speed` 和
`switch_interval` 优先使用子路线的选项，缺省时使用根选项，再使用[内置值](../index.md#地图巡游)。
显式 `start_height` 优先级最高。速度为有效正数，起点升降为 −1000 至 1000 米，
切人间隔为 0 至 3600 秒。自定义巡游保留其飞行参数约定及切人间隔覆盖规则。
在「巡游管理」中可直接新增、导入、调序、重命名、删除子路线，或将多条巡游合并为一条新巡游。

「运行巡游」将所选巡游编译为顺序任务组，默认执行一轮。管理页单独试跑不改已配队列。
方案仍在 `user_data/configs/patrol_plans.json`。在超级队列中可直接添加巡游包。
[巡游接入层](../../src/patrol/queue_adapter.py)按行维护 `PatrolCheckpoint`。同一目录出现两次时，两个步骤独立记录进度和报告。

- [PatrolRunner](../../src/patrol/runner.py)限制每条子路线的尝试次数。
  总次数取成员允许的次数与 6 的较小值。主页默认首次尝试加 5 次重试。
- 连续失败 3 次，或遇到 `MapLockedError`、`WaypointLockedError`、`RouteRetriesExhausted`，将当前子路线移到包内队尾。本轮只处理轮初的待办，仍有待办的包移到外层队尾。仅剩一条子路线时直接原地重试。
- 原地重试依次等待 1、2、4、8、16 秒。切换执行对象后重新计算连续失败次数和等待时间，保留各自的累计失败次数。松键失败时先确认按键释放，再处理被掩盖的停止或交接请求。暂停、停止、关闭窗口和脚本交还控制权不会触发后移。
- 覆写 `run()` 的脚本按整包执行。自定义策略需在实际使用的类上声明
  `queue_replay_safe = True` 才能重试，后移保留已消耗的次数。
  模块初始化和构造器失败时不重放脚本。

每次尝试都从同一份受信快照加载代码和计划。后移只保留数据。计划内容变化时废弃旧断点，工坊临时目录变化不影响续跑。
默认调度器从当前子路线起点重新起飞，重走已到达的点以重建相对高度。
已成功的 `on_point` 不重做，中途抛错的回调可能再次调用。
剩余时间包含后移子路线重新起飞和重放的成本，排除已放弃的子路线。

报告按原计划顺序保存各子路线的轨迹，重飞只替换当前子路线的轨迹。
`completed_segments` 只记录实际完成的点。
有子路线被放弃时，整包以 `failed` 收尾。
`failed_subroutes` 列出从 1 开始的 `subroute` 编号和 `error`。
重复的临时失败可沿用已有报告，终局失败和停止时重新写入报告。
成功后的报告写入遇到 I/O 错误会单独重试一次，写入失败不会触发重飞。

运行路线与运行巡游共用 `RouteQueueEditor`。显示队列、打开选择菜单或读取方案时刷新可用路线，增删、排序使用当前列表。失效项保留目录名并标为不可用。这个列表仅用于界面展示，执行时仍逐项重新读取文件。

跨图巡游报告除总览 `map.png` 外，还会为每张地图单独输出 `map_<area_id>.png`。

「超视距定位」默认关闭。启用后，同次队列按账号和地图共享特殊奇波坐标。后移或放弃当前行保留会话和已认领记录。
传送、切难度和同账号重登只需重建短时观测。跨日和击杀暂不自动清除目标。
默认巡游在起飞升降后和到点升降后停稳复核，旋转镜头确认视锥方向，并用多帧距离和俯角估算水平位置。
包内最后一条待办飞行成功且定位仍有效时，再做一次终点定标。定标失败计入该子路线的尝试次数。
若未定位浮标始终贴边且读到 105–140 米，距下一点仍超过 60 米，正常水平巡航每段最多额外停一次。
自定义 `run()` 或 `approach()` 不会触发途中刹停。
调用内置 `go_to_start()` 和 `go_to_point()` 仍会在停稳时定标。
定标期间内置切人暂停，工坊的 `on_frame()` 仍会收到定位帧。自定义 `detect()` 产出的记录与内置浮标分开去重。

青星（`field`）表示画面测距估计，黄星（`minimap`）表示小地图内圈定位，粉星（`sighting`）表示发现时的玩家位置。
报告的 `discoveries` 保留本队列项新发现、升级定位或坐标修正超过 15 米的目标，以及工坊的自定义记录。
有目标时，`session_targets` 另存本巡游所涉地图的会话快照，
以 `area_id` 和 `target_id` 联合标识，不影响报告地图的缩放。

```json
{
  "version": 1,
  "name": "悬停示例",
  "area": 200000,
  "waypoint": 2000001,
  "start_height": 18,
  "points": [{"x": 0, "z": 0, "height": 6, "options": {"wait": 2}}]
}
```

```json
{
  "version": 1,
  "name": "跨图巡游示例",
  "options": {},
  "subroutes": [
    {
      "name": "北线",
      "area": 100000,
      "waypoint": 1000003,
      "start_height": 12,
      "points": [{"x": 0, "z": 0, "height": 0, "options": {}}],
      "options": {}
    },
    {
      "name": "南线",
      "area": 200000,
      "waypoint": 2000001,
      "points": [{"x": 10, "z": 20, "height": -4, "options": {}}],
      "options": {}
    }
  ]
}
```

请用编辑器选取实际可达的坐标。以下 `meta.py` 在有停留参数的点继续扫描，并记录发现。

```python
from src.patrol import PatrolScheduler


class Survey(PatrolScheduler):
    launch_height = 12
    switch_interval = 1.5
    ascent_speed = 8
    descent_speed = 8
    cruise_speed = 12

    def on_point(self, index, point):
        self.wait(point.options.get("wait", 0))

    def on_discovery(self, discovery):
        self.task.log_info(f"{discovery.source} {discovery.xz}", notify=True)


META = {"name": "悬停巡游", "scheduler": Survey}
```

| 接口 | 约定 |
| --- | --- |
| `META["scheduler"]` | 类或工厂，接收 `(task, plan)`，每次返回新的 `PatrolScheduler` 子类实例 |
| `self.task`、`self.plan` | 游戏任务和本次计划。任务提供取帧、输入、OCR、暂停感知的 `loop`。计划包含 `area`、`origin`、`points`、`options` 和包目录 `directory` |
| `on_frame(frame)` | 每次定位成功且允许操作时调用。默认按队伍槽位轮换，重试时从头像栏确认已切人再推进。间隔由 `switch_interval` 控制。已有的 `plan.options["switch_interval"]` 优先。接近停靠点和升降时延后切人，避免切换动画干扰松键。覆盖可替换动作，调用 `super()` 可保留切人。移动中应快速返回 |
| `on_point(index, point)` | 到点、停稳、升降后调用。索引从 0 开始。可调用 `wait(seconds)` 悬停并继续定位、识别和执行帧动作 |
| `approach(point)` | 可单独替换水平导航。返回前确认已停稳。使用 `self.locator.locate(frame)` 会同步更新位置、发现和帧动作，`go_to_point` 继续处理升降、到点回调和进度 |
| `detect(frame)`、`mark(xz, source)` | 前者产出坐标和来源，默认每 0.18 秒检查一次。可用 `yield from super().detect(frame)` 保留内置检测。后者主动登记发现并去重。`minimap` 表示估计目标，`sighting` 表示观察位置 |
| `on_discovery(discovery)` | 新发现或位置细化时收到 `xz`、`source`、`segment` 和 `seconds`。报告段号从 1 开始，起飞阶段为 0 |
| `run_subroute(subroute_index)` | 从指定子路线的传送点起飞，按计划的全局点索引依次导航。子路线索引从 0 开始。默认 `run()` 按顺序调用，队列执行时由 `PatrolRunner` 选择待办 |
| `run()` | 可接管顺序、重试或停止条件。调用 `go_to_start()` 传送起飞，`go_to_point(i)` 导航并执行到点动作，`change_height(m)` 原地升降。自定义顺序可覆盖 `remaining_seconds()`。保留 `execute()` 管理报告和异常 |

升降按 `ascent_speed`、`descent_speed`（米/秒）估算，`cruise_speed` 是水平速度初值。
`coast_seconds` 用于按实测速度提前松开方向键，默认预留 0.7 秒滑行。
默认 `arrival_radius = 6.0` 米，同时用于水平减速和停稳后的到点复核。可在调度器子类中调整为正数。
水平接近最多尝试三次，每次松键后重新定位。
遇到 `RoutePathBlocked` 时，每个点最多额外爬升一次，约 8 米。
水平导航异常退出或近距离调整时，通过连续的小地图定位判断是否仍在滑行。
确认滑行且能读出镜头方向时，短按反向键制动，再复核是否停稳。任务取消时只释放按键。
升降和 `on_point` 在水平接近成功后各执行一次。升降中首次失去定位时松键，
确认停稳且偏移不超过 3.2 米后，仅补剩余升降时间。
传送落点仍需在 3 米内，主界面等待超时
（`MapArrivalTimeout`）或区域地图定位失败时可用小地图复核。临时传送错误最多重试一次。

默认 `run()` 逐点发布进度，手动跳过可在当前点结束时生效。断点用于重试，定时任务等整包结束或明确后移后再接手。
跨包共享定位会话，未完成的点位、失败次数和尝试进度仍按行隔离。
停止或异常退出后重新启动，管理页和超级队列都从第一条子路线起飞。
每次通过 `strategy_package` 选择内置实现或加载自定义策略。覆盖 `run()` 的策略自行管理执行顺序。
报告中的 `completed_segments` 记录已完成点，轨迹、发现和耗时按每次执行独立保存。
`started` 和 `finished` 是带本地时区的 ISO 时间，与 `Progress` 快照的起止时间一致。
报告的 `subroute` 从 1 开始，旧报告缺失时按当前路段或已完成点中的最大编号推断。
GUI 读取任务发布的 `Progress` 快照。地图、报告和工坊预览共用世界坐标投影。
运行结束后可通过 `task.progress.report` 取得报告目录。
巡游管理页在后台调用 [`latest_report`](../../src/patrol/progress.py)，按当前策略的规则解析路线，
从与当前完整计划相符的最近有效报告重建显示快照。历史报告不参与调度或目标定位。

### 路线导航与类型扩展

所有路线由 `SuperQueueTask` 接入游戏执行器。普通路线在 `route.json` 中选择内置类型。
需要自定义行为时，在「路线管理」中选中路线，点击「打开路线目录」，
在 `user_data/route/<路线目录>/` 中添加 `meta.py`。

主页「运行路线」将路线目录、顺序、难度、循环开关和最短轮时编译为一个预设组。
每个队列项都重新加载路线并创建独立调度器。同一目录可重复出现。管理页试跑只执行当前路线一次。
组内路线执行结束后才允许独立原子任务插队。子路线末尾保存断点，后续重试不会从第一条已完成的子路线开始。
任意一次调度只运行一轮，循环由根调度器决定。最短轮时从本轮首项开始计算，限制本组的下次启动。
同一方案下其他独立组仍可执行。详见[超级队列说明](super_queue.md)。

异常恢复先松键，再核对窗口和游戏状态。主动停止、退出、松键失败和闪光保护优先于自动重试。
云游戏另有串流恢复流程。跨步骤重试时从当前新画面重建定位和输入状态。
工坊纯数据作品由内置策略执行。含脚本的作品必须逐版本确认信任，文件发生变化后原授权失效。

「保存方案」将当前设置写入 `user_data/configs/route_plans.json`。
每个方案名对应一个对象，`queue` 按顺序保存路线目录名，`repeat` 保存循环开关，
`min_cycle_ms` 保存最短循环时间。旧方案缺少该字段时按 `0` 读取。
`map_difficulties` 按区域 ID 字符串保存指定的难度整数。
新芽山谷 `100000` 支持 1–7，弗利斯城邦 `101000` 支持 2–7。
缺省区域按「保持当前」处理。
「读取方案」将这些设置写回任务配置并刷新界面。重置任务或删除路线后，
已保存的方案仍可读取，缺失的目录在原位置显示为「不可用」。
主页和超级队列复用[路线适配器](../../src/route/queue_adapter.py)和 `src/route/map_difficulty.py`。
组内的难度声明约束同组后续路线，实际操作延迟到目标地图的到达校验。单独执行难度行要求目标地图与玩家所在地图相同。
核对中央档名和底部状态，区分预览、已启用和未解锁。只有成功回读当前档位才能移动。切图、切号与插队时区分期望档位和实际档位。
在本次运行内复用已核验且仍有效的结果，临时任务切换难度后按原组要求重新核对。
锁定或无法核实时阻止依赖该档位的路线。管理页单跑不会带入主页的难度和自动生产。

新建时从[内置策略](../../src/core/strategies.py)选择「刷闪」或「收集」，默认选择「刷闪」。
`RouteStore` 创建、读取、合并时均不写入默认脚本。合并结果按所选类型执行，
不会拼接来源目录中的 Python 代码。使用额外的包或资源时，请把依赖放入目标路线目录。
旧模板的处理见[迁移和回退](route_strategy_refactor.md#迁移和回退)。

**只运行可信代码。** 列表通过语法树读取写在 `META` 中的类型和名称。
要在界面中切换多种类型，请直接写出各项的字符串 ID 和名称，
保存后切回路线管理即可刷新选项。每次录制、回放或运行自定义路线时，
程序在独立的 Python 包中加载 `meta.py` 并创建调度器。内置类型走注册表，不导入作品代码。
可在文件中直接定义类，也可把类放在同目录的 `my_scheduler.py`，
用 `from .my_scheduler import MyScheduler` 导入。复制整条路线即可带走这些文件。

**重试许可。** 只有能安全重复整次执行时，才在自定义调度器类中显式写
`queue_replay_safe = True`。这也适用于依赖模块、开局处理、复苏和云端重连。
直接从脚本返回内置类不会赋予整个脚本重试许可。重试期间更改类型或配套 Python 文件时，
旧执行会停止，重新启动才加载新策略。

只需要一种行为时，可以直接指定调度器。
下面的完整 `meta.py` 会按顺序走一遍后结束，无需改动 `route.json`。

```python
from src.route import DefaultScheduler

META = {"name": "单次导航", "scheduler": DefaultScheduler}
```

**替换整个流程。** 在用户配置中继承 `BaseScheduler`，实现 `run()`。
调度器负责一次执行中的传送、路段顺序和异常重试，完成后应返回，让任务推进队列。
已有自定义 `run()` 若自行循环，需要移除该循环。
下面的例子只走到第一个途径点，停留两秒后结束。

```python
from src.route import BaseScheduler


class FirstPointScheduler(BaseScheduler):
    def run(self):
        self.go_to_start()
        self.go_to_point(0)
        self.task.sleep(2)


META = {"name": "仅第一点", "scheduler": FirstPointScheduler}
```

**在同一条路线中切换类型。** 也可把上例最后一行换成下面的映射。
此时按 `route.json` 的 `type` 选择调度器。

```python
from src.route.collect_scheduler import CollectScheduler
from src.route.shiny_scheduler import ShinyScheduler

META = {
    "shiny": {"name": "刷闪", "scheduler": ShinyScheduler},
    "collect": {"name": "收集", "scheduler": CollectScheduler},
    "first": {"name": "仅第一点", "scheduler": FirstPointScheduler},
}
```

- 路线管理可切换这条路线的类型，选择只更新 `route.json`，保留录制和途径点参数。
  自定义名称可直接显示，随项目发布的名称需补齐 gettext 翻译。
- 要临时试跑，在任务代码中调用
  `self.run_route(route, scheduler=FirstPointScheduler)`，只影响这一次。
  调度器也可以是接收 `(task, route)` 并返回新实例的工厂。

`self.task` 提供取帧、输入、暂停感知的 `loop` 等接口。
`self.route` 提供起点、途径点、参数和原始路段。整条运行前会校验并缓存各段。
`go_to_point(i)` 从该段起点沿录制轨迹到达终点，索引从 0 开始。
动作导致角色偏离时，可用 `go_to_point(i, rejoin=True)` 尝试接回该段。
跳段时由调度器负责先到达合适的出发位置。

**复用顺序导航。** 继承 `DefaultScheduler` 可保留按顺序移动的流程，只改到点动作。例如按每个点设置的秒数停留。

```python
from src.route import DefaultScheduler, PointResult


class WaitScheduler(DefaultScheduler):
    def on_point(self, index, lap):
        seconds = self.route.points[index].options.get("wait_seconds", 0)
        self.task.sleep(seconds)
        return PointResult.NEXT


META = {"name": "到点等待", "scheduler": WaitScheduler}
```

`begin_lap(lap)` 默认传送到起点。为兼容已有 `meta.py`，
它和 `on_point(index, lap)` 都保留 `lap` 参数，值固定为 1。
调度器不再调用旧的 `should_repeat`。到点后返回 `NEXT` 继续，
`REJOIN` 在下一段重新定位，`STOP` 提前结束当前路线并交给队列处理下一项。

只有允许重做前面途径点动作的类型才应开启 `retry_blocked = True`，
受阻后会从当前子路线的起点重试。队列重试同样服从路线的重试判断。
关闭重试时，自定义 `on_point` 调用前写入未确认标记，子路线完成后才清除。中途失败要核对动作结果，避免重复执行。
用 `RouteStore.create(..., type_id=..., options=...)` 保存路线参数，
用 `save_segment(..., options=...)` 保存终点参数。
两者都是 JSON 对象，重录默认保留原参数。

**取帧与输入。** 每次运行、新建、录制或预览都会创建独立调度器。新建时尚无路线，
构造函数收到的 `route` 为 `None`。只有整条运行调用 `run()`。所有操作都可通过
`on_frame(frame)` 检查画面，设置 `inspection_interval` 可在睡眠期间继续检查。
`before_input()` 在任务点击和按键前执行。`has_target_lock(frame)`
用于步行偏航时的锁定判断。抛出 `RoutePause(提示, frame)` 可暂停并通知玩家。
退出时任务清理调度器、取消控制和覆盖层状态。

#### 录制与回放

`src/route/task.py` 负责路线编辑和整条执行。新建时从小地图确认起始传送点，
必要时用区域地图定位。编辑器在执行器线程上录制和回放，
通过事件传递取消与保存请求。录制从上一点直接开始，首段从起始传送点开始。
开始和保存都用 `capture_manual_frame` 获取新帧。录制时即使编辑器在前台也可读取本机游戏位置，只在游戏有焦点时采样移动键。回放在确认起点后按需激活游戏以发送输入。
保存时的玩家坐标决定终点，录制与回放均无需选择奇波或点击地图追踪。

`src/image/route_navigation.py` 使用区域底图配准小地图，读取世界 X/Z 和朝向。
`src/route/navigation.py` 根据实际速度选择录制折线上的前方目标，
用小地图反馈修正转向，用录制的升降动作和场景地标校正飞行。失焦、
取消或长时间收不到新帧时松开移动键。单段回放和整条运行都以轨迹末点核对到达位置。

原地升降时，小地图坐标几乎不变。录制会保留升降键的按下、持续时间和松开位置。
回放按顺序合并同方向的连续输入，在升降期间核对小地图位置，
并用实机连续画面的地标变化检查长时间升降。已有的五项 V3 记录没有计时，
回放会按采样数估算悬停升降时间。地图只提供水平坐标，因此无法直接测量绝对高度。

地面回放沿路线朝瞄准点直行且距离超过 3 米时，
持续按住 W 至少 20 毫秒后才允许短按左 Shift。
每次冲刺按键保持 80 毫秒，随机间隔 0.45 至 0.55 秒再尝试下一次。
松开 W 后重新按下会重新计时，持续按住期间续按不会重置计时。

#### 固定路线收集

`src/route/collect_scheduler.py` 中的 `CollectScheduler` 复用
`DefaultScheduler` 的传送和分段导航。只有整条运行才会调用 `on_point`。
到点先下坐骑，飞行路段还会用当前子路线的区域和终点确认落地。
收集不注册闪光检测，也不调用索敌或战斗。每次按 F 前都用同一帧确认当前选中行。
矿石的白色轮廓可能穿过 F。路线只在按键列内、且同一行有采集图标时，
才接受匹配分数在 0.55 到 0.8 之间的提示。多个候选行同时成立时暂停按键，等下一帧再判断。
路线支持全部采集类别，拾取时检查各语言内置的非采集名称，独立于触发任务的开关和自定义黑名单。

主界面连续至少 3 帧、持续 0.75 秒没有 F 才能放行。工具动作开始时提示就可能消失，
砍树和挖矿从最后一次按 F 起至少观察 6 秒。捡蛋后等待最多 4 秒观察延迟出现的奖励页。
在已发出采集操作且主界面消失时，才检查 `resource_gathering.gather_result` 并关闭匹配的奖励页。
返回后重新确认主界面和 F 状态。窗口失焦时停止输入，无法确认的交互或遮挡不计入无提示时长。
单点收集使用 `task.loop`，45 秒活跃时间内仍未完成则抛出 `RouteNavigationError`。

#### 固定路线刷闪

沿路移动时，小地图定位中断超过 3 秒通常会报错。若此时识别到登场演出的跳过按钮，
脚本会保持移动键松开，最多等 60 秒，重新定位后继续原路段。脚本不会点击跳过。
首次遭遇出现的教学页仍需玩家关闭。

首领进入战斗时可能隐藏「骑乘」提示。回放切换到步行或到点准备索敌时，
若读不到骑乘提示，脚本会在同一帧核对战斗画面和步行普攻的鼠标图标。
两者同时可见即可确认已下坐骑，无需再按 T。仍能读到飞行提示时，以飞行提示为准。

`src/route/shiny_scheduler.py` 中的 `ShinyScheduler` 负责刷闪。
到点后下坐骑，从当前视角开始，每转约 90° 用鼠标中键索敌，原地扫一圈。
小地图朝向持续不变时补发转向。出现锁定或战斗画面后停止转向和索敌。
索敌或战后起飞时若主界面角色按钮在亮色背景上漏识别，
任务会在同一帧核对队伍槽位、小地图玩家箭头和步行时的骑乘提示，再执行索敌或起飞。
中立奇波身上出现带红晕的白色星标时，立即调用 `combat.combat_once()`。
本任务的 `ShinyRouteCombat` 将锁定星标也视为入战信号，
角色动作和切人仍由原战斗调度器负责。每秒检查一次首领血条。
连续两次读到红条比此前确认的最短宽度少至少 3 个逻辑像素时，
重新计算脱困等待时间。若连续两次读数都比此前最低值高出半条以上，
按新一条血重新记录基准，后续确认掉血才重置计时。单帧技能遮挡不会重置计时。
入战后或最近一次确认掉血后满 45 秒且仍能看到锁定星标时，
任务会重新取帧确认，再向侧后方拉开并朝目标跳进，换角度接战。
左右两侧各试一次后仍持续锁定，会报告本点未能清空。换位期间照常检查闪光。

脱战后继续剩余方向，第四个方向检查完就前往下一点。
若战斗结束时仍在播放全屏技能演出，任务会在原地继续检查闪光，最多等 6 秒。
大世界界面恢复后才转镜头、索敌或离开途径点。
步行途中若锁定镜头使角色持续偏离路线，回放会松开移动键，
只在新帧上仍见锁定星标时按中键，确认解锁后转回路线继续前进。

战后步行返回下一段起点时，刷闪调度器启用 `jump_on_rejoin`。直行超过 1.2 秒没有有效进展、
速度低于 1.8 米/秒且未锁定目标时，角色保持移动方向，按空格 0.15 秒尝试越障一次。
跳跃不重置受阻计时。连续 6 秒仍未取得进展时，依次向两侧各偏移 6 米尝试绕行。
绕行和普通路线行走均不触发这次自动跳跃，录制的跳跃仍按原样回放。

追敌偏离起点后，若下一段起飞前的步行坐标均在起飞点 4 米内且没有跳跃，角色从当前位置起飞，
再接回录制航线。当前位置距录制起飞点超过 14 米时，坐骑会先后退抬升，
再原地升高，以越过追敌时落下的岩台。飞行中若朝向正确、短暂抬升仍被岩壁挡住，
回放会短暂后退抬高，再单独抬高后继续向前。每条受阻的边只做一次这个动作。
小地图仍能定位、但连续 6 秒未能沿轨迹前进时，导航会报告受阻。

刷闪从起始传送点出发，清完最后一点就返回。传送、导航或途径点动作遇到可恢复的异常时，调度器会记录原因、重置战斗状态，再次传送到起点，从第一段重跑当前子路线。
起点传送连续失败 3 次，或同一子路线的移动和到点动作累计失败 3 次时，
调度器通过 `RouteRetriesExhausted` 将原异常交给队列处理。
成功传送只清零传送失败计数，避免反复传送到同一个受阻路段。
重跑要求游戏仍在前台且任务可继续执行。发现闪光后通知玩家，按当前策略决定全局停机或局部冻结。
手动停止、执行器退出或游戏提示地图或传送点未解锁时，结束该项操作。

**随行奇波收回与切人策略。** 到点确认下坐骑后，`ShinyScheduler._recall_kibo()`
优先检查目标锁定和战斗画面。发现目标时立即把当前帧交给索敌逻辑，不再等待召回。
否则读取右下角的 `map_ui.kibo_recall`（「唤回奇波」「喚回奇波」「キボを呼び戻す」），
命中后按 Z，等待提示变为 `map_ui.kibo_summon`（「召出奇波」「召喚出奇波」「キボを召喚」）。
4 秒内每次重试前都为按键和下一次识别预留时间。读不到提示时静默跳过，
按键后提示一直不变才记录超时警告，随后继续扫点。
其它游戏语言需要往 `assets/lang/map_ui.json` 补对应提示文字；
补齐前用 `{"pattern": "(?!)"}` 占位，避免误匹配。

飞行途中轮流按 1/2/3 属于路线策略，不放进通用任务。需要时复制下面这段到路线目录的
`meta.py`（或同目录的 `my_scheduler.py`），再把 `META` 的 scheduler 换成它：

```python
from src.combat.team_manager import TeamManager
from src.route.shiny_scheduler import ShinyScheduler


class ScanSwitchScheduler(ShinyScheduler):
    switch_interval = 1.5

    def __init__(self, task, route):
        super().__init__(task, route)
        self._next_switch = 0.0

    def on_frame(self, frame):
        super().on_frame(frame)  # 保留闪光奇波检测与暂停
        if not self.task.running_route_key:
            return  # 录制和回放不按键
        now = self.task.active_time()
        if now < self._next_switch:
            return
        visible, current, count = TeamManager.team_state(frame)
        if not visible or count < 2 or self.task._riding(frame) is not True:
            return
        # OCR 期间玩家可能切走窗口，发送按键前再次确认。
        if self.task.paused or not self.task._can_drive():
            return
        target = (current + 1) % count
        self.task.send_key(str(target + 1), down_time=0.05)
        self._next_switch = self.task.active_time() + self.switch_interval


META = {"shiny": {"name": "刷闪·扫描切人", "scheduler": ScanSwitchScheduler}}
```

示例复用路线循环提供的新帧，每隔至少 1.5 秒根据头像栏里的当前角色决定目标。
吞按键后当前角色不变，下次仍选同一目标。接近停靠点时可结合定位结果延后切人。

刷闪和巡游通过 `src/image/kibo_hunt.py` 调用同一个闪光图标检测器。
小地图取 1080p 等效的 256×256 原帧裁区，野外遮住同一裁区后按长边 960 等比检测。
检测框映射回 960×540 坐标系的右耳位置。
巡游据此换算地图坐标。刷闪确认后立即停止危险输入，默认全局停机，交给玩家接手。战斗逻辑独立识别红色锁定星标。
OpenCV 定位单个清晰图标，在同一位置核对蓝紫主体、粉耳和金色底座，再用线性 SVM 确认轮廓。
图标的外观统计和分类参数分别存放在
`assets/data/shiny_profiles.npz` 和 `assets/data/shiny_verifier.npz`。
同一区域只保留最匹配的完整框，不拆分重叠图标。CNN 仅用于离线对照。
旧路线的 `yolo_detect("shiny")` 也使用此单帧实现。
刷闪和巡游各自维护 `ShinyConfirmation`，仅同视图的新帧可以互相确认。
刷闪要求相邻两帧在 0.5 秒内命中，小地图和野外的右耳位移上限分别为 8、24 像素。
巡游允许中间漏一帧，时间上限 0.65 秒，位移上限分别为 16、48 像素。
详见[训练、回放与标注约定](shiny.md)和[闪光保护](super_queue.md#闪光保护)。

#### 路线存储格式 V3

`src/route/store.py` 只读写 V3。
每条路线占用 `user_data/route/` 下的一个目录，目录名是任务保存的选择。
程序只在该目录查找可选的 `meta.py`，不扫描旧目录，也不自动转换录制格式。

| 文件或行 | 固定格式 |
|---|---|
| 单起点 `route.json` | 对象，字段为整数 `version`（固定为 3）、类型 ID `type`、名称 `name`、整数区域 ID `area`、整数传送点 ID `waypoint`、建路线时的坐标 `origin` 和路线参数 `options`。分段直接放在根目录 `0001.jsonl` 起连续编号 |
| 多子路线 `route.json` | 对象，字段为整数 `version`（固定为 3）、类型 ID `type`、名称 `name`、路线参数 `options` 和非空数组 `subroutes`。每项为 `{"id", "name", "area", "waypoint", "origin", "options"}`（`id` 为忽略大小写唯一的目录标识），对应分段位于 `subroutes/<id>/0001.jsonl` 起连续编号，根目录不得再放 `.jsonl` |
| `0001.jsonl` 起连续编号的路段首行 | 对象，字段为实测起点 `start`、实测终点 `end` 和终点参数 `options` |
| 路段后续各行 | 至少两条记录。前五项为 `[[x, z], flying, jump, scene, lift]`。骑乘和跳跃为布尔值，飞行参照为 Base64 字符串，飞行时必填，升降方向为整数 -1、0 或 1。飞行升降样本可追加第六项 `lift_seconds`，表示从本帧到下一次采样的按键持续秒数 |

所有坐标均为世界坐标 `[x, z]`。各处 `options` 都必须是对象，无参数时写 `{}`。
自定义字段放入相应的 `options`。切换类型只更新 `type`。
在「路线管理」中可为路线新增、导入、调序、重命名、删除子路线，
或将多条从任意传送点出发的路线合并为一条新路线；原单起点路线与工坊旧包保持直接兼容。
调度器按子路线顺序传送并执行
（`go_to_start(subroute)`、`begin_subroute(subroute, lap)`），
`self.route.points` 与 `on_point(index, lap)` 沿用全局顺序索引；
某条子路线触发重试时只重跑当前子路线。

列表只读路段首行，录完第一段后以该段的 `start` 显示实际起点。回放时核对首尾记录与段头坐标、相邻路段的衔接距离。整条运行在移动前校验所有路段。重录时核对前后段衔接，完整写入后原子替换单段文件。

### 角色模板与账号数据

只有本项目功能自行读写的持久化用户数据放入 `./user_data/`。
角色头像和绑定在 `char/`。超级队列方案存放在 `configs/super_queue_plans.v2.json`。
路线和巡游由各自的手动入口维护，补货规则随执行账号的终端账本保存。
正式运行在 `super_queue/timing.json` 保存定时和冷却记录，
试跑不读写计时。按账号保存的闪光保护在 `super_queue/shiny_holds.json`，由玩家手动解除。

账号登记和[完整任务设置](account_batch_refactor.md#账号任务设置)存放在 `configs/account_scoped_overrides.json`。
界面按登录名登记，生成的稳定 ID 用于引用和分账。
[启动入口](../../src/globals.py)在所有任务注册完成后读取[账号任务默认值](../../src/account/settings.py)。
首次升级和登记新账号时按内置默认值建档，后续启动时为新增字段补入默认值。
账号编排存放在 `configs/account_batches.v1.json`，独立记录上次选择的编排和账号块。
已核验账号使用 `home/accounts/<账号ID>/terminal.json`，
本机会话使用 `home/local/terminal.json`。参见[账号账本与交接](home_refactor.md#账号账本与交接)。
日常汇总在 `reports/`，每次执行一组日常可生成一份。

`src/account/` 不依赖任务入口、家园、超级队列或 GUI。
普通启动沿用执行器上的会话，仅账号编排会在块开始前调用[登录流程](../../src/account/login.py)。
已核验的会话绑定执行器、采集与输入后端和窗口。编排逐块检查登录记录、选中栏与进入游戏后的主界面。
登记冲突、窗口变化或再次出现登录页时，停止当前执行。

`QueueEnvironment` 提供本次执行的配置快照和账本，按账号载入正式计时。
调度器只接收不含账号字段的 `Plan` 和成员时间记录。对已纳入账号配置的任务，已核验会话读取对应账号的参数，未核验时读取本地配置。
成员显式指定的参数仅在该成员执行时优先。详见[账号编排与交接](super_queue.md#账号编排与交接)
和[验收矩阵](account_batch_refactor.md#验收矩阵)。

`use_account` 用 `ContextVar` 将配置视图绑定到执行中的任务，结束、异常、取消或让位都恢复上层视图。
框架持有的配置对象和 GUI 线程始终保留原值。各日常步骤从同一个快照读取各自任务的配置键。
新任务应直接读取 `self.config`，无需替换 `get` 或向其他任务写入账号属性。

ok-script 维护安装根目录的 `configs/`（本地任务参数和界面设置）、`logs/`、
`screenshots/`、`ok_tasks/` 和 `ok_import/`。
任务参数的键迁移跟随框架的 `Config.config_folder`。可再生成的主题图标使用 `cache/icons/`。

首次访问默认头像库时，如果 `user_data/char/` 尚未建立，
会将旧目录 `user_data/chara/` 整体改名。
两个目录并存时优先使用 `user_data/char/`。其中的 `<uuid>.png` 保存头像，
`bindings.json` 的每项绑定使用如下格式。

```json
{
  "4ff317f4-0464-4da6-9332-38103d631c6f": "Starborn",
  "b37628cb-ad7f-430a-8bc9-90ea93613c76": "BaseChar"
}
```

新截图里未识别的角色和用户选择的「默认」都绑定到 `BaseChar`。
旧索引中的 `null`、`unknown` 和旧基类名
都按基类读取，下一次保存索引时统一写为 `BaseChar`。
同一角色可以对应多个外观，也可以在任一槽位出现。
新增角色时，在 `src/char/` 下的角色模块中定义公开、可实例化的 `BaseChar` 子类，
例如 `starborn.py` 中的 `Starborn`。
`CharFactory` 启动时发现这些类。角色管理的下拉框、
新绑定和战斗实例化共用这份名单，类名作为跨语言的稳定标识写入 JSON。
在角色类上声明中文 `display_name` 属性并补齐五种界面语言的 gettext 翻译。
如果旧模板绑定的角色缺少内置专属类，「全部模板」仍显示原绑定，
默认战斗使用 `BaseChar`。用户可以直接在模板所在行编辑并保存新的绑定，
当前队伍中使用同一 UUID 的槽位会同步更新。
角色名可对照[国服角色公告](https://azurpromilia.manjuu.com/home/news/detail/912772234182004736)和[日服角色介绍](https://azurpromilia.jp/character)。

角色管理页和 `Combat.load_chars()` 共用 `TeamManager`。它从同一帧按游戏客户区比例裁剪三个槽位，
用 OpenCV 逐槽比较本机模板。只有用户点击截图才会录入新模板。
专属角色模板的识别阈值为 0.82，基类模板的复用阈值为 0.98。
截图相似度达到 0.98 时复用已有头像文件，其他新外观单独分配 UUID。
基类槽位统一显示「默认」，角色识别置信度为 0。
每个 `Combat` 独立持有队员实例。游戏内切换队伍后，下一次加载重新读取三个槽位和当前绑定。

用户点击截图或使用截图快捷键时，在实际执行采集的线程调用 `capture_manual_frame(device_manager)`。
它会请求新帧并复核连接和窗口句柄。本机窗口最小化、取帧失败或目标变化时取消保存。仅子会话需要激活并复核远端焦点。框架连接面板、诊断工具和模板页的手动入口在
`src/patches/manual_screenshot_patch.py` 接入这一规则。任务自动识别和异常留图沿用当时的帧。

## 战斗状态与调度

在触发任务里启用「自动战斗」后，手动进入战斗即可接管。实机可从 F4 的「日常委托」选择「结晶萃取」或「首领挑战」，进入单人挑战，再走到调查点。

自动战斗、委托每日和刷闪通过 `Combat(self)`
或对应子类使用「战斗方案」选中的方案。
检测到入战且队伍 HUD 就绪时读取所选方案。角色缺失或队伍不匹配时由默认战斗接管，
5 秒后用新的完整队伍画面重新检查。方案文件加载失败或自定义调度器意外抛错时，
延长到 30 秒，并在日志中记录原始错误。
切换发生在默认动作结束后，保留本场战斗开始时间，不重复开场锁敌。
脱战会取消本次重试，下一场重新读取当前选择。回退期间不会改写用户选择。
自动战斗触发器发生其他异常时，在游戏窗口存在期间按 1 至 30 秒退避，让其他任务继续调度。
需要固定方案的调用方可直接传入字典 `Combat(self, META)`。
内置判据识别委托倒计时或敌方血条，入战还需确认队伍 HUD。
小怪血条须在同一帧内同时有浅红上沿、深红下沿，以及左端附近上方的元素圆徽。
红色填充很短时还会核对右侧相连的空血槽。入战和脱战检测均使用这套判据。
首领血条可通过顶部固定外框或金红色填充识别，残血时即使扣血闪光盖住红条也能维持战斗。
刷闪还会检查锁定星标的红晕和白色尖角，
避免涂山小玉的飞花、发饰和挥扇特效在清怪后反复刷新战斗状态。
战斗信号消失后，队伍槽位完整可见时等待 0.8 秒确认脱战。
星决技演出遮住全部或部分槽位时，从最后一次战斗信号起最多等 6 秒。
队伍恢复后重新计满 0.8 秒，期间再次看到战斗信号就继续本场战斗。
切人时，无法确认出战槽位的时间最多可额外等待 6 秒。
宿主可以实现 `detect_in_combat()`，或通过构造函数传入同名回调来覆盖内置判据。
调用 `combat.combat_once()` 执行一场战斗，传入 `wait_combat_time` 可先等待入战。
入战确认并完成实机配队校验后，`Combat` 调用 `META["scheduler"](combat)`
创建本场调度器，再调用它的 `run()`。
调度和角色收尾期间，`combat.scheduler` 可读取本场实例。
退出后该属性恢复为 `None`。同一个 `Combat` 下一次成功入战时会创建新的调度器。
大世界任务可在下坐骑接近一组敌人后调用一次 `combat.acquire_target()`。它按鼠标中键索敌，返回转向后的新帧。刷闪调度器会先在该帧复核闪光标记，再根据红色锁定星标决定是否交给战斗调度器。
取帧、暂停感知计时和键鼠输入使用传入的任务。战斗期间，框架的睡眠检查也能中断正在执行的动作。

`combat_once()` 的布尔返回值表示是否入战。
每次调用结束后，`combat.last_result` 保存不可变的 `CombatResult`，
包含 `entered`、`outcome`、`reason` 和入战后的活跃秒数 `duration`。
调用前初始值为 `None`。
`CombatOutcome` 可区分未入战（`NOT_ENTERED`）、检测到脱战（`ENDED`）、调度器提前返回（`SCHEDULER_RETURNED`）、
切换超时（`SWITCH_TIMEOUT`）、阵亡（`CHAR_DEAD`）、停用（`TASK_DISABLED`）和异常中断（`INTERRUPTED`）。
发生异常时也会记录结果，原来的异常照常传给宿主。委托是否通关以游戏的目标或结算画面为准。

`combat.state` 是本队唯一的战斗状态，每个队员的 `char.state` 都指向它。
`current_index` 标记出战槽位，
`slots[i]` 记录该槽位最近的切出、切入、`perform()` 开始和完整行动结束时间，动画冻结记录由全队共用。
`combat.frames()` 在每个调度帧同步队伍 HUD 并检查脱战。需要在动作中途读取最新出战角色时，可用新帧调用
`combat.update_state(frame)`。一次确认会用同一时刻更新切出和切入双方，HUD 短暂消失时保留上次确认的槽位。
`combat.switch_to(target)` 负责按键、等待和确认，返回时全队已能读到切换结果。

`combat.state.element_marks` 按元素保存数量。火、水、冰、风、木、地、雷、光、暗依次对应
`fire`、`water`、`ice`、`wind`、`wood`、`earth`、`lightning`、`light`、`dark`。
九个键始终存在，缺少的元素为 0。
血条上方每颗小球计一层，带罗马数字 V 的大球计五层。入战时直接读取，后续按元素用连续两次读数确认变化。
角色演出遮住队伍 HUD 时保留上次确认的印记，脱战时清零。

首领架势条显示 FURY 时 `combat.state.boss.fury` 为真，
显示 BREAK 时 `combat.state.boss.broken` 为真。
首领血条可见，并出现带 F 键帽的金色破盾图标时，
`combat.state.boss.can_break_shield` 为真。
进入击破状态或队伍 HUD 消失时关闭破盾提示。
`DefaultScheduler.run()` 在看到提示的当前帧优先按 F，
连招、切人等待和战斗睡眠检查均可触发。
提示持续时每隔至少 0.35 秒重试，消失后继续原动作。

`combat.chars` 按 HUD 保留全部槽位。自动选择方案时，`combat.rotation_chars` 只包含识别出的可用队员，首发、轮换和等待队友行动都按这份名单计算。显式传入固定方案时保留原队伍。
自动调度切人超时且仍能确认战斗和当前槽位时，默认方案接管并跳过目标槽位，直到观察到该槽位出战或本场结束。复查后仍由同一队伍执行默认方案时保留行动记录。
`DefaultScheduler.step()` 调用出战角色的 `perform()`，动作返回后选择下一位。
它排除优先级为 `SwitchPriority.NO` 的队员，在最高优先级中优先选择切人冷却已结束、最久未上场的角色。

`combat.allies_acted_since(char, since, predicate=None)` 查询其他队友是否全部在指定时间之后完成过行动，
可用 `predicate=lambda ally: not ally.defer_opening` 只等待先手队友。
没有符合条件的队友时返回 `True`。
末音和小玉以自己的 `last_perform_end` 作为每轮的起点，米蒂使用先手队友过滤。

角色动作均在当前出战者的可操作帧执行。自定义角色可以直接使用以下接口。

| 角色方法 | 输入与返回值 |
|----------|--------------|
| `skill_ready(key, *, frame=None)` | 查询小写 `r`、`e`、`q`。传入已有帧时只读该帧，新取帧时等待当前角色可操作。 |
| `cast_skill(key)`、`cast_skill_once(key, *, settle=0.35)` | 两者均使用角色的 `skill_ready` 判定。前者可重试并返回是否确认施放。后者在后端拒绝输入时重新核对并补发，输入送达后观察后摇期间的图标，返回 `SkillCastResult.NOT_SENT`、`SENT` 或 `CONFIRMED`。布尔判断和 `.sent` 都表示已发键，末音据此接续普攻，让两层 E 分别施放。 |
| `normal_attack(count=1, *, interval=None, down_time=None)` | 默认短按左键 0.045 秒，各段和末段后默认等 0.28 秒。角色可以覆盖 `ATTACK_DOWN_TIME`、`ATTACK_INTERVAL`，单次立即交回控制可传 `interval=0`。 |
| `hold_attack(duration, *, settle=0)` | 保持左键指定秒数并等待后摇。切人、失去队伍 HUD、破盾抢占或输入设备重连时提前松开，异常也通过原输入设备释放。 |
| `dodge()`、`jump()`、`block()` | 分别短按左 Shift、空格和鼠标右键。布尔值表示是否向当前出战者发出了输入，格挡是否命中取决于敌人的攻击时机。 |
| `wait_action(duration=0)` | 等到指定的活跃时长过去，且 HUD 确认仍是当前角色时返回 `True`。适合技能后摇和连招衔接。 |

`BaseChar` 与星临者依次使用就绪的 R、E、Q，根据充能环和冷却秒数确认施放。涂山小玉使用同一套技能顺序。
在角色管理中将头像绑定为「涂山小玉」后，每轮先由另外两名队员各完成一次行动，再切入小玉。开战时小玉已经在场也会先让队友行动。
小玉打完技能后用普攻衔接长按重击积攒缘结值。缘结值满 100 点或星决技施放成功都能触发「与君结缘」，蓄能中星决技转为就绪也会施放。
效果生效后粉色扇面逐渐合拢，小玉持续短按普攻至效果结束。扇子受特效遮挡时，按已确认生效的时间和最后可见的开度等待。整场未触发时，小玉会持续攻击到脱战。[涂山小玉技能说明](https://wiki.biligame.com/ap/涂山小玉)
自定义打法从 `src.combat` 导入所需的基类。

| 继承的类 | 实现或覆写的方法 | 适用场景 |
|----------|------------------|----------|
| `BaseScheduler` | `run()` | 唯一的抽象方法。接管整场流程，按需迭代 `self.combat.frames()`，自行决定破盾时机 |
| `DefaultScheduler` | `choose_opener(current)` | 每场第一次行动时选择首发。返回当前队员可直接开打，返回另一名队员则先等待 HUD 确认切换。 |
| `DefaultScheduler` | `choose_switch_target(current)` | 调整轮换顺序，沿用角色的专属动作和自动破盾 |
| `DefaultScheduler` | `step()` | 由默认循环优先处理破盾，再逐帧执行自定义技能、按键或切人 |
| `DefaultScheduler` | `try_break_shield()` | 自定义破盾响应，返回 `True` 时本帧跳过常规动作 |

旧脚本中直接配置或实例化 `BaseScheduler` 的位置改用 `DefaultScheduler`。
依赖默认循环的子类也改为继承 `DefaultScheduler`，
包括通过 `super().run()` 调用默认循环的写法。
迁移已有打法时，把战前直接赋给 `combat.scheduler` 的实例改为在
`META["scheduler"]` 中配置类或工厂。移除调度方法原有的 `combat` 形参，
方法内通过 `self.combat` 访问当前战斗。

### 自动闪避与弹反

自动战斗、委托和刷闪等托管战斗共用「自动战斗」中的两项设置。
`CombatPolicy.auto_dodge` 控制红光闪避，`auto_parry` 控制黄光弹反。
每项为 `None` 时继承宿主设置，`True` 或 `False` 可单独覆盖。两项都关闭时不启动监控。
两色同时出现时优先响应已启用的红光。离开战斗或停止调度时，当前监控停止接收输入。

开启 `collect_events` 后，发送成功会产生 `combat.flash_red` 或 `combat.flash_yellow` 事件。
事件只能说明输入已发送，游戏内是否生效仍需看后续画面。关闭事件收集不影响发键。
默认调度器只允许黄光在检查点打断声明了 `preempt_on_parry = True` 的角色。
自定义调度器可以用 `combat.preempt_perform_on_flash(dodge=False, parry=True)` 选择允许打断的颜色，
在上下文外捕获 `src.combat.combat_events.FlashDefensePreempted` 并决定如何继续。

源千代的 [业火识别器](../../src/image/minamoto_chiyo_fire.py)按当前帧读取 0 到 6 层，
遮挡或判断不可靠时返回 `None`。识别器本身不触发技能。
[源千代个人轴](../../src/char/minamoto_chiyo.py)根据业火层数选择补火和追击，在首领破防期最多追加一轮。
单人判定只统计可轮换角色，识别中断或长时间没有进展会结束追击。

### 自定义战斗元数据

默认方案直接使用 `src/combat/meta.py` 的 `META`。
自定义方案使用 `user_data/combat/<目录名>/meta.py`。「战斗方案」把所选目录名写入
`user_data/combat/selected.json`，空字符串表示内置方案。
列表静态读取名称，查看所选方案及入战时会执行其 Python 代码，只使用可信方案。

在 `meta.py` 中声明 `META` 字典。

- `name` 填写下拉框显示的方案名。建议直接写字符串，列表无法静态读取名称时使用目录名。同名方案会附上目录名。
- `scheduler` 填写可实例化的 `BaseScheduler` 子类（内置值为
  `DefaultScheduler`），或接收一个 `combat` 参数并为它返回全新调度器的工厂，
  例如 `lambda combat: ComboScheduler(combat, skill="e")`。
  自定义构造函数调用 `super().__init__(combat)` 后，
  可以通过 `self.combat` 读取已就绪的队伍，在实例中保存本场角色引用和连招进度。
- `chars` 包含三项。具名项可以是内置角色类或该角色的自定义子类。
  直接继承 `BaseChar` 的独立实现按类名匹配已有头像绑定。
  每个 `None` 接受任意队员，使用识别出的内置类，未知头像使用 `BaseChar`。
  一人或两人队伍包含所有具名队员时也可使用这份元数据。

同一稳定角色只能声明一次，包括为同一角色编写的不同子类。
方案应在 `chars` 中声明必需角色，例如 `(Metsa, None, None)` 表示米砂可以在任意槽位。这样在调用自定义调度器之前就能检查队伍。
自动选择方案时，运行中的 `require_char()` 报错也会触发临时回退。
若头像全部未知或出现重复，当前角色先使用 `BaseChar` 通用动作，不主动切人。
显式传入的固定方案仍严格检查队伍，校验失败抛出 `CombatTeamError`。
调度器用 `combat.require_char(角色类或稳定名)` 取得队员，
再用 `combat.switch_to(队员)` 切换。角色的 `index` 始终对应实机 HUD 槽位，
队伍换序后仍可复用同一份调度。

例如，在自定义战斗包的 `rotation.py` 中实现动作与调度器。

```python
from src.char.starborn import Starborn
from src.combat import DefaultScheduler


class SkillStarborn(Starborn):
    def do_perform(self):
        if self.cast_skill_once("e").sent:
            self.normal_attack(2)


class SkillScheduler(DefaultScheduler):
    def choose_opener(self, current):
        return self.combat.require_char(SkillStarborn)
```

同包的 `meta.py` 导入这两个类。

```python
from .rotation import SkillScheduler, SkillStarborn

META = {
    "name": "星临者首发",
    "scheduler": SkillScheduler,
    "chars": (SkillStarborn, None, None),
}
```

在「战斗方案」刷新并选择「星临者首发」。`SkillStarborn` 继承 `Starborn`，因此界面会检查星临者的头像绑定。至少有一张可读取的已绑定头像时显示已绑定。缺少模板时仍可保存选择，随后到「角色管理」补齐。

## 自动收集

`AutoPickupTask` 先定位唯一的 F 提示，再在同一行匹配已启用类别的图标。每次按 F 前都会重新检查选中行，所以相邻的两个同名矿物可以依次采集。

普通拾取通过 OCR 读取交互名称，同时检查 `assets/lang/resource_gathering.json` 中的内置规则和用户的拾取黑名单。挖矿、砍树只在各自的黑名单有规则时读取名称。自定义正则支持换行、逗号和顿号分隔。需要读取名称时，识别不清或规则无效会跳过当前目标。

## 小游戏触发任务

祖赞卡之梯、音游、宝箱开锁和奇波好伙伴共用一个触发任务 `AutoMinigameTask`。
该任务的 `run()` 读取一帧游戏画面，只检查设置中已开启的玩法。
识别到对应界面后，任务在本次调用中持续处理后续帧。玩法结束或前台窗口改变时，把执行权交还给框架。

## 奇波好伙伴

手动开始挑战后，任务用同一帧的计时条、重置按钮、棋盘和标题或剩余数量标签确认玩法。
[棋盘识别](../../src/image/kibo_pair_detector.py)区分悬停、选中和未选中状态。
[配对规划](../../src/image/kibo_pair_solver.py)允许连线最多转弯两次，未知图案仅作为障碍。
每次点击前重新检查选中状态与可达性，两张牌都消失后才继续。盘面重排后重新规划。

无解时先等待游戏自行重排。只有图案全部识别、同类数量为偶数且 OCR 数量一致才尝试重开。
默认在 `screenshots/` 中保存重开前的棋盘裁图。等待新局期间不会重复提交重开。
可用 [棋盘检查工具](../../tools/check_kibo_board.py)检查完整截图，补充图案见[模板说明](../../assets/kibo_pair/README.md)。

## 花瓣音游：自动演奏

在「触发任务 → 自动小游戏」的设置里开启「音游」，并启用「自动小游戏」。
脚本运行时，在游戏前台按 F 进入花瓣音游，
任务识别到演奏界面后自动演奏，结束后释放按键。
打开「音游」开关后可调整「输入延迟 (ms)」。
蓝色用 A、红色用 D、紫色同时按 A/D；长条持续按住至尾部经过判定点。
游戏需要保持前台，程序和游戏的权限等级应一致。

- `src/image/rhythm_detector.py`：三枚说明图标作为界面闸门。游戏 Canvas 保持等比缩放，
  轨道居中、说明图标靠右，不能按截图的宽高分别拉伸。`RhythmLayout` 将实际 UI 的
  缩放和偏移映射到 1920×1080 的逻辑坐标；窗口边框造成偏移时用任意两枚图标校准，
  再校验全部三枚。窗口尺寸变化时重新定位。
  HSV + 连通域识别头尾，用高亮圆形与本轮学习的高通纹理找回与场景粘连的头部，
  再检查白色按键图案与前景饱和度，排除背景光斑。长条结合横向颜色支持与淡灰尾符纹理定位，
  渐隐区域的颜色边界只作为长度下界；完整轨道用于测尾部，清晰区用于建轨迹。
  头部被命中特效覆盖时从右侧身体继续测尾部，圆角拟合拆开粘连的短音符。
  只归一化小 ROI，WGC 的 BGRA 截图也无需先复制整张画面。
- `src/tasks/trigger/auto_rhythm_task.py`：在清晰区域建立轨迹，多帧直线拟合滚动速度，预测被
  命中特效遮挡的音符。速度拟合至少需要三个观测、80 ms 的时间跨度；未完成拟合时，
  关联范围随帧间隔扩大，适应低帧率。使用 `perf_counter` 和画面生成时间补偿截图、
  识别延迟；按下和长条松开使用 UI 配置「输入延迟 (ms)」，
  默认提前 50 ms，范围 0..150 ms。
  所有音符共享本帧位移与滚动速度，遮挡轨迹也跟随共同位移。定时回调没有新观测时保持速度，
  清理旧轨迹不能改变已经安排的截止时刻。下一次截图可能跨过按键时刻时，
  按实际截图加识别耗时先服务定时输入。
  轨迹至少有三个观测才参与按键/长按冲突调度，避免单帧身体碎片提前截断长按。
  每次只消耗实际选中的音符，同键待松开时优先服务松键，过期音符不阻塞后续截止时刻。
  截图短暂变慢时，已确认音符保留至预测判定时刻后 100 ms；按滚动速度换算位置容差，
  避免固定像素截止线随速度改变有效时间窗。
  游戏在长条松开后才推进当前音符，因此长按结束前不输入下一枚音符，无论它是什么颜色；
  根据已拟合的下一枚音符预留 45 ms 松键间隙。连续按下至少间隔 60 ms，
  避免相邻 A/D 单键被游戏合成为紫色双键；重触发时保留至少 15 ms 抬起态。
  长度和短/长分类通过多帧确认，单帧背景粘连或身体缺失不能改写已确认的长按。
  演奏期间通过 `self.loop` 独占任务循环，定时等待可由停止事件打断。
- `src/patches/capture_timestamp_patch.py` 在本机和子会话首次连接前将
  `OK_WGC_BACKEND` 默认设为 `python`。在 `PythonWGCSession.convert_dx_frame`
  读取 `SystemRelativeTime`，从 100 ns 单位换算为与 `perf_counter` 一致的 QPC 秒数。
  `WindowsGraphicsCaptureMethod._do_get_frame` 在取帧锁内将时间戳与整帧配对，按调用线程保存。
  预览线程、区域读取和 GPU 识别不覆盖任务整帧的观测时间，整帧取帧失败时清除旧时间戳。
  显式设置 `native` 或 `auto` 时沿用框架选择。ok-script 3.0.27 的原生 WGC 未提供
  帧时间戳，音游在此后端及其他无时间戳的后端使用截图耗时的中点估计。
- 停用、暂停、失焦、退出、截图中断和异常均清理持键；清理直接调用交互层，避免框架
  `check_enabled()` 在停用后阻止 key-up。看门线程只负责终止输入，不截图也不按新键。
- [小游戏测试](../../tests/test_minigame_triggers.py)以真实截图验证长条时序、过期输入和中断松键。
  [取帧时间戳测试](../../tests/test_capture_timestamp_patch.py)验证 WGC 帧时间与读取线程的对应关系。
  `tests/fixtures/rhythm/other_pc_*.png` 来自其他电脑的参考录像，详见同目录 README。
  截图只保留识别区域，其余画面置黑；测试不连接游戏，不发送真实按键。

2026-09-29 授权本机实机验证（1920×1080、ForegroundBitBlt）结果为 259 次 Perfect，
Good / Normal / Miss / Wrong 全部为 0，总完成度 99.86%；另用 WGC 实机验证，
同样 259 次 Perfect、其余判定为 0，总完成度 100.00%。参考录像的 2107 帧音游画面
另作离线复核。当时的 447 项测试通过，其中包含分辨率矩阵和时序、停止清理等回归；
未修改 `src/config.py` 的分辨率设置。

## 祖赞卡之梯：自动放置图腾

当前验收目标为每轮两分钟内完成、零 Miss，允许 Good / Perfect。2026-09-26 的本机机器码核对见
[实际判定与运动公式](jenga_judgment.md)：接触面多边形面积决定 Perfect，
悬挂轨迹为八字，释放继承横向速度，下落使用带限速的加速度。
2026-09-28 的较早候选已完成 88.3 秒、20/20、零 Miss 的实机投放；随后仍发现
其他轮次的 Miss 和超时，不能将这一轮作为当前实现稳定通过的证明。
当前候选及不同分辨率、截图方式的整轮验收记录见上述文档。
日服 1920×1080 森林关卡经 ok MCP 实测，重试后从 0/12 连续运行约 49 秒，
完成 12/12 并获得三星，9 次 Perfect、3 次 Good。

在「触发任务 → 自动小游戏」的设置里开启「祖赞卡之梯」，并启用「自动小游戏」。脚本运行时，在游戏前台进入玩法，任务会自动对齐并放置图腾。
界面消失、暂停、失焦、窗口重建、截图中断或分辨率改变时结束当前跟踪会话。
开关启用期间，画面恢复或重新进入玩法后会自动接管。
每次接管与会话退出都清除旧塔顶高度、造型、运动轨迹和会话模板，支持完成后重开、
中途启用及程序重启后接管。手动停用或退出程序时结束任务，停用及异常均释放按键；
窗口重连时仍通过原交互对象释放已按下的键。
不负责从大世界寻找玩法入口、选择模式或重开结算画面。

- `src/image/jenga_detector.py` 在新版画面上检查左下星星，并通过右上计数牌或右侧按键确认玩法。
  日服重试后可能隐藏按键提示，计数牌仍然可见。按键搜索区域覆盖中文和日文排版。旧版继续匹配顶部按键和右下星星。
  用鸟与图腾的空间关系确认悬挂状态，用图腾细节模板寻找最高承接面，坐标归一至
  1920×1080。灰度高通过滤模糊背景，并比较同帧前景的纹理密度，防止模糊栏杆进入
  模板缓存。模板覆盖尺度与小角度晃动；未知悬挂造型尝试
  从鸟下方清晰轮廓定位，在释放后保存有限数量的会话模板供后续塔顶识别。
  对高通响应限幅，减少闪光特效的影响；重新定位使用较低分辨率，连续跟踪使用
  较高分辨率。塔顶搜索覆盖横向 100..1820，避免高层摆动与累计偏移越出旧搜索区。
  鸟颈部在顶部提示条后分成两段时保留下缘锚点；未知裁图会定期核对强参考匹配，
  已确认的悬挂造型保持至本次释放。逆光时低对比轮廓补全与头部位置一致的暗腿，
  避免缓存只含头和躯干的局部裁图。
  黄色翅膀与鸟颈尺寸相近时，用下方完整图腾消除歧义。方向光下的参考造型若未达到
  单帧强匹配门槛，需三个较强的不同画面，或五个较弱画面跨过至少 50px 横向弧段，
  支持同一造型且明显高于其他造型才确认身份；
  固定画面不增加票数，身份确认不修改已有定位边界。小于 160px 的缓存另核对完整
  轮廓，位置一致且延长至少 12px 时恢复脚部，覆盖旧 25px 延长门槛遗漏的裁短。
  完整高度经不同位置的多帧确认后单独保存，缓存改为跟踪上部纹理；
  同一静止画面不建立完整高度。已确认人形或猫头鹰且上端紧邻鸟颈时，
  可使用本轮轨道测得的画面比例和原生网格高度；未知造型不强行补齐。
  缓存虽相关度很高但上端偏离鸟颈时，先回退到完整参考，再尝试轮廓；
  不让局部躯干持续成为新的完整上端。兔子的耳部另保留原有完整轮廓恢复路径。
  塔顶缓存带小角度转动变体；缓存失配时优先重查该造型，通过纹理、位置及置信度
  检查才接受，否则回退到全部造型，不把弱匹配当作有效跟踪。
- `src/tasks/trigger/auto_jenga_task.py`：`JengaPlayer` 从鸟的横向轨迹恢复八字相位和
  像素/世界单位比例，完整图腾底边独立测量高度；顶部提示条及光照造成的鸟颈
  下缘变化不会进入相位或横向速度。按原生 1/30 秒固定步先更新重力速度，
  用重力 49.05、终端速度 10 及最后一步的实际接触位置求解下落时间，保留
  释放瞬间的横向速度。塔顶使用 4 秒周期拟合，并与独立的几何时钟预测交叉核对。
  覆盖至少 2 秒时可拟合图腾相对鸟的周期横移，只有误差更小且振幅合理才使用。
  首块至少收集 2 秒、12 个观测。后续可保留已测横向中心和半径，重新拟合高度与
  塔顶；短观测需至少 0.6 秒、6 个样本，并增加未来位置误差及外推放大检查。
  未满 1.2 秒的短弧另留 22px；在 1.2..2 秒之间连续淡出，并始终计入实际残差和
  外推放大，避免某一帧跨过时间阈值就突然失去保护。投放时刻比较整个时间误差范围内的落点，
  在相同接触余量下允许选择更稳妥的非零偏移 Good。
  塔顶均值偏离已测轨道中心时，仅在完整预算合格的候选中优先向内修正，
  小于 0.025 世界单位的差异不修正，超出部分乘以 0.65，单次修正不超过
  0.055 世界单位；修正只改变完整接触预算内的候选排序。
  交接方向来自成功放置后新鸟早期的半程，避免依赖固定屏幕方向。
  原生 `BeginMovement` 每次重置相位。塔身明显摆动且观测覆盖两秒时，
  在当前安全候选之外预估下一块的接触机会：未知接触面、三个高度假设、
  原生换块时序、短弧保护及 27 个时序组合参与比较。
  下一块换相位的时刻另覆盖当前释放、下落与换块固定步的不确定性；
  未知未来造型的保守预算不合格时，仍可优先选择明显改善下一块接触的交接。
  若一圈内另一个当前安全交接预计能明显缩短两块总等待，最多等待一次；
  到达计划时刻仍须用新观测重新通过全部当前接触检查，计划过期便丢弃。
  等待期间也持续复核未来接触预算；新观测使计划失效时，立即恢复当前安全候选，
  避免放过合格的半程后才发现远期计划无法执行。
  预判只选择时机，不能扩大 Good 范围或绕过识别、残差、时效与按键截止检查。
  未可靠观测早期方向时保持原有选择。
  避免允许的小偏移连续向同一侧累积，令高层错过许多摆动周期。
  不足一个原生鸟轨道周期（2π / 1.6 秒）的遮挡保留记录，并继续通过当前帧、
  拟合残差与双时钟检查；垂直镜头跳变重测高度。更长的识别间断清除历史时钟，保留已测
  横向中心与半径并用新短弧重新验证；画面冻结或场景退出清除全部运动先验。
  高度拟合要求至少 60% / 6 点落在 25px 内的同一簇，且当前帧属于该簇。
  在未来最多 250 ms 内求解相交时刻；没有中心交点时也检查最近落点。
  Good 接触范围内才可释放，按投放/接触固定步时间误差与较小接触面的半面积
  检查 Good 余量；未知造型使用保守尺寸。预测或实际输入迟到时跳过按键。
  下落时距的不确定性同时改变悬挂物的横向漂移和承接面的预测时刻；
  飞行区间从首次几何接触覆盖到当前 1/30 秒物理步结束，使用半步中心及两端，
  另按冲击速度加入可见网格/碰撞面边缘余量。
  承接面另有独立的接触帧误差。释放、飞行和承接时刻的 27 个组合均参与预算。
  每次释放后从两幅不同且有效的画面确认 Perfect / Good / Miss。只有成功判定才将释放造型
  作为新塔顶；Miss 或判定缺失时保留已验证的图形模板，重新识别实际承接面并重新采样运动，
  清除未完成的释放锁定。连续识别缺失超过一个鸟轨道周期时清理跟踪约束重新定位，
  不因旧塔顶造型或高度约束一直等待。取帧异常时结束本次任务；无单轮超时或失败锁定。
  已排定的按键在暂停恢复、停用再启用或截图/交互对象更换后取消，避免旧预测继续投放。
  成功放置后，新一块需有消失重现、足够横移或双帧成功判定的证据，
  且释放后至少等待 0.8 秒，
  避免重复按键。同一取帧循环内连续核实结果，成功后允许新块出现在旧释放坐标附近。
  Miss / 判定缺失后的重新接管仍需至少两秒的新轨迹，不能立即再次放置。
- 游戏提示可按 **F** 或鼠标左键，任务使用默认交互键 **F**。
  不照搬资料包 demo 的空格键、十层目标或 88 px/m；截图包含 `0/20`、`2/20`、
  `19/20`，任务也不把这些分数当作固定层数或结束条件。
- `_input_lead_ms=45` 保留原有图像运动时序补偿的语义，包含输入与刚体渲染插值的影响；
  在中心值周围至少保留半个固定步，较长的额外补偿和实际相位抖动扩大范围。
  WGC 画面生成时间另外补偿截图、识别耗时。
  陈旧或重复的 WGC 时间戳不能作为新观测；无时间戳时使用取帧起止的中点估计。
  `_fall_time_ms`、`_drift_time_ms` 为兼容用户历史数据保留，物理预测已不读取这两个
  固定时距。实际像素比例来自本轮拟合的轨迹横向振幅 / 原生半径 1.25。
- `assets/jenga/` 为参考截图裁出的图形模板；`tests/fixtures/jenga/` 为遮去身份区域
  的真实截图。测试覆盖多分辨率、背景干扰、新造型回退、双向塔身相位、按键清理、
  丢帧和释放去重，以及 Miss / 判定缺失后的连续放置、结算后重开、暂停恢复、
  窗口与截图重建、停用再启用、高层旧缓存清理和中途接管。

下述实机记录来自小游戏合并前的版本。当时通过 Python 调用独立任务 `AutoJengaTask.run()`，
使用框架前台 BitBlt 截图和 `GameInteraction` 按键，
并记录逐帧时间戳、释放记录和录像。当前入口为 `AutoMinigameTask.run()`。
静态回归包含昼夜光照、动画星星和摇摆塔顶；时序回归包含低帧率、短暂遮挡、
双向运动与释放后的横移。界面消失只表示暂停投放，不单独作为挑战成功证据。

2026-09-26 实机结果：放置达到 **20/20**，结算显示 **CHALLENGE COMPLETE、两星**；
任务在操作 HUD 消失后停止输入，补录结算确认通过。结算截图保存在
`tests/fixtures/jenga/complete.png`（身份区域已遮去）。此次验证覆盖昼夜变化、人形、
猫头鹰、兔子，以及高层快速摇摆；两星结果不代表全部放置均为完美判定。

## 宝箱开锁：颜色带检测与开锁任务

开锁小游戏右侧轨道里的颜色带是**低饱和、高亮度、竖向细长**的矩形块，同一区域还有
两类干扰：贴 ROI 边缘的轨道边框、矮胖的横向钥匙。前者靠「不贴边」排除，后者靠长宽比
排除，都不是颜色问题，所以统一走**连通域 + 形状判据**。

### 检测器 `src/image/treasure_band_detector.py`

流程：
`Box → ROI → HSV inRange(S≤80, V≥190) → 3x3 开运算 → 连通域 → 形状过滤 → 按 Y 排序`

默认判据（1920×1080 实测）：`area≥300`、`w≤30`、`h≥30`、`h/w≥2.0`、不贴 ROI 左右边缘。

```python
from src.image.treasure_band_detector import TreasureBandDetector

detector = TreasureBandDetector()  # 复用实例，不要逐帧新建
roi = self.box_of_screen(0.6797, 0.2324, 0.7021, 0.7778)

bands = detector.find(frame, roi)  # 命中，按 Y 升序
results = detector.analyze(frame, roi)  # 全部连通域，含被过滤项与原因
# 返回示例：[(286, 391), (552, 605), (672, 725)]
detector.y_ranges(bands)
TreasureBandDetector.hit_by_center_y(bands, 580)  # 钥匙 center_y 落在哪条带
```

| 成员 | 说明 |
|------|------|
| `find(frame, box)` | 命中的帧坐标 `Box` 列表（可直接 `click()` / `draw_boxes()`） |
| `analyze(frame, box)` | 全部连通域的 `BandDetection`，`failed` 给出过滤原因，用于校准阈值 |
| `presence(frame, box)` | Box 内目标颜色像素占比 0~1，**存在性判定专用** |
| `y_ranges(boxes)` / `hit_by_center_y(boxes, y)` | Y 区间 / 钥匙命中 |

阈值集中在 `BandThresholds`，用 `with_(...)` 生成副本。尺寸类阈值**不随分辨率自动缩放**，
调用方按 `resolution_scale()` 自行换算（开锁任务里已做）。

### 存在性判定为什么不用 `find()`

钥匙是横向结构，压在条带上会把它切成上下两段，连通域各自变小后被形状判据拒绝，
结果是「**明明还在却被判消失**」。所以判断条带在不在只统计 bbox 内目标颜色像素的
占比（`presence`），不看形状。真实截图实测：条带在 0.99，被抹掉后 0.00，
阈值 0.15 有充足余量。

### 开锁任务 `src/tasks/trigger/treasure_unlock_task.py`

在「触发任务 → 自动小游戏」的设置里开启「宝箱开锁」，并启用「自动小游戏」。脚本运行且游戏在前台时，同时识别到宝箱、钥匙和可操作条带才会自动接管。每次开锁都会重新校准。

```text
WAIT_TREASURE ──宝箱、钥匙和条带可见──> CALIBRATING_BANDS ──连续多帧稳定──> UNLOCKING
                                                                        │
                              钥匙 Y 命中缓存 bbox → 点击 → 稳定消失 → 移出 active
                                                                        ↓
   FINISHED <── 持续无条带 ── COMPLETION_CHECK <──── active 空 ─────────┘
```

要点：

- **校准结果是后续唯一的定位基准**。开锁阶段不再重建坐标，只用缓存 bbox 做
  「钥匙 Y 匹配」和「存在 / 消失判定」。
- 稳定判定一律用连续状态而非单帧：校准用「连续 N 帧布局一致」，消失与完成确认用
  `self.loop` 持续取帧，并用 `active_time()` 核对持续时长。
- 点击失败到上限后把该条带移到队尾，避免死磕一条；`active` 清空后还要做
  **完成确认**（`完成确认时长`），期间条带重现就回 `UNLOCKING`。
- 宝箱 UI 只作为「已退出界面」的**辅助**信号，不能反过来阻塞结束，否则图标常驻时
  会永远卡在完成确认里（有 2 倍时长上限兜底）。
- `treasure_key_icon` **必须显式传搜索 box**：`find_feature` 不传 box 时只搜 coco
  标注位置 ±variance（约 4px），而钥匙会沿轨道上下滑动，默认框根本搜不到。

调试任务 `src/tasks/test/test_treasure_band_task.py` 会在覆盖层实时画框
（红=命中 / 绿=ROI / 蓝=被过滤），用来肉眼校准阈值。

## 固定 Box 按钮检测（中央文本带，无 OCR）

部分按钮（如「跳过剧情 / 确认」）底色为深灰 `RGB(50,50,53)`，与游戏背景几乎一致，
模板匹配和「整块颜色判定」都不稳定。这类按钮的可靠特征是**按钮中央的文字**。

`src/image/button_detector.py` 检测「Box 中央是否存在一条颜色落在指定 HSV 区间内的文本带」，
**只有两个颜色参数**：

- `text_hsv` —— 文字（前景）颜色区间，**主特征**；
- `backdrop_hsv` —— 底色（背景）颜色区间，**可选辅助特征**。

入口挂在 `RuntimeMixin` 上：

```python
box = self.box_of_screen(0.575, 0.61, 0.64, 0.64)
# 在截图状态循环中用当前帧检测深灰底、亮色文字的按钮
result = self.find_button(box, frame=frame)

# 直接传颜色
self.find_button(box, text_hsv=((0, 0, 170), (180, 100, 255)))
self.find_button(
    box,
    text_hsv=((0, 0, 0), (180, 255, 90)),
    backdrop_hsv=((0, 0, 170), (180, 80, 255)),
)

# 或封装成语义常量复用
from src.image.button_detector import ButtonThresholds

SKIP_BUTTON = ButtonThresholds.for_button(
    ((0, 0, 170), (180, 100, 255)),  # 文字：亮色
    ((0, 0, 30), (180, 80, 110)),  # 底色：深灰
    name="skip_button",
)
self.find_button(box, thresholds=SKIP_BUTTON)
```

| 方法 | 返回 | 说明 |
|------|------|------|
| `find_button(box, frame=None, thresholds=None, text_hsv=None, backdrop_hsv=None)` | `Box \| None` | 命中返回可直接 `click()` 的 Box |
| `find_buttons(boxes, ...)` | `Box \| None` | 多个候选 Box，返回首个命中 |
| `analyze_button(box, ...)` | `ButtonDetection` | 含中间指标与未命中原因，用于校准阈值 |
| `button_detector(thresholds=None)` | `ButtonDetector` | 缓存的检测器实例 |

预设（`ButtonThresholds` 的类方法 / 常量）：

| 预设 | 文字 HSV | 底色 HSV | 适用 |
|------|----------|----------|------|
| `DARK_BUTTON_THRESHOLDS` / `DEFAULT_BUTTON_THRESHOLDS`（默认） | `(0,0,170)~(180,100,255)` | `(0,0,30)~(180,80,110)` | 深灰 / 黑底 + 亮字 |
| `LIGHT_BUTTON_THRESHOLDS` | `(0,0,0)~(180,255,90)` | `(0,0,170)~(180,80,255)` | 亮 / 白底 + 深字（默认校验底色） |
| `for_button(text_hsv, backdrop_hsv, name=...)` | 任意 | 可选 | 封装任意语义按钮 |

要点：

- 底色区间**只在 Box 不够贴合按钮时才明显生效**：真实 1080P 截图滑窗 884 个位置实测，
  只用文字特征误报 17，加上底色区间后 0，命中率不变，单次 +0.07 ms。按需开启。
- 所有阈值集中在 `ButtonThresholds`，用 `with_(...)` 生成改过的副本，不修改默认值。
- 传入的 Box 要**贴合按钮**；Box 远大于按钮时文本带相对过薄，会被形状判定拒绝。

按钮判据只负责读取当前帧。检测到按钮后，在截图循环中持续检查目标状态和按钮是否仍可操作。

## 循环与重试规范（`self.loop`）

在任务或 Mixin 中进行**带超时的轮询、重试或多帧检测**时，
**严禁裸写** `while self.active_time() - start < time_out:`、
`while time.monotonic() < deadline:` 并手动 `self.next_frame()`，
**必须统一使用 `self.loop`**（定义于 `BaseGameTask`）：

### 为什么使用 `self.loop`

1. **暂停感知（Pause-aware）**：内部基于 `self.active_time()` 计算活跃耗时，任务被用户暂停期间计时自动冻结，避免无谓超时。
2. **自动取帧驱动**：`yield_frame=True`（默认）时每次迭代自动调用并产出下一帧
   （`self.next_frame()`），循环体内无需手动写 `self.next_frame()`。
   若不需要帧（或动作内部自行取帧），传 `yield_frame=False`（产出 `None`）。
3. **超时行为可控**：
    - `raise_if_time_out=True`（默认）：循环超时未提前 `break`/`return` 时抛出
      `TimeoutError('Loop time out.')`。
    - `raise_if_time_out=False`：超时后正常退出循环，
      可在循环后执行兜底逻辑或抛出业务异常（如 `WaitFailedException`）。
    - `raise_if_time_out=ExceptionInstance` 或 `ExceptionClass`：超时直接抛出指定的自定义异常。

### 输入重试

所有输入都可能丢失。鼠标、键盘、组合键、文本、滚轮、拖拽和移动都必须依据新帧核验效果。
先判定目标，再核对当前页面是否允许补发。提交类操作出现任一生效迹象时立即停止重发。
任务层会保留底层明确拒绝的返回值。拒绝按下修饰键时中断组合输入。发送未被拒绝仍需核对新帧。
取消时必须能直接清理按键，释放被明确拒绝时只在原设备上补发，避免重复释放共享映射。
详细规则和识别器参数见[截图状态循环](screen_loops.md)。

```python
def open_panel(self):
    next_input = 0.0
    for frame in self.loop(time_out=10):
        if frame is None or self.is_loading_screen(frame):
            continue
        if self._panel_ready(frame):
            return
        if self.active_time() < next_input or not self._on_source_page(frame):
            continue
        if button := self.find_one(FeatureList.some_btn, frame=frame):
            self.click(button)
            next_input = self.active_time() + 0.4
    # 仍未见目标时由 self.loop 抛出 TimeoutError
```

## 辅助星结：可射击光圈检测与辅助任务

星结时（智慧种族与奇波通过星结卡缔结契约），光标指向目标会在屏幕中心出现一道
彩色光圈作为可射击标识：绿（100%）、金黄（48.3%）、橙红（1.4%）对应不同命中概率。

### 检测器 `src/image/glow_target_detector.py`

关键是**这道光圈是同一圆上的一段弧，不是闭合圆环**，所以不能靠「有没有内孔」判断。
1920×1080 三张样本实测：圆心 ≈ 屏幕中心 `(963, 541)`、
半径 ≈ 52px、圆拟合残差 < 1.5px、弧宽 3~6px —— 三张是同一个圆。

流程：Box → ROI → `HSV inRange(S≥110, V≥190)` → 3x3 闭运算
→ 连通域 → 最小二乘圆拟合 → 判据过滤。

判据（默认，`GlowThresholds`）：

| 判据 | 默认值 | 作用 |
|------|--------|------|
| 残差 ≤ `max_residual` 且 ≤ `max_residual_ratio × 半径` | 6px / 0.12 | 「是不是圆」的核心，噪声与色块拟合不出低残差小圆 |
| 内切厚度 ≤ `max_thickness_ratio × 半径` | 0.35 | 排除实心圆盘（见下） |
| 半径 ∈ [`min_radius`, `max_radius`] | 30 ~ 90 | 直线会拟合出半径上千的圆，由上限挡掉 |
| 跨度（外接框对角线）≥ `min_span` | 40 | 排除小碎点 |
| 圆心落在 ROI 内 | 开 | 避免误检画面别处的大圆弧 |

```python
from src.image.glow_target_detector import GlowTargetDetector

detector = GlowTargetDetector()  # 复用实例，不要逐帧新建
roi = self.box_of_screen(0.4724, 0.4426, 0.5365, 0.5611)

result = detector.analyze(frame, roi)  # 含残差 / 半径 / 厚度 / 未命中原因
box = detector.find(frame, roi)  # 命中的帧坐标 Box，可直接 click()
```

两个容易踩的点：

- **厚度判据不能省。** 实心圆盘的**外轮廓本身就是一个完美圆**，只比残差会把圆盘判成环；
  加上「内切厚度 ≤ 0.35×半径」才能区分（真实弧带 3px / 半径 52px
  ≈ 0.06，圆盘 ≈ 1.0）。
- **厚度必须在连通域像素上算，不能用轮廓填充。** 闭合光环一填充就变成实心盘，
  厚度立刻从「半环宽」跳到「半径」，把真目标误杀。

**点击位置取拟合出的圆心**，不是外接框中心：弧只是圆的一段（往往只有右侧 90°~120°），
框中心会偏向弧那一侧，而圆心就是屏幕准心。`GlowDetection.center` 给出这个坐标。

`require_arc=False` 可退回「最大彩色团块」模式，用于提示本身是实心色块的画面。

### 任务 `src/tasks/trigger/star_link_assist_task.py`

触发式任务，`run()` 里三道闸门依次短路：

```text
star_link_icon 存在? ──否──> 返回（不在星结界面，不干预）
        │ 是
        ↓
  圆弧拟合命中? ──否──> 清空连续命中计数，返回
        │ 是
        ↓
  连续命中帧数 / 点击冷却 ──> 单击左键（圆心）
```

- **前置闸门** `find_feature(feature_name=FeatureList.star_link_icon, frame=frame)`：
  屏幕中心那片区域彩色元素不少（技能特效、场景光斑都可能拟合成圆弧），用「场合」
  把检测限定在星结界面内。这里显式传 `frame` 复用同一帧，不用 `find_one()`（会再取一帧）。
- **连续命中帧数**过滤光圈淡入淡出的过渡帧；**点击冷却**防止一次提示被点成连击。
- 尺寸类阈值（面积按平方、半径与跨度按线性）随 `resolution_scale()` 换算。

## 任务配置项的显示与隐藏

任务卡片上该出现哪些配置项，由两条 ok-script 机制决定。本项目按下面的分工使用：

| 配置项性质 | 处理方式 | 例子 |
|------|------|------|
| 用户该调的开关 | 普通键名，正常显示 | `检测绿色`、`记录点击日志` |
| 数值调优项 | **键名前加 `_`**，留在 `default_config` 但不渲染 | `_连续命中帧数`、`_条带存在阈值` |
| 调试任务自己的阈值 | 正常显示（调阈值就是它的用途） | `V 下限`、`最大宽度` |

### 用 `_` 前缀隐藏调优项

框架的渲染逻辑是 `if not key.startswith('_')`（`ok/ui/qt/tasks/config_form.py`），
所以**键名以 `_` 开头就不会出现在 UI 上**，但：

- 键仍在 `default_config` 里 → 默认值保留，`configs/*.json` 里仍会写入，仍可从日志恢复
- 代码里照常读：`self.config.get("_连续命中帧数", 1)`
- `ok/core/config_schema.py` 也会跳过它们，不会漏进自动生成的 schema

改键名时记得**同步 `config_description` 的键**，否则说明会挂在一个不存在的键上。

> 调优项属于「不该让用户操心」的参数，隐藏它们**不写迁移表** —— 旧键会作为孤儿留在
> 用户的 JSON 里（无害），值回落到新默认值。只有当某个参数需要保住用户已调过的值时，
> 才按下一节加迁移表。

### 调试任务只在 debug 模式露面

框架的任务列表和计划任务页（`TasksPage` / `ScheduleTaskTab`）都会用
`getattr(task, 'visible', True)` 过滤，所以纯调试任务在 `__init__` 里写：

```python
# self.debug 来自 executor.debug，运行 main_debug.py 时为 True
self.visible = self.debug
```

正式业务任务**不要**设 `visible`，任何模式下都应可见。当前按此约定归类的调试任务是
`TestScreenshotTask`、`TestInteractionTask`、`TestTreasureBandTask`、`TestUINavigateTask`、`TestTeleportTask`。

两条契约都由 `tests/test_task_config_visibility.py` 固化，改配置项时会被它挡住。

## 配置键迁移

修改 `default_config` 键名时必须先添加迁移表（同一提交完成）：

```python
class MyTask(BaseGameTask):
    config_key_migrations = {"旧键": "新键"}
```

`BaseGameTask.load_config` 会沿 MRO 收集所有迁移表并执行，详见 `src/core/config_migration.py`。
完整的改键名流程（含 i18n 与文档同步）见 `AGENTS.md`。

## i18n

`src/core/i18n.py` 的 `SUPPORTED_LOCALES` 供界面、OCR 和同步工具共用，
包括简体中文（`zh_CN`）、繁体中文（`zh_TW`）、英语（`en_US`）、日语（`ja_JP`）和韩语（`ko_KR`）。
`src/patches/language_patch.py` 在设置页保留独立的「跟随系统」选项。
旧版西班牙语设置按跟随系统处理，启动时不改写用户设置。系统语言按语言和文字匹配，匹配不到时回退简中。

### 维护 UI 翻译

在代码中用 `self.tr("中文原文")`，在 `i18n_src/<模块>.json` 中以原文为键（msgid）。
键与代码逐字一致，包含标点和占位符。每个键只在定义它的功能模块收录一次，其他页面直接复用。
例如，若一条文案暂时只有繁中和英语译文，可按下面的格式保存。

```json
{
  "已完成 {count} 项": {
    "zh_TW": "已完成 {count} 項",
    "en_US": "Completed {count} items"
  }
}
```

每条至少提供一种非空译文。省略 `zh_CN` 时按键名编译简中译文。其他语言缺译时省略对应语言键，
让运行时按原有逻辑回退。例如，家园物品缺少带星级的全名译文时会尝试已翻译的基础名。
不要用空串或批量复制的简中原文填充缺译。具名占位符可以按语序调整位置，
但必须保留字段名、转换标记、格式和出现次数。例如，`{time:.1f}` 不能简写为 `{time}`。

| 文案来源 | `i18n_src/` 模块 |
| --- | --- |
| 通用按钮、任务基类、运行状态和截图提示 | `common.json` |
| 账号配置与切换 | `account.json` |
| 云游戏设置、登录与串流恢复 | `cloud.json` |
| 按键映射 | `key_mapping.json` |
| 角色与头像模板管理 | `character.json` |
| 战斗方案与自动战斗 | `combat.json` |
| 一键日常、委托与汇总 | `daily.json` |
| 源千代活动 | `chiyo.json` |
| 家园日常、终端、库存、订单与制作 | `home.json` |
| 路线录制、回放和共用导航提示 | `route.json` |
| 巡游地图、飞行、途径点编辑与报告 | `patrol.json` |
| 队列方案、成员、定时与调度 | `super_queue.json` |
| 远控提示 | `remote.json` |
| 创意工坊、投稿与安装 | `workshop.json` |
| 自动收集、小游戏等触发任务 | `trigger.json` |
| 开发测试任务 | `debug.json` |
| [从游戏表同步](#同步游戏文本)的角色名、物品名、地图名等 | `game_text.json` |

在仓库根目录运行下列命令。先扫描任务名称、配置和 `self.tr()` 中的字符串常量，
按上表补充词条后再格式化、校验和编译。`--missing` 只列出尚未收录的键，
不检查单个语言是否缺译。动态生成的键需另外核实，不能仅凭扫描结果清理词条。

```powershell
uv run --locked python tools/i18n.py scan --missing `
    --task src/tasks/onetime/daily_task.py
uv run --locked python tools/i18n.py format
uv run --locked python tools/i18n.py check --strict-format
uv run --locked python tools/i18n.py compile --strict-format
```

- `format` 先校验全部模块，再规范排序、缩进和 LF 换行。
- `check` 只读检查 JSON、重复键、跨模块重复的 msgid、语言代码、空译文和占位符。
  加 `--strict-format` 还会检查排序、缩进和换行。译表改动会在提交钩子与 PR 中触发这项严格检查。
- `compile` 先校验，再写入五种语言的 `i18n/<语言>/LC_MESSAGES/ok.mo`。
  加 `--strict-format` 时，格式不合规也会在写入前报错。
- `repair` 默认仅在本地统计疑似语言错用的词条。加 `--apply --local-only` 后用 OpenCC
  修复简繁中文并在有改动时重新编译。修复会跳过 `game_text.json`，官方名称按游戏表核对。

```powershell
uv run --locked python tools/i18n.py repair
uv run --locked python tools/i18n.py repair --apply --local-only
git diff -- i18n_src
```

如需同时在线修复日文和韩文，可运行
`uv run --locked --with deep-translator python tools/i18n.py repair --apply`。
该命令会将相应候选词条的简中原文发送给 Google 翻译。写回后检查专名和占位符。

从源码启动或运行译表相关测试时，缺失或过期的译表会自动重编。调试版「诊断 → 开发者」中的「生成i18n文件」
和「编译i18n文件」都从 JSON 重编五语译表，前者还会在资源管理器中打开输出目录。
缺少翻译源或校验失败时会提示错误。编译产物由 Git 忽略，无翻译源的安装包直接加载随包提供的译表。

### 维护 OCR 匹配文本

游戏画面的 OCR 规则放在 `assets/lang/<模块>.json`，通过 `self.lang.<模块>.<key>` 读取。
常规键使用上述五种语言节点。`assets/lang/home.json` 的 13 个键只收录国服、台服和日服已核实的简中、繁中和日语规则。
缺少游戏原文时，不用界面译文补齐 OCR 规则。改动简中规则后重新生成 `src/data/lang/_lang_typed.py` 类型桩。

```powershell
uv run --locked python tools/gen_lang_stubs.py
```

### 每日委托体力

列表和开箱使用各自的取框。整框能读出带斜杠的体力时直接采用，允许当前体力超过上限。分隔不清时才在同一帧里定位白色斜线，把左右数字合为一批识别。无法分辨时返回未知，沿用原有等待逻辑。结算前仍核对所选倍数和实际消耗。

独立委托、普通队列和账号块中的日常共用
[CommissionDailyTask.advance_commission](../../src/tasks/onetime/commission_daily_task.py)。
普通委托在目标分类和标题匹配的画面上确认体力低于战前。活动委托额外核对章节与单次消耗。
同一步连续执行时保留关卡页，下一场重新读体力。手动添加的「一场委托」和体力不足的委托直接收尾。
每块共用同一套委托原子步骤，切换账号后不沿用上一账号的章节和体力。

### 同步游戏文本

在仓库根目录运行。默认核对三服，不改动翻译源、OCR 规则和样本。若本地译表缺失或过期，会重新编译 `ok.mo`。
用 `--server cn`、`--server jp` 或 `--server tw` 选择一个区服。
按需下载的字符串池和配置表保留在 `cache/game_cdn/`。

```powershell
uv run --locked python tools/sync_game_text.py
uv run --locked python tools/sync_game_text.py --server jp --write
uv run --locked python -m unittest discover -s tests -p test_game_text.py
```

第二条命令只写入日服数据。省略 `--server` 时，`--write` 会依次更新所有区服。
试用新表时同时指定 `--server` 和 `--version`，确认后更新 `RELEASES` 并重新生成。

国服提供项目使用的简中名称。工具按主表 ID 和字段取各服的语言表引用。
`words` 按标题定位，保留完整的有符号文本 ID。
缺少原文、装备引用变化或同一简中名对应不同译名时，先核对差异再同步。

- 新增 UI 名称写入 `i18n_src/game_text.json`，已有名称在原模块中更新，随后编译 `ok.mo`。保留配置键和简中原文。
  配方和分品质成品分别对照。例如台服「奶香薯泥」的配方叫「乳香薯泥」，成品有「普通奶香薯泥」。
  日服种子商店选项去掉「普通の」，背包中的种子保留完整品质名。
- 地区、普通传送点和家园路牌分别使用 `world_area`、`world_filter_mark` 和 `world_borthpos`。
  OCR 文件只自动写入 `assets/lang/map_names.json` 对应语言的 `string`。
  其他 OCR 规则逐语言核对，遇到不匹配时会指出模块和键名。
  手工修正规则时保留已验证的 OCR 字形，按[维护 OCR 匹配文本](#维护-ocr-匹配文本)更新类型桩。
- `tests/fixtures/{cn,jp,tw}_ocr.json` 记录版本及各服可见文本。动态提示填入示例数量和道具名，
  按键提示去除按键标签。更换星结卡和资源完整性检查是不能自动确认的反例。
  测试无需联网，本地有对应缓存时还会从原表重新核对名称和样本。
- 终端使用有完整配方数据的产物。中份、大份波波饼只出现在
  `food_group` 名称表，不能根据名称推定有可下单的终端配方。
  孵蛋名称和词条按 `pet_egg`、`egg_affix` 提取，选蛋时排除带特殊标志的反例。
  登录重启提示取客户端词条和错误码 1909。下载量窗口在游戏外生成，
  简繁样本沿用启动回归文本，日文用错误码 105 的提示加示例容量构造，不代表实机截图。

### 源千代活动入口

国服表 `35102511` 的 `game_events[60002]` 给出「刃鸣！狩猎盛典！」和序章任务
`guideTaskId=900001`「开幕，狩猎盛典！」。文本同步工具按 `systemId` 核对
`game_events_cul` 的角色 `104001`，并用活动名和任务名填入解锁提示。
「花会缘结之约」与盛典共用列表图标，进入前需核对活动名所在行的选中状态。
重置修行和离开盛典的弹窗也含活动名，均作为解锁提示的反例。

国服资源包 `3403586` 的 `pageActivityScenarioMain` 中，`go_104001` 下的
`btnStartCultivation` 包含直径 96 的圆钮和独立的重置键。画面缩放到 800×450 后，
国服截图的启行圆心约为 (580, 289)，日服截图约为 (580, 319)。
日服客户端切换简中后仍会沿用日服布局。
[识别器](../../src/image/chiyo.py)按当前帧定位圆钮，首次引导也复用该坐标。
以下命令可复验两种布局和三服文本。

```powershell
uv run --locked python -m unittest tests.test_chiyo_task tests.test_game_text
```

### 每日委托名称的来源

委托配置和账号记录保存国服关名。选关时，
列表与详情标题都匹配该关已核实的各服名称，因此脚本界面和游戏可以使用不同语言。
OCR 数据在 `assets/lang/commission.json`，待核实的 OCR 节点留空。
下拉菜单的本地化名称从 `i18n_src/` 编译，缺译的语言键省略。

- 「活动」单独走 F1 入口。「祖灵战歌」按 `ui_top_bar` 121 核对三服标题，
  国服和日服另核对 `game_events` 10001 的列表名。活动配置只保存活动名。
  从关卡详情读取选中章节、当前体力和单次消耗，到编队页再次核对章节。
  活动副本的目标行和开箱体力位置与普通委托不同。结算后须确认仍为同一章节、
  单次消耗相同且体力已下降，才能再次挑战。
  [日常队列](../../src/tasks/daily/queue_adapter.py)在本轮内存中保存已核实的章节、余额和消耗。
  [插队后恢复](super_queue.md#委托连续挑战)时允许体力自然回复，仍须匹配章节和消耗。
  结算未确认时不自动重打。
- 台服 20 项均按 `dungeon_material` 的关卡 ID 核对各难度。菜单显示「無懼的戰砧」「急熾之御」等原文，
  OCR 另外接受「急熾之禦」和「千錘百錬」等字形。
- 国服 `35102511` 和日服 `35107086` 的 20 项均按 `dungeon_material` 的关卡 ID 核对各难度。
  日服 8 个武备关卡与 [`3273853` 版原文][jp-client]存在差异。
  例如「长风之护」的菜单显示「大気の抱擁」，OCR 同时接受旧称「大気の護り」。
  两种名称都要求整行匹配，避免选中带难度的锻造配方。
- 日服「千錘百錬」在小字号截图中会被 OCR 读成「千鍾百錬」。
  仅该关的匹配规则接受这个字形，菜单显示客户端原文。
  [Game8 日服选关截图](https://img.game8.jp/13279998/6dcb93730b4c3103ded4366ade9ba055.webp/original)

[jp-client]: https://github.com/KiboTL/text/blob/e2f4a7b7e076693e7c54ddc0cec5a2b29aaac31e/official/table/dungeon_material.jsonl

## 测试

在仓库根目录运行 `uv run --locked python -m unittest discover -s tests`。
需要逐文件隔离进程时运行 `./run_tests.ps1`。

> 不要使用 `python -m ok.test.RunTests`。框架在 `ok.quit()` 处可能抛出
> `AttributeError`，导致测试结束后退出码非零。

优先从可保存的配置、正式入口或合法队列验证单账号流程。
同一行为的不同输入可用 `subTest` 区分。模拟画面、输入反馈和时钟，把配置、计时和账本放在临时目录，
让实际流程建立预留与工位。核对状态变化和最终结果，单凭发送次数无法证明游戏已结算。
多账号交接、迁移和异常恢复按专项范围验证。

## 运行

```bash
uv sync
uv run python main.py          # Release
uv run python main_debug.py    # Debug（更多日志、overlay、热重载）
```

常用参数有 `-t <任务>`、`-e`（跑完退出）和 `-h`（无界面）。
`-t` 接受从 1 开始的任务序号、名称或类名。
框架将正整数减 1 后作为 `onetime_tasks` 的下标。
主页入口可用 `-t RunRouteTask` 与 `-t RunPatrolTask`。隐藏宿主需要明确的启动参数，不能直接当作业务任务运行。

## 发布

- 发版流程：`.github/workflows/release.yml`，
  支持手动触发 `workflow_dispatch`（提供主版本/次版本/补丁版本递增选项，
  自动给主分支 HEAD 打 tag），也支持直接推送 tag（`v*`）。
  发布工作流从本仓库的 tag 构建安装包，发布到本仓库的 GitHub Releases，
  并由 GitHub 生成更新日志。
  提交到 `main` 的 PR 由 `.github/workflows/pr-test.yml` 运行单元测试，发布时不再重复运行。

- PR 测试和发布打包前运行
  `uv run --locked --no-sync python tools/i18n.py compile --strict-format`。
  China 和 Global 的完整 ZIP 均须包含五种语言的非空 `ok.mo`，并逐个与本次编译结果核对 SHA-256。
  项目译表不得出现其他语言。
  维护步骤见[界面翻译](#维护-ui-翻译)。

- 两个地区均使用 `SNamiris/ok-ap`。`pyappify.yml` 的 `profiles[].git_url` 指向本仓库，
  `profiles[].update.sources` 仅使用本仓库的 GitHub Releases。
  发布流程无需同步到独立的更新仓库，也无需配置第三方镜像的上传密钥。

- 启动器图标统一使用 `icons/icon.png`：`pyappify.yml` 的 `icon` 用于启动器界面；
  发布工作流在调用 PyAppify Action 前，
  自动生成包含 16 / 24 / 32 / 48 / 64 / 128 / 256 像素尺寸的 `icons/icon.ico`，
  供 Windows 启动器 EXE 和安装包使用。更换图标时只需更新 PNG。

- 发布工作流按提交锁定 `pyappify-action v1.1.12`，`version` 指定启动器 `v2.0.1`，
  `app_version` 指定本次应用的 tag。Python 客户端由 `pyproject.toml` 和 `uv.lock`
  锁定为 `pyappify[standalone]==1.0.29`。升级时一起检查这三处版本。

- 每个地区发布四个文件。传统 Git 安装包保留原文件名。
  China 和 Global 的 Git 安装版均从本仓库拉取版本标签。
  `package_update: true` 生成的 `*-http-update.exe` 和 `*-full-*.zip`
  共用各自地区的 `pyappify-package.json` 清单，支持应用内增量更新。
  GitHub Releases 必须保留 Action 生成的完整 ZIP 文件名和不带版本号的 `*-update.json`。
  更新器可通过 HTTP Range 从 ZIP 读取发生变化的文件，必要时回退到全量下载。
  构建任务检查索引与 ZIP 的版本、地区、文件名、大小和 SHA-256，校验 ZIP 的启动入口、
  更新脚本和清单。若任一地区清单的更新源与当前 GitHub 仓库不一致，构建会失败。
  发布任务下载构建产物后再次核对全部文件的 SHA-256。

- `main.py` 通过 `pyappify.is_package_install()` 识别 HTTP 安装版和可更新的免安装版。
  从 CMD 启动时，若根目录缺少 EXE，客户端会校验清单中记录的启动器再恢复。
  切换更新方式时请安装到独立目录，保留原有 `configs/` 和 `user_data/`，
  避免在 Git 工作区覆盖解压。

- 发版串行执行，使用 `queue: max` 保留最多 100 个等待任务，后来的 tag 不会替换已有的排队任务。

- 手动发版会在 tag 注释中记录 `Release-Run`（当前工作流 run 的 URL）。
  完整重跑时复用该 tag 和原提交，不再次递增版本或切换到最新主分支；
  重建时覆盖同名构建产物。

- **`requirements.txt` 是 `pyproject.toml` + `uv.lock` 的派生产物，不要手改**。
  依赖变更后运行以下命令重新生成。PR 工作流会用同一脚本的 `--check` 选项核对结果。

    ```bash
    uv run --locked python scripts/release/gen_release_requirements.py
    ```

## 目录约定

- 新增任务类必须注册进 `src/config.py`，否则 UI 中不可见。
- 任务/配置相关文档与代码同步更新。
