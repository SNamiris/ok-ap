# 截图状态循环

游戏可以丢掉任意一次输入，系统报告发送成功也可能看不到变化。
任务由当前画面决定下一步。
所有带超时的游戏轮询都走 `BaseGameTask.loop`，每帧检测可以直接使用模板、OCR、按钮、颜色、位置或文末的识别器。

## 页面切换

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

`_panel_ready` 和 `_on_source_page` 代表该业务的两个画面判据。
对快捷键可用同样的结构，在确认原页面后调用 `self.send_key`。
每次迭代将同一张 `frame` 传给本轮所有判据。
目标和原按钮同时可见时优先处理目标。
弹窗遮挡时只处理弹窗，下一轮重新定位下层控件。

`self.loop` 默认自动取帧、按活跃时间超时并检查队列取消。
可设置 `raise_if_time_out=False`，在循环结束后抛出具体业务异常。
选择 `yield_frame=False` 时，由内层循环负责取帧，或仅用于与画面无关的计时。
`sleep` 和冷却时间只用于限制输入速率。

### 回到主界面时的 Esc

[`ensure_main()`](../../src/core/base_game_task.py) 优先沿页面图返回，或在当前帧确认关闭按钮、右上角四瓣叉后返回。
没有明确出口时，只有连续 3 秒未识别页面才允许试按一次 Esc。空帧、加载、黑屏、淡出、
战斗信号、疑似大世界画面和未核实的确认弹窗都会清零这 3 秒的计时。归位期间不会仅凭确认勾点击弹窗。

试按后立即重新取帧。即使输入被吞、画面不变或队列换成员，也不会再次试按。
明确的关闭入口仍可根据新帧重试。确认回到主界面或重新启动任务、队列后才能再次试按。
`esc=False` 禁用未登记页面的返回操作。普通 `ui_goto()` 不会试按 Esc。

## 不同输入如何补发

| 场景 | 新帧上需要核对的事实 |
| --- | --- |
| 登录、返回、传送 | 原页面入口仍可辨认才补发。进入加载后停止向旧页面输入，继续核验目的地。 |
| 复选框、骑乘、锁定 | 当前状态明确与目标相反才切换。未知状态不切换。 |
| 数字输入、数量增减 | 读回字段，核对目标数量、上下限和材料。重新填写前恢复到可替换整个字段的状态。 |
| 滚轮、拖拽、移动 | 比较同一列表的画面或位置变化。丢一次滚轮不能判定已到底。长按在取消、失焦、超时或异常时仍须松开。 |
| 限时按键、连击 | 重新识别时机和可用性。只在有效窗口内补发，避免补按上一轮的按键。 |
| 购买、提交、生产 | 先核对对象和消耗，按业务要求只记一次待核对。原提交条件仍完整成立时才节流补发。数量、槽位或页面已变化就停止补发。结果不明时保留现场，禁止重新提交整个批次。 |

## 验证

用截图序列或测试替身让前几次输入被吞，穿插空帧、加载和不同页面。
检查每次输入都来自对应新帧，抵达目标后没有多余操作。
测试还应覆盖开始时目标已达、原页面一直不变、一次提交发生延迟、按下期间取消等情形。
可参考 `tests/test_account_login.py`、`tests/test_routes.py` 和 `tests/test_detectors.py`。

## 单帧识别器

### `Hit`：统一命中表示

四类识别源原始返回值各不相同（`Box | None` / `list[Box]` / …），统一归一成 `Hit`：

```python
@dataclass
class Hit:
    box: Box  # 可直接 click() 的目标框（唯一必需字段）
    confidence: float = 1.0
    source: str = ""  # 识别源标识，见 SOURCE_* 常量
    text: str = ""  # OCR 命中文本；非 OCR 源为空串
    raw: object = None  # 原始结果对象，见下
    metrics: dict = field(default_factory=dict)
```

| 字段 | 说明 |
|---|---|
| `box` | 唯一必需。帧坐标，可直接 `click()` / `draw_boxes()` |
| `confidence` | 0~1；未知时 1.0 |
| `source` | `SOURCE_TEMPLATE` / `SOURCE_YOLO` / `SOURCE_OCR` / `SOURCE_BUTTON` / `SOURCE_PREDICATE`；取反判据为原判据名 |
| `text` | OCR 命中的文字，可直接用于日志或分支判断 |
| `raw` | 原始结果：OCR 是 `list[Box]`，模板/按钮是 `Box`。**需要识别器特有字段时从这里取**，避免归一化时丢信息 |
| `metrics` | 预留的指标字典 |

`Hit.__bool__` 恒为 `True` —— 未命中时 `detect()` 返回的是 `None`，不是空 Hit。
所以 `if hit:` 是可靠的。

```python
detector = self._resolve_detector(TemplateDetector(FeatureList.main_ui))
if hit := detector.detect(frame):
    self.log_debug(f"主界面标志位于 {hit.box}")
```

### 五个适配器（含全部参数）

#### `TemplateDetector` —— 模板匹配

包装 `find_feature` / `find_one`。

```python
TemplateDetector(
    feature,  # 必填。FeatureList 成员或字符串
    box=None,  # 搜索区域。None 时沿用 coco 标注位置 ±variance
    horizontal_variance=0.0,
    vertical_variance=0.0,
    threshold=0,  # 匹配阈值；0 = 框架默认
    target_height=0,  # 目标缩放高度；0 = 不缩放
    mask_function=None,  # 掩膜函数，如 make_hsv_isolator(...)
    use_gray_scale=False,
    canny_lower=0,
    canny_higher=0,
    name=None,  # 判据名；缺省用特征名
    use_find_one=False,  # True 走 find_one，False 走 find_feature
)
```

⚠️ **`box` 的默认行为是陷阱**：`find_feature` 不传 box 时只搜 coco 标注位置 ± variance
（`DEFAULT_VARIANCE = 0.05`）。**会移动的图标必须显式传 `box`**，否则永远搜不到。

⚠️ **`horizontal_variance` / `vertical_variance` 只在使用 `find_feature` 时生效**：
传 0 会在调用处被替换为 `DEFAULT_VARIANCE`（`0.05`），即「用默认方差」而不是「零方差」；
走 `use_find_one=True` 时两个参数原样透传（0 就是 0）。

`use_find_one` 的选择：

| | `find_feature`（默认） | `find_one` |
|---|---|---|
| 特征列表 | ❌ 不支持 | ✅ 任一命中即可 |
| 帧缓存 | ✅ 支持 `Frame` 对象 | — |

#### `YoloDetector` —— YOLO 检测

包装 `yolo_detect`。

```python
YoloDetector(
    name,  # 必填。目标名或名称列表
    box=None,  # 裁剪区域；同时作为 pick="center" 的中心基准
    conf=0.7,  # 置信度阈值
    model_key=None,  # 指定模型键；None 时由框架按首个 name 解析
    pick=PICK_MAX_CONF,  # 多候选选择策略
    task_name=None,  # 判据名；缺省由 name 推导（多个用 _ 连接）
)
```

`pick` 策略（`PICK_*` 常量）：

| 常量 | 值 | 语义 |
|---|---|---|
| `PICK_MAX_CONF` | `max_conf` | **默认**。置信度最高 |
| `PICK_FIRST` | `first` | 框架返回顺序的第一个（`yolo_detect` 按 conf 降序，故接近 max_conf） |
| `PICK_CENTER` | `center` | 离搜索区域中心最近；无 box 时退化到画面中心 |
| `PICK_LEFTMOST` | `leftmost` | 最左（`min(b.x)`） |
| `PICK_TOPMOST` | `topmost` | 最上（`min(b.y)`） |

非法 `pick` 在**构造时**即抛 `ValueError`，不会静默取错候选。

#### `OcrDetector` —— OCR 文本匹配

包装 `ocr`。

```python
OcrDetector(
    match,  # 必填。文本 / 列表 / 正则 / 正则列表
    box=None,  # 识别区域；与 x/y/to_x/to_y 二选一
    x=0,
    y=0,
    to_x=1,
    to_y=1,  # 相对区域坐标
    threshold=0,  # OCR 置信度；0 = 框架默认
    lib="default",  # OCR 引擎名
    target_height=0,  # 识别前缩放高度
    pick=PICK_FIRST,  # 多候选选择策略
    name=None,  # 判据名；缺省用 match 的可读形式
)
```

⚠️ **OCR 的 `pick` 默认是 `PICK_FIRST`，与 YOLO 的 `PICK_MAX_CONF` 不同**。
原因是 `ocr()` 返回的是**按 y 排序**的列表（`ok/task/task.py:818`），
所以 `first` 实际含义是「最上面那个」。这个差异是刻意的。

`pick` 支持的策略与 YOLO 相同（`first` / `max_conf` / `center` / `leftmost` / `topmost`）。

`box` 与相对坐标等价，后者更短：

```python
OcrDetector("确认", box=self.box_of_screen(0.55, 0.58, 0.68, 0.66))
OcrDetector("确认", x=0.55, y=0.58, to_x=0.68, to_y=0.66)  # 等价
```

命中时 `Hit.text` 带出识别到的文字：

```python
detector = self._resolve_detector(OcrDetector("确认", box=area))
if hit := detector.detect(frame):
    self.log_info(f"识别到「{hit.text}」")
```

⚠️ **`ocr()` 内部自带调试框**（`emit_draw_box("ocr"+name, ...)`），
使用 OCR 判据时无需重复绘制。

#### `ButtonDetectorAdapter` —— 固定 Box 按钮检测

包装 `find_button`（中央文本带，无 OCR）。

```python
ButtonDetectorAdapter(
    box,  # 必填。按钮区域，必须贴合按钮
    thresholds=None,  # ButtonThresholds 完整阈值
    text_hsv=None,  # 文字颜色区间
    backdrop_hsv=None,  # 底色区间；传入即默认开启底色校验
    require_backdrop=None,  # 显式指定是否校验底色
    name="button",
)
```

⚠️ **`box` 必须贴合按钮**——Box 远大于按钮时文本带相对过薄，会被形状判定拒绝。

用法见 `development.md` 的「固定 Box 按钮检测」一节（含 `ButtonThresholds` 预设）。

#### `PredicateDetector` —— 任意判据兜底

把一段自有逻辑包成判据。

```python
PredicateDetector(
    predicate,  # 必填。frame -> Box | Hit | bool | None
    box=None,  # predicate 只返回布尔时，用它提供点击目标
    name="predicate",
    source=SOURCE_PREDICATE,
)
```

调用方的返回值决定行为：

| predicate 返回 | 结果 |
|---|---|
| `Hit` | 原样返回 |
| `Box` | 包成 Hit |
| `True`（且给了 `box`） | 用 `box` 造 Hit |
| `True`（未给 `box`） | **返回 None** —— 没有可点的坐标 |
| `False` / `None` | 返回 None |

这也是写「条带还在不在」这类**自定义判定**的入口：

```python
PredicateDetector(
    lambda frame: not self._band_present(frame, band),
    box=band,
    name=f"band_gone_y{band.y}",
)
```

### 三个组合器

| 组合器 | 签名 | 语义 |
|---|---|---|
| `MultiBoxDetector` | `(detectors, name=None)` | 按序取**首个命中**。`detectors` 为空抛 `ValueError` |
| `FirstHitDetector` | 同上 | `MultiBoxDetector` 的语义别名（多个不同目标的优先级选择时更可读） |
| `InvertedDetector` | `(detector, box=None, name=None)` | 取反：原判据**未**命中即为命中 |
| `BlindPointDetector` | `(x, y, name="blind_point")` | 恒命中，返回指定坐标 |

`BlindPointDetector` 只提供坐标。必须另外在同一帧确认来源页面和可操作状态，不能用它证明目标存在。

**`MultiBoxDetector` 可混用不同识别源**，按列表顺序回退，第一个命中即返回：

```python
MultiBoxDetector(
    [
        TemplateDetector(FeatureList.treasure_icon),  # 先试模板
        YoloDetector("chest", box=roi, conf=0.7),  # 再试 YOLO
        OcrDetector("开启", box=text_area),  # 最后试 OCR
    ],
    name="entry",
)
```

⚠️ **`InvertedDetector` 必须显式给 `box`**——点击目标无法从取反判据推出。
未给 `box` 时**永不命中**（返回 `None`）。

⚠️ 取反命中时 `Hit.source` 是**原判据名**（如 `not_band_gone`），
因为 `source` 只在 `Hit` 上、detector 本身不持有它。

`FirstHitDetector` 与 `MultiBoxDetector` 行为完全相同，选哪个只看可读性：

- 判据是「同一目标的多个区域」→ `MultiBoxDetector`
- 判据是「多个不同目标的优先级选择」→ `FirstHitDetector`

### 宿主绑定

在进入循环前用 `self._resolve_detector(detector)` 绑定宿主，它会递归绑定组合器中的判据。
循环内调用 `detector.detect(frame)` 获取这一帧的命中。
自定义判据遵守 `detect(frame) -> Hit | None` 协议。
`detect_with_scroll` 自动绑定判据，调用方通过 `visible` 核验列表仍在当前页面。
