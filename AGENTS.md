# AGENTS.md

项目级强制规则。每次会话开始必须读取并遵守。

## 运行环境

- Python：依赖通过 [uv](https://docs.astral.sh/uv/) 管理，`uv sync` 创建仓库本地 `.venv`，
  用 `uv run python ...` 执行。`pyproject.toml` + `uv.lock` 为唯一来源，
  `requirements.txt` 为发布流水线的派生产物（`uv run --locked python scripts/release/gen_release_requirements.py`），**勿手改**。
- **锁定的框架版本是 `ok-script==3.0.27`**
  （`pyproject.toml` / `uv.lock` / `requirements.txt` / `.venv` 四处一致）。
  Windows x64 的 CPython 3.12 wheel 含 Python 源码和 `ok/_bin/` 下的原生扩展。
  可直接查阅 `.venv/Lib/site-packages/ok/`，也可下载后解压离线查阅
  （`uv run --locked --with pip python -m pip download ok-script==3.0.27 --no-deps`）。
- 测试：`run_tests.ps1`（经 `uv run`）或
  `uv run python -m unittest discover -s tests`。
  ⚠️ **不要用 `python -m ok.test.RunTests`**：它在跑完测试后会在
  `ok.quit()` 处崩掉，退出码非 0。
- 日志：`logs/ok-script.log`（配置历史、任务执行、OCR 均可在此排查）；历史日志位于同目录的
  `ok-script.YYYY-MM-DD.log` 文件中。

## 测试与缺陷审查标准

**默认按单账号、正常操作、执行中无人工干预的流程验收。** 判断缺陷前，先确认用户能通过正常入口触发。

- 从界面可保存的配置、正式任务入口或合法队列开始，核对游戏规则、解锁条件和实际数量上限。
  缺料、满工位、已有在制、跨轮收取和定时冷却都是正常场景。
- 离线测试使用临时配置和账本，可模拟画面、输入反馈及时间。让真实业务流程建立预留、工位和计时记录。
  直接改内部状态或调用私有方法只能验证局部行为，列为业务缺陷前须证明该状态正常可达。
- 默认排除执行中手动切号、强制重绑会话、人工改账、旧版迁移和人为叠加的异常。
  多账号交接、异常恢复等专项任务按其目标验证。修改游戏交互时仍须按下文的循环与重试规范测试吞输入、延迟和中断。
- 对疑似缺陷记录触发步骤、预期结果、实际结果和影响，尽量只改变一个条件做对照。
  原反例不成立时，检查是否有等价的正常触发路径。单帧误识别不能直接推断误领，模拟点击次数不能证明实际重复扣料。
- 报告区分**确认缺陷、待证、排除**，注明离线或实机证据。确认项分开列出执行影响与显示问题，
  同一根因导致的多个现象注明关联。待证和排除项不计入默认修复清单。

## 用户数据

- 只有本项目功能自行持久化的用户数据放在安装目录的 `./user_data/`，路径常量在 `src/core/user_data.py`。
  账号登记与每个账号的完整任务设置保存在 `user_data/configs/account_scoped_overrides.json`，
  用户生成的日常汇总保存在 `user_data/reports/`。
- [账号任务设置](src/account/settings.py)统一声明「账号配置」页面管理的任务字段。
  首次启用全量账号记录和新登记账号时，按内置默认值写入这些字段。
  先备份旧文件，保留登记名单与稳定 ID，不从旧账号参数或本地任务配置导入开关。后续启动只补齐新增字段。
  核验后使用对应账号记录，编排块不能跳过。未核验的本机会话沿用本地任务设置。其他任务的配置来源保持不变。
  队列成员可显式指定本次参数，不能将成员参数写回账号记录或框架配置。
- 角色模板使用 `user_data/char/<uuid>.png`，同目录 `bindings.json` 将
  UUID 映射到稳定 Char 名。
  各语言的角色显示名走 gettext。实机三槽位由 `TeamManager` 直接匹配用户头像，
  不经过 `FeatureList`。
- 路线只支持 V3，保存在 `user_data/route/<路线目录>/`。
  每条路线独立保存 `route.json` 和连续编号的分段录制。普通巡游只需 `patrol.json`。
  字段见[路线存储格式](docs/dev/development.md#路线存储格式-v3)。
  不扫描旧目录、不继承共享配置或旧任务选择、不混读旧路段。
  内置路线和巡游直接使用[策略注册表](src/core/strategies.py)，新建和读取时不生成脚本。
  本地已知默认模板在启动时[先备份再迁移](docs/dev/route_strategy_refactor.md#迁移和回退)，
  禁止覆盖已有用户文件。自定义脚本与工坊包不做该迁移。
- 超级队列方案存放在 `user_data/configs/super_queue_plans.v2.json`，
  方案与成员均不绑定账号。正式运行在
  `user_data/super_queue/timing.json` 保存按方案、账号和成员区分的定时触发记录和冷却时间。
  试跑不读写这些时间。每次启动从头调度，游标、重试和让位进度仅在本次运行内有效。
  停止后不读写断点，不自动恢复旧运行。仅已保存且显式允许拉起的定时成员接受配套守护程序的到期请求。
  手动启动只在内存中编译预设，使用当前已核验的会话，无核验记录时使用本机会话。
  闪光保护单独保存在 `user_data/super_queue/shiny_holds.json`，按账号手动解除。
  `src/super_queue/` 管理方案和调度。`SuperQueueTask` 由队列、管理页、手动入口或[配套远控](docs/dev/super_queue.md#定时拉起与远控)启动，
  与手动制作 `HomeProductionTask` 互斥。账号编排在 `user_data/configs/account_batches.v1.json`，
  仅外层 `src/tasks/account_batch.py` 可以逐块登录并交接。
  调度器只接收单账号 `Plan` 和本次计时，不能切号。
  家园经 `ledger_for` 读写 `user_data/home/accounts/<账号ID>/terminal.json` 或 `user_data/home/local/`。
  终端管理有序库存规则、请求、看板预留和工位。终端按钮、队列、路线及日常通过队列宿主共用
  [单轮制作](docs/dev/home_inventory_refactor.md#5-单轮制作的执行顺序)，装备按已确认开工次数计数。
  单轮按账号设置决定是否先收取建筑与牧场产物并盘点常规背包，默认开启。
  工位核对超时后按产物冻结，待手动核对，恢复到已知页面后继续其他制作。
  循环制作任务组只含单轮制作，由超级队列按需重调度。随队制作每次只执行一轮，不读取旧生产方案和进度。
  账号配置负责登记和维护各账号的任务设置，详见[账号编排与分账](docs/dev/account_batch_refactor.md)。
- 通用存储、导航和调度器在 `src/route/`，路线与巡游共用 `SuperQueueTask`。
  浏览列表只静态读取类型名称。只有自定义策略需要 `meta.py`，
  录制、回放和运行前按 `META` 加载。
  工坊纯数据作品检查登记、撤销和内容。含代码作品还需逐版本授权。仅使用可信代码，测试使用临时路线。
  继承 `BaseScheduler` 可接管整个流程，继承 `DefaultScheduler` 可复用顺序导航。
  玩家从上一点直接录制，保存时的实际 X/Z 是本段终点。
  录制与回放无需地图追踪或奇波头像。
- 角色管理只列出 `src/char/` 中定义的专属 `BaseChar` 子类以及「默认」。
  类名是跨语言的稳定标识，例如 `Starborn`。
  未识别的头像和手动选择的「默认」都绑定到 `BaseChar`，战斗时使用基类实例，
  角色识别置信度为 0。
- ok-script 自带的数据使用框架原有路径。本地任务参数和界面设置由框架写入根目录的 `configs/`，日志、诊断截图、脚本和插件分别使用
  `logs/`、`screenshots/`、`ok_tasks/` 和 `ok_import/`。
  可再生成的图标缓存使用 `cache/icons/`。项目用户数据排除在 Git 和发布包之外。

## 手动截图

- 普通 Windows 游戏仅支持 `WGC` 和 `BitBlt_RenderFull`。所有截图和识别均不得为了取帧激活、置前或恢复本机窗口。子会话保留远端窗口置前和焦点检查。键鼠操作按各自的输入要求处理焦点。
- 角色管理、路线管理的手动取帧、模板标注、连接面板、
  诊断截图、手动 OCR 截图和截图测试任务统一调用
  `src/core/game_window.py` 的 `capture_manual_frame(device_manager)`。
  取帧前后核对捕获后端和窗口身份。窗口最小化、目标变化或取帧失败时取消截图并提示用户，禁止保存或绑定旧帧。普通窗口切换焦点不影响截图。
- 后台识别、任务异常留图和已保存图片的查看继续使用各自的画面，这些操作不应抢占前台焦点。
- 本机和子会话默认使用 Python WGC，保留帧的 `SystemRelativeTime`。
  3.0.27 原生 WGC 不提供该时间戳。升级时同时复核整帧、区域读取、GPU 识别和会话重建。

## 内置模板制作流程

1. **截取完整游戏画面。** 等目标出现在游戏中，
   用调试版「开发 → 模板 → 截图」取帧。
   此入口通过 `capture_manual_frame(device_manager)` 核对捕获目标并请求新帧。
   保留原始分辨率、框外场景和工具自带的隐私遮挡。`ok_templates/`
   只存此入口截取的完整 PNG 和编辑器必需的 `coco_annotations.json`。
   禁止导入录屏抽帧、桌面或剪贴板截图、局部裁片、补边图和拼接图。
   诊断截图存于 `screenshots/`，局部回归样本存于 `tests/fixtures/`。
2. **在整图上标注。** 在内置模板页或 VS Code 的 ok-script-toolkit「标注管理」中
   打开原图，框选需要匹配的区域并保存。
   源 COCO 记录图名、原图尺寸、类别和像素框 `[x, y, w, h]`。
   一张图可标多个目标，每个模板名只保留一条标注，供插件唯一反查。
   名称使用可作 Python 枚举成员的 `snake_case`，避开关键字和大小写冲突。
   以 `box_` 开头的名称保留给纯位置框，导出时会生成白图。
3. **整库拆分导出。**
   内置模板页选择「保存 → 拆分（推荐）→ assets（独立应用）」。VS Code 选择发布
   Template 资源、格式「拆分模板（推荐）」、目标 `assets`。命令行使用锁定框架的
   `ok.feature.FeatureSet.generate_templates`。三个入口都从源 COCO
   生成 `assets/templates/<模板名>_<原图宽>x<原图高>_<左>_<上>.png`。
   裁图宽高取自标注框，非整数坐标按 Python `round` 分别取整两端。
   导出目录只放生成的模板 PNG。改框、换图或删除标注后重新导出，
   由工具清理过期文件。禁止手裁、改写导出文件名或发布旧 COCO 合图。
4. **同步运行路径与枚举。**
   `src/config.py` 的 `template_matching.template_folder` 使用插件可静态解析的
   `assets/templates`。仓库根的 `ok-script-toolkit.json` 声明源目录
   `ok_templates`、枚举文件 `src/data/feature_list.py` 和类名 `FeatureList`。
   新增、删除或改名时重新生成枚举并更新调用处。插件可直接写入该路径。
   内置导出器按文件名生成类名，须先输出 `FeatureList.py`，
   成功后移至 `src/data/feature_list.py`。通过任一入口重新生成枚举后，
   按开发快速入门中的 Ruff 命令统一引号和 LF 换行符。
5. **验证模板。** 在插件模板面板核对拆分预览能定位回整图上的原框。运行
   `uv run --locked python -m unittest discover -s tests -p test_template_sources.py`，
   逐项核对源图尺寸、标签、文件名、像素及框架在原图上的匹配位置。
   再运行受影响任务的回归测试。仅当用户明确要求提交时，才将源图、源 COCO、
   拆分 PNG 的增删、枚举及调用处的相关改动一并提交。

可复制的导出命令见[开发快速入门的「模板匹配」](docs/dev/quickstart.md#5-模板匹配)。

## 代码风格

- Python 模块文件用 `snake_case.py`，`tests/` 下用 `test_*.py`；类名仍用 `PascalCase`。
- 任务类基于 ok-script：`BaseTask` / `TriggerTask`，
  **本项目通用基类为 `src/core/base_game_task.py`**（不要直接继承 `BaseTask`）。
- UI 文案用 `self.tr()`，唯一维护源为 `i18n_src/<模块>.json`。
  [翻译维护命令](docs/dev/development.md#维护-ui-翻译)统一使用 `tools/i18n.py`，
  读写、校验、编译和支持的五种语言由 `src/core/i18n.py` 统一管理。
  OCR 匹配文本用 `assets/lang/*.json` 和 `self.lang.<模块>.<key>`。两者**不要混用**。
- 新增任务后必须在 `src/config.py` 的 `onetime_tasks` / `trigger_tasks` 中注册。
- 新增模块、移动代码或职责归属不明确时，查阅[开发指南中的目录职责表](docs/dev/development.md#目录职责)。
  如需更细的分层判断，可参考本机已有的 `.claude/skills/azurpromilia-project-architecture`。
  不顺手重构，不为凑数量拆文件。

## 配置键名修改（重要）

`configs/` 中由框架管理的任务 JSON 是用户运行数据，修改 `default_config` 中的配置键名时必须遵守以下顺序，否则会丢失用户配置：

1. **先加迁移表，再改键名**：
   在同一个任务类中先添加 `config_key_migrations = {旧键: 新键}`，
   再修改 `default_config` / 键名常量 / 键生成函数。
   二者必须在同一提交中完成，禁止分步部署。

2. **迁移表生效前禁止运行程序**：改完键名后不要直接启动应用验证；
   先用 `migrate_config_file_keys(<任务名>, migrations)`（见
   `src/core/config_migration.py`）跑迁移测试，确认旧值已复制到新键。

3. **同步 i18n**。在 `i18n_src/<模块>.json` 中同步改动对应的 msgid，使其与代码键名逐字一致。
   其他功能仍引用旧文案时保留原条目。随后格式化、校验并编译。

   ```bash
   uv run --locked python tools/i18n.py format
   uv run --locked python tools/i18n.py compile --strict-format
   ```

4. **同步文档**：搜索 `docs/` 中出现的旧键名并更新。

5. **配置丢失可恢复**：`logs/ok-script.log` 中每行
   `Config:init self.config = {...}` 保存了完整历史配置（DEBUG 级别），
   可从最后一次出现旧键名的记录恢复用户值。

## lang JSON key 命名约定（重要）

`assets/lang/` 下的语言 JSON 中：

- **新增 key 用语义化命名**，不要沿用旧的 `k_<md5前8位>` hash 风格。
- 常规 key 下有 5 种语言节点（`zh_CN`/`zh_TW`/`en_US`/`ja_JP`/`ko_KR`），
  格式 `{"string": "..."}` 或 `{"pattern": "..."}`。
  `home.json` 的 13 个键只保留国服、台服、日服已核实的简中、繁中和日语规则，不补写未经核实的译文。
- 代码通过 `self.lang.<模块名>.<语义化key>` 读取，自动按当前 UI 语言选择（见 `src/data/lang/`）。
- `assets/lang/` 只存 OCR 匹配文本。UI 说明（包括 `instructions` 富文本）按下节维护。

## UI 翻译

- 新增任务文案时运行 `uv run --locked python tools/i18n.py scan --task <任务文件> --missing`。
  扫描只覆盖静态字符串，动态引用的词条需另行核对。每个 msgid 只在一个模块中定义，
  与 `self.tr("中文原文")` 中的原文逐字一致，含标点和占位符。
- 同一条目合并各语言译文。每条至少保留一种非空译文。有其他译文时，与原文相同的 `zh_CN` 可省略。
  未翻译的语言省略该键，避免用空串或简中占位而影响回退。各译文须保留占位符的字段、转换标记、格式和出现次数。
- 只读检查用 `uv run --locked python tools/i18n.py check --strict-format`。
  从源码启动时按需编译。PR 测试和发布打包前运行上面的严格编译命令。
  `i18n/*/LC_MESSAGES/ok.mo` 是运行时产物，随包发布，不手改、不提交。
- **最小原则**：emoji、`└─`/`├─`、HTML
  标签/颜色等无需翻译的内容一律留在代码里拼，只把需翻译的纯文本放进 i18n 数据。

## 循环与重试规范（`self.loop`）

**假定每一种游戏输入都可能被吞**，包括鼠标各键、键盘、组合键、按下与释放、长按、文本、移动、拖拽和滚轮。

- 使用 `self.loop`（协作对象使用 `task.loop`）按“新截图 → 识别 → 操作”推进。
  优先判定目标和中间状态。
  在同一帧确认来源页面与操作条件，按当前目标重新定位。
  输入后立即回到取帧，来源仍成立且目标未到就按节奏重试，直到目标画面或明确失败。
  禁止发一次输入就退出、固定睡眠后假定成功或接被动等待。
  禁止使用 `wait_*` 轮询接口或恢复 Action 生命周期编排。
- 发送返回值、点击次数、缓存框和经过时间都不能证明成功。
  跳过空帧、加载和未知画面。
  弹窗和页面切换后丢弃旧坐标，按新状态处理。
  需要稳定判定时用连续新帧和 `active_time()`。
  设置总超时，保留暂停、取消及异常传播。
- 切换、增减、填写数量、滚动和移动须核对当前值、位置或位移，只补缺失部分。
  组合输入按完整手势处理，长按和拖拽保证取消及异常时释放。
  节奏、战斗等限时输入按新帧重新判断有效窗口，过期不得补发。
- 购买、交付、开工等不可重复结算的操作，只在原对象、数量、成本和提交前状态仍明确一致时节流重试。
  任何生效迹象立即停止重发，核验结果。
  无法区分已提交与失败时保留待核对记录并安全退出。
  禁止重复记账或跨批次重放。
- 修改交互必须覆盖连续吞输入、输入延迟、目标已达及来源消失，检查未知帧不误操作、超时和松键清理。
  详见[截图状态循环](docs/dev/screen_loops.md)。

在任务或 Mixin 中进行**带超时的轮询、重试或多帧检测**时，
**严禁裸写** `while self.active_time() - start < time_out:`、
`while time.monotonic() < deadline:` 并手动 `self.next_frame()`，
**必须统一使用 `self.loop`**（定义于 `BaseGameTask`）：

- **特性保障**：
  1. **暂停感知（Pause-aware）**：基于 `self.active_time()` 计算活跃耗时，任务被用户暂停期间计时自动冻结，避免无谓超时。
  2. **自动取帧驱动**：`yield_frame=True`（默认）时每次迭代自动调用并产出下一帧
     （`self.next_frame()`），循环体内无需手动取帧。
     若不需要帧（或动作内部自行取帧），传 `yield_frame=False`（产出 `None`）。
  3. **超时行为可控**：
     - `raise_if_time_out=True`（默认）：循环超时未提前 `break`/`return` 时抛出
       `TimeoutError('Loop time out.')`。
     - `raise_if_time_out=False`：超时后正常退出循环，
       可在循环后执行兜底逻辑或抛出业务异常（如 `WaitFailedException`）。
     - `raise_if_time_out=ExceptionInstance` 或 `ExceptionClass`：超时直接抛出指定的自定义异常。

### 截图状态循环示例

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
