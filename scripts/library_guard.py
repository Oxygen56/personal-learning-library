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
DIRECTORIES = {name.split("/")[0] for name in FILES if "/" in name} | {"articles"}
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
    match = ARTICLE.fullmatch(name)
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

    def archive(self, stream, location):
        try:
            with zipfile.ZipFile(stream) as archive:
                for item in archive.infolist():
                    self.file(item.orig_filename, archive.read(item), location + "的压缩包条目")
        except (zipfile.BadZipFile, RuntimeError, OSError, ValueError):
            sys.exit(f"{location}的压缩包无法完整检查，请移除损坏或加密的文件再提交。")
