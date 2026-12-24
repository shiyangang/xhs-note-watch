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
import urllib.parse
from datetime import datetime

SEARCH_URL = "https://www.xiaohongshu.com/search_result?keyword={kw}"
NOTE_URL = "https://www.xiaohongshu.com/explore/{nid}"
# 登录模式可以不给关键词（此时还没法搜，先把人放到首页让他扫码）
HOME_URL = "https://www.xiaohongshu.com/explore"

# 笔记链接里允许出现的其它路径段。大小写不敏感，用 startswith 比对。
NON_NOTE_SLUGS = ("profile", "user", "channel", "topic", "board")

# 搜索结果页里笔记卡片的选择器，按顺序试，命中即停。
# 2026-12 实测：页面用的是 section.note-item（22 个）；老的 #noteContainer .note-item 已经是 0 命中。
# 平台改版时先照这里加一条，不用动下面的逻辑。
CARD_SELECTORS = (
    "section.note-item",
    ".note-item",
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

def _unwrap(o, depth=0):
    """解开 Vue 的响应式包装。

    运行时 window.__INITIAL_STATE__ 里的 search.feeds 不是数组，而是一个 ref 对象，
    真正的数组挂在 _value / _rawValue 上。直接遍历外层对象会一个元素都拿不到，
    于是静默退回 DOM 兜底方案——这正是「作者列为空」的根因。
    """
    while depth < 6 and isinstance(o, dict) and (o.get("__v_isRef") or "_value" in o):
        nxt = o.get("_value", o.get("_rawValue"))
        if nxt is None:
            break
        o = nxt
        depth += 1
    return o


def _note_url(nid, token):
    """笔记链接。

    实测：卡片里那个 /explore/<id> 的 <a> 是 display:none 且不带 token，
    直接访问会被拦；真正能打开的是带 xsec_token 的那条。所以这里优先拼 token。
    """
    url = NOTE_URL.format(nid=nid)
    if token:
        url += "?xsec_token=%s&xsec_source=pc_search" % urllib.parse.quote(token)
    return url


def _from_initial_state(page) -> list:
    """优先读页面注入的 __INITIAL_STATE__：结构化、比扒 DOM 稳。

    取不到就返回空列表，让调用方回落到 DOM 方案。
    实测字段形态：search.feeds(_value) -> [{id, xsecToken, noteCard:{display_title, user:{nickname}}}]
    """
    try:
        raw = page.evaluate("() => window.__INITIAL_STATE__ || null")
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []

    search = _unwrap(raw.get("search"))
    if not isinstance(search, dict):
        return []
    feeds = _unwrap(search.get("feeds"))
    if not isinstance(feeds, list) or not feeds:
        # 另一种历史嵌套形态，留着以防平台换回包一层 result 的结构
        result = _unwrap(search.get("result"))
        if isinstance(result, dict):
            feeds = _unwrap(result.get("feeds")) or _unwrap(result.get("noteList"))
    if not isinstance(feeds, list) or not feeds:
        return []

    out = []
    for it in feeds:
        it = _unwrap(it)
        if not isinstance(it, dict):
            continue
        nid = str(_unwrap(it.get("id")) or _unwrap(it.get("note_id")) or
                  _unwrap(it.get("noteId")) or "").strip()
        if not nid:
            continue
        card = _unwrap(it.get("noteCard") or it.get("note_card") or {})
        if not isinstance(card, dict):
            card = {}
        title = str(_unwrap(card.get("display_title")) or
                    _unwrap(card.get("title")) or
                    _unwrap(it.get("display_title")) or
                    _unwrap(it.get("title")) or "").strip()
        user = _unwrap(card.get("user") or card.get("author") or
                      it.get("user") or it.get("author")) or {}
        author = ""
        if isinstance(user, dict):
            author = str(_unwrap(user.get("nickname")) or
                         _unwrap(user.get("nick_name")) or
                         _unwrap(user.get("name")) or "").strip()
        elif isinstance(user, str):
            author = user.strip()
        token = str(_unwrap(it.get("xsecToken") or it.get("xsec_token")) or "").strip()
        out.append({
            "id": nid,
            "title": re.sub(r"\s+", " ", title)[:120],
            "author": author[:40],
            "url": _note_url(nid, token),
        })
    return out


# 一次 evaluate 取完所有卡片，比逐个 locator 查询少几十次往返，也更不容易被页面重绘打断
_JS_DOM_CARDS = r"""
(cfg) => {
  const abs = h => (!h ? '' : (h.indexOf('http') === 0 ? h : 'https://www.xiaohongshu.com' + h));
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  let cards = [];
  for (const s of cfg.sels) {
    cards = Array.from(document.querySelectorAll(s));
    if (cards.length) break;
  }
  const out = [];
  for (const raw of cards.slice(0, 80)) {
    // 命中第三个兜底选择器时，拿到的可能就是卡片里那个 <a> 本身（还是 display:none 的空链接）。
    // 不往上爬一层的话，标题和作者会全空、链接也不带 token——静默产出垃圾比直接失败更坏。
    let c = raw;
    if (c.matches && c.matches('a[href]')) {
      c = c.closest('.note-item') || c.closest('section') || c.parentElement;
      if (!c) continue;
    }
    // 优先取带 xsec_token 的那条链接；display:none 的裸 /explore/ 链接常常打不开
    let a = c.querySelector('a.title')
         || c.querySelector('.footer a[href*="xsec_token"]')
         || c.querySelector('a[href*="/search_result/"]')
         || (raw.matches && raw.matches('a[href]') ? raw : null)
         || c.querySelector('a[href*="/explore/"]');
    if (!a) continue;
    const href = a.getAttribute('href') || '';
    const m = href.match(/\/(?:explore|search_result|discovery\/item)\/([0-9a-zA-Z]{16,})/);
    if (!m) continue;
    const slug = m[1].toLowerCase();
    let skip = false;
    for (const b of cfg.bad) { if (slug.indexOf(b) === 0) { skip = true; break; } }
    if (skip) continue;
    const tEl = a.querySelector('span') || a;
    const nameEl = c.querySelector('.author .name') || c.querySelector('.name');
    out.push({
      id: m[1],
      title: clean(tEl.innerText).slice(0, 120),
      author: nameEl ? clean(nameEl.innerText).slice(0, 40) : '',
      url: abs(href)
    });
  }
  return out;
}
"""


def _from_dom(page) -> list:
    """回落方案：直接读卡片 DOM。

    注意取的是 a.title 那条链接（带 xsec_token），不是裸 /explore/<id>。
    """
    try:
        rows = page.evaluate(_JS_DOM_CARDS,
                             {"sels": list(CARD_SELECTORS),
                              "bad": list(NON_NOTE_SLUGS)})
    except Exception:
        return []
    out = []
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("id"):
            continue
        out.append({"id": str(r["id"]),
                    "title": str(r.get("title") or "")[:120],
                    "author": str(r.get("author") or "")[:40],
                    "url": str(r.get("url") or NOTE_URL.format(nid=r["id"]))})
    return out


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
