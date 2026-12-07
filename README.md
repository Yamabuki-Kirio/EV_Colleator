<div align="center">

# EV_Colleator

<p>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?logo=windows&logoColor=white" alt="Windows 10/11">
  <img src="https://img.shields.io/badge/Frontend-Zero%20Deps-10B981" alt="Zero Frontend Dependencies">
  <a href="https://yamabuki-kirio.github.io/EV_Colleator/"><img src="https://img.shields.io/badge/Live%20Demo-GitHub%20Pages-F43F5E" alt="Live Demo"></a>
</p>

<p>
  <a href="#%EF%B8%8F-在线效果演示">在线演示</a> ·
  <a href="#-功能亮点">功能亮点</a> ·
  <a href="#-快速开始">快速开始</a> ·
  <a href="#%EF%B8%8F-启动参数与环境变量">配置参数</a> ·
  <a href="#%EF%B8%8F-快捷键与多开操作">操作说明</a> ·
  <a href="#-常见问题-faq">常见问题</a>
</p>

<p>
  <img src="assets/brian_28_windows.gif" alt="You have 28 windows of porn playing simultaneously?" width="480">
</p>

</div>

> **Brian:** *"You have 28 windows of porn playing simultaneously?"*  
> **Chris:** *"Sometimes, I pretend I'm at the security desk at the mall, and everyone at the mall is banging each other."*  
> —— 《恶搞之家》（*Family Guy*）S17E10 *Hefty Shades of Gray*

**是的，这个项目实现了同时看29个视频，理论更多(**

---

> “小红车一个一个点视频太麻烦了，而且不能随机播放和简单的多开视频，也不能收藏本地视频，也不能按标签筛选。”

一个轻量化、零前端外部依赖的本地多媒体与可执行程序 Web 画廊工具。适合整理和浏览 **Steam Workshop / Wallpaper Engine（小红车）** 或任意分目录存放的本地视频与独立可执行应用（EXE），并支持 **无限多开视频播放**、**Web Audio 实时空间声道** 与 **大文件高码率流畅传输**。

---

## 🖥️ 在线效果演示

- **GitHub Pages 在线访问**：https://yamabuki-kirio.github.io/EV_Colleator/
- **本地离线查看**：克隆或下载后直接双击打开 [docs/index.html](docs/index.html)（无需启动 Python 后端）

> 演示页通过浏览器原生 `Canvas + captureStream` 与 `Web Audio` 实时合成视频画面与立体声音景，可零配置直接体验 **多开悬浮窗、横竖屏混合视频墙、拖拽窗口听左右声道变化、标签/搜索/排序、收藏屏蔽与统计面板**。

---

## ✨ 功能亮点

| 模块 | 核心能力 |
|---|---|
| **智能扫描与识别** | 自动扫描子目录顶层视频（`.mp4` / `.avi` / `.mov` / `.mkv` / `.webm`）与可执行程序（`.exe`），过滤辅助/崩溃程序并提取主程序与有意义的目录名 |
| **元数据与缩略图** | 自动解析 Wallpaper Engine `project.json`（真实标题、官方 `preview`、标签与主文件）；缺失封面的视频由后台 OpenCV 自动抽帧缓存（自动跳过黑屏） |
| **无限多开 & 视频墙** | 支持 **自由悬浮窗**（可拖拽/等比缩放）与 **全屏视频墙**（`🧱 视频墙`）；自动读取 `videoWidth × videoHeight`，混合 `16:9` / `9:16` / `1:1` / `21:9` 无黑边等比拼排 |
| **实时空间声道** | 所有多开视频可同时发声并经 `DynamicsCompressorNode` 防爆音；通过 `StereoPannerNode` 按窗口左右位置实时分配声道（`◀ Lxx` / `● C` / `Rxx ▶`），支持 3 档分离度与单窗 `🎧 独奏` |
| **高并发与大视频优化** | 10 端口本地回环流池突破浏览器 6 连接限制；完整 RFC 7233 区间与后缀 `Range`、`ETag` 缓存、`1 MB` 块直写推流；纯 GPU `translate3d` 合成与视频墙屏外自动暂停 |
| **画廊管理与交互** | 实时搜索（`/` 聚焦）、可折叠标签栏、6 维排序（含随机）、网格/列表切换、收藏/屏蔽/历史、剪贴板粘贴或选图自定义封面、磁盘占用 Top 20 统计、暗/亮双主题 |

---

## 🚀 快速开始

### 1. 环境要求
- **操作系统**：Windows 10 / 11（本地文件打开与文件夹定位调用 `os.startfile` 及 `explorer /select,`）
- **Python**：3.10 及以上版本

### 2. 获取项目与安装依赖

```bash
git clone https://github.com/Yamabuki-Kirio/EV_Colleator.git
cd EV_Colleator
pip install -r requirements.txt
```

> 可选：如需使用独立桌面窗口模式（不依赖系统浏览器），额外安装 `pywebview`：
> ```bash
> pip install pywebview
> ```

### 3. 启动画廊

**方式一：放入媒体根目录直接运行（推荐）**

将 `EV_Colleator` 文件夹放在包含多个资源子目录的父目录中，双击 **`启动画廊.bat`** 或执行 `python gallery_server.py`：

```text
MediaRoot/                    # 默认自动扫描该层级下的全部子文件夹
├── EV_Colleator/             # 本项目所在目录（自动跳过自身）
│   ├── gallery_server.py
│   └── 启动画廊.bat
├── Workshop_Item_01/
│   ├── project.json
│   ├── preview.jpg
│   └── wallpaper.mp4
└── App_Item_02/
    ├── preview.png
    └── app.exe
```

**方式二：指定任意目录运行（无需移动项目位置）**

```powershell
$env:GALLERY_BASE_DIR = "D:\MyMedia"
python gallery_server.py
```

---

## ⚙️ 启动参数与环境变量

| 类型 | 名称 | 说明 |
|---|---|---|
| 启动参数 | `python gallery_server.py` | 默认模式，扫描目录并自动在系统默认浏览器打开画廊 |
| 启动参数 | `python gallery_server.py --standalone` | 使用 `pywebview` 启动独立桌面应用窗口（私密模式，关闭窗口自动退出） |
| 启动参数 | `python gallery_server.py --browser` | 静默服务并直接打开浏览器模式 |
| 环境变量 | `GALLERY_BASE_DIR` | 指定要扫描的资源根目录路径（未设置时默认为脚本所在目录的上级目录） |
| 环境变量 | `PYTHON_EXE` | 供 `启动画廊.bat` 优先使用的指定 `python.exe` 路径 |

---

## ⌨️ 快捷键与多开操作

| 场景 | 按键 / 操作 | 功能说明 |
|---|---|---|
| **主画廊** | `/` | 快速聚焦顶部搜索框 |
| **主画廊** | `Esc` | 关闭详情/统计/历史面板；在视频墙模式下退出视频墙并保留悬浮窗 |
| **主画廊** | 右键卡片 | 打开上下文菜单（播放/运行、多开播放、外部播放器、打开文件夹、收藏、屏蔽、复制路径） |
| **单视频播放器** | `Space` | 播放 / 暂停 |
| **单视频播放器** | `[` / `]` | 切换到筛选列表中的上一个 / 下一个视频 |
| **单视频播放器** | `R` / `L` / `F` | 随机切换 / 循环播放开关 / 全屏切换 |
| **多开悬浮窗** | 拖拽标题栏 | 移动窗口位置，同时实时改变声音的左右声道平衡 |
| **多开悬浮窗** | 拖拽右下角（按住 `Shift`） | 锁定原视频比例缩放（按住 `Shift` 可自由比例缩放） |
| **多开控制坞** | `🎧 空间声道` / `🚀 流畅` | 切换声道空间化强度（柔和/标准/强力）与视频墙屏外自动暂停节能 |

---

## 📁 目录结构

```text
EV_Colleator/
├── gallery_server.py    # 核心程序（多线程 HTTP 服务 + 扫描/抽帧 + 内嵌前端）
├── 启动画廊.bat         # Windows 快捷启动脚本
├── requirements.txt     # Python 依赖清单
├── docs/
│   └── index.html       # 纯静态在线交互演示页（GitHub Pages）
├── assets/
│   └── brian_28_windows.gif
└── .gitignore           # 自动忽略本地运行产生的个人数据与缓存
```

> 运行时生成的 `user_data.json`（收藏、历史、屏蔽记录）、`thumbnails/`（视频抽帧缓存）与 `covers/`（自定义封面）均仅保存在本地并已被 `.gitignore` 排除。

---

## ❓ 常见问题 (FAQ)

<details>
<summary><b>1. 个别视频提示“浏览器无法解码（如 HEVC）”怎么办？</b></summary>

浏览器内置 `<video>` 原生支持 H.264 / VP9 / AV1 等常见编码，部分 HEVC（H.265）或特殊封装视频可能无法直接软硬解。此时播放器会自动弹出提示，点击 **📺 外部播放器** 即可一键调用本地默认播放器（如 PotPlayer / MPV / VLC）直接打开。
</details>

<details>
<summary><b>2. 同时开很多个 4K/60fps 视频时画面卡顿或提示“解码负载高”？</b></summary>

多路高码率 4K60 视频同时解码会吃满显卡硬件解码器（NVDEC/VCN/QuickSync）通道。建议保持底部控制坞中的 **🚀 流畅: 开**，或切换至 **🧱 视频墙**（自动暂停滚出视口的视频），也可暂停部分高码率 4K 窗口以释放解码通道。
</details>

<details>
<summary><b>3. 局域网其他设备能访问这个画廊吗？是否安全？</b></summary>

本工具所有服务与 10 端口并发流池均严格绑定在 `127.0.0.1` 本地回环地址，不会向局域网或公网暴露；所有文件路径均经过 `safe_resolve()` 越界校验，用户数据写入采用线程锁 + 临时文件原子替换。
</details>

<details>
<summary><b>4. 不是 Wallpaper Engine / Steam Workshop 目录能用吗？</b></summary>

可以。只要你的资源按照“根目录 → 各个子文件夹 → 视频或 EXE”的结构存放，就能开箱即用；是否存在 `project.json` 均不影响扫描、抽帧、多开与空间声道功能。
</details>
