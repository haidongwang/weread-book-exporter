#!/usr/bin/env python3
"""WeRead Full-Book Crawler (crawl_weread.py)

核心特性：
1. 自动切换至双栏水平翻页模式，解决网页端上下滚动模式下因虚拟滚动分片导致章节下半部分漏字的问题。
2. 捕获 Canvas 2D 绘制指令与分栏坐标，精准切分每一单页，消除跨页文字重复或交错。
3. 基于官方目录（_catalog.json）精确反推章节分界，支持标题粘连自动剥离，杜绝单章塌陷。
4. 基于 Cookie (wr_vid/wr_skey) 精准鉴权，支持 300 秒扫码等待。
5. 逐页实时落盘（断点保护），每页输出详细抓取进度。
6. 自动抓取书籍元数据（书名、作者、简介）并下载原版高清封面（cover.jpg）。
7. 智能适配系统内置 Edge / Chrome，免去下载 200MB 浏览器的漫长等待。
"""
import asyncio
import collections
import json
import hashlib
from html import escape
import os
import random
import re
import sys
import shutil
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit
from time_format import format_elapsed
from cover_assets import save_best_cover

from playwright.async_api import TimeoutError as PlaywrightTimeoutError, async_playwright

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE = os.path.dirname(os.path.abspath(__file__))
USER_DATA_DIR = os.environ.get("WEREAD_PROFILE", os.path.join(BASE, "cache", "browser_profile"))

# 翻页节奏配置：温和防风控
PAGE_DELAY_RANGE = (8.0, 20.0)       # 每次翻页后的随机等待（秒）
LONG_PAUSE_EVERY = (10, 20)          # 每隔 10~20 页触发一次长停顿
LONG_PAUSE_RANGE = (60.0, 120.0)     # 长停顿时长（秒）


def next_long_pause_at(step):
    return step + random.randint(*LONG_PAUSE_EVERY)


def stop_requested():
    """Optional cooperative stop used by the desktop front end."""
    path = os.environ.get("WEREAD_STOP_FILE")
    return bool(path and os.path.isfile(path))


async def capture_delay(seconds):
    """Keep normal crawl pacing, but allow the GUI to end a long pause."""
    deadline = time.monotonic() + seconds
    while not stop_requested():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 0.25))


def get_crawl_state(book_dir):
    sf = os.path.join(book_dir, "_state.json")
    if os.path.exists(sf):
        try:
            with open(sf, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"completed": False, "saved_chapter_count": 0, "last_step": 0, "total_words": 0}


def save_crawl_state(book_dir, state):
    sf = os.path.join(book_dir, "_state.json")
    try:
        with open(sf, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 保存状态失败: {e}")



def plan_resume(catalog, titles):
    """Replay the last enclosing catalog chapter; never assume its tail is complete.

    Older captures split a catalog heading into a number and a name, then save
    smaller headings absent from the catalog. Only exact normalized matches of
    one to three adjacent headings establish an anchor; substring matches would
    mistake headings such as “1” or “套利” for unrelated catalog entries.
    """
    if not titles:
        return 0, 0
    keys = [norm(re.sub(r"\[\d+\]", "", label)) for label in catalog]
    counts = collections.Counter(keys)
    anchors = catalog_anchors(catalog, titles)
    if not anchors:
        raise ValueError("已保存章节无法与当前目录匹配，已保留进度，拒绝从头覆盖")
    target, keep = anchors[-1]
    if counts[keys[target]] > 1:
        # Repeated numbers are safe only inside a confirmed unique heading's
        # scope. Do not let a greedy match pick the first same-named section
        # when its enclosing article is absent or ambiguous.
        unique = [entry for entry, _ in anchors if counts[keys[entry]] == 1]
        if not unique:
            raise ValueError("目录同名条目缺少可确认的上级章节，无法安全定位续抓位置")
        start = unique[-1]
        end = next((i for i in range(start + 1, len(keys)) if counts[keys[i]] == 1), len(keys))
        candidates = [i for i in range(start + 1, end) if keys[i] == keys[target]]
        if candidates != [target]:
            raise ValueError("目录同名条目在当前章节上下文中仍有歧义，已保留进度，停止续抓")
    return target, keep


def catalog_anchors(catalog, titles):
    """Match exact headings in order, allowing legacy number/name fragments."""
    keys = [norm(re.sub(r"\[\d+\]", "", label)) for label in catalog]
    anchors = []
    previous = -1
    i = 0
    while i < len(titles):
        for width in range(1, min(3, len(titles) - i) + 1):
            key = norm(re.sub(r"\[\d+\]", "", "".join(titles[i:i + width])))
            candidates = [j for j in range(previous + 1, len(keys)) if keys[j] == key]
            if candidates:
                previous = candidates[0]
                anchors.append((previous, i))
                i += width
                break
        else:
            i += 1
    return anchors


def missing_catalog_entries(catalog, titles):
    reached = {index for index, _ in catalog_anchors(catalog, titles)}
    return [i for i, title in enumerate(catalog)
            if i not in reached and title.strip() != "扉页"]


def format_word_count(count):
    ten_thousands, remainder = divmod(max(0, int(count)), 10000)
    if ten_thousands:
        suffix = str(remainder) if remainder else ''
        return f'{ten_thousands}万{suffix}字'
    return f'{remainder}字'


def emit_catalog_progress(catalog, titles):
    """Report matched TOC slots, never the number of generated small sections."""
    if catalog:
        done = len(catalog) - len(missing_catalog_entries(catalog, titles))
        print('@weread-progress ' + json.dumps({'done': done, 'total': len(catalog)}), flush=True)


def catalog_gap(catalog, index, text, style, previous_title=""):
    """A real heading for a later entry must not silently skip the next one."""
    if style != "title" or not 0 <= index < len(catalog):
        return None
    keys = [norm(label) for label in catalog]
    candidates = [norm(text)]
    if previous_title:
        candidates.append(norm(previous_title + text))
    if keys[index] in candidates:
        return None
    matches = [i for i in range(index + 1, len(keys)) if keys[i] in candidates]
    if matches and min(matches) > index + 1:
        return index + 1, min(matches)
    return None


def resume_before_missing(catalog, titles):
    """Replay the last known chapter before the first hole, not the book's tail."""
    missing = missing_catalog_entries(catalog, titles)
    if not missing:
        return None
    first = missing[0]
    before = [(index, start) for index, start in catalog_anchors(catalog, titles)
              if index < first]
    return before[-1] if before else (first, 0)


def make_gap_checkpoint(catalog, titles, index):
    # Keep only old chapters preceding the missing entry. A legacy cache may
    # already contain later chapters; retain them on disk until replay succeeds.
    after = [start for entry, start in catalog_anchors(catalog, titles) if entry >= index]
    keep = min(after) if after else len(titles)
    # An unfinished multi-line heading may already have been saved as several
    # empty chapters. Replay those fragments rather than retaining them twice.
    target = norm(catalog[index])
    for start in range(keep):
        suffix = norm("".join(titles[start:keep]))
        if suffix and target.startswith(suffix):
            keep = start
            break
    return {"catalog_index": index, "catalog_title": catalog[index],
            "keep_count": keep, "last_saved_title": titles[keep - 1] if keep else ""}


def valid_gap_checkpoint(checkpoint, catalog, titles):
    index = checkpoint.get("catalog_index", -1)
    keep = checkpoint.get("keep_count", -1)
    return (isinstance(index, int) and isinstance(keep, int)
            and 0 <= index < len(catalog) and 0 <= keep <= len(titles)
            and checkpoint.get("catalog_title") == catalog[index]
            and checkpoint.get("last_saved_title") == (titles[keep - 1] if keep else ""))


def safe_gap_resume(checkpoint, catalog, titles):
    """A discarded staged attempt must not move the checkpoint past a hole."""
    index = checkpoint["catalog_index"]
    earlier = [i for i in missing_catalog_entries(catalog, titles) if i < index]
    if earlier:
        checkpoint = make_gap_checkpoint(catalog, titles, min(earlier))
    else:
        repaired = make_gap_checkpoint(catalog, titles, index)
        if repaired["keep_count"] < checkpoint["keep_count"]:
            checkpoint = repaired
    index, keep = checkpoint["catalog_index"], checkpoint["keep_count"]
    if (keep == len(titles) == 1 and titles[0] == "版权信息"
            and index > 0 and catalog[index - 1] == "版权信息"
            and untitled_catalog_slot(catalog[index])):
        # A first failed attempt can have appended the entire untitled front
        # matter to copyright. Replay that single file rather than retaining
        # its contaminated contents or creating a second copyright chapter.
        return index - 1, 0
    return index, keep


def untitled_catalog_slot(title):
    return title in {"文前", "题记", "献词", "献辞", "插图", "文前插图", "文后插图"}


def boundary_fingerprint(is_image, item):
    if is_image:
        return ("img", item["src"])
    text = item.get("text", "").strip()
    return ("line", text) if len(norm(text)) >= 8 else None


def insert_catalog_boundary(content, catalog, index, anchors):
    """Use only the immediately next slot and a uniquely probed start."""
    counts = collections.Counter(boundary_fingerprint(image, item)
                                 for image, item in content)
    result = []
    for image, item in content:
        target = index + 1
        fingerprint = boundary_fingerprint(image, item)
        if (target < len(catalog) and target in anchors
                and fingerprint == anchors[target] and counts[fingerprint] == 1):
            result.append((False, {"text": catalog[target], "cls": "title",
                                   "catalog_boundary": target}))
            index = target
        result.append((image, item))
        if not image:
            index = advance_catalog(catalog, index, item.get("text", ""), item.get("cls", "js"))
    return result


async def close_reader_catalog(page):
    first = page.locator(".readerCatalog_list_item").first
    if await first.is_visible():
        await page.keyboard.press("Escape")
    if await first.is_visible():
        await page.locator(".wr_mask_Show").last.click(position={"x": 5, "y": 5}, timeout=3000)
    await first.wait_for(state="hidden", timeout=3000)


async def clear_reader_mask(page):
    """Dismiss a leftover overlay through the UI, even with no visible TOC rows."""
    masks = page.locator(".wr_mask_Show:visible")
    if await masks.count():
        await page.keyboard.press("Escape")
        if await masks.count():
            await masks.last.click(position={"x": 5, "y": 5}, timeout=3000)
        await masks.wait_for(state="hidden", timeout=5000)


async def open_reader_catalog(page, timeout=8000):
    first = page.locator(".readerCatalog_list_item").first
    if await first.is_visible():
        return
    await clear_reader_mask(page)
    try:
        await page.click("button.readerControls_item.catalog", timeout=timeout)
    except PlaywrightTimeoutError:
        # The overlay can appear between the visibility check and the click.
        if await first.is_visible():
            return
        await clear_reader_mask(page)
        await page.click("button.readerControls_item.catalog", timeout=timeout)
    await first.wait_for(state="visible", timeout=timeout)


async def catalog_row_titles(items):
    return await items.evaluate_all("""rows => rows.map(row => {
        const title = row.querySelector('.readerCatalog_list_item_title_text');
        return title ? title.textContent.trim() : null;
    })""")


def verified_front_start(content):
    """Find a start only after the TOC selection has independently been verified.

    A spread may retain copyright on its left and show the selected epigraph
    on its right. Skip that prefix only with metadata and its closing notice.
    Plain text alone never establishes a front-matter boundary during capture.
    """
    metadata = 0
    copyright_end = None
    for index, (image, item) in enumerate(content):
        if image:
            continue
        text = item.get('text', '').strip()
        if re.match(r'^(?:书名|作者|出版时间|出品时间|出版社|ISBN)[：:]', text):
            metadata += 1
        if re.search(r'版权所有.{0,6}侵权必究', text) and metadata >= 2:
            copyright_end = index
            break
    if metadata:
        if copyright_end is None:
            return None
        content = content[copyright_end + 1:]
    if not content:
        return None
    image, item = content[0]
    if not image:
        text = item.get('text', '').strip()
        if (item.get('cls') == 'title' or re.match(
                r'^(?:特别说明|版权说明|法律声明|声明|注[：:]|本书|未经|保留|所有)', text)):
            return None
    return boundary_fingerprint(image, item)


async def probe_untitled_catalog_starts(page, catalog, expected_book, expected_reader):
    """Explicit TOC selection, confirmed by its 'currently reading' marker.

    Never infer a chapter from image shape, an arbitrary URL change, or prose.
    Unsupported/ambiguous TOC markup leaves the normal gap guard in force.
    """
    anchors = {}
    for index, title in enumerate(catalog):
        if not untitled_catalog_slot(title):
            continue
        try:
            first = page.locator(".readerCatalog_list_item").first
            if not await first.is_visible():
                await open_reader_catalog(page, timeout=3000)
            items = page.locator(".readerCatalog_list_item")
            if await items.count() != len(catalog):
                continue
            await page.evaluate("() => window.__wr_drain()")
            await items.nth(index).click(timeout=5000)
            await wait_stable_chars(page, timeout=5.0)
            await ensure_reader_identity(page, expected_book, expected_reader)
            # Open the TOC after navigation to read the selected row afresh.
            if not await first.is_visible():
                await open_reader_catalog(page, timeout=3000)
            # Image-only chapters omit the progress text but still carry the
            # selected class. Read selection independently of their metadata.
            selected = await items.evaluate_all("""rows => rows.flatMap((row, i) =>
                row.classList.contains('readerCatalog_list_item_selected') ? [i] : [])""")
            titles = await catalog_row_titles(items)
            if selected != [index] or titles != catalog:
                continue
            await close_reader_catalog(page)
            chars = await page.evaluate("() => window.__wr_drain()")
            images = await filter_transparent_images(page, await page.evaluate(IMGS_JS), {})
            content = []
            pages = split_pages(chars)
            for side in (0, 1):
                lines = [line for page_side, rows in pages if page_side == side
                         for line in page_lines(rows)]
                content.extend(ordered_page_content(
                    lines, [im for im in images if im['side'] == side]))
            fingerprint = verified_front_start(content)
            if fingerprint:
                anchors[index] = fingerprint
        except ReaderIdentityError:
            raise
        except (PlaywrightTimeoutError, ValueError):
            continue
    counts = collections.Counter(anchors.values())
    anchors = {i: anchor for i, anchor in anchors.items() if counts[anchor] == 1}
    # Return to a distinct entry so the normal initial navigation repaints even
    # when the final probe happened to be the requested resume entry.
    first = page.locator(".readerCatalog_list_item").first
    if not await first.is_visible():
        await open_reader_catalog(page, timeout=3000)
    if any(untitled_catalog_slot(title) for title in catalog):
        await first.click(timeout=5000)
        await wait_stable_chars(page, timeout=5.0)
        if not await first.is_visible():
            await open_reader_catalog(page, timeout=3000)
    return anchors


class ResumeCapture:
    """Stage a replay without changing the old chapters or checkpoint on failure."""

    def __init__(self, book_dir, keep_count):
        self.book_dir = book_dir
        self.keep_count = keep_count
        self.root = tempfile.mkdtemp(prefix=".resume-", dir=book_dir)
        self.md_dir = os.path.join(self.root, "chapters")
        self.raw_dir = os.path.join(self.root, "raw")
        os.makedirs(self.md_dir)
        os.makedirs(self.raw_dir)

    def publish(self):
        state = get_crawl_state(self.root)
        count = state["saved_chapter_count"]
        original_raw = os.path.join(self.book_dir, "raw")
        original_md = os.path.join(self.book_dir, "chapters")
        # Store exact chapter snapshots, so raw-page overlap from a replay never
        # creates duplicate paragraphs during automatic chapter recovery.
        for index in range(1, self.keep_count + 1):
            name = f"{index:04d}"
            with open(os.path.join(original_raw, f"chap_{name}.json"), encoding="utf-8") as f:
                record = json.load(f)
            with open(os.path.join(original_md, name + ".md"), encoding="utf-8") as f:
                record["markdown"] = f.read()
            with open(os.path.join(self.raw_dir, f"chap_{name}.json"), "w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False)
        for index in range(1, count + 1):
            with open(os.path.join(self.raw_dir, f"chap_{index:04d}.json"), encoding="utf-8") as f:
                record = json.load(f)
            if not record.get("markdown"):
                raise ValueError("续抓章节快照不完整，保留旧进度")
        for directory, destination in ((self.md_dir, original_md), (self.raw_dir, original_raw)):
            for name in sorted(os.listdir(directory)):
                os.replace(os.path.join(directory, name), os.path.join(destination, name))
        # Remove only the superseded numbered tail, after the replacement exists.
        for directory, pattern in ((original_md, r"(\d+)\.md"),
                                   (original_raw, r"chap_(\d+)\.json")):
            for name in os.listdir(directory):
                match = re.fullmatch(pattern, name)
                if match and int(match[1]) > count:
                    os.remove(os.path.join(directory, name))
        state["chapter_snapshots"] = True
        save_crawl_state(self.book_dir, state)
        self.close()

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)


def restore_chapter_snapshots(book_dir):
    """Prefer exact saved chapters to replay-overlapping page captures."""
    state = get_crawl_state(book_dir)
    if not state.get("chapter_snapshots"):
        return None
    records = []
    for index in range(1, state.get("saved_chapter_count", 0) + 1):
        path = os.path.join(book_dir, "raw", f"chap_{index:04d}.json")
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
        if not record.get("markdown"):
            raise ValueError("章节快照不完整，拒绝从重叠页面恢复")
        records.append(record)
    for index, record in enumerate(records, 1):
        with open(os.path.join(book_dir, "chapters", f"{index:04d}.md"), "w", encoding="utf-8") as f:
            f.write(record["markdown"])
    return len(records)


def rebuild_chapters_from_raw(book_id):
    """
    从 raw/page_*.json 中恢复并重新生成所有章节 chapters/*.md 与 raw/chap_*.json
    即使爬取过程异常终止，也可完整抢救出所有已捕获的章节内容。
    """
    book_dir = os.path.join(BASE, "output", book_id + "_v2")
    raw_dir = os.path.join(book_dir, "raw")
    md_dir = os.path.join(book_dir, "chapters")
    os.makedirs(md_dir, exist_ok=True)
    os.makedirs(raw_dir, exist_ok=True)

    if not os.path.isdir(raw_dir):
        return 0

    restored = restore_chapter_snapshots(book_dir)
    if restored is not None:
        return restored

    page_files = sorted([f for f in os.listdir(raw_dir) if f.startswith("page_") and f.endswith(".json")])
    if not page_files:
        return 0

    sections = []
    cur_title = None
    cur_blocks = []

    for pf in page_files:
        fp = os.path.join(raw_dir, pf)
        try:
            with open(fp, "r", encoding="utf-8") as f:
                pdata = json.load(f)
        except Exception:
            continue

        page_ch = pdata.get("chapter") or "扉页"
        pblocks = pdata.get("blocks")
        if not pblocks:
            pblocks = []
            for ln in pdata.get("lines", []):
                pblocks.append({"type": "line", "cls": "js", "text": ln})
            for im in pdata.get("images", []):
                pblocks.append({"type": "img", "src": im.get("src", "")})

        if cur_title is None:
            cur_title = page_ch
            cur_blocks = list(pblocks)
        elif norm(page_ch) == norm(cur_title):
            cur_blocks.extend(pblocks)
        else:
            if cur_blocks:
                sections.append((cur_title, cur_blocks))
            cur_title = page_ch
            cur_blocks = list(pblocks)

    if cur_title and cur_blocks:
        sections.append((cur_title, cur_blocks))

    # 合并同名相邻章节
    merged = []
    for t, b in sections:
        if merged and norm(merged[-1][0]) == norm(t):
            merged[-1][1].extend(b)
        else:
            merged.append((t, b))

    saved_idx = 0
    total_words = 0
    for t, blocks in merged:
        saved_idx += 1
        body, im_list = render_md(t, blocks, saved_idx)
        txt_len = len(re.sub(r"<[^>]+>", "", body))
        with open(os.path.join(md_dir, "%04d.md" % saved_idx), "w", encoding="utf-8") as f:
            f.write(body)
        with open(os.path.join(raw_dir, "chap_%04d.json" % saved_idx), "w", encoding="utf-8") as f:
            json.dump({"title": t, "images": im_list, "text_len": txt_len}, f, ensure_ascii=False)
        total_words += txt_len

    save_crawl_state(book_dir, {
        "book_id": book_id,
        "completed": False,
        "last_step": len(page_files),
        "saved_chapter_count": saved_idx,
        "last_title": cur_title or "",
        "total_words": total_words,
    })
    return saved_idx


def download_all_images(raw_dir, img_dir, *, text_completed=None):
    """Prepare referenced images without discarding completed text on failure."""
    from image_assets import download_images
    book_dir = os.path.dirname(os.path.abspath(raw_dir))
    state = get_crawl_state(book_dir)
    if text_completed is None:
        text_completed = bool(state.get("completed") or state.get("text_completed"))
    state.update(text_completed=bool(text_completed), images_completed=False, completed=False)
    if text_completed:
        state['stop_reason'] = '正文已完成，正在检查并补齐图片。'
    save_crawl_state(book_dir, state)
    report = download_images(book_dir, should_stop=stop_requested)
    images_ok = report["failed_count"] == 0
    state.update(text_completed=bool(text_completed), images_completed=images_ok,
                 completed=bool(text_completed and images_ok),
                 image_failure_count=report["failed_count"])
    if text_completed:
        state["stop_reason"] = "" if images_ok else f"正文已完成，但有 {report['failed_count']} 张图片未就绪；请用同一书籍 ID 重试补图。"
    save_crawl_state(book_dir, state)
    return images_ok


def extract_book_id(raw_input):
    """从纯 ID、完整网页链接或带参数的分享链接中智能提取书籍 ID"""
    if not raw_input:
        return ""
    text = str(raw_input).strip()
    m = re.search(r"(?:reader|bookDetail)/([a-zA-Z0-9_-]+)", text)
    if m:
        return m.group(1)
    m_id = re.search(r"^[a-zA-Z0-9_-]{6,36}$", text)
    if m_id:
        return m_id.group(0)
    clean = re.sub(r"^https?://[^/]+/", "", text).split("?")[0].strip("/")
    return clean or text


HOOK = """
(function() {
    window.__wr_chars = [];
    window.__wr_seq = 0;
    var origClear = CanvasRenderingContext2D.prototype.clearRect;
    CanvasRenderingContext2D.prototype.clearRect = function(x, y, w, h) {
        if (w > 100 && h > 100) window.__wr_seq++;
        return origClear.apply(this, arguments);
    };
    var origFill = CanvasRenderingContext2D.prototype.fillText;
    CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
        if (typeof text === 'string' && text.length) {
            var rect = this.canvas.getBoundingClientRect();
            var side = rect.left + rect.width / 2 >= window.innerWidth / 2 ? 1 : 0;
            const point = this.getTransform().transformPoint({x, y});
            const viewportY = rect.top + point.y * rect.height / (this.canvas.height || 1);
            const width = this.measureText(text).width;
            const align = this.textAlign;
            const rightAligned = align === 'right' || (align === 'end' && this.direction !== 'rtl')
                || (align === 'start' && this.direction === 'rtl');
            const textLeft = x - (align === 'center' ? width / 2 : rightAligned ? width : 0);
            window.__wr_chars.push({
                viewport_y: viewportY,
                text_left: textLeft,
                text_right: textLeft + width,
                text_align: align,
                t: text,
                x: Math.round(x * 10) / 10,
                y: Math.round(y * 10) / 10,
                f: String(this.font),
                side: side,
                seq: window.__wr_seq
            });
        }
        return origFill.apply(this, arguments);
    };
    window.__wr_drain = function() {
        var out = window.__wr_chars;
        window.__wr_chars = [];
        return out;
    };
    window.__wr_count = function() { return window.__wr_chars.length; };
})();
"""

IMGS_JS = """
() => {
    const H = window.innerHeight, W = window.innerWidth, out = [];
    document.querySelectorAll('img[class*="wr_readerImage"]').forEach(i => {
        const src = i.src || i.getAttribute('data-src') || '';
        if (!src.includes('res.weread.qq.com/wrepub')) return;
        const r = i.getBoundingClientRect();
        if (r.width > 40 && r.height > 40 && r.bottom > 0 && r.top < H &&
            r.right > 0 && r.left < W &&
            getComputedStyle(i).visibility !== 'hidden' && getComputedStyle(i).display !== 'none')
            out.push({src, top: r.top, bottom: r.bottom, left: r.left, side: r.left + r.width / 2 >= W / 2 ? 1 : 0});
    });
    return out;
}
"""

SENT_END_RE = re.compile(r"[。！？；：…][”」）】》]*$")


async def filter_transparent_images(page, images, cache):
    """Exclude only successfully decoded, completely transparent images."""
    kept = []
    for image in images:
        src = image["src"]
        if src not in cache:
            response = None
            try:
                response = await page.context.request.get(
                    src, headers={"Referer": "https://weread.qq.com/"}, timeout=20000
                )
                if not response.ok:
                    kept.append(image)
                    continue
                import base64
                encoded = base64.b64encode(await response.body()).decode("ascii")
                transparent = await page.evaluate("""async encoded => {
                    const bytes = Uint8Array.from(atob(encoded), c => c.charCodeAt(0));
                    const bitmap = await createImageBitmap(new Blob([bytes]));
                    try {
                        const canvas = document.createElement('canvas');
                        canvas.width = bitmap.width;
                        canvas.height = bitmap.height;
                        const ctx = canvas.getContext('2d');
                        ctx.drawImage(bitmap, 0, 0);
                        const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
                        for (let i = 3; i < pixels.length; i += 4) {
                            if (pixels[i] !== 0) return false;
                        }
                        return true;
                    } finally { bitmap.close(); }
                }""", encoded)
                cache[src] = transparent
                if transparent:
                    print("🖼️ 已跳过全透明占位图片", flush=True)
            except Exception:
                # Network/decoding failures must never discard real illustrations.
                kept.append(image)
                continue
            finally:
                if response is not None:
                    await response.dispose()
        if not cache[src]:
            kept.append(image)
    return kept


def norm(s):
    # The catalog and the reader can use different glyphs for the same ellipsis.
    return re.sub(r"[\s\u200b\ufeff\u3000\-_:：,，、.·]+", "", (s or "").replace("⋯", "…"))


def size_of(f):
    m = re.search(r"([\d.]+)px", f or "")
    return float(m.group(1)) if m else 0.0


def cls_of(f):
    s = size_of(f)
    if s >= 24.5:
        return "title"
    if s >= 21.0:
        return "yw"
    if "bold" in (f or ""):
        return "fang"
    return "js"


def split_pages(chars):
    """按 (seq, side) 以及 y 坐标回跳切分为独立单页"""
    real = []
    for c in chars:
        t = c["t"].replace("\u200b", "").replace("\ufeff", "")
        if not t:
            continue
        if t.startswith("abcdefg"):
            continue
        c = dict(c)
        c["t"] = t
        real.append(c)

    if not real:
        return []

    pages = []
    cur = []
    cur_key = None
    last_y = -1.0

    for c in real:
        key = (c["seq"], c["side"])
        if cur_key is None:
            cur_key = key
            cur = [c]
            last_y = c["y"]
            continue
        if key != cur_key or (len(c["t"]) == 1 and last_y > 250 and c["y"] < last_y - 80):
            if cur:
                pages.append((cur_key[1], cur))
            cur = [c]
            cur_key = key
            last_y = c["y"]
        else:
            cur.append(c)
            if len(c["t"]) == 1:
                last_y = c["y"]
    if cur:
        pages.append((cur_key[1], cur))
    # Canvas repaint order can differ from the reading order of the spread.
    return sorted(pages, key=lambda page: page[0])


def completes_heading_quote(title, continuation):
    return (
        title.count("“") == title.count("”") + 1
        and 1 < len(continuation) <= 8
        and continuation.endswith("”")
        and "“" not in continuation
    )


def heading_line_continues(previous, line):
    gap = line["y"] - previous["y"]
    if 0 < gap < 55:
        return True
    if not 0 < gap <= 1.7 * line["size"]:
        return False
    if abs(previous["x"] - line["x"]) > line["size"] / 2:
        return False

    left, right = previous["text"], line["text"]
    # A closing mark on the next line can complete an unfinished phrase.
    return any(
        left.count(opening) > left.count(closing)
        and right.count(closing) > right.count(opening)
        for opening, closing in (("“", "”"), ("‘", "’"), ("（", "）"), ("(", ")"), ("《", "》"), ("「", "」"))
    )


def mark_right_aligned_lines(lines):
    """Preserve isolated short lines anchored near the body column's right edge."""
    measured = [line for line in lines if line.get("has_bounds")]
    body = [line for line in measured if line["cls"] == "js" and len(line["text"]) >= 12]
    if len(body) < 2:
        return
    left_edge = min(line["left"] for line in body)
    right_edge = max(line["right"] for line in body)
    width = right_edge - left_edge
    if width <= 0:
        return
    full_lines = [line for line in body if line["right"] - line["left"] >= width * 0.7]
    if len(full_lines) < 2:
        return
    for index, line in enumerate(lines):
        if not line.get("has_bounds") or line["cls"] == "title":
            continue
        short = len(line["text"]) <= 24 and line["right"] - line["left"] <= width * 0.4
        anchored = (line["left"] >= left_edge + width * 0.55
                    and abs(right_edge - line["right"]) <= line["size"] * 1.5)
        neighbors = lines[max(0, index - 1):index] + lines[index + 1:index + 2]
        separated = all(
            abs(other.get("y", other["viewport_y"]) - line.get("y", line["viewport_y"])) >= line["size"] * 1.5
            for other in neighbors
        )
        if short and anchored and (separated or line.get("align") in ("right", "end")):
            line["alignment"] = "right"

    # A title + name can exceed the short-line limit. Require an independently
    # recognized date immediately below it instead of widening the prose rule.
    for index, line in enumerate(lines[:-1]):
        date = lines[index + 1]
        if (line.get("cls") != "js" or not line.get("has_bounds")
                or line.get("caption_for") or line.get("alignment")
                or date.get("alignment") != "right" or not date.get("has_bounds")
                or not re.match(r"^(?:\d{4}|[〇零一二三四五六七八九]{4})年", date["text"])):
            continue
        text = line["text"]
        if (len(text) > 32 or re.search(r"[，,。！？!?；;：:]", text)
                or not re.search(r"(?:导师|教授|研究员|博士|院士|校长|主任|作家|作者|编者|记者|编辑)\s*[\u4e00-\u9fff·]{2,8}$", text)):
            continue
        gap = date["viewport_y"] - line["viewport_y"]
        separated_above = (index == 0 or
                           line["viewport_y"] - lines[index - 1]["viewport_y"] >= line["size"] * 2.5)
        if (line.get("side") == date.get("side")
                and abs(line["size"] - date["size"]) < 1
                and line["size"] * 2.5 <= gap <= line["size"] * 4
                and separated_above
                and line["right"] - line["left"] <= width * 0.6
                and line["left"] >= left_edge + width * 0.35
                and abs(line["right"] - right_edge) <= line["size"] * 0.6
                and abs(line["right"] - date["right"]) <= line["size"] * 0.6):
            line["alignment"] = "right"


def page_lines(chars):
    rows = {}
    for c in chars:
        rows.setdefault(round(c["y"] / 3) * 3, []).append(c)
    raw_lines = []
    for yk in sorted(rows):
        row = sorted(rows[yk], key=lambda c: c["x"])
        text = "".join(c["t"] for c in row).strip()
        if not text:
            continue
        f = collections.Counter(c["f"] for c in row).most_common(1)[0][0]
        raw_lines.append({
            "x": row[0]["x"], "y": yk, "text": text,
            "viewport_y": row[0].get("viewport_y", yk),
            "left": min(c.get("text_left", c["x"]) for c in row),
            "right": max(c.get("text_right", c["x"]) for c in row),
            "align": collections.Counter(c.get("text_align", "") for c in row).most_common(1)[0][0],
            "has_bounds": all("text_right" in c for c in row),
            "cls": cls_of(f), "size": round(size_of(f), 1),
        })

    out = []
    for ln in raw_lines:
        if (out and out[-1]["cls"] == "title" and ln["cls"] == "title"
                and out[-1]["size"] == ln["size"]
                and heading_line_continues(out[-1], ln)):
            out[-1]["text"] += wrapped_line_separator(out[-1]["text"], ln["text"]) + ln["text"]
            out[-1]["y"] = ln["y"]
        else:
            out.append(ln)
    mark_right_aligned_lines(out)
    return out


def caption_body_bounds(lines):
    """Infer column bounds only from multiple near-full prose lines."""
    prose = [line for line in lines
             if line.get("has_bounds") and line.get("cls") == "js"
             and not line.get("caption_for") and not line.get("alignment")
             and len(line["text"]) >= 20
             and not re.match(r"^(?:[图表]\s*\d|\d{4}年)", line["text"])
             and line["left"] <= line["size"] * 2
             and line["right"] - line["left"] >= line["size"] * 20]
    if len(prose) < 2:
        return None
    widest = max(prose, key=lambda line: line["right"] - line["left"])
    peers = [line for line in prose
             if abs(line["size"] - widest["size"]) < 1
             and abs(line["left"] - widest["left"]) <= widest["size"]
             and abs(line["right"] - widest["right"]) <= widest["size"]]
    if len(peers) < 2:
        return None
    return min(line["left"] for line in peers), max(line["right"] for line in peers)


def mark_image_captions(content, lines, spread_body_bounds=None):
    measured = [line for line in lines if line.get("has_bounds") and line["cls"] != "title"]
    if not measured:
        return
    left = min(line["left"] for line in measured)
    right = max(line["right"] for line in measured)
    width = right - left
    # A numbered table title immediately above an image belongs to that image.
    for index, (is_image, item) in enumerate(content[:-1]):
        next_is_image, image = content[index + 1]
        if is_image or not next_is_image or not item.get("has_bounds"):
            continue
        if not re.match(r"^(?:表\s*\d+(?:[-－—]\d+)?(?:\s|　)|续表(?:\s|$))", item["text"]):
            continue
        center = (item["left"] + item["right"]) / 2
        gap = image.get("top", float("inf")) - item["viewport_y"]
        if (width > 0 and abs(center - (left + right) / 2) <= item["size"] * 0.6
                and 0 <= gap <= item["size"] * 4):
            item["caption_for"] = image["src"]
            item["caption_position"] = "before"
            item["alignment"] = "center"
    previous_image = None
    for is_image, item in content:
        if is_image:
            previous_image = item
            continue
        if previous_image is None:
            continue
        center = (item.get("left", left) + item.get("right", right)) / 2
        centered = (item.get("has_bounds") and width > 0
                    and abs(center - (left + right) / 2) <= item["size"] * 0.6
                    and item["left"] > left + item["size"]
                    and item["right"] < right - item["size"])
        # An image-only column must not use its own caption as the body width.
        # Borrow measured prose bounds from this spread, but only for a short,
        # caption-like date/number label, never an arbitrary following paragraph.
        if not centered and spread_body_bounds and caption_body_bounds(lines) is None:
            body_left, body_right = spread_body_bounds
            text = item["text"]
            caption_label = re.match(
                r"^(?:图\s*\d+(?:[-－—]\d+)*\s+|\d{4}年(?:[，,、\s春夏秋冬]|\d{1,2}月))", text
            )
            centered = (bool(caption_label) and item.get("has_bounds")
                        and item.get("cls") == "js"
                        and item.get("alignment") != "right"
                        and not re.search(r"[。！？!?；;]", text)
                        and abs(center - (body_left + body_right) / 2) <= item["size"] * 0.6
                        and item["left"] > body_left + item["size"]
                        and item["right"] < body_right - item["size"])
        gap = item["viewport_y"] - previous_image.get("bottom", float("inf"))
        if (centered and item["cls"] != "title" and len(item["text"]) <= 80
                and 0 <= gap <= item["size"] * 3):
            item["caption_for"] = previous_image["src"]
            item["alignment"] = "center"
        previous_image = None


def mark_preserved_lines(lines, normal_gap=None):
    """Keep runs of short, widely spaced lines separate from prose wrapping."""
    measured = [line for line in lines if line.get("has_bounds") and line["cls"] == "js"]
    if not measured:
        return normal_gap
    left = min(line["left"] for line in measured)
    width = max(line["right"] for line in measured) - left
    if width <= 0:
        return normal_gap
    gaps = []
    for previous, line in zip(lines, lines[1:]):
        gap = line["y"] - previous["y"]
        if (previous.get("has_bounds") and previous["cls"] == line["cls"] == "js"
                and previous["size"] == line["size"]
                and previous["right"] - previous["left"] >= width * 0.7
                and line["size"] < gap < line["size"] * 2.5):
            gaps.append(gap)
    if len(gaps) >= 2:
        # Wrapping has the smaller recurring spacing; paragraph gaps are larger.
        normal_gap = min(gaps)
    if normal_gap is None:
        return None

    run = []
    def finish():
        if len(run) >= 3:
            for line in run:
                line["preserve_line"] = True

    for index, line in enumerate(lines):
        short = (line.get("has_bounds") and line["cls"] == "js"
                 and line.get("alignment") not in ("right", "center")
                 and not line.get("caption_for")
                 and 0 < line["right"] - line["left"] <= width * 0.55
                 and abs(line["left"] - left) <= line["size"] * 0.5
                 and not re.match(r"^(?:[—－-]|\d{4}年)", line["text"])
                 and not re.search(r"[：:]", line["text"]))
        # A short last line of an ordinary wrapped paragraph is not a verse.
        if short and index:
            previous = lines[index - 1]
            if 0 < line["y"] - previous["y"] <= normal_gap * 1.2:
                short = False
        if short and run:
            gap = line["y"] - run[-1]["y"]
            same_spacing = (len(run) < 2 or
                            abs(gap - (run[-1]["y"] - run[-2]["y"])) <= line["size"] * 0.35)
            if not (run[-1]["size"] == line["size"]
                    and normal_gap * 1.3 <= gap <= normal_gap * 2.1 and same_spacing):
                finish()
                run = []
        if short:
            run.append(line)
        else:
            finish()
            run = []
    finish()
    return normal_gap


def mark_isolated_short_lines(lines, normal_gap, starts_after_heading=False):
    """Preserve isolated short lines only immediately after a heading."""
    if normal_gap is None:
        return
    measured = [line for line in lines if line.get("has_bounds") and line.get("cls") == "js"]
    if len(measured) < 3:
        return
    left = min(line["left"] for line in measured)
    width = max(line["right"] for line in measured) - left
    for index, line in enumerate(lines[:-1]):
        following = lines[index + 1]
        after_heading = (starts_after_heading if index == 0
                         else lines[index - 1].get("cls") == "title")
        if (not after_heading or not line.get("has_bounds") or line.get("cls") != "js"
                or line.get("alignment") or line.get("caption_for")
                or line.get("preserve_line") or SENT_END_RE.search(line["text"])
                or not following.get("has_bounds") or following.get("cls") != "js"
                or following.get("alignment") or following.get("caption_for")):
            continue
        size = line["size"]
        y = line.get("y", line["viewport_y"])
        next_y = following.get("y", following["viewport_y"])
        line_width = line["right"] - line["left"]
        next_width = following["right"] - following["left"]
        separated_above = (index == 0 or
                           y - lines[index - 1].get("y", lines[index - 1]["viewport_y"]) >= normal_gap * 1.35)
        if (width > 0 and size < normal_gap <= size * 2.5
                and 0 < line_width <= width * 0.4
                and line_width <= next_width * 0.5
                and next_width >= width * 0.65
                and abs(line["left"] - left) <= size * 0.5
                and abs(following["left"] - left) <= size * 2.5
                and abs(size - following["size"]) < 1
                and line.get("side") == following.get("side")
                and normal_gap * 1.35 <= next_y - y <= normal_gap * 2.2
                and separated_above):
            line["preserve_line"] = True


def copyright_layout(lines):
    """Require measured text bounds before interpreting alignment."""
    rows = [line for line in lines if line.get("has_bounds") and len(line["text"]) >= 4]
    if len(rows) < 3:
        return None
    tolerance = max(line["size"] for line in rows) * 0.6
    centers = [(line["left"] + line["right"]) / 2 for line in rows]
    starts = [line["left"] for line in rows]
    if (all(line["align"] == "center" for line in rows)
            or (max(centers) - min(centers) <= tolerance
                and max(starts) - min(starts) > tolerance * 2)):
        return "center"
    # Paragraphs may indent their first line. Look for repeated left edges
    # with varying line lengths, including short lines at paragraph ends.
    aligned = max(sum(abs(x - other) <= tolerance for other in starts) for x in starts)
    widths = [line["right"] - line["left"] for line in rows]
    if aligned >= 3 and max(widths) - min(widths) > tolerance * 2:
        return "left"
    return None


def copyright_body_line(lines, centered_copyright):
    """Find an aligned body after a measured, centered copyright prefix."""
    for index in range(len(lines)):
        prefix = lines[:index]
        following = lines[index:index + 6]
        if not (centered_copyright or copyright_layout(prefix) == "center"):
            continue
        if len(following) < 3 or copyright_layout(following) != "left":
            continue
        first_rows = following[:3]
        if not all(row.get("has_bounds") for row in first_rows):
            continue
        tolerance = max(row["size"] for row in first_rows) * 0.6
        starts = [row["left"] for row in first_rows]
        if max(starts) - min(starts) <= tolerance:
            return lines[index]
    return None



def semantic_front_matter_line(lines, previous_blocks, next_title):
    """Fallback for Canvas text without measurable bounds, not ordinary prose.

    Require a named front-matter catalog slot, copyright metadata, its closing
    declaration, and a quotation/dedication start or short signed lead. Legal notes
    after the declaration remain copyright content.
    """
    if not re.match(r"^(?:文前|题记|献词|献辞|献给|卷首语|引言)(?:$|[\s：:])", next_title):
        return None
    preceding = [block.get("text", "") for block in previous_blocks
                 if block.get("type") == "line"]
    metadata = sum(bool(re.match(r"^(?:书名|作者|出版时间|出品时间|出版社|ISBN)[：:]", text))
                   for text in preceding)
    ended = any(re.search(r"版权所有.{0,6}侵权必究", text) for text in preceding)
    legal_note = re.compile(r"^(?:特别说明|版权说明|法律声明|声明|注[：:]|本书|未经|保留|所有|(?:图片|照片|图像)版权)")
    signed_lead = re.compile(r"^(?:文|撰文|采写|记者|作者|图|摄影)\s*[|｜/／：:]\s*[^。！？!?]{2,30}$")
    for index, line in enumerate(lines):
        text = line.get("text", "").strip()
        if re.match(r"^(?:书名|作者|出版时间|出品时间|出版社|ISBN)[：:]", text):
            metadata += 1
        if re.search(r"版权所有.{0,6}侵权必究", text):
            ended = True
            continue
        if not ended or metadata < 2:
            continue
        if legal_note.match(text):
            # Legal notes may themselves contain quotations. Don't infer an end
            # from a quote later inside that paragraph.
            return None
        if text.startswith(("“", "「", "『", '"', "献给", "谨以", "谨将")):
            return line
        # A short invitation to read the book can be an unsigned epigraph.
        # Restrict this to the immediately expected 文前 slot after a complete
        # copyright block; arbitrary unsigned prose is still not a boundary.
        if (next_title.strip() == "文前" and 10 <= len(text) <= 100
                and re.fullmatch(r"(?:翻开|打开|读完)这本书[，,:：].+[。！？!?]", text)):
            return line
        if next_title.strip() in ("引言", "文前", "题记", "卷首语"):
            # Some books omit opening quotation marks and show only a short
            # epigraph/lead followed by an attribution or explicit byline.
            quote_lines = []
            for following in lines[index:index + 5]:
                following_text = following.get("text", "").strip()
                if (re.match(r"^[—－-]{2}\s*[^。！？!?]{2,30}$", following_text)
                        or signed_lead.fullmatch(following_text)):
                    if (quote_lines and sum(map(len, quote_lines)) <= 180
                            and all(not legal_note.match(quote_line) for quote_line in quote_lines)):
                        return line
                    break
                if following.get("cls") == "title" or not following_text:
                    break
                quote_lines.append(following_text)
    return None


def untitled_front_boundary(lines, images, centered_copyright):
    if not centered_copyright or copyright_layout(lines) != "left" or not images:
        return None
    first_y = min(line["viewport_y"] for line in lines)
    preceding = [image["top"] for image in images if image["top"] < first_y]
    return min(preceding) if preceding else None


def image_only_front_starts(content, copyright_blocks, next_title):
    """Recognize an illustrated front page after the copyright closing line."""
    if next_title not in {"文前", "插图", "文前插图"} or not content:
        return False
    if any(not is_image for is_image, _ in content):
        return False
    first = content[0][1]
    if first.get("bottom", 0) - first.get("top", 0) < 300:
        return False
    if not copyright_blocks or copyright_blocks[-1].get("type") != "line":
        return False
    closing = copyright_blocks[-1].get("text", "")
    if not re.search(r"版权所有.{0,6}侵权必究", closing):
        return False
    return sum(
        block.get("type") == "line"
        and bool(re.match(r"^(?:书名|作者|出版时间|出品时间|出版社|ISBN)[：:]", block.get("text", "")))
        for block in copyright_blocks
    ) >= 2


def combine_catalog_heading_lines(lines, catalog, index):
    """Join adjacent title rows only when the result equals this/next TOC title.

    No fixed three-row limit, no body-text joins, and no fuzzy/substring match.
    Preserve the first row's geometry for its position within the spread.
    """
    candidates = catalog[max(0, index):index + 2]
    result = []
    at = 0
    while at < len(lines):
        first = lines[at]
        matched = None
        if first.get("cls") == "title":
            text = ""
            for end in range(at, len(lines)):
                line = lines[end]
                if line.get("cls") != "title":
                    break
                text += line["text"]
                possible = [title for title in candidates if norm(title).startswith(norm(text))]
                if not possible:
                    break
                exact = [title for title in possible if norm(title) == norm(text)]
                if exact:
                    matched = (end + 1, exact[0])
                    break
        if matched:
            end, title = matched
            result.append(dict(first, text=title))
            at = end
        else:
            result.append(first)
            at += 1
    return result


def ordered_page_content(lines, images):
    items = [(line["viewport_y"], False, line) for line in lines]
    items.extend((image["top"], True, image) for image in images)
    return [(is_image, item) for _, is_image, item in sorted(items, key=lambda item: item[0])]


def match_catalog_title(text, catalog, seen_titles):
    """
    基于官方目录精确反推章节标题（最高优先级）：
    对比正文行是否命中尚未出现过的目录条目，支持标题与段首相连时的自动剥离。
    返回: (匹配到的标题, 剥离标题后剩余的正文内容) 或 (None, text)
    """
    clean_text = norm(text)
    if not clean_text or len(clean_text) < 2:
        return None, text

    for cat in catalog:
        if cat in seen_titles:
            continue
        clean_cat = norm(cat)
        if not clean_cat or len(clean_cat) < 2:
            continue

        # 1. 独立一行完全匹配目录标题
        if clean_text == clean_cat:
            return cat, ""

        # 2. 标题在行首，且整行长度很短（<= 目录长度 + 4 个字）
        if clean_text.startswith(clean_cat) and len(clean_text) <= len(clean_cat) + 4:
            return cat, ""

        # 3. 标题与首段正文粘连（例如：'第2章 般若品第二次日，韦使君请益...'）
        if clean_text.startswith(clean_cat) and len(clean_cat) >= 3:
            # 找到原文本中标题结束的位置
            # 用原字符逐个匹配
            c_idx = 0
            t_idx = 0
            while c_idx < len(cat) and t_idx < len(text):
                if norm(text[t_idx]) == norm(cat[c_idx]):
                    c_idx += 1
                t_idx += 1
            if c_idx >= len(cat) * 0.8:
                remainder = text[t_idx:].lstrip("：:、.· 　")
                return cat, remainder

    return None, text


def wrapped_line_separator(left, right):
    """Restore a word separator at an English line wrap."""
    left = left.rstrip("*")
    right = right.lstrip("*")
    if re.search(r"[A-Za-z0-9][,.!?;:)]?$", left) and re.match(r"[A-Za-z0-9]", right):
        return " "
    return ""


def repair_copyright_linebreaks(markdown):
    """Join wrapped authorization notices without merging copyright fields."""
    paragraphs = markdown.rstrip("\n").split("\n\n")
    repaired = []
    index = 0
    while index < len(paragraphs):
        current = paragraphs[index]
        if current.startswith("本书由"):
            joined = current
            end = index
            while not re.fullmatch(r"本书由.+授权微信读书进行制作与发行[。.]?", joined):
                if end + 1 >= len(paragraphs):
                    break
                following = paragraphs[end + 1]
                # Preserve metadata fields, HTML formatting and structural boundaries.
                if not following or re.search(r"[\n<>：:]", following) or following.startswith(("#", "![", "版权所有")):
                    break
                joined += following
                end += 1
            if re.fullmatch(r"本书由.+授权微信读书进行制作与发行[。.]?", joined):
                current = joined
                index = end
        repaired.append(current)
        index += 1
    return "\n\n".join(repaired) + "\n"


NUMBERED_CAPTION_RE = re.compile(r"^[图表]\s*\d+(?:[-－—]\d+)*(?:[A-Za-z])?\s+\S")
CAPTION_SOURCE_RE = re.compile(r"^(?:图片来源|数据来源|图像来源|资料来源|来源|出处|出自)\s*[:：]")


def caption_line_continues(previous, following):
    """Require measured, closely spaced centered lines for wrapped captions."""
    if following.get("type") != "line" or following.get("cls") == "title":
        return False
    if re.match(r"^(?:[图表]\s*\d|注[:：])", following["text"]) or CAPTION_SOURCE_RE.match(following["text"]):
        return False
    a, b = previous.get("layout", {}), following.get("layout", {})
    keys = ("left", "right", "viewport_y", "size")
    if not all(key in a and key in b for key in keys):
        return False
    size = a["size"]
    return (previous.get("side") == following.get("side")
            and abs(size - b["size"]) < 1
            and 0 < b["viewport_y"] - a["viewport_y"] <= size * 2.2
            and abs((a["left"] + a["right"] - b["left"] - b["right"]) / 2) <= size * 0.6)


def prepare_unnumbered_caption_blocks(blocks):
    """Use chapter-level layout evidence for unnumbered opening photo captions.

    Missing images do not justify binding their captions to another photograph.
    Stop the media run at ordinary prose rather than classifying all centered text.
    """
    result = [dict(block) for block in blocks]
    if not any(block.get("type") == "img" for block in result):
        return result
    lines = [dict(block, **block.get("layout", {}), has_bounds=True)
             for block in result if block.get("type") == "line"
             and all(key in block.get("layout", {}) for key in
                     ("left", "right", "viewport_y", "size"))]
    bounds = caption_body_bounds(lines)
    if bounds is None:
        return result
    left, right = bounds
    media_run = True
    for index, block in enumerate(result):
        if block.get("type") == "img":
            media_run = True
            continue
        if block.get("caption_for"):
            continue
        layout = block.get("layout", {})
        text = block.get("text", "")
        previous = result[index - 1] if index else {}
        size = layout.get("size", 0)
        centered = (all(key in layout for key in ("left", "right", "viewport_y", "size"))
                    and abs((layout["left"] + layout["right"] - left - right) / 2) <= size * 0.6
                    and layout["left"] > left + size
                    and layout["right"] < right - size)
        label = (block.get("cls") == "js" and 1 <= len(text) <= 80
                 and not block.get("alignment") and not block.get("preserve_line")
                 and not re.search(r"[。；;：:]", text)
                 and not re.match(r"^(?:\d{4}年|注[:：]|版权|书名|作者)", text))
        if not (media_run and centered and label):
            media_run = False
            continue
        if previous.get("type") == "img":
            gap = layout["viewport_y"] - previous.get("layout", {}).get("bottom", float("inf"))
            if 0 <= gap <= size * 3:
                block.update(caption_for=previous["src"], caption_position="after", alignment="center")
            else:
                media_run = False
        else:
            prev_layout = previous.get("layout", {})
            following = result[index + 1] if index + 1 < len(result) else {}
            photo_neighbor = (previous.get("caption_for") or previous.get("caption_standalone")
                              or following.get("type") == "img")
            separated = (not previous or previous.get("side") != block.get("side")
                         or layout["viewport_y"] - prev_layout.get("viewport_y", float("inf")) >= size * 2.5)
            if separated and photo_neighbor:
                block.update(caption_standalone=True, alignment="center")
            else:
                media_run = False
    return result


def prepare_caption_blocks(blocks):
    """Recover caption boundaries before paragraph merging; leave raw blocks intact."""
    blocks = prepare_unnumbered_caption_blocks(blocks)
    out = []
    index = 0
    while index < len(blocks):
        block = blocks[index]
        if (block.get("type") != "line" or block.get("cls") == "title"
                or not NUMBERED_CAPTION_RE.match(block["text"])):
            out.append(dict(block))
            index += 1
            continue
        end = index
        text = block["text"]
        while end + 1 < len(blocks) and caption_line_continues(blocks[end], blocks[end + 1]):
            text += wrapped_line_separator(text, blocks[end + 1]["text"]) + blocks[end + 1]["text"]
            end += 1
        previous = blocks[index - 1] if index else {}
        following = blocks[end + 1] if end + 1 < len(blocks) else {}
        before = text.startswith("表") and following.get("type") == "img"
        after = text.startswith("图") and previous.get("type") == "img"
        if not before and not after:
            out.append(dict(block))
            index += 1
            continue
        caption = dict(block)
        caption.update(text=text, caption_for=(following if before else previous)["src"],
                       caption_position="before" if before else "after", alignment="center",
                       preserve_line=False)
        out.append(caption)
        index = end + 1
    # Sources belong to the preceding caption/image, never to surrounding prose.
    result = []
    index = 0
    while index < len(out):
        block = out[index]
        if (block.get("type") == "line" and CAPTION_SOURCE_RE.match(block["text"])
                and result and (result[-1].get("caption_for") or result[-1].get("type") == "img")):
            source = block["text"]
            end = index
            while end + 1 < len(out) and caption_line_continues(out[end], out[end + 1]):
                source += wrapped_line_separator(source, out[end + 1]["text"]) + out[end + 1]["text"]
                end += 1
            if result[-1].get("caption_for") and result[-1].get("caption_position") != "before":
                existing = result[-1].get("caption_source", "")
                result[-1]["caption_source"] = existing + (" " if existing else "") + source
            else:
                image_src = result[-1].get("src", result[-1].get("caption_for"))
                result.append(dict(block, text=source, caption_for=image_src,
                                   caption_position="after", preserve_line=False))
            index = end + 1
            continue
        result.append(block)
        index += 1
    return result


def review_preserved_dialogue(blocks):
    """Conservatively reclassify verse-like dialogue while keeping paragraphs."""
    result = [dict(block) for block in blocks]
    quoted_sentence = re.compile(r'^(?:“[^”]+[。！？!?]”|「[^」]+[。！？!?]」|"[^"\n]+[.!?。！？]")$')
    poetry_cue = re.compile(r"一首|这首|那首|首诗|诗句|诗歌|诗曰|词曰|唱道|唱起|吟道|吟诵|朗诵|歌曰|歌词|唱词")
    speech_cue = re.compile(r"[\u4e00-\u9fff]{1,10}(?:说道|问道|答道|喊道|叫道|暗笑|嘀咕|嘟囔|说|问|回答)[：:，,。]|[”」][，,。]?[\u4e00-\u9fff]{1,8}(?:说|问|答)")
    index = 0
    while index < len(result):
        end = index
        while (end < len(result) and result[end].get("type") == "line"
               and result[end].get("preserve_line")
               and not result[end].get("caption_for")
               and not result[end].get("alignment")
               and quoted_sentence.fullmatch(result[end]["text"].strip())):
            end += 1
        if end - index >= 3:
            nearby = result[max(0, index - 3):index] + result[end:end + 3]
            context = "".join(block.get("text", "") for block in nearby if block.get("type") == "line")
            utterances = [block["text"] for block in result[index:end]]
            interactive = (any(re.search(r"[你您咱俺]|我们", text) for text in utterances)
                           and any(re.search(r"[？?]|[噢哦嗯哎喂噫]|是的|不是|怎么|什么", text) for text in utterances))
            if interactive and speech_cue.search(context) and not poetry_cue.search(context):
                for block in result[index:end]:
                    block["preserve_line"] = False
                    block["dialogue"] = True
        index = max(index + 1, end)
    return result


def render_md(title, blocks, ch_idx):
    out = ["# %s\n" % title]
    buf, buf_cls = [], None

    def flush():
        nonlocal buf, buf_cls
        if not buf:
            buf_cls = None
            return
        if title.strip() == "版权信息":
            for line in buf:
                out.extend((line, ""))
        elif buf_cls == "js":
            merged = []
            for line in buf:
                if merged and merged[-1] and not SENT_END_RE.search(merged[-1]):
                    merged[-1] += wrapped_line_separator(merged[-1], line) + line
                else:
                    merged.append(line)
            for m in merged:
                if m.strip():
                    out.append(m.strip())
                    out.append("")
        elif buf_cls == "yw":
            joined = buf[0]
            for line in buf[1:]:
                joined += wrapped_line_separator(joined, line) + line
            out.append('<p class="yw">%s</p>' % joined.strip())
            out.append("")
        elif buf_cls == "fang":
            for line in buf:
                if line.strip():
                    out.append('<p class="fang">%s</p>' % line.strip())
                    out.append("")
        buf, buf_cls = [], None

    imgs = []
    for b in review_preserved_dialogue(prepare_caption_blocks(blocks)):
        if b["type"] == "img":
            flush()
            ext = "jpg"
            m = re.search(r"\.(jpg|jpeg|png|gif|webp)", b["src"].lower())
            if m:
                ext = m.group(1).replace("jpeg", "jpg")
            digest = hashlib.sha256(b["src"].encode("utf-8")).hexdigest()
            name = f"img_{digest}.{ext}"
            out.append("![图](images/%s)\n" % name)
            imgs.append({"src": b["src"], "name": name})
            continue
        if b.get("caption_standalone"):
            flush()
            out.extend(('<p class="caption-standalone">%s</p>' % escape(b["text"]), ""))
            continue
        if b.get("dialogue"):
            flush()
            out.extend(('<p class="dialogue">%s</p>' % escape(b["text"]), ""))
            continue
        if b.get("preserve_line"):
            flush()
            out.extend(('<p class="preserve-line">%s</p>' % escape(b["text"]), ""))
            continue
        if b.get("caption_for"):
            flush()
            caption_class = "caption-top" if b.get("caption_position") == "before" else "caption"
            caption_text = escape(b["text"])
            if b.get("caption_source"):
                caption_text += "<br/>" + escape(b["caption_source"])
            out.extend(('<p class="%s">%s</p>' % (caption_class, caption_text), ""))
            continue
        if b.get("alignment") == "right":
            flush()
            out.extend(('<p class="right">%s</p>' % escape(b["text"]), ""))
            continue
        if b["cls"] != buf_cls:
            flush()
            buf_cls = b["cls"]
        buf.append(b["text"])
    flush()
    markdown = "\n".join(out).rstrip() + "\n"
    if title.strip() == "版权信息":
        markdown = repair_copyright_linebreaks(markdown)
    return markdown, imgs


async def wait_stable_chars(page, timeout=6.0):
    t0 = time.time()
    last_n = 0
    stable_ticks = 0
    while time.time() - t0 < timeout:
        try:
            n = await page.evaluate("() => window.__wr_count()")
        except Exception:
            n = 0
        if n > 0:
            if n == last_n:
                stable_ticks += 1
                if stable_ticks >= 2:
                    return n
            else:
                last_n = n
                stable_ticks = 0
        await asyncio.sleep(0.18)
    return last_n


async def check_cookies_login(ctx):
    """基于真实鉴权凭证检查登录态，彻底避免访客目录误判"""
    try:
        cookies = await ctx.cookies()
        names = {c["name"] for c in cookies}
        return "wr_vid" in names and ("wr_skey" in names or "wr_rt" in names)
    except Exception:
        return False


async def launch_browser_context(p, user_data_dir, headless=False):
    """自动检测可用浏览器：优先系统自带 Edge/Chrome，免下载 200MB 浏览器"""
    custom_ch = os.environ.get("PLAYWRIGHT_CHANNEL")
    candidates = []
    if custom_ch:
        candidates.append({"name": f"自定义 {custom_ch}", "channel": custom_ch})
    candidates.extend([
        {"name": "系统 Microsoft Edge", "channel": "msedge"},
        {"name": "系统 Google Chrome", "channel": "chrome"},
        {"name": "Playwright Chromium", "channel": None},
    ])
    last_err = None
    for c in candidates:
        try:
            kwargs = {
                "headless": headless,
                "viewport": {"width": 1600, "height": 900},
                "args": ["--disable-blink-features=AutomationControlled"]
            }
            if c["channel"]:
                kwargs["channel"] = c["channel"]
            ctx = await p.chromium.launch_persistent_context(user_data_dir, **kwargs)
            return ctx
        except Exception as e:
            last_err = e
            err_msg = str(e)
            if "ProcessSingleton" in err_msg or "Lock file" in err_msg:
                raise RuntimeError("检测到浏览器配置目录被占用！请先关闭其他正在运行的微信读书导出窗口或浏览器后台进程后重试。")
            continue
    raise RuntimeError(f"未能启动浏览器 ({last_err})。请安装 Google Chrome 或 Microsoft Edge，或执行: playwright install chromium")


def conflicting_metadata(book_meta, output_dir):
    """Identify cover or introduction already associated with another cached title."""
    for name in os.listdir(output_dir):
        path = os.path.join(output_dir, name, "meta.json")
        try:
            with open(path, encoding="utf-8") as f:
                cached = json.load(f)
        except (OSError, ValueError):
            continue
        if not cached.get("title") or norm(cached["title"]) == norm(book_meta["title"]):
            continue
        if any(book_meta.get(key) and book_meta[key] == cached.get(key) for key in ("cover", "intro")):
            return cached["title"]
    return ""


async def read_front_page_metadata(page, title):
    """Read the visible title spread before the crawler navigates to the body."""
    if not title:
        return {}
    try:
        await open_reader_catalog(page, timeout=5000)
        entry = page.locator(".readerCatalog_list_item").filter(has_text=re.compile(r"^\s*扉页(?:\s*当前读到.*)?\s*$"))
        if await entry.count() != 1:
            await close_reader_catalog(page)
            return {}
        await entry.click(timeout=5000)
        result = await page.wait_for_function("""title => {
            const visible = el => {
                const r = el.getBoundingClientRect();
                return r.width && r.height && r.bottom > 0 && r.top < innerHeight
                    && getComputedStyle(el).visibility === 'visible';
            };
            const midpoint = innerWidth / 2;
            const heading = [...document.querySelectorAll('h1,h2,h3,p,div,span')].find(el =>
                !el.children.length && el.textContent.trim() === title && visible(el)
                && el.getBoundingClientRect().right < midpoint
                && el.getBoundingClientRect().top > 80);
            if (!heading) return null;
            const h = heading.getBoundingClientRect();
            const cover = [...document.images].find(img => {
                const r = img.getBoundingClientRect();
                return visible(img) && r.width >= 70 && r.height > r.width
                    && r.bottom <= h.top && r.left <= (h.left + h.right) / 2
                    && r.right >= (h.left + h.right) / 2 && img.complete && img.naturalWidth;
            });
            const candidates = [...document.querySelectorAll('p,div,section')].filter(el => {
                const r = el.getBoundingClientRect();
                const text = (el.innerText || '').trim();
                return r.left >= midpoint && r.width >= 150 && visible(el)
                    && text.length >= 50 && /[。！？]/.test(text)
                    && !el.querySelector('button,a,canvas,img');
            });
            const intro = candidates.find(el => !candidates.some(other => other.contains(el) && other !== el));
            return cover && intro ? {
                cover: cover.currentSrc || cover.src,
                intro: intro.innerText.trim(),
            } : null;
        }""", arg=title, timeout=7000)
        return await result.json_value()
    except PlaywrightTimeoutError:
        return {}
    finally:
        try:
            if await page.locator(".readerCatalog_list_item").first.is_visible():
                await close_reader_catalog(page)
            await clear_reader_mask(page)
        except PlaywrightTimeoutError:
            # The mandatory TOC read below retries and reports a clear failure.
            print("⚠️ 扉页读取后网页遮罩尚未关闭，将在读取目录前重试。", flush=True)


def advance_catalog(catalog, index, text, style, previous_title=""):
    """Advance one entry in reading order, including repeated labels."""
    next_index = index + 1
    if next_index >= len(catalog):
        return index
    key = norm(text)
    if style == "title" and norm(previous_title + text) == norm(catalog[next_index]):
        return next_index
    if key == norm(catalog[next_index]) and (style == "title" or len(key) >= 2):
        return next_index
    return index


class ReaderIdentityError(RuntimeError):
    pass


def reader_book_key(reader_id):
    """Ignore the k+23-hex location suffix in full WeRead reader links."""
    return re.sub(r"k[0-9a-fA-F]{23}$", "", reader_id)


def reader_identity_problem(identity, book_id, expected=None):
    """Check the reader URL and compare internal IDs only with the initial snapshot.

    WeRead's internal numeric bookId is not the encoded ID in the reader URL.
    """
    url = urlsplit(identity.get("url", ""))
    match = re.fullmatch(r"/web/reader/([^/]+)/?", url.path)
    if (url.hostname != "weread.qq.com" or not match
            or reader_book_key(match[1]) != reader_book_key(book_id)):
        return f"阅读页已离开目标书籍，当前地址：{identity.get('url', '')}"
    for key, label in (("book_id", "内部书籍 ID"), ("title", "书名")):
        previous = (expected or {}).get(key)
        if previous and identity.get(key) != previous:
            return f"{label}发生变化或暂时无法确认：{previous} → {identity.get(key) or '未知'}"
    return ""


async def ensure_reader_identity(page, book_id, expected=None):
    try:
        identity = await page.evaluate("""() => {
            const info = window.__INITIAL_STATE__?.reader?.bookInfo || {};
            return {url: location.href, book_id: String(info.bookId || ''), title: info.title || ''};
        }""")
    except Exception as exc:
        raise ReaderIdentityError("无法核对阅读页书籍身份，停止采集当前批次") from exc
    problem = reader_identity_problem(identity, book_id, expected)
    if problem:
        raise ReaderIdentityError(problem)
    return identity


async def turn_reader_page(page):
    # Focus the body via the keyboard API; never click links embedded in the text.
    await page.locator("body").press("ArrowRight")


async def main(book_id_or_url, force=False, metadata_only=False):
    book_id = extract_book_id(book_id_or_url)
    if not book_id:
        print("❌ 错误: 未能解析出有效的微信读书书籍 ID 或链接")
        return False

    book_dir = os.path.join(BASE, "output", book_id + "_v2")
    md_dir = os.path.join(book_dir, "chapters")
    raw_dir = os.path.join(book_dir, "raw")
    img_dir = os.path.join(book_dir, "images")

    os.makedirs(md_dir, exist_ok=True)
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(img_dir, exist_ok=True)
    os.makedirs(USER_DATA_DIR, exist_ok=True)

    state = get_crawl_state(book_dir)
    existing_mds = sorted([f for f in os.listdir(md_dir) if f.endswith(".md")])
    raw_pages = sorted([f for f in os.listdir(raw_dir) if f.startswith("page_") and f.endswith(".json")])

    # 1. 自愈检查：若存在 raw 页面落盘但 chapters 为空，自动重构
    if not existing_mds and raw_pages:
        print(f"🔄 检测到存在历史逐页落盘数据 ({len(raw_pages)} 页)，正在恢复章节数据...")
        rebuild_chapters_from_raw(book_id)
        existing_mds = sorted([f for f in os.listdir(md_dir) if f.endswith(".md")])
        state = get_crawl_state(book_dir)

    cached_catalog_path = os.path.join(book_dir, "_catalog.json")
    if (state.get("completed") or state.get("text_completed")) and os.path.exists(cached_catalog_path):
        with open(cached_catalog_path, encoding="utf-8") as f:
            cached_catalog = json.load(f)
        cached_titles = []
        for name in existing_mds:
            with open(os.path.join(md_dir, name), encoding="utf-8") as f:
                first_line = f.readline().strip()
            cached_titles.append(first_line.lstrip("# "))
        missing = missing_catalog_entries(cached_catalog, cached_titles)
        if not missing:
            emit_catalog_progress(cached_catalog, cached_titles)
        if missing:
            state["completed"] = False
            state["text_completed"] = False
            print("⚠️ 已完成缓存的目录校验发现缺章，不能直接导出：" +
                  "、".join(cached_catalog[i] for i in missing[:5]))

    # 2. 全书已完成抓取且未指定 --force 时，直接复用已有数据
    if (state.get("completed") or state.get("text_completed")) and existing_mds and not force and not metadata_only:
        print(f"📖 检测到书籍《{book_id}》此前已完成正文抓取（共 {len(existing_mds)} 章）。")
        print("⏩ 自动跳过重复正文抓取，先检查并补齐配图，再进入 PDF 导出流程。")
        print("💡 如需强制重新完整抓取，可在命令行传入 --force 参数。\n")
        return download_all_images(raw_dir, img_dir, text_completed=True)

    print(f"📖 目标书籍 ID: {book_id}")

    async with async_playwright() as p:
        ctx = await launch_browser_context(p, USER_DATA_DIR, headless=False)
        page = await ctx.new_page()
        if not metadata_only:
            await page.add_init_script(HOOK)

        target_url = f"https://weread.qq.com/web/reader/{book_id}"
        print(f"🌐 正在打开书籍阅读页: {target_url} ...", flush=True)
        await page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(3)

        # 登录判定：严格使用 Cookie 凭证
        if not await check_cookies_login(ctx):
            print("\n" + "="*55)
            print("👉 检测到未登录或登录已过期，请在浏览器中使用【微信扫码】（限时 300 秒）...")
            print("="*55 + "\n", flush=True)
            for sec in range(1, 151):
                await asyncio.sleep(2)
                if await check_cookies_login(ctx):
                    print("✅ 登录成功，继续执行抓取...", flush=True)
                    await page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
                    break
            else:
                print("❌ 扫码登录超时（300秒），导出终止。请重新运行并在弹出的窗口中扫码！", flush=True)
                await ctx.close()
                return False

        try:
            expected_reader = await ensure_reader_identity(page, book_id)
        except ReaderIdentityError as exc:
            print(f"⚠️ {exc}", flush=True)
            await ctx.close()
            return False

        # 抓取完整的书籍元数据与原版高清封面
        book_meta = await page.evaluate("""() => {
            let info = (window.__INITIAL_STATE__ && window.__INITIAL_STATE__.reader && window.__INITIAL_STATE__.reader.bookInfo) || {};
            const ogTitle = document.querySelector('meta[property="og:title"]')?.content?.trim();
            const ogCover = ogTitle && ogTitle === info.title?.trim()
                ? document.querySelector('meta[property="og:image"]')?.content : '';
            return {
                title: info.title || document.title.replace(' - 微信读书', '').trim(),
                author: info.author || '',
                cover: ogCover || info.cover || '',
                intro: info.intro || '',
                publisher: info.publisher || ''
            };
        }""")
        # 确保处于双栏水平翻页模式
        if await page.locator("button.readerControls_item.isNormalReader").count() > 0:
            print("🔄 切换至双栏翻页模式...", flush=True)
            await page.click("button.readerControls_item.isNormalReader")
            await asyncio.sleep(3)

        front_page = await read_front_page_metadata(page, book_meta["title"])
        if front_page:
            book_meta.update(front_page)
            print("📖 已读取扉页显示的封面和简介。", flush=True)
        else:
            print("⚠️ 未能从扉页确认封面和简介，继续校验网页元数据。", flush=True)

        book_meta["book_id"] = book_id
        conflict = conflicting_metadata(book_meta, os.path.join(BASE, "output"))
        if conflict:
            print(f"⚠️ 封面或简介与另一册书《{conflict}》相同，本次省略这两项。", flush=True)
            book_meta.update(cover="", intro="")

        print(f"📚 书名: {book_meta.get('title')}")
        if book_meta.get("author"):
            print(f"✍️ 作者: {book_meta.get('author')}")

        cover_url = book_meta.get("cover")
        cover_saved = False
        if cover_url and not conflict:
            try:
                saved = await asyncio.to_thread(save_best_cover, cover_url, os.path.join(book_dir, "cover.jpg"))
                if saved:
                    book_meta["cover"], (width, height) = saved
                    cover_saved = True
                    print(f"🖼️ 封面已下载（{width} × {height}）")
            except OSError as exc:
                print(f"⚠️ 封面保存失败: {exc}")

        book_meta["cover_available"] = cover_saved
        meta_file = os.path.join(book_dir, "meta.json")
        with open(meta_file + ".tmp", "w", encoding="utf-8") as f:
            json.dump(book_meta, f, ensure_ascii=False, indent=2)
        os.replace(meta_file + ".tmp", meta_file)

        if metadata_only:
            await ctx.close()
            if not cover_saved or not book_meta.get("intro"):
                print("⚠️ 刷新未取得完整封面和简介。")
                return False
            print("✅ 封面和简介已刷新，可以重新导出。")
            return True

        # 读取完整目录列表
        try:
            await open_reader_catalog(page)
        except PlaywrightTimeoutError:
            print("⚠️ 目录未能打开：网页弹窗或遮罩未关闭，请查看阅读窗口后重试；本地进度未覆盖。", flush=True)
            await ctx.close()
            return False
        await asyncio.sleep(1.5)
        items = page.locator(".readerCatalog_list_item")
        n = await items.count()
        catalog = await catalog_row_titles(items)
        if not catalog or any(not title for title in catalog):
            print("⚠️ 网页目录标题节点不完整，已停止，未覆盖本地目录。", flush=True)
            await ctx.close()
            return False
        with open(os.path.join(book_dir, "_catalog.json"), "w", encoding="utf-8") as f:
            json.dump(catalog, f, ensure_ascii=False, indent=2)
        print(f"📑 目录共 {n} 项: {catalog[:3]} ... {catalog[-2:] if n > 3 else ''}", flush=True)

        # 断点续传智能计算：匹配已完成的章节
        existing_chap_files = sorted([f for f in os.listdir(raw_dir) if f.startswith("chap_") and f.endswith(".json")])
        completed_titles = []
        for cf in existing_chap_files:
            try:
                with open(os.path.join(raw_dir, cf), encoding="utf-8") as f:
                    cdata = json.load(f)
                    if cdata.get("title"):
                        completed_titles.append(cdata["title"])
            except Exception:
                pass

        try:
            resume_cat_idx, keep_count = ((0, 0) if force else
                                           plan_resume(catalog, completed_titles))
        except ValueError as exc:
            print(f"⚠️ {exc}。")
            await ctx.close()
            return False
        if completed_titles and not force:
            gap_checkpoint = state.get("catalog_gap", {})
            if valid_gap_checkpoint(gap_checkpoint, catalog, completed_titles):
                resume_cat_idx, keep_count = safe_gap_resume(
                    gap_checkpoint, catalog, completed_titles)
            else:
                # Missing trailing entries are expected in an incomplete crawl;
                # only rewind when a later saved chapter proves an internal hole.
                anchors = catalog_anchors(catalog, completed_titles)
                reached = max((i for i, _ in anchors), default=-1)
                if any(i < reached for i in missing_catalog_entries(catalog, completed_titles)):
                    resume_cat_idx, keep_count = resume_before_missing(catalog, completed_titles)
        original_titles = list(completed_titles)
        replaying = bool(completed_titles)
        nav_idx = resume_cat_idx
        if replaying:
            print("\n🔄 检测到未完成进度，执行断点续抓：")
            print(f"   - 已保存 {len(completed_titles)} 个章节，保留前 {keep_count} 个")
            print(f"   - 从目录第 {nav_idx + 1}/{n} 项《{catalog[nav_idx]}》章首重新抓取")
            print("   - 暂存重抓内容，跨过旧断点所在大章后再替换，防止漏字或重复")

        catalog_anchors_by_start = await probe_untitled_catalog_starts(
            page, catalog, book_id, expected_reader)
        if catalog_anchors_by_start:
            print("📐 已确认无标题目录起点：" + "、".join(
                catalog[i] for i in catalog_anchors_by_start), flush=True)

        # 平稳导航至目标章节（首章或续跑断点）
        if n > 0:
            it = items.nth(nav_idx)
            await it.scroll_into_view_if_needed()
            await asyncio.sleep(0.3)
            await page.evaluate("() => window.__wr_drain()")
            await it.click(timeout=5000)
            await asyncio.sleep(1.0)
            await close_reader_catalog(page)
            await asyncio.sleep(1.0)

        # 等待首屏渲染稳定后再清空/重置缓冲区，确保首页 100% 捕获
        await wait_stable_chars(page, timeout=5.0)

        original_md_dir, original_raw_dir = md_dir, raw_dir
        capture = ResumeCapture(book_dir, keep_count) if replaying else None
        checkpoint_dir = capture.root if capture else book_dir
        if capture:
            md_dir, raw_dir = capture.md_dir, capture.raw_dir
        completed_titles = completed_titles[:keep_count] if replaying else []
        cur_title = catalog[nav_idx] if catalog and nav_idx < len(catalog) else "扉页"
        catalog_keys = {norm(title) for title in catalog}
        seen_titles = set(completed_titles + [cur_title])
        saved_idx = len(completed_titles)
        buf = []
        captured_heading = False
        stale = 0
        catalog_index = nav_idx
        crawl_completed = False
        saved_titles = list(completed_titles)
        emit_catalog_progress(catalog, saved_titles)
        detected_gap = None
        seen_page_sigs = set()
        previous_spread = None
        transparent_image_cache = {}
        centered_copyright = False

        raw_pages = sorted([f for f in os.listdir(original_raw_dir) if f.startswith("page_") and f.endswith(".json")])
        start_step = max([int(f[5:-5]) + 1 for f in raw_pages] or [0]) if replaying else 0
        total_words_accum = 0
        for index in range(1, len(completed_titles) + 1):
            with open(os.path.join(original_raw_dir, f"chap_{index:04d}.json"), encoding="utf-8") as f:
                total_words_accum += json.load(f).get("text_len", 0)
        t_start = time.time()
        long_pause_at = next_long_pause_at(start_step)
        stop_reason = ""

        print(f"\n🚀 开始遍历抓取页面 (从第 {start_step} 页开始)...", flush=True)

        for step in range(start_step, start_step + 5000):
            if stop_requested():
                stop_reason = "用户请求停止，已保存当前进度"
                break
            try:
                await ensure_reader_identity(page, book_id, expected_reader)
            except ReaderIdentityError as exc:
                stop_reason = str(exc)
                print(f"⚠️ {stop_reason}；已停止抓取，保留此前进度。", flush=True)
                break
            if step > start_step:
                await turn_reader_page(page)
                delay = random.uniform(*PAGE_DELAY_RANGE)
                await capture_delay(delay)
                if step >= long_pause_at:
                    pause = random.uniform(*LONG_PAUSE_RANGE)
                    print(f"  ⏸ 已抓取 {step} 页，触发温和长停顿 {pause:.0f} 秒...", flush=True)
                    await capture_delay(pause)
                    long_pause_at = next_long_pause_at(step)

            if stop_requested():
                stop_reason = "用户请求停止，已保存当前进度"
                break

            ok = await wait_stable_chars(page, timeout=2.2 if step > start_step else 5.0)
            try:
                await ensure_reader_identity(page, book_id, expected_reader)
                chars = await page.evaluate("() => window.__wr_drain()") if ok else []
                imgs = await page.evaluate(IMGS_JS)
                imgs = await filter_transparent_images(page, imgs, transparent_image_cache)
                # Discard the whole batch if navigation happened during capture.
                await ensure_reader_identity(page, book_id, expected_reader)
            except Exception as exc:
                # A navigation can destroy the JS context between two identity
                # checks. Still flush the preceding safe chapter on this exit.
                stop_reason = (str(exc) if isinstance(exc, ReaderIdentityError)
                               else f"当前批次读取失败：{exc}")
                print(f"⚠️ {stop_reason}；当前批次未写入，保留此前进度。", flush=True)
                break

            pages = split_pages(chars)
            got_any = False
            step_words = 0
            page_blocks = []
            lines_by_side = {0: [], 1: []}

            text_signatures = []
            for side, pchars in pages:
                lines = page_lines(pchars)
                if not lines:
                    continue
                sig = norm("".join(ln["text"] for ln in lines))
                text_signatures.append((side, sig))
                if len(sig) > 8 and sig in seen_page_sigs:
                    continue
                if len(sig) > 8:
                    seen_page_sigs.add(sig)
                lines_by_side[side].extend(lines)

            images_at_positions = {
                (im["side"], round(im["left"]), round(im["top"]), im["src"]): im for im in imgs
            }
            spread = (tuple(dict.fromkeys(text_signatures)), frozenset(images_at_positions))
            # A repeated rendering of the same spread does not add new images.
            if spread == previous_spread or (not text_signatures and previous_spread
                                             and spread[1] == previous_spread[1]):
                images_at_positions.clear()
            else:
                previous_spread = spread

            spread_body_bounds = caption_body_bounds([
                line for lines in lines_by_side.values() for line in lines
            ])
            normal_line_gap = None
            for side, lines in lines_by_side.items():
                lines = combine_catalog_heading_lines(lines, catalog, catalog_index)
                side_images = [im for im in images_at_positions.values() if im["side"] == side]
                content = ordered_page_content(lines, side_images)
                mark_image_captions(content, lines, spread_body_bounds)
                normal_line_gap = mark_preserved_lines(lines, normal_line_gap)
                mark_isolated_short_lines(
                    lines, normal_line_gap, starts_after_heading=captured_heading and not buf
                )
                # Inspect all lines before consuming the spread: the copyright
                # heading itself can occur later in this same batch.
                first_body = copyright_body_line(lines, centered_copyright)
                centered_copyright = centered_copyright or copyright_layout(lines) == "center"
                boundary = untitled_front_boundary(lines, side_images, centered_copyright)
                copyright_entries = [i for i, label in enumerate(catalog) if label == "版权信息"]
                copyright_in_spread = any(
                    row.get("cls") == "title" and norm(row.get("text", "")) == norm("版权信息")
                    for row in lines
                )
                if ((cur_title == "版权信息" or copyright_in_spread) and first_body is None
                        and len(copyright_entries) == 1
                        and copyright_entries[0] + 1 < len(catalog)):
                    first_body = semantic_front_matter_line(
                        lines, buf, catalog[copyright_entries[0] + 1]
                    )
                image_front = (
                    cur_title == "版权信息"
                    and len(copyright_entries) == 1
                    and catalog_index == copyright_entries[0]
                    and catalog_index + 1 < len(catalog)
                    and not any(text_side == side for text_side, _ in text_signatures)
                    and image_only_front_starts(content, buf, catalog[catalog_index + 1])
                )
                if ((first_body is not None or boundary is not None or image_front)
                        and len(copyright_entries) == 1
                        and copyright_entries[0] + 1 < len(catalog)):
                    next_title = catalog[copyright_entries[0] + 1]
                    insertion = 0
                    if first_body is not None:
                        insertion = next(
                            i for i, (is_image, item) in enumerate(content)
                            if not is_image and item is first_body
                        )
                    content.insert(insertion, (False, {
                        "text": next_title, "cls": "title",
                        "copyright_boundary": copyright_entries[0] + 1,
                    }))
                content = insert_catalog_boundary(
                    content, catalog, catalog_index, catalog_anchors_by_start)
                for is_image, ln in content:
                    if is_image:
                        img_blk = {"type": "img", "src": ln["src"],
                                   "layout": {key: ln[key] for key in
                                              ("top", "bottom", "left", "side") if key in ln}}
                        buf.append(img_blk)
                        page_blocks.append(img_blk)
                        got_any = True
                        continue

                    if "copyright_boundary" in ln:
                        if cur_title != "版权信息":
                            continue
                        catalog_index = ln["copyright_boundary"] - 1
                        print(f"📐 检测到版权页结束，切换到目录项《{ln['text']}》。", flush=True)

                    got_any = True
                    txt = ln["text"].strip()
                    step_words += len(txt)

                    if ln["cls"] == "title" and not buf and norm(txt) == norm(cur_title):
                        captured_heading = True
                        continue

                    heading_prefix = cur_title if captured_heading and not buf else ""
                    gap = catalog_gap(catalog, catalog_index, txt, ln["cls"], heading_prefix)
                    if gap:
                        missing_index, found_index = gap
                        detected_gap = missing_index
                        stop_reason = (f"目录跳章：应先抓取《{catalog[missing_index]}》，"
                                       f"却读到《{catalog[found_index]}》；已停止并记录补抓位置")
                        print(f"⚠️ {stop_reason}", flush=True)
                        # A split number for the future chapter is not content.
                        if not buf:
                            captured_heading = False
                        break

                    next_index = advance_catalog(catalog, catalog_index, txt, ln["cls"],
                                                 cur_title if captured_heading and not buf else "")
                    if next_index != catalog_index:
                        catalog_index = next_index
                        matched_title, remainder = catalog[catalog_index], ""
                    else:
                        matched_title, remainder = match_catalog_title(txt, catalog, seen_titles)
                        if (matched_title and catalog_index + 1 < len(catalog)
                                and matched_title == catalog[catalog_index + 1]):
                            catalog_index += 1

                    if (matched_title and captured_heading and not buf
                            and ln["cls"] == "title"
                            and norm(cur_title + txt) == norm(matched_title)):
                        seen_titles.discard(cur_title)
                        cur_title = matched_title
                        seen_titles.add(cur_title)
                        continue

                    # A heading may span separate Canvas batches. Join it
                    # before the chapter boundary commits either fragment.
                    if (
                        captured_heading and not buf and ln["cls"] == "title"
                        and not matched_title
                        and norm(cur_title) not in catalog_keys
                        and norm(txt) not in catalog_keys
                        and completes_heading_quote(cur_title, txt)
                    ):
                        seen_titles.discard(cur_title)
                        cur_title += wrapped_line_separator(cur_title, txt) + txt
                        seen_titles.add(cur_title)
                        continue

                    is_new_chapter = False
                    new_title = ""
                    if matched_title and norm(matched_title) != norm(cur_title):
                        is_new_chapter = True
                        new_title = matched_title
                    elif ln["cls"] == "title" and norm(txt) != norm(cur_title) and len(txt) <= 40:
                        is_new_chapter = True
                        new_title = txt
                        # This whole line became the heading. A failed catalog
                        # match returns the original line as its remainder.
                        remainder = ""

                    if is_new_chapter:
                        if buf or captured_heading:
                            # 实时落盘刚完成的章节
                            saved_idx += 1
                            body, im_list = render_md(cur_title, buf, saved_idx)
                            txt_len = len(re.sub(r"<[^>]+>", "", body))
                            with open(os.path.join(md_dir, "%04d.md" % saved_idx), "w", encoding="utf-8") as f:
                                f.write(body)
                            with open(os.path.join(raw_dir, "chap_%04d.json" % saved_idx), "w", encoding="utf-8") as f:
                                json.dump({"title": cur_title, "images": im_list, "text_len": txt_len, "markdown": body}, f, ensure_ascii=False)
                            saved_titles.append(cur_title)
                            emit_catalog_progress(catalog, saved_titles)
                            print(f"\n  💾 [章节实时落盘] [{saved_idx:02d}] 《{cur_title}》已保存至 chapters/{saved_idx:04d}.md ({txt_len} 字)", flush=True)
                            save_crawl_state(checkpoint_dir, {
                                "book_id": book_id,
                                "chapter_snapshots": True,
                                "completed": False,
                                "last_step": step,
                                "saved_chapter_count": saved_idx,
                                "last_title": cur_title,
                                "seen_titles": list(seen_titles),
                                "total_words": total_words_accum,
                            })
                        buf = []
                        cur_title = new_title
                        captured_heading = True
                        seen_titles.add(cur_title)
                        print(f"\n  📑 [第 {step:03d} 页] 识别新章节: 《{cur_title}》", flush=True)

                        if remainder:
                            rem_blk = {"type": "line", "cls": "js", "text": remainder}
                            buf.append(rem_blk)
                            page_blocks.append(rem_blk)
                        continue

                    if buf and buf[-1]["type"] == "line" and buf[-1]["text"] == txt and buf[-1]["cls"] == ln["cls"]:
                        continue

                    line_blk = {"type": "line", "cls": ln["cls"], "text": txt,
                                "layout": {key: ln[key] for key in
                                           ("left", "right", "viewport_y", "size", "align")
                                           if key in ln}, "side": side, "alignment": ln.get("alignment"),
                                "caption_for": ln.get("caption_for"),
                                "caption_position": ln.get("caption_position"),
                                "preserve_line": ln.get("preserve_line", False)}
                    buf.append(line_blk)
                    page_blocks.append(line_blk)

                if detected_gap is not None:
                    break
            if detected_gap is not None:
                break

            total_words_accum += step_words

            # 🌟 逐页完整结构化落盘（真·断点保护）
            if got_any:
                for original, reviewed in zip(page_blocks, review_preserved_dialogue(page_blocks)):
                    if reviewed.get("dialogue"):
                        original.update(preserve_line=False, dialogue=True)
                page_file = os.path.join(raw_dir, f"page_{step:04d}.json")
                with open(page_file, "w", encoding="utf-8") as pf:
                    json.dump({
                        "step": step,
                        "book_id": book_id,
                        "reader_url": page.url,
                        "chapter": cur_title,
                        "words": step_words,
                        "blocks": page_blocks,
                        "lines": [b["text"] for b in page_blocks if b.get("type") == "line"],
                    }, pf, ensure_ascii=False)

            # 实时可见的进度输出
            elapsed_sec = int(time.time() - t_start)
            elapsed_str = format_elapsed(elapsed_sec)
            if got_any:
                stale = 0
                print(f"  [进度 第 {step:03d} 页] 本页 +{step_words:3d} 字 | 累计 {format_word_count(total_words_accum)} | 所在: 《{cur_title[:12]}》 | 已用时 {elapsed_str}", flush=True)
            else:
                stale += 1
                if stale >= 8:
                    crawl_completed = bool(catalog) and catalog_index == len(catalog) - 1
                    if not crawl_completed:
                        print(f"⚠️ 连续 {stale} 次无新内容，尚未确认到达目录末项。", flush=True)
                    break

        finished_titles = list(saved_titles)
        if cur_title and (buf or captured_heading):
            saved_idx += 1
            body, im_list = render_md(cur_title, buf, saved_idx)
            txt_len = len(re.sub(r"<[^>]+>", "", body))
            with open(os.path.join(md_dir, "%04d.md" % saved_idx), "w", encoding="utf-8") as f:
                f.write(body)
            with open(os.path.join(raw_dir, "chap_%04d.json" % saved_idx), "w", encoding="utf-8") as f:
                json.dump({"title": cur_title, "images": im_list, "text_len": txt_len, "markdown": body}, f, ensure_ascii=False)
            saved_titles.append(cur_title)
            print(f"\n  💾 [末章落盘] [{saved_idx:02d}] 《{cur_title}》已写入 chapters/{saved_idx:04d}.md ({txt_len} 字)", flush=True)

        missing = missing_catalog_entries(catalog, saved_titles)
        if crawl_completed and missing:
            crawl_completed = False
            stop_reason = "目录完整性校验未通过，缺少：" + "、".join(catalog[i] for i in missing[:5])
            print(f"⚠️ {stop_reason}", flush=True)
        emit_catalog_progress(catalog, saved_titles if crawl_completed else finished_titles)
        gap_checkpoint = (make_gap_checkpoint(catalog, saved_titles, detected_gap)
                          if detected_gap is not None else {})

        save_crawl_state(checkpoint_dir, {
            "book_id": book_id,
            "chapter_snapshots": True,
            "catalog_gap": gap_checkpoint,
            "completed": crawl_completed,
            "last_step": step,
            "saved_chapter_count": saved_idx,
            "last_title": cur_title,
            "seen_titles": list(seen_titles),
            "total_words": total_words_accum,
            "stop_reason": stop_reason,
        })

        if capture:
            if crawl_completed or catalog_index > nav_idx:
                capture.publish()
                print("✅ 续抓已越过旧断点所在大章，已替换重抓内容。", flush=True)
            else:
                capture.close()
                if detected_gap is not None:
                    preserved_state = dict(state)
                    preserved_state.update(completed=False,
                                           catalog_gap=make_gap_checkpoint(catalog, original_titles, detected_gap),
                                           stop_reason=stop_reason)
                    save_crawl_state(book_dir, preserved_state)
                saved_idx = state.get("saved_chapter_count", len(existing_chap_files))
                total_words_accum = state.get("total_words", 0)
                print("⚠️ 尚未完整重抓旧断点所在大章，原章节和进度保持不变，请重新运行。", flush=True)
            md_dir, raw_dir = original_md_dir, original_raw_dir

        print(f"\n" + "="*50)
        status = "正文抓取完成" if crawl_completed else "抓取未完成，已保留本地进度"
        print(f"{status}，已保存 {saved_idx} 个章节，累计 {format_word_count(total_words_accum)}")
        print("="*50)
        await ctx.close()

    # 统一补齐配图下载
    images_ok = download_all_images(raw_dir, img_dir, text_completed=crawl_completed)
    return crawl_completed and images_ok


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法: python crawl_weread.py <微信读书链接或ID> [--force] [--rebuild] [--metadata-only]")
        sys.exit(1)

    force_flag = "--force" in sys.argv or "-f" in sys.argv
    rebuild_flag = "--rebuild" in sys.argv

    bid = [a for a in sys.argv[1:] if not a.startswith("-")][0]
    extracted = extract_book_id(bid)

    if rebuild_flag:
        cnt = rebuild_chapters_from_raw(extracted)
        print(f"🎉 已成功从 raw/ 页面落盘数据恢复 {cnt} 个章节！")
    else:
        ok = asyncio.run(main(extracted, force=force_flag, metadata_only="--metadata-only" in sys.argv))
        sys.exit(0 if ok else 1)
