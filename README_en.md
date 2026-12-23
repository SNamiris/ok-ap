<div align="center">

  <img src="icons/icon.png" alt="ok-ap logo" width="160" />

  <h1>ok-ap</h1>

  <p>QQ Group 1121173471</p>

  <p>
    An image-recognition automation tool for Azur Promilia, built with <a href="https://ok-script.com/">ok-script</a>.
    <br />
    面向《蓝色星原：旅谣》（Azur Promilia）的图像识别游戏自动化工具。
  </p>

  <p>
    <img src="https://img.shields.io/badge/platform-Windows-blue" alt="Platform" />
    <img src="https://img.shields.io/badge/python-3.12-skyblue" alt="Python version" />
    <img src="https://img.shields.io/badge/ok--script-3.0.27-orange" alt="ok-script version" />
    <img src="https://img.shields.io/badge/license-AGPL--3.0-green" alt="License" />
  </p>

  <p>
    <b>English</b> | <a href="README.md">简体中文</a>
  </p>

</div>

## ⚠️ Disclaimer

This software is an open-source, free external companion tool, intended
**only for personal learning and technical exchange**. It interacts with the
game by simulating ordinary user-interface input, in order to simplify
repetitive operations. It does **not read game memory, does not modify game
files, does not inject into any process, and does not alter any game data**.

- **Purpose**: to reduce repetitive operations only.
  It is not intended to break game balance, nor to provide any unfair advantage.
- **At your own risk**: you should fully understand and voluntarily accept
  all consequences of using this tool, including but not limited to account
  warnings, removal of in-game rewards, or bans.
- **Liability**: any problem or consequence arising from the use of this
  software is unrelated to this project and its contributors.
- **Non-commercial**: do not use this software for boosting services, resale, or
  any other commercial or for-profit purpose.

## 🎮 What is this

`ok-ap` is an ok-script automation project for **Azur Promilia**. ok-script
is a game automation framework built around “screenshot → image recognition →
simulated keyboard and mouse input”. On top of it, `ok-ap` provides the
application configuration, tasks, and game-specific implementation that this
particular game requires.

### Character management and user data

With the party portraits visible in the game, open **Character Management**
and select **Capture**. Choose **Edit** on a slot, select a character with a
dedicated class, and save. Unrecognized portraits use the base class
(`BaseChar`). Select **Default** to restore that binding. Multiple portraits
can share one character across UI languages and party positions. To back up
character templates, keep the PNG files and `bindings.json` together in
`./user_data/char/`.

Stand near an unlocked teleport and create a **Shiny hunt** or **Gathering**
route in **Route manager**. At the teleport or the previous endpoint, select
**Record next segment**. Walk or fly to the next point, stop, and select
**Finish and save**. Your character’s position becomes the endpoint.
Recording and replay work without map tracking. You can re-record or replay
individual segments. Select **Run route** to run the selected route once.

For **Gathering**, save each stop close enough to see the F prompt. During a
run, the character dismounts and presses F to chop trees, mine, pick up items,
or collect eggs. The route waits for the prompt to stay gone before moving on.
It skips combat and shiny checks.

To queue routes, open the **Run route** on-demand task, select
the first route, then click **Add** for each additional entry.
The queue runs once in order by default. Enable **Repeat queue** to return
to the first route after the last one finishes. **Minimum cycle time (ms)**
is measured from the start of the first route. To transfer a route, copy its
folder under `user_data/route/` to the same location in the other installation.

**Super Queue** runs individual tasks and preset groups through the same scheduler
as the route, patrol and daily shortcuts. A group runs once per turn.
Only an individual task can run between steps of a group. Other groups can run
while the first group waits for its next cycle. **Test one loop** skips scheduled
work and automatic crafting. Purchases and orders in the test still take effect.

In **Daily Routine**, you can enable **Auto hatch**, **Automatic production** and
**Homestead orders** separately. When enabled, **Home Daily** runs last. It collects
products from buildings and the ranch, then optionally refills seed storage from
your backpack. Enable **Buy seeds** and turn on **Automatically add seeds** in
**Home Daily** to use newly purchased seeds in the same run.

**On first launch after this update, the app backs up the old account file and
resets the seven tasks in [account settings](docs/dev/account_batch_refactor.md#账号任务设置)
to their built-in defaults.** Review each account's daily steps before running
them. These tasks use local settings until the app verifies an account.

A confirmed shiny stops automation by default. You can instead block tasks
that could kill it across the current account or just on the affected map.
Other tasks can then move your character. Clear the protection manually after
handling the encounter. [Queue guide in Chinese](docs/index.md#超级队列)

In **Home Terminal**, place a fixed order for extra items or set a stock
target and minimum order size under **Requests**. Choose **MAX** to make
as much as the available ingredients and free slots allow. Both types of
stock rule use ingredients on hand. A fixed order can also schedule
crafting for missing ingredients. To scan your backpack without starting
production, click **Update inventory** in Home Terminal.

Use **Equipment** to place an order for a number of **forging attempts**.
Each confirmed start counts, regardless of the drop. For example, an order
for six attempts can start four now and two after the first batch is collected.
There is no equipment inventory scan. Older orders for a target number of
drops stay on hold until you enter an attempt count.

In **Crafting details**, run one round to check enabled rules and pending
orders, start available batches and return without waiting for them to finish.
By default each round collects crafted items and ranch products, then scans
the regular backpack. Turn this off per account in **Crafting details** to
use only on-site readings and skip repeat visits.
When a start cannot be confirmed after repeated checks, that product is put on hold.
Other products can proceed. Review each held batch manually in **Crafting details**.
The **Repeat crafting** group schedules another round only when more work
can be done. It is available in Super Queue under preset groups.
Place fixed orders outside the loop.
You can add a single round to Super Queue or enable **Automatic production**
on routes and daily tasks. New queues enable **Craft with queue** by default.
It runs one round at a time and never schedules a return visit.
**All these options can start pending forging orders.**
[Home Terminal guide in Chinese](docs/index.md#家园终端)

Built-in routes and patrols need no Python files. Switch between shiny hunting
and gathering in **Route manager** without changing the recording. Set flight
speeds and switching intervals in `patrol.json`. For custom behavior, add a
trusted `meta.py` to that route or patrol folder. Recording, replaying and
running a custom route load its Python code.

Open **Combat plan** to select the plan for Auto Combat, Commission Daily and
Shiny hunt. The page lists required characters and flags missing portraits.
The default plan is built in. Each custom plan has its own folder under
`user_data/combat/`. Viewing a selected plan runs its Python code, so
choose only trusted plans.

Open **Workshop** or the
[Workshop website](https://ok-ap-workshop.longersausage.com) to share routes,
patrols and combat plans. Search by share code and install public works without
signing in. Use GitHub to publish or interact. Data-only routes and patrols
can run after validation. For packages with Python code, open **Manage
installed → Review and trust** and review each version before approving it.
[Workshop guide in Chinese](docs/workshop.md)

`./user_data/` holds character templates, combat plans, routes, patrols, saved
queues, shiny protection, Workshop installations, per-account task settings and reports.
ok-script stores local task and UI settings in `configs/`, logs in `logs/`, and
diagnostic screenshots in `screenshots/` at the installation root.

## 📥 Download & Install

This fork publishes its installers and portable archives on
[SNamiris/ok-ap Releases](https://github.com/SNamiris/ok-ap/releases).

For a new installation, use the **HTTP installer**. It includes Python and
dependencies and supports incremental updates in the app.

| Region | Recommended installer | Update sources |
| --- | --- | --- |
| Mainland China | `ok-ap-win32-China-setup-*-http-update.exe` | GitHub |
| Other regions | `ok-ap-win32-Global-setup-*-http-update.exe` | GitHub |

For a portable copy, extract the entire `*-full-*.zip` for your region.
Run `ok-ap\ok-ap.exe` or `ok-ap\ok-ap.cmd`. The portable version supports
in-app updates. You can also close the app and run
`ok-ap\ok-ap-updater.cmd`. The updater fetches `*-update.json` automatically.

The Git installers for both regions also update from `SNamiris/ok-ap`.
Existing upstream installations keep their original update source. To switch,
back up `configs/` and `user_data/`, then install this fork or extract its ZIP
into a new folder.

> 💡 **Note**: Windows Defender may block the installer on first run — click
> "More info" and select "Run anyway".

## 🖥️ Requirements

- OS: Windows (x64).
- Privileges: start your terminal / PyCharm / VSCode **as Administrator**
  (required for simulated keyboard and mouse input).
- Running from source: **Python 3.12** (this version only).
  Dependencies are managed with [uv](https://docs.astral.sh/uv/).
- In Settings, you can switch the ok-ap interface to Simplified Chinese,
  Traditional Chinese, English, Japanese or Korean.
- Game resolution, in-game filters and game language — **[unverified]**, not yet
  confirmed on a real client; this section will be filled in once confirmed.

<a id="run-from-source"></a>

## 🚀 Run from Source

Dependencies are managed with [uv](https://docs.astral.sh/uv/)
(install uv first), and **only Python 3.12 is supported**.

<!-- rumdl-disable MD013 -->

```bash
# Create the virtual environment and install / update dependencies
uv sync

# Run the Release build
uv run python main.py

# Run the Debug build (more recognition output — use this while developing recognition logic)
uv run python main_debug.py
```

<!-- rumdl-enable MD013 -->

For the local client, click **Start** or run a one-time task to connect to the game
or launch it if needed. When the game closes or crashes, ok-ap stops capturing frames
and sending input. It keeps your trigger settings and clears interrupted and queued
one-time tasks. If you reopen the game yourself, click **Start** or run a task
to reconnect.

For cloud play on Windows x64, open **Game window** at the top left, then select
**Official Cloud Game**. The default browser is Microsoft Edge. To use another
Chromium-based browser, select it under **Settings → Cloud Gaming → Browser Executable**.
The dedicated browser opens when you click **Start** or run a task. Sign in there if prompted.
By default, ok-ap can resume an existing stream. To start a new one, click **Start Game**
in the lobby and retry the task. You can opt in to **Allow new streams to start automatically**
under **Settings → Cloud Gaming**. Scheduled starts and reconnections may then use cloud gaming time.
[Cloud setup and diagnostics (Chinese)](cloud/README.md)

## ⌨️ Command-line Arguments

The framework parses arguments in `ok/util/process.py`.
This example runs the first task and exits.

```pwsh
# Start, automatically run task #1, and exit when it finishes
ok-ap.exe -t 1 -e
```

| Argument | Description |
| --- | --- |
| `-t <task>` | Use a task name, a class name such as `RunRouteTask` or `RunPatrolTask`, or a 1-based index in `onetime_tasks` in `src/config.py`. |
| `-t 7` | Run one crafting round for the current account, including pending forging orders, with no repeat or automatic follow-up. |
| `-e` | Exit automatically after the task finishes. |
| `-h` | Headless mode, no UI is started. **Note: this is not `--help`.** |
| `--help` | Show help. |

## 🧪 Development & Tests

```bash
# Run every test under tests/ (PowerShell, invokes uv run per file)
./run_tests.ps1

# Or run the whole test directory directly
uv run python -m unittest discover -s tests
```

## ❤️ Acknowledgements

### Contributors

<a href="https://github.com/longer-sausage/ok-ap/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=longer-sausage/ok-ap"
       alt="Contributors" />
</a>

### Special thanks

- [AliceJump](https://github.com/AliceJump) — the application skeleton and the
  general-purpose capability layer.
- [ok-oldking/ok-script](https://github.com/ok-oldking/ok-script)
  — the framework this project depends on.

### Third-party

- [ok-oldking/OnnxOCR](https://github.com/ok-oldking/OnnxOCR)
- [zhiyiYo/PyQt-Fluent-Widgets](https://github.com/zhiyiYo/PyQt-Fluent-Widgets)

## 📄 License

This project is licensed under [AGPL-3.0](LICENSE).
