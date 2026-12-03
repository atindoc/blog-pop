#!/usr/bin/env python3
"""Blog Studio: a small localhost-only UI for the blog maintenance scripts."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse


ROOT = Path(__file__).resolve().parent.parent
COVERS = ROOT / "static" / "img" / "cover-library"
STATE_FILE = ROOT / ".blog-studio-state.json"
HOST = "127.0.0.1"
PORT = int(os.environ.get("BLOG_STUDIO_PORT", "8790"))
MAX_UPLOAD = 12 * 1024 * 1024
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}
PUBLISH_LOCK = threading.Lock()
SERVER = None
CLIENT_LOCK = threading.Lock()
CLIENT_LAST_SEEN = 0.0
CLIENT_CLOSE_AT = 0.0


def read_preferences() -> dict:
    try:
        value = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_category_preference(category: object) -> None:
    value = str(category or "").strip()
    categories = {path.name for path in (ROOT / "content" / "posts").iterdir()
                  if path.is_dir()}
    if value not in categories:
        raise ValueError("分类不存在")
    preferences = read_preferences()
    preferences["new_post_category"] = value
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(preferences, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    temporary.replace(STATE_FILE)


def run(command: list[str], timeout: int = 120) -> dict:
    try:
        result = subprocess.run(
            command, cwd=ROOT, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "操作超时，请在终端检查运行状态。"}
    output = (result.stdout + result.stderr).strip()
    return {
        "ok": result.returncode == 0,
        "output": output,
        "error": None if result.returncode == 0 else (output or "操作失败"),
    }


def safe_name(name: str) -> str:
    stem = Path(name).stem.strip() or "cover"
    stem = re.sub(r"[^\w\-\u4e00-\u9fff]+", "-", stem, flags=re.UNICODE).strip("-")
    return stem[:80] or "cover"


def cover_items() -> list[dict]:
    COVERS.mkdir(parents=True, exist_ok=True)
    items = []
    for path in sorted(COVERS.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if path.is_file() and path.suffix.lower() in IMAGE_EXTS:
            items.append({
                "name": path.name,
                "url": "/media/" + path.name,
                "size": path.stat().st_size,
            })
    return items


def add_cover(payload: dict) -> dict:
    data, ext = decode_image(str(payload.get("data", "")))
    COVERS.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()[:8]
    target = COVERS / f"{safe_name(payload.get('name', 'cover'))}-{digest}{ext}"
    target.write_bytes(data)
    return {"name": target.name, "url": "/media/" + target.name, "size": len(data)}


def decode_image(raw: str) -> tuple[bytes, str]:
    match = re.fullmatch(r"data:(image/[\w.+-]+);base64,(.+)", raw, re.S)
    if not match:
        raise ValueError("请选择有效的图片文件")
    data = base64.b64decode(match.group(2), validate=True)
    if not data or len(data) > MAX_UPLOAD:
        raise ValueError("图片不能为空，且大小不能超过 12 MB")
    mime = match.group(1).lower()
    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
           "image/gif": ".gif", "image/avif": ".avif"}.get(mime)
    if not ext:
        raise ValueError("仅支持 JPG、PNG、WEBP、GIF 或 AVIF")
    return data, ext


def remove_cover(name: str) -> None:
    target = (COVERS / Path(name).name).resolve()
    if target.parent != COVERS.resolve() or not target.is_file():
        raise ValueError("封面资源不存在")
    target.unlink()


def touch_cover(name: str) -> None:
    target = (COVERS / Path(name).name).resolve()
    if target.parent != COVERS.resolve() or not target.is_file():
        raise ValueError("封面资源不存在")
    target.touch()


def import_existing_covers() -> int:
    COVERS.mkdir(parents=True, exist_ok=True)
    known = {hashlib.sha256(p.read_bytes()).hexdigest() for p in COVERS.iterdir() if p.is_file()}
    count = 0
    for path in (ROOT / "content" / "posts").rglob("*"):
        if not path.is_file() or path.suffix.lower() not in IMAGE_EXTS:
            continue
        if "cover" not in path.stem.lower() and path.name.lower() not in {"lc.jpg", "go.png"}:
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest in known:
            continue
        target = COVERS / f"{safe_name(path.parent.name)}-{digest[:8]}{path.suffix.lower()}"
        shutil.copy2(path, target)
        known.add(digest)
        count += 1
    return count


def locate_created_markdown(output: str) -> Path | None:
    matches = re.findall(r"(?:已创建:\s*)?([^\n]+\.md)", output)
    for value in reversed(matches):
        candidate = (ROOT / value.strip()).resolve()
        if candidate.is_file() and str(candidate).startswith(str(ROOT.resolve())):
            return candidate
    return None


def apply_cover(md: Path, cover_name: str, title: str) -> None:
    source = (COVERS / Path(cover_name).name).resolve()
    if not source.is_file() or source.parent != COVERS.resolve():
        raise ValueError("所选封面不存在")
    target = md.parent / ("cover" + source.suffix.lower())
    shutil.copy2(source, target)
    text = md.read_text(encoding="utf-8")
    cover_block = f'cover:\n  image: "{target.name}"\n  alt: "{title} 封面"'
    if re.search(r"(?m)^cover:\s*\n(?:^[ \t]+.*\n?)*", text):
        text = re.sub(r"(?m)^cover:\s*\n(?:^[ \t]+.*\n?)*", cover_block + "\n", text, count=1)
    else:
        end = text.find("\n---", 3)
        if end < 0:
            raise ValueError("新文章 front matter 格式异常")
        text = text[:end] + "\n" + cover_block + text[end:]
    md.write_text(text, encoding="utf-8")


def apply_inline_cover(md: Path, raw: str, title: str) -> None:
    data, ext = decode_image(raw)
    target = md.parent / ("cover" + ext)
    target.write_bytes(data)
    text = md.read_text(encoding="utf-8")
    cover_block = f'cover:\n  image: "{target.name}"\n  alt: "{title} 封面"'
    if re.search(r"(?m)^cover:\s*\n(?:^[ \t]+.*\n?)*", text):
        text = re.sub(r"(?m)^cover:\s*\n(?:^[ \t]+.*\n?)*", cover_block + "\n", text, count=1)
    else:
        end = text.find("\n---", 3)
        if end < 0:
            raise ValueError("新文章 front matter 格式异常")
        text = text[:end] + "\n" + cover_block + text[end:]
    md.write_text(text, encoding="utf-8")


def normalize_title(raw: object) -> str:
    value = str(raw or "").strip()
    # Keep accepting the old quoted form, but no longer require it.
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        value = value[1:-1].strip()
    if not value:
        raise ValueError("标题不能为空")
    if '"' in value:
        raise ValueError("标题内容中不能包含英文双引号")
    return value


def post_title(path: Path) -> str:
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:4000]
    except OSError:
        return ""
    match = re.search(r'(?m)^title:\s*["\']?(.*?)["\']?\s*$', head)
    return match.group(1).strip() if match else ""


def matching_posts(title: str) -> list[Path]:
    root = ROOT / "content" / "posts"
    return [path for path in root.rglob("*.md")
            if path.name not in {"_index.md", "Info.md"} and post_title(path) == title]


def update_post_front_matter(md: Path, title: str, category: str, slug: str) -> None:
    text = md.read_text(encoding="utf-8")
    replacements = {
        "title": f'title: "{title}"',
        "url": f'url: "/posts/{category}/{slug}/"',
        "categories": f'categories: ["{category}"]',
    }
    for key, line in replacements.items():
        pattern = rf"(?m)^{key}:.*$"
        if re.search(pattern, text):
            text = re.sub(pattern, line, text, count=1)
        else:
            end = text.find("\n---", 3)
            if end < 0:
                raise ValueError("现有文章 front matter 格式异常")
            text = text[:end] + "\n" + line + text[end:]
    md.write_text(text, encoding="utf-8")


def update_existing_post(matches: list[Path], title: str, category: str) -> tuple[Path, int]:
    slug = re.sub(r"-+", "-", re.sub(r"[/:|？?\s]+", "-", title)).strip("-")
    destination = ROOT / "content" / "posts" / category / slug

    def score(path: Path) -> tuple[int, int, float]:
        text = path.read_text(encoding="utf-8", errors="ignore")
        body = text.split("---", 2)[-1]
        meaningful = len(re.sub(rf"(?m)^#\s+{re.escape(title)}\s*$", "", body).strip())
        correct_category = int((ROOT / "content" / "posts" / category) in path.parents)
        return meaningful, correct_category, path.stat().st_mtime

    source = max(matches, key=score)
    removed = 0
    for duplicate in matches:
        if duplicate == source:
            continue
        duplicate_dir = duplicate.parent
        if duplicate_dir == destination and source.parent != destination:
            shutil.rmtree(duplicate_dir)
        elif duplicate_dir != source.parent:
            shutil.rmtree(duplicate_dir)
        removed += 1

    if source.parent != destination:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise ValueError(f"目标目录已存在，无法移动：{destination.relative_to(ROOT)}")
        shutil.move(str(source.parent), str(destination))
        source = destination / source.name

    expected_md = destination / f"{slug}.md"
    if source != expected_md:
        if expected_md.exists():
            raise ValueError(f"目标文章文件已存在：{expected_md.relative_to(ROOT)}")
        source.rename(expected_md)
        source = expected_md
    update_post_front_matter(source, title, category, slug)
    return source, removed


def create_post(payload: dict) -> dict:
    title = normalize_title(payload.get("title", ""))
    category = str(payload.get("category", "essay")).strip()
    collection = str(payload.get("collection", "")).strip()
    if not title or not category:
        raise ValueError("标题和分类不能为空")
    save_category_preference(category)
    if category.lower() in {"book", "movie", "cs"} and not collection:
        raise ValueError("该分类需要选择或输入所属书、电影或专题")
    matches = matching_posts(title)
    if matches and not collection:
        md, removed = update_existing_post(matches, title, category)
        result = {"ok": True, "action": "updated", "output": f"已更新现有文章：{md.relative_to(ROOT)}"}
        if removed:
            result["output"] += f"\n已清理 {removed} 个同标题重复版本"
    else:
        args = [str(ROOT / "sh" / "new.sh"), title, category]
        if collection:
            args.append(collection)
        result = run(args)
        md = locate_created_markdown(result["output"]) if result["ok"] else None
    if md:
        result["file"] = str(md.relative_to(ROOT))
    if result["ok"] and payload.get("coverData"):
        if not md:
            result = {"ok": False, "error": "文章已创建，但没有定位到 Markdown，封面未写入。", "output": result["output"]}
        else:
            apply_inline_cover(md, str(payload["coverData"]), title)
            result["output"] += "\n已使用本次粘贴的封面（未加入封面库）"
    elif result["ok"] and payload.get("cover"):
        if not md:
            result = {"ok": False, "error": "文章已创建，但没有定位到 Markdown，封面未写入。", "output": result["output"]}
        else:
            apply_cover(md, str(payload["cover"]), title)
            result["output"] += f"\n已选用封面: {payload['cover']}"
    return result


def open_editor(payload: dict) -> dict:
    value = str(payload.get("file", "")).strip()
    target = (ROOT / value).resolve()
    content = (ROOT / "content").resolve()
    if not target.is_file() or content not in target.parents or target.suffix.lower() != ".md":
        raise ValueError("只能打开博客 content 目录中的 Markdown 文件")
    editor = os.environ.get("BLOG_EDITOR") or shutil.which("typora") or shutil.which("xdg-open")
    if not editor:
        raise ValueError("没有找到 Typora，请安装 Typora 或设置 BLOG_EDITOR")
    subprocess.Popen([editor, str(target)], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    return {"ok": True, "output": f"已在 Typora 中打开：{target.relative_to(ROOT)}"}


def client_watchdog() -> None:
    global CLIENT_CLOSE_AT
    while True:
        time.sleep(1)
        with CLIENT_LOCK:
            close_at = CLIENT_CLOSE_AT
            last_seen = CLIENT_LAST_SEEN
        # pagehide 后留出刷新重连时间；异常退出则在十分钟无心跳后回收。
        should_stop = bool(close_at and time.monotonic() >= close_at)
        should_stop = should_stop or bool(last_seen and time.monotonic() - last_seen > 600)
        if should_stop and SERVER:
            SERVER.shutdown()
            return


STAR_BELONGS = {"page", "course", "tool"}
TOOL_HOSTS = ("github.com", "gitlab.com", "notion.so", "figma.com", "vercel.com",
              "netlify.com", "npmjs.com", "pypi.org", "docker.com", "obsidian.md",
              "jetbrains.com", "postman.com", "code.visualstudio.com", "blender.org",
              "chatgpt.com", "claude.ai", "gemini.google.com", "stackoverflow.com")
COURSE_HOSTS = ("coursera.org", "udemy.com", "edx.org", "khanacademy.org",
                "cs50.harvard.edu", "runoob.com", "w3schools.com", "leetcode.cn",
                "leetcode.com", "bilibili.com", "mooc.org", "xuetangx.com")


def read_post(payload: dict) -> dict:
    """Return the markdown body of a post for the inline preview."""
    raw = str(payload.get("file", "")).strip()
    target = (ROOT / raw).resolve()
    posts_root = (ROOT / "content" / "posts").resolve()
    if not target.is_file() or posts_root not in target.parents or target.suffix.lower() != ".md":
        raise ValueError("找不到这篇文章")
    text = target.read_text(encoding="utf-8", errors="ignore")
    title = target.stem
    body = text
    if text.startswith("---"):
        match = re.match(r"---\s*\n(.*?)\n---\s*\n?", text, re.S)
        if match:
            front, body = match.group(1), text[match.end():]
            found = re.search(r'(?m)^title:\s*(.+?)\s*$', front)
            if found:
                title = found.group(1).strip().strip('"\'')
    body = body.strip()
    # 预览只放正文：标题已在列表里显示，去掉正文开头重复的一级标题
    heading = re.match(r"^#\s+(.+?)\s*(?:\n|$)", body)
    if heading and heading.group(1).strip() == title.strip():
        body = body[heading.end():].lstrip("\n")
    return {"ok": True, "title": title, "body": body, "file": raw}


def fetch_html(url: str) -> str:
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) BlogPop/1.0",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    with urllib.request.urlopen(request, timeout=9) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read(1_500_000).decode(charset, errors="ignore")


def meta_content(page: str, key: str) -> str:
    pattern = re.compile(
        r"<meta[^>]+(?:name|property)\s*=\s*[\"']" + re.escape(key) + r"[\"'][^>]*>", re.I)
    for tag in pattern.findall(page):
        content = re.search(r"content\s*=\s*[\"'](.*?)[\"']", tag, re.S | re.I)
        if content:
            return html.unescape(content.group(1)).strip()
    return ""


COURSE_HINTS = ("course", "courses", "learn", "lesson", "lecture", "tutorial",
                "mooc", "教学", "课程", "教程", "公开课")
TOOL_HINTS = ("tool", "tools", "toolkit", "cli", "sdk", "download", "release",
              "工具", "插件")


def guess_belong(host: str, url: str = "", text: str = "") -> str:
    if any(host == item or host.endswith("." + item) for item in TOOL_HOSTS):
        return "tool"
    if any(host == item or host.endswith("." + item) for item in COURSE_HOSTS):
        return "course"
    path = (urlparse(url).path if url else "").lower()
    haystack = f"{path} {text}".lower()
    if any(hint in haystack for hint in COURSE_HINTS):
        return "course"
    if any(hint in haystack for hint in TOOL_HINTS):
        return "tool"
    return "page"


def parse_bookmark(payload: dict) -> dict:
    """Fetch a URL and derive title / description / belong for the 收藏 form."""
    url = str(payload.get("url", "")).strip()
    if not re.match(r"^https?://", url, re.I):
        raise ValueError("请填写以 http:// 或 https:// 开头的网址")
    host = (urlparse(url).hostname or "").lower()
    title = info = ""
    try:
        page = fetch_html(url)
    except Exception as exc:  # network hiccup: still return a usable suggestion
        fallback = host.removeprefix("www.").split(".")[0]
        return {"ok": True, "parsed": False, "host": host,
                "title": fallback.title() if fallback else url,
                "info": "", "belong": guess_belong(host, url),
                "warning": f"未能读取网页内容（{exc}），请手动补充标题和介绍。"}
    match = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    if match:
        title = html.unescape(re.sub(r"\s+", " ", match.group(1))).strip()
    site = meta_content(page, "og:site_name")
    info = meta_content(page, "description") or meta_content(page, "og:description")
    info = re.sub(r"\s+", " ", info).strip()
    if len(info) > 120:
        info = info[:120].rstrip(" ，,。.；;") + "…"
    if not title:
        title = site or host.removeprefix("www.")
    title = re.sub(r"^GitHub\s*[-–]\s*", "", title)
    title = re.sub(r"\s*[·|]\s*GitHub$", "", title).strip()
    return {"ok": True, "parsed": True, "host": host, "title": title,
            "info": info, "belong": guess_belong(host, url, f"{title} {info}")}


def library_state() -> dict:
    post_root = ROOT / "content" / "posts"
    categories = sorted(p.name for p in post_root.iterdir() if p.is_dir())
    collections = {}
    for category in ("book", "movie", "CS"):
        root = post_root / category
        collections[category] = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.exists() else []
    recent = []
    for path in post_root.rglob("*.md"):
        if path.name in {"_index.md", "Info.md"}:
            continue
        try:
            head = path.read_text(encoding="utf-8", errors="ignore")[:3000]
            title_match = re.search(r'(?m)^title:\s*["\']?(.*?)["\']?\s*$', head)
            title = title_match.group(1).strip().strip('"\'') if title_match else path.stem
            recent.append({"title": title, "file": str(path.relative_to(ROOT)),
                           "modified": path.stat().st_mtime})
        except OSError:
            continue
    recent.sort(key=lambda item: item["modified"], reverse=True)
    preferred_category = read_preferences().get("new_post_category", "")
    if preferred_category not in categories:
        preferred_category = ""
    return {"categories": categories, "collections": collections,
            "preferredCategory": preferred_category,
            "covers": cover_items(), "recent": recent[:5]}


INDEX = r'''<!doctype html>
<html lang="zh-CN" class="notranslate" translate="no"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Blog Pop 博客工作台</title>
<meta name="google" content="notranslate"><meta http-equiv="Content-Language" content="zh-CN"><meta name="theme-color" content="#feca57"><meta name="application-name" content="Blog Pop 博客工作台">
<link rel="icon" href="/favicon.svg" type="image/svg+xml"><link rel="apple-touch-icon" href="/favicon.svg"><link rel="manifest" href="/manifest.webmanifest">
<style>
:root{--paper:#fdf6e3;--coral:#ff6b6b;--honey:#feca57;--blue:#48dbfb;--pink:#ff9ff3;--mint:#1dd1a1;--grape:#5f27cd;--ink:#000;--space:8px}*{box-sizing:border-box}body{margin:0;background:var(--blue);color:#000;font:700 16px/1.5 Inter,"Arial Black",Helvetica,sans-serif}button,input,select,textarea{font:inherit;color:inherit}button{cursor:pointer}.shell{width:min(1440px,calc(100% - 32px));min-height:calc(100vh - 32px);margin:16px auto;border:4px solid #000;background:var(--paper);box-shadow:12px 12px 0 #000;overflow:hidden}.appbar{height:74px;display:flex;align-items:center;gap:14px;padding:10px 18px;border-bottom:4px solid #000;background:var(--honey)}.app-icon{width:50px;height:50px;display:block}.app-name{font-size:24px;font-weight:900;line-height:1}.app-subtitle{font-size:13px;letter-spacing:.06em}.app-state{margin-left:auto;display:flex;align-items:center;gap:8px;padding:7px 12px;border:3px solid #000;background:var(--mint);font-size:13px}.app-state::before{content:"";width:10px;height:10px;border:2px solid #000;border-radius:50%;background:#fff}.workspace{display:grid;grid-template-columns:230px minmax(0,1fr);min-height:calc(100vh - 110px)}.sidebar{padding:22px 18px;border-right:4px solid #000;background:var(--pink)}.sidebar-label{margin:0 0 14px;font-size:13px;letter-spacing:.08em;text-transform:uppercase}.mainspace{min-width:0;padding:28px 34px 64px;overflow:hidden}.hero{position:relative;margin:0 8px 34px 0;padding:24px 28px;border:4px solid #000;background:var(--honey);box-shadow:8px 8px 0 #000}.hero h1{margin:0;font-size:clamp(34px,5vw,58px);font-weight:900;line-height:.95;letter-spacing:-.04em}.hero p{margin:10px 0 0;max-width:680px;font-size:16px}.shape{position:absolute;border:4px solid #000;transition:transform 150ms ease-out}.s1{width:45px;height:45px;border-radius:50%;background:var(--pink);right:7%;top:-22px}.s2{width:36px;height:36px;background:var(--blue);right:-15px;bottom:16px;transform:rotate(15deg)}.hero:hover .s1{transform:translate(-8px,7px) rotate(18deg)}.hero:hover .s2{transform:translate(7px,-9px) rotate(40deg)}.tabs{display:grid;gap:13px}.tab,.pop{min-height:48px;padding:10px 16px;border:4px solid #000;border-radius:0;background:#fff;box-shadow:6px 6px 0 #000;font-weight:900;letter-spacing:.04em;transition:all 150ms ease-out}.tab{text-align:left}.tab:hover,.pop:hover{background:var(--blue);box-shadow:9px 9px 0 #000}.tab:active,.pop:active{transform:translate(6px,6px);box-shadow:none}.tab[aria-selected=true]{background:var(--coral);color:#fff}.tab:focus-visible,.pop:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{outline:3px solid var(--grape);outline-offset:3px}.panel{display:none}.panel.active{display:block}.grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(320px,.8fr);gap:28px}.card{position:relative;padding:28px;border:4px solid #000;background:#fff;box-shadow:8px 8px 0 #000}.card h2{margin:0 0 20px;font-size:32px;line-height:1.05;font-weight:900}.card:hover h2{color:var(--grape)}label{display:block;margin:16px 0 6px;text-transform:uppercase;letter-spacing:.06em;font-size:14px}input,select,textarea{width:100%;min-height:48px;padding:10px 14px;border:4px solid #000;border-radius:0;background:#fff}input:focus,select:focus,textarea:focus{outline:none;border-color:var(--blue);box-shadow:4px 4px 0 var(--honey)}textarea{min-height:110px;resize:vertical}.actions{display:flex;flex-wrap:wrap;gap:16px;margin-top:24px}.primary{background:var(--coral);color:#fff}.secondary{background:var(--blue)}.danger{background:var(--honey)}.cover-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:18px;margin-top:20px}.cover{position:relative;padding:0;border:4px solid #000;background:#fff;box-shadow:5px 5px 0 #000;overflow:hidden;transition:all 150ms ease-out}.cover img{display:block;width:100%;aspect-ratio:16/10;object-fit:cover}.cover:hover{box-shadow:9px 9px 0 #000}.cover:hover img{transform:rotate(-1deg) scale(1.03)}.cover.selected{outline:6px solid var(--mint);outline-offset:0}.drop{display:grid;place-items:center;min-height:180px;padding:24px;border:4px dashed #000;background:var(--pink);text-align:center}.drop.drag{background:var(--mint)}.status{display:none;margin-top:22px;padding:16px;border:4px solid #000;background:var(--mint);white-space:pre-wrap}.status.show{display:block;cursor:pointer}.status.error{background:var(--coral);color:#000}.hint{font-size:14px}.zig{height:16px;margin:42px 0;background:linear-gradient(135deg,transparent 8px,#000 8px,#000 11px,transparent 11px) 0 0/22px 16px}.empty{padding:24px;border:4px dashed #000;background:var(--honey);text-align:center}@media(max-width:820px){body{background:var(--paper)}.shell{width:100%;min-height:100vh;margin:0;border:0;box-shadow:none}.workspace{display:block}.sidebar{border-right:0;border-bottom:4px solid #000;padding:14px 16px}.sidebar-label{display:none}.tabs{display:flex;overflow-x:auto;padding:0 0 7px}.tab{flex:0 0 auto}.mainspace{padding:24px 18px 56px}.grid{grid-template-columns:1fr}.card{padding:20px}.cover-grid{grid-template-columns:repeat(2,1fr)}}@media(max-width:520px){.app-subtitle,.app-state{display:none}.app-name{font-size:21px}.hero{padding:20px}.mainspace{padding-inline:14px}}@media(prefers-reduced-motion:reduce){*,*::before,*::after{transition:none!important;scroll-behavior:auto!important}.hero:hover .shape,.cover:hover img{transform:none}}
.app-publish{margin-left:auto;background:var(--coral);color:#fff}.library-tip{margin-top:22px;padding:10px 12px;border:3px solid #000;background:var(--mint)}
.app-publish{margin-left:auto}.sound-toggle{display:grid;place-items:center;flex:0 0 auto;width:48px;min-height:48px;padding:6px;border:3px solid #000;background:var(--mint);color:#000;box-shadow:4px 4px 0 #000;line-height:1;transition:transform 120ms ease-out,box-shadow 120ms ease-out,background 120ms ease-out}.sound-toggle:hover{background:var(--blue)}.sound-toggle:focus-visible{outline:3px solid var(--grape);outline-offset:3px}.sound-toggle:active{transform:translate(4px,4px);box-shadow:none}.sound-toggle[aria-pressed=false]{background:#ddd;color:#555;box-shadow:2px 2px 0 #000}.sound-icon{display:block;width:29px;height:29px;overflow:visible}.sound-icon .music-note{fill:currentColor;stroke:currentColor;stroke-width:1.5;stroke-linejoin:round}.sound-icon .sound-slash{fill:none;stroke:var(--coral);stroke-width:3.4;stroke-linecap:round;opacity:0;transition:opacity 120ms ease-out}.sound-toggle[aria-pressed=false] .sound-slash{opacity:1}.app-publish[disabled]{cursor:progress;opacity:.65;box-shadow:3px 3px 0 #000;transform:none}.modal-note{margin:0;font-size:15px;line-height:1.65}.cover-choice{position:relative;display:flex;align-items:center;justify-content:center;width:210px;min-height:118px;margin-top:22px;border:4px dashed #000;background:#fff;overflow:hidden;cursor:pointer;transition:all 150ms ease-out}.cover-choice:hover,.cover-choice:focus-visible{background:var(--honey);box-shadow:6px 6px 0 #000;outline:none}.cover-placeholder{display:grid;gap:3px;padding:16px;text-align:center}.cover-placeholder span{font-size:13px}.cover-choice img{display:block;width:100%;height:118px;object-fit:cover}.cover-choice.has-cover .cover-placeholder{display:none}.cover-choice #clearCover{position:absolute;top:7px;right:7px;min-height:34px;padding:3px 9px;border:3px solid #000;background:var(--coral);color:#fff;font-size:13px;font-weight:900;cursor:pointer}.compact-covers{grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.compact-covers .cover img{aspect-ratio:3/2}.recent-list{display:grid;gap:16px;margin-top:22px}.recent-item{display:flex;gap:12px;align-items:center;justify-content:flex-start;width:100%;min-height:72px;padding:14px 18px;border:4px solid #000;background:#fff;box-shadow:5px 5px 0 #000;text-align:left;cursor:pointer;transition:all 150ms ease-out}.recent-item:hover{background:var(--blue);box-shadow:8px 8px 0 #000}.recent-item:active{transform:translate(5px,5px);box-shadow:none}.recent-title{font-size:17px;font-weight:900}.global-publishing{margin:0 8px 24px 0}.library-picker{align-self:start}
.appbar{height:88px;padding-inline:22px}.app-icon{width:58px;height:58px}.app-brand{min-width:0}.app-name{font-size:27px}.app-subtitle{margin-top:5px;font-size:14px}.category-trigger{display:flex;align-items:center;justify-content:space-between;width:100%;min-height:48px;padding:10px 14px;border:4px solid #000;background:#fff;text-align:left;font-weight:900;cursor:pointer}.category-trigger:hover{background:var(--blue);box-shadow:4px 4px 0 var(--honey)}.cover-field{margin-top:26px}.cover-field>label{display:block;margin-bottom:8px;font-size:15px;font-weight:900}.cover-choice{width:220px;min-height:128px;margin-top:6px;border:0;border-bottom:4px dashed #000;background:#fff;box-shadow:none}.cover-choice:hover,.cover-choice:focus-visible{background:#fff;box-shadow:none;outline:4px solid var(--blue);outline-offset:2px}.cover-empty{width:100%;height:124px;background:var(--paper)}.cover-choice.has-cover .cover-empty{display:none}.cover-choice img{height:124px}.recent-item{display:flex}.modal-layer{position:fixed;inset:0;z-index:1000;display:grid;place-items:center;padding:20px;background:rgba(0,0,0,.55);overflow:auto}.modal-layer[hidden]{display:none}.modal-card{position:relative;display:flex;flex-direction:column;width:min(640px,100%);max-height:calc(100dvh - 40px);padding:28px;border:4px solid #000;background:var(--paper);box-shadow:12px 12px 0 #000;overflow:hidden}.modal-card h2{flex:0 0 auto;margin:0 0 18px;font-size:28px;line-height:1.1}.modal-card #modalBody{min-height:0;overflow:auto;overflow-wrap:anywhere;white-space:pre-wrap;overscroll-behavior:contain;padding:2px 10px 2px 2px}.modal-shape{position:absolute;right:24px;top:-18px;width:38px;height:38px;border:4px solid #000;border-radius:50%;background:var(--pink)}.modal-actions{display:flex;flex:0 0 auto;justify-content:flex-end;gap:14px;margin-top:24px;padding-top:4px}.modal-check{display:flex;flex:0 0 auto;align-items:center;gap:10px;margin-top:18px;text-transform:none;letter-spacing:0}.modal-check input{width:22px;min-height:22px;accent-color:var(--mint)}.modal-check[hidden],.modal-actions[hidden]{display:none}.category-options{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}.category-option{min-height:48px;padding:8px 12px;border:4px solid #000;background:#fff;font-weight:900;text-align:left;cursor:pointer}.category-option:hover,.category-option:focus-visible{background:var(--blue);box-shadow:4px 4px 0 #000;outline:none}
.new-card{padding:36px}.new-card h2{margin-bottom:28px;font-size:38px}.new-card>label{margin-top:22px;font-size:15px}.category-field{position:relative}.category-menu{position:absolute;z-index:40;top:calc(100% + 8px);left:0;right:0;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;padding:14px;border:4px solid #000;background:var(--paper);box-shadow:8px 8px 0 #000}.category-menu[hidden]{display:none}.category-menu .category-option[aria-selected=true]{background:var(--coral);color:#fff}.star-category-field{max-width:100%}.star-category-menu{grid-template-columns:repeat(3,minmax(0,1fr))}.cover-choice{width:min(300px,100%);min-height:170px;margin-top:8px;border:4px dashed #000;background:#fff}.cover-choice:hover,.cover-choice:focus-visible{outline:0;background:var(--paper);box-shadow:5px 5px 0 var(--blue)}.cover-empty{width:100%;height:162px;background:#fff}.cover-choice img{height:162px}.grid{grid-template-columns:minmax(0,1fr) minmax(236px,.58fr)}#library{grid-template-columns:repeat(auto-fill,minmax(172px,1fr));gap:18px}#library .cover{border-width:3px;box-shadow:4px 4px 0 #000}#library .cover img{aspect-ratio:3/2}.compact-covers{grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}.compact-covers .cover{border-width:3px;box-shadow:4px 4px 0 #000}.compact-covers .cover img{aspect-ratio:3/2}.library-picker{min-width:0;align-self:start;position:sticky;top:0;padding:20px 20px 22px}.library-picker h2{margin-bottom:12px;font-size:25px}.library-picker .cover-grid{max-height:min(62vh,540px);overflow:auto;padding:2px 8px 8px 2px;margin-top:10px}.cover-choice img[hidden]{display:none}.cover-empty{height:150px;background:repeating-linear-gradient(45deg,#fff 0 12px,#f4efe1 12px 24px)}.recent-block{display:grid}.recent-item{display:flex}.recent-item[aria-expanded=true]{background:var(--blue);box-shadow:8px 8px 0 #000}.recent-preview{margin:12px 0 6px;padding:20px 24px;border:4px solid #000;background:var(--paper);box-shadow:5px 5px 0 #000;max-height:min(60vh,520px);overflow:auto}.recent-row{display:flex;align-items:center;justify-content:flex-start;gap:10px}.recent-row .recent-item{flex:0 1 auto;width:auto;max-width:calc(100% - 92px);min-width:0;min-height:60px;padding:10px 16px}.recent-row .recent-title{min-width:0;overflow-wrap:anywhere}.preview-edit{display:inline-flex;align-items:center;justify-content:center;flex:0 0 auto;white-space:nowrap;min-height:60px;padding:4px 16px;border:3px solid #000;background:var(--honey);font-size:14px;font-weight:900;box-shadow:3px 3px 0 #000;cursor:pointer;transition:all 150ms ease-out}.preview-edit:hover{background:var(--mint);box-shadow:5px 5px 0 #000}.preview-edit:active{transform:translate(3px,3px);box-shadow:none}.preview-body{font-size:15px;line-height:1.72}.preview-body h2,.preview-body h3,.preview-body h4{margin:18px 0 8px;font-size:20px;line-height:1.2}.preview-body h3{font-size:17px}.preview-body h4{font-size:15px}.preview-body p{margin:0 0 12px}.preview-body ul,.preview-body ol{margin:0 0 12px;padding-left:24px}.preview-body img{max-width:100%;margin:6px 0;border:3px solid #000}.preview-body pre{overflow:auto;margin:0 0 12px;padding:12px 14px;border:3px solid #000;background:#fff;font-size:13px;white-space:pre}.preview-body code{padding:1px 5px;border:2px solid #000;background:#fff;font-size:.9em}.preview-body blockquote{margin:0 0 12px;padding:8px 14px;border-left:6px solid var(--blue);background:#fff}.preview-body hr{margin:14px 0;border:0;border-top:3px dashed #000}.preview-loading,.preview-error{margin:0;font-size:14px}.preview-error{color:#b00020}.url-row{display:flex;align-items:flex-end;gap:10px}.url-row input{flex:0 1 66.666%;width:66.666%;min-width:240px}.url-row .pop{flex:0 0 auto;min-height:48px;box-shadow:4px 4px 0 #000;white-space:nowrap}@media(max-width:820px){.grid{grid-template-columns:1fr}#library{grid-template-columns:repeat(auto-fill,minmax(140px,1fr))}.compact-covers{grid-template-columns:repeat(2,minmax(0,1fr))}.library-picker{position:static}.library-picker .cover-grid{max-height:none}}
@media(max-width:520px){.app-publish{min-height:44px;padding:7px 10px;font-size:14px}.url-row{flex-wrap:wrap}.url-row input{flex-basis:100%;width:100%;min-width:0}.modal-layer{padding:10px}.modal-card{max-height:calc(100dvh - 20px);padding:22px 18px;box-shadow:7px 7px 0 #000}.modal-actions{margin-top:16px}}
.sound-icon{width:30px;height:30px}.sound-icon .headphone-band,.sound-icon .headphone-cup{fill:none;stroke:currentColor;stroke-linecap:round;stroke-linejoin:round}.sound-icon .headphone-band{stroke-width:2.4}.sound-icon .headphone-cup{stroke-width:3}.sound-icon .sound-slash{stroke-width:100}
.toast-layer{position:fixed;left:50%;top:118px;z-index:90;display:flex;flex-direction:column;align-items:center;gap:10px;width:max-content;max-width:calc(100vw - 32px);transform:translateX(-50%);pointer-events:none}
.toast{display:flex;align-items:center;gap:12px;max-width:100%;padding:11px 20px 11px 12px;border:3px solid #000;background:var(--honey);color:#000;box-shadow:6px 6px 0 #000;cursor:pointer;pointer-events:auto;opacity:0;transform:translateY(-16px) rotate(-1.2deg) scale(.94);transition:transform 240ms cubic-bezier(.2,1.5,.4,1),opacity 150ms ease-out}
.toast.in{opacity:1;transform:translateY(0) rotate(-1.2deg) scale(1)}
.toast.out{opacity:0;transform:translateY(-14px) rotate(-1.2deg) scale(.95);transition-duration:180ms,140ms}
.toast.link{background:var(--mint)}
.toast-badge{display:grid;place-items:center;flex:0 0 auto;width:36px;height:36px;border:3px solid #000;border-radius:50%;background:#fff}
.toast-badge svg{display:block;width:22px;height:22px}
.toast-copy{display:flex;flex-direction:column;line-height:1.2;text-align:left}
.toast-title{font-size:17px;font-weight:900;letter-spacing:.02em}
.toast-sub{font-size:12px;font-weight:700;opacity:.68}
@media(max-width:820px){.toast-layer{top:172px}}
</style></head><body><main class="shell">
<header class="appbar"><img class="app-icon" src="/app-icon.svg" alt=""><div class="app-brand"><div class="app-name">BLOG POP!</div><div class="app-subtitle">博客创作 · 封面管理 · 收藏与发布工作台</div></div><button class="pop app-publish" id="publishTop">发布博客</button><button type="button" class="sound-toggle" id="soundToggle" aria-pressed="true" aria-label="关闭游戏音效" title="游戏音效：开"><svg class="sound-icon" viewBox="0 0 1039 1024" aria-hidden="true"><path d="M829.227872 617.099812c-21.212806 0-38.568738-17.355932-38.568738-38.568739v-96.421845c0-148.489642-121.491525-269.981168-269.981168-269.981168s-269.981168 121.491525-269.981168 269.981168v96.421845c0 21.212806-17.355932 38.568738-38.568738 38.568739s-38.568738-17.355932-38.568738-38.568739v-96.421845c0-190.915254 156.20339-347.118644 347.118644-347.118644s347.118644 156.20339 347.118644 347.118644v96.421845c0 21.212806-15.427495 38.568738-38.568738 38.568739z" fill="#388CEB"/><path d="M192.843691 877.438795c-96.421846 0-173.559322-77.137476-173.559322-173.559322s77.137476-173.559322 173.559322-173.559322c57.853107 0 94.493409 65.566855 94.493409 173.559322s-34.711864 173.559322-94.493409 173.559322z m-1.928437-269.981168c-52.067797 1.928437-92.564972 44.354049-92.564972 96.421846s42.425612 94.493409 92.564972 96.421845c7.713748-7.713748 21.212806-42.425612 21.212806-96.421845s-13.499058-86.779661-21.212806-96.421846zM848.512241 877.438795c-57.853107 0-94.493409-65.566855-94.493409-173.559322 0-40.497175 5.785311-77.137476 15.427496-106.06403 21.212806-57.853107 57.853107-67.495292 79.065913-67.495292 96.421846 0 173.559322 77.137476 173.559322 173.559322s-77.137476 173.559322-173.559322 173.559322z m3.856874-269.981168c-7.713748 7.713748-21.212806 42.425612-21.212806 96.421846s13.499058 88.708098 21.212806 96.421845c52.067797-1.928437 92.564972-44.354049 92.564972-96.421845s-40.497175-94.493409-92.564972-96.421846z" fill="#E78E00"/><path class="sound-slash" d="M145 130l750 764"/></svg></button></header><div class="workspace"><aside class="sidebar"><p class="sidebar-label">工作区</p>
<nav class="tabs" aria-label="工作台功能"><button class="tab" data-tab="new" aria-selected="true">新建文章</button><button class="tab" data-tab="recent">最近文章</button><button class="tab" data-tab="covers">封面库</button><button class="tab" data-tab="star">收藏</button><button class="tab" data-tab="link">友链</button></nav></aside><div class="mainspace"><div id="globalStatus" class="status" role="status"></div>
<section id="new" class="panel active"><div class="grid"><form class="card new-card" id="newForm"><h2>写点新东西</h2><label for="title">文章标题</label><input id="title" name="title" required placeholder="今天想写什么？"><p class="hint">直接输入标题即可；同标题再次提交会更新分类和封面。</p><label>分类</label><input type="hidden" id="category" name="category"><div class="category-field"><button type="button" class="category-trigger" id="categoryTrigger" aria-haspopup="listbox" aria-expanded="false"><span id="categoryText"></span><span aria-hidden="true">⌄</span></button><div class="category-menu" id="categoryMenu" role="listbox" hidden></div></div><div id="collectionWrap" hidden><label for="collection">所属书 / 电影 / 专题</label><input id="collection" name="collection" list="collectionList" placeholder="选择已有项目"><datalist id="collectionList"></datalist></div><input type="hidden" name="cover"><input type="hidden" name="coverData"><div class="actions"><button class="pop primary" type="submit">创建 / 更新文章</button><button class="pop secondary" type="button" id="openTypora" hidden>用 Typora 编辑</button></div><div class="status" role="status"></div><div class="cover-field"><label for="coverChoice">封面图</label><div class="cover-choice" id="coverChoice" tabindex="0" aria-label="粘贴或选择封面图"><div class="cover-empty" aria-hidden="true"></div><img id="coverPreview" alt="" hidden></div></div></form><div class="card library-picker"><h2>从封面库选</h2><div id="newCovers" class="cover-grid compact-covers"></div></div></div></section>
<section id="recent" class="panel"><div class="card"><h2>最近文章</h2><div id="recentList" class="recent-list"></div><div class="status" role="status"></div></div></section>
<section id="covers" class="panel"><div class="card"><h2>我的封面库</h2><div class="drop" id="drop"><div><strong>拖入图片，或点击选择</strong><br><span class="hint">JPG / PNG / WEBP / GIF / AVIF，最大 12 MB</span></div><input id="file" type="file" accept="image/jpeg,image/png,image/webp,image/gif,image/avif" hidden></div><div class="actions"><button class="pop secondary" id="chooseFile">添加图片</button><button class="pop danger" id="importCovers">收集博客已有封面</button></div><div class="status" role="status"></div><p class="hint library-tip" role="note">提示：在封面图片上点击右键，可以将它移出封面库，不会影响已经使用它的文章。</p><div id="library" class="cover-grid"></div></div></section>
<section id="star" class="panel"><form class="card" id="starForm"><h2>加入收藏夹</h2><label for="starUrl">网址</label><div class="url-row"><input id="starUrl" name="url" type="url" required placeholder="粘贴网址，自动识别标题与介绍"><button type="button" class="pop secondary" id="parseUrl">自动识别</button></div><label for="starTitle">标题</label><input id="starTitle" name="title" required placeholder="识别后可继续修改"><label>分类</label><input type="hidden" id="starBelong" name="belong" value="page"><div class="category-field star-category-field"><button type="button" class="category-trigger" id="starCategoryTrigger" aria-haspopup="listbox" aria-expanded="false"><span id="starCategoryText">页面</span><span aria-hidden="true">⌄</span></button><div class="category-menu star-category-menu" id="starCategoryMenu" role="listbox" hidden><button type="button" role="option" class="category-option" data-star-category="page" aria-selected="true">页面</button><button type="button" role="option" class="category-option" data-star-category="course" aria-selected="false">课程</button><button type="button" role="option" class="category-option" data-star-category="tool" aria-selected="false">工具</button></div></div><label for="starInfo">一句介绍</label><textarea id="starInfo" name="info" placeholder="识别不出时，自己写一句也好"></textarea><div class="actions"><button type="submit" class="pop primary">创建收藏</button></div><div class="status" role="status"></div></form></section>
<section id="link" class="panel"><form class="card" id="linkForm"><h2>添加友链</h2><p>输入网址，沿用现有脚本自动抓取站点名称与图标。</p><label>网站地址</label><input name="url" required placeholder="https://example.com"><div class="actions"><button type="submit" class="pop secondary">抓取并添加</button></div><div class="status" role="status"></div></form></section>
<div class="zig"></div></div></div></main><div class="modal-layer" id="appModal" hidden><div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="modalTitle"><i class="modal-shape"></i><h2 id="modalTitle"></h2><div id="modalBody"></div><label class="modal-check" id="modalCheckWrap" hidden><input type="checkbox" id="modalCheck"> 今日不再提示</label><div class="modal-actions" id="modalActions"><button type="button" class="pop secondary" id="modalCancel">取消</button><button type="button" class="pop primary" id="modalConfirm">确定</button></div></div></div><div class="toast-layer" id="toastLayer" aria-live="polite" aria-atomic="false"></div>
<script>
let state={covers:[],categories:[],collections:{},recent:[]},selected='',createdFile='',temporaryCover='';const $=s=>document.querySelector(s);const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Original, sample-free UI sounds: arcade-style layering.
// 打字与退格共用同一套复古街机攻击音：方波下坠、刀风、clack、轻 thock 和三角尾音；
// 回车 = sub 下坠 + 滤波 saw 和弦 + 高音铃 + 噪声 swish + 短延迟。
const gameAudio=(()=>{let ctx=null,master=null,noise=null,lastType=0,lastBack=0;let enabled=localStorage.getItem('blog-pop-sound')!=='off';
function ready(){if(!enabled)return false;const AudioCtx=window.AudioContext||window.webkitAudioContext;if(!AudioCtx)return false;if(!ctx){ctx=new AudioCtx;master=ctx.createGain();master.gain.value=.22;const comp=ctx.createDynamicsCompressor();comp.threshold.value=-18;comp.knee.value=12;comp.ratio.value=5;comp.attack.value=.002;comp.release.value=.12;master.connect(comp).connect(ctx.destination);noise=ctx.createBuffer(1,Math.ceil(ctx.sampleRate*.2),ctx.sampleRate);const d=noise.getChannelData(0);for(let i=0;i<d.length;i++)d[i]=Math.random()*2-1}if(ctx.state==='suspended')ctx.resume();return true}
function out(node,pan=0){if(!pan||!ctx.createStereoPanner)return void node.connect(master);const p=ctx.createStereoPanner();p.pan.value=Math.max(-1,Math.min(1,pan));node.connect(p);p.connect(master)}
function tone(freq,duration=.06,type='square',volume=.1,delay=0,endFreq=0){if(!ready())return;const t=ctx.currentTime+delay,o=ctx.createOscillator(),g=ctx.createGain();o.type=type;o.frequency.setValueAtTime(freq,t);if(endFreq)o.frequency.exponentialRampToValueAtTime(endFreq,t+duration);g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(volume,t+.004);g.gain.exponentialRampToValueAtTime(.0001,t+duration);o.connect(g).connect(master);o.start(t);o.stop(t+duration+.015)}
function burst(duration=.045,volume=.055,delay=0,highpass=1400){if(!ready())return;const t=ctx.currentTime+delay,s=ctx.createBufferSource(),filter=ctx.createBiquadFilter(),g=ctx.createGain();s.buffer=noise;filter.type='highpass';filter.frequency.value=highpass;g.gain.setValueAtTime(volume,t);g.gain.exponentialRampToValueAtTime(.0001,t+duration);s.connect(filter).connect(g).connect(master);s.start(t);s.stop(t+duration)}
// 方波滑音：起音短促、尾段直落，就是 8-bit 游戏里“起跳”的那一下。
// hold 决定音高滑完之前保持多久，越大越像“跳起来悬空”，越小越像“弹一下”。
function sweep(f0,f1,duration,volume,delay=0,wave='square',pan=0,hold=.42,cutoff=0){if(!ready())return;const t=ctx.currentTime+delay,o=ctx.createOscillator(),f=ctx.createBiquadFilter(),g=ctx.createGain();o.type=wave;o.frequency.setValueAtTime(f0,t);o.frequency.exponentialRampToValueAtTime(f1,t+duration*.9);if(cutoff){f.type='lowpass';f.frequency.value=cutoff;f.Q.value=.7;o.connect(f);f.connect(g)}else o.connect(g);g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(volume,t+.004);g.gain.setValueAtTime(volume,t+duration*hold);g.gain.exponentialRampToValueAtTime(.0001,t+duration);out(g,pan);o.start(t);o.stop(t+duration+.02)}
// 噪声扫频：带通从亮扫到暗（或反过来），用来做刀风、擦身而过的空气感。
function swish(f0,f1,duration,volume,delay=0,q=1.3,pan=0){if(!ready())return;const t=ctx.currentTime+delay,s=ctx.createBufferSource(),filter=ctx.createBiquadFilter(),g=ctx.createGain();s.buffer=noise;filter.type='bandpass';filter.Q.value=q;filter.frequency.setValueAtTime(f0,t);filter.frequency.exponentialRampToValueAtTime(f1,t+duration);g.gain.setValueAtTime(volume,t);g.gain.exponentialRampToValueAtTime(.0001,t+duration);s.connect(filter).connect(g);out(g,pan);s.start(t);s.stop(t+duration+.01)}
// 键帽 clack/tick：带通噪声，十几毫秒收干净，只留一点塑料的“咔”。
function tick(volume=.02,duration=.012,delay=0,freq=5200,q=.8,pan=0){if(!ready())return;const t=ctx.currentTime+delay,s=ctx.createBufferSource(),filter=ctx.createBiquadFilter(),g=ctx.createGain();s.buffer=noise;filter.type='bandpass';filter.frequency.value=freq;filter.Q.value=q;g.gain.setValueAtTime(volume,t);g.gain.exponentialRampToValueAtTime(.0001,t+duration);s.connect(filter).connect(g);out(g,pan);s.start(t);s.stop(t+duration+.01)}
// 低频 thock：正弦音高快速下坠，补上键盘闷闷的落地感。
function thock(freq=165,duration=.05,volume=.03,delay=0,endFreq=0,pan=0){if(!ready())return;const t=ctx.currentTime+delay,o=ctx.createOscillator(),g=ctx.createGain();o.frequency.setValueAtTime(freq,t);o.frequency.exponentialRampToValueAtTime(endFreq||freq*.68,t+duration);g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(volume,t+.005);g.gain.exponentialRampToValueAtTime(.0001,t+duration);o.connect(g);out(g,pan);o.start(t);o.stop(t+duration+.02)}
// 滤波 saw 和弦：低通包络从亮到暗，像合成器按下一个短促的 stab。
function stab(notes,duration=.22,volume=.032,delay=0,cutoff=2400,pan=0,wet=.16){if(!ready())return;const t=ctx.currentTime+delay,f=ctx.createBiquadFilter(),g=ctx.createGain();f.type='lowpass';f.frequency.setValueAtTime(cutoff*1.7,t);f.frequency.exponentialRampToValueAtTime(cutoff*.5,t+duration);f.Q.value=4.5;g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(volume,t+.006);g.gain.exponentialRampToValueAtTime(.0001,t+duration);notes.forEach(n=>{const o=ctx.createOscillator();o.type='sawtooth';o.frequency.value=n[0];o.detune.value=n[1]||0;o.connect(f);o.start(t);o.stop(t+duration+.03)});f.connect(g);out(g,pan);if(wet&&ctx.createDelay){const d=ctx.createDelay(.5),fb=ctx.createGain(),w=ctx.createGain();d.delayTime.value=.115;fb.gain.value=.3;w.gain.value=wet;g.connect(d);d.connect(fb);fb.connect(d);d.connect(w);w.connect(master)}}
function play(name){if(!enabled)return;if(name==='type'||name==='backspace'){const now=performance.now(),isType=name==='type';if(now-(isType?lastType:lastBack)<30)return;if(isType)lastType=now;else lastBack=now;const pan=(Math.random()-.5)*.5;sweep(900,450,.065,.038,0,'square',pan,.28,7800);swish(7200,1900,.075,.055,0,1.5,pan*.6);tick(.03,.012,0,6000,.9,-pan*.5);burst(.02,.018,0,2800);thock(165,.045,.014,0,125,pan*.4);sweep(700,525,.052,.012,.022,'triangle',-pan*.8,.12)}else if(name==='enter'){thock(118,.18,.13,0,54);stab([[261.63,-6],[392,5],[523.25,9]],.26,.042,0,2300,-.1,.18);sweep(1046.5,1568,.22,.022,.012,'triangle',.15,.1);sweep(1568,2093,.3,.014,.03,'triangle',.3,.08);tick(.032,.05,0,2200,.6,0)}else if(name==='click'){tone(150,.045,'sine',.1,0,90);tone(720,.04,'triangle',.05,.018,540)}else if(name==='appear'){tone(392,.075,'triangle',.085,0,520);tone(659,.1,'square',.07,.055,784);burst(.045,.04,.025,2400)}else if(name==='success'){tone(523,.08,'square',.075);tone(659,.08,'square',.075,.065);tone(988,.14,'triangle',.1,.13);burst(.07,.045,.12,2200)}else if(name==='error'){tone(185,.14,'sawtooth',.08,0,130);tone(155,.17,'square',.065,.08,110)}}
function set(value){enabled=value;localStorage.setItem('blog-pop-sound',enabled?'on':'off');sync();if(enabled)play('appear')}
function sync(){const b=$('#soundToggle');if(!b)return;b.setAttribute('aria-pressed',String(enabled));b.setAttribute('aria-label',enabled?'关闭游戏音效':'开启游戏音效');b.title=`游戏音效：${enabled?'开':'关'}`}
return{play,set,sync,get enabled(){return enabled}}})();
gameAudio.sync();$('#soundToggle').onclick=()=>gameAudio.set(!gameAudio.enabled);
document.addEventListener('beforeinput',e=>{if(!(e.target.matches&&e.target.matches('input:not([type=checkbox]):not([type=file]),textarea'))||!e.inputType)return;if(e.inputType.startsWith('insert'))gameAudio.play('type');else if(e.inputType.startsWith('delete'))gameAudio.play('backspace')});
document.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.repeat&&!e.isComposing)gameAudio.play('enter')},true);
document.addEventListener('pointerup',e=>{if(e.button===0&&e.target.closest&&e.target.closest('button,.cover-choice,.drop'))gameAudio.play('click')},true);
async function api(path,data){const r=await fetch(path,{method:data?'POST':'GET',headers:data?{'Content-Type':'application/json'}:{},body:data?JSON.stringify(data):null});const out=await r.json();if(!r.ok)throw new Error(out.error||'操作失败');return out}
function status(box,msg,ok=true){const wasVisible=box.classList.contains('show');box.textContent=msg;box.className='status show'+(ok?'':' error');box.title='点击可关闭';gameAudio.play(ok?(wasVisible?'click':'appear'):'error')}document.addEventListener('click',e=>{const s=e.target.closest?e.target.closest('.status.show'):null;if(s){s.textContent='';s.className='status'}});
function showCover(src,libraryName='',data=''){selected=libraryName;temporaryCover=data;$('[name=cover]').value=libraryName;$('[name=coverData]').value=data;const img=$('#coverPreview'),box=$('#coverChoice');img.src=src;img.hidden=false;box.classList.add('has-cover');covers($('#newCovers'),true)}function clearCurrentCover(){selected='';temporaryCover='';$('[name=cover]').value='';$('[name=coverData]').value='';$('#coverPreview').hidden=true;$('#coverPreview').removeAttribute('src');$('#coverChoice').classList.remove('has-cover');covers($('#newCovers'),true)}
let modalResolve=null;function closeModal(value){$('#appModal').hidden=true;if(modalResolve){modalResolve(value);modalResolve=null}}function askConfirm(title,message,dailyKey=''){if(dailyKey&&localStorage.getItem(dailyKey)===new Date().toISOString().slice(0,10))return Promise.resolve(true);$('#modalTitle').textContent=title;$('#modalBody').innerHTML=`<p>${esc(message)}</p>`;$('#modalActions').hidden=false;$('#modalCancel').hidden=false;$('#modalConfirm').textContent='确定';$('#modalCheckWrap').hidden=!dailyKey;$('#modalCheck').checked=false;$('#appModal').hidden=false;gameAudio.play('appear');$('#modalConfirm').focus();return new Promise(resolve=>modalResolve=value=>{if(value&&dailyKey&&$('#modalCheck').checked)localStorage.setItem(dailyKey,new Date().toISOString().slice(0,10));resolve(value)})}$('#modalCancel').onclick=()=>closeModal(false);$('#modalConfirm').onclick=()=>closeModal(true);$('#appModal').onclick=e=>{if(e.target===$('#appModal'))closeModal(false)};addEventListener('keydown',e=>{if(e.key==='Escape'&&!$('#appModal').hidden)closeModal(false)});function alertModal(title,message,ok=true){$('#modalTitle').textContent=title;$('#modalBody').innerHTML=`<p class="modal-note${ok?'':' preview-error'}">${esc(message)}</p>`;$('#modalCheckWrap').hidden=true;$('#modalActions').hidden=false;$('#modalCancel').hidden=true;$('#modalConfirm').textContent='好的';$('#appModal').hidden=false;gameAudio.play(ok?'success':'error');modalResolve=null;$('#modalConfirm').focus()}
const TOAST_ICON='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4.6 12.7l4.7 4.7L19.7 7" fill="none" stroke="currentColor" stroke-width="3.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
function toast(title,kind='star',sub=''){const layer=$('#toastLayer');if(!layer)return;const el=document.createElement('div');el.className='toast '+kind;el.setAttribute('role','status');el.innerHTML=`<span class="toast-badge">${TOAST_ICON}</span><span class="toast-copy"><span class="toast-title">${esc(title)}</span>${sub?`<span class="toast-sub">${esc(sub)}</span>`:''}</span>`;layer.appendChild(el);const kill=()=>{if(!el.isConnected||el.classList.contains('out'))return;el.classList.remove('in');el.classList.add('out');setTimeout(()=>el.remove(),220)};el.onclick=kill;requestAnimationFrame(()=>requestAnimationFrame(()=>el.classList.add('in')));setTimeout(kill,2800);gameAudio.play('success')}
function chooseCategory(){const menu=$('#categoryMenu'),open=menu.hidden;menu.hidden=!open;$('#categoryTrigger').setAttribute('aria-expanded',String(open));if(open){const active=menu.querySelector('[aria-selected=true]')||menu.querySelector('button');if(active)active.focus()}}
function closeCategory(){const menu=$('#categoryMenu');menu.hidden=true;$('#categoryTrigger').setAttribute('aria-expanded','false')}
const categoryStorageKey='blog-pop-new-post-category';
function rememberedCategory(){try{return localStorage.getItem(categoryStorageKey)||''}catch{return''}}
function rememberCategory(value){try{localStorage.setItem(categoryStorageKey,value)}catch{}}
function renderCategories(){const menu=$('#categoryMenu');menu.innerHTML=state.categories.map(x=>`<button type="button" role="option" class="category-option" data-category="${esc(x)}" aria-selected="${x===$('#category').value}">${esc(x)}</button>`).join('');menu.querySelectorAll('[data-category]').forEach(b=>b.onclick=()=>{setCategory(b.dataset.category,true);closeCategory()})}
function persistCategory(value){fetch('/api/preferences/category',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({category:value}),keepalive:true}).catch(()=>{})}
function setCategory(value,persist=false){$('#category').value=value;$('#categoryText').textContent=value;rememberCategory(value);if(persist)persistCategory(value);refreshCollection();document.querySelectorAll('#categoryMenu [data-category]').forEach(b=>b.setAttribute('aria-selected',String(b.dataset.category===value)))}
const starCategoryLabels={page:'页面',course:'课程',tool:'工具'};
function setStarCategory(value){if(!starCategoryLabels[value])value='page';$('#starBelong').value=value;$('#starCategoryText').textContent=starCategoryLabels[value];document.querySelectorAll('[data-star-category]').forEach(b=>b.setAttribute('aria-selected',String(b.dataset.starCategory===value)))}
function chooseStarCategory(){const menu=$('#starCategoryMenu'),open=menu.hidden;menu.hidden=!open;$('#starCategoryTrigger').setAttribute('aria-expanded',String(open));if(open){const active=menu.querySelector('[aria-selected=true]')||menu.querySelector('button');if(active)active.focus()}}
function closeStarCategory(){const menu=$('#starCategoryMenu');menu.hidden=true;$('#starCategoryTrigger').setAttribute('aria-expanded','false')}
document.querySelectorAll('[data-star-category]').forEach(b=>b.onclick=()=>{setStarCategory(b.dataset.starCategory);closeStarCategory()});
function covers(el,selectable=false){el.innerHTML=state.covers.length?state.covers.map(c=>`<button type="button" class="cover ${selectable&&c.name===selected?'selected':''}" data-cover="${esc(c.name)}" data-url="${esc(c.url)}"><img src="${esc(c.url)}" alt="${esc(c.name)}" loading="lazy"></button>`).join(''):'<div class="empty">封面库还是空的，先添加一张吧。</div>';el.querySelectorAll('[data-cover]').forEach(b=>{if(selectable)b.onclick=async()=>{showCover(b.dataset.url,b.dataset.cover,'');try{await api('/api/covers/touch',{name:b.dataset.cover});state=await api('/api/state');covers($('#newCovers'),true);covers($('#library'))}catch{}};else b.oncontextmenu=async e=>{e.preventDefault();if(!await askConfirm('移出封面库',`确定移出「${b.dataset.cover}」？已用于文章的封面不会受影响。`,'blog-pop-cover-remove-today'))return;try{await api('/api/covers/remove',{name:b.dataset.cover});if(selected===b.dataset.cover)clearCurrentCover();await load()}catch(err){status($('#covers .status'),err.message,false)}}})}
function inlineMd(s){return s.replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>').replace(/\[([^\]]+)\]\(([^)]+)\)/g,'<a href="$2" target="_blank" rel="noopener">$1</a>').replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g,'$1<a href="$2" target="_blank" rel="noopener">$2</a>')}
function mdLite(md){const code=[];md=md.replace(/```[\w-]*\n([\s\S]*?)```/g,(m,c)=>{code.push(c);return `\u0000${code.length-1}\u0000`});let out=esc(md);out=out.split(/\n{2,}/).map(block=>{const t=block.trim();if(!t)return'';if(/^\u0000\d+\u0000$/.test(t))return `<pre>${esc(code[+t.replace(/\u0000/g,'')]||'')}</pre>`;if(/^#{1,6}\s/.test(t)){const lv=Math.min(t.match(/^#+/)[0].length+1,6);return `<h${lv}>${inlineMd(t.replace(/^#+\s*/,''))}</h${lv}>`}if(/^>/.test(t))return `<blockquote>${inlineMd(t.replace(/^>\s?/gm,'')).replace(/\n/g,'<br>')}</blockquote>`;if(/^!\[/.test(t))return t.split('\n').map(l=>{const m=l.match(/^!\[(.*?)\]\((.+?)\)/);return m?`<img src="${m[2]}" alt="${m[1]}" loading="lazy">`:''}).join('');const lines=t.split('\n');if(lines.every(l=>/^[-*+]\s/.test(l)))return `<ul>${lines.map(l=>`<li>${inlineMd(l.replace(/^[-*+]\s/,''))}</li>`).join('')}</ul>`;if(lines.every(l=>/^\d+\.\s/.test(l)))return `<ol>${lines.map(l=>`<li>${inlineMd(l.replace(/^\d+\.\s/,''))}</li>`).join('')}</ol>`;if(/^(-{3,}|\*{3,})$/.test(t))return '<hr>';return `<p>${inlineMd(t).replace(/\n/g,'<br>')}</p>`}).join('');return out||'<p>（这篇文章还没有正文。）</p>'}
function renderRecent(){const el=$('#recentList'),box=$('#recent .status');el.innerHTML=state.recent.length?state.recent.map(x=>`<div class="recent-block"><div class="recent-row"><button type="button" class="recent-item" data-file="${esc(x.file)}" aria-expanded="false"><span class="recent-title">${esc(x.title)}</span></button><button type="button" class="preview-edit" data-file="${esc(x.file)}">编辑</button></div><div class="recent-preview" hidden></div></div>`).join(''):'<div class="empty">还没有可以打开的文章。</div>';const blocks=[...el.querySelectorAll('.recent-block')];const closeAll=keep=>blocks.forEach(b=>{if(b===keep)return;b.querySelector('.recent-item').setAttribute('aria-expanded','false');b.querySelector('.recent-preview').hidden=true});blocks.forEach(block=>{const btn=block.querySelector('.recent-item'),pane=block.querySelector('.recent-preview'),file=btn.dataset.file;block.querySelector('.preview-edit').onclick=async()=>{try{const res=await api('/api/open-editor',{file});status(box,res.output)}catch(err){status(box,err.message,false)}};btn.onclick=async()=>{if(!pane.hidden){pane.hidden=true;btn.setAttribute('aria-expanded','false');return}closeAll(block);btn.setAttribute('aria-expanded','true');pane.hidden=false;if(pane.dataset.loaded)return;pane.innerHTML='<p class="preview-loading">正在读取文章…</p>';try{const r=await api('/api/post',{file});pane.innerHTML=`<div class="preview-body">${mdLite(r.body)}</div>`;pane.dataset.loaded='1'}catch(err){pane.innerHTML=`<p class="preview-error">${esc(err.message)}</p>`}}})}
async function parseStarUrl(){const box=$('#starForm .status'),url=$('#starUrl').value.trim();if(!url)return;const btn=$('#parseUrl');btn.disabled=true;status(box,'正在读取网址，慢站点要等几秒…');try{const r=await api('/api/bookmark/parse',{url});if(r.title)$('#starTitle').value=r.title;if(r.info)$('#starInfo').value=r.info;if(r.belong)setStarCategory(r.belong);status(box,r.warning||`已识别 ${r.host||url}，可以继续修改。`,!r.warning)}catch(e){status(box,e.message,false)}finally{btn.disabled=false}}$('#parseUrl').onclick=parseStarUrl;$('#starUrl').addEventListener('change',()=>{if(!$('#starTitle').value.trim())parseStarUrl()});
async function load(){state=await api('/api/state');const old=$('#category').value,saved=rememberedCategory(),preferred=state.preferredCategory,restoreSaved=!preferred&&state.categories.includes(saved),value=state.categories.includes(old)?old:(state.categories.includes(preferred)?preferred:(restoreSaved?saved:(state.categories.includes('essay')?'essay':state.categories[0])));setCategory(value,restoreSaved);renderCategories();covers($('#newCovers'),true);covers($('#library'));renderRecent()}
function refreshCollection(){const c=$('#category').value,w=$('#collectionWrap'),list=$('#collectionList');const items=state.collections[c]||[];w.hidden=!['book','movie','CS'].includes(c);list.innerHTML=items.map(x=>`<option value="${esc(x)}">`).join('')}
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>{document.querySelectorAll('.tab').forEach(x=>x.setAttribute('aria-selected',x===b));document.querySelectorAll('.panel').forEach(x=>x.classList.toggle('active',x.id===b.dataset.tab))});$('#categoryTrigger').onclick=chooseCategory;$('#starCategoryTrigger').onclick=chooseStarCategory;document.addEventListener('click',e=>{if(!e.target.closest('#new .category-field'))closeCategory();if(!e.target.closest('.star-category-field'))closeStarCategory()});
function wireForm(id,path,transform=x=>x,done=()=>{}){const f=$(id),box=f.querySelector('.status');f.onsubmit=async e=>{e.preventDefault();const btn=f.querySelector('button[type=submit]');btn.disabled=true;status(box,'正在处理…');try{const data=transform(Object.fromEntries(new FormData(f)));const r=await api(path,data);status(box,r.output||'完成');if(r.ok===false)status(box,r.error||r.output,false);else done(r)}catch(err){status(box,err.message,false)}finally{btn.disabled=false}}}
wireForm('#newForm','/api/new',x=>x,r=>{if(r.file){createdFile=r.file;$('#openTypora').hidden=false}});wireForm('#starForm','/api/star',x=>x,()=>toast('收藏成功','star'));wireForm('#linkForm','/api/link',x=>x,()=>toast('添加成功','link'));$('#openTypora').onclick=async()=>{const box=$('#newForm .status');try{const r=await api('/api/open-editor',{file:createdFile});status(box,r.output)}catch(e){status(box,e.message,false)}};
function acceptTemporaryImage(file){if(!file||!file.type.startsWith('image/'))return;const reader=new FileReader();reader.onload=()=>showCover(reader.result,'',reader.result);reader.onerror=()=>status($('#newForm .status'),'读取剪贴板图片失败',false);reader.readAsDataURL(file)}$('#coverChoice').addEventListener('paste',e=>{const f=[...e.clipboardData.files].find(x=>x.type.startsWith('image/'));if(f){e.preventDefault();acceptTemporaryImage(f)}});document.addEventListener('paste',e=>{if(['INPUT','TEXTAREA'].includes(document.activeElement.tagName))return;const f=[...e.clipboardData.files].find(x=>x.type.startsWith('image/'));if(f)acceptTemporaryImage(f)});$('#coverChoice').onclick=async()=>{try{const items=await navigator.clipboard.read();for(const item of items){const type=item.types.find(x=>x.startsWith('image/'));if(type){acceptTemporaryImage(await item.getType(type));return}}}catch(e){status($('#newForm .status'),'请复制图片后，在封面位置按 Ctrl+V。',false)}};$('#coverChoice').oncontextmenu=e=>{e.preventDefault();if(!$('#coverPreview').hidden)clearCurrentCover()};$('#coverChoice').onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();$('#coverChoice').click()}};
const file=$('#file'),drop=$('#drop');$('#chooseFile').onclick=()=>file.click();drop.onclick=()=>file.click();['dragenter','dragover'].forEach(x=>drop.addEventListener(x,e=>{e.preventDefault();drop.classList.add('drag')}));['dragleave','drop'].forEach(x=>drop.addEventListener(x,e=>{e.preventDefault();drop.classList.remove('drag')}));drop.addEventListener('drop',e=>upload(e.dataTransfer.files[0]));file.onchange=()=>upload(file.files[0]);async function upload(f){if(!f)return;const box=$('#covers .status'),reader=new FileReader();reader.onload=async()=>{try{status(box,'正在加入封面库…');await api('/api/covers/add',{name:f.name,data:reader.result});status(box,'封面已加入！');await load()}catch(e){status(box,e.message,false)}};reader.readAsDataURL(f)}
$('#importCovers').onclick=async()=>{const box=$('#covers .status');try{const r=await api('/api/covers/import',{});status(box,`已收集 ${r.count} 张新封面。`);await load()}catch(e){status(box,e.message,false)}};
async function publish(btn){if(!await askConfirm('发布博客','确认构建、提交并推送当前全部改动？'))return;const label=btn.textContent;btn.disabled=true;btn.textContent='发布中…';try{const r=await api('/api/publish',{});if(r.ok)alertModal('发布成功',r.output||'构建已提交并推送，GitHub Actions 通常 1-3 分钟完成部署。');else alertModal('发布失败',r.error||r.output||'构建或推送失败，请检查终端输出。',false)}catch(e){alertModal('发布失败',e.message,false)}finally{btn.disabled=false;btn.textContent=label}}$('#publishTop').onclick=()=>publish($('#publishTop'));load().catch(e=>status($('#globalStatus'),e.message,false));
setInterval(()=>api('/api/client-heartbeat',{}).catch(()=>{}),4000);api('/api/client-heartbeat',{}).catch(()=>{});addEventListener('pagehide',()=>navigator.sendBeacon('/api/client-close','{}'));
if('serviceWorker' in navigator)navigator.serviceWorker.register('/sw.js').catch(()=>{});
</script></body></html>'''

MANIFEST = {
    "name": "Blog Pop · 博客工作台",
    "short_name": "Blog Pop",
    "description": "新建文章、管理封面、收藏、友链与发布博客。",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#fdf6e3",
    "theme_color": "#feca57",
    "icons": [{"src": "/favicon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
}

SERVICE_WORKER = """const CACHE='blog-pop-shell-v9';
self.addEventListener('install',e=>e.waitUntil(caches.open(CACHE).then(c=>c.addAll(['/favicon.svg','/manifest.webmanifest']))));
self.addEventListener('activate',e=>e.waitUntil(caches.keys().then(keys=>Promise.all(keys.filter(k=>k!==CACHE).map(k=>caches.delete(k))))));
self.addEventListener('fetch',e=>{if(e.request.method!=='GET'||new URL(e.request.url).pathname.startsWith('/api/'))return;e.respondWith(fetch(e.request).then(r=>{const copy=r.clone();caches.open(CACHE).then(c=>c.put(e.request,copy));return r}).catch(()=>caches.match(e.request))) });
"""


class Handler(BaseHTTPRequestHandler):
    def send_json(self, code: int, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > MAX_UPLOAD * 2:
            raise ValueError("请求内容过大")
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            data = INDEX.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        elif path == "/api/state":
            self.send_json(200, library_state())
        elif path == "/manifest.webmanifest":
            data = json.dumps(MANIFEST, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif path == "/sw.js":
            data = SERVICE_WORKER.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Service-Worker-Allowed", "/")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
        elif path in {"/app-icon.svg", "/favicon.svg"}:
            target = ROOT / "static" / ("favicon.svg" if path == "/favicon.svg" else "img/blog-pop.png")
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml" if path == "/favicon.svg" else "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            self.wfile.write(data)
        elif path.startswith("/media/"):
            name = Path(unquote(path[7:])).name
            target = (COVERS / name).resolve()
            if target.parent != COVERS.resolve() or not target.is_file():
                self.send_error(404)
                return
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        try:
            payload = self.read_json()
            path = urlparse(self.path).path
            if path == "/api/covers/add":
                result = add_cover(payload)
            elif path == "/api/covers/touch":
                touch_cover(str(payload.get("name", "")))
                result = {"ok": True}
            elif path == "/api/covers/remove":
                remove_cover(str(payload.get("name", "")))
                result = {"ok": True}
            elif path == "/api/covers/import":
                result = {"ok": True, "count": import_existing_covers()}
            elif path == "/api/new":
                result = create_post(payload)
            elif path == "/api/preferences/category":
                save_category_preference(payload.get("category"))
                result = {"ok": True}
            elif path == "/api/open-editor":
                result = open_editor(payload)
            elif path == "/api/post":
                result = read_post(payload)
            elif path == "/api/bookmark/parse":
                result = parse_bookmark(payload)
            elif path == "/api/star":
                belong = str(payload.get("belong", "page"))
                if belong not in STAR_BELONGS:
                    belong = "page"
                args = [str(ROOT / "sh" / "star.sh"), str(payload.get("title", "")),
                        belong, str(payload.get("url", "")),
                        str(payload.get("info", ""))]
                result = run(args)
            elif path == "/api/link":
                result = run([str(ROOT / "sh" / "link.sh"), str(payload.get("url", ""))], 90)
            elif path == "/api/publish":
                if not PUBLISH_LOCK.acquire(blocking=False):
                    raise ValueError("已有发布任务正在运行")
                try:
                    result = run([str(ROOT / "sh" / "pub.sh")], 600)
                finally:
                    PUBLISH_LOCK.release()
            elif path == "/api/client-heartbeat":
                global CLIENT_LAST_SEEN, CLIENT_CLOSE_AT
                with CLIENT_LOCK:
                    CLIENT_LAST_SEEN = time.monotonic()
                    CLIENT_CLOSE_AT = 0.0
                result = {"ok": True}
            elif path == "/api/client-close":
                with CLIENT_LOCK:
                    CLIENT_CLOSE_AT = time.monotonic() + 3
                result = {"ok": True}
            else:
                self.send_error(404)
                return
            self.send_json(200 if result.get("ok", True) else 400, result)
        except (ValueError, json.JSONDecodeError, base64.binascii.Error) as exc:
            self.send_json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self.send_json(500, {"ok": False, "error": f"服务器错误：{exc}"})

    def log_message(self, fmt: str, *args) -> None:
        print("[blog-studio] " + (fmt % args))


if __name__ == "__main__":
    COVERS.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    SERVER = server
    threading.Thread(target=client_watchdog, daemon=True).start()
    print(f"Blog Studio 已启动：http://{HOST}:{PORT}")
    print("Ctrl+C 结束。封面库位于 static/img/cover-library/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
