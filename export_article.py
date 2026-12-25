"""Export a WeRead public-account article through the browser."""
import argparse
import json
import asyncio
from base64 import b64encode
from html import escape
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from crawl_weread import USER_DATA_DIR, check_cookies_login, launch_browser_context
from export_book import PDF_MIXED_SCRIPT_SPACING_JS, launch_browser_headless

HOME_URL = "https://weread.qq.com/"
OUTPUT_DIR = Path(__file__).resolve().parent / "output_articles"
LATIN_FONT_DIR = Path(__file__).resolve().parent / "assets" / "source-serif-4"
ARTICLE_HOSTS = {"weread.qq.com", "mp.weixin.qq.com"}
ARTICLE_WAIT_SECONDS = 30
PUBLIC_ARTICLE_NAVIGATION_TIMEOUT_MS = 120_000
ARTICLE_PRINT_LOAD_TIMEOUT_MS = 120_000
ARTICLE_DOM = r"""() => {
    const visible = node => node && node.getClientRects().length > 0;
    const find = selectors => {
        for (const selector of selectors.split(',')) {
            const node = [...document.querySelectorAll(selector)].find(visible);
            if (node) return node;
        }
    };
    const text = selectors => find(selectors)?.innerText.trim() || '';
    const body = find('#js_content,.rich_media_content,.article_content,.articleContent,article [itemprop="articleBody"]');
    const title = text('#activity-name,.rich_media_title,.article_title,.articleTitle,article h1');
    if (!title || !body || (!body.innerText.trim() && !body.querySelector('img'))) return null;

    const clone = body.cloneNode(true);
    const tags = new Set('P DIV SECTION SPAN BR HR H1 H2 H3 H4 H5 H6 STRONG B EM I U S SUP SUB BLOCKQUOTE PRE CODE UL OL LI DL DT DD A IMG FIGURE FIGCAPTION TABLE CAPTION THEAD TBODY TFOOT TR TH TD'.split(' '));
    const safeUrl = (value, isImage) => {
        if (!value) return '';
        if (isImage && /^data:image\/(?:png|jpeg|gif|webp);base64,/i.test(value)) return value;
        try {
            const url = new URL(value, document.baseURI);
            return ['https:', 'http:'].includes(url.protocol) ? url.href : '';
        } catch { return ''; }
    };
    const sourceImages = [...body.querySelectorAll('img')];
    [...clone.querySelectorAll('img')].forEach((node, index) => {
        const image = sourceImages[index];
        const src = image.naturalWidth > 1
            ? image.currentSrc || image.src
            : image.dataset.src || image.dataset.original || image.currentSrc || image.src;
        node.setAttribute('src', safeUrl(src, true));
    });
    // Capture compact colored labels before stripping source styles and classes.
    const labels = new Map();
    const sourceNodes = body.querySelectorAll('*');
    clone.querySelectorAll('*').forEach((node, index) => {
        if (!['SPAN', 'STRONG', 'B'].includes(node.tagName)) return;
        const label = node.textContent.trim();
        if (!label || [...label].length > 24 || node.querySelector('br, img')) return;
        const source = sourceNodes[index];
        const block = source.closest('p, section, div');
        if (!block) return;
        const prefix = document.createRange();
        prefix.selectNodeContents(block);
        prefix.setEndBefore(source);
        if (prefix.toString().replace(/[\s\u200b\uFEFF]/g, '')) return;
        const style = getComputedStyle(source);
        const background = style.backgroundColor;
        if (!background || background === 'transparent' || background === 'rgba(0, 0, 0, 0)'
            || background === 'rgb(255, 255, 255)') return;
        labels.set(node, {background, color: style.color, weight: style.fontWeight});
    });
    clone.querySelectorAll('script,style,template,iframe,object,embed,form,button,[hidden],[aria-hidden="true"],.js_ad_link').forEach(node => node.remove());
    for (const node of clone.querySelectorAll('*')) {
        if (!tags.has(node.tagName)) {
            node.replaceWith(...node.childNodes);
            continue;
        }
        for (const attr of [...node.attributes]) {
            const allowed = (node.tagName === 'IMG' && ['src', 'alt'].includes(attr.name))
                || (node.tagName === 'A' && attr.name === 'href')
                || (['TH', 'TD'].includes(node.tagName) && ['rowspan', 'colspan'].includes(attr.name));
            if (!allowed) node.removeAttribute(attr.name);
        }
        const labelStyle = labels.get(node);
        if (labelStyle) {
            node.classList.add('article-speaker-label');
            node.style.backgroundColor = labelStyle.background;
            node.style.color = labelStyle.color;
            node.style.fontWeight = labelStyle.weight;
        }
        if (node.tagName === 'A') node.setAttribute('href', safeUrl(node.getAttribute('href'), false));
        if (node.tagName === 'IMG' && !node.getAttribute('src')) node.remove();
    }
    const hasText = node => Boolean(node.textContent.replace(/[\u200b\uFEFF]/g, '').trim());
    const inlineTags = new Set('SPAN BR STRONG B EM I U S SUP SUB CODE A'.split(' '));
    for (const block of clone.querySelectorAll('section, div')) {
        if (!hasText(block) || block.closest('figure, figcaption, li, td, th')) continue;
        if ([...block.querySelectorAll('*')].some(child => !inlineTags.has(child.tagName))) continue;
        const paragraph = document.createElement('p');
        paragraph.append(...block.childNodes);
        block.replaceWith(paragraph);
    }
    const isSpacer = node => node?.tagName === 'P' && !hasText(node)
        && [...node.querySelectorAll('*')].every(child => ['BR', 'SPAN'].includes(child.tagName));
    const isTextParagraph = node => node?.tagName === 'P' && hasText(node);
    for (const paragraph of clone.querySelectorAll('p')) {
        if (!isSpacer(paragraph) || !isTextParagraph(paragraph.previousElementSibling)) continue;
        let next = paragraph.nextElementSibling;
        while (isSpacer(next)) next = next.nextElementSibling;
        if (!isTextParagraph(next)) continue;
        while (isSpacer(paragraph.nextElementSibling)) paragraph.nextElementSibling.remove();
        paragraph.remove();
    }
    for (const paragraph of clone.querySelectorAll('p:not(:has(img))')) {
        if (!paragraph.closest('figcaption, li, td, th')
            && /^[\s\u200b]*[“‘「『]/u.test(paragraph.textContent)) {
            paragraph.classList.add('quote-start');
        }
    }
    return {
        title,
        account: text('#js_name,.rich_media_meta_nickname,.article_account,.articleAccount'),
        author: text('#js_author_name,[itemprop="author"],.article_author,.articleAuthor')
            || [...document.querySelectorAll('#meta_content .rich_media_meta_text')]
                .filter(visible).find(node => !node.id)?.innerText.trim() || '',
        published: text('#publish_time,time,.article_time,.articleTime'),
        location: text('#js_ip_wording,#js_ip_location,.article_location,.articleLocation'),
        body: clone.innerHTML,
    };
}"""


def article_url(value):
    if re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return f"{HOME_URL}web/mp/reader/{value}"
    url = urlsplit(value)
    if url.scheme != "https" or url.netloc not in ARTICLE_HOSTS:
        raise argparse.ArgumentTypeError("请输入文章 ID 或微信读书、微信公众号的 HTTPS 文章链接")
    return value


# Assign the Latin font by text context so shared punctuation such as ’
# stays in the English word or the Chinese quotation where it belongs.
ARTICLE_LATIN_FONT_JS = r"""() => {
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) {
        const node = walker.currentNode;
        if (!node.parentElement.closest('script, style, pre, code')) nodes.push(node);
    }
    const latinRun = /[A-Za-z0-9]+(?:[ \t\u00a0’'.,:;!?&+%/()–—-]+[A-Za-z0-9]+)*/g;
    for (const node of nodes) {
        const text = node.textContent;
        const weight = getComputedStyle(node.parentElement).fontWeight;
        const fragment = document.createDocumentFragment();
        let end = 0;
        for (const match of text.matchAll(latinRun)) {
            fragment.append(text.slice(end, match.index));
            const span = document.createElement('span');
            span.className = 'article-latin';
            if (weight === '400') span.classList.add('article-latin-regular');
            if (weight === '600' || weight === '700') span.classList.add('article-latin-semibold');
            span.textContent = match[0];
            fragment.append(span);
            end = match.index + match[0].length;
        }
        if (end) {
            fragment.append(text.slice(end));
            node.replaceWith(fragment);
        }
    }
}"""


def print_document(article, *, markdown_base=None):
    title = escape(article["title"])
    metadata = "　".join(escape(article[key]) for key in
                         ("account", "author", "published", "location") if article[key])
    byline = f'<div class="metadata">{metadata}</div>' if metadata else ""
    header = f"<header><h1>{title}</h1>{byline}</header>"
    markdown_head = ""
    if markdown_base is not None:
        header = ""
        base = escape(markdown_base.as_uri().rstrip("/") + "/", quote=True)
        markdown_head = (
            '<meta http-equiv="Content-Security-Policy" '
            'content="default-src \'none\'; img-src file: https: http: data:; '
            'style-src \'unsafe-inline\'; font-src data:">'
            f'<base href="{base}">'
        )
    latin_faces = []
    for filename, style in (("Roman.woff2", "normal"), ("Italic.woff2", "italic")):
        encoded = b64encode((LATIN_FONT_DIR / filename).read_bytes()).decode("ascii")
        latin_faces.append(
            f'@font-face {{ font-family: "Source Serif 4"; font-style: {style}; '
            f'font-weight: 200 900; src: url(data:font/woff2;base64,{encoded}) format("woff2"); }}'
        )
    latin_css = "\n".join(latin_faces)
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>{title}</title>
{markdown_head}
<style>
{latin_css}
@page {{ size: A4; margin: 18mm; }}
body {{ font: 12pt/1.75 "Source Han Serif SC", "思源宋体", "Noto Serif CJK SC", "Songti SC", "SimSun", serif; color: #202124; overflow-wrap: anywhere; }}
.article-latin {{ font-family: "Source Serif 4", "Times New Roman", serif; font-variant-numeric: lining-nums; }}
.article-latin-regular {{ font-weight: 350; }}
.article-latin-semibold {{ font-weight: 600; }}
header {{ margin-bottom: 1.5em; break-after: avoid; }}
h1 {{ font-size: 21pt; line-height: 1.35; margin: 0 0 .5em; }}
.metadata {{ color: #595959; font-size: 10.5pt; }}
main {{ column-count: 1; }}
.article-speaker-label {{
    padding-inline: .3em; margin-inline-end: .35em; white-space: nowrap;
    print-color-adjust: exact; -webkit-print-color-adjust: exact;
}}
main :is(strong, b) {{ font-weight: 600; }}
.cjk-space-before {{ margin-inline-start: 0.125em; }}
.cjk-space-after {{ margin-inline-end: 0.125em; }}
p {{ margin: 0 0 .5em; }}
main p:not(:has(img)) {{ text-indent: 2em; }}
main p.quote-start {{ text-indent: 1.5em; }}
main :is(figcaption, li, td, th) p {{ text-indent: 0; }}
img {{ max-width: 100%; max-height: 245mm; object-fit: contain; break-inside: avoid; }}
figure {{ margin: 1em 0; }}
blockquote {{ margin: 1em 0; padding-left: 1em; border-left: 2px solid #aaa; }}
pre {{ white-space: pre-wrap; }}
table {{ border-collapse: collapse; max-width: 100%; }}
th, td {{ border: 1px solid #aaa; padding: .25em .5em; }}
</style>
{header}<main>{article["body"]}</main></html>"""


def is_article_frame(frame):
    if urlsplit(frame.url).hostname in ARTICLE_HOSTS:
        return True
    # WeRead puts the article HTML in a srcdoc iframe without its own hostname.
    parent = frame.parent_frame
    return (
        frame.url == "about:srcdoc"
        and parent is not None
        and urlsplit(parent.url).hostname == "weread.qq.com"
    )


async def find_article(pages, timeout, after_poll=None):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        for page in reversed(pages()):
            for frame in page.frames:
                if not is_article_frame(frame):
                    continue
                try:
                    article = await frame.evaluate(ARTICLE_DOM)
                except Exception as exc:
                    if not any(message in str(exc) for message in (
                        "Execution context was destroyed", "Frame was detached", "Target page"
                    )):
                        raise
                    continue
                if article:
                    return article
        if after_poll is not None:
            await after_poll()
        await asyncio.sleep(0.5)
    return None


async def read_weread_article(playwright, url):
    context = await launch_browser_context(playwright, USER_DATA_DIR)
    try:
        page = await context.new_page()
        await page.set_viewport_size({"width": 1000, "height": 900})
        response = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        logged_in = await check_cookies_login(context)
        if logged_in:
            print("检测到微信读书登录凭证，正在读取文章正文。", flush=True)
        if response and response.status == 404 and urlsplit(url).hostname == "weread.qq.com":
            await page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
        existing_pages = set(context.pages) - {page}

        async def refresh_after_login():
            nonlocal logged_in
            if logged_in or not await check_cookies_login(context):
                return
            logged_in = True
            print("检测到微信读书登录凭证，正在读取文章正文。", flush=True)
            if page.url == url:
                await page.reload(wait_until="commit", timeout=5000)

        if not logged_in and urlsplit(url).hostname == "weread.qq.com":
            print(f"如页面提示登录，请在浏览器中扫码。等待 {ARTICLE_WAIT_SECONDS} 秒。", flush=True)
        article = await find_article(
            lambda: [tab for tab in context.pages if tab not in existing_pages],
            timeout=ARTICLE_WAIT_SECONDS,
            after_poll=refresh_after_login,
        )
        if article is None:
            if logged_in:
                raise RuntimeError("已检测到登录凭证，但 30 秒内未识别到文章标题和正文。")
            raise RuntimeError("30 秒内未识别到文章标题和正文，请确认文章已在浏览器中打开。")
    finally:
        await context.close()

    return article


async def read_public_article(browser, url):
    page = await browser.new_page()
    try:
        response = await page.goto(
            url, wait_until="domcontentloaded", timeout=PUBLIC_ARTICLE_NAVIGATION_TIMEOUT_MS
        )
        if response and not response.ok:
            raise RuntimeError(f"公众号原文打开失败（HTTP {response.status}）。")
        article = await find_article(lambda: [page], timeout=ARTICLE_WAIT_SECONDS)
        if article is None:
            raise RuntimeError("公众号原文未加载可读取的标题和正文，请确认链接仍可公开访问。")
        return article
    finally:
        await page.close()


async def render_article_pdf(browser, article, target, *, markdown_base=None):
    target.parent.mkdir(parents=True, exist_ok=True)
    page = await browser.new_page()
    try:
        with TemporaryDirectory(dir=target.parent) as temp:
            document = print_document(article, markdown_base=markdown_base)
            if markdown_base is None:
                await page.set_content(
                    document, wait_until="load", timeout=ARTICLE_PRINT_LOAD_TIMEOUT_MS
                )
            else:
                source_html = Path(temp) / "document.html"
                source_html.write_text(document, encoding="utf-8")
                await page.goto(
                    source_html.as_uri(), wait_until="load", timeout=ARTICLE_PRINT_LOAD_TIMEOUT_MS
                )
                await page.locator("main p:not(:has(img))").evaluate_all(r"""paragraphs => {
                    for (const p of paragraphs) {
                        if (!p.closest('figcaption, li, td, th') && /^[\s\u200b]*[“‘「『]/u.test(p.textContent)) {
                            p.classList.add('quote-start');
                        }
                    }
                }""")
            missing = await page.locator("main img").evaluate_all(
                "images => images.filter(img => !img.naturalWidth).length"
            )
            if missing:
                raise RuntimeError(f"有 {missing} 张正文图片加载失败，未生成残缺的 PDF。")
            draft = Path(temp) / "document.pdf"
            await page.evaluate(PDF_MIXED_SCRIPT_SPACING_JS)
            await page.evaluate(ARTICLE_LATIN_FONT_JS)
            await page.evaluate("() => document.fonts.ready")
            await page.pdf(path=draft, print_background=True, prefer_css_page_size=True)
            draft.replace(target)
    finally:
        await page.close()


async def export(url):
    print('正在打开文章页面…', flush=True)
    async with async_playwright() as playwright:
        public_link = urlsplit(url).hostname == "mp.weixin.qq.com"
        if not public_link:
            article = await read_weread_article(playwright, url)
        browser = await launch_browser_headless(playwright)
        try:
            if public_link:
                article = await read_public_article(browser, url)
            name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", article["title"])
            name = name.encode("utf-8")[:240].decode("utf-8", errors="ignore").strip(" .") or "公众号文章"
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            target = OUTPUT_DIR / f"{name}.pdf"
            print(f'已读取文章：{article["title"]}，正在生成 PDF…', flush=True)
            await render_article_pdf(browser, article, target)
        finally:
            await browser.close()
    return target


def main():
    parser = argparse.ArgumentParser(description="将微信公众号文章导出为单栏 PDF")
    parser.add_argument("article", type=article_url, help="文章 ID 或完整 HTTPS 链接")
    args = parser.parse_args()
    try:
        path = asyncio.run(export(args.article))
    except (RuntimeError, OSError) as exc:
        parser.exit(1, f"导出失败：{exc}\n")
    print(f"已导出：{path}")
    print("@weread-pdf " + json.dumps({"path": str(path.resolve())}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
