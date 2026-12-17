# Capturer 修复任务清单

当前基准分支：`master` @ `8542a67`

状态说明：`待办` | `已修` | `已验证` | `未验证`

## P0｜隐私和数据丢失

- [x] **1. 遮挡必须进入 OCR & 本地/联网分离** — 状态：`已验证`（自动化已验证；AI OCR 实网与完整实机 UI 交互待人工复核）
  - 改动：`ScreenshotTool.activate_ocr`、`_crop_composited_selection`、`_current_capture_image` 统一走最终合成图；撤销/重做与全部标注增删失效 OCR 缓存；`OcrResultDialog` 默认 `auto_translate=False`，纯本地识别零网络请求。
- [x] **2. 录屏停止与取消** — 状态：`已验证`（线程取消/编码器释放/Esc 行为自动化已验证；实机热键连续启停待复核）
  - 改动：`ScreenRecorderThread` 改用独立 `threading.Event` 停止/取消信号并接入 `_ManagedQThread`，`finally` 释放 `VideoWriter` 并在取消后清临时文件；等待后台线程退出或退休后再清理；有录制内容时按 `Esc` 停止并进入导出预览。
- [x] **3. 安装与更新** — 状态：`已验证`（坏包、缺摘要、新版启动失败自动回滚、提交前取消均已在临时安装目录实测通过）
  - 改动：`updater.py`、`installer.py`、`capture.py` 强制校验 64 位 SHA256 与 ZIP/EXE/PE 包结构；替换后保留旧版备份直到新版启动确认存活，失败自动回滚；安装器写盘提交前允许取消，提交期禁用取消并明确提示状态。
- [x] **4. 抽屉、历史、设置的保存 & F3 同步** — 状态：`已验证`（不可写/保存失败保原件、不提前淘汰、F3 同步清理与活跃贴图保护已验证）
  - 改动：设置、历史、贴图抽屉、文本抽屉全面原子写入并校验返回值与提示失败；贴图与抽屉双向移动均先确认目标创建/落盘成功；历史新图未存好不淘汰旧图，删/清历史同步清理 F3 内存历史且限制目录边界不误删外部文件。
- [x] **5. API 密钥与自定义端点** — 状态：`已验证`（真实 DPAPI 失败拒写明文保原配置、HTTPS/本机策略、自定义端点独立密钥隔离已验证）
  - 改动：DPAPI 加密失败抛错中止保存、绝不回退明文并保留原有效配置；自定义 Base URL 强制 HTTPS（显式 `localhost`/`127.0.0.1`/`::1` 例外）；新增独立 `ai_custom_api_keys` 且不自动携带服务商官方密钥或环境变量密钥。

## P1｜日常交互和结果准确性

- [x] **6. OCR 划词与多语言（含越南语 vie）** — 状态：`已验证`（划词/字素簇/词吸附/对齐门控/越南语自动化已验证；真实高分屏贴图划词手感与系统 Tesseract 语言包实测待复核）
  - 改动：截图与贴图共用 `ocr_doc_caret_at` / `ocr_doc_select_between_carets` / `ocr_doc_widget_rect` 插入点与半开区间选区，按字素簇分组防止割开组合音标；保留真实词框，支持局部按需 `refine_ocr_row_char_rects` 对齐验证与词级吸附；WinOCR 保留原文；新增越南语 `vie`/`vi` 及手动 OCR 语言模式，手动选泰/越不依赖低置信度触发。
- [x] **7. 翻译和 OCR 线程** — 状态：`已验证`（空结果回退、401/403 止损、在线翻译不默认转第三方、过期 worker 隔离已验证）
  - 改动：`OcrWorker` 新增取消信号且 AI OCR 空结果自动回退本地；`RowTranslationWorker` 接入 `_ManagedQThread`、非阻塞取消并遇 `TranslationAuthError` (401/403) 立即停止不拆成多次重试；`translate_single_chunk` 默认不再转给 MyMemory；`OcrResultDialog` / `PinnedWindow` / `ImageEditorDialog` / `ScreenshotTool` 回调绑定具体 worker 并在关窗/完成时清引用。
- [x] **8. 截图、长截图和标注** — 状态：`已验证`（HiDPI 裁剪、文字编辑原位替换+撤销恢复、裁剪框贴边防变形、长图逐帧匹配与低置信度标记已验证；多屏混合 DPI/负坐标/125%/150% 实机仍待验证）
  - 改动：修复 `_logical_point_to_phys` 并新增 `_logical_rect_to_phys` / `_capture_virtual_desktop_pixmap` / `_pixmap_copy_logical` 统一多屏与 DPI 换算；`ScrollCaptureThread` 改用物理坐标与 Win32 `SetCursorPos`；长图优先逐帧匹配并在低置信度时弹窗提示；文字编辑改为先保存撤销快照再原位替换；裁剪框移动与锁定比例缩放整体夹在图内不变形。
- [x] **9. 视频导出** — 状态：`已验证`（容器识别、AVI 转 MP4、后台 GIF 线程限内存与关窗保留剪贴板动图已验证；实机聊天软件粘贴动图待人工复核）
  - 改动：新增 `detect_video_container` 与 `transcode_avi_to_mp4`，AVI 回退导出要么真转 MP4 要么按 `.avi` 另存绝不只改后缀；`convert_video_to_gif` 增加帧数与内存上限并由 `GifExportWorker` 后台执行；剪贴板动图写入独立 `clip_gif_*.gif` 文件，预览关闭后不删除。

## P2｜兼容性和构建

- [x] **10. 文本抽屉拖入与老板键隐藏区分** — 状态：`已验证`（`.txt`/`.md` 优先读正文、强制 `CopyAction` 不移动来源、老板键隐藏后 F3 不重建已验证；真实跨应用 OLE 拖放手感待人工复核）
  - 改动：`text_drawer.py` 优先解析本地文件拖入正文（即使 MIME 同时含路径文本），`dragEnter`/`dragMove`/`drop` 统一强制 `Qt.CopyAction`；`capture.py` 区分 `_boss_hidden`/`_temp_hidden` 与 `_pin_closed`，`hotkey_pin` (F3) 不再把临时隐藏贴图当已关闭而重建，且贴图存入抽屉后同步解绑 F3 栈。
- [x] **11. 干净 Windows 依赖检查、更新状态区分与构建文档** — 状态：`已验证`（`--check-deps` 实测运行、更新检查三态区分与手动超时弹窗、README 构建顺序与文档修正已验证；干净 Windows 虚拟机完整打包实测待人工验证）
  - 改动：`capture.py` 新增 `check_local_ocr_dependencies()` 与 `--check-deps` 参数，更新检查通过 `fetch_latest_update_status()` 明确区分 `up_to_date` / `timeout` / `asset_missing` 并修复手动超时不弹窗；`README.md` 补齐先构建 `Updater.spec` 复制 `Updater.exe` 再打包 `Capture.spec` 的顺序、Windows OCR/Tesseract 依赖说明，移除未实现的「摄像头画中画」表述。
