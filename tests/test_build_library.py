import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_library as lib
import library_guard as guard
import sqlite3
from unittest.mock import patch

FIRST = next((ROOT / "articles").glob("2026-12-23-001-*.md"))
ORIGINAL = FIRST.read_text(encoding="utf-8")
TEMPLATE = (ROOT / lib.TEMPLATE).read_text(encoding="utf-8")
NEW = """# 第二篇文章

- **期数**：第二期
- **日期**：2026-12-24
- **所属领域**：反事实因果推断
- **掌握度**：待作答
- **核心概念**：选择偏差、随机分组

---

### 如何挑选对照组

一段**说明**，带有[一手来源](https://example.org/a?b=1&c=2)。

- 列表一
- 列表二

---

1. 第一步
2. 第二步

### 检验核心原理的三道题

1. 怎样分组？
2. 如何识别偏差？
3. 是否具有代表性？

### 参考来源

- [一手来源](https://example.org/a?b=1&c=2)
- 纸质书
"""


def embedded(book):
    raw = book.decode("utf-8").split('<script id="library-data" type="application/json">')[1]
    return json.loads(raw.split("</script>")[0])["articles"]


def children(topic):
    return topic["children"]["attached"]


def titles(topic):
    return [child["title"] for child in children(topic)]


def workbook(outputs):
    with ZipFile(io.BytesIO(outputs[lib.MAP])) as archive:
        return json.loads(archive.read("content.json"))[0]["rootTopic"]


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.files = lib.build(TEMPLATE, {FIRST.name: ORIGINAL})
        self.article, = embedded(self.files[lib.BOOK])

    def test_first_article_and_reviews(self):
        self.assertEqual(self.files["docs/.nojekyll"], b"")
        a = self.article
        self.assertEqual(a["title"], ORIGINAL.splitlines()[0][2:])
        self.assertEqual([a[k] for k in ("issue", "date", "domain", "mastery")],
                         ["第一期", "2026-12-23", "反事实因果推断", "高掌握度"])
        self.assertEqual(a["concepts"], ["均值回归", "同幅度静默对照", "潜在结果模型",
                                          "净增益四类群体", "反效果群体下限"])
        self.assertEqual(a["bodyHtml"].count("<h3>"), 5)
        self.assertIn("<p>", a["bodyHtml"])
        self.assertIn("<hr>", a["bodyHtml"])
        for section in (lib.QUIZ, lib.REVIEW, lib.SOURCES):
            self.assertNotIn(section, a["bodyHtml"])
        self.assertEqual(len(a["referencesHtml"]), 7)
        expected = re.findall(r"^\d\. \*\*第.题复盘\*\*：(.+)$", ORIGINAL, re.M)
        self.assertEqual(len(expected), 3)
        self.assertEqual([lib.plain(q["reviewHtml"]).split("：", 1)[1] for q in a["quizzes"]], expected)
        self.assertIn("甲类每百人净亏 600 元", a["searchText"])
        self.assertNotRegex(a["searchText"], r"https://|\*\*|<strong>|###")

    def test_newest_first_and_unanswered(self):
        files = lib.build(TEMPLATE, {FIRST.name: ORIGINAL, "2026-12-24.md": NEW,
                                     "2026-12-25.md": NEW.replace("反事实因果推断", "统计学")})
        articles = embedded(files[lib.BOOK])
        self.assertEqual([a["id"] for a in articles], ["2026-12-25", "2026-12-24", FIRST.stem])
        self.assertEqual([q["reviewHtml"] for q in articles[1]["quizzes"]], [""] * 3)
        body = articles[1]["bodyHtml"]
        for snippet in ("<ol>", "<ul>", "<strong>说明</strong>", "<h3>如何挑选对照组</h3>",
                        'href="https://example.org/a?b=1&amp;c=2" target="_blank" rel="noopener noreferrer"'):
            self.assertIn(snippet, body)
        root = workbook(files)
        self.assertEqual(titles(root), ["统计学", "反事实因果推断"])
        domain = children(root)[1]
        self.assertEqual(len(children(domain)), 2)
        newest = children(domain)[0]
        for q in children(children(newest)[1]):
            self.assertNotIn("children", q)
        refs = children(newest)[3]
        self.assertEqual(titles(refs), ["一手来源", "纸质书"])
        self.assertEqual(children(refs)[0]["href"], "https://example.org/a?b=1&c=2")
        self.assertNotIn("href", children(refs)[1])

    def test_quiz_intro_stays_outside_questions(self):
        intro = "请先想一想**如何分组**。"
        source = NEW.replace("1. 怎样分组？", intro + "\n\n1. 怎样分组？")
        files = lib.build(TEMPLATE, {"test.md": source})
        article, = embedded(files[lib.BOOK])
        self.assertTrue(article["bodyHtml"].endswith("<p>请先想一想<strong>如何分组</strong>。</p>"))
        self.assertEqual([q["questionHtml"] for q in article["quizzes"]],
                         ["怎样分组？", "如何识别偏差？", "是否具有代表性？"])
        node = children(children(workbook(files))[0])[0]
        self.assertEqual(titles(children(node)[1])[0], "怎样分组？")

    def test_review_numbering(self):
        text = NEW + "\n### 作答复盘\n3. 第三条\n1. 第一条\n   补充说明\n"
        quizzes = lib.parse_article("test.md", text)["quizzes"]
        self.assertEqual([q["reviewHtml"] for q in quizzes], ["第一条<br>补充说明", "", "第三条"])
        with self.assertRaises(ValueError):
            lib.parse_article("test.md", text + "3. 重复\n")

    def test_questions_and_reviews_keep_their_children(self):
        text = NEW.replace("1. 怎样分组？", """1. 怎样分组？
   1. 从哪些人中选？
   2. 怎样分配？

   补充条件。
   - 条件甲
   - 条件乙""")
        text += """
### 作答复盘

1. 第一题的结论

   1. 第一个小点

   2. 第二个小点
      - **证据**甲
      - 证据乙

这里还是第一题的复盘。

2. 第二题的结论
   - 第二题的依据

3. 第三题的结论
"""
        a = lib.parse_article("sample.md", text)
        first, second, third = a["quizzes"]
        self.assertIn("<li>怎样分配？</li>", first["questionHtml"])
        self.assertIn("<p>补充条件。</p>", first["questionHtml"])
        self.assertIn("<li>条件乙</li>", first["questionHtml"])
        self.assertIn("<li>第二个小点\n<ul>", first["reviewHtml"])
        self.assertIn("<li><strong>证据</strong>甲</li>", first["reviewHtml"])
        self.assertIn("<p>这里还是第一题的复盘。</p>", first["reviewHtml"])
        self.assertNotIn("第二题的结论", first["reviewHtml"])
        self.assertEqual(second["questionHtml"], "如何识别偏差？")
        self.assertEqual(second["reviewHtml"], "第二题的结论\n<ul>\n<li>第二题的依据</li>\n</ul>")
        self.assertEqual(third["reviewHtml"], "第三题的结论")
        self.assertIn("第二个小点", a["searchText"])
        topic = children(children(workbook(lib.build(TEMPLATE, {"sample.md": text})))[0])[0]
        questions = children(children(topic)[1])
        self.assertIn("第二个小点", titles(questions[0])[0])
        self.assertNotIn("第二个小点", titles(questions[1])[0])

    def test_blank_lines_and_nested_lists(self):
        text = NEW.replace("1. 第一步\n2. 第二步", """1. 第一步

2. 第二步

3. 第三步
   - 子项一
   - 子项二
      1. 子步骤甲

      2. 子步骤乙

后续正文""")
        body = lib.parse_article("test.md", text)["bodyHtml"]
        self.assertIn("<ol>\n<li>第一步</li>\n<li>第二步</li>\n<li>第三步\n<ul>", body)
        self.assertIn("<li>子项二\n<ol>\n<li>子步骤甲</li>\n<li>子步骤乙</li>\n</ol></li>", body)
        self.assertTrue(body.endswith("</ul></li>\n</ol>\n<p>后续正文</p>"))
        self.assertEqual(lib.render("1. 一\n\n2. 二\n\n3. 三".splitlines()).count("<ol>"), 1)

    def test_html_and_script_injection(self):
        attack = '<script>alert(1)</script><!--<script></ScRiPt><img src=x onerror="alert(1)">'
        hostile = NEW.replace("一段", attack).replace("怎样分组？", attack)
        hostile += "\n- [链接](javascript:alert(1))\n- [假链接](https://x/\"onclick=\"foo)\n"
        page = lib.build(TEMPLATE, {"test.md": hostile})[lib.BOOK]
        self.assertIn(rb"<\/script>", page)
        self.assertEqual(page.lower().count(b"</script>"), TEMPLATE.lower().count("</script>"))
        article, = embedded(page)
        self.assertIn(attack, article["searchText"])
        for markup in (article["bodyHtml"], article["quizzes"][0]["questionHtml"]):
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", markup)
            self.assertIn("&quot;alert(1)&quot;", markup)
            self.assertNotRegex(markup, r"<script|<img")
        self.assertNotIn("<a ", "".join(article["referencesHtml"][-2:]))

    def test_visible_labels_and_headings(self):
        page = self.files[lib.BOOK].decode()
        self.assertNotIn(lib.MARKER, page)
        a = self.article
        labels = [a["issue"], a["title"], a["domain"], a["mastery"], *a["concepts"]]
        labels += re.findall(r"<h3>(.*?)</h3>", a["bodyHtml"])
        # 模板在脚本中拼接标签。静态文案和实际填入的文章字段分别核对。
        static, scripts = page.split('<script id="library-data"', 1)
        script = scripts.split("</script>", 1)[1]
        literals = re.sub(r"' \+ (?:escapeHtml\([^\n]*?\)|list\.length) \+ '", "", script)
        labels += re.findall(r"<(?:button|h[123]|span)\b[^>]*>([^<>\n]+)</", static + literals)
        labels += re.findall(r'placeholder="([^"]+)"', static + literals)
        labels += re.findall(r'"([^"]+)"', re.search(r"var labels = \[(.+?)\]", script)[1])
        for pair in re.findall(r'\.textContent = [^\n]*\? "([^"]+)" : "([^"]+)"', script):
            labels.extend(pair)
        labels += re.findall(r'^#{1,3} (.+)$', (ROOT / "README.md").read_text(encoding="utf-8"), re.M)
        for expected in ("知识版图", "查看复盘解析", "参考来源", "检验核心原理的三道题"):
            self.assertIn(expected, labels)
        for label in labels:
            self.assertNotRegex(label, r"[·/：:—与_a-zA-Z]", label)

    def test_xmind_package_and_every_link(self):
        with ZipFile(io.BytesIO(self.files[lib.MAP])) as archive:
            self.assertIsNone(archive.testzip())
            self.assertCountEqual(archive.namelist(), ["manifest.json", "metadata.json", "content.json"])
            self.assertEqual(json.loads(archive.read("manifest.json")),
                             {"file-entries": {"content.json": {}, "metadata.json": {}}})
            sheet, = json.loads(archive.read("content.json"))
            self.assertEqual(json.loads(archive.read("metadata.json")), {
                "dataStructureVersion": "3", "layoutEngineVersion": "5", "activeSheetId": sheet["id"],
                "creator": {"name": "PersonalLearningLibrary", "version": "1.0"}})
        self.assertTrue(sheet["revisionId"])
        self.assertEqual((sheet["title"], sheet["class"], sheet["topicPositioning"]),
                         ("个人学习库", "sheet", "fixed"))
        root = sheet["rootTopic"]
        self.assertEqual((root["class"], root["title"], root["structureClass"]),
                         ("topic", "个人学习库", "org.xmind.ui.logic.right"))
        self.assertEqual(titles(root), [self.article["domain"]])
        article, = children(children(root)[0])
        self.assertEqual(article["title"], f'第一期 {self.article["title"]} (2026-12-23)')
        self.assertEqual(titles(article), ["核心概念", "检验三题", "掌握进度", "参考来源"])
        concepts, questions, progress, refs = children(article)
        self.assertEqual(titles(concepts), self.article["concepts"])
        self.assertEqual(titles(progress), ["高掌握度"])
        self.assertEqual(len(children(questions)), 3)
        for question, quiz in zip(children(questions), self.article["quizzes"]):
            self.assertIn(question["title"], quiz["questionHtml"])
            self.assertEqual(titles(question), [lib.plain(quiz["reviewHtml"])])
        links = re.findall(r"\[([^\]]+)\]\((https://[^)]+)\)", ORIGINAL.split("### 参考来源")[1])
        self.assertEqual(len(links), 9)
        for url in ("https://doi.org/10.1509/jmr.13.0483", "https://proceedings.mlr.press/v67/gutierrez17a.html"):
            self.assertIn(url, self.article["bodyHtml"])
            self.assertIn(url, [href for _, href in links])
        self.assertIn("接下来的三个月里，推荐组有 10% 的用户流失，对照组只有 6%", self.article["bodyHtml"])
        self.assertEqual([(r["title"], r["href"]) for r in children(refs)], links)


class CardTests(unittest.TestCase):
    def setUp(self):
        self.notes = {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8")
                      for folder in ("cards", "digests") for p in (ROOT / folder).glob("*.md")}

    def test_real_cards_and_digest_order(self):
        self.notes["digests/2027-01-02.md"] = "# 1月2日精读精选\n\n测试日期顺序。"
        files = lib.build(TEMPLATE, {FIRST.name: ORIGINAL}, self.notes)
        book = files[lib.BOOK].decode()
        data = json.loads(book.split('id="library-data" type="application/json">')[1].split("</script>")[0])
        self.assertEqual(data["articles"], embedded(lib.build(TEMPLATE, {FIRST.name: ORIGINAL})[lib.BOOK]))
        self.assertEqual([c["title"] for c in data["cards"]], list(guard.CARDS.values()))
        self.assertEqual(data["cards"][-1]["id"], "cards")
        dates = [d["id"] for d in data["digests"]]
        self.assertEqual(dates, sorted(dates, reverse=True))
        self.assertIn("cards/2026-12-25", dates)
        self.assertIn("cards/2027-01-02", dates)
        for note in data["cards"] + data["digests"]:
            self.assertNotIn("<script", note["bodyHtml"])
            self.assertNotIn("quizzes", note)
        self.assertEqual(re.findall(r'data-section="[^"]+">([^<]+)<', book),
                         ["通识专栏", "前沿实战卡片", "长期方法卡片", "每日精读记录"])

    def test_map_uses_card_headings_and_keeps_columns(self):
        files = lib.build(TEMPLATE, {FIRST.name: ORIGINAL}, self.notes)
        root = workbook(files)
        self.assertEqual(titles(root), ["通识专栏", "前沿实战卡片"])
        columns, cards = children(root)
        self.assertEqual(titles(columns), ["反事实因果推断"])
        self.assertEqual(titles(cards), list(guard.CARDS.values())[:-1])
        for key, node in zip(guard.CARDS, children(cards)):
            self.assertEqual(titles(node), re.findall(r"^#{2,3} (.+)$", self.notes[f"cards/{key}.md"], re.M))
        with ZipFile(io.BytesIO(files[lib.MAP])) as archive:
            self.assertIsNone(archive.testzip())

    def test_reject_private_links_quotes_and_headings(self):
        guard.check_note("cards/INDEX.md", "[公开来源](https://example.org/a)")
        for bad in ("__biz" + "=example", "chksm%3Dexample", "WR_" + "SKEY", "原文摘录",
                    "\n > 文字", "；", ";", "（说明）", "(补充)", "三大误区", "四条建议",
                    "# 甲与乙", "## 甲·乙", "### 甲：乙", "# 甲/乙", "## 甲—乙", "### 甲:乙"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                guard.check_note("cards/INDEX.md", bad)
        for bad in ("cards/extra.md", "digests/2026-02-30.md", "cards/raw.txt",
                    "cookies.json", "tmp/login_qr.png", "docs/raw/a.md", "sync_state.sqlite3"):
            with self.assertRaises(SystemExit):
                lib.check_path(bad)

    def test_long_ba_in_notes(self):
        for name, line in (
                ("digests/2026-12-30.md", "## 试试把每次要改的内容放在末尾"),
                ("cards/INDEX.md", "反复查同一份拍摄计划时，试试把每次要换的镜头编号放在末尾。"),
                ("cards/agent-engineering.md", "先把看不清哪只手拿剪刀的教程单独放好。"),
                ("cards/model-multimodal.md", "把上周反复看过的画面移到片头。")):
            with self.subTest(line=line), self.assertRaisesRegex(
                    SystemExit, "第 2 行.*先把核心动词挪到长对象前面"):
                guard.check_note(name, "先试一遍。\n" + line)

    def test_short_ba_and_early_verbs(self):
        for line in ("把菜名放在食谱前面。", "把旧的书单换掉。", "先把菜名放在食谱的第一页。",
                     "把菜名写好。每次要改的内容放在末尾。", "试试在末尾写下每次要改的内容。",
                     "再把提问指向的那一段找出来。", "有把握完成今天的任务就写下来。"):
            with self.subTest(line=line):
                guard.check_note("cards/INDEX.md", line)

    def test_standalone_link_signature(self):
        value = "aBcD0123" * 2
        guard.check_note("cards/INDEX.md", "?sn=" + value[:-1])
        for prefix in ("?sn=", "&sn=", "&amp;sn=", "%3Fsn%3D"):
            with self.subTest(prefix=prefix), self.assertRaises(SystemExit):
                guard.check_note("cards/INDEX.md", prefix + value)

    def test_no_private_cache_in_checkout(self):
        for path in ROOT.rglob("*"):
            if ".git" in path.relative_to(ROOT).parts:
                continue
            self.assertNotRegex(path.name.lower(), r"cookie|sqlite|\.db$|weread_auth|login_qr|^raw(?:[._-]|$)|wechat-sync")

    def test_private_cache_overlap_even_after_repunctuation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {guard.CONFIG: tmp + "/guard.json"}):
            directory = Path(tmp) / "wechat-sync"
            directory.mkdir()
            with self.assertRaises(SystemExit):
                guard.check_originals(self.notes, required=True)
            db = sqlite3.connect(directory / "sync_state.sqlite3")
            original = "春天播下的种子经过几场雨之后终于发芽了小朋友每天都去花园观察"
            with db:
                db.execute("CREATE TABLE articles(body text)")
                db.execute("INSERT INTO articles VALUES(?)", (original,))
            db.close()
            guard.check_originals(self.notes, required=True)
            with self.assertRaises(SystemExit):
                guard.check_originals({"cards/INDEX.md": "， ".join(original)}, required=True)

    def test_every_group_scans_notes_html_and_archive(self):
        terms = {key: "FictionalSecret_" + key for key in guard.REQUIRED_GROUPS}
        self.assertEqual(len(terms), 7)
        scanner = guard.Scanner(terms.values())
        for word in terms.values():
            for name in ("cards/INDEX.md", "digests/2026-12-25.md", lib.BOOK, lib.MAP):
                data = word.encode()
                if name == lib.MAP:
                    data = LocalProjectTests.archive("content.json", data)
                with self.subTest(group=word, name=name), self.assertRaises(SystemExit):
                    scanner.file(name, data)


class LocalProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.path = home / "project"
        self.path.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("GIT_", "PERSONAL_LIBRARY_"))}
        self.config = home / "guard.json"
        self.approvals = home / ".config/personal-learning-library/approved_commits.json"
        self.domain = "corp-" + "secret.example"
        self.account = "internal_" + "user_demo"
        self.company = "FakeCorp" + "Name"
        self.chinese = "虚构" + "测试公司"
        self.business = "MockSensitive" + "Business"
        self.config.write_text(json.dumps({
            "forbidden_terms": ["Fictional" + "Owner"], "domains": [self.domain],
            "accounts": [self.account, self.company, self.chinese], "business": [self.business],
            "systems": ["Sample" + "System"], "team": ["Example" + "Colleague"],
            "local_paths": ["/sample/" + "private-home"],
        }), encoding="utf-8")
        self.config.chmod(0o600)
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", HOME=str(home),
                        PERSONAL_LIBRARY_GUARD_CONFIG=str(self.config))
        for name in ("README.md", "scripts/build_library.py", "scripts/library_guard.py",
                     lib.TEMPLATE, ".githooks/pre-commit", ".githooks/pre-push"):
            (self.path / name).parent.mkdir(exist_ok=True)
            shutil.copy(ROOT / name, self.path / name)
        (self.path / "articles").mkdir()
        self.source = self.path / "articles/2026-12-24-002-第二篇文章.md"
        self.source.write_text(NEW, encoding="utf-8")
        self.git("init", "-q")
        self.git("config", "user.name", "Reader")
        self.git("config", "user.email", "reader@example.org")
        self.git("config", "core.hooksPath", ".githooks")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.path, env=self.env, check=True, capture_output=True)

    def build(self):
        subprocess.run([sys.executable, "scripts/build_library.py"], cwd=self.path,
                       env=self.env, check=True)
        return [hashlib.sha256((self.path / name).read_bytes()).hexdigest()
                for name in (lib.BOOK, lib.MAP, "docs/.nojekyll")]

    def test_build_stops_before_writing_private_inputs(self):
        for relative, value in (("articles/2026-12-24-002-第二篇文章.md", self.business.swapcase()),
                                ("README.md", self.chinese), (lib.TEMPLATE, self.company),
                                ("articles/2026-12-24-002-第二篇文章.md", json.dumps(self.chinese)),
                                ("articles/2026-12-24-002-第二篇文章.md", self.business[:3] + "\u200b" + self.business[3:])):
            with self.subTest(source=relative):
                path = self.path / relative
                original = path.read_bytes()
                path.write_bytes(original + b"\n" + value.encode())
                self.expect_build_failure(relative)
                path.write_bytes(original)

    def expect_build_failure(self, name):
        result = subprocess.run([sys.executable, "scripts/build_library.py"], cwd=self.path,
                                env=self.env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(name, result.stderr)
        self.assertIn("重新构建", result.stderr)
        for output in (lib.BOOK, lib.MAP, "docs/.nojekyll"):
            self.assertFalse((self.path / output).exists())

    def test_generated_book_and_map_are_checked_in_memory(self):
        # 这些字段只存在于生成结果，不在输入文章或模板中。
        original = json.loads(self.config.read_text(encoding="utf-8"))
        for name, term in ((lib.BOOK, '"issue": "第二期"'), (lib.MAP, "layoutEngineVersion")):
            with self.subTest(output=name):
                self.config.write_text(json.dumps(dict(original, business=[term])), encoding="utf-8")
                self.expect_build_failure(name)

    def push_check(self, refs=None, rejection=None):
        if refs is None:
            oid = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.path,
                                          env=self.env, text=True).strip()
            refs = f"refs/heads/main {oid} refs/heads/main {'0' * len(oid)}\n"
        # 模拟 Git 交给钩子的标准输入，不连接任何远端。
        result = subprocess.run([".githooks/pre-push", "origin", "unused"], input=refs,
                                cwd=self.path, env=self.env, text=True, capture_output=True, timeout=15)
        if rejection:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(rejection, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)

    def bypass_commit(self, message="sample", *args):
        self.git("add", ".")
        self.git("commit", "--no-verify", "-qm", message, *args)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.path,
                                       env=self.env, text=True).strip()

    def test_push_rejects_removed_history_even_if_already_on_remote(self):
        self.stage_library()
        self.git("commit", "-qm", "clean")
        self.approve(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.path, env=self.env, text=True).strip())
        self.push_check()
        note = self.path / ".gitignore"
        note.write_text(self.business.upper(), encoding="utf-8")
        previous = self.bypass_commit()
        note.unlink()
        current = self.bypass_commit("removed")
        self.push_check(f"refs/heads/main {current} refs/heads/main {previous}\n", "历史文件")

    def test_push_rejects_archived_content_in_merged_history(self):
        self.stage_library()
        self.git("commit", "-qm", "clean")
        self.git("branch", "base")
        self.git("checkout", "-qb", "side")
        self.git("rm", "-q", lib.MAP)
        old = self.path / lib.MAP
        old.write_bytes(self.archive("content.json", self.business.encode()))
        self.assertNotIn(self.business.encode(), old.read_bytes())
        self.bypass_commit()
        self.build()
        self.bypass_commit("restored")
        self.git("checkout", "-q", "base")
        self.git("merge", "--no-ff", "-qm", "merged", "side")
        self.push_check(rejection="压缩包条目内容包含办公信息")

    def test_push_rejects_author_path_and_private_key_on_other_ref(self):
        self.stage_library()
        clean = self.bypass_commit("clean")
        author = self.bypass_commit("author", "--allow-empty", "--author",
                                    f"{self.account} <reader@example.org>")
        self.git("checkout", "-q", "--detach", clean)
        (self.path / self.company).write_bytes(b"safe")
        path = self.bypass_commit("path")
        self.git("checkout", "-q", "--detach", clean)
        (self.path / ".gitignore").write_bytes(b"-----BEGIN " + b"PRIVATE KEY-----")
        key = self.bypass_commit("key")
        for oid, reason in ((author, "历史提交"), (path, "历史文件路径"), (key, "私钥头")):
            with self.subTest(problem=reason):
                self.push_check(f"refs/heads/main {clean} refs/heads/main {'0' * 40}\n"
                                f"refs/heads/other {oid} refs/heads/other {clean}\n", reason)

    def test_push_fails_closed_and_handles_deletions(self):
        self.stage_library()
        oid = self.bypass_commit("clean")
        self.push_check(f"(delete) {'0' * 40} refs/heads/old {oid}\n")
        self.push_check("bad input\n", "无法识别")
        self.config.unlink()
        self.env["PERSONAL_LIBRARY_SKIP_GUARD"] = "1"
        self.push_check(rejection="缺少本机私有配置")

    def test_repeatable_bytes(self):
        self.assertEqual(self.build(), self.build())

    def rejected(self, message):
        result = subprocess.run(["git", "commit", "-qm", "test"], cwd=self.path,
                                env=self.env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)

    def stage_library(self):
        self.build()
        self.git("add", ".")

    def approve(self, *oids):
        self.approvals.parent.mkdir(parents=True, exist_ok=True)
        records = {oid: {"reviewer": "Test Reviewer", "reviewed_at": "2026-12-23T12:00:00Z"}
                   for oid in oids}
        self.approvals.write_text(json.dumps({"approved": records}), encoding="utf-8")
        self.approvals.chmod(0o600)

    def test_approval_is_private_complete_and_commit_specific(self):
        self.stage_library()
        first = self.bypass_commit("first")
        self.push_check(rejection="独立审签")
        self.approve(first)
        self.push_check()
        self.approvals.chmod(0o644)
        self.push_check(rejection="0600")
        self.approvals.chmod(0o600)
        self.approvals.write_text(json.dumps({"approved": {first: {"reviewer": "x"}}}))
        self.push_check(rejection="独立审签")
        self.approve(first)
        second = self.bypass_commit("second", "--allow-empty")
        self.push_check(rejection="独立审签")
        refs = (f"refs/heads/main {first} refs/heads/main {'0' * 40}\n"
                f"refs/heads/other {second} refs/heads/other {first}\n")
        self.push_check(refs, "独立审签")
        self.approve(first, second)
        self.push_check(refs)

    def assert_config_denied(self, reason):
        result = subprocess.run([sys.executable, "scripts/build_library.py"], cwd=self.path,
                                env=self.env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(reason, result.stderr)
        self.rejected(reason)
        self.push_check(rejection=reason)

    def test_every_group_is_required_in_build_commit_and_push(self):
        self.stage_library()
        oid = self.bypass_commit()
        self.approve(oid)
        (self.path / "README.md").write_text("个人读书记录", encoding="utf-8")
        self.git("add", "README.md")
        self.env["PERSONAL_LIBRARY_SKIP_GUARD"] = "1"
        groups = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(len(groups), 7)
        for group in groups:
            for value in (None, []):
                with self.subTest(group=group, value=value):
                    changed = dict(groups)
                    if value is None:
                        del changed[group]
                    else:
                        changed[group] = value
                    self.config.write_text(json.dumps(changed), encoding="utf-8")
                    self.assert_config_denied("七类词表")
        self.config.write_text("{}", encoding="utf-8")
        self.assert_config_denied("无法读取或不完整")
        del self.env["PERSONAL_LIBRARY_GUARD_CONFIG"]
        self.assert_config_denied(".config/personal-learning-library/guard.json")

    def test_article_names_require_a_real_date_and_title(self):
        lib.check_path("articles/2028-02-29-020-为什么用两组对照？.md")
        for title in ("", " ", "---", "？？", " 题目", "题目 ", "题目.csv", "目录/题目"):
            with self.subTest(title=title), self.assertRaises(SystemExit):
                lib.check_path(f"articles/2026-12-23-003-{title}.md")

    def test_reject_unlisted_files_even_without_private_words(self):
        self.stage_library()
        clean = self.bypass_commit("clean")
        for name in ("docs/周报.csv", "docs/内容.json", "docs/a.md", "docs/图.png",
                     "docs/tmp/index.html", "extra.txt", "scripts/test.py",
                     "articles/2026-02-30-002-不存在的日期.md", "articles/2026-12-23-33-期号.md",
                     "articles/2026-12-23-003-附件.csv.md"):
            with self.subTest(path=name):
                target = self.path / name
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_text("simple text", encoding="utf-8")
                self.git("add", name)
                self.rejected("不在允许范围内")
                oid = self.bypass_commit()
                self.approve(oid)
                self.push_check(rejection="不在允许范围内")
                self.git("checkout", "-q", "--detach", clean)

    def test_reject_symlink_on_allowed_path(self):
        self.stage_library()
        link = self.path / lib.BOOK
        link.unlink()
        link.symlink_to("../README.md")
        self.git("add", lib.BOOK)
        self.rejected("普通文件")
        oid = self.bypass_commit()
        self.approve(oid)
        self.push_check(rejection="普通文件")

    def test_reject_office_identity(self):
        self.stage_library()
        self.git("config", "user.email", "reader@" + self.domain.upper())
        self.rejected("提交身份")
        self.git("config", "user.email", "reader@example.org")
        for name in (self.account.upper(), self.chinese, self.company.lower()):
            self.git("config", "user.name", name)
            self.rejected("提交身份")
        self.git("config", "user.name", "Reader")
        self.env["GIT_AUTHOR_NAME"] = self.account
        self.rejected("提交身份")

    def test_reject_staged_bytes_and_reversible_words(self):
        self.stage_library()
        note = self.path / ".gitignore"
        for text in ("reader@" + self.domain, "https://a." + self.domain.upper() + "/",
                     self.chinese, self.company.swapcase(), self.account.upper(),
                     self.domain.encode().hex(), base64.b64encode(self.account.encode()).decode()):
            with self.subTest(text=text):
                note.write_text(text, encoding="utf-8")
                self.git("add", ".gitignore")
                note.write_text("安全文本", encoding="utf-8")
                self.rejected("暂存文件内容包含办公信息")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "clean")

    def test_repository_files_do_not_embed_guard_words(self):
        # 在临时仓库复查所有受版本管理的文件，仅注入虚构词表。
        names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT, env=self.env)
        for raw in names.split(b"\0"):
            if not raw:
                continue
            name = os.fsdecode(raw)
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, target)
            # 即使临时配置不知道旧域名，也能发现写死的十六进制或 Base64 域名。
            tokens = re.findall(rb"""["']([a-zA-Z0-9+/_=-]{8,})["']""", target.read_bytes())
            for token in tokens:
                decoded = []
                if re.fullmatch(rb"(?:[a-fA-F0-9]{2})+", token):
                    decoded.append(bytes.fromhex(token.decode()))
                try:
                    decoded.append(base64.urlsafe_b64decode(token + b"==="))
                except ValueError:
                    pass
                for value in decoded:
                    if re.fullmatch(rb"(?:[a-z0-9-]+\.)+[a-z]{2,}", value, re.I):
                        self.fail(f"{name} 中发现可逆编码的域名，请移到仓库外的私有配置中")
        self.source.unlink()
        self.git("add", ".")
        self.git("commit", "-qm", "whole project")
        # 老文件中的可逆编码也必须在下一次只改说明文件时被查出。
        forbidden = "other" + ".example"
        old = self.path / ".gitignore"
        old.write_text(forbidden.encode().hex(), encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "old data")
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["domains"].append(forbidden)
        self.config.write_text(json.dumps(config), encoding="utf-8")
        (self.path / "README.md").write_text("新说明", encoding="utf-8")
        self.git("add", "README.md")
        self.rejected("暂存文件内容包含办公信息")

    def test_reject_forbidden_path(self):
        self.stage_library()
        for relative in (self.account + ".txt", self.company.upper() + "/safe.md"):
            path = self.path / relative
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"")
            self.git("add", relative)
            self.rejected("暂存文件路径包含办公信息")
            self.git("rm", "-fq", relative)

    def test_reject_private_key_headers(self):
        self.stage_library()
        for kind in ("", "OPENSSH ", "RSA ", "ENCRYPTED ", "EC "):
            header = "-----BEGIN " + kind + "PRIVATE KEY-----"
            (self.path / ".gitignore").write_text(header, encoding="utf-8")
            self.git("add", ".gitignore")
            self.rejected("私钥头")

    @staticmethod
    def archive(name, data):
        buffer = io.BytesIO()
        with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr(name, data)
        return buffer.getvalue()

    def test_reject_xmind_contents_and_nested_zip(self):
        self.stage_library()
        path = self.path / lib.MAP
        clean = path.read_bytes()
        email = ("reader@" + self.domain).encode()
        with ZipFile(path, "a", compression=ZIP_DEFLATED) as archive:
            archive.writestr("extra.json", email)
        self.assertNotIn(email, path.read_bytes())
        self.git("add", lib.MAP)
        path.write_bytes(clean)
        self.rejected("压缩包条目内容包含办公信息")
        self.git("add", lib.MAP)
        for name, value, expected in (
                (self.account + ".md", b"safe", "路径包含办公信息"),
                ("notes", email, "内容包含办公信息"),
                ("notes", b"-----BEGIN " + b"RSA PRIVATE KEY-----", "私钥头")):
            package = self.archive("inner.zip", self.archive(name, value))
            path.write_bytes(package)
            self.git("add", lib.MAP)
            self.rejected(expected)

    def test_unstaged_files_do_not_change_the_build(self):
        self.stage_library()
        for name in ("scripts/build_library.py", lib.TEMPLATE, "README.md"):
            with (self.path / name).open("a", encoding="utf-8") as f:
                f.write("\n\n")
        self.source.write_text("未暂存的草稿", encoding="utf-8")
        (self.path / lib.MAP).write_bytes(b"changed")
        self.git("commit", "-qm", "consistent snapshot")

    def test_only_staged_inputs_and_outputs_count(self):
        self.stage_library()
        self.git("commit", "-qm", "initial")
        for name, extra in (("scripts/build_library.py", '\n(ROOT / "docs/index.html").write_bytes(b"x")\n'),
                            (lib.TEMPLATE, "\n<!-- changed -->\n"),
                            ("docs/.nojekyll", "outdated"), (lib.BOOK, "outdated")):
            with self.subTest(name=name):
                path = self.path / name
                original = path.read_bytes()
                path.write_bytes(original + extra.encode())
                self.git("add", name)
                path.write_bytes(original)
                self.rejected("请先运行 python3 scripts/build_library.py")
                self.git("restore", "--staged", name)
        with ZipFile(self.path / lib.MAP, "a") as archive:
            archive.writestr("extra", "stale")
        self.git("add", lib.MAP)
        self.rejected("请先运行 python3 scripts/build_library.py")
        self.git("restore", "--staged", lib.MAP)
        self.git("rm", "-q", "docs/.nojekyll")
        self.rejected("请先运行 python3 scripts/build_library.py")

    def test_staged_notes_are_checked_and_rebuilt(self):
        for folder in ("cards", "digests"):
            shutil.copytree(ROOT / folder, self.path / folder)
        self.stage_library()
        self.git("commit", "-qm", "cards")
        note = self.path / "cards/INDEX.md"
        clean = note.read_text()
        for bad, reason in [("原文摘录", "引文"), (self.business, "办公信息"),
                            ("把每次要改的内容放在末尾。", "先把核心动词挪到长对象前面"),
                            ("试着换一个例子。", "请先运行")]:
            note.write_text(clean + bad)
            self.git("add", "cards")
            note.write_text(clean)
            self.rejected(reason)

    def test_reject_stale_index_even_after_local_build(self):
        self.build()
        self.git("add", ".")
        self.git("commit", "-qm", "initial")
        self.source.write_text(NEW.replace("选择偏差", "抽样偏差"), encoding="utf-8")
        self.git("add", "articles")
        self.build()
        hint = "请先运行 python3 scripts/build_library.py 更新电子书网页和脑图后再提交"
        self.rejected(hint)
        self.git("add", lib.BOOK)
        self.rejected(hint)
        self.git("restore", "--staged", lib.BOOK)
        self.git("add", lib.MAP)
        self.rejected(hint)
        self.git("add", lib.BOOK)
        self.source.write_text(NEW, encoding="utf-8")
        self.git("commit", "-qm", "updated")
        self.git("rm", "-fq", "articles/2026-12-24-002-第二篇文章.md")
        self.rejected(hint)


if __name__ == "__main__":
    unittest.main()
