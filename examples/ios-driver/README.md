# iOS 17.4+ 免越狱、免 WDA 无线极速自动化控制 (`ios-driver`)

基于苹果 **iOS 17.4+ `CoreDeviceProxy` 无线隧道 + `Universal HID Service` 硬件级触控注入 + `DVT Screenshot` 进程外截屏** 实现的 macOS 极速控制方案。

* **手机零安装**：不需要安装 `WebDriverAgent (WDA)` 或任何宿主 App，无证书掉签烦恼，第三方 App 无法通过进程或无障碍接口检测到自动化痕迹。
* **日常免插线**：首次插线配对并挂载 DDI 镜像后，只要 Mac 与 iPhone 处于同一 Wi-Fi 下即可完全无线控制（Mac 重启不影响）。
* **毫秒级响应**：通过 [`ios_ctl.py`](./ios_ctl.py) 在后台维护常驻的 `UserspaceRsdTunnel` 与已通过 `dtuhidd` 媒体流鉴权的 `touch_session` 通道，将单次无线截屏耗时从 `~5000ms` 压缩至 **`~250ms`**，单次点击耗时从 `~3000ms` 压缩至 **`~55ms`**。

---

## 一、 新电脑（macOS）从零安装指南

### 1. 环境要求
* **电脑**：macOS（Apple Silicon 或 Intel）
* **手机**：iPhone（系统版本 **iOS 17.4 及以上**，含 iOS 18 / iOS 26 / iOS 27+）
* **网络**：Mac 与 iPhone 连接在**同一个局域网 Wi-Fi** 下

### 2. 克隆本地定制版 `pymobiledevice3` 源码并安装虚拟环境

我们使用自己 Fork 并优化过投屏防断流与网页端锁屏解锁面板的仓库（`git@github.com:ymqy/pymobiledevice3.git`），克隆到 `~/dev/my/pymobiledevice3` 并以可编辑模式（`-e`）安装：

```bash
# 1. 如果尚未安装 uv，先通过 Homebrew 安装
brew install uv

# 2. 克隆自己 Fork 的 pymobiledevice3 源码到 ~/dev/my/pymobiledevice3
mkdir -p ~/dev/my
cd ~/dev/my
git clone git@github.com:ymqy/pymobiledevice3.git
cd pymobiledevice3
git remote add upstream https://github.com/doronz88/pymobiledevice3.git

# 3. 创建 Python 3.12 虚拟环境并以 Editable 模式安装源码（修改源码即刻生效）
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e .
```

> **注意**：[`ios_ctl.py`](./ios_ctl.py) 启动后台守护进程时会自动优先查找仓库内的 `.venv/bin/python`（也可直接通过 `.venv/bin/python examples/ios-driver/ios_ctl.py ...` 调用）。

---

## 二、 手机首次配对流程（或手机重启后恢复流程）

### 第一阶段：首次插线开启无线与开发者模式

1. 用数据线将 iPhone 连接到 Mac，解锁手机屏幕。
2. 手机弹出 **「要信任此电脑吗？」** 时，点击 **「信任」** 并输入手机锁屏密码。
3. 在 Mac 终端直接执行 [`ios_ctl.py setup`](./ios_ctl.py)：

```bash
examples/ios-driver/ios_ctl.py setup
```

4. **在手机上手动开启开发者模式**（仅首次需要；苹果安全限制：设置了锁屏密码的手机必须手动拨动开关）：
   * 打开手机 **「设置」 $\rightarrow$ 「隐私与安全性」**
   * 滑到最底部，点进 **「开发者模式」**，打开开关并根据提示点击 **「重新启动」**
   * 手机重启亮屏后解锁，屏幕会弹出确认框，点击 **「开启」** 并输入锁屏密码。

### 第二阶段：挂载开发者磁盘镜像（DDI / Cryptex1）

手机开启开发者模式并保持亮屏状态下（数据线仍插着），再次执行：

```bash
# 一键完成 Wi-Fi 开启检查 + 自动向苹果服务器申请签名并挂载 DDI 镜像
examples/ios-driver/ios_ctl.py setup
```

看到 `DeveloperDiskImage mounted successfully` 且输出设备列表中出现 `"ConnectionType": "Network"` 时，**即可拔掉数据线**！

> 💡 **什么时候需要重新插一次线？**
> * **Mac 重启、终端关闭、守护进程重启**：**不需要**重新插线！后台会自动通过 Wi-Fi 重新握手。
> * **iPhone 关机重启、手动关闭了开发者模式、或修改了手机锁屏密码**：因为挂载在手机内存（RAM）中的 DDI 镜像会在手机重启后卸载，此时需插上数据线执行一次 `examples/ios-driver/ios_ctl.py setup`（约 10 秒），挂载完成后即可再次拔掉数据线。

---

## 三、 `ios_ctl.py` 极速控制命令手册

脚本首次执行任何控制指令时，会自动在后台启动常驻守护进程（Unix Socket: `/tmp/ios_ctl.sock`，日志: `/tmp/ios_ctl.log`）。

### 1. 基础状态与守护进程管理

```bash
# 查看当前连接的设备 UDID、系统版本、屏幕分辨率
examples/ios-driver/ios_ctl.py status

# 停止后台常驻守护进程（例如需要切换设备或重置连接时）
examples/ios-driver/ios_ctl.py stop
```

### 2. 极速无线截屏 (`screenshot`)

```bash
# 截取原始分辨率 PNG (如 1179x2556)
examples/ios-driver/ios_ctl.py screenshot /tmp/ios_screen.png

# 推荐 AI Agent 使用：缩放 0.5 倍并保存为 JPG（耗时 ~250ms，体积仅 ~50KB，大幅加快视觉模型识别速度）
examples/ios-driver/ios_ctl.py screenshot /tmp/ios_screen.jpg --scale 0.5
```

### 3. 触控点击 (`tap`) 与滑动 (`swipe`)

> **坐标系自适应说明**：
> `tap` 和 `swipe` 的坐标参数**直接传入你最近一次 `screenshot` 图片上的像素坐标 `(x, y)` 即可**！
> 例如你刚用 `--scale 0.5` 截了一张 `590 x 1278` 的图，看到按钮在图片的 `(295, 600)` 像素处，直接传 `tap 295 600`，守护进程会自动按最近一次截图的尺寸将其线性映射到 iOS 底层的 `0..65535` HID 硬件坐标系。此外也支持直接传 `0.0 ~ 1.0` 的百分比小数（如 `tap 0.5 0.5` 点击屏幕正中央）。

```bash
# 点击坐标 (x, y)
examples/ios-driver/ios_ctl.py tap 295 600

# 长按坐标 1.0 秒
examples/ios-driver/ios_ctl.py tap 295 600 --hold 1.0

# 滑动屏幕：从 (x1, y1) 滑到 (x2, y2)，耗时 0.35 秒（例如手指往上滑翻页）
examples/ios-driver/ios_ctl.py swipe 295 1000 295 250 --duration 0.35
```

### 4. 应用启停 (`launch` / `apps`)

```bash
# 直接按常用名或中文名秒开应用（内置微信、设置、小红书、抖音、支付宝、淘宝、美团、B站、Safari 等映射，未内置的会自动模糊匹配已安装应用名）
examples/ios-driver/ios_ctl.py launch 设置
examples/ios-driver/ios_ctl.py launch 微信

# 若应用已在后台运行，强制杀掉重开（冷启动）
examples/ios-driver/ios_ctl.py launch com.apple.Preferences --kill

# 列出手机已安装的用户应用（支持 --filter 关键字搜索）
examples/ios-driver/ios_ctl.py apps --filter 微信
```

### 5. 锁屏 (`lock`)、唤醒解锁 (`unlock`)、物理按键 (`button`) 与文本输入 (`copy` / `paste` / `type` / `key`)

```bash
# 一键锁屏（息屏锁定手机）
examples/ios-driver/ios_ctl.py lock

# 息屏/锁屏状态下自动唤醒屏幕、上滑呼出密码界面并输入锁屏密码自动解锁
examples/ios-driver/ios_ctl.py unlock 123456

# 按下 Home 键（直接回到手机桌面）
examples/ios-driver/ios_ctl.py button home

# 按下电源键（锁屏 / 唤醒亮屏）
examples/ios-driver/ios_ctl.py button lock

# 将中文或长文本直接写入手机系统剪贴板（随后在输入框点击“粘贴”即可秒输中文）
examples/ios-driver/ios_ctl.py copy "你好，这是通过无线通道写入剪贴板的中文"

# 读取手机当前剪贴板内容
examples/ios-driver/ios_ctl.py paste

# 通过虚拟 HID 键盘输入纯英文/数字，并按下回车键
examples/ios-driver/ios_ctl.py type "hello world"
examples/ios-driver/ios_ctl.py key enter
```

---

## 四、 浏览器 60fps 实时投屏与鼠标远控台 (`web` / `mirror`)

后台常驻守护进程**自带并同时运行了 60fps 网页实时投屏与鼠标远控服务**（无需停止守护进程，人手在网页上的操作与 AI Agent 的 CLI 操作共享同一条通道，完全同步！）：

```bash
# 自动在默认浏览器打开 http://127.0.0.1:18080 实时查看并控制手机屏幕
examples/ios-driver/ios_ctl.py web
```
在打开的 `http://127.0.0.1:18080` 页面中：
- **实时操控**：可以直接用 Mac 鼠标点击、拖拽滑动、用键盘打字，同时命令行中的 `tap`、`swipe`、`screenshot`、`launch` 依然保持毫秒级并发可用。
- **网页端锁屏密码解锁（`Lock & Unlock` 面板）**：因为 iOS 系统隐私保护会在锁屏密码输入界面屏蔽投屏画面中的 0~9 数字圆圈，我们在网页右侧栏顶部内置了 **「Lock & Unlock (锁屏 / 解锁)」面板**（以及底部工具栏的 **`↑ 上滑`**、**`🔒 锁屏`**、**`🔓 解锁`** 按钮）：
  - **一键解锁**：在右侧栏填入一次锁屏密码（会自动保存在浏览器本地），以后只需点 **`🔓 解锁`** 即可自动完成“唤醒屏幕 + 底部上滑 + 输入数字密码”。
  - **手动点按数字**：也可以先点底部 **`↑ 上滑`** 呼出密码页，再直接点击网页右侧栏的 **`1 ~ 0` 数字按钮**（或聚焦手机画面后直接按 Mac 键盘数字键）完成解锁。
- **72 小时连续锁屏实时计时与四级颜色预警**：
  - 服务端通过 `RemoteNotificationProxyService` 实时订阅 iOS `com.apple.springboard.lockstate` 与 `com.apple.springboard.hasBlankedScreen`（状态持久化至 `/tmp/ios_ctl_lock_state.json`，守护进程重启不丢失锁屏起点），并通过 `GET /lock-status` 向页面实时推送。
  - 页面顶部状态栏（`#lock-chip`）与右侧锁屏卡片（`#lock-status-card`）每秒更新**当前连续锁屏时长 (`HH:MM:SS`)**、**距 72h 限制剩余时间**及**进度条**，并按 72 小时安全窗口自动变色：
    - 🟢 **安全 (`< 24h`)**：绿色 (`#30d158`)
    - 🟡 **注意 (`24h – 48h`)**：黄色 (`#ffd60a`)
    - 🟠 **警告 (`48h – 60h`)**：橙色 (`#ff9f0a`)
    - 🔴 **危险 (`≥ 60h`，剩余 `< 12h`)**：红色呼吸闪烁 (`#ff453a`)，提醒尽快远程执行一次解锁以重置 72 小时计数器（可通过 URL 参数 `?mock_lock_hours=55` 预览任意时长下的配色效果）。
- **静态画面零误报**：当手机停留在静止页面（如「设置」页无任何像素变化）时，iOS 硬件编码器会自动降为 `0.0 fps (静止)`；页面通过 `/lock-status` 实时确认连接与亮屏状态，**不会**再误报 `Stream offline — waiting for frames…` 或频繁重启视频流。
- **🛡️ 隐身无共享模式（消除手机顶部蓝紫色屏幕共享图标，银行 App 可用）**：
  - **原理**：守护进程启动时先用 `DisplayService` 完成 0.5 秒的 `dtuhidd` 触控鉴权注册；随后一旦关闭 `DisplayService` 视频流（`stop_all_streams`），**手机状态栏上的蓝紫色共享图标立刻消失**（`UIScreen.main.isCaptured == false`），而**底层的触控 (`tap`/`swipe`)、键盘 (`key`)、按键 (`button`) 依然保持已鉴权可用**，网页端画面则自动无缝切换为 DVT 实时帧（`/dvt-frame.jpg`，约 4~5 fps，且连锁屏密码数字键和银行安全键盘都不会被系统打码屏蔽！）。
  - **网页端一键切换**：直接点击页面右上角顶栏的 **`🎬 视频流: 开启 (点此去共享标)`** 按钮（或左侧栏 Session 下的 **`🛡️ 切换隐身模式 (去共享标)`**）。
  - **命令行一键切换**：
    ```bash
    # 关闭视频流，进入隐身无共享模式（消除手机顶部蓝紫色共享图标，网页自动切为 DVT 实时画面且仍可鼠标点击/滑动/打字）
    examples/ios-driver/ios_ctl.py stream off

    # 重新开启 60fps 硬件视频流
    examples/ios-driver/ios_ctl.py stream on

    # 查看当前视频流/隐身模式状态
    examples/ios-driver/ios_ctl.py stream
    ```

---

## 五、 AI Agent 全栈自动化能力（P0 ~ P3）

为了让 AI Agent 在无需安装 WDA 的前提下实现毫秒级语义操作与多步闭环决策，本方案内置了 **P0 全局技能发现 + P1 Apple Vision 原生 OCR 与中文硬件直粘 + P2 状态自愈与敏感应用安全护栏 + P3 TypeSafe Jev 闭环执行器**：

### 1. P0：全局 Agent Skill 自动发现
* 技能定义文件：`~/.gemini/config/skills/ios-driver/SKILL.md`（同步映射至 `~/.agents/skills/ios-driver/SKILL.md`）。
* 任何新开启的 Agent 会话在收到「帮我操作手机 / 打开微信 / 查一下手机设置」等指令时，会自动发现并加载该技能。

### 2. P1：Apple Vision 原生内存 OCR (`~200ms`) + 按文字直点 (`tap-text`) + 中文一步直粘 (`input`)
无需把大图传给视觉大模型估算像素坐标，直接在内存中使用 macOS 原生 `Vision.framework` 识别全屏中英文与精确中心坐标：

```bash
# 1. 全屏 OCR 识别（~200ms，支持 --filter 过滤关键字，支持 --save-som /tmp/ios_som.jpg 生成带 #id 红框的标注图）
examples/ios-driver/ios_ctl.py ocr
examples/ios-driver/ios_ctl.py ocr --filter "蓝牙"

# 2. 按屏幕文字直接点击（自动截屏 + Vision OCR 定位 + 硬件点击，一步完成 ~400ms）
examples/ios-driver/ios_ctl.py tap-text "通用"
examples/ios-driver/ios_ctl.py tap-text "搜索" --index 0

# 3. 按最近一次 ocr 返回的元素编号 (#id) 点击
examples/ios-driver/ios_ctl.py tap-id 15

# 4. 中文/长文本一步输入（可选按文字或坐标聚焦 -> 可选清空 -> 写入剪贴板 -> 硬件 Cmd+V 粘贴 -> 可选回车提交）
examples/ios-driver/ios_ctl.py input "无线局域网" --text-target "搜索" --clear --submit

# 5. 硬件组合快捷键与一键清空输入框
examples/ios-driver/ios_ctl.py hotkey cmd+v
examples/ios-driver/ios_ctl.py clear-text
```

> **底层细节**：iOS `dtuhidd` 键盘报告使用 240-bit 位图（`0x19` `KeyV` 在第 25 位，而 `0xE3` `Command` 在第 227 位）。若在同一帧报告中同时置位，`backboardd` 按位从低到高扫描会先触发普通字母 `v`。[`ios_ctl.py`](./ios_ctl.py) 采用「先单独按下 `0xE3` 修饰键保持 `35ms` $\rightarrow$ 再合入主键 $\rightarrow$ 先释放主键再释放修饰键」的硬件时序，使 `Cmd+V` / `Cmd+A` 100% 稳定触发。

### 3. P2：前置状态自愈 (`ensure-unlocked`)、敏感银行 App 自动隐身护栏与语义手势

```bash
# 1. 前置解锁自愈：若已解锁则 1ms 立即返回；若处于息屏/锁屏则自动读取 ~/.config/ios-driver/config.json 中的密码（已与网页端 localStorage 自动同步）完成唤醒、上滑、退格清场、输密解锁并校验 locked == false
examples/ios-driver/ios_ctl.py ensure-unlocked

# 2. 语义导航手势（零惯性滚动 scroll / 左边缘右滑返回 back / 回桌面 home）
examples/ios-driver/ios_ctl.py scroll down
examples/ios-driver/ios_ctl.py scroll up
examples/ios-driver/ios_ctl.py back
examples/ios-driver/ios_ctl.py home

# 3. 敏感银行/支付 App 自动隐身模式护栏（启动招商银行、工商银行、建设银行、云闪付、丰收互联等敏感应用时，自动在启动前切换 stream off 消除屏幕共享状态）
examples/ios-driver/ios_ctl.py launch 招商银行

# 4. 查看或修改安全配置 (~/.config/ios-driver/config.json, 权限 0600)
examples/ios-driver/ios_ctl.py config
examples/ios-driver/ios_ctl.py config --add-stealth-app "平安口袋银行"
```

### 4. P3：TypeSafe Jev (`jev-1.14.0`) 单进程多步闭环执行器 ([`jev_ios_runner.py`](./jev_ios_runner.py))
当面对陌生界面或多步动态流（需要边滚动寻找目标、边点击进入子页面、边输入搜索词）时，直接调用 [`jev_ios_runner.py`](./jev_ios_runner.py)，在单个进程内以 `~250ms/步` 的决策速度自动完成 `Observe (Vision OCR) -> Candidate Extraction (<=24) -> Decide (TypeSafe Jev) -> Act (HID)` 闭环：

```bash
# 示例 1：多步滚动寻找并进入子页面，直到屏幕上出现 "型号名称" 自动校验结束
examples/ios-driver/jev_ios_runner.py \
  --app 设置 --kill-app \
  --goal "Open '通用', then open '关于本机'." \
  --done-text "型号名称"

# 示例 2：带参数化中文输入 (--param) + 点击搜索结果进入详情页
examples/ios-driver/jev_ios_runner.py \
  --app 设置 --kill-app \
  --goal "Enter parameter 'query' into the '搜索' input field, then tap '关于本机' in the search results." \
  --param query=关于本机 \
  --done-text "MTQ83CH/A"
```
