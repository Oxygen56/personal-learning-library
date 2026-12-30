"""电子书、暂存快照和推送历史共用的本机隐私检查。"""
import base64
from datetime import date
import html
import io
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
import sys
import unicodedata
from urllib.parse import unquote
import zipfile

CONFIG = "PERSONAL_LIBRARY_GUARD_CONFIG"
DEFAULT = "~/.config/personal-learning-library/guard.json"
# accounts 覆盖公司名称和办公账号，forbidden_terms 单独存放本人姓名。
REQUIRED_GROUPS = {"domains", "accounts", "systems", "business", "team", "local_paths", "forbidden_terms"}
APPROVALS = "~/.config/personal-learning-library/approved_commits.json"
PRIVATE = re.compile(rb"-----BEGIN\s+(?:[A-Z0-9_-]+\s+)*PRIVATE\s+KEY-----", re.I)
FILES = {
    "README.md", ".gitignore", ".githooks/pre-commit", ".githooks/pre-push",
    "scripts/build_library.py", "scripts/library_guard.py", "scripts/book_template.html",
    "tests/test_build_library.py", "docs/index.html", "docs/.nojekyll", "个人学习库全景脑图.xmind",
}
CARDS = {"agent-engineering": "智能体工程实践", "model-multimodal": "前沿模型实测手艺",
         "industry-cognition": "行业周期洞察", "INDEX": "跨场景知识总览"}
FILES.update(f"cards/{key}.md" for key in CARDS)
DIGEST = re.compile(r"digests/([0-9]{4}-[0-9]{2}-[0-9]{2})\.md")
DIRECTORIES = {name.split("/")[0] for name in FILES if "/" in name} | {"articles", "digests"}
ARTICLE = re.compile(
    r"articles/([0-9]{4}-[0-9]{2}-[0-9]{2})-[0-9]{3}-"
    r"(?! )(?=[^./]*[一-鿿A-Za-z0-9])[一-鿿A-Za-z0-9，。！？、（）《》「」“”‘’％%() _-]+(?<! )\.md"
)


def check_path(name, mode=b"100644"):
    if mode == b"040000" and name in DIRECTORIES:
        return
    if mode not in (b"100644", b"100755"):
        sys.exit(f"路径 {name} 不在允许范围内，只能提交指定目录和普通文件。")
    if name in FILES:
        return
    match = ARTICLE.fullmatch(name) or DIGEST.fullmatch(name)
    if match:
        try:
            date.fromisoformat(match[1])
            return
        except ValueError:
            pass
    sys.exit(f"路径 {name} 不在允许范围内，请移出仓库或按日期、三位期号和标题命名文章。")


def config_path():
    return Path(os.environ.get(CONFIG, DEFAULT)).expanduser().absolute()


def load_terms():
    path = config_path()
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(config, dict) or not REQUIRED_GROUPS <= config.keys():
            raise ValueError
        terms = set()
        for group in config.values():
            if not isinstance(group, list) or not group:
                raise ValueError
            for word in group:
                if not isinstance(word, str) or not normalized(word).strip():
                    raise ValueError
                terms.add(word.strip())
        return terms
    except FileNotFoundError:
        sys.exit(f"缺少本机私有配置 {path}，请先配置七类词表。")
    except (OSError, ValueError, TypeError):
        sys.exit(f"本机私有配置 {path} 无法读取或不完整，请检查七类词表是否都有有效内容。")


def check_approvals(commits):
    if not commits:
        return
    path = Path(APPROVALS).expanduser()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600):
                sys.exit("审签文件必须是本机当前用户所有、权限为 0600 的普通文件。")
            approved = json.load(source)["approved"]
        if not isinstance(approved, dict):
            raise ValueError
    except (OSError, KeyError, ValueError, TypeError):
        sys.exit(f"缺少有效的独立审签记录 {path}，请先完成脱敏审查。")
    for sha in commits:
        record = approved.get(sha)
        if not isinstance(record, dict) or not all(
                isinstance(record.get(k), str) and record[k].strip()
                for k in ("reviewer", "reviewed_at")):
            sys.exit(f"提交 {sha} 未登记独立审签记录，请先完成脱敏审查。")


def normalized(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


def decoded_text(text):
    # 还原常见的网页实体、网址转义和 JSON 字符转义，避免输出中藏着可见的禁用词。
    text = html.unescape(unquote(text, errors="replace"))
    return re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), text)


WINDOW = 24
SECRET = re.compile(r"(?:__biz|chksm|pass_ticket|appmsg_token|wxtoken|authkey)\s*=|[?&]sn=[0-9a-fA-F]{16,}|wr_(?:skey|vid|rt)\b|mp\.weixin\.qq\.com|(?:set-)?cookie\s*:", re.I)
HEAD = re.compile(r"[·/／：:—–与]|\-{2,}")
COUNT = re.compile(r"(?:[二三四五六七八九十两]+|[2-9]\d*)\s*(?:大|条|项|个步骤|种方法)(?!样本)")
# 只匹配同一分句内的常见动作。“把”后已经出现“放在”等动作时，后面的“的”属于地点等补充说明。
LONG_BA = re.compile(
    r"把(?!握)(?:(?!放在|放到|写在|写到|移到|交给|发给|换成|改成|把)\w){4,}?的"
    r"(?P<object>[^\W把]+?)(?:[放写移挪改换留删加交发送找存贴排抄记拿收取]|"
    r"保存|整理|标出|列出|核对|提交|检查|上传|下载|复制|合并|拆开|补上|提前|重新)"
)


def check_note(name, text, *, check_word_order=True):
    clean = normalized(decoded_text(decoded_text(text)))
    if SECRET.search(clean) or re.search(r"原文\s*摘录|^\s*>|<blockquote\b", clean, re.M):
        sys.exit(f"{name} 含私密参数或引文，请只写自己的理解。")
    for number, line in enumerate(text.splitlines(), 1):
        line = re.sub(r"\[([^\]]+)\]\(https://[^\s()]+(?:\([^()]*\)[^\s()]*)*\)", r"\1", line.strip())
        if line.startswith("#") and HEAD.search(line):
            sys.exit(f"{name} 请给标题保留一个完整的短句。")
        if re.search(r"[;；()（）]", line) or COUNT.search(line):
            sys.exit(f"{name} 请用独立短句，列举时省去总数。")
        if check_word_order:
            for match in LONG_BA.finditer(line):
                # “那一段”一类简短指代没有再接名词。
                if not re.fullmatch(r"[这那]一[个段份张篇件本次页条]", match["object"]):
                    sys.exit(f"{name} 第 {number} 行的把字句太长。请先把核心动词挪到长对象前面。")


def compact(text):
    return "".join(c for c in normalized(text) if c.isalnum())


def check_originals(notes, required=False):
    if not notes:
        return
    # 只在本机读取临时缓存。先为短小的个人笔记建立索引，随后逐篇扫描原文。
    database = config_path().parent / "wechat-sync" / "sync_state.sqlite3"
    if not database.is_file() and not required:
        return
    if database.is_symlink() or not database.is_file():
        sys.exit("找不到本机原文缓存，请先核对抓取结果。")
    windows = {}
    for name, text in notes.items():
        value = compact(text)
        windows.update((value[i:i + WINDOW], name) for i in range(len(value) - WINDOW + 1))
    db = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    try:
        found = False
        for body, in db.execute("SELECT body FROM articles WHERE body IS NOT NULL"):
            found = True
            value = compact(body)
            for i in range(len(value) - WINDOW + 1):
                name = windows.get(value[i:i + WINDOW])
                if name:
                    sys.exit(f"{name} 有连续文字和原文重复，请消化后重写。")
        if required and not found:
            sys.exit("没有可比对的原文，请先核对抓取结果。")
    finally:
        db.close()


class Scanner:
    def __init__(self, terms):
        self.words = {normalized(word) for word in terms}
        if not self.words:
            sys.exit("词表为空，无法进行隐私检查。")
        # 同时拒绝把私有词表换成可逆编码后写回仓库。
        variants = {v.encode() for w in terms for v in (w, w.casefold(), w.upper())}
        self.hex_words = {v.hex().encode() for v in variants}
        self.encoded = {encode(v).rstrip(b"=") for v in variants
                        for encode in (base64.b64encode, base64.urlsafe_b64encode)}

    def check(self, data, location):
        if PRIVATE.search(data.replace(b"\0", b"")):
            sys.exit(f"{location}包含私钥头，请移除私钥后再提交。")
        text = data.decode("utf-8", "surrogateescape").replace("\0", "").casefold()
        if b"\0" in data:
            for encoding in ("utf-16-le", "utf-16-be"):
                text += "\n" + data.decode(encoding, "ignore").casefold()
        text = normalized(text)
        if any(marker in text for marker in ("&", "%", "\\u")):
            text += "\n" + normalized(decoded_text(text))
        lower = data.lower()
        if (any(word in text for word in self.words)
                or any(word in lower for word in self.hex_words)
                or any(word in data for word in self.encoded)):
            sys.exit(f"{location}包含办公信息，请删除或改写相关内容，重新构建后再提交。")

    def file(self, name, data, location="暂存文件"):
        self.check(os.fsencode(name), location + "路径")
        stream = io.BytesIO(data)
        if name.casefold().endswith((".zip", ".xmind")) or zipfile.is_zipfile(stream):
            self.archive(stream, location)
        self.check(data, location + "内容")
        if name.startswith(("cards/", "digests/")):
            # 文件扫描也会读到历史版本。新语序规则由构建和提交前的暂存区重建在解析当前笔记时执行。
            check_note(name, data.decode("utf-8"), check_word_order=False)
        if name.endswith((".html", ".json")) and SECRET.search(normalized(decoded_text(data.decode("utf-8", "ignore")))):
            sys.exit(f"{location}含私密链接或登录信息，请移除。")

    def archive(self, stream, location):
        try:
            with zipfile.ZipFile(stream) as archive:
                for item in archive.infolist():
                    self.file(item.orig_filename, archive.read(item), location + "的压缩包条目")
        except (zipfile.BadZipFile, RuntimeError, OSError, ValueError):
            sys.exit(f"{location}的压缩包无法完整检查，请移除损坏或加密的文件再提交。")
