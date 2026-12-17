# 🖼️ Capture

高效截图工具，集成 OCR 文字识别、多语言翻译与 AI 智能翻译功能。

## ✨ 功能特性

- 🖥️ **屏幕截图** — 区域截图、全屏截图，选区完成后可直接拖拽微调位置；支持高分屏与窗口/控件智能高亮吸附
- 📌 **贴图** — 截图结果贴在屏幕上，支持缩放、旋转/重置、点击穿透（「👻 穿透中 / 🔓 取消穿透」可控退出胶囊）、折叠为紧凑标签并点击展开、桌面贴图边框全局开关；支持**贴图内直接划词取字**（`T` 键切换或按住 `Shift` 拖选）；支持窗口置顶与 `PinnedWindowBadge` 图钉角标实时跟踪
- 🗄️ **贴图储藏柜 (Pin Drawer)** — 灰金毛玻璃风格长条抽屉，支持多图自适应两行/滚动展示（不裁切不挤丢）、内部排序防裁剪、外部直拖入柜；支持 `Ctrl+V` 直接粘贴剪贴板图片入柜、悬停卡片快速看大图、拖出时 **右键一键切换「PNG 文件 ↔ 桌面贴图」**（切为文件时同步写入系统剪贴板）；`Ctrl+1` 全局开关防误触，本地持久化存储
- 📝 **文本抽屉 (Text Drawer)** — 屏幕右侧贴图抽屉下方的独立冰晶毛玻璃富文本抽屉（与贴图抽屉互斥展开），支持存放纯文本、带格式富文本（粗体/颜色/高亮/字号/链接）、Emoji 及图文内容；支持 **悬停放大毛玻璃预览**、**单击直接复制**、**按住拖出直投外部对话框**（默认拖出保留、拖动默认不同步剪贴板，均可在设置调节，且绝不自动模拟粘贴）、**右键内置富文本与 Emoji 编辑器**、置顶常用、内部拖拽排序、外部拖入与悬停 `Ctrl+V` 入柜；`Ctrl+2` 全局开关，本地持久化存储
- 🎥 **屏幕录制** — 区域录屏与全屏录制，搭载毛玻璃悬浮控制条，支持高分屏与多屏物理像素抓屏、帧率/清晰度切换、录制中有内容时按 `Esc` 优先停止进入预览、自适应宽高比导出预览、MP4（AVI 回退时真转码或按 `.avi` 原容器另存）与后台内存受控 GIF 导出
- 📜 **滚动长截图** — 自动滚动并拼接长页面
- ✏️ **全功能标注与图片编辑预览** — 全套极简线框矢量图标（曜石黑 × 香槟金高对比配色），截图实时编辑栏与独立「图片编辑与预览」窗口均配备完整二级选项菜单，支持矩形/椭圆（无填充/边框填充/实心填充、圆角、色板）、直线（实线/虚线）、独立箭头（单向/双向/无箭头）、画笔（自由曲线/直线）、荧光笔（宽/不透明度/圆平头）、序号步骤标注（递增与重置）、马赛克/高斯模糊（像素平滑/粒度/笔尖）、橡皮擦（拖擦一步撤销与清空全部）、内嵌比例裁剪、**图像旋转与翻转**（左转/右转 90°、180°、水平/垂直翻转、`-180° ~ +180°` 自由角度实时预览与标注/选区同步跟随）、**类 PPT 文本框编辑**（单击自动扩宽/近右边界自动折行、拖拽拉框定宽、8 向缩放控制柄与 `Ctrl` 四角等比缩放字号、盒选中态方向键微调及拖动平移不跳字）以及整图识别/一键翻译
- 🗃️ **截图历史记录** — 非模态独立历史管理面板（不阻塞截图与桌面交互），支持查看、搜索、大图预览、直接拖出卡片并与右键切换「PNG 文件 ↔ 贴图」联动、重新编辑、复制与保存
- ⚙️ **偏好设置面板** — 自定义全局与标注工具栏快捷键绑定、开机自启动开关、默认存储路径、多格式保存（PNG / JPG / WebP）与质量调节
- 🔤 **OCR 文字识别** — 默认内置 RapidOCR 本地离线识别（纯取字/复制不自动联网）；可选配 Windows 原生 OCR（需安装 `winsdk` 与系统 OCR 语言包）与 Tesseract-OCR（支持中/英/泰/越/菲语言包及局部逐字细化）
- 🔎 **图上取字** — 截图及贴图内共用插入点与半开区间划词取字，保留 OCR 原文（去图标和清噪声仅用于翻译视图），带状态提示胶囊与**选区悬浮快捷操作条**（复制、复制并退出、Excel 表格 TSV、局部翻译、打开链接）；支持多栏隔离、组合音标保护、`Ctrl+C` / `Enter` 复制、双击整行复制与 `Ctrl+A` 全选
- 🌐 **一键翻译** — 原生高分屏矢量画布实时绘制译文（支持滚轮缩放、`1:1` / 适应窗口、拖拽同步联动、「对比原图」透视与点击单段复制）；智能剥离图标与噪声、同列字号统一，支持「双栏对照」与「覆盖翻译」两种模式
- 🤖 **AI 视觉与翻译** — 支持 **智谱 GLM（GLM-OCR / 视觉）**、**Google Gemini**、**OpenAI** 多模态文字识别，以及 **火山引擎方舟（豆包）**、**智谱 GLM**、**DeepSeek**、**Google Gemini**、**OpenAI** 智能翻译（自定义端点默认强制 HTTPS，显式本机地址例外，且使用独立自定义密钥）
- 🌐 **在线翻译** — 默认使用 Google Translate 单通道翻译（失败时提示错误，不默认将文本转发至其他第三方翻译服务）
- ⌨️ **全局快捷键** — 默认 F1 截图 / F2 文字识别 / F3 贴图 / F4 录屏（可在设置中自定义），支持单实例二次启动直接唤醒截图与多层叠截图编辑

## 🚀 快速开始

### 直接使用
从 [Releases](../../releases) 页面按需选择以下任一方式：
- **在线安装器（推荐，约 11 MB）**：下载 `Capture-Setup.exe`，双击选择安装目录后自动从 GitHub Releases 下载并校验安装最新版（支持创建桌面/开始菜单快捷方式）；
- **绿色目录版（免安装）**：下载 `Capture-v*-Windows.zip`，解压后直接双击目录中的 `Capture.exe` 运行（目录版无需每次启动解压，冷启动更快）。

### 从源码运行与干净 Windows 依赖检查
```bash
# 1. 安装核心 Python 依赖（RapidOCR 为默认内置离线 OCR 引擎）
pip install PyQt5 mss opencv-python-headless pillow numpy keyboard pytesseract rapidocr-onnxruntime

# 2. 可选依赖：
# - Windows 原生 OCR（仅在需要 Windows.Media.Ocr 互补时安装）：
#   pip install winsdk
#   并确保 Windows「设置 → 时间和语言 → 语言和区域」已安装对应 OCR 语言包（如 zh-Hans-CN、en-US）
# - Tesseract-OCR（仅在需要泰语/越南语/菲律宾语离线识别或局部逐字框细化时安装）：
#   安装 Windows 版 Tesseract-OCR（默认路径 C:\Program Files\Tesseract-OCR\tesseract.exe），
#   并将对应 .traineddata 语言包（chi_sim / eng / tha / vie / fil）放入 tessdata 目录

# 3. 干净 Windows 依赖自检（检查 RapidOCR、Windows OCR、Tesseract 语言包与 Updater.exe）
python capture.py --check-deps

# 4. 运行
python capture.py
```

### 打包目录版与在线安装器（请按顺序构建）
`Capture.spec` 会把仓库根目录的 `Updater.exe` 打入产物，干净环境必须**先构建 `Updater.exe`**，再构建主程序和在线安装器：
```powershell
# 1. 先构建独立更新器并复制到仓库根目录
python -m PyInstaller Updater.spec
Copy-Item dist\Updater.exe .\Updater.exe -Force

# 2. 再构建主程序目录版（依赖根目录的 Updater.exe）
python -m PyInstaller Capture.spec

# 3. 构建在线引导安装器
python -m PyInstaller Installer.spec
```
目录版产物位于 `dist/Capture/`（包含 `Capture.exe`、`Updater.exe` 与 `_internal/` 依赖目录），在线安装器位于 `dist/Capture-Setup.exe`。

## ⌨️ 快捷键

| 快捷键 | 功能 |
|--------|------|
| F1 | 截图 |
| F2 | OCR 文字识别与翻译 |
| F3 | 贴图 |
| F4 | 屏幕录制 |
| Ctrl+1 | 贴图储藏柜功能全局开启/关闭 (防误唤醒) |
| Ctrl+2 | 文本抽屉功能全局开启/关闭 (防误唤醒) |

## 🤖 AI 功能配置

应用内置多服务商 AI 识图与 AI 翻译能力，可在「⚙️ 设置 → AI 与翻译」中按服务商独立配置并采用 Windows DPAPI 本地加密保存：

- **AI 文字识别 (OCR)**：支持 **智谱 GLM**（默认 `glm-ocr`，也支持 `glm-4v-flash` 等）、**Google Gemini**（如 `gemini-2.5-flash`）、**OpenAI**（如 `gpt-4o-mini`）及兼容接口。
- **AI 智能翻译**：支持 **火山引擎方舟（豆包）**、**智谱 GLM**、**DeepSeek**、**Google Gemini**、**OpenAI** 及兼容接口（可选填自定义 Base URL）。

配置示例（使用火山方舟时需自行填写控制台创建的 Endpoint ID）：
```json
{
  "ai_ocr_provider": "zhipu",
  "ai_trans_provider": "volc",
  "zhipu_api_key": "你的智谱 AI API Key (bigmodel.cn)",
  "glm_ocr_model": "glm-ocr",
  "volc_api_key": "你的火山方舟 API Key (ARK_API_KEY)",
  "volc_model": "你的火山方舟推理接入点 ID (ep-...)"
}
```

翻译结果显示方式在「⚙️ 设置 → AI 大模型服务 → 结果展示」中切换：
- **双栏对照**：左侧原图、右侧实时矢量译文图（滚轮缩放与拖拽双向同步），适合逐块对比与校对
- **覆盖翻译**：单窗聚焦显示原位覆盖译文图，支持 `1:1` / 适应窗口、悬停查看原文与点击复制单段译文

针对资源管理器/多列表格/聊天界面等复杂截图，自动识别同排多列结构避免跨行粘连，剥离前缀图标噪声并严格按原图笔画字高对齐同列字号；背景色采用块内与上下渐变带采样，仅擦除原外文像素足迹，遇到图标/图钉/分割线像素障碍自动止步，导出图片在常规分辨率下保持 `1:1` 原生清晰度。

目标语言支持中英混排自适应（含外文长句的界面优先译为中文，原图中文界面保留不动），也可在结果窗口右上角随时手动切换并记忆。

## 📄 License

GNU General Public License v3.0 (GPL-3.0) — 详见 [LICENSE](LICENSE) 与 [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt)。


## 🔄 自动更新（v1.3.0+）

- 设置页「🔄 软件更新」和托盘菜单都可以手动「检查更新」。
- 启动后 3 秒自动检查一次，24 小时内最多检查一次；发现新版本会弹出更新说明。
- 点击「下载并安装」后，程序会从 GitHub Releases 下载更新包（目录版下载 `Capture-v*-Windows.zip`，旧单文件版下载 `Capture.exe`），校验 SHA256，然后启动内置的 `Updater.exe`：
  1. 等待旧进程退出；
  2. 备份旧版程序文件（保留用户配置、历史截图与贴图数据）；
  3. 替换并重启；
  4. 失败时自动回滚旧版，成功后自动清理旧版备份、已下载安装包与临时更新器。
- 保持绿色版：更新只替换程序自身文件，不写注册表、不安装服务；目录需要有写权限。
- `Updater.exe` 已内置在包内，不需要单独下载。

发布新版本时：
1. 修改 `capture.py` 顶部的 `APP_VERSION`（例如 `1.6.1`）；
2. **先构建 `Updater.spec`**，将 `dist/Updater.exe` 复制到仓库根目录（`Capture.spec` 打包时必须存在该文件）；
3. 打包 `Capture.spec`，得到目录版产物 `dist/Capture/`，并将其压缩为 `Capture-v1.6.1-Windows.zip`；
4. 计算压缩包的 64 位 SHA256 摘要（自动更新与在线安装器均强制校验 SHA256，缺摘要将拒绝安装）；
5. 在 GitHub 创建 tag 与 Release，上传 `Capture-v1.6.1-Windows.zip` 与包含 `zip_sha256` 的 `latest.json`。

`latest.json` 示例：

```json
{
  "version": "1.5.8",
  "tag": "v1.5.8",
  "notes": "修复若干问题",
  "zip_url": "https://github.com/johnwyatt041-commits/Capturer/releases/download/v1.5.8/Capture-v1.5.8-Windows.zip",
  "zip_sha256": "更新包的 sha256",
  "zip_size": 120000000,
  "page_url": "https://github.com/johnwyatt041-commits/Capturer/releases/tag/v1.5.8"
}
```

> v1.2.0 没有内置更新逻辑，所以第一个带更新功能的版本需要手动安装一次；之后即可应用内自动更新。
