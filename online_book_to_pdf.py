#!/usr/bin/env python3
"""Download public HTML books and render using export_book's shared PDF styles.

Example: python3 online_book_to_pdf.py URL --max-chapters 1
Only public, accessible pages are supported; no login/paywall bypass is attempted.
"""
import argparse
import asyncio
import hashlib
import html
import time
import unicodedata
import json
import re
from pathlib import Path
from urllib.parse import urlsplit, urldefrag

from playwright.async_api import async_playwright, Error as PlaywrightError
from export_book import build_pdf, launch_browser_headless

# Rebuild a small, safe subset of HTML: never copy site scripts or CSS into PDFs.
EXTRACT_CONTENT_JS = r"""({selector}) => {
 // Split only top-level commas, preserving :is(), attribute values and quoted commas.
 const choices=[];let start=0,depth=0,quote='',escaped=false;
 for(let i=0;i<selector.length;i++) {
   const c=selector[i];if(escaped){escaped=false;continue;}if(c==='\\'){escaped=true;continue;}
   if(quote){if(c===quote)quote='';continue;}if(c==='"'||c==="'"){quote=c;continue;}
   if(c==='('||c==='[')depth++;if(c===')'||c===']')depth--;
   if(c===','&&!depth){choices.push(selector.slice(start,i));start=i+1;}
 }
 choices.push(selector.slice(start));
 const root = choices.map(s => document.querySelector(s.trim())).find(Boolean);
 if (!root) throw new Error('正文选择器未匹配: '+selector);
 const escape = s => s.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
 const skip = e => e.matches('script,style,nav,aside,button,form,noscript,[hidden],[aria-hidden="true"]');
 function visibleText(e) {
   if(e.nodeType===Node.TEXT_NODE)return e.textContent;
   if(e.nodeType!==Node.ELEMENT_NODE || skip(e))return '';
   const clone=e.cloneNode(true);
   clone.querySelectorAll('script,style,nav,aside,button,form,noscript,[hidden],[aria-hidden="true"]').forEach(n=>n.remove());
   return clone.textContent;
 }
 const id = e => e.id ? ' id="'+escape(e.id)+'"' : '';
 const blocks=[], images=[];
 function image(e) {
   const src=e.currentSrc || e.getAttribute('src') || e.dataset.src;
   if (!src) throw new Error('正文图片缺少地址');
   const url=new URL(src,document.baseURI).href;
   if (!/^https?:/.test(url)) throw new Error('不支持的图片地址: '+url.slice(0,80));
   const token='ONLINE_IMAGE_'+images.length;images.push({url,token});
   return '<img src="'+token+'" alt="'+escape(e.alt||'')+'" style="display:block;max-width:100%;max-height:175mm;height:auto;margin:5mm auto"/>';
 }
 function inline(node) {
   if (node.nodeType===Node.TEXT_NODE) return escape(node.textContent);
   if (node.nodeType!==Node.ELEMENT_NODE || skip(node)) return '';
   const tag=node.tagName.toLowerCase();
   if (tag==='img') return image(node);
   if (tag==='br') return '<br/>';
   const value=[...node.childNodes].map(inline).join('');
   if (['strong','b','em','i','sup','sub','code'].includes(tag)) return '<'+tag+id(node)+'>'+value+'</'+tag+'>';
   if (tag==='a') {
     const url=new URL(node.getAttribute('href')||'',document.baseURI);
     if (['http:','https:','mailto:'].includes(url.protocol)) {
       const href=url.origin===location.origin && url.pathname===location.pathname && url.hash ? url.hash : url.href;
       return '<a'+id(node)+' href="'+escape(href)+'">'+value+'</a>';
     }
   }
   return node.id ? '<span'+id(node)+'>'+value+'</span>' : value;
 }
 function add(e,markup) {blocks.push({text:visibleText(e).trim(),html:markup});}
 function walk(e,quote=false) {
   if (skip(e)) return;
   const tag=e.tagName.toLowerCase();
   if (/^h[1-6]$/.test(tag)) {
     add(e,'<p class="subsection-title"'+id(e)+'>'+inline(e)+'</p>');return;
   }
   if (tag==='img') {add(e,image(e));return;}
   if (tag==='table') {
     const rows=[...e.rows].map(row=>'<tr>'+[...row.cells].map(cell=>'<'+cell.tagName.toLowerCase()+' style="border:1px solid #aaa;padding:4pt;vertical-align:top"'+(cell.colSpan>1?' colspan="'+cell.colSpan+'"':'')+(cell.rowSpan>1?' rowspan="'+cell.rowSpan+'"':'')+'>'+inline(cell)+'</'+cell.tagName.toLowerCase()+'>').join('')+'</tr>').join('');
     add(e,'<table style="width:100%;table-layout:fixed;overflow-wrap:anywhere;border-collapse:collapse;font-size:12pt;line-height:1.5">'+rows+'</table>');return;
   }
   if(tag==='li') {
     const list=e.parentElement;let number=Number(list.getAttribute('start')||1);
     const step=list.hasAttribute('reversed')?-1:1;
     if(list.hasAttribute('reversed')&&!list.hasAttribute('start'))number=list.children.length;
     for(const item of list.children){if(item.hasAttribute('value'))number=Number(item.getAttribute('value'));if(item===e)break;number+=step;}
     let pending=[],first=true;
     function flush() {
       if(!pending.length)return;
       const text=pending.map(visibleText).join('').trim();
       if(text||pending.some(n=>n.nodeType===1&&n.matches('img'))) {
         const bullet=first?(list.tagName==='OL'?number+'. ':'• '):'';
         blocks.push({text,html:'<p class="preserve-line">'+bullet+pending.map(inline).join('')+'</p>'});first=false;
       }
       pending=[];
     }
     for(const child of e.childNodes) {
       if(child.nodeType===1 && child.matches('p,ul,ol,table,pre,figure,blockquote')) {
         flush();
         if(child.tagName==='P'&&first) {
           const before=blocks.length;walk(child,quote);
           if(blocks.length>before){blocks[before].html=blocks[before].html.replace(/(<span[^>]*>)/,'$1'+(list.tagName==='OL'?number+'. ':'• '));first=false;}
         } else walk(child,quote);
       } else pending.push(child);
     }
     flush();return;
   }
   if (tag==='p' || (tag==='li' && !e.querySelector('p,ul,ol,table'))) {
     const style=quote?' style="display:block;margin-left:1em;margin-right:1em;font-family:STKaiti,KaiTi,serif"':'';
     let bullet='';
     if(tag==='li') bullet=e.parentElement.tagName==='OL' ? String((Number(e.parentElement.start)||1)+[...e.parentElement.children].indexOf(e))+'. ' : '• ';
     add(e,'<p class="preserve-line"'+id(e)+'><span'+style+'>'+bullet+inline(e)+'</span></p>');return;
   }
   if(tag==='pre') {
     const value=visibleText(e);
     // One physical HTML line: the shared renderer uses blank lines as block delimiters.
     const markup='<div style="font-family:Menlo,Consolas,monospace;font-size:11pt;line-height:1.5;white-space:pre-wrap;overflow-wrap:anywhere;text-align:left;background:#f5f5f5;padding:7pt;margin:6pt 0">'+escape(value).replaceAll('\n','<br/>').replaceAll('*','&#42;')+'</div>';
     blocks.push({text:value.trim(),html:markup,kind:'code'});return;
   }
   if(tag==='figcaption') {
     const code=!!e.parentElement.querySelector('pre');
     add(e,'<p class="caption"'+(code?' style="break-after:avoid;text-align:left;margin-top:6pt"':'')+'>'+inline(e)+'</p>');return;
   }
   for(const child of e.childNodes) {
     if(child.nodeType===Node.ELEMENT_NODE) walk(child,quote||tag==='blockquote');
     else if(child.nodeType===Node.TEXT_NODE && child.textContent.trim()) add(child,'<p class="preserve-line">'+escape(child.textContent.trim())+'</p>');
   }
 }
 walk(root);
 return {title:document.querySelector('article h1,main h1,h1')?.textContent.trim()||document.title,
         blocks,images,sourceText:visibleText(root)};
}"""


def http_url(value):
    if urlsplit(value).scheme not in ('http', 'https'):
        raise ValueError('仅支持 http/https 网页地址')
    return value


async def navigate(page, url, timeout):
    response = await page.goto(http_url(url), wait_until='domcontentloaded', timeout=timeout)
    if response is None or response.status >= 400:
        raise RuntimeError(f'读取失败 HTTP {response.status if response else "未知"}: {url}')
    # Streaming HTML can expose a valid but incomplete .prose before DOMContentLoaded.
    await page.wait_for_load_state('networkidle', timeout=timeout)
    await page.locator('main, article, body').first.wait_for(timeout=timeout)


def compact(text):
    return re.sub(r'\s', '', unicodedata.normalize('NFKC', text))


def validate_content(data):
    if not any(b['text'] for b in data['blocks']):
        raise ValueError('正文为空')
    if compact(data['sourceText']) != compact(''.join(b['text'] for b in data['blocks'])):
        raise ValueError('正文提取不完整：原始文本与内容块不匹配，未导出')


async def extract_stable_content(page, selector, timeout, stable_seconds=1.5):
    """Require an unchanged complete snapshot; fail rather than export busy pages."""
    deadline=time.monotonic()+timeout/1000
    previous=None; unchanged_since=None
    while time.monotonic()<deadline:
        data=await page.evaluate(EXTRACT_CONTENT_JS, {'selector':selector})
        signature=json.dumps(data,ensure_ascii=False,sort_keys=True)
        if signature==previous:
            if time.monotonic()-unchanged_since>=stable_seconds:
                validate_content(data)
                return data
        else:
            previous=signature;unchanged_since=time.monotonic()
        await asyncio.sleep(0.25)
    raise RuntimeError('正文持续变化，无法确认完整，未导出：'+page.url)


def select_language(links, language, title):
    groups={}
    for link in links:
        match=re.search(r'/(zh|en)(?:[-/]|$)',urlsplit(link['url']).path)
        if match:groups.setdefault(match[1],[]).append(link)
    if language=='all' or not groups:
        if language not in ('auto','all') and not groups:
            raise ValueError('目录没有明确的语言标记，无法按语言筛选')
        return links
    if language=='auto':
        if len(groups)==1: return links
        language='zh' if re.search(r'[\u3400-\u9fff]',title) else 'en'
    if language not in groups:raise ValueError('目录中没有该语言版本：'+language)
    # Do not silently drop unlabelled chapters from mixed/ambiguous catalogues.
    if sum(map(len,groups.values()))!=len(links):
        raise ValueError('目录语言混合且部分条目无标记，请用 --chapter-link-selector 明确选择或 --language all')
    return groups[language]


def prepare_blocks(blocks):
    """Protect literal HTML from the shared Markdown renderer's emphasis rules."""
    result=[]
    for block in blocks:
        block=dict(block)
        markup=block['html'].replace('*','&#42;')
        # Literal newlines in code were already encoded as br; HTML prose whitespace
        # can be collapsed without changing its visual/text semantics.
        markup=markup.replace('\n',' ').replace('\r',' ')
        if '<img ' in markup and not block['text']:
            markup='<figure class="img-wrap">'+markup+'</figure>'
        block['html']=markup
        result.append(block)
    return result


def normalize_pdf_unicode(path):
    """Fix Chromium's CJK radical aliases in text extraction, without changing glyphs."""
    import unicodedata
    from pypdf import PdfReader, PdfWriter
    writer = PdfWriter(); writer.clone_document_from_reader(PdfReader(path))
    seen = set()
    aliases = {'⻑':'長','⺠':'民','⺟':'母','⻝':'食','⻘':'青','⻆':'角','⻤':'鬼','⻣':'骨','⻁':'虎'}
    for page in writer.pages:
        for ref in page.get('/Resources', {}).get('/Font', {}).values():
            stream = ref.get_object().get('/ToUnicode')
            if not stream: continue
            obj = stream.get_object()
            if id(obj) in seen: continue
            seen.add(id(obj)); data = obj.get_data().decode('latin1')
            def block(match):
                def pair(item):
                    value = bytes.fromhex(item[2]).decode('utf-16-be')
                    value = ''.join(aliases.get(c, unicodedata.normalize('NFKC', c) if 0x2F00 <= ord(c) <= 0x2FDF else c) for c in value)
                    return '<'+item[1]+'> <'+value.encode('utf-16-be').hex().upper()+'>'
                return re.sub(r'<([\da-fA-F]+)>\s*<([\da-fA-F]+)>', pair, match[0])
            updated = re.sub(r'\d+ beginbfchar.*?endbfchar', block, data, flags=re.S)
            if updated != data: obj.set_data(updated.encode('latin1'))
    temp = path.with_suffix('.normalizing.pdf')
    with temp.open('wb') as target: writer.write(target)
    temp.replace(path)


async def run(args):
    url = http_url(args.url).rstrip('/')
    key = hashlib.sha256(url.encode()).hexdigest()[:12]
    root = Path(args.work_dir or Path(__file__).parent / 'output' / ('online_' + key))
    root.mkdir(parents=True, exist_ok=True)
    chapters, records = [], []
    async with async_playwright() as playwright:
        browser = await launch_browser_headless(playwright)
        try:
            page = await browser.new_page(viewport={'width':1600,'height':1000})
            await navigate(page, url, args.timeout)
            title = args.title or await page.locator('main h1,article h1,h1').first.inner_text()
            links = await page.evaluate('''({selector,base}) => {
                const path=new URL(base).pathname.replace(/\\/$/,'')+'/';
                const nodes=document.querySelectorAll(selector||'main a[href]');
                return [...nodes].map(a=>({url:a.href,title:(a.querySelector('.t')||a).textContent.trim()}))
                  .filter(a=>{const u=new URL(a.url);return u.origin===location.origin && (selector||u.pathname.startsWith(path)) && !u.hash;});
            }''', {'selector':args.chapter_link_selector,'base':url})
            unique = {}; [unique.setdefault(urldefrag(link['url'])[0],link) for link in links]
            links = select_language(list(unique.values()), args.language, title) or [{'url':url,'title':title}]
            expected_urls=[link['url'] for link in links]
            links = links[args.start_chapter-1:]
            if args.max_chapters: links=links[:args.max_chapters]
            if not links: raise ValueError('指定的章节范围为空')
            for index, link in enumerate(links, args.start_chapter):
                await navigate(page, link['url'], args.timeout)
                data = await extract_stable_content(page, args.content_selector, args.timeout)
                if urldefrag(page.url)[0].rstrip('/') != urldefrag(link['url'])[0].rstrip('/'):
                    raise RuntimeError('章节发生意外跳转，未导出：'+page.url)
                for asset in data['images']:
                    response = await page.request.get(asset['url'], timeout=args.timeout)
                    if not response.ok: raise RuntimeError('图片下载失败: '+asset['url'])
                    kind = response.headers.get('content-type','').split(';')[0]
                    if not kind.startswith('image/'): raise ValueError('图片响应类型错误: '+asset['url'])
                    import base64
                    uri='data:'+kind+';base64,'+base64.b64encode(await response.body()).decode()
                    for block in data['blocks']: block['html']=block['html'].replace('src="'+asset['token']+'"','src="'+uri+'"')
                chapter_title = data['title']
                # Some sites put the same chapter heading inside their prose container.
                blocks = data['blocks']
                if blocks and blocks[0]['text']==chapter_title and 'subsection-title' in blocks[0]['html']: blocks=blocks[1:]
                blocks=prepare_blocks(blocks)
                body='\n\n'.join(block['html'] for block in blocks)
                chapters.append('# '+chapter_title+'\n\n'+body)
                records.append({'url':link['url'],'title':chapter_title,'blocks':blocks,'images':len(data['images'])})
                (root / f'{index:04}.md').write_text(chapters[-1],encoding='utf-8')
                print(f'已抓取 [{index}] {chapter_title}（{len(blocks)} 个内容块）',flush=True)
                await asyncio.sleep(args.delay)
        finally:
            await browser.close()
    if [r['url'] for r in records] != [link['url'] for link in links]:
        raise RuntimeError('目录与已抓取章节不一致，未导出')
    (root/'_catalog.json').write_text(json.dumps([r['title'] for r in records],ensure_ascii=False,indent=2),encoding='utf-8')
    (root/'source.json').write_text(json.dumps({'url':url,'title':title,'expected_urls':expected_urls,'selected_urls':[link['url'] for link in links],'chapters':records},ensure_ascii=False,indent=2),encoding='utf-8')
    book_title = title.strip() + (f'（第{args.start_chapter}章测试）' if len(records)==1 and args.max_chapters==1 else '')
    result=Path(await build_pdf('online_'+key,str(root),book_title,args.author,'',chapters,False))
    target=Path(args.output) if args.output else Path(__file__).parent/'output'/'pdf'/(re.sub(r'[<>:"/\\|?*]','_',book_title)+'.pdf')
    target.parent.mkdir(parents=True,exist_ok=True)
    if result.resolve()!=target.resolve():result.replace(target)
    normalize_pdf_unicode(target)
    print('PDF 已生成: '+str(target.resolve()))
    return target


def parser():
    p=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('url');p.add_argument('--title');p.add_argument('--author',default='')
    p.add_argument('--content-selector',default='.prose, .markdown-body, article .content, article')
    p.add_argument('--chapter-link-selector',help='目录链接 CSS 选择器；默认同源、书籍 URL 下的子页面')
    p.add_argument('--language',choices=['auto','zh','en','all'],default='auto',help='独立语言版本：默认按书名语言选择；all 保留全部版本')
    p.add_argument('--start-chapter',type=int,default=1)
    p.add_argument('--max-chapters',type=int,help='只抓取指定数量的章节；默认全部')
    p.add_argument('--timeout',type=int,default=60000,help='页面/图片超时（毫秒）')
    p.add_argument('--delay',type=float,default=1,help='章节间隔（秒）')
    p.add_argument('--work-dir');p.add_argument('--output',help='输出 PDF 路径')
    return p


if __name__=='__main__':
    p=parser();args=p.parse_args()
    if args.start_chapter<1 or (args.max_chapters is not None and args.max_chapters<1) or args.delay<0:
        p.error('章节参数必须为正整数，delay 不能为负')
    try: asyncio.run(run(args))
    except (ValueError,RuntimeError,TimeoutError,PlaywrightError) as error: p.exit(1,f'错误: {error}\n')
