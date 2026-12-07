#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Steam Workshop 画廊
- 视频缩略图预览，支持内置 HTML5 播放器与外部播放器打开
- EXE 智能筛选，点击直接运行或打开文件夹
- 支持 Wallpaper Engine project.json 元数据读取
- 支持浏览器模式与 pywebview 独立窗口模式 (--standalone)
"""

import base64
import hashlib
import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import cv2
from PIL import Image, ImageDraw, ImageFont

# ============================================================
# 标签自动识别规则
# ============================================================
TAG_PATTERNS = [
    # 分辨率
    (r'\b(4K)\b', '4K'),
    (r'\b(2K)\b', '2K'),
    (r'\b(1080[Pp])\b', '1080p'),
    (r'\b(720[Pp])\b', '720p'),
    (r'\b(2160[Pp])\b', '4K'),
    # 帧率
    (r'\b(60[Ff][Pp][Ss])\b', '60fps'),
    (r'\b(30[Ff][Pp][Ss])\b', '30fps'),
    # 质量/类型
    (r'\b(AI)\b', 'AI'),
    (r'\b(3D)\b', '3D'),
    (r'\b(MMD)\b', 'MMD'),
    (r'\b(2D)\b', '2D'),
    (r'\b(同人)\b', '同人'),
    (r'\b(CV)\b', 'CV'),
    (r'\b(原神|Genshin)\b', '原神'),
    (r'\b(星穹铁道|星铁|Honkai)\b', '星穹铁道'),
    (r'\b(绝区零|ZZZ)\b', '绝区零'),
    (r'\b(鸣潮|Wuthering)\b', '鸣潮'),
    (r'\b(崩坏|Honkai)\b', '崩坏'),
    (r'\b(蔚蓝档案|Blue.?Archive|BA)\b', '蔚蓝档案'),
    (r'\b(碧蓝航线|Azur.?Lane)\b', '碧蓝航线'),
    (r'\b(Fate)\b', 'Fate'),
    (r'\b(鬼灭)\b', '鬼灭之刃'),
    (r'\b(刀剑|SAO)\b', '刀剑神域'),
    (r'\b(初音|Miku)\b', '初音未来'),
]

IGNORED_PJ_TAGS = {"unspecified", "everyone", "mature", "questionable", "other"}


def extract_tags(name, folder="", extra_text="", pj_tags=None):
    """从文件名、project.json 标题和标签中提取标签"""
    tags = set()
    combined = f"{name} {extra_text}".strip()
    brackets = re.findall(r'\[([^\]]+)\]', combined)
    for b in brackets:
        b = b.strip()
        if b and len(b) < 30:
            matched = False
            for pat, label in TAG_PATTERNS:
                if re.search(pat, b, re.IGNORECASE):
                    tags.add(label)
                    matched = True
                    break
            if not matched and b not in tags:
                if re.match(r'^[\w\u4e00-\u9fff]+$', b) and len(b) >= 2:
                    tags.add(b)
    for pat, label in TAG_PATTERNS:
        if re.search(pat, combined, re.IGNORECASE):
            tags.add(label)
    num_match = re.findall(r'(?:N[°o]|No\.?)\s*(\d+)', combined, re.IGNORECASE)
    for n in num_match:
        if int(n) < 1000:
            tags.add(f"No.{n}")
    if pj_tags:
        for t in pj_tags:
            if isinstance(t, str):
                ts = t.strip()
                if 1 <= len(ts) < 30 and ts.lower() not in IGNORED_PJ_TAGS:
                    tags.add(ts)
    return sorted(tags)


# ============================================================
# 配置与并发锁
# ============================================================
SCRIPT_DIR = Path(__file__).resolve().parent
BASE_DIR = (
    Path(os.environ["GALLERY_BASE_DIR"]).resolve()
    if os.environ.get("GALLERY_BASE_DIR")
    else SCRIPT_DIR.parent
)
THUMB_DIR = SCRIPT_DIR / "thumbnails"
COVER_DIR = SCRIPT_DIR / "covers"
DATA_FILE = SCRIPT_DIR / "user_data.json"
HOST = "127.0.0.1"
PORT = 8080
THUMB_SIZE = (320, 240)
STREAM_WRITE_SIZE = 1024 * 1024
STREAM_SNDBUF = 4 * 1024 * 1024
VIDEO_EXT = {".mp4", ".MP4", ".avi", ".mov", ".mkv", ".webm"}

USELESS_EXE = {
    "上传用", "凑数", "unitycrashhandler64", "unrar",
    "7za", "7project", "cpuinstructioncheck", "config",
    "captiveappentry", "bakinshipping", "bakinlauncher",
    "bakinplayerwrapper", "commonextprotocol", "executor",
    "gameoverlayrenderer64", "steam", "steamclient",
}

GENERIC_EXE_DIRS = {
    "游戏在这里面", "游戏", "游戏存放处", "pc", "game", "games",
    "bin", "binaries", "win64", "win32", "data",
}

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"}

DATA_LOCK = threading.Lock()
SCAN_LOCK = threading.Lock()


def stable_id(s):
    """稳定哈希，生成不随进程变化的文件 ID"""
    return hashlib.md5(s.encode("utf-8")).hexdigest()[:16]


def safe_resolve(base_dir, rel_path):
    """安全解析相对路径，防止路径穿越和绝对路径注入"""
    if not rel_path:
        return None
    cleaned = rel_path.lstrip("/\\").replace("/", os.sep).replace("\\", os.sep)
    if not cleaned:
        return None
    try:
        base_resolved = Path(base_dir).resolve()
        candidate = (base_resolved / cleaned).resolve()
        if candidate == base_resolved or not candidate.is_relative_to(base_resolved):
            return None
        return candidate
    except Exception:
        return None


def read_project_meta(folder):
    """读取 Wallpaper Engine 工坊目录的 project.json 元数据"""
    meta = {"title": "", "preview": "", "tags": [], "file": "", "type": ""}
    pj = folder / "project.json"
    if not pj.is_file():
        return meta
    try:
        raw = pj.read_text(encoding="utf-8-sig", errors="ignore")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return meta
        title = data.get("title")
        if isinstance(title, str):
            meta["title"] = title.strip()
        preview = data.get("preview")
        if isinstance(preview, str):
            meta["preview"] = preview.strip()
        file_val = data.get("file")
        if isinstance(file_val, str):
            meta["file"] = file_val.strip()
        type_val = data.get("type")
        if isinstance(type_val, str):
            meta["type"] = type_val.strip().lower()
        tags = data.get("tags")
        if isinstance(tags, list):
            meta["tags"] = [t.strip() for t in tags if isinstance(t, str) and t.strip()]
    except Exception:
        pass
    return meta


def find_preview_image(folder, pj_preview="", max_depth=3):
    """在文件夹（含子目录，限深度）中寻找最佳预览图，返回 BASE_DIR 相对路径或 None"""
    if pj_preview:
        pj_path = safe_resolve(folder, pj_preview)
        if pj_path and pj_path.is_file() and pj_path.suffix.lower() in IMAGE_EXT:
            return str(pj_path.relative_to(BASE_DIR)).replace("\\", "/")
    for name in ("preview.jpg", "preview.png", "preview.gif"):
        p = folder / name
        if p.is_file():
            return str(p.relative_to(BASE_DIR)).replace("\\", "/")
    for ef in sorted(folder.iterdir()):
        if ef.is_file() and ef.suffix.lower() in IMAGE_EXT:
            return str(ef.relative_to(BASE_DIR)).replace("\\", "/")
    stack = [(sub, 1) for sub in sorted(folder.iterdir()) if sub.is_dir()]
    while stack:
        d, depth = stack.pop(0)
        if depth > max_depth:
            continue
        for ef in sorted(d.iterdir()):
            if ef.is_file() and ef.suffix.lower() in IMAGE_EXT:
                return str(ef.relative_to(BASE_DIR)).replace("\\", "/")
        for sub in sorted(d.iterdir()):
            if sub.is_dir() and depth < max_depth:
                stack.append((sub, depth + 1))
    return None


def find_video_preview(folder, pj_preview=""):
    """为视频目录寻找最佳预览图，返回 BASE_DIR 相对路径或 None"""
    if pj_preview:
        pj_path = safe_resolve(folder, pj_preview)
        if pj_path and pj_path.is_file() and pj_path.suffix.lower() in IMAGE_EXT:
            return str(pj_path.relative_to(BASE_DIR)).replace("\\", "/")
    for name in ("preview.gif", "preview.png", "preview.jpg", "preview.jpeg", "preview.webp"):
        p = folder / name
        if p.is_file():
            return str(p.relative_to(BASE_DIR)).replace("\\", "/")
    for ext_group in ({".gif"}, {".png"}, {".jpg", ".jpeg", ".webp"}):
        for ef in sorted(folder.iterdir()):
            if ef.is_file() and ef.suffix.lower() in ext_group:
                return str(ef.relative_to(BASE_DIR)).replace("\\", "/")
    return None


def safe_print(*args):
    msg = " ".join(str(a) for a in args)
    try:
        print(msg)
    except UnicodeEncodeError:
        print(msg.encode("gbk", errors="ignore").decode("gbk"))


# ============================================================
# 用户数据（线程安全 + 原子写入）
# ============================================================
def _load_user_data_unlocked():
    if DATA_FILE.exists():
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {
                    "favorites": list(data.get("favorites", [])) if isinstance(data.get("favorites"), list) else [],
                    "history": list(data.get("history", [])) if isinstance(data.get("history"), list) else [],
                    "blocked": list(data.get("blocked", [])) if isinstance(data.get("blocked"), list) else [],
                }
        except Exception:
            pass
    return {"favorites": [], "history": [], "blocked": []}


def _save_user_data_unlocked(data):
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = DATA_FILE.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, DATA_FILE)


def load_user_data():
    with DATA_LOCK:
        return _load_user_data_unlocked()


def save_user_data(data):
    with DATA_LOCK:
        _save_user_data_unlocked(data)


def toggle_favorite(path):
    with DATA_LOCK:
        data = _load_user_data_unlocked()
        favs = data["favorites"]
        if path in favs:
            favs.remove(path)
            data["favorites"] = favs
            _save_user_data_unlocked(data)
            return False
        favs.insert(0, path)
        data["favorites"] = favs
        _save_user_data_unlocked(data)
        return True


def toggle_block(path):
    """屏蔽/取消屏蔽视频"""
    with DATA_LOCK:
        data = _load_user_data_unlocked()
        blocks = data["blocked"]
        if path in blocks:
            blocks.remove(path)
            data["blocked"] = blocks
            _save_user_data_unlocked(data)
            return False
        blocks.insert(0, path)
        data["blocked"] = blocks
        _save_user_data_unlocked(data)
        return True


def add_history(path, name, ftype):
    now = time.time()
    with DATA_LOCK:
        data = _load_user_data_unlocked()
        hist = data["history"]
        if hist and hist[0].get("path") == path and (now - hist[0].get("time", 0)) < 10:
            return
        data["history"] = [h for h in hist if h.get("path") != path]
        data["history"].insert(0, {"path": path, "name": name, "type": ftype, "time": now})
        if len(data["history"]) > 200:
            data["history"] = data["history"][:200]
        _save_user_data_unlocked(data)


def clear_history():
    with DATA_LOCK:
        data = _load_user_data_unlocked()
        data["history"] = []
        _save_user_data_unlocked(data)


# ============================================================
# EXE 智能筛选
# ============================================================
def is_useless_exe(name):
    return Path(name).stem.lower() in USELESS_EXE


def pick_best_exe(paths):
    paths.sort(key=lambda x: (x.count(os.sep), x.lower()))
    for p in paths:
        if Path(p).stem.lower() == "game":
            return p
    for p in paths:
        if Path(p).stem.lower() == "gamepro":
            return p
    for p in paths:
        if "game" in Path(p).stem.lower():
            return p
    return paths[0]


def scan_exe_for_folder(main_folder):
    all_exes = []
    for root, _, files in os.walk(main_folder):
        for f in files:
            if Path(f).suffix.lower() == ".exe" and not is_useless_exe(f):
                all_exes.append(str((Path(root) / f).relative_to(BASE_DIR)))
    if not all_exes:
        return None
    game_here = main_folder / "游戏在这里面"
    if game_here.is_dir():
        inside = [e for e in all_exes if e.replace("\\", "/").startswith(main_folder.name + "/游戏在这里面")]
        if inside:
            c = pick_best_exe(inside)
            return c, str(BASE_DIR / c)
    c = pick_best_exe(all_exes)
    return c, str(BASE_DIR / c)


def extract_exe_display_name(rel_path):
    """从 EXE 相对路径中提取有意义的目录名用于显示"""
    parts = rel_path.replace("\\", "/").split("/")
    dirs = parts[1:-1]
    for i, p in enumerate(dirs):
        if p == "游戏在这里面":
            for cand in dirs[i + 1:]:
                if cand.lower() not in GENERIC_EXE_DIRS:
                    return cand
    for p in dirs:
        if p.lower() not in GENERIC_EXE_DIRS:
            return p
    if dirs:
        return dirs[0]
    return Path(rel_path).stem


# ============================================================
# 扫描文件
# ============================================================
def scan_files():
    items = []
    seen = set()
    for entry in sorted(BASE_DIR.iterdir()):
        if not entry.is_dir() or entry.resolve() == SCRIPT_DIR:
            continue
        pj = read_project_meta(entry)

        # 视频：仅扫描顶层目录以及 project.json 中明确指向的视频文件
        video_candidates = [
            f for f in sorted(entry.iterdir())
            if f.is_file() and f.suffix.lower() in VIDEO_EXT
        ]
        if pj["file"]:
            pj_vid = safe_resolve(entry, pj["file"])
            if pj_vid and pj_vid.is_file() and pj_vid.suffix.lower() in VIDEO_EXT:
                if pj_vid not in video_candidates:
                    video_candidates.append(pj_vid)

        if video_candidates:
            pv_rel = find_video_preview(entry, pj["preview"])
            pv_url = f"/preview_img/{pv_rel}" if pv_rel else ""
            pv_ext = Path(pv_rel).suffix.lower() if pv_rel else ""
            pv_gif = pv_url if pv_ext == ".gif" else ""
            pv_png = pv_url if pv_ext == ".png" else ""
            pv_jpg = pv_url if pv_ext in {".jpg", ".jpeg", ".webp", ".bmp"} else ""

            for f in video_candidates:
                rel = str(f.relative_to(BASE_DIR)).replace("\\", "/")
                if rel in seen:
                    continue
                seen.add(rel)
                sid = stable_id(rel)
                cover_path = COVER_DIR / f"v_{sid}.jpg"
                custom_cover = f"/covers/v_{sid}.jpg?v={int(cover_path.stat().st_mtime)}" if cover_path.is_file() else ""
                thumb_path = THUMB_DIR / f"v_{sid}.jpg"
                cached_thumb = ""
                if not custom_cover and not pv_url and thumb_path.is_file():
                    cached_thumb = f"/thumbnails/v_{sid}.jpg"
                pj_title = pj["title"] if pj["title"] and pj["title"] != f.stem else ""
                st = f.stat()
                items.append({
                    "name": f.stem,
                    "pj_title": pj_title,
                    "filename": f.name,
                    "ext": f.suffix,
                    "path": rel,
                    "abs_path": str(f),
                    "folder": entry.name,
                    "type": "video",
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "tags": extract_tags(f.stem, entry.name, pj_title, pj["tags"]),
                    "preview_url": pv_url,
                    "preview_gif": pv_gif,
                    "preview_png": pv_png,
                    "preview_jpg": pv_jpg,
                    "thumbnail": cached_thumb,
                    "custom_cover": custom_cover,
                })

        # EXE
        exe_r = scan_exe_for_folder(entry)
        if exe_r:
            rel_p, abs_p = exe_r
            rel_u = rel_p.replace("\\", "/")
            if rel_u in seen:
                continue
            seen.add(rel_u)
            fp = Path(abs_p)
            display_folder = extract_exe_display_name(rel_u)
            preview_rel = find_preview_image(entry, pj["preview"])
            sid = stable_id(rel_u)
            cover_path = COVER_DIR / f"v_{sid}.jpg"
            custom_cover = f"/covers/v_{sid}.jpg?v={int(cover_path.stat().st_mtime)}" if cover_path.is_file() else ""
            pj_title = pj["title"] if pj["title"] and pj["title"] != fp.stem else ""
            st = fp.stat()
            items.append({
                "name": fp.stem,
                "pj_title": pj_title,
                "filename": fp.name,
                "ext": fp.suffix,
                "path": rel_u,
                "abs_path": abs_p,
                "folder": display_folder,
                "type": "exe",
                "size": st.st_size,
                "mtime": st.st_mtime,
                "tags": extract_tags(fp.stem, display_folder, pj_title, pj["tags"]),
                "preview_url": f"/preview_img/{preview_rel}" if preview_rel else "",
                "preview_jpg": f"/preview_img/{preview_rel}" if preview_rel else "",
                "custom_cover": custom_cover,
            })

    items.sort(key=lambda x: (x["type"], x["name"]))
    return items


def compute_stats(items):
    """计算统计数据：总大小、各文件夹大小、各类型分布"""
    total_size = 0
    folders = {}
    type_dist = {"video": {"count": 0, "size": 0}, "exe": {"count": 0, "size": 0}}
    for i in items:
        s = i["size"]
        total_size += s
        f = i["folder"]
        folders[f] = folders.get(f, 0) + s
        t = i["type"]
        if t in type_dist:
            type_dist[t]["count"] += 1
            type_dist[t]["size"] += s
    top_folders = sorted(folders.items(), key=lambda x: -x[1])[:20]
    return {
        "total_size": total_size,
        "total_count": len(items),
        "video_count": type_dist["video"]["count"],
        "video_size": type_dist["video"]["size"],
        "exe_count": type_dist["exe"]["count"],
        "exe_size": type_dist["exe"]["size"],
        "folders": [{"name": k, "size": v} for k, v in top_folders],
    }


# ============================================================
# 生成缩略图
# ============================================================
def gen_video_thumb(video_path, out_path):
    try:
        cap = cv2.VideoCapture(str(video_path))
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS)
        if total <= 0 or fps <= 0:
            cap.release()
            return False
        positions = [int(total * 0.3), int(total * 0.1), int(total * 0.5), 0]
        ret = False
        frame = None
        for pos in positions:
            pos = max(0, min(pos, total - 1))
            cap.set(cv2.CAP_PROP_POS_FRAMES, pos)
            ret, frame = cap.read()
            if ret and frame is not None and frame.mean() > 15:
                break
        cap.release()
        if not ret or frame is None:
            return False
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        img = Image.fromarray(rgb)
        img.thumbnail(THUMB_SIZE, Image.Resampling.LANCZOS)
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("arial.ttf", 14)
        except Exception:
            font = ImageFont.load_default()
        draw.text((5, img.height - 20), "VIDEO", fill=(255, 255, 255), font=font)
        img.save(out_path, "JPEG", quality=85)
        return True
    except Exception:
        return False


def gen_thumbnails(items):
    """为没有自带预览图或自定义封面的视频生成缩略图"""
    THUMB_DIR.mkdir(exist_ok=True)
    for item in list(items):
        if item["type"] == "exe":
            continue
        if (
            item.get("custom_cover")
            or item.get("preview_url")
            or item.get("preview_gif")
            or item.get("preview_png")
            or item.get("preview_jpg")
        ):
            continue
        tn = f"v_{stable_id(item['path'])}.jpg"
        tp = THUMB_DIR / tn
        if tp.exists():
            item["thumbnail"] = f"/thumbnails/{tn}"
            continue
        safe_print(f"缩略图: {item['filename']}")
        if gen_video_thumb(Path(item["abs_path"]), tp):
            item["thumbnail"] = f"/thumbnails/{tn}"


# ============================================================
# HTTP 服务器
# ============================================================
class GalleryHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


class Handler(BaseHTTPRequestHandler):
    server_items = []
    server_base = BASE_DIR
    stream_origins = []

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Range")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_HEAD(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parsed.query
        if path == "/api/stream":
            params = parse_qs(query)
            rel_path = params.get("path", [""])[0]
            fpath = safe_resolve(self.server_base, rel_path)
            if fpath is None:
                self.send_response(403)
                self.end_headers()
                return
            if not fpath.exists() or not fpath.is_file():
                self.send_response(404)
                self.end_headers()
                return
            st = fpath.stat()
            size = st.st_size
            etag = f'"{size}-{st.st_mtime_ns}"'
            mime = mimetypes.guess_type(str(fpath))[0] or "video/mp4"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(size))
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Range, Accept-Ranges, Content-Length")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parsed.query

        if path == "/":
            self.send_html()
        elif path == "/api/files":
            self.send_api_files(query)
        elif path == "/api/tags":
            self.send_api_tags(query)
        elif path == "/api/open_folder":
            self.api_open_folder(query)
        elif path == "/api/open_file":
            self.api_open_file(query)
        elif path == "/api/run_exe":
            self.api_run_exe(query)
        elif path == "/api/stream":
            self.api_stream(query)
        elif path == "/api/favorites":
            self.api_favorites(query)
        elif path == "/api/fav_toggle":
            self.api_fav_toggle(query)
        elif path == "/api/blocked":
            self.api_blocked(query)
        elif path == "/api/block_toggle":
            self.api_block_toggle(query)
        elif path == "/api/history":
            self.api_history(query)
        elif path == "/api/stats":
            self.api_stats(query)
        elif path == "/api/remove_cover":
            self.api_remove_cover(query)
        elif path == "/api/regenerate_thumbs":
            self.api_regenerate_thumbs(query)
        elif path == "/api/rescan":
            self.api_rescan()
        elif path.startswith("/thumbnails/"):
            fp = safe_resolve(THUMB_DIR, path[len("/thumbnails/"):])
            if fp is None:
                self.send_error(403, "Forbidden")
            else:
                self.serve_file(fp)
        elif path.startswith("/covers/"):
            fp = safe_resolve(COVER_DIR, path[len("/covers/"):])
            if fp is None:
                self.send_error(403, "Forbidden")
            else:
                self.serve_file(fp, cache_control="no-cache")
        elif path.startswith("/preview/"):
            folder = safe_resolve(self.server_base, path[len("/preview/"):])
            if folder is None:
                self.send_error(403, "Forbidden")
            else:
                self.serve_file(folder / "preview.jpg")
        elif path.startswith("/preview_png/"):
            folder = safe_resolve(self.server_base, path[len("/preview_png/"):])
            if folder is None:
                self.send_error(403, "Forbidden")
                return
            png = folder / "preview.png"
            if png.is_file():
                self.serve_file(png)
            elif folder.is_dir():
                for ef in sorted(folder.iterdir()):
                    if ef.is_file() and ef.suffix.lower() == ".png":
                        self.serve_file(ef)
                        return
                self.send_error(404)
            else:
                self.send_error(404)
        elif path.startswith("/preview_gif/"):
            folder = safe_resolve(self.server_base, path[len("/preview_gif/"):])
            if folder is None:
                self.send_error(403, "Forbidden")
            else:
                self.serve_file(folder / "preview.gif")
        elif path.startswith("/preview_img/"):
            fp = safe_resolve(self.server_base, path[len("/preview_img/"):])
            if fp is None:
                self.send_error(403, "Forbidden")
            else:
                self.serve_file(fp)
        else:
            self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parsed.query

        if path == "/api/upload_cover":
            self.api_upload_cover(query)
        elif path == "/api/rescan":
            self.api_rescan()
        elif path == "/api/clear_history":
            self.api_clear_history()
        else:
            self.send_error(404)

    def send_html(self):
        html = self.get_html().replace("__STREAM_ORIGINS__", json.dumps(self.stream_origins))
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _snapshot_items(self):
        with SCAN_LOCK:
            return list(self.server_items)

    def send_api_files(self, query):
        params = parse_qs(query)
        tag_filter = params.get("tag", [None])[0]
        items = self._snapshot_items()
        if tag_filter:
            filtered = [i for i in items if tag_filter in i.get("tags", [])]
            self.send_json(filtered)
        else:
            self.send_json(items)

    def send_api_tags(self, query):
        counts = {}
        for i in self._snapshot_items():
            for t in i.get("tags", []):
                counts[t] = counts.get(t, 0) + 1
        sorted_tags = sorted(counts.items(), key=lambda x: -x[1])
        self.send_json([{"tag": k, "count": v} for k, v in sorted_tags])

    def send_error(self, code, msg="Error"):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(msg.encode("utf-8"))

    def serve_file(self, fpath, cache_control="max-age=86400"):
        if fpath and fpath.exists() and fpath.is_file():
            mime, _ = mimetypes.guess_type(str(fpath))
            data = fpath.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            try:
                self.wfile.write(data)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                pass
        else:
            self.send_error(404)

    # ---------- API: 视频流（支持完整 Range + RFC7233 后缀 Range） ----------
    def api_stream(self, query):
        params = parse_qs(query)
        rel_path = params.get("path", [""])[0]
        fpath = safe_resolve(self.server_base, rel_path)
        if fpath is None:
            self.send_error(403, "Forbidden")
            return
        if not fpath.exists() or not fpath.is_file():
            self.send_error(404)
            return

        st = fpath.stat()
        size = st.st_size
        etag = f'"{size}-{st.st_mtime_ns}"'
        mime = mimetypes.guess_type(str(fpath))[0] or "video/mp4"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng:
            head, _, tail = rng.partition("=")
            if head.strip().lower() == "bytes" and tail:
                first_spec = tail.split(",", 1)[0].strip()
                parts = first_spec.split("-", 1)
                p0 = parts[0].strip()
                p1 = parts[1].strip() if len(parts) == 2 else ""
                if p0 == "" and p1.isdigit():
                    # RFC 7233 suffix-byte-range-spec: bytes=-<suffix>
                    suffix = int(p1)
                    if suffix <= 0:
                        start = size
                    else:
                        start = max(0, size - suffix)
                        end = size - 1
                else:
                    if p0.isdigit():
                        start = int(p0)
                    if p1.isdigit():
                        end = min(int(p1), size - 1)
                    else:
                        end = size - 1

        if size <= 0 or start > end or start >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Range, Accept-Ranges, Content-Length")
            self.end_headers()
            return

        if rng is None or start == 0:
            threading.Thread(
                target=add_history,
                args=(rel_path, fpath.stem, "video"),
                daemon=True,
            ).start()

        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, STREAM_SNDBUF)
        except Exception:
            pass

        length = end - start + 1
        if rng:
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "private, max-age=3600")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Accept-Ranges, Content-Length")
        self.end_headers()
        try:
            self.wfile.flush()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
            return

        with open(fpath, "rb") as f:
            f.seek(start)
            remaining = length
            try:
                while remaining > 0:
                    data = f.read(min(STREAM_WRITE_SIZE, remaining))
                    if not data:
                        break
                    self.connection.sendall(data)
                    remaining -= len(data)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
                pass

    # ---------- API: 系统默认程序打开 ----------
    def api_open_file(self, query):
        params = parse_qs(query)
        rel_path = params.get("path", [""])[0]
        fpath = safe_resolve(self.server_base, rel_path)
        if fpath is None or not fpath.exists():
            self.send_json({"ok": False, "error": "无效路径"})
            return
        safe_print(f"  打开文件: {fpath}")
        try:
            os.startfile(str(fpath))
            add_history(rel_path, fpath.stem, "video")
            self.send_json({"ok": True})
        except Exception as e:
            self.send_json({"ok": False, "error": str(e)})

    # ---------- API: 直接运行 EXE ----------
    def api_run_exe(self, query):
        params = parse_qs(query)
        rel_path = params.get("path", [""])[0]
        fpath = safe_resolve(self.server_base, rel_path)
        if fpath is None or not fpath.is_file():
            self.send_json({"ok": False, "error": "无效路径"})
            return
        safe_print(f"  运行EXE: {fpath}")
        try:
            subprocess.Popen([str(fpath)], cwd=str(fpath.parent))
            add_history(rel_path, fpath.stem, "exe")
            self.send_json({"ok": True})
        except Exception as e:
            self.send_json({"ok": False, "error": str(e)})

    # ---------- API: 打开文件夹 ----------
    def api_open_folder(self, query):
        params = parse_qs(query)
        rel_path = params.get("path", [""])[0]
        fpath = safe_resolve(self.server_base, rel_path)
        if fpath is None or not fpath.exists():
            self.send_json({"ok": False, "error": "无效路径"})
            return
        safe_print(f"  打开文件夹: {fpath}")
        try:
            subprocess.Popen(["explorer", "/select,", str(fpath)])
            self.send_json({"ok": True})
        except Exception as e:
            self.send_json({"ok": False, "error": str(e)})

    # ---------- API: 收藏 / 屏蔽 / 历史 / 统计 ----------
    def api_favorites(self, query):
        data = load_user_data()
        self.send_json(data["favorites"])

    def api_fav_toggle(self, query):
        params = parse_qs(query)
        path = params.get("path", [""])[0]
        if not path:
            self.send_json({"ok": False})
            return
        now_fav = toggle_favorite(path)
        self.send_json({"ok": True, "favorited": now_fav})

    def api_blocked(self, query):
        data = load_user_data()
        self.send_json(data.get("blocked", []))

    def api_block_toggle(self, query):
        params = parse_qs(query)
        path = params.get("path", [""])[0]
        if not path:
            self.send_json({"ok": False})
            return
        now_blk = toggle_block(path)
        self.send_json({"ok": True, "blocked": now_blk})

    def api_history(self, query):
        data = load_user_data()
        self.send_json(data["history"])

    def api_clear_history(self):
        clear_history()
        self.send_json({"ok": True})

    def api_stats(self, query):
        self.send_json(compute_stats(self._snapshot_items()))

    # ---------- API: 自定义封面 ----------
    def api_upload_cover(self, query):
        params = parse_qs(query)
        rel_path = params.get("path", [""])[0]
        if not rel_path:
            self.send_json({"ok": False, "error": "no path"})
            return
        content_len = int(self.headers.get("Content-Length", 0))
        if content_len <= 0 or content_len > 20 * 1024 * 1024:
            self.send_json({"ok": False, "error": "invalid data size"})
            return
        body = self.rfile.read(content_len).decode("utf-8", errors="ignore").strip()
        if not body:
            self.send_json({"ok": False, "error": "no data"})
            return
        if body.startswith("data:") and ";base64," in body:
            body = body.split(";base64,", 1)[1]
        COVER_DIR.mkdir(exist_ok=True)
        fn = f"v_{stable_id(rel_path)}.jpg"
        fp = COVER_DIR / fn
        try:
            img_data = base64.b64decode(body, validate=False)
            if not img_data:
                self.send_json({"ok": False, "error": "empty decoded image"})
                return
            with open(fp, "wb") as f:
                f.write(img_data)
            url = f"/covers/{fn}?v={int(time.time())}"
            safe_print(f"封面已设置: {rel_path}")
            with SCAN_LOCK:
                for i in self.server_items:
                    if i["path"] == rel_path:
                        i["custom_cover"] = url
                        break
            self.send_json({"ok": True, "url": url})
        except Exception as e:
            self.send_json({"ok": False, "error": str(e)})

    def api_remove_cover(self, query):
        params = parse_qs(query)
        rel_path = params.get("path", [""])[0]
        if not rel_path:
            self.send_json({"ok": False})
            return
        fn = f"v_{stable_id(rel_path)}.jpg"
        fp = COVER_DIR / fn
        if fp.exists():
            fp.unlink()
        with SCAN_LOCK:
            for i in self.server_items:
                if i["path"] == rel_path:
                    i["custom_cover"] = ""
                    break
        self.send_json({"ok": True})

    # ---------- API: 重新生成缩略图 & 重新扫描 ----------
    def api_regenerate_thumbs(self, query):
        params = parse_qs(query)
        force = params.get("force", [""])[0] == "1"
        if force and THUMB_DIR.exists():
            for f in THUMB_DIR.iterdir():
                if f.is_file():
                    try:
                        f.unlink()
                    except Exception:
                        pass
        items = self._snapshot_items()
        gen_thumbnails(items)
        count = sum(1 for i in items if i.get("thumbnail"))
        self.send_json({"ok": True, "count": count})

    def api_rescan(self):
        items = scan_files()
        with SCAN_LOCK:
            Handler.server_items = items
        threading.Thread(target=gen_thumbnails, args=(items,), daemon=True).start()
        videos = sum(1 for i in items if i["type"] == "video")
        exes = sum(1 for i in items if i["type"] == "exe")
        safe_print(f"重新扫描完成: 视频 {videos} | EXE {exes}")
        self.send_json({"ok": True, "total": len(items), "videos": videos, "exes": exes})

    def log_message(self, fmt, *args):
        pass

    # ============================================================
    # HTML 前端界面
    # ============================================================
    def get_html(self):
        return r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Steam Workshop 画廊</title>
<style>
:root{
    --bg:#0f1117;
    --surface:#171a24;
    --surface-2:#1e2230;
    --border:#262b3d;
    --fg:#f1f5f9;
    --muted:#94a3b8;
    --subtle:#64748b;
    --accent:#f43f5e;
    --accent-hover:#e11d48;
    --accent-soft:rgba(244,63,94,.14);
    --video-bg:rgba(56,189,248,.14);
    --video-fg:#38bdf8;
    --exe-bg:rgba(74,222,128,.14);
    --exe-fg:#4ade80;
    --folder-bg:rgba(167,139,250,.15);
    --folder-fg:#c4b5fd;
    --star:#facc15;
    --thumb-bg:#0a0c12;
    --modal-bg:rgba(7,9,14,.9);
    --shadow:0 12px 32px rgba(0,0,0,.45);
    --thumb-size:240px;
}
[data-theme="light"]{
    --bg:#f1f5f9;
    --surface:#ffffff;
    --surface-2:#f8fafc;
    --border:#e2e8f0;
    --fg:#0f172a;
    --muted:#475569;
    --subtle:#64748b;
    --accent:#e11d48;
    --accent-hover:#be123c;
    --accent-soft:rgba(225,29,72,.1);
    --video-bg:#e0f2fe;
    --video-fg:#0284c7;
    --exe-bg:#dcfce7;
    --exe-fg:#15803d;
    --folder-bg:#ede9fe;
    --folder-fg:#6d28d9;
    --star:#eab308;
    --thumb-bg:#e2e8f0;
    --modal-bg:rgba(15,23,42,.82);
    --shadow:0 10px 28px rgba(15,23,42,.12);
}
*{margin:0;padding:0;box-sizing:border-box}
html{scroll-behavior:smooth}
body{
    font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;
    background:var(--bg);color:var(--fg);min-height:100vh;line-height:1.45;
    -webkit-font-smoothing:antialiased;
}
button,input,select{font:inherit;color:inherit}
button:focus-visible,input:focus-visible,select:focus-visible{
    outline:2px solid var(--accent);outline-offset:2px;
}
::-webkit-scrollbar{width:8px;height:8px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--border);border-radius:999px}
::-webkit-scrollbar-thumb:hover{background:var(--subtle)}

/* 顶部双行吸顶栏 */
.topbar{
    position:sticky;top:0;z-index:100;
    background:var(--surface);border-bottom:1px solid var(--border);
    box-shadow:0 2px 12px rgba(0,0,0,.15);
}
.top-row{
    display:flex;align-items:center;gap:10px;flex-wrap:wrap;
    padding:10px 18px;border-bottom:1px solid var(--border);
}
.brand{display:flex;align-items:center;gap:8px;margin-right:4px;white-space:nowrap}
.brand h1{font-size:16px;font-weight:700;letter-spacing:-.2px;color:var(--accent)}
.count-pill{
    font-size:11px;font-weight:600;padding:2px 8px;border-radius:999px;
    background:var(--surface-2);border:1px solid var(--border);color:var(--muted);
}

.search-box{
    position:relative;flex:1 1 240px;max-width:420px;min-width:180px;
}
.search-box .s-ico{
    position:absolute;left:10px;top:50%;transform:translateY(-50%);
    font-size:13px;color:var(--subtle);pointer-events:none;
}
.search-box input{
    width:100%;padding:7px 28px 7px 30px;border-radius:8px;
    border:1px solid var(--border);background:var(--surface-2);
    color:var(--fg);font-size:13px;transition:border-color .15s,background .15s;
}
.search-box input:focus{border-color:var(--accent);background:var(--surface);outline:none}
.search-box .s-clear{
    position:absolute;right:6px;top:50%;transform:translateY(-50%);
    width:20px;height:20px;border:none;border-radius:50%;
    background:transparent;color:var(--muted);cursor:pointer;display:none;
    align-items:center;justify-content:center;font-size:14px;line-height:1;
}
.search-box.has-val .s-clear{display:flex}
.search-box .s-clear:hover{background:var(--border);color:var(--fg)}

.seg{display:flex;gap:4px;flex-wrap:wrap;align-items:center}
.pill-btn{
    display:inline-flex;align-items:center;gap:4px;
    padding:5px 10px;border-radius:999px;border:1px solid var(--border);
    background:var(--surface-2);color:var(--muted);cursor:pointer;
    font-size:12px;font-weight:500;transition:all .15s;white-space:nowrap;
}
.pill-btn:hover{border-color:var(--accent);color:var(--fg)}
.pill-btn.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.pill-btn .b-cnt{font-size:10px;opacity:.78;font-weight:600}

.actions-row{display:flex;gap:6px;align-items:center;margin-left:auto;flex-wrap:wrap}
.icon-btn{
    display:inline-flex;align-items:center;gap:4px;
    padding:5px 10px;border-radius:7px;border:1px solid var(--border);
    background:var(--surface-2);color:var(--muted);cursor:pointer;
    font-size:12px;transition:all .15s;white-space:nowrap;
}
.icon-btn:hover{border-color:var(--subtle);color:var(--fg);background:var(--border)}
.icon-btn.on{border-color:var(--accent);color:var(--accent);background:var(--accent-soft)}

/* 第二行工具条 */
.sub-row{
    display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
    padding:7px 18px;background:var(--surface-2);font-size:12px;
}
.sort-group{display:flex;align-items:center;gap:4px;flex-wrap:wrap}
.sort-label{color:var(--subtle);font-size:11px;margin-right:2px}
.sort-btn{
    padding:4px 9px;border-radius:6px;border:1px solid transparent;
    background:transparent;color:var(--muted);cursor:pointer;font-size:12px;transition:all .15s;
}
.sort-btn:hover{background:var(--surface);color:var(--fg)}
.sort-btn.on{background:var(--accent-soft);color:var(--accent);border-color:rgba(244,63,94,.35);font-weight:600}
.sort-dir{
    padding:4px 8px;border-radius:6px;border:1px solid var(--border);
    background:var(--surface);color:var(--muted);cursor:pointer;font-size:11px;
}
.sort-dir:hover{color:var(--fg);border-color:var(--subtle)}

.tool-right{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.size-wrap{display:flex;align-items:center;gap:6px;color:var(--muted);font-size:11px}
.size-slider{width:84px;accent-color:var(--accent);cursor:pointer}

/* 可折叠标签栏 */
.tag-wrap{
    display:flex;align-items:center;gap:6px;padding:7px 18px;
    background:var(--surface);border-bottom:1px solid var(--border);
}
.tag-bar{
    display:flex;align-items:center;gap:6px;flex:1;min-width:0;
    overflow-x:auto;scrollbar-width:thin;padding-bottom:2px;
}
.tag-bar.expanded{flex-wrap:wrap;overflow-x:visible}
.tag-btn{
    display:inline-flex;align-items:center;gap:4px;flex-shrink:0;
    padding:3px 10px;border-radius:999px;font-size:11px;
    border:1px solid var(--border);background:var(--surface-2);color:var(--muted);
    cursor:pointer;transition:all .15s;white-space:nowrap;
}
.tag-btn:hover{border-color:var(--accent);color:var(--fg)}
.tag-btn.on{background:var(--accent);color:#fff;border-color:var(--accent);font-weight:600}
.tag-btn .cnt{font-size:10px;opacity:.72}
.tag-toggle{
    flex-shrink:0;padding:3px 9px;border-radius:6px;border:1px solid var(--border);
    background:var(--surface-2);color:var(--muted);cursor:pointer;font-size:11px;
}
.tag-toggle:hover{color:var(--fg);border-color:var(--subtle)}

/* 画廊网格与列表 */
.main-wrap{padding:16px 18px 60px}
.g{
    display:grid;
    grid-template-columns:repeat(auto-fill,minmax(var(--thumb-size),1fr));
    gap:14px;
}
.c{
    position:relative;display:flex;flex-direction:column;
    background:var(--surface);border:1px solid var(--border);border-radius:11px;
    overflow:hidden;cursor:pointer;transition:transform .2s,box-shadow .2s,border-color .2s;
    contain:layout style paint;
}
.c:hover{transform:translateY(-3px);box-shadow:var(--shadow);border-color:rgba(244,63,94,.45)}
.c.hl{box-shadow:0 0 0 3px var(--accent),0 0 24px rgba(244,63,94,.45);border-color:var(--accent)}

.tw{
    position:relative;width:100%;aspect-ratio:16/10;
    overflow:hidden;background:var(--thumb-bg);flex-shrink:0;
}
.tw img{width:100%;height:100%;object-fit:cover;display:block;transition:transform .3s ease}
.c:hover .tw img{transform:scale(1.03)}
.tw .ph{
    width:100%;height:100%;display:flex;flex-direction:column;
    align-items:center;justify-content:center;gap:4px;
    color:var(--subtle);font-size:20px;font-weight:700;padding:10px;text-align:center;
}
.tw .ph small{font-size:11px;font-weight:400;max-width:90%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

.ov-badges{
    position:absolute;top:8px;left:8px;display:flex;gap:4px;flex-wrap:wrap;pointer-events:none;
}
.ov-pill{
    padding:2px 7px;border-radius:6px;font-size:10px;font-weight:700;
    background:rgba(15,17,23,.86);color:#f8fafc;
    border:1px solid rgba(255,255,255,.12);
}
.ov-pill.v{color:#38bdf8}
.ov-pill.e{color:#4ade80}
.ov-pill.gif{color:#facc15}
.ov-pill.blk{background:rgba(185,28,28,.9);color:#fecaca}

.ov-actions{
    position:absolute;top:7px;right:7px;display:flex;gap:4px;
    opacity:0;transition:opacity .15s;
}
.c:hover .ov-actions,.c:focus-within .ov-actions{opacity:1}
.qa-btn{
    width:27px;height:27px;border-radius:7px;border:1px solid rgba(255,255,255,.16);
    background:rgba(15,17,23,.88);color:#f8fafc;cursor:pointer;
    display:inline-flex;align-items:center;justify-content:center;font-size:12px;
    transition:transform .12s,background .15s;
}
.qa-btn:hover{background:var(--accent);border-color:var(--accent);transform:scale(1.06)}
.qa-star{
    position:absolute;bottom:7px;right:7px;
    width:28px;height:28px;border-radius:50%;border:1px solid rgba(255,255,255,.16);
    background:rgba(15,17,23,.76);color:#94a3b8;cursor:pointer;
    display:flex;align-items:center;justify-content:center;font-size:14px;
    opacity:0;transition:opacity .15s,transform .12s,color .15s;
}
.c:hover .qa-star,.qa-star.on{opacity:1}
.qa-star.on{color:var(--star);background:rgba(15,17,23,.86)}
.qa-star:hover{transform:scale(1.1)}

.if{padding:10px 12px;display:flex;flex-direction:column;gap:5px;flex:1}
.nm{
    font-size:13.5px;font-weight:600;line-height:1.38;color:var(--fg);
    display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;
    word-break:break-word;
}
.sub-nm{
    font-size:11.5px;color:var(--muted);line-height:1.3;
    white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
}
.mt{
    margin-top:auto;padding-top:4px;
    display:flex;align-items:center;justify-content:space-between;gap:6px;
    font-size:11px;color:var(--subtle);
}
.mt-left{display:flex;align-items:center;gap:4px;min-width:0;overflow:hidden}
.bd{
    display:inline-block;padding:2px 7px;border-radius:6px;
    font-size:10.5px;font-weight:600;white-space:nowrap;
}
.bv{background:var(--video-bg);color:var(--video-fg)}
.be{background:var(--exe-bg);color:var(--exe-fg)}
.bf{
    background:var(--folder-bg);color:var(--folder-fg);
    max-width:130px;overflow:hidden;text-overflow:ellipsis;
}
.mt-right{white-space:nowrap;font-variant-numeric:tabular-nums}

/* 列表模式 */
.g.list{grid-template-columns:1fr;gap:8px}
.g.list .c{flex-direction:row;align-items:stretch}
.g.list .c:hover{transform:none}
.g.list .tw{
    width:calc(var(--thumb-size) * 0.62);min-width:116px;max-width:210px;
    aspect-ratio:16/10;
}
.g.list .if{justify-content:center;padding:10px 14px}
.g.list .nm{-webkit-line-clamp:1;font-size:14px}
.g.list .ov-actions{opacity:1;top:50%;transform:translateY(-50%);right:12px;position:static;margin-left:8px}
.g.list .list-actions{display:flex;align-items:center;padding-right:12px;gap:6px}
.list-actions{display:none}

.empty-state{
    grid-column:1/-1;padding:64px 20px;text-align:center;color:var(--muted);
    background:var(--surface);border:1px dashed var(--border);border-radius:12px;
}
.sentinel{height:24px;grid-column:1/-1}

/* 右键菜单 */
.ctx{
    display:none;position:fixed;z-index:2000;min-width:168px;
    background:var(--surface);border:1px solid var(--border);border-radius:10px;
    box-shadow:var(--shadow);overflow:hidden;padding:4px;
}
.ctx.on{display:block}
.ctx .ci{
    padding:8px 12px;font-size:12.5px;border-radius:6px;cursor:pointer;
    color:var(--fg);display:flex;align-items:center;gap:8px;
}
.ctx .ci:hover{background:var(--surface-2);color:var(--accent)}

/* 通用模态框 */
.modal{
    display:none;position:fixed;inset:0;z-index:1000;
    background:var(--modal-bg);
    justify-content:center;align-items:center;padding:20px;
}
.modal.on{display:flex}
.modal .close{
    position:fixed;top:14px;right:18px;z-index:1050;
    width:38px;height:38px;border-radius:50%;border:1px solid rgba(255,255,255,.2);
    background:rgba(15,17,23,.7);color:#fff;font-size:22px;cursor:pointer;
    display:flex;align-items:center;justify-content:center;line-height:1;
}
.modal .close:hover{background:var(--accent);border-color:var(--accent)}

/* 详情弹窗 */
.detail-card{
    background:var(--surface);border:1px solid var(--border);border-radius:14px;
    max-width:780px;width:94vw;max-height:88vh;overflow-y:auto;
    padding:22px;color:var(--fg);box-shadow:var(--shadow);text-align:center;
}
.detail-pv{
    max-width:100%;max-height:46vh;border-radius:10px;object-fit:contain;
    background:var(--thumb-bg);margin-bottom:14px;box-shadow:0 6px 24px rgba(0,0,0,.35);
}
.detail-title{font-size:18px;font-weight:700;line-height:1.4;word-break:break-word}
.detail-subtitle{font-size:13px;color:var(--muted);margin-top:4px;word-break:break-word}
.detail-meta{
    display:flex;flex-wrap:wrap;justify-content:center;gap:8px;
    margin:10px 0;font-size:12px;color:var(--muted);
}
.detail-path{
    display:inline-flex;align-items:center;gap:8px;max-width:100%;
    padding:6px 10px;border-radius:8px;background:var(--surface-2);border:1px solid var(--border);
    font-size:11.5px;color:var(--muted);word-break:break-all;margin:6px 0 10px;
}
.detail-tags{display:flex;flex-wrap:wrap;justify-content:center;gap:5px;margin:8px 0 14px}
.detail-tag{
    padding:3px 9px;border-radius:999px;font-size:11px;cursor:pointer;
    background:var(--surface-2);border:1px solid var(--border);color:var(--muted);
}
.detail-tag:hover{border-color:var(--accent);color:var(--accent)}
.btn-group{display:flex;flex-wrap:wrap;justify-content:center;gap:8px;margin-top:8px}
.btn{
    display:inline-flex;align-items:center;justify-content:center;gap:5px;
    padding:8px 16px;border-radius:8px;font-size:13px;font-weight:600;
    cursor:pointer;border:1px solid transparent;transition:all .15s;text-decoration:none;
}
.btn-primary{background:var(--accent);color:#fff}
.btn-primary:hover{background:var(--accent-hover)}
.btn-secondary{background:var(--surface-2);border-color:var(--border);color:var(--fg)}
.btn-secondary:hover{border-color:var(--video-fg);color:var(--video-fg)}
.btn-warn{background:rgba(250,204,21,.15);border-color:rgba(250,204,21,.45);color:var(--star)}
.btn-warn:hover{background:var(--star);color:#0f172a}
.btn-danger{background:rgba(244,63,94,.12);border-color:rgba(244,63,94,.45);color:var(--accent)}
.btn-danger:hover{background:var(--accent);color:#fff}

/* 内置视频播放器 */
.modal.player{background:#05070b;padding:14px}
.pv-wrap{
    width:95vw;max-width:1440px;max-height:94vh;
    display:flex;flex-direction:column;gap:10px;
}
.pv-head{
    display:flex;align-items:center;justify-content:space-between;gap:12px;
    padding-right:44px;color:#f1f5f9;
}
.pv-titles{min-width:0}
.pv-title{font-size:15px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pv-sub{font-size:12px;color:#94a3b8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pv-pos{font-size:12px;color:#94a3b8;white-space:nowrap;font-variant-numeric:tabular-nums}
.pv-wrap video{
    width:100%;max-height:74vh;background:#000;border-radius:10px;outline:none;
    box-shadow:0 10px 36px rgba(0,0,0,.6);
}
.pv-ctrl{
    display:flex;flex-wrap:wrap;align-items:center;justify-content:center;gap:8px;
}
.pv-btn{
    padding:6px 13px;border-radius:999px;border:1px solid #334155;
    background:#1e293b;color:#e2e8f0;font-size:12.5px;cursor:pointer;transition:all .15s;
}
.pv-btn:hover{border-color:var(--accent);color:#fff}
.pv-btn.on{background:var(--accent);border-color:var(--accent);color:#fff}
.pv-speed{
    padding:6px 10px;border-radius:999px;border:1px solid #334155;
    background:#1e293b;color:#e2e8f0;font-size:12px;cursor:pointer;
}
.pv-warn{text-align:center;font-size:12.5px;color:#fca5a5;min-height:18px}

/* 历史抽屉 */
.hist-panel{
    display:none;position:fixed;top:64px;right:16px;width:340px;max-width:calc(100vw - 32px);
    max-height:72vh;background:var(--surface);border:1px solid var(--border);
    border-radius:12px;z-index:1100;box-shadow:var(--shadow);
    flex-direction:column;overflow:hidden;
}
.hist-panel.on{display:flex}
.hist-hdr{
    display:flex;justify-content:space-between;align-items:center;gap:8px;
    padding:10px 14px;border-bottom:1px solid var(--border);font-size:13.5px;font-weight:700;
}
.hist-body{overflow-y:auto;flex:1}
.hist-sect{
    padding:7px 14px;font-size:11.5px;font-weight:600;color:var(--subtle);
    background:var(--surface-2);border-bottom:1px solid var(--border);
    display:flex;justify-content:space-between;align-items:center;
}
.hist-item{padding:9px 14px;border-bottom:1px solid var(--border);cursor:pointer;transition:background .12s}
.hist-item:hover{background:var(--surface-2)}
.hi-nm{font-size:12.5px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hi-mt{font-size:11px;color:var(--subtle);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

/* 统计弹窗 */
.stats-panel{
    background:var(--surface);border:1px solid var(--border);border-radius:14px;
    padding:22px;max-width:620px;width:92vw;max-height:82vh;overflow-y:auto;
    color:var(--fg);box-shadow:var(--shadow);
}
.stats-panel h2{font-size:17px;margin-bottom:12px;color:var(--accent)}
.srow{display:flex;justify-content:space-between;padding:7px 0;font-size:13px;border-bottom:1px solid var(--border)}
.srow:last-child{border-bottom:none}
.sect{margin-top:16px}
.sect h3{font-size:13px;margin-bottom:8px;color:var(--muted)}
.bar-row{display:flex;align-items:center;gap:8px;margin:5px 0;font-size:11.5px}
.bar-row .lb{width:38%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--muted)}
.bar-wrap{flex:1;height:14px;background:var(--surface-2);border-radius:999px;overflow:hidden}
.bar{height:100%;border-radius:999px;min-width:3px}
.bar-row .val{width:68px;text-align:right;font-weight:600;font-variant-numeric:tabular-nums}

/* 提示与回到顶部 */
.toast{
    position:fixed;bottom:24px;left:50%;transform:translateX(-50%);
    background:var(--surface);color:var(--fg);padding:9px 18px;border-radius:999px;
    font-size:12.5px;border:1px solid var(--accent);box-shadow:var(--shadow);
    z-index:3000;display:none;max-width:90vw;text-align:center;
}
.back-top{
    display:none;position:fixed;right:20px;bottom:24px;z-index:900;
    width:40px;height:40px;border-radius:50%;border:1px solid var(--border);
    background:var(--surface);color:var(--fg);box-shadow:var(--shadow);
    cursor:pointer;font-size:18px;align-items:center;justify-content:center;
}
.back-top.on{display:flex}
.back-top:hover{background:var(--accent);color:#fff;border-color:var(--accent)}

/* 多开视频浮窗与视频墙 */
body.wall-active .topbar,
body.wall-active .tag-wrap,
body.wall-active .main-wrap,
body.wall-active .back-top{
    visibility:hidden;pointer-events:none;
}
.mp-backdrop{
    display:none;position:fixed;inset:0;z-index:1200;
    background:rgba(5,7,11,.96);
}
.mp-backdrop.on{display:block}
.mp-layer{
    position:fixed;inset:0;z-index:1210;pointer-events:none;overflow:hidden;
}
.mp-layer.wall{pointer-events:auto;overflow-y:auto;overflow-x:hidden}
.mp-win{
    position:absolute;left:0;top:0;display:flex;flex-direction:column;
    background:#0b0e14;border:1px solid #2e3448;border-radius:10px;
    box-shadow:0 14px 36px rgba(0,0,0,.55);overflow:hidden;
    pointer-events:auto;contain:layout style paint;
    transition:border-color .15s;
}
.mp-layer.wall .mp-win{box-shadow:none;border-radius:6px}
.mp-win:hover,.mp-win.active{border-color:rgba(244,63,94,.65)}
.mp-win.dragging{user-select:none;will-change:transform}
.mp-hdr{
    height:30px;flex-shrink:0;display:flex;align-items:center;justify-content:space-between;
    gap:6px;padding:0 8px;background:#141824;border-bottom:1px solid #252b3b;
    cursor:move;user-select:none;color:#e2e8f0;font-size:11.5px;
}
.mp-layer.wall .mp-hdr{cursor:default}
.mp-title-wrap{display:flex;align-items:center;gap:5px;min-width:0;flex:1}
.mp-title{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mp-res{
    font-size:10px;padding:1px 5px;border-radius:4px;
    background:rgba(56,189,248,.14);color:#38bdf8;
    white-space:nowrap;flex-shrink:0;font-variant-numeric:tabular-nums;
}
.mp-pan{
    font-size:10px;padding:1px 5px;border-radius:4px;
    white-space:nowrap;flex-shrink:0;font-variant-numeric:tabular-nums;
    font-weight:600;
}
.mp-pan.left{background:rgba(56,189,248,.18);color:#38bdf8}
.mp-pan.center{background:rgba(148,163,184,.18);color:#cbd5e1}
.mp-pan.right{background:rgba(251,146,60,.2);color:#fb923c}
.mp-pan.off{background:rgba(100,116,139,.15);color:#64748b}
.mp-btns{display:flex;align-items:center;gap:2px;flex-shrink:0}
.mp-btn{
    width:22px;height:22px;border:none;border-radius:5px;
    background:transparent;color:#94a3b8;cursor:pointer;
    display:inline-flex;align-items:center;justify-content:center;
    font-size:12px;transition:background .12s,color .12s;
}
.mp-btn:hover{background:rgba(255,255,255,.12);color:#fff}
.mp-btn.on{color:#f43f5e;background:rgba(244,63,94,.16)}
.mp-btn.fav-on{color:#facc15}
.mp-btn.cls:hover{background:#e11d48;color:#fff}
.mp-body{
    position:relative;flex:1;min-height:0;background:#000;
    display:flex;align-items:center;justify-content:center;overflow:hidden;
}
.mp-body video{
    width:100%;height:100%;display:block;object-fit:contain;background:#000;outline:none;
}
.mp-warn{
    position:absolute;inset:0;display:none;flex-direction:column;
    align-items:center;justify-content:center;gap:8px;padding:12px;
    text-align:center;background:rgba(5,7,11,.9);color:#fca5a5;font-size:12px;
}
.mp-warn.on{display:flex}
.mp-buf,.mp-drop{
    position:absolute;left:8px;padding:2px 8px;border-radius:999px;
    font-size:11px;font-weight:600;pointer-events:none;display:none;z-index:4;
}
.mp-buf{top:8px;background:rgba(15,17,23,.82);color:#38bdf8;border:1px solid rgba(56,189,248,.35)}
.mp-drop{bottom:8px;background:rgba(120,53,15,.88);color:#fde68a;border:1px solid rgba(251,191,36,.45);pointer-events:auto}
.mp-buf.on,.mp-drop.on{display:inline-flex;align-items:center;gap:4px}
.mp-resize{
    position:absolute;right:0;bottom:0;width:16px;height:16px;
    cursor:nwse-resize;z-index:5;border-bottom-right-radius:9px;
    background:linear-gradient(135deg,transparent 52%,rgba(244,63,94,.75) 52%);
}
.mp-layer.wall .mp-resize{display:none}
.mp-dock{
    position:fixed;bottom:14px;left:50%;transform:translateX(-50%);z-index:1300;
    display:none;align-items:center;gap:6px;flex-wrap:wrap;justify-content:center;
    max-width:calc(100vw - 24px);padding:7px 12px;border-radius:999px;
    background:rgba(18,22,34,.95);border:1px solid #334155;
    box-shadow:0 12px 32px rgba(0,0,0,.55);
    color:#f1f5f9;font-size:12px;
}
.mp-dock.on{display:flex}
.mp-dock-cnt{font-weight:700;color:#f43f5e;padding:0 4px;white-space:nowrap}
.mp-dock-btn,.mp-dock-sel{
    padding:4px 10px;border-radius:999px;border:1px solid #334155;
    background:#1e293b;color:#e2e8f0;font-size:11.5px;cursor:pointer;
    white-space:nowrap;transition:all .15s;
}
.mp-dock-btn:hover,.mp-dock-sel:hover{border-color:#f43f5e;color:#fff}
.mp-dock-btn.on{background:#f43f5e;border-color:#f43f5e;color:#fff}
.mp-dock-btn.danger:hover{background:#dc2626;border-color:#dc2626}

@media(max-width:768px){
    .top-row,.sub-row,.tag-wrap{padding-left:12px;padding-right:12px}
    .main-wrap{padding:12px 12px 56px}
    .g{grid-template-columns:repeat(auto-fill,minmax(155px,1fr));gap:10px}
    .ov-actions,.qa-star{opacity:1}
    .actions-row{margin-left:0}
}
</style>
</head>
<body>

<div class="topbar">
    <div class="top-row">
        <div class="brand">
            <h1>Steam Workshop</h1>
            <span class="count-pill" id="st">加载中...</span>
        </div>

        <div class="search-box" id="searchBox">
            <span class="s-ico">🔍</span>
            <input type="text" id="s" placeholder="搜索名称 / 工坊标题 / 文件夹 / 标签... (按 / 聚焦)" oninput="onSearchInput()">
            <button class="s-clear" id="sClear" title="清空搜索" onclick="clearSearch()">&times;</button>
        </div>

        <div class="seg fb" id="filterBar">
            <button class="pill-btn on" data-f="all" onclick="setF('all')">全部 <span class="b-cnt" id="cntAll"></span></button>
            <button class="pill-btn" data-f="video" onclick="setF('video')">视频 <span class="b-cnt" id="cntVideo"></span></button>
            <button class="pill-btn" data-f="exe" onclick="setF('exe')">EXE <span class="b-cnt" id="cntExe"></span></button>
            <button class="pill-btn" data-f="fav" onclick="setF('fav')">⭐ 收藏 <span class="b-cnt" id="cntFav"></span></button>
            <button class="pill-btn" data-f="blocked" onclick="setF('blocked')">🚫 屏蔽 <span class="b-cnt" id="cntBlk"></span></button>
        </div>

        <div class="actions-row">
            <button class="icon-btn" onclick="rescanFiles()" title="重新扫描硬盘目录">🔄 刷新扫描</button>
            <button class="icon-btn" onclick="playRandom()" title="随机播放一个视频">🎲 随机播放</button>
            <button class="icon-btn" id="histBtn" onclick="toggleHist()">📋 历史</button>
            <button class="icon-btn" onclick="toggleStats()">📊 统计</button>
            <button class="icon-btn" onclick="regenThumbs()" title="补全缺失缩略图">🖼️ 补缩略图</button>
            <button class="icon-btn" id="themeBtn" onclick="toggleTheme()">🌙 暗色</button>
        </div>
    </div>

    <div class="sub-row">
        <div class="sort-group">
            <span class="sort-label">排序</span>
            <button class="sort-btn" data-s="n" onclick="setSort('n')">名称</button>
            <button class="sort-btn" data-s="t" onclick="setSort('t')">类型</button>
            <button class="sort-btn" data-s="f" onclick="setSort('f')">文件夹</button>
            <button class="sort-btn" data-s="m" onclick="setSort('m')">时间</button>
            <button class="sort-btn" data-s="s" onclick="setSort('s')">大小</button>
            <button class="sort-btn" data-s="r" onclick="setSort('r')">随机</button>
            <button class="sort-dir" id="sortDirIcon" onclick="toggleSortDir()">▼ 降序</button>
        </div>

        <div class="tool-right">
            <button class="icon-btn" id="quickPlayBtn" onclick="toggleQuickPlay()" title="开启后单击视频卡片直接播放，单击 EXE 打开详情">⚡ 单击直玩: 关</button>
            <button class="icon-btn" id="multiModeBtn" onclick="toggleMultiMode()" title="开启后点击视频直接新建多开播放窗口">⧉ 多开模式: 关</button>
            <button class="icon-btn" id="wallBtn" onclick="toggleWallFromBar()" title="进入/退出视频墙模式（未开窗口时自动打开4个随机视频）">🧱 视频墙</button>
            <div class="size-wrap">
                <span>尺寸</span>
                <input type="range" class="size-slider" id="sizeSlider" min="150" max="380" value="240" oninput="setSize(this.value)">
                <span id="sizeLabel">中</span>
            </div>
            <button class="icon-btn" id="viewBtn" onclick="toggleView()">☰ 列表</button>
        </div>
    </div>
</div>

<div class="tag-wrap" id="tagWrap">
    <div class="tag-bar" id="tagBar"></div>
    <button class="tag-toggle" id="tagToggleBtn" onclick="toggleTagExpand()" style="display:none">展开全部</button>
</div>

<div class="main-wrap">
    <div class="g" id="g"></div>
</div>

<div class="modal" id="m" onclick="if(event.target===this)cm()">
    <button class="close" onclick="cm()" title="关闭 (Esc)">&times;</button>
    <div class="detail-card" id="mc" onclick="event.stopPropagation()"></div>
</div>
<input type="file" id="coverFileInput" accept="image/*" style="display:none" onchange="onCoverFilePicked(event)">

<div class="modal player" id="pm" onclick="if(event.target===this)closePlayer()">
    <button class="close" onclick="closePlayer()" title="关闭 (Esc)">&times;</button>
    <div class="pv-wrap" onclick="event.stopPropagation()">
        <div class="pv-head">
            <div class="pv-titles">
                <div class="pv-title" id="pvTitle"></div>
                <div class="pv-sub" id="pvSub"></div>
            </div>
            <div class="pv-pos" id="pvPos"></div>
        </div>
        <video id="pv" controls autoplay playsinline></video>
        <div class="pv-ctrl">
            <button class="pv-btn" onclick="stepVideo(-1)" title="上一个 ([)">⏮ 上一个</button>
            <button class="pv-btn" onclick="stepVideo(1)" title="下一个 (])">⏭ 下一个</button>
            <button class="pv-btn" id="pvLoop" onclick="toggleLoop()" title="循环开关 (L)">🔁 循环</button>
            <button class="pv-btn" onclick="playRandom()" title="随机播放 (R)">🎲 随机</button>
            <select class="pv-speed" id="pvSpeed" onchange="setPlaybackSpeed(this.value)" title="播放倍速">
                <option value="0.5">0.5x</option>
                <option value="0.75">0.75x</option>
                <option value="1" selected>1.0x</option>
                <option value="1.25">1.25x</option>
                <option value="1.5">1.5x</option>
                <option value="2">2.0x</option>
            </select>
            <button class="pv-btn" id="pvFavBtn" onclick="toggleFavInPlayer()">☆ 收藏</button>
            <button class="pv-btn" onclick="popPlayerToMulti()" title="转为独立悬浮多开窗口并继续浏览画廊">⧉ 转为多开窗口</button>
            <button class="pv-btn" onclick="playExternalFromPlayer()">🎬 外部播放器</button>
            <button class="pv-btn" onclick="openFolderFromPlayer()">📂 文件夹</button>
            <button class="pv-btn" onclick="openDetailFromPlayer()">ℹ 详情</button>
        </div>
        <div class="pv-warn" id="pvInfo"></div>
    </div>
</div>

<div class="hist-panel" id="histPanel">
    <div class="hist-hdr">
        <span>📋 最近打开 &amp; ⭐ 收藏</span>
        <div style="display:flex;gap:6px;align-items:center">
            <button class="icon-btn" style="padding:3px 7px;font-size:11px" onclick="clearHistory()">清空历史</button>
            <button class="icon-btn" style="padding:3px 8px;font-size:13px" onclick="toggleHist()">&times;</button>
        </div>
    </div>
    <div class="hist-body" id="histList"></div>
</div>

<div class="modal" id="statsModal" onclick="if(event.target===this)closeStats()">
    <button class="close" onclick="closeStats()">&times;</button>
    <div class="stats-panel" id="statsContent" onclick="event.stopPropagation()"></div>
</div>

<div class="ctx" id="ctx">
    <div class="ci" id="ctxPlay" onclick="ctxAct('play')">▶ 播放/运行</div>
    <div class="ci" id="ctxMulti" onclick="ctxAct('multi')">⧉ 多开窗口播放</div>
    <div class="ci" id="ctxExternal" onclick="ctxAct('external')">🎬 外部播放器</div>
    <div class="ci" onclick="ctxAct('folder')">📂 打开文件夹</div>
    <div class="ci" onclick="ctxAct('fav')">⭐ 切换收藏</div>
    <div class="ci" id="ctxBlock" onclick="ctxAct('block')">🚫 屏蔽视频</div>
    <div class="ci" onclick="ctxAct('copy')">📋 复制路径</div>
    <div class="ci" onclick="ctxAct('info')">ℹ 查看详情</div>
</div>

<div class="toast" id="t"></div>
<button class="back-top" id="backTop" onclick="window.scrollTo({top:0,behavior:'smooth'})" title="回到顶部">↑</button>

<div class="mp-backdrop" id="mpBackdrop"></div>
<div class="mp-layer" id="mpLayer"></div>
<div class="mp-dock" id="mpDock">
    <span class="mp-dock-cnt" id="mpDockCnt">🎬 多开: 0</span>
    <button class="mp-dock-btn" id="mpWallToggleBtn" onclick="toggleVideoWall()">🖥️ 视频墙</button>
    <button class="mp-dock-btn" id="mpTileBtn" onclick="autoTileFloating()">⊞ 自动平铺</button>
    <button class="mp-dock-btn" onclick="spawnRandomMulti(1)" title="追加1个随机视频">🎲 +1</button>
    <button class="mp-dock-btn" onclick="spawnRandomMulti(4)" title="追加4个随机视频">🎲 +4</button>
    <button class="mp-dock-btn" id="mpPauseAllBtn" onclick="togglePauseAllMulti()">⏸ 全部暂停</button>
    <button class="mp-dock-btn" id="mpMuteAllBtn" onclick="toggleMuteAllMulti()">🔊 全部有声</button>
    <button class="mp-dock-btn" id="mpMuteNewBtn" onclick="toggleMuteNewMulti()" title="新打开的多开窗口默认是否静音">🔔 新开静音: 关</button>
    <button class="mp-dock-btn on" id="mpSpatialBtn" onclick="toggleSpatialAudio()" title="根据视频左右位置自动分配左右声道">🎧 空间声道: 开</button>
    <select class="mp-dock-sel" id="mpSpreadSel" onchange="setSpatialSpread(this.value)" title="左右声道分离强度">
        <option value="1">柔和分离</option>
        <option value="1.6" selected>标准分离</option>
        <option value="2">强力左右</option>
    </select>
    <button class="mp-dock-btn on" id="mpPerfBtn" onclick="togglePerfMode()" title="流畅模式：视频墙自动暂停屏外视频、隐藏原生控件、错峰加载">🚀 流畅: 开</button>
    <button class="mp-dock-btn danger" onclick="closeAllMulti()">✕ 全部关闭</button>
</div>

<script>
const BATCH_SIZE = 100;
let items = [];
let itemByPath = new Map();
let filteredItems = [];
let renderedCount = 0;
let sentinelObserver = null;

let cur = 'all';
let listMode = false;
let quickPlay = false;
let multiMode = false;
let tagsExpanded = false;
let favs = [];
let blocked = [];
let sortKey = 'n';
let sortDesc = true;
let curTag = '';
let randOrder = [];

let activeModalItem = null;
let ctxItem = null;
let pvPath = '';
let pvCheck = null;
let pvLoop = localStorage.getItem('pvLoop') !== '0';
let _pasteCoverPath = '';
let _debT = null;
let _toastT = null;

const STREAM_ORIGINS = __STREAM_ORIGINS__;
const MP_HEADER_H = 30;
let mpWindows = [];
let mpWallMode = false;
let mpMuteNew = localStorage.getItem('mpMuteNew') === '1';
let mpSpatial = localStorage.getItem('mpSpatial') !== '0';
let mpSpread = parseFloat(localStorage.getItem('mpSpread')) || 1.6;
let mpPerfMode = localStorage.getItem('mpPerfMode') !== '0';
let mpNextId = 1;
let mpTopZ = 20;
let _mpResizeT = null;
let _mpDockRaf = 0;
let mpAudioCtx = null;
let mpMasterComp = null;
let mpWallObserver = null;

async function load() {
    try {
        const [fr, favR, blkR, tagR] = await Promise.all([
            fetch('/api/files'),
            fetch('/api/favorites'),
            fetch('/api/blocked'),
            fetch('/api/tags')
        ]);
        items = await fr.json();
        itemByPath = new Map();
        items.forEach((it, idx) => {
            it._i = idx;
            itemByPath.set(it.path, it);
        });
        favs = await favR.json();
        blocked = await blkR.json();
        window.allTags = await tagR.json();

        applyTheme();
        sortKey = localStorage.getItem('sortKey') || 'n';
        sortDesc = localStorage.getItem('sortDesc') === '1';
        listMode = localStorage.getItem('listMode') === '1';
        quickPlay = localStorage.getItem('quickPlay') === '1';
        multiMode = localStorage.getItem('multiMode') === '1';
        cur = localStorage.getItem('cur') || 'all';

        document.getElementById('viewBtn').textContent = listMode ? '▦ 网格' : '☰ 列表';
        document.getElementById('sortDirIcon').textContent = sortDesc ? '▼ 降序' : '▲ 升序';
        updateQuickPlayBtn();
        updateMultiModeBtn();
        updateMpDock();
        document.querySelectorAll('.sort-btn').forEach(b => b.classList.toggle('on', b.dataset.s === sortKey));
        document.querySelectorAll('#filterBar button').forEach(b => b.classList.toggle('on', b.dataset.f === cur));

        if (sortKey === 'r') randOrder = shuffle([...Array(items.length).keys()]);
        const sz = localStorage.getItem('size');
        if (sz) {
            document.getElementById('sizeSlider').value = sz;
            setSize(sz);
        }
        updateCounts();
        renderTags();
        render();
    } catch (e) {
        document.getElementById('g').innerHTML = '<div class="empty-state">加载失败，请检查后台服务日志</div>';
    }
}

function updateCounts() {
    const blkSet = new Set(blocked);
    const favSet = new Set(favs);
    let total = 0, vids = 0, exes = 0, favCnt = 0, blkCnt = 0;
    for (const it of items) {
        if (blkSet.has(it.path)) {
            if (it.type === 'video') blkCnt++;
            continue;
        }
        total++;
        if (it.type === 'video') vids++;
        else if (it.type === 'exe') exes++;
        if (favSet.has(it.path)) favCnt++;
    }
    document.getElementById('cntAll').textContent = total;
    document.getElementById('cntVideo').textContent = vids;
    document.getElementById('cntExe').textContent = exes;
    document.getElementById('cntFav').textContent = favCnt;
    document.getElementById('cntBlk').textContent = blkCnt;
}

function setF(f) {
    cur = f;
    localStorage.setItem('cur', f);
    document.querySelectorAll('#filterBar button').forEach(x => x.classList.toggle('on', x.dataset.f === f));
    render();
}

function toggleView() {
    listMode = !listMode;
    localStorage.setItem('listMode', listMode ? '1' : '0');
    document.getElementById('viewBtn').textContent = listMode ? '▦ 网格' : '☰ 列表';
    render();
}

function toggleQuickPlay() {
    quickPlay = !quickPlay;
    localStorage.setItem('quickPlay', quickPlay ? '1' : '0');
    updateQuickPlayBtn();
    showT(quickPlay ? '⚡ 单击视频将直接播放（点 ℹ 可看详情）' : 'ℹ 单击卡片将打开详情面板');
}

function updateQuickPlayBtn() {
    const b = document.getElementById('quickPlayBtn');
    b.classList.toggle('on', quickPlay);
    b.textContent = quickPlay ? '⚡ 单击直玩: 开' : '⚡ 单击直玩: 关';
}

function toggleMultiMode() {
    multiMode = !multiMode;
    localStorage.setItem('multiMode', multiMode ? '1' : '0');
    updateMultiModeBtn();
    showT(multiMode ? '⧉ 多开模式已开启：点击视频将新建多开播放窗口' : '⧉ 多开模式已关闭');
}

function updateMultiModeBtn() {
    const b = document.getElementById('multiModeBtn');
    if (!b) return;
    b.classList.toggle('on', multiMode);
    b.textContent = multiMode ? '⧉ 多开模式: 开' : '⧉ 多开模式: 关';
}

function toggleWallFromBar() {
    if (!mpWindows.length) {
        mpWallMode = true;
        spawnRandomMulti(4);
        return;
    }
    toggleVideoWall();
}

function setSize(v) {
    localStorage.setItem('size', v);
    document.documentElement.style.setProperty('--thumb-size', v + 'px');
    document.getElementById('sizeLabel').textContent = v < 190 ? '小' : v < 290 ? '中' : '大';
}

function toggleTheme() {
    const h = document.documentElement;
    const isLight = h.getAttribute('data-theme') === 'light';
    const next = isLight ? '' : 'light';
    h.setAttribute('data-theme', next);
    localStorage.setItem('theme', next);
    document.getElementById('themeBtn').textContent = isLight ? '🌙 暗色' : '☀️ 亮色';
}

function applyTheme() {
    const t = localStorage.getItem('theme') || '';
    document.documentElement.setAttribute('data-theme', t);
    const b = document.getElementById('themeBtn');
    if (b) b.textContent = t === 'light' ? '☀️ 亮色' : '🌙 暗色';
}

function renderTags() {
    const tags = (window.allTags || []).filter(t => t.count >= 2);
    window.displayTags = tags;
    const bar = document.getElementById('tagBar');
    let html = '<span class="tag-btn' + (curTag === '' ? ' on' : '') + '" onclick="clearTag()">全部标签</span>';
    tags.forEach((t, i) => {
        html += '<span class="tag-btn' + (curTag === t.tag ? ' on' : '') + '" onclick="setTagByIndex(' + i + ')">'
            + esc(t.tag) + '<span class="cnt">' + t.count + '</span></span>';
    });
    bar.innerHTML = html;
    bar.classList.toggle('expanded', tagsExpanded);
    const tog = document.getElementById('tagToggleBtn');
    tog.style.display = tags.length > 10 ? '' : 'none';
    tog.textContent = tagsExpanded ? '收起标签' : '展开全部';
}

function toggleTagExpand() {
    tagsExpanded = !tagsExpanded;
    document.getElementById('tagBar').classList.toggle('expanded', tagsExpanded);
    document.getElementById('tagToggleBtn').textContent = tagsExpanded ? '收起标签' : '展开全部';
}

function clearTag() {
    curTag = '';
    renderTags();
    render();
}

function setTagByIndex(i) {
    const tag = window.displayTags[i].tag;
    curTag = (curTag === tag) ? '' : tag;
    renderTags();
    render();
}

function setSort(k) {
    if (k === 'r') {
        sortKey = 'r';
        randOrder = shuffle([...Array(items.length).keys()]);
    } else {
        if (sortKey === k) sortDesc = !sortDesc;
        else {
            sortKey = k;
            sortDesc = true;
        }
    }
    localStorage.setItem('sortKey', sortKey);
    localStorage.setItem('sortDesc', sortDesc ? '1' : '0');
    document.getElementById('sortDirIcon').textContent = sortDesc ? '▼ 降序' : '▲ 升序';
    document.querySelectorAll('.sort-btn').forEach(b => b.classList.toggle('on', b.dataset.s === sortKey));
    render();
}

function toggleSortDir() {
    sortDesc = !sortDesc;
    localStorage.setItem('sortDesc', sortDesc ? '1' : '0');
    document.getElementById('sortDirIcon').textContent = sortDesc ? '▼ 降序' : '▲ 升序';
    render();
}

function onSearchInput() {
    const val = document.getElementById('s').value;
    document.getElementById('searchBox').classList.toggle('has-val', val.length > 0);
    clearTimeout(_debT);
    _debT = setTimeout(render, 180);
}

function clearSearch() {
    const inp = document.getElementById('s');
    inp.value = '';
    document.getElementById('searchBox').classList.remove('has-val');
    render();
    inp.focus();
}

function shuffle(a) {
    for (let i = a.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1));
        [a[i], a[j]] = [a[j], a[i]];
    }
    return a;
}

function getThumbUrl(i) {
    return i.custom_cover || i.preview_url || i.preview_gif || i.preview_png || i.preview_jpg || i.thumbnail || '';
}

function imgErr(el, type, folder) {
    const d = document.createElement('div');
    d.className = 'ph';
    d.innerHTML = (type === 'video' ? '🎬' : '<span>EXE</span>') + '<small>' + esc(folder || '') + '</small>';
    el.replaceWith(d);
}

function buildCardHtml(i) {
    const bc = i.type === 'video' ? 'bv' : 'be';
    const bt = i.type === 'video' ? '视频' : 'EXE';
    const sz = fmt(i.size);
    const dt = fmtDate(i.mtime);
    const isFav = favs.includes(i.path);
    const isBlk = blocked.includes(i.path);
    const thumb = getThumbUrl(i);
    const isGif = !i.custom_cover && thumb.toLowerCase().includes('.gif');

    let th;
    if (thumb) {
        th = '<img src="' + esc(thumb) + '" alt="' + esc(i.name) + '" loading="lazy" decoding="async" onerror="imgErr(this,\'' + i.type + '\',\'' + escJs(i.folder) + '\')">';
    } else {
        th = '<div class="ph">' + (i.type === 'video' ? '🎬' : '<span>EXE</span>') + '<small>' + esc(i.folder) + '</small></div>';
    }

    const pills = '<span class="ov-pill ' + (i.type === 'video' ? 'v' : 'e') + '">' + bt + '</span>'
        + (isGif ? '<span class="ov-pill gif">GIF</span>' : '')
        + (isBlk ? '<span class="ov-pill blk">已屏蔽</span>' : '');

    const quickBtns = '<div class="ov-actions">'
        + '<button class="qa-btn" data-act="play" title="' + (i.type === 'video' ? '播放视频' : '运行程序') + '">▶</button>'
        + (i.type === 'video' ? '<button class="qa-btn" data-act="multi" title="多开窗口播放">⧉</button>' : '')
        + '<button class="qa-btn" data-act="folder" title="打开文件夹">📂</button>'
        + '<button class="qa-btn" data-act="info" title="查看详情">ℹ</button>'
        + '</div>';

    const starBtn = '<button class="qa-star' + (isFav ? ' on' : '') + '" data-act="fav" title="收藏/取消收藏">' + (isFav ? '★' : '☆') + '</button>';
    const subTitle = i.pj_title ? '<div class="sub-nm" title="' + esc(i.pj_title) + '">' + esc(i.pj_title) + '</div>' : '';

    return '<div class="c" data-idx="' + i._i + '">'
        + '<div class="tw">' + th + '<div class="ov-badges">' + pills + '</div>' + quickBtns + starBtn + '</div>'
        + '<div class="if">'
        + '<div class="nm" title="' + esc(i.name) + '">' + esc(i.name) + '</div>'
        + subTitle
        + '<div class="mt">'
        + '<span class="mt-left"><span class="bd ' + bc + '">' + bt + '</span><span class="bd bf" title="' + esc(i.folder) + '">' + esc(i.folder) + '</span></span>'
        + '<span class="mt-right">' + sz + (dt ? ' · ' + dt : '') + '</span>'
        + '</div>'
        + '</div>'
        + '<div class="list-actions">'
        + '<button class="qa-btn" data-act="play" title="播放/运行">▶</button>'
        + (i.type === 'video' ? '<button class="qa-btn" data-act="multi" title="多开窗口播放">⧉</button>' : '')
        + '<button class="qa-btn" data-act="folder" title="打开文件夹">📂</button>'
        + '<button class="qa-btn" data-act="fav" title="收藏">' + (isFav ? '★' : '☆') + '</button>'
        + '</div>'
        + '</div>';
}

function render() {
    const q = document.getElementById('s').value.trim().toLowerCase();
    const g = document.getElementById('g');
    g.classList.toggle('list', listMode);

    if (sentinelObserver) {
        sentinelObserver.disconnect();
        sentinelObserver = null;
    }

    const blkSet = new Set(blocked);
    const favSet = new Set(favs);

    const fi = items.filter(i => {
        const isBlk = blkSet.has(i.path);
        if (cur === 'blocked') {
            if (!isBlk || i.type !== 'video') return false;
        } else {
            if (isBlk) return false;
            if (cur === 'fav' && !favSet.has(i.path)) return false;
            if (cur !== 'all' && cur !== 'fav' && i.type !== cur) return false;
        }
        if (curTag && (!i.tags || !i.tags.includes(curTag))) return false;
        if (q) {
            const hay = (i.name + ' ' + (i.pj_title || '') + ' ' + i.folder + ' ' + i.path + ' ' + (i.tags || []).join(' ')).toLowerCase();
            if (!hay.includes(q)) return false;
        }
        return true;
    });

    const d = sortDesc ? -1 : 1;
    fi.sort((a, b) => {
        if (sortKey === 'r') return (randOrder[a._i] || 0) - (randOrder[b._i] || 0);
        if (sortKey === 'm') return ((a.mtime || 0) - (b.mtime || 0)) * d;
        if (sortKey === 's') return ((a.size || 0) - (b.size || 0)) * d;
        let ka = sortKey === 'f' ? a.folder : a.name;
        let kb = sortKey === 'f' ? b.folder : b.name;
        if (sortKey === 't') {
            ka = a.type + ka;
            kb = b.type + kb;
        }
        return ka.localeCompare(kb) * d;
    });

    filteredItems = fi;
    renderedCount = 0;

    const totalScope = cur === 'blocked' ? blocked.filter(p => { const it = itemByPath.get(p); return it && it.type === 'video'; }).length : items.length - blocked.length;
    document.getElementById('st').textContent = fi.length + ' / ' + Math.max(0, totalScope);

    if (!fi.length) {
        g.innerHTML = '<div class="empty-state">没有找到匹配的内容，试试清空搜索词或切换标签</div>';
        return;
    }

    g.innerHTML = '';
    appendNextBatch();
}

function appendNextBatch() {
    const g = document.getElementById('g');
    const oldSent = document.getElementById('sentinel');
    if (oldSent) oldSent.remove();

    const end = Math.min(renderedCount + BATCH_SIZE, filteredItems.length);
    if (end <= renderedCount) return;

    const chunkHtml = [];
    for (let k = renderedCount; k < end; k++) {
        chunkHtml.push(buildCardHtml(filteredItems[k]));
    }
    g.insertAdjacentHTML('beforeend', chunkHtml.join(''));
    renderedCount = end;

    if (renderedCount < filteredItems.length) {
        const sent = document.createElement('div');
        sent.id = 'sentinel';
        sent.className = 'sentinel';
        g.appendChild(sent);
        sentinelObserver = new IntersectionObserver(entries => {
            if (entries.some(e => e.isIntersecting)) {
                sentinelObserver.disconnect();
                appendNextBatch();
            }
        }, { rootMargin: '400px' });
        sentinelObserver.observe(sent);
    }
}

// 网格事件委托（零内联大对象）
document.getElementById('g').addEventListener('click', function (e) {
    const card = e.target.closest('.c');
    if (!card) return;
    const item = items[Number(card.dataset.idx)];
    if (!item) return;

    const actBtn = e.target.closest('[data-act]');
    if (actBtn) {
        e.stopPropagation();
        const act = actBtn.dataset.act;
        if (act === 'play') {
            if (item.type === 'video') {
                if (multiMode) openMultiVideo(item.path);
                else openPlayer(item.path);
            } else {
                runExe(item.path);
            }
        } else if (act === 'multi') {
            if (item.type === 'video') openMultiVideo(item.path);
        } else if (act === 'folder') {
            openFolder(item.path);
        } else if (act === 'fav') {
            toggleFavByItem(item);
        } else if (act === 'info') {
            openI(item);
        }
        return;
    }

    if (item.type === 'video' && multiMode) {
        openMultiVideo(item.path);
    } else if (quickPlay && item.type === 'video') {
        openPlayer(item.path);
    } else {
        openI(item);
    }
});

document.getElementById('g').addEventListener('contextmenu', function (e) {
    const card = e.target.closest('.c');
    if (!card) return;
    const item = items[Number(card.dataset.idx)];
    if (!item) return;
    e.preventDefault();
    ctxOpen(e, item);
});

function ctxOpen(e, i) {
    ctxItem = i;
    const m = document.getElementById('ctx');
    m.classList.add('on');
    m.style.left = Math.min(e.clientX, window.innerWidth - 180) + 'px';
    m.style.top = Math.min(e.clientY, window.innerHeight - 230) + 'px';
    document.getElementById('ctxPlay').textContent = i.type === 'video' ? '▶ 播放视频' : '▶ 运行游戏';
    document.getElementById('ctxMulti').style.display = i.type === 'video' ? '' : 'none';
    document.getElementById('ctxExternal').style.display = i.type === 'video' ? '' : 'none';
    const cb = document.getElementById('ctxBlock');
    cb.style.display = i.type === 'video' ? '' : 'none';
    cb.textContent = blocked.includes(i.path) ? '✅ 取消屏蔽' : '🚫 屏蔽视频';
}
document.addEventListener('click', () => document.getElementById('ctx').classList.remove('on'));

function ctxAct(a) {
    document.getElementById('ctx').classList.remove('on');
    const i = ctxItem;
    if (!i) return;
    if (a === 'play') {
        if (i.type === 'video') openPlayer(i.path);
        else runExe(i.path);
    } else if (a === 'multi') {
        if (i.type === 'video') openMultiVideo(i.path);
    } else if (a === 'external') {
        playFile(i.path);
    } else if (a === 'folder') {
        openFolder(i.path);
    } else if (a === 'fav') {
        toggleFavByItem(i);
    } else if (a === 'block') {
        toggleBlockItem(i, false);
    } else if (a === 'copy') {
        copyText(i.path);
    } else if (a === 'info') {
        openI(i);
    }
}

// 详情弹窗
function openI(i) {
    activeModalItem = i;
    const m = document.getElementById('m');
    const c = document.getElementById('mc');
    const isFav = favs.includes(i.path);
    const isBlk = blocked.includes(i.path);
    const pv = getThumbUrl(i);
    const hasCover = !!i.custom_cover;

    const pvHtml = pv ? '<img class="detail-pv" id="detailPvImg" src="' + esc(pv) + '" alt="' + esc(i.name) + '" onerror="this.style.display=\'none\'">' : '';
    const subHtml = i.pj_title ? '<div class="detail-subtitle">工坊标题: ' + esc(i.pj_title) + '</div>' : '';
    const tagsHtml = (i.tags && i.tags.length)
        ? '<div class="detail-tags">' + i.tags.map(t => '<span class="detail-tag" onclick="filterByModalTag(\'' + escJs(t) + '\')">' + esc(t) + '</span>').join('') + '</div>'
        : '';

    const coverBtns = '<button class="btn btn-secondary" onclick="enablePasteCover()">📋 粘贴封面</button>'
        + '<button class="btn btn-secondary" onclick="pickCoverFile()">🖼️ 选择图片</button>'
        + (hasCover ? '<button class="btn btn-danger" onclick="removeCover()">✕ 删除封面</button>' : '');

    let actionBtns = '';
    if (i.type === 'video') {
        actionBtns = '<button class="btn btn-primary" onclick="openPlayer(activeModalItem.path)">🎬 内置播放</button>'
            + '<button class="btn btn-secondary" onclick="openMultiFromModal()">⧉ 多开播放</button>'
            + '<button class="btn btn-secondary" onclick="playFile(activeModalItem.path)">📺 外部播放器</button>'
            + '<button class="btn btn-secondary" onclick="openFolder(activeModalItem.path)">📂 打开文件夹</button>'
            + '<button class="btn btn-warn" id="mFavBtn" onclick="toggleFavFromModal()">' + (isFav ? '⭐ 已收藏' : '☆ 收藏') + '</button>'
            + '<button class="btn btn-secondary" onclick="locateItem(activeModalItem.path)">📍 定位</button>'
            + '<button class="btn btn-danger" onclick="toggleBlockFromModal()">' + (isBlk ? '✅ 取消屏蔽' : '🚫 屏蔽视频') + '</button>'
            + coverBtns;
    } else {
        actionBtns = '<button class="btn btn-primary" onclick="runExe(activeModalItem.path)">▶ 运行程序</button>'
            + '<button class="btn btn-secondary" onclick="openFolder(activeModalItem.path)">📂 打开文件夹</button>'
            + '<button class="btn btn-warn" id="mFavBtn" onclick="toggleFavFromModal()">' + (isFav ? '⭐ 已收藏' : '☆ 收藏') + '</button>'
            + '<button class="btn btn-secondary" onclick="locateItem(activeModalItem.path)">📍 定位</button>'
            + coverBtns;
    }

    c.innerHTML = pvHtml
        + '<div class="detail-title">' + esc(i.name) + '</div>'
        + subHtml
        + '<div class="detail-meta">'
        + '<span class="bd ' + (i.type === 'video' ? 'bv' : 'be') + '">' + (i.type === 'video' ? '视频' : 'EXE') + '</span>'
        + '<span class="bd bf">' + esc(i.folder) + '</span>'
        + '<span>大小: ' + fmtSz(i.size) + '</span>'
        + (i.mtime ? '<span>修改: ' + fmtDate(i.mtime) + '</span>' : '')
        + '</div>'
        + '<div class="detail-path"><span>' + esc(i.path) + '</span>'
        + '<button class="icon-btn" style="padding:2px 8px;font-size:11px" onclick="copyText(activeModalItem.path)">复制</button></div>'
        + tagsHtml
        + '<div class="btn-group">' + actionBtns + '</div>';

    m.classList.add('on');
    document.body.style.overflow = 'hidden';
}

function filterByModalTag(tag) {
    cm();
    curTag = tag;
    renderTags();
    render();
}

function cm() {
    document.getElementById('m').classList.remove('on');
    document.body.style.overflow = '';
    disablePasteCover();
}

// 自定义封面：支持 Ctrl+V paste 事件 + 文件选择器
function enablePasteCover() {
    if (!activeModalItem) return;
    _pasteCoverPath = activeModalItem.path;
    window.addEventListener('paste', _onWindowPaste);
    showT('📋 请按 Ctrl+V 粘贴剪贴板图片作为封面');
}

function disablePasteCover() {
    _pasteCoverPath = '';
    window.removeEventListener('paste', _onWindowPaste);
}

function _onWindowPaste(e) {
    if (!_pasteCoverPath) return;
    const itemsList = (e.clipboardData && e.clipboardData.items) || [];
    for (const ci of itemsList) {
        if (ci.type && ci.type.startsWith('image/')) {
            e.preventDefault();
            const file = ci.getAsFile();
            if (file) uploadCoverBlob(_pasteCoverPath, file);
            return;
        }
    }
    showT('❌ 剪贴板中没有检测到图片');
}

function pickCoverFile() {
    if (!activeModalItem) return;
    const inp = document.getElementById('coverFileInput');
    inp.value = '';
    inp.click();
}

function onCoverFilePicked(e) {
    const file = e.target.files && e.target.files[0];
    if (!file || !activeModalItem) return;
    uploadCoverBlob(activeModalItem.path, file);
}

function uploadCoverBlob(targetPath, blob) {
    const reader = new FileReader();
    reader.onload = function (ev) {
        const b64 = String(ev.target.result || '').split(',')[1] || '';
        fetch('/api/upload_cover?' + new URLSearchParams({ path: targetPath }), {
            method: 'POST',
            body: b64
        }).then(r => r.json()).then(d => {
            if (d.ok) {
                showT('✅ 封面已设置');
                const item = itemByPath.get(targetPath);
                if (item) {
                    item.custom_cover = d.url;
                    refreshCardThumb(item);
                    if (activeModalItem && activeModalItem.path === targetPath) openI(item);
                }
            } else {
                showT('❌ 设置失败: ' + (d.error || '未知错误'));
            }
        }).catch(() => showT('❌ 上传封面失败'));
    };
    reader.readAsDataURL(blob);
}

function removeCover() {
    if (!activeModalItem) return;
    const targetPath = activeModalItem.path;
    fetch('/api/remove_cover?' + new URLSearchParams({ path: targetPath })).then(r => r.json()).then(d => {
        if (d.ok) {
            showT('封面已删除');
            const item = itemByPath.get(targetPath);
            if (item) {
                item.custom_cover = '';
                refreshCardThumb(item);
                openI(item);
            }
        }
    });
}

function refreshCardThumb(item) {
    const card = document.querySelector('.c[data-idx="' + item._i + '"]');
    if (!card) return;
    const tw = card.querySelector('.tw');
    if (!tw) return;
    const url = getThumbUrl(item);
    const oldImg = tw.querySelector('img, .ph');
    if (url) {
        const img = document.createElement('img');
        img.src = url;
        img.alt = item.name;
        img.loading = 'lazy';
        img.decoding = 'async';
        img.onerror = function () { imgErr(img, item.type, item.folder); };
        if (oldImg) oldImg.replaceWith(img);
    }
}

// 内置视频播放器
function applyLoopBtn() {
    const b = document.getElementById('pvLoop');
    if (!b) return;
    b.classList.toggle('on', pvLoop);
    b.textContent = pvLoop ? '🔁 循环: 开' : '🔁 循环: 关';
}

function toggleLoop() {
    pvLoop = !pvLoop;
    localStorage.setItem('pvLoop', pvLoop ? '1' : '0');
    document.getElementById('pv').loop = pvLoop;
    applyLoopBtn();
}

function setPlaybackSpeed(val) {
    const rate = parseFloat(val) || 1;
    document.getElementById('pv').playbackRate = rate;
    localStorage.setItem('pvSpeed', String(rate));
}

function updatePlayerFavBtn() {
    const b = document.getElementById('pvFavBtn');
    if (!b || !pvPath) return;
    const on = favs.includes(pvPath);
    b.classList.toggle('on', on);
    b.textContent = on ? '⭐ 已收藏' : '☆ 收藏';
}

function openPlayer(p) {
    if (!p && activeModalItem) p = activeModalItem.path;
    if (!p) return;
    if (document.getElementById('m').classList.contains('on')) cm();

    pvPath = p;
    const item = itemByPath.get(p) || null;
    const v = document.getElementById('pv');
    const pi = document.getElementById('pvInfo');

    document.getElementById('pvTitle').textContent = item ? item.name : p;
    document.getElementById('pvSub').textContent = item ? ((item.pj_title ? item.pj_title + ' · ' : '') + item.folder) : '';

    const vids = getFilteredVideos();
    const posIdx = vids.findIndex(x => x.path === p);
    document.getElementById('pvPos').textContent = posIdx >= 0 ? ('列表 ' + (posIdx + 1) + ' / ' + vids.length) : '';

    pi.innerHTML = '';
    v.onerror = function () {
        pvWarn('❌ 该视频无法在内置播放器中播放（文件可能损坏或编码不支持），请用外部播放器');
    };

    if (pvCheck) clearInterval(pvCheck);
    const t0 = Date.now();
    pvCheck = setInterval(function () {
        if (v.videoWidth > 0 || v.videoHeight > 0) {
            clearInterval(pvCheck);
            pvCheck = null;
            return;
        }
        if (v.readyState >= 1) {
            clearInterval(pvCheck);
            pvCheck = null;
            pvWarn('⚠️ 浏览器无法解码该视频画面（可能为 HEVC/MPEG-4 编码），请用外部播放器');
        } else if (Date.now() - t0 > 8000) {
            clearInterval(pvCheck);
            pvCheck = null;
            pvWarn('⚠️ 该视频在内置播放器中超时，请改用外部播放器');
        }
    }, 500);

    const savedVol = localStorage.getItem('pvVol');
    if (savedVol !== null && !isNaN(parseFloat(savedVol))) v.volume = Math.min(1, Math.max(0, parseFloat(savedVol)));
    v.muted = localStorage.getItem('pvMuted') === '1';

    const savedSpeed = localStorage.getItem('pvSpeed') || '1';
    document.getElementById('pvSpeed').value = savedSpeed;

    v.crossOrigin = 'anonymous';
    v.preload = 'auto';
    v.src = getStreamUrl(p, 0);
    v.playbackRate = parseFloat(savedSpeed) || 1;
    v.loop = pvLoop;
    applyLoopBtn();
    updatePlayerFavBtn();

    document.getElementById('pm').classList.add('on');
    document.body.style.overflow = 'hidden';
    v.play().catch(() => {});
}

document.getElementById('pv').addEventListener('volumechange', function () {
    localStorage.setItem('pvVol', String(this.volume));
    localStorage.setItem('pvMuted', this.muted ? '1' : '0');
});

function pvWarn(msg) {
    document.getElementById('pvInfo').innerHTML = esc(msg) + ' <button class="pv-btn on" style="margin-left:8px" onclick="playExternalFromPlayer()">🎬 用外部播放器打开</button>';
}

function closePlayer() {
    const v = document.getElementById('pv');
    if (pvCheck) {
        clearInterval(pvCheck);
        pvCheck = null;
    }
    v.pause();
    v.removeAttribute('src');
    v.load();
    document.getElementById('pm').classList.remove('on');
    document.body.style.overflow = '';
}

function getFilteredVideos() {
    const list = filteredItems.filter(i => i.type === 'video');
    if (list.length) return list;
    const blkSet = new Set(blocked);
    return items.filter(i => i.type === 'video' && !blkSet.has(i.path));
}

function stepVideo(delta) {
    const vids = getFilteredVideos();
    if (!vids.length) {
        showT('没有可切换的视频');
        return;
    }
    const idx = vids.findIndex(x => x.path === pvPath);
    const nextIdx = idx < 0 ? 0 : (idx + delta + vids.length) % vids.length;
    openPlayer(vids[nextIdx].path);
}

function playRandom() {
    const vids = getFilteredVideos();
    if (!vids.length) {
        showT('没有可播放的视频');
        return;
    }
    let pick = vids[Math.floor(Math.random() * vids.length)];
    if (vids.length > 1 && pick.path === pvPath) {
        pick = vids[(vids.indexOf(pick) + 1) % vids.length];
    }
    openPlayer(pick.path);
    showT('🎲 随机播放: ' + pick.name);
}

function toggleFavInPlayer() {
    const it = itemByPath.get(pvPath);
    if (it) toggleFavByItem(it);
}

function playExternalFromPlayer() {
    if (pvPath) playFile(pvPath);
}

function openFolderFromPlayer() {
    if (pvPath) openFolder(pvPath);
}

function openDetailFromPlayer() {
    const it = itemByPath.get(pvPath);
    if (it) {
        closePlayer();
        openI(it);
    }
}

function openMultiFromModal() {
    if (!activeModalItem) return;
    const p = activeModalItem.path;
    cm();
    openMultiVideo(p);
}

function popPlayerToMulti() {
    if (!pvPath) return;
    const p = pvPath;
    const v = document.getElementById('pv');
    const curT = v && isFinite(v.currentTime) ? v.currentTime : 0;
    const muted = v ? v.muted : mpMuteNew;
    closePlayer();
    openMultiVideo(p, { startTime: curT, muted: muted });
}

// 后端动作 API
function playFile(p) {
    if (!p && activeModalItem) p = activeModalItem.path;
    if (!p) return;
    showT('⏳ 正在用外部播放器打开...');
    fetch('/api/open_file?' + new URLSearchParams({ path: p })).then(r => r.json()).then(d => {
        showT(d.ok ? '✅ 已在外部播放器打开' : '❌ ' + (d.error || '打开失败'));
    });
}

function runExe(p) {
    if (!p && activeModalItem) p = activeModalItem.path;
    if (!p) return;
    showT('⏳ 正在启动程序...');
    fetch('/api/run_exe?' + new URLSearchParams({ path: p })).then(r => r.json()).then(d => {
        showT(d.ok ? '✅ 程序已启动' : '❌ ' + (d.error || '启动失败'));
        if (d.ok && document.getElementById('m').classList.contains('on')) cm();
    });
}

function openFolder(p) {
    if (!p && activeModalItem) p = activeModalItem.path;
    if (!p) return;
    fetch('/api/open_folder?' + new URLSearchParams({ path: p })).then(r => r.json()).then(d => {
        showT(d.ok ? '✅ 已打开资源管理器' : '❌ ' + (d.error || '失败'));
    });
}

function syncFavUi(item, isFav) {
    const card = document.querySelector('.c[data-idx="' + item._i + '"]');
    if (card) {
        const star = card.querySelector('.qa-star');
        if (star) {
            star.classList.toggle('on', isFav);
            star.textContent = isFav ? '★' : '☆';
        }
        const listFav = card.querySelector('.list-actions [data-act="fav"]');
        if (listFav) listFav.textContent = isFav ? '★' : '☆';
    }
    if (activeModalItem && activeModalItem.path === item.path) {
        const b = document.getElementById('mFavBtn');
        if (b) b.textContent = isFav ? '⭐ 已收藏' : '☆ 收藏';
    }
    if (pvPath === item.path) updatePlayerFavBtn();
    for (const w of mpWindows) {
        if (w.path === item.path && w.favBtn) {
            w.favBtn.classList.toggle('fav-on', isFav);
            w.favBtn.textContent = isFav ? '★' : '☆';
        }
    }
}

function toggleFavByItem(item) {
    fetch('/api/fav_toggle?' + new URLSearchParams({ path: item.path })).then(r => r.json()).then(d => {
        if (!d.ok) return;
        if (d.favorited) {
            if (!favs.includes(item.path)) favs.unshift(item.path);
            showT('⭐ 已加入收藏');
        } else {
            favs = favs.filter(x => x !== item.path);
            showT('已取消收藏');
        }
        updateCounts();
        syncFavUi(item, d.favorited);
        if (cur === 'fav') render();
    });
}

function toggleFavFromModal() {
    if (activeModalItem) toggleFavByItem(activeModalItem);
}

function toggleBlockItem(item, closeModal) {
    fetch('/api/block_toggle?' + new URLSearchParams({ path: item.path })).then(r => r.json()).then(d => {
        if (!d.ok) return;
        if (d.blocked) {
            if (!blocked.includes(item.path)) blocked.unshift(item.path);
            showT('🚫 已屏蔽，主页不再显示');
        } else {
            blocked = blocked.filter(x => x !== item.path);
            showT('✅ 已取消屏蔽');
        }
        updateCounts();
        if (closeModal) cm();
        render();
    });
}

function toggleBlockFromModal() {
    if (activeModalItem) toggleBlockItem(activeModalItem, true);
}

function locateItem(p) {
    cm();
    const pos = filteredItems.findIndex(x => x.path === p);
    if (pos < 0) {
        showT('当前筛选结果中未包含此条目');
        return;
    }
    while (renderedCount <= pos && renderedCount < filteredItems.length) {
        appendNextBatch();
    }
    const item = filteredItems[pos];
    const el = document.querySelector('.c[data-idx="' + item._i + '"]');
    if (el) {
        el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        el.classList.add('hl');
        setTimeout(() => el.classList.remove('hl'), 2200);
    }
}

// 历史面板
function toggleHist() {
    const p = document.getElementById('histPanel');
    p.classList.toggle('on');
    if (p.classList.contains('on')) renderHist();
}

function renderHist() {
    Promise.all([
        fetch('/api/history').then(r => r.json()),
        fetch('/api/favorites').then(r => r.json())
    ]).then(([hist, latestFavs]) => {
        favs = latestFavs;
        const h = document.getElementById('histList');
        let html = '<div class="hist-sect"><span>⭐ 最近收藏</span><span>' + latestFavs.length + '</span></div>';
        let favShown = 0;
        for (const p of latestFavs) {
            const it = itemByPath.get(p);
            if (!it) continue;
            html += '<div class="hist-item" data-idx="' + it._i + '"><div class="hi-nm">⭐ ' + esc(it.name) + '</div><div class="hi-mt">' + esc(it.folder) + '</div></div>';
            if (++favShown >= 20) break;
        }
        if (!favShown) html += '<div style="padding:12px;color:var(--subtle);font-size:12px;text-align:center">暂无收藏</div>';

        html += '<div class="hist-sect"><span>📋 最近打开</span><span>' + hist.length + '</span></div>';
        let histShown = 0;
        for (const hh of hist) {
            const it = itemByPath.get(hh.path);
            if (!it) continue;
            html += '<div class="hist-item" data-idx="' + it._i + '"><div class="hi-nm">' + esc(it.name) + '</div><div class="hi-mt">' + esc(it.type.toUpperCase()) + ' · ' + esc(it.folder) + '</div></div>';
            if (++histShown >= 30) break;
        }
        if (!histShown) html += '<div style="padding:12px;color:var(--subtle);font-size:12px;text-align:center">暂无打开记录</div>';
        h.innerHTML = html;
    });
}

document.getElementById('histList').addEventListener('click', function (e) {
    const row = e.target.closest('.hist-item');
    if (!row) return;
    const item = items[Number(row.dataset.idx)];
    if (!item) return;
    toggleHist();
    openI(item);
});

function clearHistory() {
    if (!confirm('确定清空最近打开历史吗？（不会影响收藏与屏蔽列表）')) return;
    fetch('/api/clear_history', { method: 'POST' }).then(r => r.json()).then(d => {
        if (d.ok) {
            showT('✅ 历史记录已清空');
            renderHist();
        }
    });
}

// 统计、缩略图、重新扫描
const statsColors = ['#f43f5e', '#38bdf8', '#4ade80', '#c084fc', '#fbbf24', '#2dd4bf', '#fb7185', '#60a5fa', '#a3e635', '#fb923c'];
function toggleStats() {
    const m = document.getElementById('statsModal');
    if (m.classList.contains('on')) {
        closeStats();
    } else {
        renderStats();
    }
}

function closeStats() {
    document.getElementById('statsModal').classList.remove('on');
    document.body.style.overflow = '';
}

function renderStats() {
    fetch('/api/stats').then(r => r.json()).then(d => {
        const c = document.getElementById('statsContent');
        let html = '<h2>📊 磁盘占用统计</h2>'
            + '<div class="srow"><span>文件总数</span><span>' + d.total_count + '</span></div>'
            + '<div class="srow"><span>总大小</span><span>' + fmtSz(d.total_size) + '</span></div>'
            + '<div class="srow"><span>视频 (' + d.video_count + ')</span><span>' + fmtSz(d.video_size) + '</span></div>'
            + '<div class="srow"><span>EXE (' + d.exe_count + ')</span><span>' + fmtSz(d.exe_size) + '</span></div>'
            + '<div class="sect"><h3>📁 文件夹体积 Top 20</h3>';
        const max = d.folders.length ? d.folders[0].size : 1;
        d.folders.forEach((f, idx) => {
            const pct = Math.max(2, Math.round(f.size / max * 100));
            const color = statsColors[idx % statsColors.length];
            html += '<div class="bar-row"><span class="lb" title="' + esc(f.name) + '">' + esc(f.name) + '</span>'
                + '<div class="bar-wrap"><div class="bar" style="width:' + pct + '%;background:' + color + '"></div></div>'
                + '<span class="val">' + fmtSz(f.size) + '</span></div>';
        });
        html += '</div>';
        c.innerHTML = html;
        document.getElementById('statsModal').classList.add('on');
        document.body.style.overflow = 'hidden';
    });
}

function regenThumbs() {
    if (!confirm('重新生成缺失的视频缩略图？已有自带预览或自定义封面的视频会自动跳过。')) return;
    showT('⏳ 正在生成缺失缩略图...');
    fetch('/api/regenerate_thumbs').then(r => r.json()).then(d => {
        showT(d.ok ? ('✅ 缩略图处理完成，共 ' + d.count + ' 张') : '❌ 生成失败');
        if (d.ok) load();
    });
}

function rescanFiles() {
    showT('⏳ 正在重新扫描目录...');
    fetch('/api/rescan', { method: 'POST' }).then(r => r.json()).then(d => {
        if (d.ok) {
            showT('✅ 扫描完成：视频 ' + d.videos + ' · EXE ' + d.exes);
            load();
        } else {
            showT('❌ 扫描失败');
        }
    }).catch(() => showT('❌ 扫描请求失败'));
}

// 全局快捷键 & 回到顶部
document.addEventListener('keydown', function (e) {
    const pmOpen = document.getElementById('pm').classList.contains('on');
    const modalOpen = document.getElementById('m').classList.contains('on');
    const statsOpen = document.getElementById('statsModal').classList.contains('on');
    const activeTag = document.activeElement ? document.activeElement.tagName : '';

    if (e.key === 'Escape') {
        if (pmOpen) closePlayer();
        else if (modalOpen) cm();
        else if (statsOpen) closeStats();
        else if (document.getElementById('histPanel').classList.contains('on')) toggleHist();
        else if (mpWallMode) {
            setWallMode(false);
            showT('🪟 已退出视频墙，保留悬浮多开窗口');
        }
        return;
    }

    if (pmOpen) {
        if (e.key === '[') { e.preventDefault(); stepVideo(-1); }
        else if (e.key === ']') { e.preventDefault(); stepVideo(1); }
        else if (e.key === 'r' || e.key === 'R') { e.preventDefault(); playRandom(); }
        else if (e.key === 'l' || e.key === 'L') { e.preventDefault(); toggleLoop(); }
        else if (e.key === 'f' || e.key === 'F') {
            const v = document.getElementById('pv');
            if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
            else if (v.requestFullscreen) v.requestFullscreen().catch(() => {});
        } else if (e.key === ' ' && activeTag !== 'BUTTON' && activeTag !== 'SELECT') {
            e.preventDefault();
            const v = document.getElementById('pv');
            if (v.paused) v.play().catch(() => {});
            else v.pause();
        }
        return;
    }

    if (!modalOpen && !statsOpen && e.key === '/' && activeTag !== 'INPUT' && activeTag !== 'TEXTAREA') {
        e.preventDefault();
        const inp = document.getElementById('s');
        inp.focus();
        inp.select();
    }
});

window.addEventListener('scroll', function () {
    document.getElementById('backTop').classList.toggle('on', window.scrollY > 450);
}, { passive: true });

window.addEventListener('resize', function () {
    clearTimeout(_mpResizeT);
    _mpResizeT = setTimeout(function () {
        if (!mpWindows.length) return;
        if (mpWallMode) {
            layoutVideoWall();
        } else {
            for (const w of mpWindows) clampFloatingWin(w);
        }
    }, 80);
});

// ============================================================
// 多开视频窗口与视频墙系统（Web Audio 空间声道 + 高并发与 GPU 优化）
// ============================================================
function getStreamUrl(path, shardIdx) {
    const q = '/api/stream?path=' + encodeURIComponent(path);
    if (Array.isArray(STREAM_ORIGINS) && STREAM_ORIGINS.length > 0) {
        const origin = STREAM_ORIGINS[Math.abs(shardIdx || 0) % STREAM_ORIGINS.length];
        return origin + q;
    }
    return q;
}

function ensureSpatialAudioCtx() {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    if (!mpAudioCtx) {
        try {
            try {
                mpAudioCtx = new AC({ latencyHint: 'playback' });
            } catch (e) {
                mpAudioCtx = new AC();
            }
            if (typeof mpAudioCtx.createDynamicsCompressor === 'function') {
                mpMasterComp = mpAudioCtx.createDynamicsCompressor();
                mpMasterComp.threshold.value = -12;
                mpMasterComp.knee.value = 18;
                mpMasterComp.ratio.value = 6;
                mpMasterComp.attack.value = 0.005;
                mpMasterComp.release.value = 0.15;
                mpMasterComp.connect(mpAudioCtx.destination);
            }
        } catch (e) {
            mpAudioCtx = null;
            mpMasterComp = null;
        }
    }
    if (mpAudioCtx && mpAudioCtx.state === 'suspended') {
        mpAudioCtx.resume().catch(() => {});
    }
    return mpAudioCtx;
}

document.addEventListener('pointerdown', function () {
    if (mpWindows.length > 0 && mpAudioCtx && mpAudioCtx.state === 'suspended') {
        mpAudioCtx.resume().catch(() => {});
    }
}, { passive: true });

function attachWinSpatialAudio(win) {
    if (win.audio) return;
    const ctx = ensureSpatialAudioCtx();
    if (!ctx || typeof ctx.createStereoPanner !== 'function') return;
    try {
        const src = ctx.createMediaElementSource(win.video);
        const panner = ctx.createStereoPanner();
        const gain = ctx.createGain();
        src.connect(panner);
        panner.connect(gain);
        gain.connect(mpMasterComp || ctx.destination);
        win.audio = { src: src, panner: panner, gain: gain };
    } catch (e) {
        win.audio = null;
    }
}

function calcWinPan(win) {
    if (!mpSpatial) return 0;
    const vw = Math.max(1, window.innerWidth);
    const cx = win.x + win.w / 2;
    const norm = (cx / vw) * 2 - 1;
    return Math.max(-1, Math.min(1, norm * mpSpread));
}

function updateWinPan(win) {
    const pan = calcWinPan(win);
    if (win.audio && win.audio.panner && mpAudioCtx) {
        try {
            win.audio.panner.pan.setTargetAtTime(pan, mpAudioCtx.currentTime, 0.03);
        } catch (e) {
            win.audio.panner.pan.value = pan;
        }
    }
    if (win.panEl) {
        if (!mpSpatial) {
            win.panEl.textContent = '立体声';
            win.panEl.className = 'mp-pan off';
            win.panEl.title = '空间声道已关闭';
        } else if (Math.abs(pan) < 0.08) {
            win.panEl.textContent = '● C';
            win.panEl.className = 'mp-pan center';
            win.panEl.title = '居中声道';
        } else if (pan < 0) {
            const pct = Math.round(Math.abs(pan) * 100);
            win.panEl.textContent = '◀ L' + pct;
            win.panEl.className = 'mp-pan left';
            win.panEl.title = '左声道 ' + pct + '%';
        } else {
            const pct = Math.round(pan * 100);
            win.panEl.textContent = 'R' + pct + ' ▶';
            win.panEl.className = 'mp-pan right';
            win.panEl.title = '右声道 ' + pct + '%';
        }
    }
}

function updateAllWinPans() {
    for (const w of mpWindows) updateWinPan(w);
}

function applyWinRect(win) {
    win.el.style.transform = 'translate3d(' + Math.round(win.x) + 'px,' + Math.round(win.y) + 'px,0)';
    win.el.style.width = Math.round(win.w) + 'px';
    win.el.style.height = Math.round(win.h) + 'px';
    updateWinPan(win);
}

function bringWinToFront(win) {
    mpTopZ += 1;
    win.z = mpTopZ;
    win.el.style.zIndex = String(win.z);
    for (const w of mpWindows) {
        w.el.classList.toggle('active', w.id === win.id);
    }
}

function clampFloatingWin(win) {
    const maxW = Math.max(220, window.innerWidth - 16);
    const maxH = Math.max(160, window.innerHeight - 76);
    if (win.w > maxW) {
        const cw = maxW;
        const ch = Math.max(120, cw / (win.ar || 16 / 9));
        win.w = Math.round(cw);
        win.h = Math.round(ch + MP_HEADER_H);
    }
    if (win.h > maxH) {
        const ch = Math.max(120, maxH - MP_HEADER_H);
        const cw = Math.max(180, ch * (win.ar || 16 / 9));
        win.w = Math.round(Math.min(maxW, cw));
        win.h = Math.round(ch + MP_HEADER_H);
    }
    win.x = Math.max(8, Math.min(win.x, window.innerWidth - win.w - 8));
    win.y = Math.max(8, Math.min(win.y, window.innerHeight - win.h - 70));
    applyWinRect(win);
}

function fitFloatingWinToAspect(win) {
    const ar = win.ar || (16 / 9);
    const maxW = Math.min(680, Math.max(260, window.innerWidth * 0.62));
    const maxH = Math.min(620, Math.max(220, window.innerHeight * 0.72));
    let cw, ch;
    if (ar >= 1) {
        cw = Math.min(win.vw || 480, maxW);
        cw = Math.max(cw, Math.min(360, maxW));
        ch = cw / ar;
        if (ch > maxH) {
            ch = maxH;
            cw = ch * ar;
        }
    } else {
        ch = Math.min(win.vh || 480, maxH);
        ch = Math.max(ch, Math.min(420, maxH));
        cw = ch * ar;
        if (cw > maxW) {
            cw = maxW;
            ch = cw / ar;
        }
    }
    win.w = Math.max(200, Math.round(cw));
    win.h = Math.max(150, Math.round(ch + MP_HEADER_H));
    clampFloatingWin(win);
}

function attachWinDragAndResize(win, hdrEl, resizeEl) {
    hdrEl.addEventListener('pointerdown', function (e) {
        if (mpWallMode || e.button !== 0 || e.target.closest('button')) return;
        e.preventDefault();
        bringWinToFront(win);
        win.el.classList.add('dragging');
        const sx = e.clientX, sy = e.clientY;
        const ox = win.x, oy = win.y;
        let rafId = 0, lastX = sx, lastY = sy;
        const commitDrag = function () {
            rafId = 0;
            win.x = Math.max(0, Math.min(window.innerWidth - 80, ox + (lastX - sx)));
            win.y = Math.max(0, Math.min(window.innerHeight - 60, oy + (lastY - sy)));
            applyWinRect(win);
        };
        const onMove = function (ev) {
            lastX = ev.clientX;
            lastY = ev.clientY;
            if (!rafId) rafId = requestAnimationFrame(commitDrag);
        };
        const onUp = function () {
            if (rafId) {
                cancelAnimationFrame(rafId);
                commitDrag();
            }
            win.el.classList.remove('dragging');
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onUp);
            window.removeEventListener('pointercancel', onUp);
        };
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
        window.addEventListener('pointercancel', onUp);
    });

    resizeEl.addEventListener('pointerdown', function (e) {
        if (mpWallMode || e.button !== 0) return;
        e.preventDefault();
        e.stopPropagation();
        bringWinToFront(win);
        win.manualSized = true;
        win.el.classList.add('dragging');
        const sx = e.clientX, sy = e.clientY;
        const ow = win.w, oh = win.h;
        const ar = win.ar || ((ow) / Math.max(1, oh - MP_HEADER_H));
        let rafId = 0, lastX = sx, lastY = sy, lastShift = e.shiftKey;
        const commitResize = function () {
            rafId = 0;
            const dx = lastX - sx;
            const dy = lastY - sy;
            if (lastShift) {
                win.w = Math.max(200, Math.min(window.innerWidth - win.x - 8, Math.round(ow + dx)));
                win.h = Math.max(150, Math.min(window.innerHeight - win.y - 8, Math.round(oh + dy)));
            } else {
                const candidateWFromX = ow + dx;
                const candidateWFromY = (oh - MP_HEADER_H + dy) * ar;
                let nw = Math.abs(dx) >= Math.abs(dy * ar) ? candidateWFromX : candidateWFromY;
                nw = Math.max(200, Math.min(window.innerWidth - win.x - 8, nw));
                let ch = nw / ar;
                const maxCh = Math.max(120, window.innerHeight - win.y - MP_HEADER_H - 8);
                if (ch > maxCh) {
                    ch = maxCh;
                    nw = ch * ar;
                }
                win.w = Math.round(Math.max(200, nw));
                win.h = Math.round(Math.max(150, ch + MP_HEADER_H));
            }
            applyWinRect(win);
        };
        const onMove = function (ev) {
            lastX = ev.clientX;
            lastY = ev.clientY;
            lastShift = ev.shiftKey;
            if (!rafId) rafId = requestAnimationFrame(commitResize);
        };
        const onUp = function () {
            if (rafId) {
                cancelAnimationFrame(rafId);
                commitResize();
            }
            win.el.classList.remove('dragging');
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onUp);
            window.removeEventListener('pointercancel', onUp);
        };
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
        window.addEventListener('pointercancel', onUp);
    });

    win.el.addEventListener('pointerdown', function () {
        if (!mpWallMode) bringWinToFront(win);
    });
}

function bindMultiVideoSource(win, path, opts) {
    const item = itemByPath.get(path) || null;
    win.path = path;
    win.item = item;
    win.vw = 0;
    win.vh = 0;
    win.ar = 16 / 9;
    win._offscreenPaused = false;
    win._hasWarn = false;
    win.titleEl.textContent = item ? item.name : path;
    win.titleEl.title = item ? (item.pj_title ? item.name + ' | ' + item.pj_title : item.name) : path;
    win.resEl.textContent = '加载中';
    win.warnEl.classList.remove('on');
    win.warnEl.innerHTML = '';

    const isFav = favs.includes(path);
    win.favBtn.classList.toggle('fav-on', isFav);
    win.favBtn.textContent = isFav ? '★' : '☆';

    if (win.checkTimer) {
        clearTimeout(win.checkTimer);
        win.checkTimer = null;
    }

    const v = win.video;
    v.crossOrigin = 'anonymous';
    v.disablePictureInPicture = true;
    v.disableRemotePlayback = true;
    v.preload = 'auto';
    win._lastDropTotal = 0;
    win._lastDropCount = 0;
    if (win.bufEl) win.bufEl.classList.remove('on');
    if (win.dropEl) win.dropEl.classList.remove('on');

    const seekTarget = opts && opts.startTime > 0 ? opts.startTime : 0;
    let seekDone = false;

    v.onloadedmetadata = function () {
        if (win.checkTimer) {
            clearTimeout(win.checkTimer);
            win.checkTimer = null;
        }
        if (v.videoWidth > 0 && v.videoHeight > 0) {
            win.vw = v.videoWidth;
            win.vh = v.videoHeight;
            win.ar = Math.max(0.3, Math.min(3.5, v.videoWidth / v.videoHeight));
            win.resEl.textContent = win.vw + '×' + win.vh;
            if (mpWallMode) {
                layoutVideoWall();
            } else if (!win.manualSized) {
                fitFloatingWinToAspect(win);
            }
        } else {
            showMultiWinWarn(win, '⚠️ 编码不被内置播放器支持 (如 HEVC)');
        }
        if (seekTarget > 0 && !seekDone) {
            seekDone = true;
            try { v.currentTime = seekTarget; } catch (e) {}
        }
    };

    v.onerror = function () {
        if (win.checkTimer) {
            clearTimeout(win.checkTimer);
            win.checkTimer = null;
        }
        showMultiWinWarn(win, '❌ 无法解码或文件损坏，请用外部播放器');
    };

    win.checkTimer = setTimeout(function () {
        win.checkTimer = null;
        if (!mpWindows.includes(win)) return;
        if (v.videoWidth > 0 || v.videoHeight > 0) return;
        if (v.readyState >= 1) {
            showMultiWinWarn(win, '⚠️ 编码不被内置播放器支持 (如 HEVC)');
        } else {
            showMultiWinWarn(win, '⚠️ 加载超时，请尝试外部播放器或稍后重试');
        }
    }, 12000);

    ensureSpatialAudioCtx();
    v.src = getStreamUrl(path, win.id);
    v.play().catch(err => {
        if (!v.muted && err && err.name === 'NotAllowedError') {
            v.muted = true;
            v.play().catch(() => {});
            showT('🔇 浏览器限制自动出声，请点击窗口或 🔊 恢复声音');
        }
    });
}

function showMultiWinWarn(win, msg) {
    win._hasWarn = true;
    win.video.controls = true;
    win.warnEl.innerHTML = '<div>' + esc(msg) + '</div>'
        + '<div style="display:flex;gap:6px;flex-wrap:wrap;justify-content:center">'
        + '<button class="mp-dock-btn on" data-wact="ext">📺 外部播放器</button>'
        + '<button class="mp-dock-btn" data-wact="rand">🎲 换一个</button>'
        + '</div>';
    win.warnEl.classList.add('on');
}

function openMultiVideo(p, opts) {
    if (!p) return null;
    opts = opts || {};
    const layer = document.getElementById('mpLayer');
    const id = mpNextId++;
    const stagger = (mpWindows.length % 10) * 24;
    const initW = Math.min(440, Math.max(260, window.innerWidth - 40));
    const initH = Math.round(initW * 9 / 16) + MP_HEADER_H;
    const initX = Math.max(12, Math.min(window.innerWidth - initW - 12, 28 + stagger));
    const initY = Math.max(12, Math.min(window.innerHeight - initH - 76, 68 + stagger));

    const el = document.createElement('div');
    el.className = 'mp-win';
    el.dataset.winId = String(id);
    el.innerHTML = '<div class="mp-hdr">'
        + '<div class="mp-title-wrap"><span class="mp-title"></span><span class="mp-res">加载中</span><span class="mp-pan center" title="声道位置">● C</span></div>'
        + '<div class="mp-btns">'
        + '<button class="mp-btn" data-wact="mute" title="静音/取消静音">🔇</button>'
        + '<button class="mp-btn" data-wact="solo" title="独奏（仅此窗口出声）">🎧</button>'
        + '<button class="mp-btn on" data-wact="loop" title="循环开关">🔁</button>'
        + '<button class="mp-btn" data-wact="rand" title="换一个随机视频">🎲</button>'
        + '<button class="mp-btn" data-wact="fav" title="收藏/取消收藏">☆</button>'
        + '<button class="mp-btn" data-wact="fit" title="按原比例自适应窗口">⊡</button>'
        + '<button class="mp-btn" data-wact="ext" title="外部播放器打开">📺</button>'
        + '<button class="mp-btn cls" data-wact="close" title="关闭窗口">✕</button>'
        + '</div>'
        + '</div>'
        + '<div class="mp-body"><video controls autoplay playsinline crossorigin="anonymous" preload="auto"></video><div class="mp-buf">⏳ 缓冲中...</div><div class="mp-drop" title="GPU 硬件解码过载，建议暂停部分 4K 视频或用外部播放器打开">⚠️ 解码负载高</div><div class="mp-warn"></div></div>'
        + '<div class="mp-resize" title="拖拽缩放（按住 Shift 可自由比例）"></div>';

    const hdrEl = el.querySelector('.mp-hdr');
    const resizeEl = el.querySelector('.mp-resize');
    const video = el.querySelector('video');
    const titleEl = el.querySelector('.mp-title');
    const resEl = el.querySelector('.mp-res');
    const panEl = el.querySelector('.mp-pan');
    const bufEl = el.querySelector('.mp-buf');
    const dropEl = el.querySelector('.mp-drop');
    const warnEl = el.querySelector('.mp-warn');
    const muteBtn = el.querySelector('[data-wact="mute"]');
    const loopBtn = el.querySelector('[data-wact="loop"]');
    const favBtn = el.querySelector('[data-wact="fav"]');

    video.crossOrigin = 'anonymous';
    video.disablePictureInPicture = true;
    video.disableRemotePlayback = true;
    video.preload = 'auto';

    const win = {
        id: id,
        path: p,
        item: null,
        el: el,
        video: video,
        titleEl: titleEl,
        resEl: resEl,
        panEl: panEl,
        bufEl: bufEl,
        dropEl: dropEl,
        warnEl: warnEl,
        muteBtn: muteBtn,
        loopBtn: loopBtn,
        favBtn: favBtn,
        audio: null,
        ar: 16 / 9,
        vw: 0,
        vh: 0,
        x: initX,
        y: initY,
        w: initW,
        h: initH,
        z: ++mpTopZ,
        loop: true,
        manualSized: false,
        _offscreenPaused: false,
        _hasWarn: false,
        _lastDropTotal: 0,
        _lastDropCount: 0,
        checkTimer: null
    };

    const savedVol = localStorage.getItem('pvVol');
    if (savedVol !== null && !isNaN(parseFloat(savedVol))) {
        video.volume = Math.min(1, Math.max(0, parseFloat(savedVol)));
    }
    video.muted = opts.muted !== undefined ? !!opts.muted : mpMuteNew;
    video.loop = true;

    const syncWinMuteBtn = function () {
        muteBtn.textContent = (video.muted || video.volume === 0) ? '🔇' : '🔊';
        muteBtn.classList.toggle('on', !video.muted && video.volume > 0);
    };
    syncWinMuteBtn();

    video.addEventListener('volumechange', function () {
        syncWinMuteBtn();
        scheduleUpdateMpDock();
    });
    video.addEventListener('waiting', function () {
        if (!win._offscreenPaused && !win._hasWarn) bufEl.classList.add('on');
    });
    video.addEventListener('playing', function () {
        bufEl.classList.remove('on');
        if (mpWallMode && mpPerfMode && !el.matches(':hover') && !win._hasWarn) {
            video.controls = false;
        }
        scheduleUpdateMpDock();
    });
    video.addEventListener('canplay', function () {
        bufEl.classList.remove('on');
    });
    video.addEventListener('pause', function () {
        bufEl.classList.remove('on');
        if (mpWallMode && !win._offscreenPaused) {
            video.controls = true;
        }
        scheduleUpdateMpDock();
    });
    video.addEventListener('error', function () {
        bufEl.classList.remove('on');
    });

    el.addEventListener('mouseenter', function () {
        if (mpWallMode && mpPerfMode) video.controls = true;
    });
    el.addEventListener('mouseleave', function () {
        if (mpWallMode && mpPerfMode && !video.paused && !win._hasWarn) {
            video.controls = false;
        }
    });

    el.addEventListener('click', function (e) {
        ensureSpatialAudioCtx();
        const btn = e.target.closest('[data-wact]');
        if (!btn) return;
        e.stopPropagation();
        const act = btn.dataset.wact;
        if (act === 'close') {
            closeMultiVideo(win.id);
        } else if (act === 'mute') {
            video.muted = !video.muted;
            if (!video.muted && video.volume === 0) video.volume = 0.6;
            syncWinMuteBtn();
            scheduleUpdateMpDock();
        } else if (act === 'solo') {
            for (const w of mpWindows) {
                w.video.muted = (w.id !== win.id);
                w.muteBtn.textContent = (w.video.muted || w.video.volume === 0) ? '🔇' : '🔊';
                w.muteBtn.classList.toggle('on', !w.video.muted && w.video.volume > 0);
            }
            if (video.volume === 0) video.volume = 0.6;
            showT('🎧 已独奏: ' + (win.item ? win.item.name : win.path));
            scheduleUpdateMpDock();
        } else if (act === 'loop') {
            win.loop = !win.loop;
            video.loop = win.loop;
            loopBtn.classList.toggle('on', win.loop);
        } else if (act === 'rand') {
            const pick = pickRandomVideoPath(win.path);
            if (pick) {
                win.manualSized = false;
                bindMultiVideoSource(win, pick, {});
            }
        } else if (act === 'fav') {
            if (win.item) toggleFavByItem(win.item);
        } else if (act === 'fit') {
            win.manualSized = false;
            if (mpWallMode) layoutVideoWall();
            else fitFloatingWinToAspect(win);
        } else if (act === 'ext') {
            playFile(win.path);
        }
    });

    attachWinDragAndResize(win, hdrEl, resizeEl);
    if (mpSpatial) attachWinSpatialAudio(win);
    applyWinRect(win);
    layer.appendChild(el);
    mpWindows.push(win);
    ensureQualityMonitor();
    bringWinToFront(win);
    bindMultiVideoSource(win, p, opts);

    if (mpWallMode) {
        setWallMode(true);
    } else {
        scheduleUpdateMpDock();
    }
    return win;
}

function pickRandomVideoPath(excludePath) {
    const vids = getFilteredVideos();
    if (!vids.length) return '';
    const openSet = new Set(mpWindows.map(w => w.path));
    if (excludePath) openSet.add(excludePath);
    const fresh = vids.filter(v => !openSet.has(v.path));
    const pool = fresh.length ? fresh : vids;
    return pool[Math.floor(Math.random() * pool.length)].path;
}

function spawnRandomMulti(count) {
    const vids = getFilteredVideos();
    if (!vids.length) {
        showT('没有可播放的视频');
        return;
    }
    ensureSpatialAudioCtx();
    const openSet = new Set(mpWindows.map(w => w.path));
    let pool = shuffle(vids.filter(v => !openSet.has(v.path)));
    if (pool.length < count) {
        pool = pool.concat(shuffle(vids.slice()));
    }
    const chosen = pool.slice(0, count);
    chosen.forEach((v, idx) => {
        if (idx === 0) {
            openMultiVideo(v.path);
        } else {
            setTimeout(() => openMultiVideo(v.path), idx * 180);
        }
    });
}

let _mpQualityTimer = null;
function ensureQualityMonitor() {
    if (_mpQualityTimer) return;
    _mpQualityTimer = setInterval(function () {
        if (!mpWindows.length) {
            clearInterval(_mpQualityTimer);
            _mpQualityTimer = null;
            return;
        }
        for (const w of mpWindows) {
            if (!w.dropEl) continue;
            if (w.video.paused || typeof w.video.getVideoPlaybackQuality !== 'function') {
                w.dropEl.classList.remove('on');
                continue;
            }
            const q = w.video.getVideoPlaybackQuality();
            const totalDelta = q.totalVideoFrames - (w._lastDropTotal || 0);
            const dropDelta = q.droppedVideoFrames - (w._lastDropCount || 0);
            w._lastDropTotal = q.totalVideoFrames;
            w._lastDropCount = q.droppedVideoFrames;
            if (totalDelta >= 30 && (dropDelta / totalDelta) > 0.25) {
                w.dropEl.classList.add('on');
            } else if (totalDelta >= 15) {
                w.dropEl.classList.remove('on');
            }
        }
    }, 3000);
}

function closeMultiVideo(id) {
    const idx = mpWindows.findIndex(w => w.id === id);
    if (idx < 0) return;
    const win = mpWindows[idx];
    if (win.checkTimer) {
        clearTimeout(win.checkTimer);
        win.checkTimer = null;
    }
    if (mpWallObserver) {
        try { mpWallObserver.unobserve(win.el); } catch (e) {}
    }
    if (win.audio) {
        try { win.audio.src.disconnect(); } catch (e) {}
        try { win.audio.panner.disconnect(); } catch (e) {}
        try { win.audio.gain.disconnect(); } catch (e) {}
        win.audio = null;
    }
    try {
        win.video.pause();
        win.video.removeAttribute('src');
        win.video.load();
    } catch (e) {}
    win.el.remove();
    mpWindows.splice(idx, 1);

    if (!mpWindows.length && mpWallMode) {
        setWallMode(false);
    } else if (mpWallMode) {
        layoutVideoWall();
    }
    scheduleUpdateMpDock();
}

function closeAllMulti() {
    while (mpWindows.length) {
        closeMultiVideo(mpWindows[mpWindows.length - 1].id);
    }
    setWallMode(false);
    scheduleUpdateMpDock();
}

function partitionBalancedRows(wins, rowCount) {
    const n = wins.length;
    if (rowCount <= 1) return [wins.slice()];
    if (rowCount >= n) return wins.map(w => [w]);
    const totalAr = wins.reduce((s, w) => s + (w.ar || 16 / 9), 0);
    const targetAr = totalAr / rowCount;
    const rows = [];
    let idx = 0;
    for (let r = 0; r < rowCount; r++) {
        if (r === rowCount - 1) {
            rows.push(wins.slice(idx));
            break;
        }
        const row = [];
        let rowAr = 0;
        const maxTake = n - (rowCount - 1 - r);
        while (idx < maxTake) {
            const w = wins[idx];
            const ar = w.ar || 16 / 9;
            if (row.length > 0 && rowAr + ar * 0.5 > targetAr) break;
            row.push(w);
            rowAr += ar;
            idx++;
        }
        if (!row.length && idx < maxTake) {
            row.push(wins[idx++]);
        }
        rows.push(row);
    }
    return rows;
}

function computeJustifiedLayout(wins, availW, availH, gap, headerH, allowScroll) {
    const n = wins.length;
    if (!n) return { placements: [], totalHeight: 0 };
    const maxRows = Math.min(n, 16);
    let best = null;

    for (let R = 1; R <= maxRows; R++) {
        const rows = partitionBalancedRows(wins, R);
        const rowMetrics = rows.map(row => {
            const sumAr = row.reduce((s, w) => s + (w.ar || 16 / 9), 0);
            const natH = Math.max(40, (availW - gap * (row.length - 1)) / Math.max(0.1, sumAr));
            return { row, sumAr, natH };
        });

        const sumNatVideoH = rowMetrics.reduce((s, rm) => s + rm.natH, 0);
        const fixedOverhead = rows.length * headerH + Math.max(0, rows.length - 1) * gap;
        const totalNatH = sumNatVideoH + fixedOverhead;
        const minNatH = Math.min(...rowMetrics.map(rm => rm.natH));

        let scale = 1;
        let fitsScreen = totalNatH <= availH;
        if (!fitsScreen) {
            const availVideoH = Math.max(40, availH - fixedOverhead);
            const sFit = Math.max(0.05, availVideoH / Math.max(1, sumNatVideoH));
            if (!allowScroll) {
                scale = Math.min(1, sFit);
                fitsScreen = true;
            } else if (minNatH * sFit >= 160) {
                scale = Math.min(1, sFit);
                fitsScreen = true;
            } else {
                scale = 1;
                fitsScreen = false;
            }
        }

        const minFinalH = minNatH * scale;
        const totalArea = rowMetrics.reduce((s, rm) => {
            const vh = rm.natH * scale;
            return s + vh * vh * rm.sumAr;
        }, 0);

        let score = totalArea;
        if (allowScroll && minFinalH < 160) {
            score *= (minFinalH / 160) * 0.25;
        }
        if (allowScroll && fitsScreen && minFinalH >= 160) {
            score *= 1.12;
        }

        if (!best || score > best.score) {
            best = { score, rowMetrics, scale };
        }
    }

    const placements = [];
    let curY = 0;
    for (const rm of best.rowMetrics) {
        const vidH = Math.max(60, rm.natH * best.scale);
        const boxH = vidH + headerH;
        const rowUsedW = rm.row.reduce((s, w) => s + vidH * (w.ar || 16 / 9), 0) + gap * (rm.row.length - 1);
        let curX = Math.max(0, (availW - rowUsedW) / 2);
        for (const w of rm.row) {
            const boxW = Math.max(100, vidH * (w.ar || 16 / 9));
            placements.push({ win: w, x: curX, y: curY, w: boxW, h: boxH });
            curX += boxW + gap;
        }
        curY += boxH + gap;
    }
    return { placements, totalHeight: curY };
}

function layoutVideoWall() {
    if (!mpWindows.length) return;
    const pad = 14;
    const gap = 10;
    const dockReserve = 74;
    const availW = Math.max(320, window.innerWidth - pad * 2);
    const availH = Math.max(240, window.innerHeight - pad - dockReserve);
    const res = computeJustifiedLayout(mpWindows, availW, availH, gap, MP_HEADER_H, true);
    const offsetY = res.totalHeight < availH ? Math.round(pad + (availH - res.totalHeight) / 2) : pad;
    for (const p of res.placements) {
        p.win.x = Math.round(pad + p.x);
        p.win.y = Math.round(offsetY + p.y);
        p.win.w = Math.round(p.w);
        p.win.h = Math.round(p.h);
        applyWinRect(p.win);
    }
    const layer = document.getElementById('mpLayer');
    let spacer = document.getElementById('mpWallSpacer');
    if (!spacer) {
        spacer = document.createElement('div');
        spacer.id = 'mpWallSpacer';
        spacer.style.cssText = 'position:absolute;left:0;width:1px;height:1px;pointer-events:none';
        layer.appendChild(spacer);
    }
    spacer.style.top = Math.round(offsetY + res.totalHeight + dockReserve) + 'px';
}

function autoTileFloating() {
    if (!mpWindows.length) return;
    if (mpWallMode) {
        layoutVideoWall();
        return;
    }
    const pad = 12;
    const gap = 10;
    const topReserve = 12;
    const dockReserve = 76;
    const availW = Math.max(320, window.innerWidth - pad * 2);
    const availH = Math.max(220, window.innerHeight - topReserve - dockReserve);
    const res = computeJustifiedLayout(mpWindows, availW, availH, gap, MP_HEADER_H, false);
    const offsetY = res.totalHeight < availH ? Math.round(topReserve + (availH - res.totalHeight) / 2) : topReserve;
    for (const p of res.placements) {
        p.win.manualSized = true;
        p.win.x = Math.round(pad + p.x);
        p.win.y = Math.round(offsetY + p.y);
        p.win.w = Math.round(p.w);
        p.win.h = Math.round(p.h);
        applyWinRect(p.win);
    }
    showT('⊞ 已按各视频原比例自动平铺');
}

function syncWallObserver() {
    if (mpWallObserver) {
        mpWallObserver.disconnect();
        mpWallObserver = null;
    }
    if (mpWallMode && mpPerfMode && mpWindows.length > 0 && typeof IntersectionObserver !== 'undefined') {
        const layer = document.getElementById('mpLayer');
        mpWallObserver = new IntersectionObserver(function (entries) {
            for (const entry of entries) {
                const winId = Number(entry.target.dataset.winId);
                const w = mpWindows.find(x => x.id === winId);
                if (!w) continue;
                if (entry.isIntersecting) {
                    if (w._offscreenPaused) {
                        w._offscreenPaused = false;
                        w.video.play().catch(() => {});
                    }
                } else {
                    if (!w.video.paused) {
                        w._offscreenPaused = true;
                        w.video.pause();
                    }
                }
            }
        }, { root: layer, rootMargin: '120px' });
        for (const w of mpWindows) mpWallObserver.observe(w.el);
    } else {
        for (const w of mpWindows) {
            if (w._offscreenPaused) {
                w._offscreenPaused = false;
                w.video.play().catch(() => {});
            }
        }
    }
}

function syncControlsForPerf() {
    const hideControls = mpWallMode && mpPerfMode;
    for (const w of mpWindows) {
        if (hideControls && !w.video.paused && !w._hasWarn && !w.el.matches(':hover')) {
            w.video.controls = false;
        } else {
            w.video.controls = true;
        }
    }
}

function setWallMode(on) {
    mpWallMode = !!on && mpWindows.length > 0;
    const layer = document.getElementById('mpLayer');
    const backdrop = document.getElementById('mpBackdrop');
    layer.classList.toggle('wall', mpWallMode);
    backdrop.classList.toggle('on', mpWallMode);
    document.body.classList.toggle('wall-active', mpWallMode);
    document.getElementById('wallBtn').classList.toggle('on', mpWallMode);
    if (mpWallMode) {
        document.body.style.overflow = 'hidden';
        layoutVideoWall();
    } else {
        document.body.style.overflow = '';
        for (const w of mpWindows) {
            if (!w.manualSized) fitFloatingWinToAspect(w);
            else clampFloatingWin(w);
        }
    }
    syncWallObserver();
    syncControlsForPerf();
    scheduleUpdateMpDock();
}

function toggleVideoWall() {
    if (!mpWindows.length) {
        setWallMode(false);
        return;
    }
    setWallMode(!mpWallMode);
}

function togglePauseAllMulti() {
    if (!mpWindows.length) return;
    ensureSpatialAudioCtx();
    const anyPlaying = mpWindows.some(w => !w.video.paused);
    for (const w of mpWindows) {
        w._offscreenPaused = false;
        if (anyPlaying) w.video.pause();
        else w.video.play().catch(() => {});
    }
    scheduleUpdateMpDock();
}

function toggleMuteAllMulti() {
    if (!mpWindows.length) return;
    ensureSpatialAudioCtx();
    const allMuted = mpWindows.every(w => w.video.muted || w.video.volume === 0);
    for (const w of mpWindows) {
        w.video.muted = !allMuted;
        if (!w.video.muted && w.video.volume === 0) w.video.volume = 0.6;
        w.muteBtn.textContent = (w.video.muted || w.video.volume === 0) ? '🔇' : '🔊';
        w.muteBtn.classList.toggle('on', !w.video.muted && w.video.volume > 0);
    }
    scheduleUpdateMpDock();
}

function toggleMuteNewMulti() {
    mpMuteNew = !mpMuteNew;
    localStorage.setItem('mpMuteNew', mpMuteNew ? '1' : '0');
    scheduleUpdateMpDock();
}

function toggleSpatialAudio() {
    mpSpatial = !mpSpatial;
    localStorage.setItem('mpSpatial', mpSpatial ? '1' : '0');
    ensureSpatialAudioCtx();
    if (mpSpatial) {
        for (const w of mpWindows) {
            if (!w.audio) attachWinSpatialAudio(w);
        }
    }
    updateAllWinPans();
    scheduleUpdateMpDock();
    showT(mpSpatial ? '🎧 空间声道已开启：按窗口左右位置分配声道' : '🎧 空间声道已关闭：所有视频居中立体声');
}

function setSpatialSpread(val) {
    mpSpread = parseFloat(val) || 1.6;
    localStorage.setItem('mpSpread', String(mpSpread));
    ensureSpatialAudioCtx();
    updateAllWinPans();
}

function togglePerfMode() {
    mpPerfMode = !mpPerfMode;
    localStorage.setItem('mpPerfMode', mpPerfMode ? '1' : '0');
    syncWallObserver();
    syncControlsForPerf();
    scheduleUpdateMpDock();
    showT(mpPerfMode ? '🚀 流畅模式已开启：屏外自动暂停 & 隐藏多余控件' : '🚀 流畅模式已关闭');
}

function scheduleUpdateMpDock() {
    if (_mpDockRaf) return;
    _mpDockRaf = requestAnimationFrame(function () {
        _mpDockRaf = 0;
        updateMpDock();
    });
}

function updateMpDock() {
    const dock = document.getElementById('mpDock');
    if (!dock) return;
    dock.classList.toggle('on', mpWindows.length > 0);
    document.getElementById('mpDockCnt').textContent = '🎬 多开: ' + mpWindows.length;

    const wallToggle = document.getElementById('mpWallToggleBtn');
    wallToggle.classList.toggle('on', mpWallMode);
    wallToggle.textContent = mpWallMode ? '🪟 悬浮窗' : '🖥️ 视频墙';

    document.getElementById('mpTileBtn').style.display = mpWallMode ? 'none' : '';

    const anyPlaying = mpWindows.some(w => !w.video.paused);
    document.getElementById('mpPauseAllBtn').textContent = anyPlaying ? '⏸ 全部暂停' : '▶ 全部播放';

    const allMuted = mpWindows.length > 0 && mpWindows.every(w => w.video.muted || w.video.volume === 0);
    document.getElementById('mpMuteAllBtn').textContent = allMuted ? '🔊 全部有声' : '🔇 全部静音';

    const muteNewBtn = document.getElementById('mpMuteNewBtn');
    muteNewBtn.classList.toggle('on', mpMuteNew);
    muteNewBtn.textContent = mpMuteNew ? '🔕 新开静音: 开' : '🔔 新开静音: 关';

    const spBtn = document.getElementById('mpSpatialBtn');
    if (spBtn) {
        spBtn.classList.toggle('on', mpSpatial);
        spBtn.textContent = mpSpatial ? '🎧 空间声道: 开' : '🎧 空间声道: 关';
    }
    const spSel = document.getElementById('mpSpreadSel');
    if (spSel) {
        spSel.value = String(mpSpread);
        spSel.style.display = mpSpatial ? '' : 'none';
    }
    const perfBtn = document.getElementById('mpPerfBtn');
    if (perfBtn) {
        perfBtn.classList.toggle('on', mpPerfMode);
        perfBtn.textContent = mpPerfMode ? '🚀 流畅: 开' : '🚀 流畅: 关';
    }
}

// 工具函数
function copyText(txt) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(txt).then(() => showT('📋 已复制路径')).catch(() => showT('❌ 复制失败'));
    } else {
        showT('❌ 当前环境不支持剪贴板写入');
    }
}

function showT(m) {
    const t = document.getElementById('t');
    t.textContent = m;
    t.style.display = 'block';
    clearTimeout(_toastT);
    _toastT = setTimeout(() => { t.style.display = 'none'; }, 2400);
}

function fmt(b) {
    if (!b) return '0B';
    const k = 1024, s = ['B', 'KB', 'MB', 'GB'];
    const i = Math.min(s.length - 1, Math.floor(Math.log(b) / Math.log(k)));
    return (b / Math.pow(k, i)).toFixed(1) + ' ' + s[i];
}

function fmtSz(b) {
    if (!b) return '0B';
    const k = 1024, s = ['B', 'KB', 'MB', 'GB', 'TB'];
    const i = Math.min(s.length - 1, Math.floor(Math.log(b) / Math.log(k)));
    return (b / Math.pow(k, i)).toFixed(2) + ' ' + s[i];
}

function fmtDate(ts) {
    if (!ts) return '';
    const d = new Date(ts * 1000);
    if (isNaN(d.getTime())) return '';
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    return d.getFullYear() + '-' + m + '-' + day;
}

function esc(s) {
    return String(s == null ? '' : s)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function escJs(s) {
    return String(s == null ? '' : s)
        .replace(/\\/g, '\\\\')
        .replace(/'/g, "\\'")
        .replace(/\n/g, '\\n')
        .replace(/\r/g, '');
}

load();
</script>
</body>
</html>"""


# ============================================================
# 查找可用端口与启动入口
# ============================================================
def find_port():
    """优先使用固定端口，被占用则随机分配"""
    try:
        s = socket.socket()
        s.bind((HOST, PORT))
        s.close()
        return PORT
    except OSError:
        with socket.socket() as s:
            s.bind(("", 0))
            return s.getsockname()[1]


def start_stream_pool(main_port, extra_count=9):
    """启动多个同机回环端口分担并发视频流，突破浏览器单域名 6 连接限制"""
    extra_servers = []
    origins = [f"http://{HOST}:{main_port}"]
    for _ in range(extra_count):
        try:
            s = GalleryHTTPServer((HOST, 0), Handler)
            threading.Thread(target=s.serve_forever, daemon=True).start()
            extra_servers.append(s)
            origins.append(f"http://{HOST}:{s.server_address[1]}")
        except Exception:
            break
    Handler.stream_origins = origins
    return extra_servers


def stop_servers(servers):
    for s in servers:
        try:
            s.shutdown()
            s.server_close()
        except Exception:
            pass


def run_standalone():
    """启动独立窗口 (pywebview)"""
    try:
        import webview
    except ImportError:
        safe_print("pywebview 未安装，请运行: pip install pywebview")
        safe_print("或使用默认浏览器模式启动")
        return
    items = scan_files()
    safe_print(f"找到 {len(items)} 个文件")
    threading.Thread(target=gen_thumbnails, args=(items,), daemon=True).start()
    port = find_port()
    with SCAN_LOCK:
        Handler.server_items = items
        Handler.server_base = BASE_DIR
    srv = GalleryHTTPServer((HOST, port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    extra_servers = start_stream_pool(port)
    safe_print(f"\n{'='*45}")
    safe_print("  Steam Workshop 画廊 - 独立窗口")
    safe_print(f"  视频: {sum(1 for i in items if i['type']=='video')}  |  EXE: {sum(1 for i in items if i['type']=='exe')}")
    safe_print(f"{'='*45}\n")
    safe_print("  关闭窗口后程序将退出")
    webview.create_window(
        "Steam Workshop",
        f"http://{HOST}:{port}",
        width=1200,
        height=800,
        min_size=(800, 600),
        resizable=True,
        text_select=True,
    )
    webview.start(private_mode=True)
    stop_servers([srv] + extra_servers)
    safe_print("已停止")


def main():
    safe_print("正在扫描文件...")
    items = scan_files()
    safe_print(f"找到 {len(items)} 个文件")
    safe_print("正在后台检查并生成缺失缩略图...")
    threading.Thread(target=gen_thumbnails, args=(items,), daemon=True).start()

    port = find_port()
    videos = sum(1 for i in items if i["type"] == "video")
    exes = sum(1 for i in items if i["type"] == "exe")

    with SCAN_LOCK:
        Handler.server_items = items
        Handler.server_base = BASE_DIR
    srv = GalleryHTTPServer((HOST, port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    extra_servers = start_stream_pool(port)

    safe_print(f"\n{'='*45}")
    safe_print("  Steam Workshop 画廊")
    safe_print(f"  视频: {videos}  |  EXE: {exes}")
    safe_print(f"  URL: http://{HOST}:{port}  (并发流端口: {len(Handler.stream_origins)})")
    safe_print(f"{'='*45}\n")

    safe_print("  正在打开浏览器...")
    safe_print("  按 Ctrl+C 停止")
    safe_print("  独立窗口模式: python gallery_server.py --standalone")
    webbrowser.open(f"http://{HOST}:{port}")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        stop_servers([srv] + extra_servers)
        safe_print("已停止")


if __name__ == "__main__":
    try:
        if "--browser" in sys.argv:
            items = scan_files()
            safe_print(f"找到 {len(items)} 个文件")
            threading.Thread(target=gen_thumbnails, args=(items,), daemon=True).start()
            port = find_port()
            with SCAN_LOCK:
                Handler.server_items = items
                Handler.server_base = BASE_DIR
            srv = GalleryHTTPServer((HOST, port), Handler)
            extra_servers = start_stream_pool(port)
            webbrowser.open(f"http://{HOST}:{port}")
            try:
                srv.serve_forever()
            finally:
                stop_servers([srv] + extra_servers)
        elif "--standalone" in sys.argv:
            run_standalone()
        else:
            main()
            input("按 Enter 键退出...")
    except Exception:
        err = traceback.format_exc()
        safe_print(f"错误: {err}")
        with open("error_log.txt", "w", encoding="utf-8") as f:
            f.write(err)
        safe_print("已写入 error_log.txt")
        input("按 Enter 退出...")
        sys.exit(1)
