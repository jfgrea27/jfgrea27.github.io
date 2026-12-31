# /// script
# requires-python = ">=3.11"
# dependencies = ["markdown==3.7", "pymdown-extensions==10.12", "pygments==2.18.0"]
# ///
"""Turn every site/**/index.md into index.html next to it, using template.html."""
import html
import json
import re
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

import markdown

ROOT = Path(__file__).parent
SITE = ROOT / "site"
SITE_URL = "https://jfgrea27.github.io"
SITE_NAME = "James Rea"
DESCRIPTION = "Notes on AI, privacy, data and distributed systems, by James Rea."
TEMPLATE = (ROOT / "template.html").read_text()

MATHJAX = '<script src="https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/tex-mml-chtml.js" async></script>'
MERMAID = """<script type="module">
import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.esm.min.mjs";
const font = '"JetBrains Mono", ui-monospace, Menlo, Consolas, monospace';
// on phones keep diagrams at full size and let them scroll, rather than shrinking the text
const dark = document.documentElement.dataset.theme === "dark";
const c = dark
  ? { ink: "#e6e6e6", box: "#16243d", edge: "#6ea8ff", line: "#a0a0a0", page: "#121212", group: "#1a1a1a", rule: "#5a5a5a" }
  : { ink: "#1a1a1a", box: "#eef4ff", edge: "#0b57d0", line: "#555", page: "#fff", group: "#fafafa", rule: "#b5b5b5" };
const useMaxWidth = window.innerWidth > 600;
mermaid.initialize({
  startOnLoad: false,
  theme: "base",
  themeVariables: {
    fontFamily: font, fontSize: "14px",
    darkMode: dark, background: c.page,
    primaryColor: c.box, primaryBorderColor: c.edge, primaryTextColor: c.ink,
    lineColor: c.line, textColor: c.ink, edgeLabelBackground: c.page,
    clusterBkg: c.group, clusterBorder: c.rule, titleColor: c.ink,
    actorBkg: c.box, actorBorder: c.edge, actorTextColor: c.ink, actorLineColor: c.rule, signalColor: c.line, signalTextColor: c.ink,
    noteBkgColor: c.group, noteBorderColor: c.rule, noteTextColor: c.ink, labelBoxBkgColor: c.group, labelBoxBorderColor: c.rule, labelTextColor: c.ink,
  },
  themeCSS: ".node rect, .cluster rect, rect.actor { rx: 6px; ry: 6px; } .cluster rect { stroke-dasharray: 5 4; } .cluster-label { font-weight: 700; } .edgeLabel { font-size: 13px; } .messageText, .noteText, .noteText > tspan, text.actor > tspan { font-size: 14px !important; }",
  flowchart: { useMaxWidth, curve: "basis", padding: 14, rankSpacing: 40, wrappingWidth: 260, subGraphTitleMargin: { top: 4, bottom: 10 } },
  sequence: { useMaxWidth, mirrorActors: false, messageFontSize: 14, actorFontSize: 14, noteFontSize: 14, noteMargin: 14, wrapPadding: 14, messageFontFamily: font, actorFontFamily: font, noteFontFamily: font },
});
// boxes are sized from the text, so the font has to be there first
await Promise.allSettled([document.fonts.load("14px 'JetBrains Mono'"), document.fonts.load("700 14px 'JetBrains Mono'")]);
await mermaid.run();
</script>"""


def read(path):
    """Split a file into (front matter dict, markdown body)."""
    text = path.read_text()
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip().strip('"')
    return meta, m.group(2)


def url(path):
    rel = path.parent.relative_to(SITE).as_posix()
    return "/" if rel == "." else f"/{rel}/"


def is_draft(meta):
    return meta.get("draft") == "true"


def slugify(text, sep):
    """Heading ids the way Hugo made them: '00 - Basic usage' -> '00---basic-usage'."""
    text = html.unescape(re.sub(r"<[^>]+>", "", text)).lower()
    return "".join("-" if c == " " else c for c in text if c.isalnum() or c in " -_")


def render(md):
    """Markdown to HTML. Returns (html, needs_mermaid)."""
    mermaid = "```mermaid" in md
    md = re.sub(r"```mermaid\n(.*?)```", lambda m: '<pre class="mermaid">\n' + html.escape(m.group(1)) + "</pre>", md, flags=re.S)
    # markdown drops blank lines inside $$ blocks into separate paragraphs
    md = re.sub(r"\$\$(.*?)\$\$", lambda m: "$$" + re.sub(r"\n\s*\n", "\n", m.group(1)) + "$$", md, flags=re.S)
    # [text](sibling.md) -> ../sibling/
    md = re.sub(r"\]\(([\w-]+)\.md\)", r"](../\1/)", md)
    out = markdown.markdown(
        md,
        extensions=["pymdownx.superfences", "pymdownx.highlight", "tables", "sane_lists", "toc", "pymdownx.arithmatex"],
        extension_configs={
            "pymdownx.arithmatex": {"generic": True},
            "toc": {"slugify": slugify},
            # syntax colours at build time; label each block with its language, except plain text
            "pymdownx.highlight": {"guess_lang": False, "auto_title": True, "auto_title_map": {"Text Only": ""}},
        },
    )
    return out, mermaid


def published(paths):
    """(path, meta) for each non-draft page."""
    for path in paths:
        meta, _ = read(path)
        if not is_draft(meta):
            yield path, meta


def link(path, meta):
    return f'<a href="{url(path)}">{html.escape(meta["title"])}</a>'


def series():
    """Post series newest first, each with its sub-posts in folder order."""
    found = published((SITE / "posts").glob("*/index.md"))
    ordered = sorted(found, key=lambda pm: (pm[1].get("date", ""), pm[0].parent.name), reverse=True)
    return [(path, meta, list(published(sorted(path.parent.glob("*/index.md"))))) for path, meta in ordered]


def sub_posts(children):
    if not children:
        return ""
    return "\n<ul>\n" + "\n".join(f"<li>{link(p, m)}</li>" for p, m in children) + "\n</ul>"


def posts_list(all_series, full):
    """List of post series: date and title, plus summaries and sub-posts when full."""
    items = []
    for path, meta, children in all_series:
        parts = f" <small>{len(children)} parts</small>" if len(children) > 1 else ""
        item = f'<li><time>{meta.get("date", "")}</time><span>{link(path, meta)}{parts}</span>'
        if full:
            if meta.get("summary"):
                item += f"<p>{html.escape(meta['summary'])}</p>"
            item += sub_posts(children)
        items.append(item + "</li>")
    return f'<ul class="posts{" full" if full else ""}">\n' + "\n".join(items) + "\n</ul>"


def reading_order(all_series):
    """Every post in the order of the posts list: series, then its sub-posts."""
    return [pm for path, meta, children in all_series for pm in [(path, meta), *children]]


def prev_next(path, order):
    """'previous | next' links through the reading order."""
    paths = [p for p, _ in order]
    if path not in paths:
        return ""
    i = paths.index(path)
    parts = []
    if i > 0:
        parts.append("&larr; " + link(*order[i - 1]))
    if i < len(order) - 1:
        parts.append(link(*order[i + 1]) + " &rarr;")
    return "\n<hr>\n<p>" + " | ".join(parts) + "</p>"


def breadcrumb(path):
    """Link back up: a sub-post to its series, a series or single post to the posts page."""
    parent = path.parent.parent / "index.md"
    if SITE / "posts" not in path.parent.parents or not parent.exists():
        return ""
    meta, _ = read(parent)
    return f'<p><a href="{url(parent)}">&larr; {html.escape(meta["title"])}</a></p>\n'


def tags(meta):
    return json.loads(meta.get("tags", "[]"))


def tag_links(meta):
    """'#kafka #java' under a post's date, each linking to its place on the topics page."""
    return " ".join(f'<a href="/tags/#{t}">#{t}</a>' for t in tags(meta))


def tags_page(order):
    """Markdown for the topics page: every tag, with its posts newest first."""
    by_tag = {}
    for path, meta in order:
        for t in tags(meta):
            by_tag.setdefault(t, []).append((path, meta))
    index = " ".join(f'<a href="#{t}">#{t}</a>' for t in sorted(by_tag))
    out = [f'<p class="tags">{index}</p>']
    for t in sorted(by_tag):
        items = "".join(f"<li>{link(p, m)}</li>" for p, m in by_tag[t])
        out.append(f'<h3 id="{t}">{t}</h3>\n<ul>{items}</ul>')
    return "\n".join(out)


def contents(md, body):
    """Contents list for longer posts, unless the post already opens with its own."""
    headings = re.findall(r'<h2 id="([^"]+)">(.*?)</h2>', body, re.S)
    if len(headings) < 4 or len(re.findall(r"\]\(#", md[:4500])) >= 4:
        return ""
    items = "".join(f'<li><a href="#{i}">{t}</a></li>' for i, t in headings)
    return f'<details class="toc" open><summary>Contents</summary><ul>{items}</ul></details>\n'


def head(title, description, page_url, article):
    """Title, description and link preview tags."""
    full = title if title == SITE_NAME else f"{title} | {SITE_NAME}"
    esc = html.escape
    return "\n".join([
        f"<title>{esc(full)}</title>",
        f'<meta name="description" content="{esc(description)}">',
        f'<link rel="canonical" href="{SITE_URL}{page_url}">',
        f'<meta property="og:site_name" content="{SITE_NAME}">',
        f'<meta property="og:type" content="{"article" if article else "website"}">',
        f'<meta property="og:title" content="{esc(title)}">',
        f'<meta property="og:description" content="{esc(description)}">',
        f'<meta property="og:url" content="{SITE_URL}{page_url}">',
        f'<meta property="og:image" content="{SITE_URL}/og.png">',
        '<meta property="og:image:width" content="1200">',
        '<meta property="og:image:height" content="630">',
        '<meta name="twitter:card" content="summary_large_image">',
    ])


def fill(title, description, page_url, body, scripts="", article=False):
    values = {"head": head(title, description, page_url, article), "scripts": scripts, "content": body}
    return re.sub(r"\{\{ (head|scripts|content) \}\}", lambda m: values[m.group(1)], TEMPLATE)


def feed(order):
    """RSS feed of every post, newest first."""
    items = []
    for path, meta in sorted(order, key=lambda pm: pm[1]["date"], reverse=True):
        page = f"{SITE_URL}{url(path)}"
        when = format_datetime(datetime.fromisoformat(meta["date"]).replace(tzinfo=timezone.utc))
        items.append(
            f"<item><title>{html.escape(meta['title'])}</title><link>{page}</link><guid>{page}</guid>"
            f"<pubDate>{when}</pubDate><description>{html.escape(meta.get('summary', ''))}</description></item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel>'
        f"<title>{SITE_NAME}</title><link>{SITE_URL}/</link><description>{DESCRIPTION}</description><language>en-gb</language>"
        f'<atom:link href="{SITE_URL}/feed.xml" rel="self" type="application/rss+xml"/>\n' + "\n".join(items) + "\n</channel></rss>\n"
    )


def build(path, posts, order):
    meta, md = read(path)
    out = path.with_suffix(".html")
    if is_draft(meta):
        out.unlink(missing_ok=True)
        return
    body, mermaid = render(md)
    body = body.replace("<p>{{ posts }}</p>", posts)
    if path.parent.parent.name == "posts":
        body += sub_posts(list(published(sorted(path.parent.glob("*/index.md")))))
    is_post = path in [p for p, _ in order]
    if is_post and not (path.parent.parent.name == "posts" and list(path.parent.glob("*/index.md"))):
        body = contents(md, body) + body
    body += prev_next(path, order)
    if not md.lstrip().startswith("# "):
        date = f"<p class=\"tags\"><small>{meta['date']}</small> {tag_links(meta)}</p>\n" if is_post else ""
        body = f"{breadcrumb(path)}<h1>{html.escape(meta['title'])}</h1>\n{date}{body}"
    scripts = (MATHJAX if "arithmatex" in body else "") + (MERMAID if mermaid else "")
    page = fill(meta["title"], meta.get("summary", DESCRIPTION), url(path), body, scripts, is_post)
    out.write_text(page)
    print(f"built {out.relative_to(ROOT)}")


if __name__ == "__main__":
    all_series = series()
    order = reading_order(all_series)
    for path in sorted(SITE.rglob("index.md")):
        build(path, posts_list(all_series, full=path.parent != SITE), order)
    topics = SITE / "tags" / "index.html"
    topics.parent.mkdir(exist_ok=True)
    topics.write_text(fill("Topics", "Every post by topic.", "/tags/", f"<h1>Topics</h1>\n{tags_page(order)}"))
    (SITE / "feed.xml").write_text(feed(order))
