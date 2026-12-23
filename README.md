<div align="center">

  <img src="icons/icon.png" alt="ok-ap logo" width="160" />

  <h1>ok-ap</h1>

  <p>QQ群 1121173471</p>

  <p>
    面向《蓝色星原：旅谣》（Azur Promilia）的图像识别游戏自动化工具，基于 <a href="https://ok-script.com/">ok-script</a> 开发。
    <br />
    Game automation tool for Azur Promilia, built with <a href="https://ok-script.com/">ok-script</a>.
  </p>

  <p>
    <img src="https://img.shields.io/badge/platform-Windows-blue" alt="平台" />
    <img src="https://img.shields.io/badge/python-3.12-skyblue" alt="Python 版本" />
    <img src="https://img.shields.io/badge/ok--script-3.0.27-orange" alt="ok-script 版本" />
    <img src="https://img.shields.io/badge/license-AGPL--3.0-green" alt="许可证" />
  </p>

  <p>
    <a href="README_en.md">English</a> | <b>简体中文</b>
  </p>

</div>

## ⚠️ 免责声明

本软件为开源、免费的外部辅助工具，仅供**个人学习与技术交流**使用，通过模拟常规用户界面与游戏交互，
旨在简化重复性操作。程序**不读取游戏内存、不修改游戏文件、不注入进程、不修改任何游戏数据**。

- **使用目的**：仅为减少重复操作，无意破坏游戏平衡，也不提供任何不公平优势。
- **风险自负**：您应充分了解并自愿承担使用本工具可能带来的所有后果，包括但不限于账号被警告、扣除收益或封禁。
- **责任范围**：因使用本软件产生的一切问题及后果，均与本项目及贡献者无关。
- **禁止商用**：请勿将本软件用于代练、售卖等任何商业或营利性目的。

## 🎮 这是什么

`ok-ap` 是面向《蓝色星原：旅谣》（Azur Promilia）的
ok-script 自动化项目。ok-script 是一套
「截图 → 图像识别 → 模拟键鼠」的游戏自动化框架，`ok-ap` 在此之上提供旅瑶这一款游戏所需要的
应用配置、任务与游戏特化实现。

### 角色管理与用户数据

游戏中显示队伍头像时，在「角色管理」点击「截图」可一次采集三个槽位。点击「编辑」可选择已有专属角色类的角色并保存。未识别的头像显示为「默认」，绑定到基类
`BaseChar`。编辑时选择「默认」可恢复基类绑定。
同一角色可绑定多张头像，切换语言或调整配队顺序后仍可识别。备份头像时请复制整个
`./user_data/char/`，其中包含 PNG 和 `bindings.json`。

站到起始传送点旁，在「路线管理」中新建路线，类型选择「刷闪」或「收集」。从传送点或上一点点击「录制下一段」，自行走到或飞到下一点，停稳后点击「结束并保存」。脚本以角色实际坐标为终点，无需地图追踪。每段可单独重录或回放。点击顶部「运行路线」会将所选路线跑一次。

录制「收集」路线时，靠近资源，等 F 提示出现再保存。
运行时角色会在途径点下坐骑，连续按 F 砍树、挖矿、拾取或捡蛋，
等提示持续消失后再出发。收集路线不索敌、不战斗，也不检测闪光。

主页可直接启动「运行路线」「运行巡游」和「一键日常」。
在「一键日常」中可分别开启自动孵化、自动生产和[一键家园订单](docs/index.md#一键家园订单)。
「家园每日」启用后排在最后，先收取建筑和牧场产物，再按设置用背包里的种子补充种子仓库。
同时开启「自动买种子」和「家园每日」中的「自动添加种子」，就能在同一轮用新买的种子补仓。

**首次打开新版时，程序会备份旧账号文件，按内置默认值重建「账号配置」中七项任务的设置。**
请核对每个账号的日常开关和参数。未核验账号时，这些任务使用本地设置。[账号设置说明](docs/dev/account_batch_refactor.md#账号任务设置)

在[超级队列](docs/index.md#超级队列)中可以混排单项任务和预设任务组。组内按顺序执行一轮，
只有独立的原子任务能在两步之间插队。最短循环时间从本轮第一步开始计时，仅限制该组的下一轮。
「试跑一轮」只跑循环成员，购买、下单等操作会在游戏中真实生效。
刷闪时确认闪光默认全局停机。也可选择冻结该账号有击杀风险的任务，或仅冻结涉及对应地图的危险任务。
后两种模式允许其他任务移动角色。处理完现场后请手动解除保护。

在[家园终端](docs/index.md#家园终端)的「道具」页下单可额外制作指定件数，缺少的材料也可按配方逐级制作。
要维持库存，在「请求管理」设置目标和最小下单数量。数字目标和 MAX 都只用现有直接原料。
「装备」页只登记**锻造次数**，每确认开工一次就计一次，不盘点装备，也不保证掉落。旧版按件数登记的目标需重新指定次数。

在「制作详情」点「单轮制作」，按启用规则和待办排产一次，不等出炉。默认先收取建筑和牧场产物，再盘点常规背包，可按账号关闭。
开工数量多次核对失败时冻结对应物品，其余配方继续。到「制作详情 → 手动核对」逐笔处理。
「循环制作」按需再次执行单轮，也可通过「超级队列 → 添加成员 → 预设任务组 → 循环制作」使用。请在循环外下单。
超级队列的「单轮制作」和「随队制作」、路线和日常的「自动生产」**都会执行已登记的锻造请求**。
新方案默认开启随队制作，每次只做一轮，不等完工，也不预约回访。
要单独盘点背包，在家园终端点「更新背包库存」。

换设备时，复制
`user_data/route/` 下的整条路线目录。[录制与回放说明](docs/index.md#固定路线刷闪与收集)

普通路线无需脚本，在「路线管理」的起点旁即可切换刷闪或收集，保留原录制。
如需自定义到点动作，可在路线目录添加可信的 `meta.py`。
[自定义调度器](docs/dev/development.md#路线导航与类型扩展)

在「战斗方案」选择自动战斗、委托每日和刷闪使用的方案，并查看所需角色和缺少的头像模板。默认方案由程序内置，每个自定义方案独占
`user_data/combat/` 下的一个目录。请只选择可信方案。[战斗方案说明](docs/index.md#战斗方案)

在「巡游管理」选择地图和起始传送点，点击地图或从游戏添加途径点，设置到点升降。
运行时可查看位置、进度、预计完成时间和特殊奇波标记。
普通巡游可以在 `patrol.json` 中设置速度和切人间隔。自定义行为才需要 `meta.py`。
[巡游说明](docs/index.md#地图巡游)

打开「创意工坊」或[工坊网站](https://ok-ap-workshop.longersausage.com)查找和分享路线、巡游、战斗方案。可按分享码安装，投稿和互动使用
GitHub 登录。纯数据路线和巡游校验通过即可运行。含脚本的作品需在「管理已安装」中查看源码，
逐版本确认信任。[工坊使用说明](docs/workshop.md)

`./user_data/` 保存角色模板、战斗方案、路线、巡游、工坊安装记录、账号任务设置和报告。ok-script
的本地任务参数和界面设置在
`./configs/`，日志在 `./logs/`，诊断截图在 `./screenshots/`。

## 📥 下载与安装

本分支的安装包和免安装包发布在 [SNamiris/ok-ap Releases](https://github.com/SNamiris/ok-ap/releases)。

首次安装推荐 **HTTP 更新版**。安装包自带 Python 和依赖，可在应用内增量更新。

| 地区 | 推荐安装包 | 更新来源 |
| --- | --- | --- |
| 中国大陆 | `ok-ap-win32-China-setup-*-http-update.exe` | GitHub |
| 其他地区 | `ok-ap-win32-Global-setup-*-http-update.exe` | GitHub |

选择免安装版时，下载对应地区的 `*-full-*.zip`，完整解压后运行
`ok-ap\ok-ap.exe` 或 `ok-ap\ok-ap.cmd`。免安装版支持应用内更新，也可在退出应用后
运行 `ok-ap\ok-ap-updater.cmd`。更新器会自动读取 `*-update.json`。

本分支的 Git 安装版也从 `SNamiris/ok-ap` 更新。已安装的上游版本会继续使用原更新源。
切换到本分支前请备份 `configs/` 和 `user_data/`，再将本分支的安装包或免安装包部署到新目录。

> 💡 **提示**：安装包首次运行若被 Windows Defender 拦截，点击「更多信息」并选择「仍要运行」即可。

## 🖥️ 运行环境

- 操作系统：Windows（x64）。
- 权限：**必须以管理员权限**启动终端 / PyCharm / VSCode（模拟键鼠输入需要）。
- 源码运行：**Python 3.12**（仅此版本），依赖用 [uv](https://docs.astral.sh/uv/) 管理。
- 在设置中可将 ok-ap 界面切换为简体中文、繁体中文、英语、日语或韩语。
- 游戏分辨率、画面滤镜、游戏语言等要求 —— **[待验证]**，尚未实机确认，确认后会补到这里。

<a id="run-from-source"></a>

## 🚀 从源码运行

依赖管理使用 [uv](https://docs.astral.sh/uv/)（需先安装 uv），且**仅支持 Python 3.12**。

```bash
# 创建虚拟环境并安装/更新依赖
uv sync

# 运行 Release 版本
uv run python main.py

# 运行 Debug 版本（输出更多识别信息，开发识别逻辑时用这个）
uv run python main_debug.py
```

使用本机客户端时，点击主页的「开始」或运行一项一次性任务，ok-ap 才会查找游戏窗口，必要时启动游戏。
游戏正常退出或闪退后，ok-ap 会停止截图和游戏操作，保留后台任务开关。手动重开游戏后仍需点击「开始」或运行任务。
中断和排队中的一次性任务不会自动续跑。

使用官方云游戏时，照常启动 ok-ap，点击左上角「游戏窗口」，在下拉列表选择「官方云游戏」。
默认使用 Microsoft Edge，也可在「设置 → 云游戏 → 浏览器路径」指定 Chromium 内核浏览器。
点击「开始」或运行任务时才打开专用浏览器。默认只自动继续已有串流。
若大厅显示「开始游戏」，请手动点击后重试。需要无人值守时，可在「设置 → 云游戏」开启「允许自动开启新串流」。
[云游戏接入与测试说明](cloud/README.md)

## 游戏画面 UID 遮挡（OLED）

在「设置 → 基本设置 → 模糊」中打开「启用模糊遮挡」（Enable Blur）。游戏窗口连接并取得画面后，前景遮罩会盖住左下角
UID；不需要打开调试框。可在同一处选择模糊算法和刷新间隔。关闭此项只影响屏幕遮罩，不会关闭保存截图时的
UID 黑框。

## ⌨️ 命令行参数

框架在 `ok/util/process.py` 中解析启动参数。以下命令运行第一项任务并在结束后退出。

```pwsh
# 启动后自动执行第 1 个任务，并在任务完成后退出程序
ok-ap.exe -t 1 -e
```

| 参数 | 说明 |
| --- | --- |
| `-t <任务>` | 接受任务名、类名或从 1 开始的序号。序号对应 `src/config.py` 中 `onetime_tasks` 的注册顺序。可用 `-t RunRouteTask` 或 `-t RunPatrolTask` 启动路线或巡游 |
| `-t 7` | 执行当前账号的家园终端「单轮制作」，包括已登记的锻造请求，不循环，也不附加随队制作 |
| `-e` | 任务执行完毕后自动退出程序。 |
| `-h` | 无头（headless）模式，不启动界面。**注意：这不是 `--help`。** |
| `--help` | 查看帮助。 |

## 🧪 开发与测试

```bash
# 执行 tests/ 下全部测试（PowerShell，逐文件调用 uv run）
./run_tests.ps1

# 或直接跑整个测试目录
uv run python -m unittest discover -s tests
```

## ❤️ 致谢

### 贡献者

<a href="https://github.com/longer-sausage/ok-ap/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=longer-sausage/ok-ap"
       alt="Contributors" />
</a>

### 特别感谢

- [AliceJump](https://github.com/AliceJump) —— 本仓库的工程骨架与通用能力层。
- [ok-oldking/ok-script](https://github.com/ok-oldking/ok-script) —— 所依赖的框架。

### 第三方

- [ok-oldking/OnnxOCR](https://github.com/ok-oldking/OnnxOCR)
- [zhiyiYo/PyQt-Fluent-Widgets](https://github.com/zhiyiYo/PyQt-Fluent-Widgets)

## 📄 许可证

本项目采用 [AGPL-3.0](LICENSE) 许可证。
