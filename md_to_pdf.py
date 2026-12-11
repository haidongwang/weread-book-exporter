"""Convert a local Markdown file using the public-account PDF layout."""
import argparse
import asyncio
from pathlib import Path

import markdown
from playwright.async_api import Error, async_playwright

from export_article import render_article_pdf
from export_book import launch_browser_headless


async def convert(source: Path, target: Path) -> None:
    body = markdown.markdown(
        source.read_text(encoding="utf-8-sig"),
        extensions=["extra", "sane_lists"],
    )
    article = dict(title=source.stem, account="", author="", published="", location="", body=body)
    async with async_playwright() as playwright:
        browser = await launch_browser_headless(playwright)
        try:
            await render_article_pdf(browser, article, target, markdown_base=source.parent)
        finally:
            await browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="将 Markdown 转为公众号文章版式的 PDF")
    parser.add_argument("source", type=Path, help="Markdown 文件")
    parser.add_argument("-o", "--output", type=Path, help="PDF 路径，默认与源文件同目录同名")
    args = parser.parse_args()
    source = args.source.expanduser().resolve()
    target = (args.output or source.with_suffix(".pdf")).expanduser().resolve()
    if target.suffix.lower() != ".pdf" or target == source:
        parser.error("输出须为与源文件不同的 .pdf 路径")
    try:
        asyncio.run(convert(source, target))
    except (OSError, UnicodeError, RuntimeError, Error) as exc:
        parser.exit(1, f"转换失败：{exc}\n")
    print(f"已导出：{target}")


if __name__ == "__main__":
    main()
