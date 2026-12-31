# 手机主机管家（Phone Host）

[![GitHub](https://img.shields.io/badge/GitHub-Jack--zhj%2FPhoneHost--blue)](https://github.com/Jack-zhj/PhoneHost-)

把旧手机变成可用的“电脑外设”，双向共享屏幕：

- **电脑控制手机**：scrcpy 投屏 + 键鼠操作（USB / Wi-Fi）
- **手机控制电脑**：手机浏览器扫码，或安装 Android App 经 **Wi-Fi / 蓝牙** 直连，实时查看并触控电脑桌面
- **远程控制（公网）**：双方只要能上网（不同 Wi-Fi、4G/5G 均可）就能控制，桌面端一键开公网隧道并给出带访问令牌的 https 地址

> 当前版本 **v0.6.5**（App v1.4.0）：**新增「电视管理」+ 投屏自动全屏适配**。① 电视管理：手机 / 电脑的投屏控制页新增「电视管理」页签，adb 连上 Android 电视后可以**安装 APK、卸载应用、清理缓存（单 App / 一键清全部，不支持只清缓存的机型自动提示改「清除数据」）、清除数据、查看存储与缓存占用**；电脑端「电视投屏」页签新增同名卡片。② 视频投到电视时**按电视屏幕分辨率自动全屏适配**（`crop` 裁边铺满 / `blur` 模糊背景铺满 / `stretch` 拉伸不转码 / 关闭，需本机有 ffmpeg）。③ 电脑控制手机 scrcpy 新增**全屏 / 宽屏全屏（横屏旋转铺满电脑屏幕）**，按电脑主屏分辨率自动适配。④ 手机看电脑默认按手机屏幕分辨率**铺满**（`cover`，可在页面切回 `contain`）。
>
> v0.6.4 已实现：电视投屏（DLNA 媒体服务器 + `/cast` 投屏控制页 + UPnP/Dial 投屏 + Android 电视 adb 遥控）；v0.6.3 公网隧道低延迟；v0.6.2 修复天翼云电脑等精简环境 DLL 冲突弹出的崩溃；v0.6.1 修复换电脑后蓝牙与公网隧道；v0.6.0 起支持远程访问（公网隧道 + 随机访问令牌 `?k=`，公网请求无令牌 403，局域网/USB/蓝牙免密）。

### v0.6.5 · 电视管理（装 / 卸 / 清缓存）+ 投屏自动全屏适配

**1. 电视管理（Android 电视 adb）**

- **投屏控制页 `/cast` 新增「电视管理」页签**：顶部显示当前 adb 电视；「刷新存储」读取 `dumpsys diskstats` / `df /data`（已用 / 共 / 剩余、应用缓存占用、应用数据 / 应用大小）；「一键清缓存（全部 App）」发 `pm trim-caches 999G`；「选择 APK 安装包」把电脑/手机上的 `.apk` 分块（256KB）上传到电脑再由 `adb install -r` 装到电视（覆盖安装；包名冲突时自动卸载重装）；「电视上的 App」列表每项带 **清缓存 / 打开 / 卸载** 三个按钮，卸载前二次确认
- **清缓存的兼容兜底**：部分机型（实测 vivo Android 14）`pm clear --cache-only <pkg>` 会卡住无响应 → 先 `am force-stop`，`pm clear --cache-only` 只等 6s，失败再 `--user 0` 等 5s，仍超时则返回 `need_full` → 前端弹窗提示「这台设备不支持只清缓存；是否改为『清除数据』？」（清除数据会清空该 App 的数据和缓存）；一键清全部用 `pm trim-caches`（实测 1s 返回成功）
- **安全保护**：`android`、`com.android.systemui`、`com.android.settings` 等系统关键包禁止卸载；包名做正则校验
- **新 API（`app/core/cast_server.py`，走 `_api_adb`）**：`GET /cast/api/adb/storage?serial=`、`POST /cast/api/adb/uninstall`、`POST /cast/api/adb/clearcache`（`{serial, pkg}` 或 `{serial, all:true}`）、`POST /cast/api/adb/cleardata`、`POST /cast/api/adb/install`（`{serial, grantId}` / `{serial, path}`）
- **电脑端「电视投屏」页签新增「电视管理（adb 已连接）」卡片（`app/ui/page_cast.py`）**：刷新存储 / 清缓存 / 清除数据 / 卸载应用 / 安装 APK…（选电脑上的 `.apk`），针对上面选中的电视 App；缓存不支持时自动询问是否改清除数据
- **Web 端页签交互细节**：直接切到「电视管理」时若还没选过 adb 设备，会自动刷新设备并选中第一台 adb 设备（不用先点「电视设备」页）；列表加载失败/未连接都会给出明确提示

**2. 视频投到电视自动全屏（按电视分辨率）**

- 投屏前用 ffmpeg 探测视频分辨率 / 显示宽高比 / 时长 / 是否有音轨，再按电视屏幕分辨率（adb 在线时读 `wm size`，否则 1920×1080）生成适配副本并缓存（`%TEMP%/phonehost_cast_fit/fit_<md5>.mp4`，同一视频同一参数不会重复转码）：
  - **裁边铺满 `crop`**（默认，适合横屏视频）：`scale=W:H:force_original_aspect_ratio=increase,crop=W:H,setsar=1` + libx264 veryfast crf21 + `-c:a copy -movflags +faststart`；画面比例已匹配电视时不转码
  - **模糊背景铺满 `blur`**（适合竖屏视频 9:16）：背景铺满 + `boxblur=24:4`，前景等比缩放居中 `overlay`
  - **拉伸铺满 `stretch`**（长视频 >180s 或手动选）：`-c copy -aspect W:H -movflags +faststart` 无损 remux 改显示比例，0.1s 完成
  - **关闭 `off`**：原比例播放
- 投屏响应 / 会话状态带 `fit` 说明（如「已按电视 1920×1080 自动全屏适配：模糊背景铺满 → 1920×1080」），底栏播放中会显示；`/cast` 的「视频直推」有「电视全屏适配」下拉框，底栏有「全屏适配:开/关」快捷按钮（localStorage 持久化）
- 电脑端「电视投屏」页签左侧新增「投电视全屏适配」下拉（裁边铺满 / 模糊背景铺满 / 拉伸铺满 / 关闭），写入配置 `cast_fill_mode` / `cast_autofill`，启动投屏服务时生效
- **ffmpeg 为可选依赖**：程序按 `PHONEHOST_FFMPEG` 环境变量 → 程序目录/`_MEIPASS` 下 `ffmpeg/ffmpeg.exe` → `vendor/ffmpeg/ffmpeg.exe` → `PATH` → `C:\ffmpeg\bin`、`D:\yt-dlp-toolkit\ffmpeg.exe` 等候选查找；找不到时不影响投屏，只是按原比例播放（`/cast/api/status` 的 `ffmpeg` 字段可查）
- 注意：竖屏视频在 16:9 电视上要么「模糊背景铺满」要么「裁边铺满」（会裁掉上下），`crop` 对竖屏视频会截掉较大部分画面，竖屏建议选 `blur` 或 `stretch`

**3. 电脑控制手机 scrcpy 全屏 / 宽屏全屏（按电脑屏幕分辨率）**

- 「电脑控制手机」页签新增「屏幕显示（按电脑屏幕分辨率自动适配）」卡片：**全屏显示**（`--fullscreen`，竖屏画面居中两侧留黑，默认开）、**宽屏全屏**（`--fullscreen --window-borderless --display-orientation 90`，手机画面横屏旋转 90° 铺满电脑屏幕）、**无边框**（窗口模式按电脑屏幕分辨率定窗口大小），实时提示当前模式与电脑屏幕尺寸（`1920×1080` 等）
- 主屏分辨率用 Win32 `EnumDisplaySettingsW` 读（`primary_screen_size()`），DPI 缩放下也拿到真实物理分辨率；配置键 `scrcpy_fullscreen` / `scrcpy_wide` / `scrcpy_borderless`
- 实测（vivo V2353DA 1080×2408 → 电脑 1920×1080）：`--fullscreen` 竖屏居中；宽屏全屏画面横屏旋转铺满（因手机 20:9，左右留少量黑边）；`--new-display` 虚拟显示方案实测多跑几次会在手机残留 `app_process`（scrcpy server）占满 MediaCodec 导致启动即退（`MediaCodec$CodecException / NO_MEMORY`），故不采用

**4. 手机看电脑默认铺满（`reverse_server.py`）**

- 手机端页面 `fitMode` 默认值由 `contain` 改为 **`cover`**（按手机屏幕分辨率铺满，画面填满屏幕，边缘会被裁掉），HUD「铺满」按钮仍可切回「适应」（完整显示留黑边），选择存 localStorage `ph_fit`
- 服务端 `_on_viewport` / `_recalc_width` 按手机视口×DPR 自动把抓屏宽度调到需要的像素（竖屏 `cover` 且 DPR 2.5 时可达电脑屏幕 1920px；公网隧道/蓝牙低带宽档仍按固定清晰宽度）

**真机实测（v0.6.5，vivo V2353DA 作为 adb 目标 + TCL 55C78 作为电视）**

- `/cast` 页含「电视管理」页签：直接切过去自动选中 adb 设备 `10AE7U00RN0015T`，读到存储（已用 125.8 GB / 共 462.5 GB，应用缓存 9.8 GB）、58 个 App；每个 App 有清缓存/打开/卸载按钮
- 浏览器内实测「清缓存 → 设备不支持（12.6s 超时返回 `need_full`）→ 弹窗确认 → 清除数据成功」整条确认链走通（`已清除数据：com.phonehost.remote`）
- 一键清缓存（`all:true`）1.0s 返回成功（`pm trim-caches`）；保护包 `com.android.systemui` 返回「这是系统关键应用，不能卸载」
- APK 端到端：`open` → 256KB 分块上传 → `eof` → `adb/install` 成功安装 `android/手机控制电脑.apk`（versionName 1.4.0）
- 全屏适配：竖屏视频（720×1280 9:16）`fill_mode=blur` → 生成 `fit_xxx.mp4` 1920×1080，TCL 电视播放 / Seek 正常；`stretch` / `off` 均验证；横屏 16:9 视频无需处理
- 手机看电脑：视口 412×915、DPR 2.5 时 `fit=cover`，服务端抓屏宽度自动 1920px（`## 已按手机屏幕分辨率调整画面宽度：1920px`）

**注意 / 限制**

- 电视管理的装 / 卸 / 清缓存需要电视已用 adb 连接（电视开「开发者选项 → ADB 调试」，电脑 adb 连接电视 IP:5555 或 USB）；TCL 55C78 未开网络 ADB（5555 不通），电视管理的 UI 操作以 USB 连接的 vivo 手机代替验证
- 部分电视系统不支持 `pm clear --cache-only` 只清缓存，会提示改「清除数据」（会清空该 App 数据，需重新登录）；`pm trim-caches` 只向系统发起清理，部分机型缓存数字不会立刻变小
- **exe 校验（v0.6.5 最新）**：`dist/手机主机管家.exe` 为 **80,985,105 字节**，SHA256 `5d83db2db7298295429aa113eb67cf0f33fcc03727975a16e2c95b0a367c7696`；在云电脑上执行 `certutil -hashfile 手机主机管家.exe SHA256` 应得到完全相同的值，大小不对就是没拷完整

### v0.6.4 · 电视投屏（手机 / 电脑都能访问控制电视）

**新增能力**

- **电脑端「电视投屏」页签（`app/ui/page_cast.py`）**：侧边栏第三项。启动后本机即为 DLNA 媒体服务器（设备名 `PhoneHost Media Server`）；页面给出投屏控制页地址与二维码（可复制 / 浏览器打开）；列出局域网 DLNA 电视与投屏设备（可搜索 / 每 20s 自动搜索，点选目标电视）；右侧是 Android 电视 adb 遥控器（方向键 / OK / 返回 / 主页 / 菜单 / 音量 / 静音 / 电源 / 播放暂停 / 上一集下一集）+ 电视 App 列表（点一下在电视上打开）；下方管理媒体库文件夹（浏览 / 添加 / 刷新）
- **DLNA / UPnP AV 媒体库（`app/core/cast_server.py`）**：SSDP 广播 + M-SEARCH/Notify 应答 + ContentDirectory:1（Browse）/ ConnectionManager:1 的 SCPD 与 SOAP 控制。电视按虚拟目录树浏览：`视频 / 音频 / 图片 → 文件夹 → 文件`，条目 `<res>` 指向本机 `/cast/dlna/<id>/<文件名>`，**支持 HTTP Range**（可拖进度条、分段缓冲）；用户媒体目录与本机配置文件（`cast_dirs`）持久化
- **投屏控制页 `/cast`（手机 / 电脑 / 电视浏览器通用）**：
  - **视频直推**：浏览器选视频 → 按 256KB 分块上传到电脑（`/cast/api/input`，`X-Grant / X-Offset`）→ 点「在电视上播放」，电视从电脑 `/cast/video/<grantId>/<名字>` 按 Range 拉流播放；本地预览用 object URL，不额外占带宽
  - **媒体库**：浏览电脑上的视频并一键投到电视（顶部 `全部 / 文件夹` 切换、可返回全部）
  - **电视设备**：局域网 DLNA 发现结果（`MediaRenderer` 优先标记「可投屏」）+ Android 电视 adb 连接入口
  - **遥控器**：adb 方向键/OK/返回/主页/菜单/音量/电源/播放暂停等 + 电视 App 列表一键启动
  - **底部播放控制条**：暂停/播放、停止、快进/后退 30 秒、点进度条跳转，每 2s 轮询播放状态
- **投屏到电视的两条协议路径**：① UPnP AVTransport/RenderingControl（读电视描述里的真实 controlURL 与 SCPD 动作，SOAP `SetAVTransportURI` → `Play`，兼容元数据带/不带与默认端口 `49152` 兜底）；② DIAL 兜底（`8008/8009` 探测 `/ssdp/device-desc.xml`，POST `/apps/<app>` 带 `v=<url>` 拉起电视端播放器）。控制动作：`play/pause/stop/seek/seekrel/vol/mute/next/prev/position`
- **手机 / 电脑访问电视**：`app/core/reverse_server.py` 把 `/cast` 与 `/cast/*` 代理到本机 `127.0.0.1:8654`（CastServer 绑定 `0.0.0.0`，局域网 IP 与回环都通）；`手机控制电脑`页面顶部悬浮工具栏新增「投屏」按钮，点开是全屏 iframe 投屏面板（`返回电脑画面` 关闭）。公网隧道下 iframe 自带 `?k=` 令牌，但 websockets 17 不接受带请求体的 HTTP POST，所以**页内 POST 改走同一条 WebSocket 的 `cast_req` RPC**（外层页面 `__phCastRpc` 桥接，服务端 `_cast_rpc` 在后台线程转发），局域网 / 公网 / 手机 App 全部可用

**使用步骤**

1. 电脑端打开「电视投屏」页签 → 点「启动投屏服务」
2. 电脑 / 手机浏览器打开页面上给出的地址（手机可扫二维码），或直接用手机 App 的`手机控制电脑`页面点顶部「投屏」
3. 投屏到 DLNA 电视：在「电视设备」页点「重新搜索」，选中电视 → 到「视频直推」选一个视频 → 点「在电视上播放」；或直接让电视的「媒体/视频」应用搜 `PhoneHost Media Server` 浏览播放
4. 遥控 Android 电视：电视打开「开发者选项 → ADB 调试」→ 在「电视设备」页填电视 IP（网络 ADB 默认 5555）点「连接」→ 到「遥控器」页按键 / 打开电视上的 App
5. 电视搜不到媒体库：确认电视与电脑同一 Wi-Fi；Windows 防火墙弹窗选「专用网络」允许；部分电视需在「媒体」应用里选「网络媒体 / DLNA」手动刷新

**注意**

- 投屏控制页与 CastServer 同端口（8654），电脑端启动投屏服务后保持该页签程序运行即可；停止服务后手机端「投屏」按钮仍可打开页面但会提示「电脑端未启动投屏服务」
- 未发现真实 DLNA 渲染器时投屏会明确报错「没有发现可投屏的电视（DLNA 渲染器）」，此时可用电视自身媒体应用拉取本机媒体库，或改用 adb 遥控
- **真机实测（v0.6.4，手机 vivo V2353DA + 电视 TCL 55C78-F04F）**：
  - 手机控制电脑：USB 打开调试后，从手机桌面重开「手机控制电脑」App，2 秒内经 Wi-Fi 自动发现连上电脑，手机横屏铺满镜像出电脑桌面；adb `input tap/swipe` 注入手机触摸屏 → 电脑端注入器收到 `click (906,560)`、拖拽 `mouse_down/move×16/mouse_up`，画面帧率约 14fps / 72ms 一帧
  - 电视投屏：发现 TCL（`192.168.1.5`，`MediaRenderer`）→ 手机 App 顶部下拉出工具栏 → 点「投屏」→ 媒体库 → 选中视频 → 「用电视播放选中」，电视开始播放测试视频；手机底栏暂停/继续/停止、进度条拖动、音量/静音/Seek、停止后底栏复位「未在播放」全部正常
  - 真机才暴露并已修复的 bug：SSDP 记录的渲染器 `location` 没带进 `device_list()`，导致 `_resolve_renderer_services` 解析不到 controlURL（TCL 的真实路径是 `49152/_urn:schemas-upnp-org:service:AVTransport_control` 相对路径，不是 `/AVTransport/control`）→ 投屏报「电视不接受播放指令」；修复后 `cast_file` 0.27s 成功
  - TCL 55C78 对 `Next/Previous` 返回 SOAP Fault（单文件无播放列表）→ 已改成友好提示「电视不支持“下一集”（当前是单个视频，没有播放列表）」，不再把 SOAP XML 抛给界面；`stop` 后清空播放会话，底栏不再残留「正在播放」
  - 投屏页底栏在手机窄屏下改为单行（按钮不折行、进度条贴顶），进度条每 ~2s 读一次电视 `GetPositionInfo`
- 电视作为 DLNA 客户端主动搜 `PhoneHost Media Server` 浏览播放、Android 电视 adb 遥控，需电视端打开对应应用/ADB 调试后人工确认（电脑端 adb 连 TCL 未开启网络 ADB）
- **exe 校验（v0.6.4 最新）**：`dist/手机主机管家.exe` 为 **80,958,008 字节**，SHA256 `be48f2017e7e02ce5b51fd3657e3d6d5183c56397fc3bebe004481accb5c958c`；在云电脑上执行 `certutil -hashfile 手机主机管家.exe SHA256` 应得到完全相同的值，大小不对就是没拷完整

### v0.6.3 · 公网隧道低延迟 + 阿里云电脑 exe 校验

### v0.6.3 · 公网隧道低延迟 + 阿里云电脑 exe 校验

**① 公网连接操作延迟大（天翼云电脑 ↔ 本机实测）**

- **根因**：serveo 等公网隧道的 RTT 有 0.3~0.8s。v0.6.2 的 ack 门控「在途只许 1 帧」，等于每帧都要等一个完整往返（实测平均 ~330ms/帧、操作一次要等 1~2 个 RTT 才看到反馈）；另外自适应档位用 `字节/RTT` 估算带宽，几百字节的补丁被固定 RTT 主导，会误判成 1KB/s 并卡在最糊档位
- **修复（`app/core/reverse_server.py`）**：
  - **管道化在途窗口**：补丁类小包最多 4 帧在途（总字节 ≤24KB），整帧大包仍只 1 帧在途；超时（3s）放行时清空在途并清参考帧，下一帧改发整帧，避免基于未确认画面打补丁
  - **操作输入绕开在途窗口**：`_burst` 现在优先于窗口判断，点一下/拖一下/按键后立刻补发一帧补丁，不用等当前 RTT 结束
  - **带宽估算只用整帧样本**：小补丁的 RTT 作为「固定往返基线」，整帧 `传输耗时 = RTT - 基线`，再乘 0.6 安全系数，EWMA 平滑；每 ~18s 在无在途帧时重发一次整帧重测带宽（网络变好自动升档）
  - **档位**：<12KB/s → 800px/q46/2fps（单帧≤20KB）；<24KB/s → 1000px/q52/3fps；<48KB/s → 1152px/q56/4fps；≥48KB/s → 1280px/q60/4fps（上限 1280，避免大整帧长期占住隧道）
  - **实测**：本地 15KB/s 模拟链路平均帧间隔从 ~800ms 降到 ~16ms（补丁 0.2KB 级）；真实 serveo 端到端平均间隔 ~277ms、约 30 帧/10s 稳定刷新，档位自动稳定在 1280px/q60；无 ack 旧缓存页面仍走 22KB/s 字节预算兜底（14s 收 26 帧）

**② 阿里云电脑运行报 `Could not load PyInstaller's embedded PKG archive from the executable (C:\Users\admin\Desktop\手机主机管家.exe)`**

- **根因**：这是 PyInstaller 的引导程序在「读自己包体」阶段失败的报错，**不是程序代码/系统 DLL 的问题**，而是 exe 文件本身在拷贝/传输过程中被截断或损坏（云电脑的网盘/文件传输常有大小限制或传一半中断）。本机完整的 v0.6.3 exe 为 80,866,906 字节（见下方校验值），被截断后就无法加载内嵌包
- **处理**：
  - 重新拷贝完整的 `dist/手机主机管家.exe`（先传网盘/共享目录，不要直接拖拽中断）；**不要用旧的、小了几 MB 的残缺文件**
  - 在阿里云电脑上右键 exe → 属性，核对「大小」是否与本机一致；或执行 `certutil -hashfile 手机主机管家.exe SHA256` 与本机比对
  - 若云电脑禁止运行桌面路径的 exe，先放到 `D:\PhoneHost\` 这类普通目录再双击；exe 已无签名，若被安全软件隔离会同样报包体错误，需要把该 exe 加入信任
- **exe 校验（v0.6.3 时的值）**：`dist/手机主机管家.exe` 为 **80,866,906 字节**，SHA256 `c83fdb905ff5640edebe4f26522d62f963b216267443ec39cca6fc362628437b`（v0.6.4 重新打包后请以 v0.6.4 章节的校验值为准）

### v0.6.2 · 云电脑 DLL 冲突修复 + 公网隧道画面实时更新

**① 天翼云电脑上运行报错「无法定位程序输入点 EVP_MD_CTX_new 于动态链接库 …」**

- **根因**：随包的 `ssh.exe` / `ssh-keygen.exe` 依赖 `libcrypto.dll`，云电脑系统里存在同名但不兼容的 `libcrypto.dll`（被 Windows 加载器优先加载），导致进程加载即弹模态框崩溃；旧实现建隧道前还会先启动 `ssh-keygen.exe` 生成密钥，直接把用户卡在弹框上
- **修复**：
  - **纯 Python 生成 OpenSSH ed25519 私钥**（`_write_openssh_ed25519`）：按 ed25519 标准从 32 字节随机 seed 推导公钥并按 `openssh-key-v1` 格式写出，不启动 `ssh-keygen.exe`；生成的密钥经 `ssh-keygen -y` 校验公钥一致、serveo 登录 4s 成功
  - **随包附带配套 `libcrypto.dll`**（`vendor/ssh/libcrypto.dll`，与随包 OpenSSH 9.5p1 同版本），与 `ssh.exe` 同目录加载，抵消系统同名 DLL 抢占
  - **`_find_ssh` 先验证候选可运行**（`ssh -V`，含 ssh-keygen 的 usage 判断），支持 `exclude` 黑名单；`_run` 中若某 ssh 秒退且返回码属 `0xC0000135/0xC0000139/0xC000007B/0xC0000142` 或输出含「无法定位程序输入点 / entry point / ordinal」，自动标记为坏 exe，换下一个候选 ssh，没有候选则禁用 ssh 改走 cloudflared
  - **入口 `main.py` 与隧道启动前调用 `SetErrorMode(SEM_FAILCRITICALERRORS|SEM_NOGPFAULTERRORBOX)`**：子进程加载失败只返回错误码，不再弹系统模态框卡死主程序

**② 公网连接后手机能操作电脑、电脑界面在变，但手机画面不更新**

- **根因**：匿名隧道（serveo）下行实测仅约 17KB/s，而服务端仍按局域网模式 10fps × 67KB JPEG 猛推，旧帧全部积压在 ssh 通道里，手机端永远在等很久之前的帧；`transport.get_write_buffer_size()` 在 ssh 管道积压时只显示 ~125KB，无法反映真实排队
- **修复（`app/core/reverse_server.py`）**：
  - 服务端通过 `_via_public_proxy(req)` 识别公网隧道客户端（`_tunnel_clients`），自动切换**低带宽清晰档**：`1280px WebP（q=55）+ PHU1 增量补丁`，4fps 上限，单帧 ≤48KB、补丁 ≤24KB，并取消该档下叠加的令牌桶
  - **页面 ack 流控**：页面每画完一包回 `{type:'ack'}`，服务端维护 `_inflight`，在途 ≥1 时等待，超时 3s 放行并丢弃旧帧；6s 从未收到 ack（旧缓存页面）则加入 `_no_ack` 跳过门控、仅走 22KB/s 字节预算兜底
  - 隧道客户端首次连接即 `_recalc_width()` + `wake_frame()`；触控输入加入 `_burst` 立即补帧，操作反馈更跟手
  - 实测（serveo + ack 模拟页面）：首帧 30KB/1.4s 到达，随后补丁 0.58~1.5KB、间隔约 1.35s 稳定刷新；无 ack 旧页面 20s 收到 4 帧

### v0.6.1 · 换电脑后的蓝牙与公网隧道修复

### v0.6.1 · 换电脑后的蓝牙与公网隧道修复

**① 换电脑后手机 App 找不到电脑蓝牙（提示「电脑申请蓝牙连接」却找不到电脑）**

- **根因**：Windows 的 `BluetoothEnableDiscovery` 只在调用进程存活期间有效，且 Win11 默认「蓝牙设备发现 = 默认」会隐藏非常见蓝牙设备；同时 App 记住旧电脑 `last_bt_addr` 并不断自动连接/重连旧电脑，把蓝牙栈占住、打断「搜索附近蓝牙」
- **桌面端（`tunnel_server.py`）**：
  - `enable_discoverable()` 改为先 `BluetoothEnableIncomingConnections` 再 `BluetoothEnableDiscovery`，并用 `BluetoothIsDiscoverable` 校验，失败再补调一次
  - 启动后打印：`## 本机蓝牙名称「<电脑名>」 地址 AA:BB:CC:DD:EE:FF · 可被发现：是/否`；不可被发现时给出 Win11 操作指引
  - 后台线程每 20s 检查一次可发现状态，被系统重置时自动重新开启
- **手机 App（`MainActivity.java`，v1.4.0 / versionCode 5）**：
  - 点「搜索附近蓝牙」前：先停掉对旧电脑的自动连接/重连（`btGen++`、`btReconnecting=false`、清 handler 回调），搜索期间 `userDiscovery` 标志让自动连接/断线重连全部暂停
  - 「连接地址」按钮支持直接输入电脑蓝牙 MAC（`AA:BB:CC:DD:EE:FF` 或 `AA-BB-…`）→ 按地址直连，不需要先搜索或配对
  - 监听 `ACTION_DISCOVERY_FINISHED`，搜索结束且没结果时提示排查（电脑端是否勾选「蓝牙直连」、Win11 发现模式改「高级」、手动输入 MAC）
  - 连接前统一 `cancelDiscovery()`，避免搜索拖慢/打断 RFCOMM 连接；搜索按钮搜索期间禁用、结束/兜底 12s 后恢复
  - 广播无名称但地址等于上次电脑的设备也会列出；自动连接失败时提示改用搜索或手动 MAC

**② 在其他电脑上公网隧道一直不成功**

- **根因**：旧 `_try_one` 在主循环里用阻塞 `stdout.read(1)` 再判超时，输出分块到达时会卡死在 read 上永不超时（实测 localhost.run 卡 45s+ 拖死整条隧道）；pinggy 地址正则匹配不上真实域名 `*.free.pinggy.net` / `*.run.pinggy-free.link`；目标机遗留 `~/.ssh/config`、密码/交互提示阻塞、没有用户密钥（serveo 匿名）导致认证失败
- **重写 `app/core/remote_tunnel.py`**：
  - 独立后台读线程 + `Event` + deadline，任何输出都能按时返回（实测 serveo 3~4s、pinggy 8~16s）
  - `ssh -tt -F NUL -o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL -o BatchMode=yes -o PreferredAuthentications=publickey,keyboard-interactive -o PasswordAuthentication=no -i <专用密钥>`；首次运行用 `ssh-keygen` 在配置目录生成 `tunnel_ed25519`（不碰用户 `~/.ssh`）
  - 随 exe 打包 `vendor/ssh/ssh.exe` 与 `ssh-keygen.exe`（`_MEIPASS/ssh/`），系统没装 OpenSSH 也能建隧道
  - provider 顺序：serveo.net → pinggy.io → localhost.run，serveo 失败再走 `-p 443` 兜底，最后 cloudflared
  - 缩短各 provider 超时（18/20/10s），失败给出明确提示
- **实测**：v0.6.1 打包后 `RemoteTunnel` 经 UI 开关成功出公网地址并公网可访问（带 `?k=` 令牌）；serveo 3.1~3.5s 出地址，模拟全新 HOME 环境 5.6s 成功；EXE 内含 `ssh/ssh.exe`、`ssh/ssh-keygen.exe` 与新 `remote_tunnel` 模块

### v0.6.0 · 联网即可远程控制（公网隧道）

## 功能

### v0.6.0 · 联网即可远程控制（公网隧道）

- **需求**：不再局限于同一 Wi-Fi / 蓝牙 —— 只要手机和电脑都能联网，手机就能控制电脑
- **桌面端**：新增复选框「远程访问（公网，双方能上网即可）」（默认记住上次选择）；启动服务时自动建立公网隧道，界面出现「公网地址」行（可一键复制），二维码自动换成公网地址（手机扫码任意网络可连）；日志显示隧道进度
- **隧道方案**（按顺序自动尝试，全部无需注册账号 / 管理员权限）：
  1. **serveo.net** SSH 反向隧道（`ssh -tt -R 80:127.0.0.1:<端口>`，失败自动走 `-p 443`）→ `https://<随机子域>.serveousercontent.com`
  2. **pinggy.io**（443 端口）→ `https://<随机子域>.free.pinggy.net` 或 `.run.pinggy-free.link`
  3. **localhost.run** → `https://<随机子域>.lhr.life`
  4. **cloudflared quick tunnel**（已打包进 exe，`vendor/cloudflared/cloudflared.exe` 2026.12.2）→ `https://<随机>.trycloudflare.com`
  - 隧道进程意外退出会自动换下一个方案重连（最多 3 轮）；全部失败会给出明确提示（局域网 / 蓝牙不受影响）
  - serveo 的匿名隧道会在浏览器里插「Continue to Site」警告页：生成地址时自动附加 `serveo-skip-browser-warning=true`，浏览器会 302 到干净地址并写入 cookie，用户无需点击
- **访问令牌（安全）**：启用远程访问时服务端生成随机令牌（`secrets.token_urlsafe`），公网地址形如 `https://xxx/?k=<令牌>`；`ReverseServer.access_token` 非空时，带代理头（`X-Forwarded-For` 等）的公网请求若缺少/错误令牌，HTTP 返回 **403**、WebSocket 握手直接被拒（1008）；局域网 / USB / 蓝牙直连不带代理头，保持原来的免密体验。页面 JS 从 URL 读取 `k` 并记入 sessionStorage，WebSocket 重连自动带上 `?k=`
- **手机端**：无需改动连接方式 —— 浏览器直接打开公网地址；Android App（v1.3.0 / 现 v1.4.0）把公网地址粘贴进地址栏点「连接地址」即可（同时修掉：带 `?k=` 查询串的地址不再被错误补 `/`；提示语改为「…或粘贴公网地址」）
- **实测**（手机**关闭 Wi-Fi 走 4G/5G**）：App 粘贴公网地址 → 约 4s 出画面（`/ws?k=…` 握手成功、`clients: 1`、画面按手机分辨率调整到 1920px）；点屏幕 → 服务端收到 `click` 坐标；公网无令牌 GET = 403、带令牌 = 200；WebSocket 无令牌 403、带令牌正常收帧（约 67KB/帧）与回车事件；打包后 exe 内含 cloudflared 资源，`app.core.config` = 0.6.0
- 新增/改动文件：`app/core/remote_tunnel.py`（隧道进程管理 + 地址解析 + 自动重连）、`app/ui/page_reverse.py`（远程访问复选框 / 公网地址行 / 复制 / 日志）、`app/core/reverse_server.py`（access_token 鉴权 + 页面 JS 带 k）、`app/core/config.py`（`reverse_remote` 默认项、`APP_VERSION=0.6.0`）、`android/`（App 1.3.0 / versionCode 4）

### v0.5.1 · 蓝牙清晰度整改（1440px WebP + 增量更新）

- **背景**：v0.5.0 蓝牙档为了跟手压到 800px / JPEG q34，用户反馈「界面太模糊，基本无法分辨」
- **实测带宽**：蓝牙 RFCOMM 裸链路持续吞吐约 **60~70 KB/s**（手机刚启动/忙碌时 ~22 KB/s）；分块大小（1~16KB）对吞吐影响很小
- **编码对比**（真实桌面帧）：同观感下 **WebP 体积只有 JPEG 4:4:4 的 1/2 左右**，小字明显更锐利；1440px WebP q58 整帧约 53KB，1280px q55 约 44KB
- **新协议（PHU1 增量更新）**：
  - 首个客户端 / 分辨率变化 → 发 **整帧 WebP**（1440px / q58，约 45~55KB）
  - 之后每帧与客户端当前画面做 **64×64 块灰度差分**（阈值 2.5），只把变化的块合并成矩形、逐个编码成小 WebP 拼成 `PHU1` 补丁包（`"PHU1" + u16 数量 + N×(x,y,w,h,u32 len)+WebP`），通常 **0.2~3.6KB**
  - 变化面积 >50% 或补丁 >24KB → 退回整帧 WebP（滚动/切窗场景，约 50~56KB）
  - 画面无变化 → **不发任何字节**；整帧超 64KB 自动降质量编码（35~58 自适应），画面变简单再回升
  - 页面端按序应用补丁（canvas `drawImage` 局部重绘）；收到整帧时丢弃积压的旧补丁，天然合并、保证跟手
- **实测**：首帧 WebP ~48~54KB；输入/点击补丁 0.2~3.9KB，服务端处理 60~250ms，tap 输入到服务端 350~490ms（与 v0.5.0 同量级）；滚动/拖拽退回整帧 55KB；真机截图小字清晰可辨
- 服务端改动：`screen_capture.py` LANCZOS 缩放 + `capture_image()` 返回独立副本；`reverse_server.py` 移除旧 32×18 签名/JPEG 省流逻辑，新增 `_capture_image/_encode_full/_encode_webp/_changed_rects/_build_patch` 与 PHU1 解析
- 旧的 v0.5.0 蓝牙档参数（800px/q34/2fps/JPEG）与文案（「省流档」）已全部替换为「蓝牙清晰档」

### v0.5.0 · 蓝牙模式专项优化（遮挡 + 延时，保留）

- **蓝牙模式不再被 App 界面遮挡**：
  - 修掉断线瞬间整屏不透明连接面板（`#F0070A0F`）重新盖回电脑画面的问题：蓝牙隧道断开时保留当前画面，只在**顶部显示一条小提示**「蓝牙连接中断，正在自动重连…（点此打开连接页）」，不再遮挡/打断操作
  - **蓝牙断线自动重连**：断线后自动重连（0.4s 起、指数退避，最多 6 次，前 3 次直接走上次成功的 RFCOMM 通道，实测 1.5s 内连回并自动刷新画面）；只有连续失败才交还用户手动选择
  - 记住上次成功的**蓝牙通道号**（`last_bt_channel`），二次连接/重连跳过长超时的 UUID 探测（原来每次重连要 10~30s）
  - `onBtConnected` 后立即 `hideSystemBars()`（含 300ms 复补），不再等页面加载完才隐藏系统栏；蓝牙连接时 `btBanner` 等 View 操作统一 post 到主线程（修复重连线程里操作 View 导致的崩溃）
- **蓝牙操作延时从「十几秒」降到约 0.45 秒**（实测）：
  - 根因：蓝牙 RFCOMM 实测转发带宽只有约 **28~60 KB/s**，而原画质每帧 ~150 KB（1920px / q65 / 10fps），带宽被帧占满 → 发送背压、帧积压成「突发几帧停十几秒」，点击指令排在积压字节后面 20 秒都到不了电脑，严重时隧道被拖断（`ConnectionAbortedError 10053`）
  - **服务端蓝牙清晰档**（`ReverseServer.set_low_bandwidth`，蓝牙隧道有客户端时由页签自动开启，断开自动恢复 Wi-Fi 画质）：v0.5.0 原为 800px/q34 JPEG 2fps 省流；v0.5.1 已升级为 **1440px WebP + 变化区域增量更新**（见上）。保留：**画面没变化就不发送**、**令牌桶按 44 KB/s 字节预算限速**、发送带 2s 超时，堵住就丢帧不排队、**任何点击/拖拽/按键立即补发一包**
  - **手机端隧道 `BtTunnel` 加固**：反射开启 RFCOMM 写超时（5s），写超时/失败即主动关隧道交由上层重连（输入不再无限排队）；本地→蓝牙分块 8KB→4KB；电脑→本地写后 flush
  - 实测：`input tap` 延时 **0.39~0.49s**（之前 >20s），连续滑动 17 个 move 事件 0.3s 内全部到达；画面清晰可读

### 手机控制电脑 · Android App

- 原生 App「手机控制电脑」（`android/手机控制电脑.apk`，约 38 KB，**v1.4.0 / versionCode 5**，minSdk 26 / targetSdk 34）
- **Wi-Fi 自动发现**：打开 App 自动并发扫描局域网内的电脑 8765 端口（HTTP 校验确认是 PhoneHost 服务），发现即连
- **蓝牙直连（无需同一 Wi-Fi）**：
  - 桌面端勾选「蓝牙直连（手机 App）」后监听 RFCOMM 通道（自动挑空闲通道 4~15，并开启可发现）
  - App 列出已配对设备；「搜索附近蓝牙」主动发现电脑并一键配对（`createBond`）后自动连接
  - **换电脑后搜不到/连不上（v1.4.0）**：搜索前先取消对旧电脑的自动连接/断线重连、搜索期间暂停自动连接；支持在地址栏直接输入电脑屏幕显示的蓝牙地址（`AA:BB:CC:DD:EE:FF`）点「连接地址」直连；监听 `DISCOVERY_FINISHED` 在无结果时提示 Win11「蓝牙设备发现=高级」或手动输入 MAC
  - App 记住上次成功的设备，优先连接，加快首次出画面
  - **蓝牙数据隧道**：App 在手机本地 `127.0.0.1:8765` 起代理，把 HTTP / WebSocket 字节经 RFCOMM 多路复用隧道转发到电脑端页面服务 —— 没有同一 Wi-Fi 也能完整看到画面并触控（已真机实测）
- **连接后界面自动隐藏（v0.4.0 改进）**：连上后整个 App 界面（连接面板 + 工具栏）自动从画面消失，屏幕上只剩电脑桌面，只在**屏幕顶部正中**留一条 56×4px 的细拉手；**从屏幕顶部向下滑动**即可把工具栏从顶部拉出，5.2 秒无操作自动收回；工具栏按钮更紧凑（状态缩为绿点，一行放得下：键盘/按键/右键/旋转/铺满/全屏/退出）；轻点拉手也能展开；点在画面顶部其它位置仍是正常左键点击（不吞点击）
- **修掉「连上后被 App 界面盖住」**：原来 Wi-Fi 已连上后，1.6 秒后的蓝牙扫描仍会 `setStatus(connectPanel.setVisibility(VISIBLE))` 把整个连接面板重新浮在画面上；现在任何已连接状态下都不会再弹面板，连接成功还会把面板从视图树移除；`onBtConnected` 也不会覆盖已建立的 Wi-Fi 连接
- **手势导航不冲突**：WebView 顶部 52dp 设为系统手势排除区 + 触摸顶部时立即重新隐藏系统栏 + 系统栏露头即收回，从顶部下拉工具栏不会被系统通知栏抢走；实测 vivo Y200t 物理像素 y≤100 起滑仍会被系统通知栏抢走、y≥180 正常，因此拉手下移到顶边下 48px（144 物理 px），从拉手处向下滑既展开工具栏又不带出系统栏
- **高延迟 Wi-Fi 也能自动发现**：探测超时放宽（建连 500ms / 读响应 900ms / 总等待 2.6s），实测手机到电脑 RTT 145ms 时也能发现；蓝牙自动尝试改为等 Wi-Fi 发现结束后再启动，不再抢占 Wi-Fi 连接
- **退出**：返回键直接退出并结束任务；工具栏「退出」按钮同理（`finishAndRemoveTask`）
- 连接引导面板（深色玻璃风）：状态提示、手动输入电脑地址、搜索附近蓝牙、已配对设备列表
- 权限：Android 12+ 申请 附近的设备（BLUETOOTH_CONNECT / BLUETOOTH_SCAN）+ 定位（部分机型搜索必需）；旧系统用 BLUETOOTH / 定位

### 手机控制电脑 · 页面（浏览器 / App 内共用）

- **画布渲染（canvas + createImageBitmap）**：新帧到达时若上一帧还在解码，直接丢弃旧帧只画最新一帧，跟手不积压，操控更丝滑
- **低点击延迟**：单/双击判定窗口 230ms → 170ms，双击阈值 330ms → 300ms，单击更跟手
- **界面**：顶部居中毛玻璃胶囊工具栏（`backdrop-filter` 模糊 + 饱和 + 内高光 + 柔和投影）、圆角胶囊按钮、激活态渐变高亮、底部按键条/输入框同风格毛玻璃；App 模式下工具栏自动收起滑出屏幕顶部，顶部留 56×4px 细拉手提示可下拉，展开/收起带 `cubic-bezier` 滑入滑出过渡；拉手下移至**屏幕顶边下 48px**（避开 vivo 等机型的系统通知栏下拉手势区），下拉识别阈值 98px
- 在电脑上启动本地服务（默认端口 8765），界面显示 **访问网址 + 二维码**
- **按手机分辨率自适应铺满**：页面把视口宽高、DPR、旋转角上报服务端，服务端按需调整抓屏宽度（上限可设，默认 1920）
- **横竖屏自适应**：
  - 「旋转:自动」——竖屏时电脑桌面自动旋转 90° 铺满竖屏；横屏正常方向铺满
  - 「旋转」按钮循环 自动 / 0° / 90° / 270°（记住设置）；「铺满」切换 裁边铺满 / 完整显示（留黑边）
  - 「全屏」按钮调用浏览器全屏并尝试锁定横屏（App 内已自动沉浸全屏）
- **手势**：轻点=左键；双击=双击；长按≈0.5s=右键；双指轻点=右键；「右键」按钮进入右键模式后点任意位置=右键；单指按住拖动=按住拖拽；双指上下滑动=滚轮
- 页面工具栏：「键盘」输入文字回车发送（支持中文，空回车=退格）；「按键」回车/退格/Esc/Tab/Del/方向键（扩展键带 `EXTENDEDKEY`）
- 画面参数可调：帧率（默认 10 fps）、JPEG 画质（默认 65）、最大宽（默认 1920）、端口；「按手机分辨率自适应画面」默认开
- **USB 直连**：`adb reverse` 把电脑端口转发到手机 `127.0.0.1`（需手机已开 USB 调试）

### 电脑控制手机（scrcpy）

- 自动发现 USB 连接的 Android 设备（`adb devices`），显示型号 / Android 版本 / 分辨率 / 电量
- **每 2 秒自动轮询**：插上手机 / 打开 USB 调试后自动识别并自动开始投屏
- **未开 USB 调试时的智能提示**：WPD/MTP 识别已连接手机，按品牌（vivo/小米/华为/OPPO/三星/通用）弹出「开启指南」；指南对话框打开期间每 1.5 秒自动检测，开好后提示「设备已就绪」并一键投屏
- 四档画质预设：高清（原始 · 8M）、均衡（1080p · 4M）、流畅（720p · 2M · 60fps）、省电（720p · 1M · 30fps）
- 投屏选项：保持唤醒、投屏后关闭手机屏幕；无线连接向导（Android 11+ 无线调试配对+连接）；实时运行日志

### 桌面端界面（v0.3.0 视觉升级）

- 深色渐变层次：侧边栏纵向渐变、导航选中横向渐变、卡片轻微渐变 + 14px 圆角、主按钮纵向渐变
- 复选框改用自绘圆角方框图标（未选空心 / 选中蓝底白勾 / 悬停 / 禁用四态），修复深色主题下未选中态被误画成实心块的问题
- 日志使用 Cascadia Mono / Consolas 等宽字体；窗口默认 1160×720

## 运行要求

- Windows 10/11 x64，蓝牙 4.0+（用蓝牙直连时），手机与电脑已完成蓝牙配对
- 手机与电脑（浏览器方式）：同一局域网 Wi-Fi，或 USB 数据线 + USB 调试
- **远程访问（公网）**：电脑能上网（外网 HTTPS / SSH 出站可达）；手机能上网（任意 Wi-Fi / 4G / 5G）即可，无需同一网络；系统需有 OpenSSH 客户端（Windows 10/11 自带 `C:\Windows\System32\OpenSSH\ssh.exe`）
- Android App：Android 8.0+（minSdk 26）
- 电脑控制手机：Android 5.0+（建议 7.0+），开启「开发者选项 → USB 调试」

## 使用

### 手机控制电脑（App，推荐）

1. 打开 `dist/手机主机管家.exe` → 左侧「手机控制电脑」
2. 勾选「蓝牙直连（手机 App）」（默认已勾选）→ 点「启动服务」，日志出现「蓝牙直连已就绪：<电脑蓝牙名> (<MAC>) 通道 N」
3. 手机安装并打开 `android/手机控制电脑.apk`（v1.3.0）
   - **同一 Wi-Fi**：自动发现电脑并连接（约 1~2 秒）
   - **无 Wi-Fi / 蓝牙**：在 App 里点「搜索附近蓝牙」→ 列表出现电脑蓝牙名 → 点「配对并连接 …」→ 手机上点「配对」→ 自动连接
4. 连上后自动全屏，App 界面全部收起，只在**屏幕顶部正中（顶边下方约 48px 处）留一条细拉手**——**从这条拉手处向下滑动**（或轻点拉手）即可拉出工具栏（键盘/按键/右键/旋转/铺满/全屏/退出），5 秒无操作自动收回
5. 触控电脑；**返回键**或工具栏「退出」直接退出 App
6. 首次运行如弹出蓝牙/定位权限，请允许

### 远程控制（公网，双方能上网即可）

1. 电脑上勾选「远程访问（公网，双方能上网即可）」，点「启动服务」
2. 等待几秒，界面「公网地址」行出现 `https://xxxx.serveousercontent.com/?k=<令牌>&serveo-skip-browser-warning=true`（日志同步提示「公网隧道已建立（serveo.net）」），二维码也自动切换为该公网地址；点右侧「复制」可复制地址
3. 手机（**Wi-Fi、4G、5G 任意网络**）：
   - App：把公网地址粘贴到地址栏 → 点「连接地址」，几秒后出画面；或
   - 浏览器：直接打开公网地址（或扫桌面二维码）
4. 地址里的 `k=<令牌>` 是随机访问令牌：**没有令牌的人访问一律 403**，请勿公开分享；更换网络 / 窗口刷新后公网地址不变
5. 隧道进程中途断开会自动重连（serveo → localhost.run → pinggy → cloudflared 依次尝试，最多 3 轮）；若全部失败会提示「公网隧道暂时不可用」，此时局域网 / 蓝牙方式仍可用
6. 点「停止」会连同公网隧道一起关闭

> 说明：公网地址由临时隧道服务提供（随机子域、可能变化）；serveo 的浏览器警告页已用 `serveo-skip-browser-warning=true` 自动跳过。

### 手机控制电脑（浏览器扫码，免安装）

1. 打开 exe →「手机控制电脑」→ 点「启动服务」，得到二维码和网址（如 `http://192.168.1.4:8765/`）
2. 手机连同一 Wi-Fi，扫码或浏览器打开网址即可（竖屏自动旋转铺满；点「全屏」隐藏地址栏）
3. 手势：轻点=左键，双击=双击，长按=右键，双指轻点=右键，拖动=按住拖拽，双指滑动=滚轮
4. 首次启动若弹出 Windows 防火墙提示，请勾选「专用网络」并允许访问
5. 没有 Wi-Fi：勾选「USB 直连」并连上手机（需开 USB 调试）后启动服务，手机浏览器打开 `http://127.0.0.1:8765/`
6. 不同网络（公网）：勾选「远程访问（公网）」后按上文「远程控制」步骤操作
7. 点「停止」结束服务（关闭程序也会自动停止）

### 电脑控制手机（scrcpy）

1. 双机连接 USB 数据线，手机弹窗允许 USB 调试
2. 「电脑控制手机」页签：选设备 → 选画质 → 点「开始投屏」（插上手机也会自动识别并投屏）
3. scrcpy 窗口弹出后直接用电脑键鼠操作手机（右键=返回，中键=主页，滚轮=上下滑动）
4. 关闭 scrcpy 窗口或点「断开」结束投屏

## 从源码运行 / 打包

```bash
# 依赖
python -m pip install PyQt5 Pillow websockets qrcode

# 直接运行
python main.py

# 打包单文件 exe（PyInstaller 6.x）
python -m PyInstaller --noconfirm --clean --onefile --windowed \
  --name "手机主机管家" \
  --icon "$PWD/app/resources/icon.ico" \
  --add-data "$PWD/vendor/scrcpy;scrcpy" \
  --add-data "$PWD/app/resources;resources" \
  --add-data "$PWD/vendor/cloudflared;cloudflared" \
  --add-data "$PWD/vendor/ssh;ssh" \
  --hidden-import websockets.asyncio.server --hidden-import websockets.http11 \
  --hidden-import websockets.datastructures \
  --hidden-import qrcode --hidden-import qrcode.image.pil \
  --paths "$PWD" \
  --distpath "$PWD/dist" --workpath "$PWD/tmp/build" --specpath "$PWD/tmp" \
  "$PWD/main.py"
```

Android App（纯命令行构建，无需 Gradle，需 Android SDK build-tools 37 + JDK 11+）：

```bash
export PHONEHOST_KS_PASS=你的密钥库口令   # 必填：签名密钥库口令（勿写进仓库）
bash android/build_apk.sh
# 产物：android/手机控制电脑.apk（v2 签名；keystore 首次自动生成在 android/phonehost.keystore）
```

## 目录结构

```
app/
  core/
    adb.py            # adb 封装：查找、命令、设备发现、无线配对/连接、reverse 端口转发
    scrcpy_runner.py  # scrcpy 进程管理：定位 exe、参数拼装、日志与退出
    config.py         # 配置持久化（%APPDATA%\PhoneHost\config.json，含 reverse_bluetooth）
    device_probe.py   # MTP/WPD 设备探测、品牌识别与开启 USB 调试步骤
    screen_capture.py # GDI BitBlt 抓屏 + JPEG 编码（ctypes）
    input_inject.py   # SendInput 键鼠/文本注入（ctypes）
    reverse_server.py # 本地 HTTP + WebSocket 服务：内嵌页面、推送画面、回传触控、/cast 代理与投屏 RPC 桥
    cast_server.py    # 电视投屏：DLNA MediaServer + SSDP 发现 + /cast 控制页 + 视频分块上传/Range 拉流 + UPnP/Dial 投屏 + adb 电视遥控/电视管理（装/卸/清缓存）+ 视频投电视全屏适配（ffmpeg）
    remote_tunnel.py  # 公网远程访问隧道：ssh 反向隧道（serveo/localhost.run/pinggy）+ cloudflared 兜底
    tunnel_server.py  # 蓝牙 RFCOMM 多路复用隧道服务端（手机无 Wi-Fi 也能用）
  ui/
    main_window.py    # 主窗口 + 侧边栏导航
    page_scrcpy.py    # 「电脑控制手机」页签
    page_reverse.py   # 「手机控制电脑」页签（含蓝牙直连 / 远程访问（公网）开关）
    page_cast.py      # 「电视投屏」页签（DLNA 媒体库 / 设备发现 / adb 遥控 / 电视管理 / 全屏适配模式 / 投屏控制页二维码）
    usb_debug_dialog.py # USB 调试开启指南（自动检测）
    wireless_dialog.py# 无线连接向导
    styles.py         # 深色渐变主题样式 + 自绘复选框图标
  resources/          # 图标与复选框图标（chk_*.png）
android/
  AndroidManifest.xml
  build_apk.sh        # 一键命令行构建 APK
  src/com/phonehost/remote/
    MainActivity.java # App 主界面：Wi-Fi 自动发现、蓝牙连接、WebView 壳、JS 桥
    BtTunnel.java     # 手机端蓝牙隧道代理（127.0.0.1:8765 → RFCOMM）
  res/                # 图标、主题、字符串
  手机控制电脑.apk     # 构建产物
vendor/scrcpy/        # 内置 scrcpy 3.3.3 (Windows x64)
vendor/cloudflared/   # 内置 cloudflared 2026.12.2 (远程访问兜底隧道)
vendor/ssh/           # 内置 OpenSSH 9.5p1 ssh.exe / ssh-keygen.exe / libcrypto.dll（公网隧道用，目标机没装 ssh 也能用）
main.py               # 入口
dist/手机主机管家.exe  # 打包产物
```

## 技术说明

- 桌面端：Python 3.13 + PyQt5 5.15 + PyInstaller 6（单文件，内置 scrcpy 3.3.3 及 adb）
- 投屏引擎（电脑控制手机）：scrcpy 3.3.3（免 root，通过 adb 临时推送 server）
- 手机控制电脑：Python 线程内 asyncio + `websockets 17`；同端口 `GET /` 返回内嵌 HTML，`/ws` 推送二进制 JPEG 帧并接收 JSON 触控消息；抓屏 GDI `BitBlt`（top-down DIB），输入 `SendInput`（含 `KEYEVENTF_UNICODE` 中文、`KEYEVENTF_EXTENDEDKEY` 扩展键）
- 蓝牙：Windows Winsock `AF_BTH` / `BTPROTO_RFCOMM` 监听通道 4~15（需 `BLUETOOTH_FIND_RADIO_PARAMS` 结构体 + MAC 倒序为 MSB 顺序才能 bind）；手机端先试标准 SPP UUID、自定义 UUID，再反射 `createRfcommSocket(ch)` 通道 4~15。桌面端启动时强制开启并 20s 守护蓝牙可发现状态（`BluetoothEnableIncomingConnections` → `BluetoothEnableDiscovery` → `BluetoothIsDiscoverable` 校验）
- 蓝牙隧道帧格式（单字节类型 + 4 字节大端长度 + 载荷）：`H` 握手 / `O` OPEN(cid+端口) / `D` DATA(cid+字节) / `C` CLOSE(cid)；电脑端按 cid 建到 `127.0.0.1:8765` 的 TCP 连接并双向转发
- 远程访问（公网）：`remote_tunnel.py` 起 `ssh -tt -F NUL -R 80:127.0.0.1:<端口>` 反向隧道（serveo.net → pinggy.io → localhost.run，serveo 443 兜底，最后用内置 cloudflared），独立读线程从输出解析 `https://…` 公网地址；内置 `vendor/ssh/ssh.exe`、`ssh-keygen.exe`、`libcrypto.dll`（`_MEIPASS/ssh/`），首次自动用**纯 Python** 生成专用 `tunnel_ed25519` 密钥（不依赖 ssh-keygen.exe，规避云电脑 DLL 冲突）；`_find_ssh` 先跑 `ssh -V` 验证候选可用，坏 ssh 自动换候选 / 退 cloudflared；`main.py` 与隧道启动前 `SetErrorMode` 抑制加载失败模态框；`ReverseServer.access_token` 校验公网代理请求（`X-Forwarded-For`/`CF-Connecting-Ip` 等）的 `?k=` 令牌，缺失即 HTTP 403 / WS 1008；页面 JS 从 URL 取 `k` 存 sessionStorage 并拼到 `wss://…/ws?k=`
- 公网隧道流控：识别隧道客户端后自动切低带宽档（1280px WebP q55 + PHU1 增量补丁、4fps、单帧 ≤48KB），页面每画完一帧回 `ack`，服务端 1 帧在途窗口 + 3s 超时丢旧帧，6s 无 ack 的旧缓存页面自动降级为 22KB/s 字节预算，避免 ssh 通道积压导致「能操作但画面不动」
- 电视投屏：`cast_server.py` 用标准库 `ThreadingHTTPServer` 起在 `0.0.0.0:8654`，同时做 DLNA MediaServer（SSDP `239.255.255.250:1900` + ContentDirectory/ConnectionManager SOAP）与 `/cast` 控制页；SSDP 发现本机作为搜索方向子网 `.255` + 组播发 M-SEARCH，抓设备描述解析 `friendlyName/modelName` 并解析 AVTransport/RenderingControl 的 controlURL 与 SCPD 动作；视频直推上传落盘在 `%TEMP%/phonehost_cast/<grantId>.bin`，`publish` 进媒体库后电视按 Range 拉流；adb 通过随包 adb 连 `ip:5555`，`pm list packages -3` + `dumpsys package` 取 App 列表、`monkey` 启动、`input keyevent` 发按键
- 电视管理（v0.6.5）：adb `dumpsys diskstats` / `df /data` 读存储与缓存；`pm list packages -3` 列用户 App；`adb install -r` 装 APK（`INSTALL_FAILED_UPDATE_INCOMPATIBLE` 时先卸载再装）；卸载 / 清缓存 / 清除数据分别用 `adb uninstall` / `pm uninstall --user 0`、`am force-stop` + `pm clear --cache-only`（超时兜底提示改 `pm clear` 清除数据）、`pm clear`；一键清全部缓存用 `pm trim-caches 999G`
- 视频投电视全屏适配（v0.6.5）：`CastServer.fit_video_to_tv()` 用 ffmpeg 探测分辨率并用 `scale/crop/boxblur/overlay` 或 `-c copy -aspect` 生成适配副本缓存到 `%TEMP%/phonehost_cast_fit/`；电视分辨率用 adb `wm size`（在线时）否则 1920×1080；ffmpeg 为可选依赖（未找到时按原比例播放）
- 电脑控制手机全屏（v0.6.5）：`ScrcpyOptions` 支持 `--fullscreen`、`--window-borderless`、`--display-orientation 90`；主屏分辨率用 Win32 `EnumDisplaySettingsW` 读取（非 DPI-aware 的 `GetSystemMetrics` 在 150% 缩放下只有逻辑分辨率）
- 打包版在 150% DPI 屏幕下按可用区域缩放窗口，内容区可滚动
- **Win11 蓝牙可发现性**：设置 → 蓝牙和其他设备 → 设备 → 「蓝牙设备发现」默认「默认」会隐藏非常见设备，需改为「**高级**」（对应 `HKCU\Software\Microsoft\Windows\CurrentVersion\Bluetooth\AdvancedDiscoveryMode=1`）；同时确认「更多蓝牙设置 → 允许蓝牙设备查找此电脑」已勾选
