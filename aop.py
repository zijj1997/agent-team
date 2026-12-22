#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""汽车之家评论区抓取（口碑 / 资讯 / 车家号）—— 双通道版本

设计思路
--------
汽车之家不同内容类型的评论不在同一入口：
  * 口碑、资讯文章：走 app 接口 replytoplevellist.ashx（稳定、可分页）
  * 车家号（/info/<id>）：接口常返回空（评论在 App 端），需要浏览器渲染兜底

所以本脚本按「先接口、后浏览器」的 auto 模式工作：
  1. 解析 URL 得到 objectId（口碑还要先抓页面里的 koubeiid）
  2. 调接口取顶级评论 + 子回复
  3. 接口无数据时，用 Playwright 打开页面滚动加载，从 DOM 提取
两条通道统一归一化成同一份结构，再输出 Markdown / JSON / CSV。

依赖
----
    pip install requests
    # 仅浏览器兜底需要（可选）：
    pip install playwright && playwright install chromium

用法
----
    python autohome_comment_crawler.py.py "https://chejiahao.autohome.com.cn/info/26794539"
    python autohome_comment_crawler.py.py "<url>" -o ./output -f markdown json csv
    python autohome_comment_crawler.py.py "<url>" --mode browser --headful
    python autohome_comment_crawler.py.py "<url>" --no-replies --page-size 50
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

# ============================================================
# 常量
# ============================================================

API_TOP = "https://koubeiipv6.app.autohome.com.cn/autov9.13.0/news/replytoplevellist.ashx"
API_SUB = "https://koubeiipv6.app.autohome.com.cn/autov9.13.0/news/replytoplevelsublist.ashx"

UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": UA_DESKTOP,
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
    "Referer": "https://chejiahao.autohome.com.cn/",
}

RE_KOUBEI = re.compile(r"k\.autohome\.com\.cn/detail/view_([0-9a-z]+)\.html", re.I)
RE_NEWS = re.compile(r"autohome\.com\.cn/news/\d{6}/(\d+)\.html", re.I)
RE_CHEJIAHAO = re.compile(r"chejiahao(?:\.m)?\.autohome\.com\.cn/(?:info|article)/(\d+)", re.I)

# 评论节点选择器：从具体到宽泛，命中即停
COMMENT_SELECTORS = [
    "div.comment-item",
    "li.comment-item",
    "[class*='comment-item']",
    "[class*='commentItem']",
    "div[class*='comment-list'] > div",
    "ul[class*='comment'] > li",
    "div[class*='comment'] > div[class*='item']",
]

EXPAND_TEXTS = ["查看更多", "加载更多", "查看全部评论", "展开更多", "展开全文", "全部回复"]

# 页面内执行的提取脚本
EXTRACT_JS = r"""
(selectors) => {
  const clean = (s) => (s || '').replace(/\u00a0/g, ' ').replace(/[ \t]+/g, ' ').trim();
  const pick = (el, list) => {
    for (const sel of list) {
      let n = null;
      try { n = el.querySelector(sel); } catch (e) { continue; }
      if (n && clean(n.innerText)) return clean(n.innerText);
    }
    return '';
  };
  const timeRe = /(20\d{2}[-/年]\d{1,2}[-/月]\d{1,2})|(\d+\s*(秒|分钟|小时|天)前)|(昨天|前天|刚刚)/;
  const out = [];
  const seen = new Set();
  for (const sel of selectors) {
    let nodes = [];
    try { nodes = Array.from(document.querySelectorAll(sel)); } catch (e) { continue; }
    if (!nodes.length) continue;
    for (const el of nodes) {
      const full = clean(el.innerText);
      if (!full || full.length < 4 || full.length > 3000) continue;
      const key = full.slice(0, 120);
      if (seen.has(key)) continue;
      seen.add(key);

      const lines = full.split('\n').map(clean).filter(Boolean);
      let author = pick(el, [
        '[class*="user"] [class*="name"]', '[class*="nick"]', '[class*="author"]',
        '[class*="name"]', 'a[href*="user"]',
      ]);
      if (!author && lines.length) author = lines[0].slice(0, 30);

      const timeIdx = lines.findIndex((l) => timeRe.test(l));
      const time = timeIdx >= 0 ? lines[timeIdx].slice(0, 40) : '';

      let content = pick(el, ['[class*="content"]', '[class*="text"]', '[class*="desc"]', 'p']);
      if (!content) content = lines.filter((l, i) => i !== 0 && i !== timeIdx).join('\n');

      const likes = pick(el, ['[class*="like"]', '[class*="praise"]', '[class*="zan"]', '[class*="support"]']);
      out.push({ author, time, content, likes });
      if (out.length >= 5000) break;
    }
    if (out.length) break;
  }
  return out;
}
"""


# ============================================================
# 数据结构
# ============================================================

@dataclass
class Comment:
    author: str = "匿名用户"
    content: str = ""
    time: str = ""
    floor: str = ""
    likes: int = 0
    location: str = ""
    reply_id: str = ""          # 接口返回的 replyId，用于再拉子回复
    replies: List["Comment"] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return {
            "author": self.author,
            "content": self.content,
            "time": self.time,
            "floor": self.floor,
            "likes": self.likes,
            "location": self.location,
            "replies": [r.to_dict() for r in self.replies],
        }


def log(message: str, quiet: bool = False, error: bool = False) -> None:
    if quiet and not error:
        return
    print(message, file=sys.stderr if error else sys.stdout)


# ============================================================
# URL 解析
# ============================================================

def resolve_target(url: str, headers: Dict, quiet: bool) -> Tuple[str, Optional[str], str]:
    """返回 (kind, object_id, page_url)。

    kind: chejiahao / news / koubei；object_id 即评论接口的 koubeiId。
    """
    url = url.strip().split("#")[0]

    match = RE_CHEJIAHAO.search(url)
    if match:
        log(f"[信息] 识别为车家号文章，objectId={match.group(1)}", quiet)
        return "chejiahao", match.group(1), url

    match = RE_NEWS.search(url)
    if match:
        log(f"[信息] 识别为资讯文章，objectId={match.group(1)}", quiet)
        return "news", match.group(1), url

    match = RE_KOUBEI.search(url)
    if match:
        log("[信息] 识别为口碑页，正在读取页面中的 koubeiid…", quiet)
        try:
            resp = requests.get(url, headers=headers, timeout=30)
            resp.raise_for_status()
            for pattern in (r"var\s+koubeiid\s*=\s*(\d+)", r"koubeiId\s*[:=]\s*[\"']?(\d+)", r'"koubeiId"\s*:\s*(\d+)'):
                found = re.search(pattern, resp.text, re.I)
                if found:
                    log(f"[信息] koubeiId={found.group(1)}", quiet)
                    return "koubei", found.group(1), url
        except requests.RequestException as exc:
            log(f"[警告] 读取口碑页失败：{exc}", quiet, error=True)
        return "koubei", None, url

    return "unknown", None, url


# ============================================================
# 通道一：接口
# ============================================================

def http_get_json(session: requests.Session, url: str, params: Dict, headers: Dict, retries: int = 3) -> Optional[Dict]:
    for attempt in range(retries):
        try:
            resp = session.get(url, params=params, headers=headers, timeout=30)
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, json.JSONDecodeError) as exc:
            if attempt == retries - 1:
                log(f"[警告] 请求失败（{url}）：{exc}", error=True)
                return None
            time.sleep(1.5 * (attempt + 1))
    return None


def from_api_item(item: Dict) -> Comment:
    return Comment(
        author=(item.get("rmemberName") or "匿名用户").strip(),
        content=clean_text(item.get("rcontent", "")),
        time=item.get("rreplyDate") or item.get("replydate") or "",
        floor=str(item.get("rfloor") or ""),
        likes=int(item.get("rup") or 0),
        location=item.get("location") or "",
        reply_id=str(item.get("replyId") or ""),
        replies=[from_api_item(sub) for sub in (item.get("subQuoteList") or [])],
    )


def fetch_api_comments(
    object_id: str,
    page_size: int,
    headers: Dict,
    delay: float,
    quiet: bool,
    max_pages: int = 200,
) -> Tuple[List[Comment], int]:
    session = requests.Session()
    comments: List[Comment] = []
    cursor = ""
    total = 0

    for page in range(1, max_pages + 1):
        params = {"pm": "1", "koubeiId": object_id, "next": cursor, "pagesize": str(page_size)}
        data = http_get_json(session, API_TOP, params, headers)
        if data is None:
            break

        code = data.get("returncode")
        if code not in (0, None):
            log(f"[警告] 接口返回异常：returncode={code} {data.get('message', '')}", quiet, error=True)
            break

        result = data.get("result") or {}
        items = result.get("list") or []
        total = int(result.get("freplyCount") or total)
        if not items:
            break

        comments.extend(from_api_item(item) for item in items)
        log(f"[信息] 第 {page} 页 {len(items)} 条，累计 {len(comments)} 条", quiet)

        nxt = result.get("next")
        if not result.get("hasmore") or not nxt:
            break
        cursor = str(nxt)
        if delay:
            time.sleep(delay)

    return comments, total


def fetch_api_replies(object_id: str, parent: Comment, parent_id: str, page_size: int, headers: Dict, quiet: bool) -> None:
    """补全一条评论的子回复（失败不影响主流程）。"""
    session = requests.Session()
    cursor = ""
    collected: List[Comment] = []
    for _ in range(20):
        params = {
            "_appid": "koubei",
            "koubeiId": object_id,
            "freplyid": str(parent_id),
            "next": cursor,
            "pagesize": str(page_size),
            "pm": "1",
            "appversion": "1",
            "orderBy": "0",
        }
        data = http_get_json(session, API_SUB, params, headers, retries=1)
        if not data or data.get("returncode") not in (0, None):
            break
        result = data.get("result") or {}
        items = result.get("list") or []
        if not items:
            break
        collected.extend(from_api_item(item) for item in items)
        nxt = result.get("next")
        if not result.get("hasmore") or not nxt:
            break
        cursor = str(nxt)
    if collected:
        parent.replies = collected


# ============================================================
# 通道二：浏览器
# ============================================================

def fetch_browser_comments(url: str, headful: bool, max_scroll: int, wait: float, timeout: int, quiet: bool, dump_html: Optional[str]) -> List[Comment]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("[警告] 未安装 playwright，无法使用浏览器通道：pip install playwright && playwright install chromium", quiet, error=True)
        return []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not headful)
        context = browser.new_context(user_agent=UA_DESKTOP, viewport={"width": 1440, "height": 900}, locale="zh-CN")
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
        page.wait_for_timeout(2000)

        last, stable = -1, 0
        for _ in range(max_scroll):
            for text in EXPAND_TEXTS:
                try:
                    locator = page.get_by_text(text, exact=False)
                    for i in range(min(locator.count(), 2)):
                        item = locator.nth(i)
                        if item.is_visible():
                            item.click(timeout=800)
                            page.wait_for_timeout(400)
                except Exception:
                    continue
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(int(wait * 1000))
            count = page.evaluate("document.querySelectorAll('[class*=comment]').length")
            stable = stable + 1 if count == last else 0
            last = count
            if stable >= 3:
                break

        if dump_html:
            Path(dump_html).write_text(page.content(), encoding="utf-8")
            log(f"[信息] 渲染后 HTML 已保存：{dump_html}", quiet)

        raw = page.evaluate(EXTRACT_JS, COMMENT_SELECTORS)
        browser.close()

    comments = []
    for item in raw:
        comments.append(
            Comment(
                author=(item.get("author") or "匿名用户")[:50],
                content=clean_text(item.get("content", "")),
                time=item.get("time", ""),
                likes=to_int(item.get("likes")),
            )
        )
    log(f"[信息] 浏览器通道解析到 {len(comments)} 条候选评论", quiet)
    return comments


# ============================================================
# 清洗与去重
# ============================================================

def clean_text(text: str) -> str:
    text = text or ""
    text = re.sub(r"\[ahl_[^\]]*\]", "", text)   # 汽车之家表情占位符
    text = re.sub(r"\[img[^\]]*\]", "", text)
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    return text.strip()


def to_int(value) -> int:
    if isinstance(value, (int, float)):
        return int(value)
    digits = re.sub(r"[^\d]", "", str(value or ""))
    return int(digits) if digits else 0


def dedupe(comments: List[Comment]) -> List[Comment]:
    out, seen = [], set()
    for item in comments:
        content = clean_text(item.content)
        if len(content) < 2:
            continue
        if item.author and content.startswith(item.author) and len(content) <= len(item.author) + 2:
            continue
        key = (item.author, content[:100])
        if key in seen:
            continue
        seen.add(key)
        item.content = content
        out.append(item)
    return out


# ============================================================
# 输出
# ============================================================

def to_markdown(comments: List[Comment], title: str, url: str, mode: str) -> str:
    total_replies = sum(len(c.replies) for c in comments)
    lines = [
        f"# 评论区抓取：{title or '汽车之家'}",
        "",
        f"- 来源：{url}",
        f"- 抓取时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
        f"- 采集方式：{mode}",
        f"- 评论条数：{len(comments)}（含回复 {total_replies} 条）",
        "",
        "---",
        "",
    ]
    for index, item in enumerate(comments, 1):
        lines.append(f"### {index}. {item.author}")
        meta = [
            f"第 {item.floor} 楼" if item.floor else "",
            item.time,
            f"赞 {item.likes}" if item.likes else "",
            item.location,
        ]
        meta_line = " · ".join(x for x in meta if x)
        if meta_line:
            lines += [f"*{meta_line}*", ""]
        for para in item.content.split("\n"):
            if para.strip():
                lines += [para.strip(), ""]
        for reply in item.replies:
            body = " ".join(x for x in (reply.content.split("\n")) if x.strip())
            head = f"> **{reply.author}**"
            if reply.time:
                head += f" · {reply.time}"
            lines.append(f"{head}：{body}")
        if item.replies:
            lines.append("")
    return "\n".join(lines)


def to_csv(comments: List[Comment]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["层级", "父评论序号", "作者", "楼层", "时间", "点赞", "地区", "内容"])
    for index, item in enumerate(comments, 1):
        writer.writerow(["主评论", index, item.author, item.floor, item.time, item.likes, item.location, item.content])
        for reply in item.replies:
            writer.writerow(["回复", index, reply.author, reply.floor, reply.time, reply.likes, reply.location, reply.content])
    return buffer.getvalue()


def save_outputs(comments: List[Comment], title: str, url: str, mode: str, out_dir: str, formats: List[str], tag: str) -> List[str]:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    base = Path(out_dir) / f"汽车之家评论_{tag}_{datetime.now():%Y%m%d_%H%M%S}"
    written = []

    for fmt in formats:
        fmt = fmt.lower()
        if fmt == "markdown":
            path = base.with_suffix(".md")
            path.write_text(to_markdown(comments, title, url, mode), encoding="utf-8")
        elif fmt == "json":
            path = base.with_suffix(".json")
            payload = {
                "meta": {"url": url, "title": title, "mode": mode,
                         "fetched_at": datetime.now().isoformat(timespec="seconds"),
                         "count": len(comments)},
                "comments": [c.to_dict() for c in comments],
            }
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        elif fmt == "csv":
            path = base.with_suffix(".csv")
            path.write_text(to_csv(comments), encoding="utf-8-sig")
        else:
            continue
        written.append(str(path))
    return written


# ============================================================
# 主流程
# ============================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="汽车之家评论区抓取（口碑 / 资讯 / 车家号），先接口后浏览器",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            '  python %(prog)s "https://chejiahao.autohome.com.cn/info/26794539"\n'
            '  python %(prog)s "<url>" -o ./output -f markdown json csv\n'
            '  python %(prog)s "<url>" --mode browser --headful --dump-html page.html\n'
        ),
    )
    parser.add_argument("url", help="页面地址，可带 #pvareaid 锚点")
    parser.add_argument("-o", "--output-dir", default="./output", help="输出目录（默认 ./output）")
    parser.add_argument("-f", "--formats", nargs="+", default=["markdown", "json"],
                        choices=["markdown", "json", "csv"], help="输出格式")
    parser.add_argument("--mode", choices=["auto", "api", "browser"], default="auto",
                        help="auto=先接口后浏览器（默认）；api=只走接口；browser=只走浏览器")
    parser.add_argument("--page-size", type=int, default=20, help="接口每页条数")
    parser.add_argument("--no-replies", action="store_true", help="不抓子回复")
    parser.add_argument("--delay", type=float, default=0.5, help="接口分页间隔（秒）")
    parser.add_argument("--object-id", default="", help="手动指定评论 objectId（接口返回空时可用）")
    parser.add_argument("--headful", action="store_true", help="浏览器通道显示窗口")
    parser.add_argument("--max-scroll", type=int, default=30, help="浏览器通道最大滚动次数")
    parser.add_argument("--wait", type=float, default=1.2, help="浏览器通道滚动等待秒数")
    parser.add_argument("--timeout", type=int, default=45, help="页面加载超时秒数")
    parser.add_argument("--dump-html", default=None, help="保存浏览器渲染后的 HTML")
    parser.add_argument("-q", "--quiet", action="store_true", help="静默模式，只输出结果文件路径")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    headers = dict(DEFAULT_HEADERS)

    log("=" * 60, args.quiet)
    log(f"  目标：{args.url}", args.quiet)
    log(f"  模式：{args.mode}", args.quiet)
    log("=" * 60, args.quiet)

    kind, object_id, page_url = resolve_target(args.url, headers, args.quiet)
    if args.object_id:
        object_id = args.object_id

    comments: List[Comment] = []
    mode_used = ""

    if args.mode in ("auto", "api") and object_id:
        log(f"\n[步骤1] 接口通道（objectId={object_id}）", args.quiet)
        comments, total = fetch_api_comments(object_id, args.page_size, headers, args.delay, args.quiet)
        if comments:
            mode_used = "接口"
            log(f"[信息] 接口返回 {len(comments)} 条顶级评论（接口声明总数 {total}）", args.quiet)
            if not args.no_replies:
                log("[步骤2] 补全子回复…", args.quiet)
                for index, item in enumerate(comments, 1):
                    if item.reply_id and not item.replies:
                        fetch_api_replies(object_id, item, item.reply_id, args.page_size, headers, args.quiet)
                        log(f"[信息] 第 {index} 条评论补全 {len(item.replies)} 条回复", args.quiet)
                        if args.delay:
                            time.sleep(args.delay)
        else:
            log("[信息] 接口无数据（车家号常见，评论多在 App 端）", args.quiet)

    if args.mode in ("auto", "browser") and not comments:
        log("\n[步骤3] 浏览器通道", args.quiet)
        comments = fetch_browser_comments(
            page_url, args.headful, args.max_scroll, args.wait, args.timeout, args.quiet, args.dump_html
        )
        mode_used = "浏览器"

    comments = dedupe(comments)

    if not comments:
        log(
            "[错误] 没有取到任何评论。可依次尝试：\n"
            "  --mode browser --headful 观察页面是否真的渲染出评论\n"
            "  --dump-html page.html 保存 HTML 后按实际类名调整 COMMENT_SELECTORS\n"
            "  --object-id <数字> 手动指定接口 objectId",
            args.quiet,
            error=True,
        )
        return 2

    title = f"汽车之家 {kind} {object_id or ''}".strip()
    files = save_outputs(comments, title, args.url, mode_used, args.output_dir, args.formats, object_id or "unknown")

    for path in files:
        print(path)
    if not args.quiet:
        log("=" * 60)
        log(f"  完成：{len(comments)} 条顶级评论（{mode_used}通道）")
        log("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
