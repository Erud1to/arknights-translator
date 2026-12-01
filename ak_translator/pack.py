"""번역 묶음: 공식 번역이 없는 게임 글의 번역을 배포자가 미리 만들어 나눠 주는 것.

사용자가 번역기 키를 받지 않아도 대부분의 화면이 바로 번역되게 한다. 프로그램은 화면 글자를 게임 데이터
원문에 맞춰 찾으므로, 원문 → 번역문 표만 있으면 된다.

  pack/manifest.json   버전, 만든 게임 데이터 커밋, 파일마다 줄 수와 sha256
  pack/<분류>.tsv      한 줄에 '원문<TAB>번역문'. '#' 로 시작하는 줄은 설명
  pack/notices.json    게임 공지·패치노트를 배포자가 번역해 둔 것 (tools/notice_pack.py, 소식 창이 쓴다).
                       manifest 의 'files' 가 아니라 최상위 'notices' 항목에 적는다. v0.9.4 까지의 프로그램과 번역
                       저장소의 refresh_manifest.py(GitHub Action)는 'files' 의 이름을 모두 TSV 로 보므로, 거기에 넣으면
                       Action 이 형식 오류로 실패한다. 최상위 새 키는 예전 프로그램이 읽지 않고 그대로 둔다.

TSV 는 사람이 읽고 고쳐 보낼(Pull Request) 수 있게 원문 순서로 정렬해 둔다. 탭·줄바꿈·역슬래시는 \\t \\n \\r \\\\ 로,
원문이 '#' 로 시작하면 \\# 으로 적는다.
찾는 순서는 resolver 가 정한다: 내 용어집 → 공식 번역 → 번역 묶음 → 번역캐시 → 기계 번역.
"""
from __future__ import annotations

import collections
import difflib
import hashlib
import json
import os
import re
import threading
import urllib.parse
import urllib.request

from . import textnorm as tn

FORMAT = 1
MANIFEST = "manifest.json"
NAMES = "names"         # 오퍼레이터 이름 분류 (names.tsv)
NOTICES = "notices"     # manifest 최상위 키: {"file": NOTICES_FILE, "sha256", "count", "updated"}
NOTICES_FILE = "notices.json"
NOTICES_FORMAT = 1
USER_AGENT = "ArknightsTranslatorOverlay/1.0 (translation pack)"
ISSUE_TEMPLATE = "mistranslation.yml"   # 번역 저장소의 오역 제보 양식
REPORT_MAX = 1500                        # 칸마다 넣을 글자 수 상한 (주소가 너무 길면 브라우저가 못 연다)
FUZZY_MIN = 20          # 이보다 짧은 숫자 틀은 비슷한 것으로 고르지 않는다 (글자 하나 차이로 뜻이 바뀐다)
FUZZY_RATIO = 0.9       # 화면 글자와 틀 원문이 이만큼 같아야 한다 (75자 설명에서 몇 자 놓친 정도)
FUZZY_MARGIN = 0.01     # 둘째로 비슷한 틀과 이만큼은 차이 나야 한다
NOISE_SLOTS = 2         # noisy_template: 틀에 없는 화면 숫자(따옴표·쉼표를 숫자로 읽은 것)를 이만큼까지 건너뛴다
WITHIN_MIN = 12         # 잘린 문단 찾기: 이 길이 이상인 줄만 (resolver.WITHIN_MIN 과 같게)


def _slots_align(sm: difflib.SequenceMatcher) -> bool:
    """sm 이 견준 두 틀 키(sm.a, sm.b)의 숫자 자리(#)가 하나하나 같은 자리에 맞서는가. 개수만 같고 자리가 밀리면 숫자가
    엉뚱한 칸에 들어간다: OCR 이 '攻击力+60%' 를 '攻击力1+60%' 로 읽고 끝의 '2秒' 를 놓쳐 '공격력 +1 … 재능 효과 60%배'
    가 됐다 (2026-11-08)."""
    tk, cand = sm.a, sm.b
    matched = sum(tk[i:i + n].count(tn.SLOT) for i, _j, n in sm.get_matching_blocks())
    return matched == tk.count(tn.SLOT) == cand.count(tn.SLOT)


def escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace("\t", "\\t")
            .replace("\n", "\\n").replace("\r", "\\r"))


def unescape(text: str) -> str:
    out, i = [], 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            out.append({"t": "\t", "n": "\n", "r": "\r"}.get(text[i + 1], text[i + 1]))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def read_tsv(path: str) -> list[tuple[str, str]]:
    rows = []
    # 줄은 \n 으로만 나눈다. 예전 묶음에 날것으로 들어간 \r 이 줄을 끊지 않게
    with open(path, encoding="utf-8-sig", newline="\n") as f:
        for line in f:
            line = line.rstrip("\r\n")
            if not line or line.startswith("#") or "\t" not in line:
                continue
            zh, ko = line.split("\t", 1)
            rows.append((unescape(zh), unescape(ko)))
    return rows


def write_tsv(path: str, rows, title: str) -> None:
    """원문 키 순서로 정렬해 쓴다. 다음 판과 견줄 때 바뀐 줄만 보이게."""
    ordered = sorted(rows, key=lambda r: tn.key(r[0]))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"# {title}\n# 원문\t번역문\n")
        for zh, ko in ordered:
            key = escape(zh)
            if key.startswith("#"):         # 설명 줄로 읽히지 않게
                key = "\\" + key
            f.write(f"{key}\t{escape(ko)}\n")
    os.replace(tmp, path)


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _gram_index(templates: dict) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for tk in templates:
        if len(tk) >= FUZZY_MIN:
            for g in {tk[i:i + 3] for i in range(len(tk) - 2)}:
                index.setdefault(g, []).append(tk)
    return index


class PackStore:
    """받아 둔 번역 묶음을 메모리 표로 올려 둔다."""

    def __init__(self, folder: str):
        self.folder = folder
        self._lock = threading.Lock()
        self._table: dict[str, tuple[str, str]] = {}    # 원문 키 -> (번역문, 분류)
        # 숫자 틀 (원문에 '{…}' 자리표시자가 있는 줄): 숫자를 '#' 으로 바꾼 키 -> (원문 틀, 번역 틀)
        self._templates: dict[str, tuple[str, str]] = {}
        # 오퍼레이터 이름 (names.tsv, 배포자가 손으로 정한 것): 원문 키 -> 이름. 같은 글자의 대사 줄('嘉辛塔？' → '자신타?')보다 먼저 쓴다
        self._names: dict[str, str] = {}
        self._grams: dict[str, list[str]] = {}          # 틀 키의 세 글자 조각 -> 틀 키 (비슷한 틀 찾기)
        self._long: list[str] = []                      # 긴 줄의 키 (잘린 문단 찾기)
        self.manifest: dict = {}
        self.load()

    def load(self) -> None:
        table, templates, names, manifest = {}, {}, {}, {}
        long_keys: set[str] = set()
        path = os.path.join(self.folder, MANIFEST)
        try:
            with open(path, encoding="utf-8") as f:
                manifest = json.load(f)
        except (OSError, ValueError):
            pass
        for name in (manifest.get("files") or {}):
            file_path = os.path.join(self.folder, name)
            if not name.endswith(".tsv") or not os.path.exists(file_path):
                continue
            category = os.path.splitext(name)[0]
            for zh, ko in read_tsv(file_path):
                k = tn.key(zh)
                if k and ko and category == NAMES:
                    names[k] = ko
                    continue
                if k and ko:
                    table.setdefault(k, (ko, category))
                    if len(k) >= WITHIN_MIN and "{" not in zh and "{" not in ko:
                        long_keys.add(k)       # 숫자 틀 줄은 잘린 문단 후보가 아니다 ('{0}' 가 화면에 뜬다)
                    if "{" in zh:
                        tk = tn.template_key(zh)
                        if tn.SLOT in tk:
                            templates.setdefault(tk, (zh, ko))
        with self._lock:
            self._table, self._templates, self._names, self.manifest = table, templates, names, manifest
            self._grams = _gram_index(templates)
            self._long = sorted(long_keys)

    def get(self, k: str) -> tuple[str, str] | None:
        return self._table.get(k)

    def templates_containing(self, tk: str, min_ratio: float) -> list[tuple[str, str]]:
        """(원문 틀, 번역 틀). 틀 키 안에 tk 가 통째로 들고 tk 가 그 틀의 min_ratio 이상인 틀 (잘린 스킬 설명용)."""
        top = len(tk) / min_ratio
        return [pair for ck, pair in self._templates.items() if len(tk) < len(ck) <= top and tk in ck]

    def containing(self, k: str, min_ratio: float) -> list[tuple[str, str, str]]:
        """(키, 번역문, 분류). 키 k 가 통째로 들어 있고 k 가 그 줄의 min_ratio 이상인 줄 (잘린 문단용)."""
        top = len(k) / min_ratio
        return [(ck, *self._table[ck]) for ck in self._long if len(k) < len(ck) <= top and k in ck]

    def name(self, k: str) -> str | None:
        """한국 서버에 없는 오퍼레이터의 이름 (영문 이름을 한국 서버 표기법으로 옮긴 것)."""
        return self._names.get(k)

    def template(self, tk: str) -> tuple[str, str] | None:
        """(원문 틀, 번역 틀). tk 는 textnorm.template_key."""
        return self._templates.get(tk)

    def similar_template(self, tk: str) -> tuple[str, str] | None:
        """OCR 이 몇 글자 놓친 긴 숫자 틀 ('…飞行敌人缚地22秒…' 을 '…飞敌缚地22秒…' 로 읽었다).
        PaddleOCR 은 밑줄 친 낱말이 든 줄에서 같은 글자를 자르는 폭에 따라 빠뜨리기도 하고 안 빠뜨리기도 했다.
        숫자 자리 수가 같고 거의 같은 틀이 하나뿐일 때만 준다."""
        if len(tk) < FUZZY_MIN:
            return None
        grams = {tk[i:i + 3] for i in range(len(tk) - 2)}
        votes = collections.Counter()
        index = self._grams
        for g in grams:
            votes.update(index.get(g, ()))
        best, best_score, second = None, 0.0, 0.0
        best_sm = None
        slots = tk.count(tn.SLOT)
        for cand, n in votes.most_common(8):
            if n < len(grams) * 0.5:
                break
            if cand.count(tn.SLOT) != slots or not 0.8 <= len(cand) / len(tk) <= 1.25:
                continue
            sm = difflib.SequenceMatcher(None, tk, cand, autojunk=False)
            score = sm.ratio()
            if score > best_score:
                best, best_score, second, best_sm = cand, score, best_score, sm
            elif score > second:
                second = score
        if best is None or best_score < FUZZY_RATIO or best_score - second < FUZZY_MARGIN:
            return None
        # ratio() 가 이미 구해 둔 맞는 조각을 그대로 쓴다
        if not _slots_align(best_sm):
            return None
        return self._templates.get(best)

    def noisy_template(self, tk: str, max_noise: int = NOISE_SLOTS) -> tuple[str, str, list[int]] | None:
        """(원문 틀, 번역 틀, 틀의 숫자 자리마다 맞서는 화면 숫자 번호). 화면에 틀에 없는 숫자가 끼어 있는 긴 숫자 틀용.

        위수협의 라이타니엔 설명: OCR 이 줄 끝 '召唤“一' 를 '召唤66', '”，在场时' 를 '”，9在场时' 로 읽고 다음 줄의 '“一' 를
        놓쳐, 숫자 자리 수가 틀과 달라 similar_template 이 고르지 못했다. 틀 키와 화면 키를 글자 단위로 맞대어
          - 틀의 고정 글자(숫자 자리 밖)가 양쪽 모두 FUZZY_RATIO 이상 맞고,
          - 틀의 숫자 자리가 하나도 빠짐없이 화면 숫자 자리와 같은 자리에서 맞서고,
          - 틀과 맞서지 않는 화면 숫자가 max_noise 개 이하이며,
          - 둘째로 비슷한 틀과 FUZZY_MARGIN 이상 차이 날 때만 준다.
        어떤 화면 숫자를 헛것으로 볼지는 부르는 쪽이 정한다 (resolver 는 따옴표·쉼표를 읽은 6·9·66·99 만 받는다)."""
        if len(tk) < FUZZY_MIN or tn.SLOT not in tk:
            return None
        grams = {tk[i:i + 3] for i in range(len(tk) - 2)}
        votes = collections.Counter()
        for g in grams:
            votes.update(self._grams.get(g, ()))
        slots = tk.count(tn.SLOT)
        fixed_s = len(tk) - slots
        scored = []
        for cand, n in votes.most_common(8):
            if n < len(grams) * 0.5:
                break
            if not 0 < slots - cand.count(tn.SLOT) <= max_noise or not 0.8 <= len(cand) / len(tk) <= 1.25:
                continue
            sm = difflib.SequenceMatcher(None, tk, cand, autojunk=False)
            blocks = sm.get_matching_blocks()
            fixed_hit = sum(size - tk[i:i + size].count(tn.SLOT) for i, _j, size in blocks)
            fixed_c = len(cand) - cand.count(tn.SLOT)
            score = min(fixed_hit / max(1, fixed_s), fixed_hit / max(1, fixed_c))
            pick = {}      # 틀 키 안 숫자 자리 위치 → 화면 숫자 번호
            for i, j, size in blocks:
                for d in range(size):
                    if tk[i + d] == tn.SLOT:
                        pick[j + d] = tk[:i + d].count(tn.SLOT)
            order = [pick.get(p) for p, ch in enumerate(cand) if ch == tn.SLOT]
            if None in order:
                continue        # 틀의 숫자 자리 하나가 화면 숫자와 맞서지 않는다 → 숫자를 어디에 넣을지 모른다
            scored.append((score, cand, order))
        if not scored:
            return None
        scored.sort(key=lambda s: -s[0])
        best_score, best, order = scored[0]
        second = scored[1][0] if len(scored) > 1 else 0.0
        if best_score < FUZZY_RATIO or best_score - second < FUZZY_MARGIN:
            return None
        zh, ko = self._templates[best]
        return zh, ko, order

    def __len__(self) -> int:
        return len(self._table)

    @property
    def version(self) -> str:
        return str(self.manifest.get("version") or "")


def report_url(base_url: str, fields: dict[str, str]) -> str | None:
    """번역 저장소의 '오역 제보' 이슈 쓰기 화면 주소 (칸을 미리 채운다). 묶음 주소가 GitHub 이 아니면 None.

    묶음 주소는 'https://raw.githubusercontent.com/<계정>/<저장소>/<가지>/' 꼴이다. fields 의 이름은 번역 저장소의
    .github/ISSUE_TEMPLATE/mistranslation.yml 칸 id 와 같다 (zh, ko, source, version). 제출은 사용자가 브라우저에서 한다.
    """
    m = re.match(r"https?://(?:raw\.githubusercontent\.com|github\.com)/([\w.-]+)/([\w.-]+)", (base_url or "").strip())
    if not m:
        return None
    owner, repo = m.group(1), m.group(2).removesuffix(".git")
    query = {"template": ISSUE_TEMPLATE, "title": "[오역] " + fields.get("zh", "")[:30]}
    query.update({k: v[:REPORT_MAX] for k, v in fields.items() if v})
    return f"https://github.com/{owner}/{repo}/issues/new?" + urllib.parse.urlencode(query)


def remote_version(base_url: str, timeout: float = 10.0) -> str:
    """배포처 묶음의 버전. 새 판이 있는지 알리는 데만 쓴다."""
    data = json.loads(_get(base_url.rstrip("/") + "/" + MANIFEST, timeout).decode("utf-8"))
    return str(data.get("version") or "")


def fetch(base_url: str, folder: str, timeout: float = 30.0) -> tuple[str, list[str]]:
    """배포처에서 새 번역 묶음을 받는다. (새 버전, 바뀐 파일들). 이미 최신이면 바뀐 파일이 없다.

    manifest 를 먼저 받아 sha256 이 다른 파일만 받고, 받은 파일의 sha256 을 확인한 뒤 바꿔 끼운다.
    하나라도 어긋나면 아무것도 바꾸지 않는다.
    """
    base = base_url.rstrip("/") + "/"
    remote = json.loads(_get(base + MANIFEST, timeout).decode("utf-8"))
    if int(remote.get("format", 0)) > FORMAT:
        raise ValueError("이 프로그램보다 새 형식의 번역 묶음입니다. 프로그램을 업데이트하세요.")
    os.makedirs(folder, exist_ok=True)
    local = {}
    try:
        with open(os.path.join(folder, MANIFEST), encoding="utf-8") as f:
            local = json.load(f).get("files") or {}
    except (OSError, ValueError):
        pass
    staged = []
    for name, info in (remote.get("files") or {}).items():
        if os.path.basename(name) != name or not name.endswith(".tsv"):
            continue    # 다른 폴더로 쓰게 하는 이름은 받지 않는다
        target = os.path.join(folder, name)
        if (local.get(name) or {}).get("sha256") == info.get("sha256") and os.path.exists(target):
            continue
        data = _get(base + name, timeout)
        if hashlib.sha256(data).hexdigest() != info.get("sha256"):
            raise ValueError(f"{name} 의 내용이 목록과 다릅니다 (받는 도중 바뀌었거나 깨졌습니다).")
        staged.append((target, data))
    for target, data in staged:
        with open(target + ".tmp", "wb") as f:
            f.write(data)
    for target, _data in staged:
        os.replace(target + ".tmp", target)
    try:    # 공지 번역은 덤이다. 못 받아도 번역 묶음 받기는 그대로 끝낸다 (소식 창이 열 때 다시 받아 본다)
        _update_notices(base, folder, remote, timeout)
    except Exception:
        pass
    with open(os.path.join(folder, MANIFEST + ".tmp"), "w", encoding="utf-8") as f:
        json.dump(remote, f, ensure_ascii=False, indent=2)
    os.replace(os.path.join(folder, MANIFEST + ".tmp"), os.path.join(folder, MANIFEST))
    return str(remote.get("version") or ""), [os.path.basename(t) for t, _ in staged]


def notices_entry(manifest: dict) -> dict | None:
    """manifest 의 공지 번역 항목. 없거나 모양이 다르면 None."""
    entry = manifest.get(NOTICES) if isinstance(manifest, dict) else None
    if isinstance(entry, dict) and entry.get("file") == NOTICES_FILE and entry.get("sha256"):
        return entry
    return None


def _update_notices(base: str, folder: str, remote: dict, timeout: float) -> bool:
    """remote manifest 의 공지 번역이 내 파일과 다르면 받아 바꿔 끼운다. 바꿨으면 True. sha256 이 어긋나면 ValueError."""
    entry = notices_entry(remote)
    if entry is None:
        return False
    target = os.path.join(folder, NOTICES_FILE)
    if os.path.exists(target) and sha256(target) == entry["sha256"]:
        return False
    data = _get(base + NOTICES_FILE, timeout)
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError(f"{NOTICES_FILE} 의 내용이 목록과 다릅니다.")
    with open(target + ".tmp", "wb") as f:
        f.write(data)
    os.replace(target + ".tmp", target)
    return True


def fetch_notices(base_url: str, folder: str, timeout: float = 15.0) -> bool:
    """공지 번역만 새로 받는다 (소식 창이 공지 탭을 열 때). 새로 받았으면 True. 판 번호와 TSV 는 건드리지 않는다:
    공지만 바뀐 때는 번역 묶음 판을 올리지 않으므로 '새 번역 묶음' 알림·재시작 없이 여기서 받는다."""
    base = base_url.rstrip("/") + "/"
    remote = json.loads(_get(base + MANIFEST, timeout).decode("utf-8"))
    os.makedirs(folder, exist_ok=True)
    return _update_notices(base, folder, remote, timeout)


def load_notices(folder: str) -> dict[str, dict]:
    """{cid: 공지 번역}. 파일이 없거나 깨졌거나 이 프로그램보다 새 형식이면 빈 dict.

    공지 하나는 {"cid", "updatedAt", "category", "displayTime", "title": [원문, 번역], "header": [원문, 번역],
    "paragraphs": [[원문, 번역 또는 null], …], "links": [그림 주소…, jumpLink, bannerImageUrl]}. 문단은 소식 창의
    news.html_paragraphs 가 나눈 그대로이고 '[그림 n]' 은 links 의 n 번째를 가리킨다."""
    try:
        with open(os.path.join(folder, NOTICES_FILE), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("format", 0), int) or data.get("format", 0) > NOTICES_FORMAT:
        return {}
    out = {}
    for item in data.get("notices") or []:
        if isinstance(item, dict) and item.get("cid") is not None:
            out[str(item["cid"])] = item
    return out


def _get(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return resp.read()
