"""从文章和定稿模板同步生成离线电子书和 XMind 脑图。"""
import html
import io
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from library_guard import CARDS, HEAD, Scanner, check_note, check_originals, check_path, load_terms
from datetime import date

TEMPLATE = "scripts/book_template.html"
BOOK = "docs/index.html"
MAP = "个人学习库全景脑图.xmind"
MARKER = "__LIBRARY_DATA_JSON__"
QUIZ, REVIEW, SOURCES = "检验核心原理的三道题", "作答复盘", "参考来源"
META = {"期数": "issue", "日期": "date", "所属领域": "domain",
        "掌握度": "mastery", "核心概念": "concepts"}
ITEM = re.compile(r"^(?:(\d+)\.|[-*+])\s+(.+)")
LINK = re.compile(r'\[([^\]\n]+)\]\((https://[^\s<>"\\()]+(?:\([^\s<>"\\()]*\)[^\s<>"\\()]*)*)\)')
BOLD = re.compile(r"\*\*(.+?)\*\*")


def bold(text):
    return BOLD.sub(r"<strong>\1</strong>", html.escape(text))


def inline(text):
    result = []
    start = 0
    for match in LINK.finditer(text):
        label, url = match.groups()
        try:
            if not urlsplit(url).hostname or any(ord(c) < 32 for c in url):
                continue
        except ValueError:
            continue
        result.append(bold(text[start:match.start()]))
        result.append(f'<a href="{html.escape(url)}" target="_blank" '
                      f'rel="noopener noreferrer">{bold(label)}</a>')
        start = match.end()
    return "".join(result) + bold(text[start:])


def plain(markup):
    return html.unescape(re.sub(r"<[^>]+>", "", markup)).strip()


def indentation(line):
    return len(line) - len(line.lstrip())


def render_list(lines, pos):
    level = indentation(lines[pos])
    first = ITEM.match(lines[pos].lstrip())
    tag = "ol" if first[1] else "ul"
    start = f' start="{int(first[1])}"' if first[1] and int(first[1]) != 1 else ""
    output = [f"<{tag}{start}>"]
    while pos < len(lines) and indentation(lines[pos]) == level:
        item = ITEM.match(lines[pos].lstrip())
        if not item or bool(item[1]) != bool(first[1]):
            break
        pos += 1
        begin = pos
        # 同级项目间的空行不结束列表。更深的缩进属于当前项目。
        while pos < len(lines) and (not lines[pos] or indentation(lines[pos]) > level):
            pos += 1
        nested = render(lines[begin:pos], lead=item[2])
        output.append(f"<li>{nested}</li>")
    output.append(f"</{tag}>")
    return "\n".join(output), pos


def render(lines, lead=None):
    output = []
    paragraph = [lead] if lead is not None else []

    def flush():
        if not paragraph:
            return
        if lead is not None and not output:
            output.append("<br>".join(inline(text) for text in paragraph))
        else:
            output.append("<p>" + inline(" ".join(paragraph)) + "</p>")
        paragraph.clear()

    pos = 0
    while pos < len(lines):
        line = lines[pos].lstrip()
        if ITEM.match(line):
            flush()
            block, pos = render_list(lines, pos)
            output.append(block)
            continue
        pos += 1
        if not line or line == "---" or line.startswith("### "):
            flush()
            if line == "---":
                output.append("<hr>")
            elif line:
                output.append(f"<h3>{inline(line[4:])}</h3>")
        else:
            paragraph.append(line)
    flush()
    return "\n".join(output)


def list_entries(lines, section):
    entries = {}
    number = None
    for line in lines:
        if line == "---":
            continue
        # 只在原文行首识别题号，把缩进子项和续段留给正文渲染。
        item = ITEM.match(line)
        if item and (section == SOURCES or item[1]):
            number = int(item[1]) if item[1] else len(entries) + 1
            if number in entries:
                raise ValueError(f"{section}编号重复，请检查第 {number} 项")
            entries[number] = [item[2]]
        elif number is not None:
            entries[number].append(line)
        elif line:
            raise ValueError(f"{section}请使用顶层列表")
    return {key: render(value[1:], lead=value[0]) for key, value in entries.items()}


def parse_article(filename, source):
    lines = [line.expandtabs(4).rstrip() for line in source.strip().splitlines()]
    if not lines or not lines[0].startswith("# "):
        raise ValueError("缺少文章标题")
    article = {"id": Path(filename).stem, "title": lines[0][2:].strip()}
    pos = 1
    while pos < len(lines):
        line = lines[pos]
        if line == "---":
            pos += 1
            break
        if line:
            match = re.fullmatch(r"-\s+\*\*(.+?)\*\*[：:]\s*(.+)", line)
            if not match or match[1] not in META:
                break
            key = META[match[1]]
            if key in article:
                raise ValueError(f"重复填写了{match[1]}")
            article[key] = match[2].strip()
        pos += 1
    for label, field in META.items():
        if not article.get(field):
            raise ValueError(f"请填写{label}")
    article["concepts"] = [c.strip() for c in article["concepts"].split("、") if c.strip()]
    body, sections = [], {}
    current = body
    for line in lines[pos:]:
        if line.startswith("### "):
            title = line[4:].strip()
            if title in (QUIZ, REVIEW, SOURCES):
                if title in sections:
                    raise ValueError(f"重复的章节 {title}")
                current = sections[title] = []
                continue
            current = body
        current.append(line)
    while body and body[-1] in ("", "---"):
        body.pop()
    # 题组导语沿用正文排版，保留在题组前，不并入第一题或脑图题干。
    quiz_lines = sections.get(QUIZ, [])
    first_item = next((i for i, line in enumerate(quiz_lines) if ITEM.match(line)), len(quiz_lines))
    body.extend(quiz_lines[:first_item])
    questions = list_entries(quiz_lines[first_item:], QUIZ)
    reviews = list_entries(sections.get(REVIEW, []), REVIEW)
    if set(questions) != {1, 2, 3} or reviews.keys() - questions.keys():
        raise ValueError("请检查三道题和复盘的编号，应为 1、2、3")
    article["bodyHtml"] = render(body)
    article["quizzes"] = [{"questionHtml": questions[n], "reviewHtml": reviews.get(n, "")}
                          for n in sorted(questions)]
    article["referencesHtml"] = list(list_entries(sections.get(SOURCES, []), SOURCES).values())
    article["searchText"] = "\n".join(
        plain(inline(ITEM.sub(r"\2", line.lstrip()).lstrip("# ")))
        for line in lines if line and line != "---")
    return article


def stable_id(*path):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(path, ensure_ascii=False)))


def topic(parent, key, title, href=None):
    node = {"id": stable_id(parent["id"], key), "class": "topic", "title": title}
    if href:
        node["href"] = href
    parent.setdefault("children", {}).setdefault("attached", []).append(node)
    return node


def question_title(markup):
    text = plain(markup)
    # 优先保留完整的首个问句，长题的背景和分问仍在电子书里。
    match = re.search(r"[^。？！\n]*[？?]", text)
    return match[0].strip() if match else text


def add_article(domain, article):
    title = "{issue} {title} ({date})".format(**article)
    node = topic(domain, article["id"], title)
    concepts = topic(node, "concepts", "核心概念")
    for i, concept in enumerate(article["concepts"]):
        topic(concepts, i, concept)
    quizzes = topic(node, "quizzes", "检验三题")
    for i, quiz in enumerate(article["quizzes"], 1):
        question = topic(quizzes, i, question_title(quiz["questionHtml"]))
        if quiz["reviewHtml"]:
            topic(question, "review", plain(quiz["reviewHtml"]))
    topic(topic(node, "progress", "掌握进度"), "mastery", article["mastery"])
    sources = topic(node, "sources", "参考来源")
    for i, reference in enumerate(article["referencesHtml"]):
        links = re.findall(r'<a href="([^"]+)" [^>]*>(.*?)</a>', reference)
        if not links:
            topic(sources, i, plain(reference))
        for j, (url, label) in enumerate(links):
            topic(sources, (i, j), plain(label), html.unescape(url))


def parse_note(name, source):
    check_path(name)
    check_note(name, source)
    key = Path(name).stem
    lines = source.strip().splitlines()
    if name.startswith("cards/"):
        title = CARDS[key]
    else:
        day = date.fromisoformat(key)
        title = f"{day.month}月{day.day}日精读精选"
    if not lines or lines[0] != "# " + title or not any(line.strip() for line in lines[1:]):
        raise ValueError(f"{name} 请核对标题和正文")
    points = []
    body = []
    for line in lines[1:]:
        if line.startswith("#"):
            match = re.fullmatch(r"#{2,3} (.+)", line)
            if not match:
                raise ValueError(f"{name} 请核对小标题")
            points.append(match[1])
            line = "### " + match[1]
        body.append(line)
    if key in CARDS and key != "INDEX" and not points:
        raise ValueError(f"{name} 请把核心做法写在小标题里")
    return {"id": "cards" if key == "INDEX" else "cards/" + key,
            "title": title, "points": points, "bodyHtml": render(body),
            "searchText": "\n".join(lines)}


def xmind(articles, cards=()):
    name = "个人学习库"
    sheet_id = stable_id(name, "sheet")
    root = {"id": stable_id(name, "root"), "class": "topic", "title": name,
            "structureClass": "org.xmind.ui.logic.right"}
    columns = topic(root, "articles", "通识专栏") if cards else root
    domains = {}
    for article in articles:
        domain = article["domain"]
        if domain not in domains:
            domains[domain] = topic(columns, domain, domain)
        add_article(domains[domain], article)
    if cards:
        branch = topic(root, "cards", "前沿实战卡片")
        for note in cards:
            if note["id"] == "cards":
                continue
            node = topic(branch, note["id"], note["title"])
            for i, point in enumerate(note["points"]):
                topic(node, i, point)
    sheet = {"id": sheet_id, "revisionId": stable_id(sheet_id, root),
             "class": "sheet", "title": name, "topicPositioning": "fixed", "rootTopic": root}
    files = {
        "manifest.json": {"file-entries": {"content.json": {}, "metadata.json": {}}},
        "metadata.json": {"dataStructureVersion": "3", "layoutEngineVersion": "5",
                          "activeSheetId": sheet_id,
                          "creator": {"name": "PersonalLearningLibrary", "version": "1.0"}},
        "content.json": [sheet],
    }
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for filename, value in files.items():
            entry = zipfile.ZipInfo(filename, (1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            archive.writestr(entry, json.dumps(value, ensure_ascii=False).encode("utf-8"))
    return data.getvalue()


def build(template, sources, notes=None):
    if template.count(MARKER) != 1:
        raise ValueError("模板需要且只能有一个数据占位符")
    articles = []
    for name in sorted(sources, reverse=True):
        try:
            articles.append(parse_article(name, sources[name]))
        except ValueError as error:
            raise ValueError(f"{name} 中的{error}") from error
    notes = notes or {}
    cards = [parse_note(f"cards/{key}.md", notes[f"cards/{key}.md"]) for key in CARDS
             if f"cards/{key}.md" in notes]
    digests = [parse_note(name, notes[name]) for name in sorted(notes, reverse=True)
               if name.startswith("digests/")]
    if notes and len(cards) != len(CARDS):
        raise ValueError("请补齐方法卡片和总览")
    data = json.dumps({"articles": articles, "cards": cards, "digests": digests}, ensure_ascii=False)
    data = data.replace("</", r"<\/").replace("<!--", r"\u003c!--")
    return {BOOK: template.replace(MARKER, data).encode("utf-8"),
            "docs/.nojekyll": b"", MAP: xmind(articles, cards)}


def main():
    scanner = Scanner(load_terms())

    for folder in ("articles", "docs", "cards", "digests"):
        base = ROOT / folder
        if base.is_symlink():
            sys.exit(f"{folder} 必须是本机目录，不能使用符号链接。")
        if base.exists():
            for entry in base.iterdir():
                check_path(entry.relative_to(ROOT).as_posix())
                if entry.is_symlink() or not entry.is_file():
                    sys.exit(f"{entry.name} 必须是普通文件。")

    def read_input(path):
        name = path.relative_to(ROOT).as_posix()
        check_path(name)
        if path.is_symlink():
            sys.exit(f"{name} 不能使用符号链接。")
        data = path.read_bytes()
        scanner.file(name, data, f"输入文件 {name} ")
        return data.decode("utf-8")

    read_input(ROOT / "README.md")
    sources = {path.name: read_input(path) for path in (ROOT / "articles").glob("*.md")}
    notes = {path.relative_to(ROOT).as_posix(): read_input(path)
             for folder in ("cards", "digests") for path in (ROOT / folder).glob("*.md")}
    check_originals(notes, required="--require-cache" in sys.argv)
    template = read_input(ROOT / TEMPLATE)
    for label in re.findall(r'data-section="[^"]+">([^<]+)<', template):
        if HEAD.search(label):
            sys.exit("请将目录标签改成简短的名称。")
    results = build(template, sources, notes)
    # 所有产物在内存中检查通过后才写入，失败时保留上一版完整文件。
    for name, content in results.items():
        check_path(name)
        if (ROOT / name).is_symlink():
            sys.exit(f"{name} 不能使用符号链接。")
        scanner.file(name, content, f"构建产物 {name} ")
    (ROOT / "docs").mkdir(exist_ok=True)
    for name, content in results.items():
        (ROOT / name).write_bytes(content)


if __name__ == "__main__":
    main()
