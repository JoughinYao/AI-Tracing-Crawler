"""
GitHub Trending 页面结构探测 + 解析调试脚本
用法: .\.venv\Scripts\python debug_trending.py
"""
import re
import sys

from DrissionPage import ChromiumOptions, ChromiumPage

URL = "https://github.com/trending"
TIMEOUT = 30


def compact(text):
    return re.sub(r"\s+", " ", (text or "")).strip()


def parse_int(text):
    if not text:
        return None
    cleaned = re.sub(r"[,\s]", "", text.strip())
    try:
        return int(cleaned)
    except ValueError:
        return None


def try_find(page, selector, label):
    elems = page.eles(selector, timeout=0)
    print(f"  [{label}] -> {len(elems)} 个")
    return elems


def main():
    options = ChromiumOptions()
    options.headless(True)
    options.set_load_mode("none")
    options.set_timeouts(base=TIMEOUT, page_load=TIMEOUT, script=TIMEOUT)

    page = ChromiumPage(options)
    try:
        print(f"[1] 访问 {URL}")
        page.get(URL)

        # 等待页面有内容
        page.wait.ele_displayed("css:main", timeout=TIMEOUT)
        print(f"    标题: {page.title}")
        print(f"    URL : {page.url}\n")

        # ── 第一步：探测各种候选选择器 ─────────────────────────────
        print("[2] 探测候选选择器：")
        candidates = [
            ("css:article",                          "article (通用)"),
            ("css:article.Box-row",                  "article.Box-row"),
            ("css:[data-hpc] article",               "[data-hpc] article"),
            ("css:div[data-hpc] article",            "div[data-hpc] article"),
            ("css:div.Box article",                  "div.Box article"),
            ("css:main article",                     "main article"),
            ("css:main div > article",               "main div > article"),
            ("css:.explore-content article",         ".explore-content article"),
            ("css:div[class*='trending'] article",   "trending-class article"),
            ("css:h2 a[href*='/']",                  "h2>a (repo 链接)"),
        ]
        for sel, label in candidates:
            try_find(page, sel, label)

        print()

        # ── 第二步：用第一个有结果的选择器抓 article ───────────────
        articles = []
        for sel, label in candidates:
            elems = page.eles(sel, timeout=0)
            if elems and len(elems) > 1:
                # 优先选 article 类
                if "article" in sel.split("css:")[-1]:
                    articles = elems
                    print(f"[3] 使用选择器: {sel}  ({len(articles)} 条)\n")
                    break

        # 如果 article 都没拿到，退而用 h2>a 推断 full_name
        if not articles:
            links = page.eles("css:h2 a[href*='/']", timeout=0)
            print(f"[3] article 未找到，改用 h2>a 链接 ({len(links)} 条)\n")
            for i, a in enumerate(links[:25], 1):
                href = (a.attr("href") or "").strip("/")
                print(f"  #{i:2d}  {href}")
            # 打印 main 的部分 HTML 帮助排查
            main_el = page.ele("css:main", timeout=0)
            if main_el:
                print("\n[DEBUG] <main> 前 4000 字符 HTML:")
                print(main_el.html[:4000])
            sys.exit(1)

        # ── 第三步：解析每个 article ───────────────────────────────
        print(f"[4] 解析 {len(articles)} 个项目：\n")
        for i, art in enumerate(articles, 1):
            # full_name：优先 h2 里的 a
            link = art.ele("css:h2 a", timeout=0)
            if not link:
                link = art.ele("css:a[href*='/']", timeout=0)
            href = (link.attr("href") if link else "").strip("/")
            full_name = href if href and href.count("/") == 1 else "(unknown)"

            # description：第一个 p
            p = art.ele("css:p", timeout=0)
            description = compact(p.text) if p else None

            # language
            lang = art.ele("css:[itemprop='programmingLanguage']", timeout=0)
            if not lang:
                lang = art.ele("css:span[class*='language']", timeout=0)
            language = compact(lang.text) if lang else None

            # stars / forks：找 a 链接里含数字的
            stars = forks = stars_today = None
            if full_name != "(unknown)":
                s_link = art.ele(f'css:a[href="/{full_name}/stargazers"]', timeout=0)
                if s_link:
                    m = re.search(r"([\d,]+)", s_link.text or "")
                    stars = parse_int(m.group(1)) if m else None

                f_link = art.ele(f'css:a[href="/{full_name}/forks"]', timeout=0)
                if f_link:
                    m = re.search(r"([\d,]+)", f_link.text or "")
                    forks = parse_int(m.group(1)) if m else None

            art_text = art.text or ""
            m = re.search(r"([\d,]+)\s+stars?\s+today", art_text, re.IGNORECASE)
            if not m:
                m = re.search(r"([\d,]+)\s+stars?\s+this\s+week", art_text, re.IGNORECASE)
            stars_today = parse_int(m.group(1)) if m else None

            print(f"── #{i} ──────────────────────────")
            print(f"  full_name   : {full_name}")
            print(f"  description : {description}")
            print(f"  language    : {language}")
            print(f"  stars       : {stars}")
            print(f"  forks       : {forks}")
            print(f"  stars_today : {stars_today}")
            if i == 1:
                print(f"\n  [DEBUG] article[1] 完整文本:\n{compact(art.text)}\n")

    finally:
        page.quit()


if __name__ == "__main__":
    main()
