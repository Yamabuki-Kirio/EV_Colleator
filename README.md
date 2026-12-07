# EV_Colleator

<p align="center">
  <img src="assets/brian_28_windows.gif" alt="You have 28 windows of porn playing simultaneously?" width="480">
</p>

> **Brian:** *"You have 28 windows of porn playing simultaneously?"*  
> **Chris:** *"Sometimes, I pretend I'm at the security desk at the mall, and everyone at the mall is banging each other."*  
> —— 《恶搞之家》（*Family Guy*）S17E10 *Hefty Shades of Gray*

**是的，这个项目实现了同时看29个视频，理论更多(**

---

> “小红车一个一个点视频太麻烦了，而且不能随机播放和简单的多开视频，也不能收藏本地视频，也不能按标签筛选。”

一个轻量化、零前端外部依赖的本地多媒体与可执行程序 Web 画廊工具。适合整理和浏览 **Steam Workshop / Wallpaper Engine（小红车）** 或任意分目录存放的本地视频与独立可执行应用（EXE），并支持 **无限多开视频播放**、**Web Audio 实时空间声道** 与 **大文件高码率流畅传输**。

---

## 前端效果演示

- **纯静态交互演示页**：[docs/index.html](docs/index.html)（下载或克隆仓库后直接用浏览器双击即可运行，无需 Python 后端）
- **GitHub Pages 在线地址**：https://yamabuki-kirio.github.io/EV_Colleator/ （可在仓库 `Settings -> Pages -> Deploy from a branch` 中选择 `main` 分支的 `/docs` 目录一键开启在线访问）
- **演示说明**：演示页内置基于浏览器原生 `Canvas + captureStream` 与 `Web Audio` 的实时合成视频流与声道音频，可直接体验 **多开悬浮窗、横竖屏混合视频墙、拖拽窗体实时切换左右声道、标签/搜索/排序、收藏屏蔽与统计面板** 等全部界面交互。

---

## 核心特性

### 1. 智能扫描与元数据解析
- **自动分类识别**：自动扫描上级目录（或通过环境变量 `GALLERY_BASE_DIR` 指定的任意目录）下的所有子文件夹，识别顶层视频（`.mp4` / `.avi` / `.mov` / `.mkv` / `.webm`）及可执行程序（`.exe`）。
- **EXE 智能主程序筛选**：自动过滤崩溃上报器、解压工具、运行时组件等辅助进程，结合目录层级与命名规则挑选主程序，并自动跳过通用容器目录名提取展示名称。
- **Wallpaper Engine `project.json` 支持**：自动读取工坊目录下的 `project.json`，提取真实标题、官方 `preview` 预览图、主文件与标签；缺少预览图的视频由后台线程使用 OpenCV 自动抽取非黑屏关键帧生成缓存缩略图。

### 2. 无限多开视频与真实比例自适应
- **自由悬浮窗 & 全屏视频墙双模式**：
  - **悬浮窗模式**：可同时打开任意数量的视频窗口并自由拖拽、缩放，画廊主界面仍可继续浏览、检索或追加视频。
  - **视频墙模式（`🧱 视频墙`）**：全屏自适应行排布，将混合横屏（`16:9`）、竖屏（`9:16`）、方形的视频按各自真实分辨率无缝拼排，不裁剪、不留黑边，支持平滑纵向滚动。
- **真实分辨率自适应**：读取 `videoWidth × videoHeight` 后自动贴合视频原比例，缩放手柄默认锁定原宽高比（按住 `Shift` 可自由缩放），支持一键 `⊡` 重置比例与 `⊞ 自动平铺`。

### 3. Web Audio 实时空间声道
- **多视频同时发声**：支持多个视频窗口同时播放音频，并通过共享 `DynamicsCompressorNode` 动态压缩限幅器防止多路混音削波爆音。
- **按屏幕位置分配左右声道**：每个多开窗口挂载独立的 `StereoPannerNode`，拖拽、自动平铺或视频墙排版时根据窗口水平位置实时计算左/中/右声道分配（窗口标题栏实时显示 `◀ Lxx` / `● C` / `Rxx ▶`），支持三档分离强度调节（`柔和分离` / `标准分离` / `强力左右`）及单窗 `🎧 独奏`。

### 4. 大体积 / 高码率视频流畅优化
- **10 端口本地回环流池**：自动在 `127.0.0.1` 上启动 10 个并发流媒体端口分担请求，突破浏览器单域名 6 条 TCP 连接限制，支持最多 60 路并发缓冲区。
- **高速全范围流式传输**：完整支持 RFC 7233 `Range` 区间与后缀 Range（加速末尾 `moov` 元数据加载）、`HEAD` 请求、`ETag` 缓存与 `1 MB` 大块直写推流。
- **GPU 合成与流畅模式（`🚀 流畅: 开`）**：使用纯 GPU `translate3d` 定位与 `contain` 隔离，移除视频上层全屏模糊滤镜；视频墙下自动隐藏背景缩略图、隐藏非悬停原生控件，并通过 `IntersectionObserver` 自动暂停滚出视口的视频以节省硬件解码通道；内建基于 `getVideoPlaybackQuality()` 的高负载提示。

### 5. 现代化画廊管理与交互
- 实时关键词搜索（按 `/` 快捷键快速聚焦）、标签聚合栏（可展开/折叠）、多维度正倒序排序、网格/列表视图切换与卡片尺寸调节、暗/亮双主题。
- 支持 **收藏**、**屏蔽**、**最近打开历史**、**磁盘占用 Top 20 统计**，以及通过 `Ctrl+V` 剪贴板粘贴或本地选图上传自定义封面。
- 详情面板支持直接调用系统默认播放器、启动 EXE、或打开资源管理器并选中目标文件。

---

## 环境要求与安装

- **系统**：Windows 10 / 11（依赖 `explorer /select,` 与 `os.startfile` 等 Windows 本地交互）
- **Python**：Python 3.10+

安装依赖：

```bash
pip install -r requirements.txt
```

如需使用 `--standalone` 独立桌面窗口模式，请额外安装 `pywebview`：

```bash
pip install pywebview
```

---

## 使用方法

### 方式一：放入媒体目录直接运行（推荐）

将本项目文件夹放在包含多个资源子目录的父目录中，例如：

```text
MediaRoot/
├── EV_Colleator/           # 本项目所在文件夹
│   ├── gallery_server.py
│   ├── 启动画廊.bat
│   └── ...
├── ItemFolder_A/
│   ├── video.mp4
│   └── preview.jpg
└── ItemFolder_B/
    ├── project.json
    └── app.exe
```

双击 `启动画廊.bat` 或在命令行运行：

```bash
python gallery_server.py
```

### 方式二：通过环境变量指定扫描目录

无需移动项目位置，通过 `GALLERY_BASE_DIR` 指定任意媒体根目录：

```powershell
$env:GALLERY_BASE_DIR = "D:\MyMedia"
python gallery_server.py
```

### 独立窗口模式

```bash
python gallery_server.py --standalone
```

---

## 快捷键与操作提示

| 场景 | 按键 / 操作 | 功能 |
|---|---|---|
| 主画廊 | `/` | 聚焦搜索框 |
| 主画廊 | `Esc` | 关闭弹窗 / 抽屉 / 退出视频墙（保留悬浮窗） |
| 单视频播放器 | `Space` | 播放 / 暂停 |
| 单视频播放器 | `[` / `]` | 上一个 / 下一个视频 |
| 单视频播放器 | `R` / `L` / `F` | 随机切换 / 循环开关 / 全屏 |
| 多开悬浮窗 | 拖拽右下角（按住 `Shift`） | 等比缩放（自由比例缩放） |

---

## 隐私与安全说明

- **仅限本地回环**：HTTP 服务与流媒体端口均严格绑定 `127.0.0.1`，不向局域网或公网开放。
- **路径穿越校验**：所有文件读取、视频流与预览接口均通过 `safe_resolve()` 校验，拒绝越界路径访问。
- **个人数据隔离**：运行过程中生成的 `user_data.json`（收藏、历史、屏蔽）、`thumbnails/`（自动缩略图）和 `covers/`（自定义封面）均保存在本地且已配置在 `.gitignore` 中，不会被提交到 Git 仓库。
