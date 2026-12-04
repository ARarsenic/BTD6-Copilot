# BTD6 Copilot

Guardian 是《Bloons TD 6》的 Windows 单人对局助手。它从游戏窗口观察出口附近的气球，发现漏球风险时提醒、降速或打开设置暂停。启用自动 SL 后，它会通过游戏菜单退出并继续当前地图的存档，回到这一回合重新布置。

内置地图包括猴子草甸（`monkey_meadow`，默认）、树桩（`tree_stump`）、水疗温泉（`spa_pits`）和 #Ouch（`ouch`）。四张地图均提供 16:9 和 16:10 标定，Guardian 启动后按游戏客户区比例选择配置。

## 启动常开模式

首次安装时，在 Windows 上使用 64 位 Python 3.11 或更高版本，在项目目录打开 PowerShell：

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

**窗口启动**：安装后双击项目目录中的 `Guardian.cmd`，或运行下面的命令。进入 BTD6 单人对局后，在窗口中选择已标定地图，点击「开始监测」。默认只观察并保存即时回放。勾选「自动降速与暂停」后，可以分别选择常开监测、自动 SL 和预警时切回前台。运行中可查看回合、生命、护盾、报警出口和距离，按 F8 保存后可点「打开最新回放」复盘。停止监测或关闭窗口时会等候正在写入的回放完成。

```powershell
& .\.venv\Scripts\python.exe -m btd6_copilot guardian-ui
```

使用 Anaconda 时，在项目目录打开 Anaconda Prompt，执行以下命令。以后只需激活 `btd6` 环境，再运行最后一行。双击启动脚本使用项目内的 `.venv`。

```bat
conda create -n btd6 python=3.11 pip tk -y
conda activate btd6
python -m pip install -r requirements.txt
python -m btd6_copilot guardian-ui
```

**命令行启动**：打开 BTD6，进入猴子草甸的单人对局，然后运行：

```powershell
& .\.venv\Scripts\python.exe -m btd6_copilot guardian --always-on --enable-input --auto-sl --focus-on-warning --instant-replay --out runs\instant
```

这条命令开启持续监测、自动保护和即时回放。读档后 Guardian 会继续监测，由你决定何时开始回合。如果希望自己决定何时读档，去掉 `--auto-sl` 即可保留自动降速、暂停和 F9 快速 SL。若只想观察和听提醒，可运行：

```powershell
& .\.venv\Scripts\python.exe -m btd6_copilot guardian --instant-replay --out runs\instant
```

## Guardian 如何判断风险

- **回合状态**由右下角控制键判断。待开回合时清空气球轨迹和队列记录，看到常速或加速按钮后立即恢复追踪。按钮看不清时，用地图引导箭头辅助判断。
- **出口追踪**结合地图地标、气球外观、沿路移动方向和距出口的距离判断危险。外层被击破后，内层气球即使刚在末段出现，也可以触发紧急判定。已加入铅气球、迷彩气球、陶瓷，以及 MOAB、BFB、ZOMG、DDT 和 BAD 的识别规则。
- **密集波次**会同时观察队首和队尾是否沿路推进，处理多个气球重叠、单个轮廓难以分开的情况。第 40、63、76、78、98 回合采用较宽的队列预警范围。确认回合数达到 100 且出口持续遮挡时，Guardian 会优先追踪 BAD，减少地刺和弹幕引起的误报。
- **生命和护盾**提供另一条保护路径。Guardian 会定位 HUD 图标，等位置稳定后再比较数值；生命或护盾下降可直接触发紧急暂停。只剩 1 条生命时，能否及时暂停主要取决于出口预警的提前量。

| 界面状态 | 启用输入后的行为 |
| --- | --- |
| `observing` | 持续观察出口。 |
| `warning` | 发出预警，检查速度按钮；确认正在加速时才点击降速。 |
| `urgent` | 点击设置齿轮暂停。启用自动 SL 且回合已识别时，确认暂停后进入存档恢复流程。 |
| `waiting` / `unknown` | 回合间或暂停菜单中等待；画面过期、出口遮挡或地标不足时报告识别状态。 |

启用 `--focus-on-warning` 后，后台出现预警或紧急风险时会请求将游戏切回前台。Windows 可能拒绝请求；实际点击需要游戏在前台且有新鲜画面。窗口最小化时，游戏也可能停止提供可用画面。

## 常开模式与快捷键

| 操作 | 用途 |
| --- | --- |
| **F9** | 常开模式下，游戏在前台时快速 SL。Guardian 核对回合、打开设置、返回主页，按页码选中当前配置的地图并点击底部绿色存档图标。恢复后核对地图地标和回合数。 |
| **F8** | 将最近约 20 秒的即时回放保存到磁盘，适合留下漏报或误报现场。需要 `--instant-replay`。 |
| **F12** 或 **Ctrl+C** | 停止 Guardian。 |

游戏在前台且键鼠连续空闲 **5 秒**时，常开模式会检查两侧的猴子升级面板。连续两帧定位到同一关闭按钮后自动收起，腾出被遮挡的路线和 HUD。可用 `--panel-idle-seconds 10` 将等待时间改为 10 秒。

## 查看即时回放

即时回放在内存中滚动保留最近约 20 秒的画面，并限制图像缓存大小。按 F8、确认暂停或 SL 流程结束时，相关片段会写入 `runs\instant` 下以时间命名的子目录，包含游戏画面、轨迹标注和记录判定及输入结果的 `events.jsonl`。

在项目目录运行以下命令打开最新完成的片段。回放中用 **A / D** 逐帧查看，**空格**播放或暂停，**Q** 退出。

```powershell
$clip = Get-ChildItem .\runs\instant -Directory | Where-Object Name -NotLike '*.partial' | Sort-Object Name -Descending | Select-Object -First 1
if ($clip) { & .\.venv\Scripts\python.exe -m btd6_copilot replay $clip.FullName }
```

回放保存在 `runs/instant/`，可按日期清理。地图运行所需的参考图保存在 `maps/`。

用上面的 `$clip` 可以将同一段回放导出为 MP4，默认带 Guardian 轨迹和判定标注，文件与片段文件夹同名、并排保存。也可以指定输出路径，加 `--raw` 导出无标注的游戏画面。

```powershell
& .\.venv\Scripts\python.exe -m btd6_copilot replay $clip.FullName --export
& .\.venv\Scripts\python.exe -m btd6_copilot replay $clip.FullName --export ".\runs\round63-raw.mp4" --raw
```

## 标定一张新地图

在 PowerShell 中运行标定工具，例如给树桩建立观测配置：

```powershell
& .\.venv\Scripts\python.exe -m btd6_copilot map-editor --map tree_stump
```

1. 选择一张干净的游戏客户区截图，包含完整 HUD、出口和地图，尽量在放塔前截取。再选择同地图、同比例、有回合间引导箭头的截图；取消第二个选择可以跳过箭头标定。
2. 在「出口路线」中沿气球前进方向依次点出出口前的转弯，最后一点放在气球离开地图的位置。拖动已有点可以修正位置。青色带显示监测范围，橙色线显示紧急段。多出口地图用「添加路线」逐个标出口；下拉框可切换出口，每条路线分别调整监测半宽和紧急段长度。「删除路线」可撤销。旧地图打开时，原有路线显示为出口 1。
3. 在「地图地标」中拖框选取至少两处相距 155 个参考像素以上的固定细节。尽量分布在不同位置，避开常放塔或容易被特效遮住的地方。在「设置齿轮」中核对预填的紫框，需要时紧贴齿轮重新框选。
4. 如果提供了箭头截图，切换到「引导箭头」，紧贴箭头拖一个框，再切换到「箭头搜索区」，为刚才的箭头框出移动范围。可重复添加其他箭头。`Ctrl+Z` 撤销上一步。
5. 点击「保存配置」。程序会用两张图检查地标对齐和箭头匹配。再次打开相同地图和比例的底图可以继续修改。新增另一个比例时会投影已有路线供调整，地标和箭头按新截图标定。

每张地图有独立目录。例如 `maps/tree_stump/16x9.json` 和 `16x10.json` 分别保存两种比例的路线、地标、齿轮、箭头和危险范围，参考图与配置放在一起，按“地图名_比例_用途”命名，例如 `tree_stump_16x10_clean.png`（底图）和 `tree_stump_16x10_guide.png`（引导箭头）。保存时复用相同图片；更换截图后使用 `_v2`、`_v3` 等后缀，待新配置保存成功再切换引用。地图列表集中在 `maps/btd6_maps_by_difficulty.json`。气球识别、HUD 和升级面板模板由所有地图共用。

标定完即可观察新地图。用 `--map` 指定地图文件夹名，Guardian 会按客户区比例选择该地图已有的标定。省略地图参数时默认使用猴子草甸，也可以继续用 `--config` 指定配置文件。

```powershell
& .\.venv\Scripts\python.exe -m btd6_copilot guardian --map tree_stump --instant-replay --out runs\instant
```

Guardian 每帧检查所有已标定出口，并按最高风险执行一次保护动作。多路线回放中的 E1、E2 对应标定器的出口编号，距离以标定画布上的沿路像素计。已标定地图可开启输入保护和常开监测。F9 和自动读档按地图目录名匹配地图清单，每个难度从新的一页开始，每页六格。Guardian 核对页码圆点和目标格的存档徽标；配置了卡片模板时也会核对图案。目录名与清单名称不对应时，可在地图目录的 `sl.json` 中设置 `name`，可选的 `card` 指向模板图片。树桩 16:10 的微调路线已并入主配置，启动命令如下：

```powershell
& .\.venv\Scripts\python.exe -m btd6_copilot guardian --map tree_stump --enable-input --always-on --auto-sl --focus-on-warning --instant-replay --out runs\instant
```

## 项目目录

| 目录 | 内容 |
| --- | --- |
| `btd6_copilot/guardian/` | 观测与风险判定、运行循环、前台保护和 SL 菜单操作 |
| `btd6_copilot/vision/` | 气球外观、生命与护盾、升级面板、地标及道路可见度识别 |
| `btd6_copilot/win32/` | Windows 窗口定位、画面捕获和键鼠输入 |
| `btd6_copilot/recording/` | 采样、日志、即时回放、回放查看与报告 |
| `btd6_copilot/calibration/` | 地图可视化标定工具 |
| `btd6_copilot/assets/` | 跨地图的识别模板，按气球（`bloons/`）和游戏界面（`hud/`）分类 |
| `bloons/` | 用于小气球外观分类的原始透明图片 |
| `maps/` | 地图目录表，以及每张地图的配置、底图和专属素材 |
| `runs/` | 本地运行产生的日志、截图与回放 |
