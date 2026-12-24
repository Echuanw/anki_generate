"""mermaid 渲染：把考点正文里的 ```mermaid 代码块渲染成 SVG 图片引用。

设计要点（与现有图片管线 D8 对齐）：
- 构建期用 headless Edge/Chrome + 本地 ``templates/mermaid.min.js`` 把 mermaid 源码
  渲染成 **SVG**（矢量、体积小、无需 Node）。不依赖 Anki 客户端渲染（复习时离线可用）。
- 渲染结果按「mermaid.min.js 指纹 + 源码」哈希缓存到 ``.state/mermaid_cache/``
  （纳入 git，随仓库多机同步；命中即免渲染）。文件名带 Anki 包名前缀
  ``{前缀}_{key}.svg``：同一图在不同章节各存一份；同章节内重复的相同图共享同一文件。
- SVG 规范化：id 去时间戳（保证 content_hash 稳定）、HTML 空元素自闭合
  （``<br>`` -> ``<br/>``，否则 ``<img>`` 按 XML 加载失败）、width 百分比改固定像素。
- 替换为 ``![mermaid](绝对路径)`` 后，走现有 ``_rewrite_images`` / ``_remove_front_images``：
  正面去图（D8）、media 打包、content_hash 含 SVG 字节指纹。
- 任一步失败（缺浏览器 / 缺 mermaid.min.js / 渲染无 SVG）则**保留原代码块**并给 warning，
  不静默丢弃，卡片仍可生成（只是显示源码而非图）。
- 本次使用的缓存文件名随 ``RenderedPoint.mermaid_caches`` 写入快照章节节点
  （与 notes 同级），供构建后按章清理孤儿缓存（cli.py 阶段 2）。
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import Config

# ```mermaid 围栏（非贪婪匹配到下一个 ``` 行）
_FENCE_RE = re.compile(r"```mermaid[ \t]*\r?\n(.*?)\r?\n```", re.S)
_SVG_RE = re.compile(r"<svg[\s\S]*?</svg>")
_ID_RE = re.compile(r"mermaid-\d+")
_VIEWBOX_RE = re.compile(r'viewBox="([\d.\-]+)\s+([\d.\-]+)\s+([\d.\-]+)\s+([\d.\-]+)"')

# 浏览器候选（Edge 在 Windows 基本必装；Chrome 兜底）
_BROWSER_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)

_browser_cache: str | None | bool = False  # False=未探测; None=未找到; str=路径


def find_browser() -> str | None:
    """探测可用的 headless 浏览器（Edge 优先，Chrome 兜底）；结果缓存。"""
    global _browser_cache
    if _browser_cache is not False:
        return _browser_cache  # type: ignore[return-value]
    found: str | None = None
    for p in _BROWSER_CANDIDATES:
        if Path(p).is_file():
            found = p
            break
    if found is None:
        for name in ("msedge.exe", "chrome.exe"):
            w = shutil.which(name)
            if w:
                found = w
                break
    _browser_cache = found
    return found


def _normalize_svg(svg: str) -> str:
    """规范化 mermaid 输出的 SVG，使其成为可被 <img> 加载的合法 XML 且尺寸稳定。"""
    # 1) id 去时间戳：mermaid-<13位> -> mermaid-diagram（保证同一图渲染结果逐字一致）
    svg = _ID_RE.sub("mermaid-diagram", svg)
    # 2) HTML 空元素自闭合：foreignObject 内 <br> 等，严格 XML 解析要求 <br/>
    svg = re.sub(r"<br\s*>", "<br/>", svg)
    svg = re.sub(r"<hr\s*>", "<hr/>", svg)
    # 3) width="100%" -> 固定像素（取自 viewBox），并补 height，内嵌 <img> 更稳
    m = _VIEWBOX_RE.search(svg)
    if m:
        w, h = m.group(3), m.group(4)
        svg = re.sub(
            r'<svg([^>]*?)\swidth="100%"',
            lambda mm: f'<svg{mm.group(1)} width="{w}" height="{h}"',
            svg,
            count=1,
        )
        if f'width="{w}"' not in svg:
            svg = re.sub(r"(<svg)", rf'\1 width="{w}" height="{h}"', svg, count=1)
    return svg


def _render_svg(source: str, browser: str, mermaid_js: Path, timeout: int = 90) -> str | None:
    """headless 浏览器渲染单个 mermaid 源码，返回规范化后的 SVG 字符串。"""
    html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<script src="file:///{mermaid_js.as_posix()}"></script>
</head>
<body>
<pre class="mermaid">
{source}
</pre>
<script>
  mermaid.initialize({{ startOnLoad: true, theme: 'default' }});
</script>
</body></html>
"""
    with tempfile.TemporaryDirectory(prefix="anki_mermaid_") as tmp:
        html_path = Path(tmp) / "mermaid_render.html"
        html_path.write_text(html, encoding="utf-8")
        cmd = [
            browser, "--headless", "--disable-gpu", "--no-sandbox",
            "--virtual-time-budget=15000", "--dump-dom",
            f"file:///{html_path.as_posix()}",
        ]
        try:
            res = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout
            )
        except subprocess.TimeoutExpired:
            return None
    m = _SVG_RE.search(res.stdout or "")
    if not m:
        return None
    return _normalize_svg(m.group(0))


def process_mermaid(
    marked_md: str, cfg: Config, cache_prefix: str
) -> tuple[str, list[str], list[str]]:
    """把 marked_md 中的 ```mermaid 代码块替换为渲染后的 SVG 图片引用。

    返回 (新 markdown, warnings, 本次使用的缓存文件名列表)。无 mermaid 块时
    原样返回（快速路径）。缓存文件为 ``.state/mermaid_cache/{cache_prefix}_{key}.svg``：
    cache_prefix 为 Anki 包名前缀（多源时含科目前缀），同一图在不同章节各存一份；
    同章节内重复的相同图共享同一文件。文件名列表供快照记账与按章孤儿清理。
    """
    if "```mermaid" not in marked_md:
        return marked_md, [], []

    warnings: list[str] = []
    used_names: list[str] = []
    mermaid_js = cfg.templates_dir / "mermaid.min.js"
    if not mermaid_js.is_file():
        return marked_md, [f"未找到 {mermaid_js}，mermaid 保留为代码块"], []
    browser = find_browser()
    if not browser:
        return marked_md, ["未找到 Edge/Chrome 浏览器，mermaid 保留为代码块"], []

    cache_dir = cfg.state_dir / "mermaid_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    # mermaid.min.js 指纹进缓存键：渲染器升级后自动重渲染
    js_digest = hashlib.sha256(mermaid_js.read_bytes()).hexdigest()[:8]

    def _repl(m: re.Match[str]) -> str:
        source = m.group(1)
        key = hashlib.sha256(f"{js_digest}\x1f{source}".encode("utf-8")).hexdigest()[:16]
        name = f"{cache_prefix}_{key}.svg"
        cache_file = cache_dir / name
        if not cache_file.is_file():
            svg = _render_svg(source, browser, mermaid_js)
            if svg is None:
                warnings.append("mermaid 渲染失败（未产出 SVG），保留代码块")
                return m.group(0)
            cache_file.write_text(svg, encoding="utf-8")
        # 命中或新渲染都记入使用清单（渲染失败不计）
        used_names.append(name)
        return f"![mermaid]({cache_file.as_posix()})"

    return _FENCE_RE.sub(_repl, marked_md), warnings, used_names