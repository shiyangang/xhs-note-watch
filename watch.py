#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""xhs-note-watch —— 小红书关键词「新笔记」监控（只读版）

定位：一个足够小、能看懂、能改的单文件参考实现。
它只做一件事：按关键词轮询搜索结果页，把**没见过的笔记**打到屏幕上并追加进 CSV。

它刻意**不做**下面这些（不是没写完，是不打算做）：
  * 不自动评论、不自动点赞收藏、不自动关注、不私信
  * 不模拟鼠标轨迹、不批量开笔记、不做任何「写」操作
原因见 README：对小红书来说「读」和「写」的风控成本差一个数量级。
写操作一旦自动化，账号风险由你自己承担，而且这类功能很容易失控。

依赖：Python 3.9+、playwright（首次使用请执行 `playwright install chromium`）。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sys
import time
from datetime import datetime

SEARCH_URL = "https://www.xiaohongshu.com/search_result?keyword={kw}"
NOTE_URL = "https://www.xiaohongshu.com/explore/{nid}"
# 登录模式可以不给关键词（此时还没法搜，先把人放到首页让他扫码）
HOME_URL = "https://www.xiaohongshu.com/explore"

# 笔记链接里允许出现的其它路径段。大小写不敏感，用 startswith 比对。
NON_NOTE_SLUGS = ("profile", "user", "channel", "topic", "board")

# 搜索结果页里笔记卡片的几种可能选择器。
# 平台改版时先照这里加一条，不用动下面的逻辑。
CARD_SELECTORS = (
    "#noteContainer .note-item",
    'section.note-item',
    'a[href*="/explore/"]',
)

CSV_FIELDS = ["时间", "关键词", "标题", "作者", "链接", "笔记ID"]


def log(msg: str) -> None:
    print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg), flush=True)


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 去重状态

def load_seen(path: str) -> set:
    """读已见笔记 id。文件损坏时宁可当空集，也不要让监控起不来。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return {str(x) for x in data if x}
    except FileNotFoundError:
        pass
    except Exception as e:
        log("去重文件读失败（%s），本次按空记录开始" % e)
    return set()


def save_seen(path: str, seen: set) -> None:
    """原子写：先写临时文件再替换，避免中途断电留下半截 JSON。"""
    ids = list(seen)[-5000:]
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ids, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        log("去重文件写失败：%s" % e)


# ---------------------------------------------------------------- 提取笔记

def _pick(d, *keys, default=""):
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return default


def _author_of(card: dict) -> str:
    a = card.get("user") or card.get("author") or {}
    if isinstance(a, dict):
        return str(_pick(a, "nickname", "nick_name", "name", default=""))
    return str(a or "")


def _from_initial_state(page) -> list:
    """优先读页面注入的 __INITIAL_STATE__：结构化、比扒 DOM 稳。

    取不到就返回空列表，让调用方回落到 DOM 方案。
    """
    try:
        raw = page.evaluate("() => window.__INITIAL_STATE__ || null")
    except Exception:
        return []
    if not raw:
        return []

    feeds = []
    try:
        search = raw.get("search") or {}
        feeds = search.get("feeds") or search.get("noteList") or []
        if not feeds and isinstance(search.get("result"), dict):
            feeds = search["result"].get("feeds") or []
    except Exception:
        return []

    out = []
    for it in feeds:
        if not isinstance(it, dict):
            continue
        nid = str(_pick(it, "id", "note_id", "noteId", default="")).strip()
        if not nid:
            continue
        title = str(_pick(it, "display_title", "title", "noteCard", default="")).strip()
        card = it.get("note_card") or it.get("noteCard") or {}
        if isinstance(card, dict) and not title:
            title = str(_pick(card, "display_title", "title", default="")).strip()
            nid = str(_pick(card, "note_id", "xsec_id", default=nid))
        out.append({
            "id": nid,
            "title": re.sub(r"\s+", " ", title)[:120],
            "author": _author_of(it if "user" in it or "author" in it else card),
            "url": str(_pick(it, "url", default="") or NOTE_URL.format(nid=nid)),
        })
    return out


def _from_dom(page) -> list:
    """回落方案：直接扒卡片链接的 href 和标题文本。"""
    for sel in CARD_SELECTORS:
        try:
            nodes = page.locator(sel)
            n = nodes.count()
        except Exception:
            continue
        if not n:
            continue
        out = []
        for i in range(min(n, 60)):
            try:
                a = nodes.nth(i)
                link = a if a.evaluate("el => el.tagName") == "A" else a.locator("a").first
                href = link.get_attribute("href") or ""
                text = (a.inner_text() or "").strip().replace("\n", " ")
            except Exception:
                continue
            # 真实笔记 id 是 24 位十六进制串；放宽到字母数字，容忍平台换发号规则，
            # 但仍要求 ≥16 位，避免把 /explore/ 之外的短路径误当成笔记。
            m = re.search(r"/(?:explore|discovery/item)/([0-9a-zA-Z]{16,})", href)
            if not m:
                continue
            _slug = m.group(1).lower()
            # /explore/profile/…、/explore/user/… 不是笔记，别混进结果
            if any(_slug.startswith(x) for x in NON_NOTE_SLUGS):
                continue
            out.append({
                "id": m.group(1),
                "title": re.sub(r"\s+", " ", text)[:120],
                "author": "",
                "url": href if href.startswith("http") else
                       "https://www.xiaohongshu.com" + href,
            })
        if out:
            return out
    return []


def scrape_notes(page) -> list:
    notes = _from_initial_state(page)
    if notes:
        return notes
    return _from_dom(page)


# ---------------------------------------------------------------- CSV

def write_row(path: str, kw: str, note: dict) -> None:
    is_new = not os.path.exists(path) or os.path.getsize(path) == 0
    try:
        # utf-8-sig：让 Excel 双击打开不乱码。这是国内小工具最常见的坑。
        with open(path, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            if is_new:
                w.writerow(CSV_FIELDS)
            w.writerow([now_str(), kw, note.get("title", ""),
                        note.get("author", ""), note.get("url", ""), note.get("id", "")])
    except Exception as e:
        log("CSV 写入失败：%s" % e)


# ---------------------------------------------------------------- 提醒

def ping(times: int = 2) -> None:
    """Windows 下双短音；其它平台退化成终端响铃。"""
    try:
        import winsound
        for _ in range(times):
            winsound.Beep(1200, 140)
            winsound.Beep(900, 140)
    except Exception:
        print("\a", end="", flush=True)


# ---------------------------------------------------------------- 主流程

def run(args) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("缺少 playwright。请先执行： pip install playwright && playwright install chromium")
        return 2

    seen = load_seen(args.state)
    log("已见笔记 %d 条（来自 %s）。清空该文件即可重新全量提醒。" % (len(seen), args.state))

    with sync_playwright() as pw:
        if args.login and args.headless:
            log("--login 需要看得见窗口，已自动按有头模式执行")
        ctx = pw.chromium.launch_persistent_context(
            args.profile,
            headless=bool(args.headless) and not args.login,
            viewport={"width": 1360, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        # 首次启动（尤其新建 profile）时，持久化上下文自带的空白页可能在这一瞬间
        # 已经被关闭，直接取 ctx.pages[0] 会抛 list index out of range。
        # 所以先判空再取，取不到就自己开一个新页；整个获取带一次重试。
        page = None
        for _ in range(2):
            try:
                pages = ctx.pages                 # 只读一次，避免边判边取产生竞态
                page = pages[0] if pages else ctx.new_page()
                if page.is_closed():
                    page = ctx.new_page()
                break
            except Exception as e:
                log("获取标签页失败（%s），重试一次…" % e)
                page = None
        if page is None:
            log("无法打开浏览器标签页，退出。可先删掉 %s 目录再重试。" % args.profile)
            ctx.close()
            return 2

        # --login 且不传 -k 时 keywords 是空列表，这里必须走首页，
        # 否则 args.keywords[0] 直接 IndexError，页面停在 about:blank。
        first_url = (SEARCH_URL.format(kw=args.keywords[0])
                     if args.keywords else HOME_URL)
        try:
            page.goto(first_url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            # 首帧导航失败很常见（网络抖动 / 页面还没稳），重试一次再放弃
            log("首个页面打开失败（%s），重试一次…" % str(e)[:120])
            try:
                page.goto(first_url, wait_until="domcontentloaded", timeout=45000)
            except Exception as e2:
                log("仍然失败：%s" % str(e2)[:160])
        page.wait_for_timeout(3500)

        if args.login:
            log("已切到【登录模式】：请在弹出的浏览器里扫码/登录。")
            log("登录态会保存在 %s，之后直接运行本脚本即可复用，不用重复扫码。" % args.profile)
            input("登录完成后回这里按回车退出 …… ")
            ctx.close()
            return 0

        empty_rounds = 0
        rnd = 0
        while True:
            rnd += 1
            fresh = 0
            for kw in args.keywords:
                try:
                    page.goto(SEARCH_URL.format(kw=kw),
                              wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(random.randint(1800, 3200))
                    notes = scrape_notes(page)
                except Exception as e:
                    log("[%s] 抓取异常：%s" % (kw, str(e)[:160]))
                    notes = []

                if not notes:
                    log("[%s] 本轮没解析到任何笔记——可能是登录态失效、出现验证/拦截页，"
                        "或平台改了页面结构。请亲眼看一下浏览器窗口。" % kw)
                    continue

                new = [n for n in notes if n["id"] not in seen]
                for n in new:
                    seen.add(n["id"])
                if len(seen) > 8000:
                    seen = set(list(seen)[-6000:])
                save_seen(args.state, seen)

                if new:
                    fresh += len(new)
                    log("[%s] 新笔记 %d 条：" % (kw, len(new)))
                    for n in new:
                        print("   · %s | %s\n     %s" % (n["title"] or "(无标题)",
                                                        n["author"] or "-", n["url"]),
                              flush=True)
                        write_row(args.csv, kw, n)
                else:
                    log("[%s] 共 %d 条，均为已见" % (kw, len(notes)))

                if len(args.keywords) > 1:
                    time.sleep(random.uniform(2.0, 4.5))

            empty_rounds = 0 if fresh else empty_rounds + 1

            if fresh:
                ping()

            if empty_rounds and empty_rounds >= args.warn_after:
                log("已连续 %d 轮一条笔记都没解析到。继续轮询没有意义，先按 Ctrl+C 停掉，"
                    "确认登录态 / 页面结构后再重启。" % empty_rounds)
                empty_rounds = 0

            if args.rounds and rnd >= args.rounds:
                log("已完成 %d 轮，按 --rounds 设定退出。" % rnd)
                break

            wait = max(30, args.interval) + random.uniform(-8, 8)
            log("下一轮约 %d 秒后（Ctrl+C 退出）" % int(wait))
            try:
                time.sleep(wait)
            except KeyboardInterrupt:
                raise
        ctx.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="小红书关键词新笔记监控（只读，不评论、不点赞、不关注）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n"
               "  python watch.py --login\n"
               "  python watch.py -k 剪辑 -k 有偿 -k PPT -i 300 --csv found.csv\n")
    ap.add_argument("-k", "--keyword", dest="keywords", action="append", default=[],
                    help="关键词，可重复传多个")
    ap.add_argument("-i", "--interval", type=int, default=300,
                    help="轮询间隔秒（默认 300，最小按 30 处理；建议不要低于 120）")
    ap.add_argument("--rounds", type=int, default=0, help="跑几轮后退出，0 = 一直跑")
    ap.add_argument("--csv", default="xhs_notes.csv", help="导出 CSV 路径")
    ap.add_argument("--state", default="seen.json", help="去重记录文件")
    ap.add_argument("--profile", default="xhs-profile",
                    help="浏览器用户数据目录（登录态存这里）")
    ap.add_argument("--login", action="store_true",
                    help="只打开搜索页供你扫码登录，登录完按回车退出")
    ap.add_argument("--headless", action="store_true",
                    help="无界面运行（需已用 --login 登录过；出问题你看不见页面，建议先有头跑通）")
    ap.add_argument("--warn-after", type=int, default=3,
                    help="连续多少轮解析不到笔记就明确提示（默认 3）")
    args = ap.parse_args()

    args.keywords = [x.strip() for x in args.keywords if x.strip()]
    if not args.login and not args.keywords:
        ap.error("至少要给一个 -k 关键词；想先扫码登录请用 --login")

    try:
        return run(args)
    except KeyboardInterrupt:
        log("已手动退出。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
