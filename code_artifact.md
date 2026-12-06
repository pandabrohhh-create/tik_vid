# 本地短视频解析与下载系统完整设计与实现方案

## 一、 项目概述与设计目标

### 1.1 需求背景
短视频平台（如抖音、快手、小红书等）通常支持通过分享文本获取作品链接。在线下载工具容易面临高并发风控、IP 封禁、接口失效等问题。构建一个**部署在用户本地机器**的轻量级 Web 解析与下载工具，具有以下优势：
* **独立 IP 与真实请求环境**：本地低频请求极难被判定为恶意爬虫；
* **数据自主控制**：支持无损资源直连下载、自定义保存目录与历史记录保存；
* **可扩展架构**：支持后续拓展至多平台（B站、小红书、YouTube 等）。

### 1.2 设计目标
* **低耦合架构**：采用前后端分离形态，前端提供直观交互，后端提供 RESTful API；
* **归一化解析引擎**：支持提取纯文本中的 URL，自动跟进重定向并解包媒体元信息；
* **稳定防封与代理下载**：前端不直接请求视频 CDN 地址（避免 CORS 和 Referer 防盗链校验），由后端统一伪装 Header 流式落盘；
* **配置与历史持久化**：采用 JSON 本地存储，支持一键配置下载路径、Cookie 及 User-Agent。

---

## 二、 系统整体架构设计

```text
  ┌─────────────────────────────────────────────────────────────┐
  │                    前端 UI (HTML5 + JS)                     │
  │  [链接输入框]   [解析结果预览]   [下载状态]   [历史记录]     │
  └──────────────────────────────┬──────────────────────────────┘
                                 │ HTTP (RESTful API)
  ┌──────────────────────────────▼──────────────────────────────┐
  │                后端引擎 (Python / FastAPI)                  │
  │                                                             │
  │ ┌────────────────┐  ┌─────────────────┐  ┌────────────────┐ │
  │ │ 链接提取与归一  │  │ 深度解析引擎    │  │ 流式代理下载器 │ │
  │ │ (URL Normalizer)│  │ (Parser Adapter)│  │ (Downloader)   │ │
  │ └────────┬───────┘  └────────┬────────┘  └────────┬───────┘ │
  │          │                   │                    │         │
  │ ┌────────┴───────────────────┴────────────────────┴───────┐ │
  │ │              配置与持久化存储 (JSON Storage)             │ │
  │ └─────────────────────────────────────────────────────────┘ │
  └──────────────────────────────┬──────────────────────────────┘
                                 │ HTTP / File IO
  ┌──────────────────────────────▼──────────────────────────────┐
  │         目标平台 CDN / 本地文件系统 (downloads/)           │
  └─────────────────────────────────────────────────────────────┘
```

---

## 三、 核心模块详细设计

### 3.1 链接提取与归一化模块 (URL Normalizer)
用户输入的往往是剪贴板复制的整段分享文案（如：`7.99 xxx/xxx 复制打开抖音... https://v.douyin.com/xxxx/`）。
* **提取**：利用正则表达式 `https?://[^\s<>\"']+` 提取第一个合法 URL。
* **重定向解析**：发送带有真实移动端 `User-Agent` 的 HTTP `GET/HEAD` 请求，跟随 301/302 重定向，获取长链接（包含 `modal_id` 或 `video/xxxx` 等唯一标识）。

### 3.2 适配器解析模块 (Parser Extractor)
为了支持后续扩展多平台，解析引擎设计为可扩展结构：
* **标准化输出 (ParseResult)**：
  * `title`: 标题 / 作品文案
  * `author`: 作者名称 / 账号 ID
  * `media_type`: `video`（视频）或 `images`（图集）
  * `videos`: 多分辨率/候选视频直链列表
  * `images`: 图片直链列表
  * `cover_url`: 封面图地址

### 3.3 带 Header 伪装的代理下载模块 (Stream Downloader)
各大平台的媒体 CDN 地址普遍设置了 `Referer` 校验和短时效 Token。
* 若前端 `<video>` 或 `<a>` 标签直接访问 CDN，常触发 `403 Forbidden`。
* **解决方案**：前端点击下载时请求本地后端 `/api/download`，后端以异步流（`aiter_bytes`）形式从 CDN 拉取数据，分块写入本地磁盘文件，避免一次性加载大文件导致内存溢出。

---

## 四、 完整代码实现方案

项目目录架构如下：

```text
douyin-local-downloader/
├── backend/
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py            # FastAPI 路由与应用入口
│   │   ├── parser.py          # 链接提取与解析引擎
│   │   ├── downloader.py      # 流式带头下载器
│   │   └── storage.py         # 配置与历史数据持久化
│   ├── config.json            # 本地配置文件
│   └── requirements.txt       # Python 依赖清单
├── frontend/
│   └── index.html             # 单文件本地 UI 界面
└── downloads/                 # 视频/图片默认下载落盘目录
```

### 4.1 配置文件与依赖清单

**`backend/requirements.txt`**
```text
fastapi==0.115.0
uvicorn[standard]==0.30.6
httpx==0.27.2
pydantic==2.9.2
```

**`backend/config.json`**
```json
{
  "download_dir": "../downloads",
  "user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
  "cookie": "",
  "request_delay_sec": 1.0
}
```

---

### 4.2 后端逻辑实现

#### 1) 配置与持久化模块 (`backend/app/storage.py`)
```python
import json
from datetime import datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"
HISTORY_PATH = BASE_DIR / "history.json"


def load_config() -> dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        cfg = json.load(f)

    dl_dir = Path(cfg.get("download_dir", "../downloads"))
    if not dl_dir.is_absolute():
        dl_dir = (BASE_DIR / dl_dir).resolve()

    dl_dir.mkdir(parents=True, exist_ok=True)
    cfg["resolved_download_dir"] = str(dl_dir)
    return cfg


def append_history(record: dict[str, Any]) -> None:
    items: list[dict[str, Any]] = []
    if HISTORY_PATH.exists():
        with HISTORY_PATH.open("r", encoding="utf-8") as f:
            try:
                items = json.load(f)
            except json.JSONDecodeError:
                items = []

    record["created_at"] = datetime.now().isoformat(timespec="seconds")
    items.insert(0, record)

    # 保持最多保留 200 条历史记录
    with HISTORY_PATH.open("w", encoding="utf-8") as f:
        json.dump(items[:200], f, ensure_ascii=False, indent=2)


def get_history() -> list[dict[str, Any]]:
    if not HISTORY_PATH.exists():
        return []
    with HISTORY_PATH.open("r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return []
```

#### 2) 链接提取与解析适配模块 (`backend/app/parser.py`)
```python
import asyncio
import random
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx


@dataclass
class MediaOption:
    label: str
    url: str
    ext: str = "mp4"


@dataclass
class ParseResult:
    source_url: str
    final_url: str
    video_id: str | None
    title: str
    author: str
    cover_url: str | None = None
    media_type: str = "video"  # "video" | "images"
    videos: list[MediaOption] = field(default_factory=list)
    images: list[str] = field(default_factory=list)


URL_PATTERN = re.compile(r"https?://[^\s<>\"']+")
ID_PATTERNS = [
    re.compile(r"/video/(\d+)"),
    re.compile(r"/note/(\d+)"),
    re.compile(r"modal_id=(\d+)"),
    re.compile(r"item_ids=(\d+)"),
]


def extract_first_url(text: str) -> str:
    match = URL_PATTERN.search(text.strip())
    if not match:
        raise ValueError("未在文本中检测到有效的 http/https 链接")
    return match.group(0).rstrip(".,!?)】」》")


def extract_video_id(url: str) -> str | None:
    for pat in ID_PATTERNS:
        m = pat.search(url)
        if m:
            return m.group(1)
    return None


def build_headers(config: dict) -> dict[str, str]:
    headers = {
        "User-Agent": config.get(
            "user_agent",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
        ),
        "Referer": "https://www.douyin.com/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    cookie = config.get("cookie", "").strip()
    if cookie:
        headers["Cookie"] = cookie
    return headers


async def parse_share_input(raw_input: str, config: dict) -> ParseResult:
    delay = float(config.get("request_delay_sec", 0))
    if delay > 0:
        await asyncio.sleep(random.uniform(delay * 0.5, delay * 1.2))

    source_url = extract_first_url(raw_input)
    headers = build_headers(config)

    async with httpx.AsyncClient(
        headers=headers,
        follow_redirects=True,
        timeout=httpx.Timeout(15.0),
    ) as client:
        resp = await client.get(source_url)
        final_url = str(resp.url)
        video_id = extract_video_id(final_url) or extract_video_id(source_url)

        html_text = resp.text
        title_match = re.search(r"<title>(.*?)</title>", html_text, re.S)
        title = (
            title_match.group(1).strip()
            if title_match
            else f"作品_{video_id or 'unknown'}"
        )

        # 匹配页面中的 .mp4 直链候选
        mp4_candidates = re.findall(
            r"https?://[^\"'\s\\]+\.mp4[^\"'\s\\]*", html_text
        )
        videos: list[MediaOption] = []
        seen_urls: set[str] = set()

        for idx, u in enumerate(mp4_candidates, start=1):
            clean_u = u.replace("\\u002F", "/")
            if clean_u not in seen_urls:
                seen_urls.add(clean_u)
                videos.append(
                    MediaOption(
                        label=f"清晰度候选 #{idx}", url=clean_u, ext="mp4"
                    )
                )

        parsed_host = urlparse(final_url).netloc
        return ParseResult(
            source_url=source_url,
            final_url=final_url,
            video_id=video_id,
            title=title,
            author=parsed_host or "未知来源",
            cover_url=None,
            media_type="video",
            videos=videos,
            images=[],
        )
```

#### 3) 流式本地落盘下载模块 (`backend/app/downloader.py`)
```python
import re
from pathlib import Path

import httpx

from .parser import build_headers


def sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip(" ._")
    return (cleaned or "media")[:max_len]


async def download_file_stream(
    url: str,
    filename_base: str,
    ext: str,
    config: dict,
) -> Path:
    download_dir = Path(config["resolved_download_dir"])
    safe_name = sanitize_filename(filename_base)
    ext_clean = ext.lstrip(".") or "mp4"
    target_path = download_dir / f"{safe_name}.{ext_clean}"

    counter = 1
    while target_path.exists():
        target_path = download_dir / f"{safe_name}_{counter}.{ext_clean}"
        counter += 1

    headers = build_headers(config)
    headers["Accept"] = "*/*"

    async with httpx.AsyncClient(
        headers=headers,
        follow_redirects=True,
        timeout=httpx.Timeout(60.0),
    ) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with target_path.open("wb") as out:
                async for chunk in resp.aiter_bytes(chunk_size=1024 * 256):
                    if chunk:
                        out.write(chunk)

    return target_path
```

#### 4) 主应用与 API 路由 (`backend/app/main.py`)
```python
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .downloader import download_file_stream
from .parser import parse_share_input
from .storage import append_history, get_history, load_config

app = FastAPI(title="Local Media Parser & Downloader", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

FRONTEND_FILE = (
    Path(__file__).resolve().parent.parent.parent / "frontend" / "index.html"
)


class ParseRequest(BaseModel):
    text: str = Field(..., min_length=1, description="包含分享链接的输入文本")


class DownloadRequest(BaseModel):
    url: str = Field(..., min_length=1)
    title: str = Field(default="downloaded_media")
    ext: str = Field(default="mp4")
    source_url: str = Field(default="")


@app.get("/")
def index():
    if FRONTEND_FILE.exists():
        return FileResponse(FRONTEND_FILE)
    return {"status": "ok", "message": "Backend running. Visit /docs for API."}


@app.post("/api/parse")
async def api_parse(req: ParseRequest):
    cfg = load_config()
    try:
        result = await parse_share_input(req.text, cfg)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"网络请求失败: {e}")

    return {
        "source_url": result.source_url,
        "final_url": result.final_url,
        "video_id": result.video_id,
        "title": result.title,
        "author": result.author,
        "cover_url": result.cover_url,
        "media_type": result.media_type,
        "videos": [v.__dict__ for v in result.videos],
        "images": result.images,
    }


@app.post("/api/download")
async def api_download(req: DownloadRequest):
    cfg = load_config()
    try:
        saved_path = await download_file_stream(
            url=req.url,
            filename_base=req.title,
            ext=req.ext,
            config=cfg,
        )
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"下载失败: {e}")

    record = {
        "title": req.title,
        "source_url": req.source_url,
        "saved_path": str(saved_path),
        "size_bytes": saved_path.stat().st_size if saved_path.exists() else 0,
    }
    append_history(record)
    return {"ok": True, **record}


@app.get("/api/history")
def api_history():
    return {"items": get_history()}
```

---

### 4.3 前端 UI 界面 (`frontend/index.html`)

前端包含轻量样式与无依赖的原生 JS 逻辑，可直观交互：

```html
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>短视频本地解析与下载</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; max-width: 860px; margin: 40px auto; padding: 0 20px; background: #f8fafc; color: #0f172a; }
    h1 { font-size: 1.5rem; margin-bottom: 1.25rem; }
    .card { background: #ffffff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 24px; box-shadow: 0 1px 3px rgba(0,0,0,0.05); margin-bottom: 24px; }
    textarea { width: 100%; height: 90px; padding: 12px; border-radius: 8px; border: 1px solid #cbd5e1; font-size: 14px; resize: vertical; outline: none; }
    textarea:focus { border-color: #2563eb; }
    .btn-group { margin-top: 12px; display: flex; gap: 10px; }
    button { background: #0f172a; color: #fff; border: none; padding: 10px 20px; border-radius: 8px; cursor: pointer; font-size: 14px; font-weight: 500; transition: background 0.2s; }
    button:hover { opacity: 0.9; }
    button.btn-secondary { background: #2563eb; }
    .status { margin-top: 12px; font-size: 14px; color: #2563eb; font-weight: 500; white-space: pre-wrap; }
    .meta { font-size: 13px; color: #64748b; margin-top: 6px; word-break: break-all; }
    .item { padding: 12px 0; border-bottom: 1px solid #f1f5f9; }
    .item:last-child { border-bottom: none; }
    .media-card { background: #f8fafc; padding: 12px; border-radius: 8px; margin-top: 10px; display: flex; justify-content: space-between; align-items: center; }
  </style>
</head>
<body>
  <h1>短视频本地解析与下载助手</h1>

  <div class="card">
    <textarea id="shareInput" placeholder="在此粘贴包含视频链接的文字或短网址..."></textarea>
    <div class="btn-group">
      <button onclick="parseLink()">解析链接</button>
      <button class="btn-secondary" onclick="loadHistory()">刷新历史</button>
    </div>
    <div id="status" class="status"></div>
  </div>

  <div id="resultCard" class="card" style="display: none;">
    <h2 style="font-size: 1.1rem; margin-top: 0;">解析结果</h2>
    <div id="resultBody"></div>
  </div>

  <div class="card">
    <h2 style="font-size: 1.1rem; margin-top: 0;">下载历史</h2>
    <div id="historyList">加载中...</div>
  </div>

  <script>
    async function parseLink() {
      const text = document.getElementById("shareInput").value.trim();
      const statusEl = document.getElementById("status");
      const resultCard = document.getElementById("resultCard");
      const resultBody = document.getElementById("resultBody");

      if (!text) {
        statusEl.textContent = "请输入包含链接的文本。";
        return;
      }

      statusEl.textContent = "正在提取与解析中...";
      resultCard.style.display = "none";

      try {
        const res = await fetch("/api/parse", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "解析失败");

        statusEl.textContent = "解析成功！";
        resultCard.style.display = "block";

        let videosHtml = "";
        if (data.videos && data.videos.length > 0) {
          videosHtml = data.videos.map(v => `
            <div class="media-card">
              <div>
                <strong>${escapeHtml(v.label)}</strong>
                <div class="meta">${escapeHtml(v.ext.toUpperCase())} 格式</div>
              </div>
              <button class="btn-secondary" onclick='startDownload(${JSON.stringify(v.url)}, ${JSON.stringify(data.title)}, ${JSON.stringify(v.ext)}, ${JSON.stringify(data.source_url)})'>
                保存到本地
              </button>
            </div>
          `).join("");
        } else {
          videosHtml = `<p class="meta">未解析到直接媒体流。可以在 backend/app/parser.py 中扩展自定义抓取逻辑。</p>`;
        }

        resultBody.innerHTML = `
          <div><strong>标题：</strong> ${escapeHtml(data.title)}</div>
          <div class="meta">平台域名：${escapeHtml(data.author)} ｜ 作品 ID：${escapeHtml(data.video_id || "未知")}</div>
          <div class="meta">重定向终点：${escapeHtml(data.final_url)}</div>
          ${videosHtml}
        `;
      } catch (err) {
        statusEl.textContent = "解析异常：" + err.message;
      }
    }

    async function startDownload(url, title, ext, sourceUrl) {
      const statusEl = document.getElementById("status");
      statusEl.textContent = "正在拉取媒体流并保存到本地...";
      try {
        const res = await fetch("/api/download", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url, title, ext, source_url: sourceUrl })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "下载错误");

        statusEl.textContent = `下载成功！已保存至：${data.saved_path}`;
        loadHistory();
      } catch (err) {
        statusEl.textContent = "下载失败：" + err.message;
      }
    }

    async function loadHistory() {
      const box = document.getElementById("historyList");
      try {
        const res = await fetch("/api/history");
        const data = await res.json();
        if (!data.items || data.items.length === 0) {
          box.innerHTML = '<div class="meta">暂无下载记录</div>';
          return;
        }
        box.innerHTML = data.items.map(it => `
          <div class="item">
            <div><strong>${escapeHtml(it.title)}</strong></div>
            <div class="meta">文件位置：${escapeHtml(it.saved_path)}</div>
            <div class="meta">时间：${escapeHtml(it.created_at)} ｜ 大小：${(it.size_bytes / (1024 * 1024)).toFixed(2)} MB</div>
          </div>
        `).join("");
      } catch (e) {
        box.innerHTML = '<div class="meta">加载历史记录失败</div>';
      }
    }

    function escapeHtml(str) {
      return String(str || "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
    }

    loadHistory();
  </script>
</body>
</html>
```

---

## 五、 防封控制与稳定性优化策略

1. **动态 Header 与 Cookie 填补**
   若遇到部分视频返回 `403` 或弹出滑块验证，可以在 `config.json` 中配置真实浏览器的 Cookie：
   ```json
   {
     "cookie": "passport_csrf_token=...; sessionid=..."
   }
   ```
2. **请求间隔与随机延迟 (Jitter)**
   `parser.py` 中内置了 `request_delay_sec` 随机休眠逻辑（如 0.5s - 1.2s），可防止频发触发目标平台的防刷新机制。
3. **分块断点续传（可选扩展）**
   对于大视频（如 > 100MB），可扩展 `downloader.py` 使用 HTTP `Range: bytes=x-y` 标头支持并发分块下载与断点续传。

---

## 六、 部署运行说明

1. 进入 `backend/` 目录并安装依赖：
   ```bash
   cd backend
   pip install -r requirements.txt
   ```
2. 启动 FastAPI 服务：
   ```bash
   uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
   ```
3. 打开浏览器访问 `http://127.0.0.1:8000`，即可使用完整的解析与下载服务。下载的文件将自动落盘至 `downloads/` 目录中。