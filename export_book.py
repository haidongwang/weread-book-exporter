#!/usr/bin/env python3
"""WeRead PDF Book Exporter (export_book.py)

将已抓取的书籍章节导出为精排 PDF，带封面、可点击目录、书签与页码。
"""
import argparse
import asyncio
import base64
import hashlib
from html import escape
import json
import mimetypes
import os
import re
import sys
import tempfile
from pathlib import Path

from playwright.async_api import async_playwright

from crawl_weread import norm, wrapped_line_separator
from image_assets import require_complete_images
from cover_assets import save_best_cover

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE = os.path.dirname(os.path.abspath(__file__))
FANG_P = re.compile(r'^<p class="fang">(.*)</p>$')
SENT_END = re.compile(r'[。！？；：…”）》」]$')


def extract_book_id(raw_input):
    """从纯 ID、完整网页链接或带参数的分享链接中提取书籍 ID"""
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


def refine_chapter_text(text):
    """通用文本清洗：合并被画布折行打断的跨段句子，修复插图穿插导致的断句"""
    if "<!-- pagebreak -->" in text:
        return "\n\n<!-- pagebreak -->\n\n".join(
            refine_chapter_text(part).strip() for part in text.split("<!-- pagebreak -->")
        )
    if text.lstrip().split("\n", 1)[0].strip() == "# 版权信息":
        return text.strip()
    raw_lines = [l.strip() for l in text.split("\n") if l.strip()]
    blocks = []
    i = 0
    while i < len(raw_lines):
        line = raw_lines[i]
        m = FANG_P.match(line)
        if m:
            fang_parts = []
            while i < len(raw_lines):
                m2 = FANG_P.match(raw_lines[i])
                if not m2:
                    break
                fang_parts.append(m2.group(1).strip())
                i += 1
            joined = fang_parts[0]
            for part in fang_parts[1:]:
                joined += wrapped_line_separator(joined, part) + part
            prev = blocks[-1] if blocks else ""

            # 若前一行是未闭合的标题/段落，则根据语意并入
            if prev.endswith("</p>"):
                blocks.append(f'<p class="fang">{joined}</p>')
            else:
                bold_seg = f"**{joined}**"
                if (
                    blocks
                    and not prev.startswith(("#", "<p", "!["))
                    and not SENT_END.search(re.sub(r"\*+$", "", prev))
                ):
                    blocks[-1] = prev + wrapped_line_separator(prev, joined) + bold_seg
                else:
                    blocks.append(bold_seg)
        else:
            if (
                blocks
                and not line.startswith(("#", "<p", "!["))
                and not blocks[-1].startswith(("#", "<p", "!["))
                and blocks[-1].endswith("**")
                and not SENT_END.search(blocks[-1][:-2])
            ):
                blocks[-1] = blocks[-1] + wrapped_line_separator(blocks[-1], line) + line
            else:
                blocks.append(line)
            i += 1

    merged = []
    idx = 0
    while idx < len(blocks):
        cur = blocks[idx]
        if (
            idx + 2 < len(blocks)
            and not cur.startswith(("#", "<p", "!["))
            and not SENT_END.search(re.sub(r"\*+$", "", cur))
            and blocks[idx + 1].startswith("![")
            and not blocks[idx + 2].startswith(("#", "<p", "!["))
        ):
            merged.append(cur + wrapped_line_separator(cur, blocks[idx + 2]) + blocks[idx + 2])
            merged.append(blocks[idx + 1])
            idx += 3
            continue
        merged.append(cur)
        idx += 1

    # Keep Markdown headings outside paragraph-joining rules.
    heading = merged.pop(0) if merged and merged[0].startswith("# ") else ""
    res = "\n\n".join(merged)
    res = re.sub(r"([^\n。！？；：…<>][”）》」])\n\n(?=[^#<\[!\n*])", r"\1", res)
    res = re.sub(r"([，、；——])\n\n(?=[^#<\[!\n*])", r"\1", res)
    res = re.sub(r"([。！？，、；：][“《「][^”》」\n]{1,10}[”》」])\n\n(?=[^#<\[!\n*])", r"\1", res)
    return "\n\n".join(part for part in (heading, res) if part)


def restore_copyright_lines(text, raw_dir):
    heading, _, body = text.partition("\n")
    body = body.strip()
    if heading.strip() != "# 版权信息" or not body or "\n" in body or not os.path.isdir(raw_dir):
        return text
    for filename in sorted(os.listdir(raw_dir)):
        if not (filename.startswith("page_") and filename.endswith(".json")):
            continue
        try:
            with open(os.path.join(raw_dir, filename), encoding="utf-8") as source:
                lines = json.load(source).get("lines", [])
        except (OSError, ValueError):
            continue
        matched = []
        remaining = body
        for line in lines:
            if not line or not remaining.startswith(line):
                matched.clear()
                remaining = body
                if not line or not remaining.startswith(line):
                    continue
            matched.append(line)
            remaining = remaining[len(line):]
            if not remaining:
                if len(matched) > 1:
                    return heading + "\n\n" + "\n\n".join(matched) + "\n"
                break
    return text


def read_book(book_id):
    root = os.path.join(BASE, "output", book_id + "_v2")
    ch_dir = os.path.join(root, "chapters")
    head_dir = os.path.join(root, "_head")
    raw_dir = os.path.join(root, "raw")

    # 🌟 断点数据自愈重构：若 chapters 目录为空但 raw 存在逐页落盘记录，自动恢复所有章节
    existing_mds = [fn for fn in os.listdir(ch_dir) if fn.endswith(".md")] if os.path.isdir(ch_dir) else []
    if not existing_mds and os.path.isdir(raw_dir):
        raw_pages = [f for f in os.listdir(raw_dir) if f.startswith("page_") and f.endswith(".json")]
        if raw_pages:
            print(f"🔄 检测到 chapters 章节目录为空，正在从 raw/ 逐页落盘数据 ({len(raw_pages)} 页) 自动恢复章节...")
            try:
                import crawl_weread
                rebuilt_cnt = crawl_weread.rebuild_chapters_from_raw(book_id)
                print(f"✅ 成功从历史落盘记录中重构恢复了 {rebuilt_cnt} 个完整章节！")
            except Exception as e:
                print(f"⚠️ 自动重构章节提示: {e}")

    heads = []
    if os.path.isdir(head_dir):
        for fn in sorted(os.listdir(head_dir)):
            if fn.endswith(".md"):
                with open(os.path.join(head_dir, fn), encoding="utf-8") as f:
                    heads.append(f.read())

    seen_hash = set()
    chaps = []
    if os.path.isdir(ch_dir):
        for fn in sorted(os.listdir(ch_dir)):
            if not fn.endswith(".md"):
                continue
            p = os.path.join(ch_dir, fn)
            with open(p, encoding="utf-8") as f:
                text = f.read()
            h = hashlib.md5(text.encode("utf-8")).hexdigest()
            if h in seen_hash:
                continue
            seen_hash.add(h)
            chaps.append(restore_copyright_lines(text, raw_dir))
    return root, heads + chaps


def build_markdown_files(book_id, title, texts):
    out_dir = os.path.join(BASE, "output")
    os.makedirs(out_dir, exist_ok=True)
    refined = [refine_chapter_text(t) for t in texts]

    safe_title = re.sub(r'[<>:"/\\|?*]', "_", title) or book_id
    html_md_path = os.path.join(out_dir, f"{safe_title}_全书合并_HTML排版版.md")
    with open(html_md_path, "w", encoding="utf-8") as f:
        f.write("\n\n---\n\n".join(refined))

    pure_chaps = []
    for t in refined:
        t = re.sub(r'<p class="yw">(.*?)</p>', r'> **\1**', t)
        t = re.sub(r'<p class="fang">(.*?)</p>', r'> *\1*', t)
        t = re.sub(r'<p class="(?:right|caption|caption-top|caption-standalone|preserve-line|dialogue|subsection-title)">(.*?)</p>', r'\1', t)
        pure_chaps.append(t)

    pure_md_path = os.path.join(out_dir, f"{safe_title}_纯Markdown笔记版.md")
    with open(pure_md_path, "w", encoding="utf-8") as f:
        f.write("\n\n---\n\n".join(pure_chaps))

    print(f"📄 Markdown 笔记生成完成:\n  - {pure_md_path}", flush=True)
    return pure_md_path


def build_epub(book_id, root, title, author, texts):
    try:
        import markdown
        from ebooklib import epub
    except ImportError:
        print("💡 提示: 未安装 markdown 或 EbookLib，跳过 EPUB 格式生成（可通过 pip install markdown EbookLib 安装）", flush=True)
        return None

    book = epub.EpubBook()
    book.set_identifier("weread-" + book_id)
    book.set_title(title)
    book.set_language("zh")
    if author:
        book.add_author(author)

    css_text = """
    body { font-family: "Songti SC", "SimSun", "Noto Serif CJK SC", serif; line-height: 1.85; font-size: 1em; margin: 0.6em 0.8em; }
    h1 { font-size: 1.35em; margin: 1.2em 0 0.9em; text-align: center; }
    p { text-indent: 2em; margin: 0.55em 0; }
    p.preserve-line, p.dialogue { text-indent: 2em; margin: 0; }
    p.subsection-title { text-indent: 0; text-align: left; font-size: 15pt; font-weight: bold; margin: 12pt 0 0.4em; break-after: avoid; }
    p.quote-start, p.preserve-line.quote-start, p.dialogue.quote-start { text-indent: 1.5em; }
    p.caption { text-align: center; text-indent: 0; break-before: avoid; }
    p.caption-standalone { text-align: center; text-indent: 0; font-size: 12pt; }
    p.caption-top { text-align: center; text-indent: 0; break-after: avoid; }
    p.right { text-align: right; text-indent: 0; }
    p.yw { font-family: "Kaiti SC", "KaiTi", "STKaiti", "楷体", serif; font-size: 1.05em; text-indent: 0; margin: 0.9em 0; padding: 0.5em 0.75em; border-left: 3px solid #9e2a2b; background-color: #f7f5ef; }
    p.fang { font-family: "Kaiti SC", "KaiTi", "STKaiti", "楷体", serif; font-weight: bold; text-indent: 0; margin: 0.45em 0 0.45em 1.2em; }
    img { max-width: 100%; height: auto; display: block; margin: 1em auto; text-indent: 0; }
    """
    style = epub.EpubItem(uid="style", file_name="style/main.css", media_type="text/css", content=css_text.encode("utf-8"))
    book.add_item(style)

    img_dir = os.path.join(root, "images")
    if os.path.isdir(img_dir):
        for fn in sorted(os.listdir(img_dir)):
            fp = os.path.join(img_dir, fn)
            if not os.path.isfile(fp) or os.path.getsize(fp) < 100:
                continue
            mt = "image/png" if fn.lower().endswith(".png") else "image/jpeg"
            with open(fp, "rb") as f:
                book.add_item(epub.EpubItem(uid="img_" + fn, file_name="images/" + fn, media_type=mt, content=f.read()))

    items, toc = [], []
    for i, text in enumerate(texts, 1):
        text = refine_chapter_text(text)
        first = text.split("\n", 1)[0]
        ch_title = re.sub(r"^#\s*", "", first).strip() or f"第{i}节"
        html = adjust_opening_quote_indent(markdown.markdown(text))
        c = epub.EpubHtml(title=ch_title, file_name="chap_%04d.xhtml" % i, lang="zh")
        c.content = "<html><head><link rel='stylesheet' href='style/main.css'/></head><body>%s</body></html>" % html
        c.add_item(style)
        book.add_item(c)
        items.append(c)
        toc.append(c)

    book.toc = tuple(toc)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav"] + items

    safe = re.sub(r'[<>:"/\\|?*]', "_", title) or book_id
    out_epub = os.path.join(BASE, "output", f"{safe}.epub")
    epub.write_epub(out_epub, book)
    print(f"📘 EPUB 电子书生成完成: {out_epub}", flush=True)
    return out_epub


def img_to_data_uri(path):
    if not os.path.isfile(path):
        return ""
    mime = mimetypes.guess_type(path)[0] or 'image/jpeg'
    if not mime.startswith('image/'):
        mime = 'image/jpeg'
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def format_yw_html(inner):
    """智能格式化引文/条文卡片：若内容显式以数字编号开头则提取徽章，否则优雅作为高亮引文块展示"""
    m = re.match(r"^(?:第\s*)?(\d{1,4})\s*(?:条)?[:：\s]*(.*)$", inner)
    if m:
        num, rest = m.group(1), m.group(2)
        return f'<p class="yw"><span class="yw-badge">第 {num} 条</span>{rest}</p>'
    return f'<p class="yw">{inner}</p>'


def adjust_opening_quote_indent(html):
    """Optically compensate opening quotes in prose, not captions or alignment blocks."""
    pattern = re.compile(r'<p(?: class="(dialogue|preserve-line)")?>(\s*(?:<(?:strong|em|b|i)>\s*)*)“')

    def replace(match):
        classes = (match[1] + " " if match[1] else "") + "quote-start"
        return f'<p class="{classes}">{match[2]}“'

    return pattern.sub(replace, html)


# Inline margins work consistently in Chromium PDF printing, including versions
# that accept text-autospace but do not space Han/Latin letter boundaries.
PDF_MIXED_SCRIPT_SPACING_JS = r"""() => {
    const before = document.body.textContent;
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const nodes = [];
    let node;
    while (node = walker.nextNode()) {
        if (!node.parentElement.closest('script, style')) nodes.push(node);
    }
    const blockSelector = 'p,h1,h2,h3,h4,h5,h6,figcaption,li,td,th,' +
                          '.cover-title,.cover-author,.toc-title,.subsection-title';
    const contexts = nodes.map(n => ({text: n.textContent, block: n.parentElement.closest(blockSelector)}));
    const isHan = character => character && /\p{Script=Han}/u.test(character);
    let boundaries = 0;
    for (let index = 0; index < nodes.length; index++) {
        const current = nodes[index];
        if (current.parentElement.closest('[data-cjk-spacing]')) continue;
        const text = current.textContent;
        const block = current.parentElement.closest(blockSelector);
        const adjacent = direction => {
            const other = contexts[index + direction];
            if (!block || !other || other.block !== block) return '';
            return direction < 0 ? other.text.slice(-1) : other.text.slice(0, 1);
        };
        const fragment = document.createDocumentFragment();
        let end = 0;
        let changed = false;
        for (const match of text.matchAll(/[A-Za-z0-9]+(?:[’'._-][A-Za-z0-9]+)*/g)) {
            const start = match.index;
            const finish = start + match[0].length;
            const left = isHan(start > 0 ? text[start - 1] : adjacent(-1));
            const right = isHan(finish < text.length ? text[finish] : adjacent(1));
            if (!left && !right) continue;
            fragment.append(document.createTextNode(text.slice(end, start)));
            const span = document.createElement('span');
            span.dataset.cjkSpacing = '';
            span.textContent = match[0];
            if (left) { span.classList.add('cjk-space-before'); boundaries++; }
            if (right) { span.classList.add('cjk-space-after'); boundaries++; }
            fragment.append(span);
            end = finish;
            changed = true;
        }
        if (changed) {
            fragment.append(document.createTextNode(text.slice(end)));
            current.replaceWith(fragment);
        }
    }
    if (before !== document.body.textContent) throw new Error('中英文间距处理意外改变了原文');
    return boundaries;
}"""


def md_to_html_simple(md_text, img_dir):
    paras = [p.strip() for p in md_text.split("\n\n") if p.strip()]
    out = []
    for index, line in enumerate(paras):
        if line == "<!-- pagebreak -->":
            out.append('<div style="break-before: page;"></div>')
            continue
        m_img = re.match(r"^!\[.*?\]\(images/([^)]+)\)$", line)
        if m_img:
            fn = m_img.group(1)
            uri = img_to_data_uri(os.path.join(img_dir, fn))
            if uri:
                top_caption = ""
                if index > 0 and paras[index - 1].startswith('<p class="caption-top">'):
                    previous = paras[index - 1]
                    if out and out[-1] == previous:
                        out.pop()
                        inner = previous[len('<p class="caption-top">'):-len('</p>')]
                        top_caption = f'<figcaption class="caption-top">{inner}</figcaption>'
                out.append(f'<figure class="img-wrap">{top_caption}<img src="{uri}" alt="{fn}"/></figure>')
            continue
        if line.startswith('<p class="subsection-title">') and line.endswith("</p>"):
            out.append(line)
            continue
        if line.startswith('<p class="caption-top">') and line.endswith("</p>"):
            out.append(line)
            continue
        if line.startswith('<p class="caption">') and line.endswith("</p>"):
            caption = line[len('<p class="caption">'):-len("</p>")]
            if out and out[-1].startswith('<figure class="img-wrap">'):
                out[-1] = out[-1][:-len("</figure>")] + f"<figcaption>{caption}</figcaption></figure>"
            else:
                out.append(line)
            continue
        if line.startswith('<p class="caption-standalone">') and line.endswith("</p>"):
            out.append(line)
            continue
        if line.startswith('<p class="dialogue">') and line.endswith("</p>"):
            out.append(line)
            continue
        if line.startswith('<p class="preserve-line">') and line.endswith("</p>"):
            out.append(line)
            continue
        if line.startswith('<p class="right">') and line.endswith("</p>"):
            out.append(line)
            continue
        if line.startswith('<p class="yw">') and line.endswith("</p>"):
            inner = line[len('<p class="yw">'):-len("</p>")].strip()
            out.append(format_yw_html(inner))
            continue
        if line.startswith('<p class="fang">') and line.endswith("</p>"):
            inner = line[len('<p class="fang">'):-len("</p>")].strip()
            out.append(f'<div class="highlight-card">{inner}</div>')
            continue
        line = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", line)
        if re.match(r"^<strong>[^。！？]{2,28}</strong>$", line):
            out.append(f'<p class="sub-head">{line}</p>')
        else:
            out.append(f"<p>{line}</p>")
    return adjust_opening_quote_indent("\n".join(out))


async def launch_browser_headless(p):
    """自动选择可用浏览器生成 PDF：优先 Playwright Chromium，缺失时免下载直连系统 Edge / Chrome"""
    for ch in [None, "msedge", "chrome"]:
        try:
            kwargs = {"headless": True}
            if ch:
                kwargs["channel"] = ch
            return await p.chromium.launch(**kwargs)
        except Exception:
            continue
    raise RuntimeError("未检测到可用浏览器渲染 PDF，请安装 Google Chrome 或 Microsoft Edge")


def group_pdf_headings(texts, catalog):
    """Combine consecutive heading fragments that form one catalog entry."""
    catalog_keys = {norm(title) for title in catalog}
    prefixes = {key[:end] for key in catalog_keys for end in range(1, len(key))}
    chapters = []
    for i, text in enumerate(texts, 1):
        first, _, body = refine_chapter_text(text.replace("<!-- keep-with-next -->", "")).partition("\n")
        title = re.sub(r"^#\s*", "", first).strip() or f"第{i}节"
        chapters.append((title, body))

    idx = 0
    while idx < len(chapters):
        title, body = chapters[idx]
        titles = [title]
        key = norm(title)
        end = idx
        while not chapters[end][1].strip() and key in prefixes and key not in catalog_keys and end + 1 < len(chapters):
            next_title, _ = chapters[end + 1]
            key += norm(next_title)
            titles.append(next_title)
            end += 1
            if key in catalog_keys:
                break
        if key in catalog_keys:
            yield titles, chapters[end][1]
            idx = end + 1
        else:
            yield [title], body
            idx += 1


def is_major_heading(title):
    """Only explicit part/chapter headings qualify for standalone title pages."""
    return bool(re.match(
        r"^(?:第[零〇一二三四五六七八九十百千两壹贰叁肆伍陆柒捌玖拾佰\d]+(?:部分|章|篇|卷|部|辑|编)|[上中下][篇卷部编阕])",
        title.strip(),
    ))


def inline_catalog_headings(titles, catalog):
    """Infer only unambiguous numbered descendants of an explicit chapter/section.

    A flat list with titles like “一” or “1 童年” is not evidence of nesting.
    Reset at every new chapter or unnumbered catalog heading so unrelated books
    and later top-level sections retain their original page breaks.
    """
    known = {norm(title) for title in catalog}
    flags = []
    in_chapter = False
    in_section = False
    in_stages = False
    numbers = "零〇一二三四五六七八九十百千两"
    section = re.compile(rf"^第[{numbers}\d]+节(?:\s|$)")
    child = re.compile(
        rf"^(?:[{numbers}]+(?:\s+|[、．.]\s*)|\d{{1,3}}(?:\s+|[、．.]\s*)|案例[{numbers}\d]+[：:])"
    )
    for title in titles:
        title = title.strip()
        if norm(title) not in known:
            flags.append(False)
            continue
        if is_major_heading(title):
            in_chapter, in_section, in_stages = True, False, False
            flags.append(False)
        elif section.match(title):
            in_section, in_stages = in_chapter, False
            flags.append(False)
        elif in_chapter and in_section and child.match(title):
            flags.append(True)
        elif in_chapter and re.search(r"(?:阶段|步骤)$", title):
            in_section, in_stages = False, True
            flags.append(False)
        elif in_stages and re.match(rf"^【第[{numbers}\d]+(?:阶段|步)[：:].+】$", title):
            flags.append(True)
        else:
            in_section, in_stages = False, False
            flags.append(False)
    return flags


def render_pdf_chapters(texts, catalog, img_dir):
    """Build PDF content fragments separately from browser rendering."""
    catalog_keys = {norm(label) for label in catalog if norm(label)}
    groups = list(group_pdf_headings(texts, catalog))
    inline_flags = inline_catalog_headings([" ".join(titles) for titles, _ in groups], catalog)
    toc_items, chap_htmls = [], []
    follow_heading = False
    for i, ((titles, body_md), inline_heading) in enumerate(zip(groups, inline_flags), 1):
        heading_only = not body_md.strip()
        ch_title = " ".join(titles)
        major_heading = is_major_heading(ch_title)
        heading_html = "<br/>".join(escape(title) for title in titles)
        decoration_html = ""
        decoration = re.match(r"^\s*(!\[章首装饰图\]\(images/[^)]+\))\s*(?:\n|$)", body_md)
        if decoration:
            decoration_html = md_to_html_simple(decoration[1], img_dir)
            body_md = body_md[decoration.end():]
        body_html = md_to_html_simple(body_md, img_dir)
        if catalog_keys and norm(ch_title) not in catalog_keys:
            chap_htmls.append(f'{decoration_html}<div class="subsection-title">{heading_html}</div>\n{body_html}')
            if not heading_only:
                follow_heading = False
            continue
        is_section = norm(ch_title) in catalog_keys and re.match(
            r"^[一二三四五六七八九十百]+(?:[、．.]\s*|\s+)", ch_title
        )
        toc_class = ' class="toc-section"' if is_section or inline_heading else ""
        toc_items.append(
            f'<li{toc_class}><a href="#chap-{i}">'
            f'<span class="toc-num">{len(toc_items) + 1:02d}</span>'
            f'<span class="toc-title">{escape(ch_title)}</span>'
            f'</a></li>'
        )
        if inline_heading:
            # A catalog entry can be a small heading. Keep its TOC destination,
            # but do not emit a chapter wrapper/header that forces a new page.
            chap_htmls.append(
                f'{decoration_html}<div class="subsection-title" id="chap-{i}">{heading_html}</div>\n{body_html}'
            )
            if not heading_only:
                follow_heading = False
            continue
        chapter_class = "chapter copyright-page" if ch_title == "版权信息" else "chapter"
        if follow_heading and not major_heading:
            chapter_class += " continue-page"
        if heading_only and major_heading:
            chapter_class += " heading-only"
        elif heading_only:
            chapter_class += " heading-followed"
        follow_heading = heading_only and not major_heading
        chap_htmls.append(
            f'<section class="{chapter_class}" id="chap-{i}">'
            f'<div class="chap-header">'
            f'{decoration_html}'
            f'<h1>{heading_html}</h1>'
            f'<div class="chap-rule"></div>'
            f'</div>\n{body_html}</section>'
        )

    return toc_items, chap_htmls


BATCH_LINK_BASE = "https://weread-export.invalid/"


def partition_pdf_chapters(parts, max_chapters=10, max_images=100):
    """Split only before page-level chapters; keep continuation chains intact.

    A single chapter is never split, even when it exceeds the soft limits.
    """
    batches, current = [], []
    chapters = images = 0
    for part in parts:
        page_start = part.startswith('<section class="chapter') and "continue-page" not in part.split(">", 1)[0]
        previous_follows = current and "heading-followed" in current[-1].split(">", 1)[0]
        count = part.count("<img ")
        if current and page_start and not previous_follows and (chapters >= max_chapters or images + count > max_images):
            batches.append(current)
            current, chapters, images = [], 0, 0
        current.append(part)
        chapters += int(page_start)
        images += count
    if current:
        batches.append(current)
    return batches


def merge_pdf_batches(paths, output_path):
    """Import pages/outlines and turn cross-batch TOC URIs into local links."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ArrayObject, NameObject

    writer = PdfWriter()
    readers = []
    targets = {}
    offset = 0
    for path in paths:
        reader = PdfReader(path)
        readers.append(reader)
        for name, dest in reader.named_destinations.items():
            targets[str(name).lstrip("/")] = (offset + reader.get_destination_page_number(dest), dest)
        writer.append(reader, import_outline=True)
        offset += len(reader.pages)
    for page in writer.pages:
        for ref in page.get("/Annots", []):
            annotation = ref.get_object()
            action = annotation.get("/A")
            if not action:
                continue
            action = action.get_object()
            uri = str(action.get("/URI", ""))
            if not uri.startswith(BATCH_LINK_BASE):
                continue
            anchor = uri[len(BATCH_LINK_BASE):]
            if anchor not in targets:
                raise RuntimeError(f"分批 PDF 缺少目录目标: {anchor}")
            number, dest = targets[anchor]
            annotation[NameObject("/Dest")] = ArrayObject([
                writer.pages[number].indirect_reference, *dest.dest_array[1:]
            ])
            del annotation["/A"]
    # Replace the final file only after a successful complete merge.
    temporary = str(output_path) + ".merging"
    try:
        with open(temporary, "wb") as output:
            writer.write(output)
        os.replace(temporary, output_path)
    finally:
        writer.close()
        if os.path.exists(temporary):
            os.remove(temporary)


async def print_pdf_page(browser, html_path, pdf_path):
    page = await browser.new_page()
    try:
        await page.goto(Path(html_path).resolve().as_uri(), wait_until="networkidle", timeout=60000)
        await page.evaluate("() => document.fonts.ready")
        await page.evaluate(PDF_MIXED_SCRIPT_SPACING_JS)
        missing = await page.locator('img').evaluate_all(
            'images => images.filter(img => !img.complete || !img.naturalWidth).map(img => img.alt || "未命名图片")')
        if missing:
            raise RuntimeError('图片渲染失败，未生成 PDF：' + '、'.join(missing[:5]))
        await page.pdf(path=str(pdf_path), format="A4", print_background=True,
                       display_header_footer=False, prefer_css_page_size=True,
                       tagged=True, outline=True)
    finally:
        await page.close()


async def build_pdf_in_batches(document, parts, output_path, output_dir):
    try:
        import pypdf  # noqa: F401
    except ImportError as error:
        raise RuntimeError("分批导出需要 pypdf，请先运行：python -m pip install -r requirements.txt") from error
    batches = partition_pdf_chapters(parts)
    # Keep one cover/info/TOC, then independently print chapter groups.
    head, rest = document.split('<body>', 1)
    front, _ = rest.split('<!-- PDF_CHAPTERS -->', 1)
    front = re.sub(r'href="#(chap-\d+)"',
                   lambda m: f'href="{BATCH_LINK_BASE}{m[1]}"', front)
    with tempfile.TemporaryDirectory(prefix="pdf-batches-", dir=output_dir) as temp:
        paths = []
        async with async_playwright() as playwright:
            browser = await launch_browser_headless(playwright)
            try:
                for index, content in enumerate([front, *["".join(b) for b in batches]]):
                    anchors = re.findall(r'id="(chap-\d+)"', content)
                    # Chromium emits named PDF destinations for these local links.
                    # Zero-size transparent probes do not affect page layout.
                    probes = ''.join(f'<a style="position:fixed;font-size:0;opacity:0" href="#{a}">.</a>' for a in anchors)
                    path = Path(temp) / f"{index:04d}"
                    path.with_suffix('.html').write_text(
                        head + '<body>' + content + probes + '</body></html>', encoding='utf-8')
                    print(f"📄 分批导出 {index + 1}/{len(batches) + 1}", flush=True)
                    await print_pdf_page(browser, path.with_suffix('.html'), path.with_suffix('.pdf'))
                    paths.append(path.with_suffix('.pdf'))
            finally:
                await browser.close()
        merge_pdf_batches(paths, output_path)


async def build_pdf(book_id, root, title, author, intro, texts, cover_available=True, batch_pdf=False):
    require_complete_images(root, texts)
    img_dir = os.path.join(root, "images")
    cover_path = os.path.join(root, "cover.jpg")
    cover_uri = img_to_data_uri(cover_path) if cover_available else ""

    catalog = []
    catalog_path = os.path.join(root, "_catalog.json")
    if os.path.isfile(catalog_path):
        try:
            with open(catalog_path, encoding="utf-8") as source:
                catalog = json.load(source)
        except (OSError, ValueError):
            pass

    toc_items, chap_htmls = render_pdf_chapters(texts, catalog, img_dir)

    cover_html = (
        f'<div class="cover-page"><img src="{cover_uri}" alt="封面"/></div>'
        if cover_uri else ""
    )
    intro_html = "".join(f"<p>{p.strip()}</p>" for p in intro.split("\n") if p.strip())

    # 跨平台字体加载（Mac/Windows/Linux 全局兼容字体栈）
    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<title>{title}</title>
<style>
@page {{ size: A4; margin: calc(21mm - 25.2pt) calc((210mm - 490pt) / 2); }}
* {{ box-sizing: border-box; -webkit-print-color-adjust: exact !important; print-color-adjust: exact !important; }}
body {{
    font-family: "Source Han Serif SC", "思源宋体", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", "WenQuanYi Micro Hei", sans-serif;
    font-size: 14pt; line-height: 1.8; letter-spacing: 0; color: #24272b; margin: 0; padding: 0;
    text-autospace: no-autospace;
}}
.cjk-space-before {{ margin-inline-start: 0.125em; }}
.cjk-space-after {{ margin-inline-end: 0.125em; }}
@page cover {{ size: A4; margin: 0; }}
.cover-page {{ page: cover; }}
.cover-page img {{ display: block; width: 210mm; height: 297mm; object-fit: cover; }}
.book-info-page {{ break-after: page; text-align: center; padding: 12mm 10mm 8mm; }}
.cover-title {{ font-family: "STKaiti", "KaiTi", "Kaiti SC", "SimSun", serif; font-size: 24pt; font-weight: bold; color: #1c1917; margin: 0 0 3.5mm 0; }}
.cover-author {{ font-size: 13.5pt; font-weight: 500; color: #7c2d12; margin-bottom: 8mm; letter-spacing: 0.12em; }}
.cover-intro {{ text-align: justify; max-width: 148mm; margin: 0 auto; font-size: 11.2pt; line-height: 1.82; color: #3f3c38; background: rgba(255,255,255,0.78); padding: 5.5mm 7mm; border-radius: 4px; }}
.cover-intro p {{ text-indent: 2em; margin: 0.45em 0; }}
.toc-page {{ page-break-after: always; padding: 4mm 2mm; }}
.toc-header {{ text-align: center; margin-bottom: 8mm; }}
.toc-header h2 {{ font-family: "STKaiti", "KaiTi", "Kaiti SC", serif; font-size: 22pt; margin: 0 0 2.5mm 0; letter-spacing: 0.25em; }}
.toc-sub {{ font-size: 9.5pt; color: #9e2a2b; letter-spacing: 0.2em; font-weight: 500; }}
.toc-list {{ list-style: none; padding: 0; margin: 0; column-count: 2; column-gap: 10mm; }}
.toc-list li {{ margin: 2.8mm 0; break-inside: avoid; border-bottom: 1px dashed #dfd8cc; padding-bottom: 1.8mm; }}
.toc-list a {{ text-decoration: none; color: #24272b; display: flex; align-items: center; font-size: 11.8pt; }}
.toc-list .toc-section a {{ padding-inline-start: 2em; }}
.toc-num {{ font-size: 9.5pt; background: #f4ece1; color: #9e2a2b; font-weight: 700; padding: 1px 6px; border-radius: 4px; margin-right: 3.2mm; min-width: 7.5mm; text-align: center; }}
.chapter {{ page-break-before: always; }}
.chapter.continue-page {{ break-before: auto; page-break-before: auto; }}
.chapter.heading-followed {{ break-after: avoid-page; page-break-after: avoid; }}
.chapter.heading-only {{
    height: calc(297mm - 42mm + 50.4pt - 1px);
    display: flex; flex-direction: column; justify-content: center;
    box-sizing: border-box; break-inside: avoid;
    break-after: page; page-break-after: always;
}}
.chapter.heading-only .chap-header {{
    margin: 0; position: relative; top: -14mm;
    break-after: auto; page-break-after: auto;
}}
.subsection-title {{ font-size: 15pt; font-weight: bold; text-indent: 0; text-align: left; margin: 12pt 0 .4em; break-after: avoid; break-inside: avoid; }}
.img-wrap figcaption, p.caption, p.caption-top, p.caption-standalone {{ text-align: center; text-indent: 0; margin: 2mm 0 0; font-size: 12pt; }}
p.preserve-line, p.dialogue {{ text-indent: 2em; margin: 0; }}
p.quote-start, p.preserve-line.quote-start, p.dialogue.quote-start {{ text-indent: 1.5em; }}
p.right {{ text-align: right; text-indent: 0; }}
.copyright-page p {{ text-align: center; text-indent: 0; margin: 1.3em 0; }}
.chap-header {{ break-inside: avoid; text-align: center; margin: 2mm 0 8mm 0; page-break-after: avoid; }}
h1 {{ font-size: 19.5pt; font-weight: 700; color: #18181b; margin: 0 0 3.5mm 0; }}
.chap-rule {{ width: 26mm; height: 2.5px; background: #9e2a2b; margin: 0 auto; border-radius: 2px; }}
p {{ text-indent: 2em; margin: 0; text-align: justify; orphans: 2; widows: 2; }}
p strong, p b {{ font-weight: 600; color: #111315; }}
.subsection-title strong, .subsection-title b,
p.sub-head strong, p.sub-head b,
.chap-header strong, .chap-header b {{ font-weight: 700; }}
p.sub-head {{ text-indent: 0; margin: 12pt 0 0.5em 0; font-size: 14pt; color: #7c2d12; border-left: 3.5px solid #9e2a2b; padding-left: 3mm; page-break-after: avoid; }}
p.yw {{
    font-family: "STKaiti", "KaiTi", "Kaiti SC", "楷体", serif;
    font-size: 14.2pt; line-height: 1.88; letter-spacing: 0.02em; text-indent: 0;
    margin: 1.1em 0 0.85em 0; padding: 0.7em 0.95em; border: 1px solid #e6dec8;
    border-left: 4.5px solid #9e2a2b; background-color: #f8f4ea; color: #181512;
    border-radius: 0 6px 6px 0; page-break-inside: avoid;
}}
.yw-badge {{
    display: inline-block; font-family: sans-serif; font-size: 10pt;
    font-weight: 700; color: #fff; background-color: #9e2a2b; padding: 1px 7px;
    border-radius: 4px; margin-right: 7px; vertical-align: 1.5px; line-height: 1.5;
}}
.highlight-card {{
    font-family: "STKaiti", "KaiTi", "Kaiti SC", "楷体", serif;
    font-size: 13.5pt; line-height: 1.82; text-indent: 0; margin: 0.65em 0 1em 0;
    padding: 0.6em 0.9em; background-color: #fcfaf5; border: 1px dashed #d5c5ab;
    border-left: 3.5px solid #b46535; border-radius: 0 5px 5px 0; color: #2c221b;
    font-weight: bold; page-break-inside: avoid;
}}
.img-wrap figcaption.caption-top {{ margin: 0 0 2mm; }}
p.caption-top {{ break-after: avoid; }}
.img-wrap {{ text-align: center; margin: 7mm 0; page-break-inside: avoid; }}
.img-wrap img {{ max-width: 86%; max-height: 175mm; height: auto; border-radius: 4px; padding: 2mm; background: #fff; }}
</style>
</head>
<body>
{cover_html}
<div class="book-info-page">
    <div class="cover-title">{title}</div>
    {f'<div class="cover-author">{author} 著</div>' if author else ''}
    {f'<div class="cover-intro">{intro_html}</div>' if intro_html else ''}
</div>
<div class="toc-page">
    <div class="toc-header"><h2>目 录</h2><div class="toc-sub">CONTENTS</div></div>
    <ul class="toc-list">{''.join(toc_items)}</ul>
</div>
{'<!-- PDF_CHAPTERS -->' if batch_pdf else ''.join(chap_htmls)}
</body>
</html>"""

    safe = re.sub(r'[<>:"/\\|?*]', "_", title) or book_id
    html_path = os.path.join(BASE, "output", f"_temp_{book_id}.html")
    pdf_path = os.path.join(BASE, "output", f"{safe}.pdf")
    if batch_pdf:
        await build_pdf_in_batches(html, chap_htmls, pdf_path, os.path.join(BASE, "output"))
    else:
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html)
        try:
            async with async_playwright() as p:
                browser = await launch_browser_headless(p)
                try:
                    await print_pdf_page(browser, html_path, pdf_path)
                finally:
                    await browser.close()
        finally:
            if os.path.isfile(html_path):
                os.remove(html_path)
    print(f"📕 精排 PDF 生成完成: {pdf_path} ({os.path.getsize(pdf_path) / 1048576:.2f} MB)", flush=True)
    return pdf_path


async def main(book_id_or_url, batch_pdf=False):
    book_id = extract_book_id(book_id_or_url)
    if not book_id:
        print("❌ 错误: 未提供有效的书籍 ID 或链接")
        return False

    root, texts = read_book(book_id)
    if not texts:
        print(f"❌ 错误: 未找到该书籍已抓取的章节文件，请先运行抓取！(路径: output/{book_id}_v2/chapters/)")
        return False

    meta_path = os.path.join(root, "meta.json")
    title = f"Book_{book_id}"
    author, intro = "", ""
    cover_available = True
    if os.path.isfile(meta_path):
        with open(meta_path, encoding="utf-8") as f:
            m = json.load(f)
            title = m.get("title", title)
            author = m.get("author", "")
            intro = m.get("intro", "")
            cover_available = m.get("cover_available", True)
        cover_url = m.get("cover")
        if cover_available and cover_url:
            try:
                saved = await asyncio.to_thread(
                    save_best_cover, cover_url, Path(root) / "cover.jpg", upgrade_only=True)
                if saved:
                    m["cover"], (width, height) = saved
                    updated = Path(meta_path + ".tmp")
                    updated.write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    updated.replace(meta_path)
                    print(f"🖼️ 封面已更新（{width} × {height}）", flush=True)
            except OSError as exc:
                print(f"⚠️ 封面更新失败: {exc}", flush=True)

    print(f"\n📦 开始导出 PDF: 《{title}》")
    try:
        pdf_path = await build_pdf(book_id, root, title, author, intro, texts, cover_available, batch_pdf=batch_pdf)
    except RuntimeError as exc:
        print(f'❌ 导出终止：{exc}', flush=True)
        return False
    print('@weread-pdf ' + json.dumps({'path': str(Path(pdf_path).resolve())}, ensure_ascii=False), flush=True)
    print(f"\n🎉 PDF 已生成完毕，保存在: output/ 目录\n")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="导出本地书籍为 PDF")
    parser.add_argument("book", help="微信读书链接或 ID")
    parser.add_argument("--batch-pdf", action="store_true", help="分批生成 PDF 后合并，适用于大书；默认整本一次导出")
    args = parser.parse_args()
    sys.exit(0 if asyncio.run(main(args.book, batch_pdf=args.batch_pdf)) else 1)
