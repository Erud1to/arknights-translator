"""소식·이벤트 창. 오버레이가 아니라 따로 뜬 창에서 긴 글을 번역문으로 읽는다.

  이벤트   공식 DB 의 이벤트 묶음(groups 'act:<ID>', 시작 시각·신규 표시)에 든 글 가운데 번역 묶음과 같은 범위만 보인다
           (official.event_kinds·enemy_line_wanted): 작전 기믹·규칙, 적 이름·능력. 이벤트 화면 글(임무·상점·
           미니게임)·작전 분위기 글·작전 이름·아이템·구역·적 배경 이야기는 공식 번역이 있어도 숨긴다 (사용자 요청 2026-12-02).
           맵 표가 있는 새 DB(meta 'stage_links', build_db.STAGE_SCHEMA)면 기믹 줄 앞에 어느 맵의 것인지 적고
           ('[OS-EX-1 맑은 물을 마셔라 · 하드] 제한 조건: …'), 적은 그 이벤트 작전에 나오는 적을 이름·능력 순으로 보인다.
           옛 DB 면 글 모양으로만 나누고, 적은 목록 맨 위 '적 도감' 한 항목(묶음 'enemy' = 한국 서버에 없는 적)에 보인다.
           번역은 내 용어집 → 공식 → 번역 묶음 → 번역캐시 순서로 찾고, 없는 줄은 사용자가 누를 때만 기계 번역해
           번역캐시에 적는다 (오버레이와 같은 캐시라 게임 화면에도 바로 쓰인다).
           복각('act46sre')은 원본 이벤트('act46side')의 글을 합쳐 보인다 (rerun_origins). 공식 번역이 있는 글은
           meta 'tags_translated' 가 있는 DB 부터 tags 에 들어 있다 — 옛 DB 면 번역 없는 글만 보인다.
  공지     게임 클라이언트가 공지 창에 띄우는 공개 공지 목록(ak-webview.hypergryph.com, 로그인 없음).
           창을 열 때·'새로고침' 을 누를 때만 받는다. 번역은 배포자가 번역 묶음에 넣어 둔 공지 번역(pack/notices.json,
           tools/notice_pack.py)을 먼저 쓴다 — 같은 공지(cid+updatedAt)가 묶음에 있으면 본문을 받지도, 번역기를 부르지도
           않는다. 묶음에 없는 공지(배포자가 아직 안 돌린 새 공지)만 지금처럼 목록 제목과 고른 공지를 기계 번역하고,
           그 번역은 data/공지번역.json 에 따로 둔다 (번역캐시.md 는 번역 묶음 도구가 가져다 쓰므로 게임 글이 아닌
           문장을 섞지 않는다).
  붙여넣기 공지 사이트·커뮤니티 글을 붙여 넣어 같은 방식으로 번역한다 (공지 주소가 바뀌어도 쓸 수 있는 길).

네트워크·DB 일은 모두 뒤 스레드에서 하고, Tk 는 큐로 넘겨받아 주 스레드에서만 만진다.
"""
from __future__ import annotations

import datetime
import html
import json
import os
import queue
import re
import sqlite3
import threading
import time
import tkinter as tk
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html.parser import HTMLParser
from tkinter import font as tkfont
from tkinter import ttk

import requests
from PIL import Image, ImageTk

from . import capture, errlog, theme, version, winutil
from . import mt as mt_mod
from . import pack as pack_mod
from . import textnorm as tn
from .official import ENEMY_TABLE, GIMMICK_MARK, STAGE_TABLE, enemy_line_wanted, event_kinds

BULLETIN_LIST = "https://ak-webview.hypergryph.com/api/game/bulletinList?target=Windows"
BULLETIN_ITEM = "https://ak-webview.hypergryph.com/api/game/bulletin/{cid}"
HEADERS = {"User-Agent": version.USER_AGENT}     # 프로그램 이름만 밝힌다
CATEGORY = {1: "이벤트", 2: "시스템", 4: "소식"}
NOTICE_FILE = "공지번역.json"
MT_GAP = 0.25           # 기계 번역 요청 사이 간격 (초). resolver 의 뒤 번역 줄과 따로 돌아서 직접 띄운다
CHUNK = 600             # 한 번에 보내는 글자 수. 구글 무료 경로는 GET 이라 긴 글이 실패한다
SMALL_EVENT = 5         # 글이 이보다 적은 이벤트(출석·로그인)는 기본으로 숨긴다
SHORT = 14              # 이보다 짧고 문장 부호가 없는 줄은 이름·제목으로 보고 굵게 그린다
VIA_LABELS = {"official": "공식", "pack": "묶음", "user": "내 용어", "cache": "저장됨", "mt": "기계 번역",
              "same": "", "missing": "번역 없음"}
VIA_COLORS = dict(theme.SOURCE_COLORS, mt=theme.SOURCE_COLORS["cache"], missing=theme.ERROR)
ENEMY_TAG = "enemy"
ENEMY_LABEL = "적 도감"
SEC_GIMMICK, SEC_ENEMY = "작전 기믹 · 규칙", "적 이름 · 능력"
# 적 아이콘: 이벤트를 열 때 그 이벤트의 적 아이콘만 공개 저장소에서 받아 data/적아이콘 에 둔다 (프로그램·DB·배포판에는
# 넣지 않는다. 사용자 결정 2026-12-02). 이미 받은 것은 다시 받지 않고, 못 받으면 글만 보인다
ENEMY_ICON_URL = "https://raw.githubusercontent.com/yuanyan3060/ArknightsGameResource/main/enemy/{}.png"
ICON_DIR = "적아이콘"
ICON_SIZE = 52          # 원본 158x158 을 이 크기로 줄여 이름 줄 앞에 넣는다
ICON_WORKERS = 3        # 동시에 받는 수
ICON_MAX_BYTES = 2_000_000
_ENEMY_ID = re.compile(r"enemy_[0-9a-z_]+")
_SENTENCE_END = re.compile(r"(?<=[。！？；!?;])")
_SRE = re.compile(r"act:act(\d+)sre")      # 복각 이벤트 ID ('act46sre'). 원본은 'act46side'
_RERUN_MARK = re.compile(r"\s*[(（]\s*재개방\s*[)）]\s*$|\s+재개방$|\s*[·・]?\s*复刻$")


# ------------------------------------------------------------------ 데이터 (스레드에서 부른다)
@dataclass
class Event:
    tag: str
    name: str           # 보일 이름 (한국어가 없으면 중국어)
    zh_name: str
    start: int
    fresh: bool         # 한국 서버에 아직 없다 (복각이면 원본이 한국 서버에 없을 때만)
    count: int          # 보일 글 수 (복각이면 원본 글까지)
    origin: str = ""            # 복각이면 원본 이벤트 묶음 ('act:act46sre' → 'act:act46side')
    origin_name: str = ""
    origin_start: int = 0
    complete: bool = True       # DB 가 공식 번역 있는 이벤트 글까지 담고 있다 (옛 DB 면 False)


@dataclass
class Item:
    zh: str                     # 태그를 뗀 원문 (줄바꿈은 진짜 줄바꿈)
    official: str | None = None
    ko: str | None = None
    via: str = "missing"
    wanted: bool = True         # '빈 줄 기계 번역' 대상 (load_event 가 범위 안 글만 담으므로 지금은 늘 참)
    label: str = ""             # 줄 앞에 붙일 맵 표기 ('OS-EX-1 맑은 물을 마셔라 · 하드')
    bullet: bool | None = None  # None 이면 구역에 따라 (기믹 구역만 •). 적 능력 줄은 참
    enemy_id: str = ""          # 적 이름 줄이면 그 적 ID (아이콘을 이름 앞에 넣는다)


@dataclass
class EventDoc:
    event: Event
    sections: list[tuple[str, list[Item]]] = field(default_factory=list)
    story_files: int = 0


def _plain(text: str) -> str:
    """게임 글 표시용: 리치 태그를 떼고 글자 그대로의 '\\n' 을 줄바꿈으로."""
    return tn.strip_rich(text or "").replace("\\n", "\n").strip()


def _lines(text: str) -> list[str]:
    return [line for line in (text or "").replace("\\n", "\n").split("\n") if line.strip()]


def _connect(res) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{res.db.path}?mode=ro", uri=True)


def rerun_origins(groups: dict[str, tuple[str, int]]) -> dict[str, str]:
    """{복각 이벤트 묶음: 원본 이벤트 묶음}. groups 는 {묶음: (이름, 시작 시각)} (이벤트 묶음만).

    복각은 원본의 작전·글을 그대로 다시 쓰므로 제 글이 거의 없다. 원본은 이렇게 찾는다:
      1. ID: 'act46sre' → 'act46side' (그 묶음이 있으면). 2021-07 이후 복각은 모두 이것으로 찾힌다.
      2. 이름: '(재개방)'·'·复刻' 를 뗀 이름과 똑같은, 더 먼저 시작한 이벤트가 하나뿐이면 ('act5sre' → 'act11d0').
      3. 그래도 없으면 뗀 이름으로 끝나는 이벤트가 하나뿐이면 ('오리지늄 더스트' → '오퍼레이션 오리지늄 더스트').
    """
    def is_rerun(tag: str, name: str) -> bool:
        return bool(_SRE.fullmatch(tag) or _RERUN_MARK.search(name))

    out: dict[str, str] = {}
    for tag, (name, start) in groups.items():
        name = (name or "").strip()
        m = _SRE.fullmatch(tag)
        if not m and not _RERUN_MARK.search(name):
            continue
        if m and f"act:act{m.group(1)}side" in groups:
            out[tag] = f"act:act{m.group(1)}side"
            continue
        base = _RERUN_MARK.sub("", name).strip()
        if not base:
            continue
        earlier = {t: (n or "").strip() for t, (n, s) in groups.items()
                   if t != tag and (s or 0) < (start or 0) and not is_rerun(t, (n or "").strip())}
        same = [t for t, n in earlier.items() if n == base]
        if not same and len(base) >= 4:
            same = [t for t, n in earlier.items() if n.endswith(base)]
        if len(same) == 1:
            out[tag] = same[0]
    return out


def list_events(res) -> list[Event]:
    """이벤트 목록. 글 수(count)는 소식 창이 보이는 범위(작전 기믹·적 이름/능력)의 줄·적 수다."""
    db = _connect(res)
    try:
        groups = db.execute("SELECT tag, name, sort, fresh FROM groups WHERE tag LIKE 'act:%'").fetchall()
        rows = db.execute("SELECT g.tag, t.src, t.zh FROM tags g JOIN texts t ON t.k = g.k "
                          "WHERE g.tag LIKE 'act:%' OR g.tag = ?", (ENEMY_TAG,)).fetchall()
        try:
            complete = bool(db.execute("SELECT value FROM meta WHERE name = 'tags_translated'").fetchone())
        except sqlite3.Error:
            complete = False
        try:    # 맵 표가 있는 새 DB (build_db.STAGE_SCHEMA): 기믹은 작전 설명에서, 적은 작전에 나오는 적으로 센다
            linked = bool(db.execute("SELECT value FROM meta WHERE name = 'stage_links'").fetchone())
            stage_rows = db.execute("SELECT act, description FROM stages").fetchall() if linked else []
            foe_rows = db.execute("SELECT DISTINCT s.act, se.enemy_id FROM stage_enemies se JOIN stages s "
                                  "ON s.stage_id = se.stage_id").fetchall() if linked else []
        except sqlite3.Error:
            linked, stage_rows, foe_rows = False, [], []
    finally:
        db.close()
    info = {tag: (name or tag[4:], int(start or 0), bool(fresh)) for tag, name, start, fresh in groups}
    titles = {tn.key(name) for name, _s, _f in info.values()}
    keys: dict[str, set[str]] = {}          # 묶음 → 보일 줄 키
    if linked:
        gimmicks, _names = event_kinds((STAGE_TABLE, desc) for _act, desc in stage_rows)
        for tag, _src, _zh in rows:
            keys.setdefault(tag, set())     # 글이 있는 묶음은 보일 글이 없어도 목록에 남는다
        for act, desc in stage_rows:
            keys.setdefault(act, set()).update({tn.key(line) for line in _lines(desc)} & gimmicks)
        for act, enemy_id in foe_rows:
            keys.setdefault(act, set()).add("enemy:" + enemy_id)
        keys.pop(ENEMY_TAG, None)           # 적은 그 적이 나오는 이벤트 안에 보인다
    else:
        gimmicks, _names = event_kinds((src, zh) for tag, src, zh in rows if tag != ENEMY_TAG)
        for tag, src, zh in rows:
            lines = _lines(zh)
            if src == ENEMY_TABLE or tag == ENEMY_TAG:
                found = {tn.key(zh)} if len(lines) == 1 and enemy_line_wanted(zh) else set()
            else:
                found = {tn.key(line) for line in lines} & gimmicks
            keys.setdefault(tag, set()).update(found - titles - {""})    # 범위 밖 글뿐인 묶음도 남는다 (글 수 0)
    origins = rerun_origins({tag: (name, start) for tag, (name, start, _f) in info.items()})

    def shown(name: str) -> str:
        if tn.has_hangul(name):
            return name
        ko, _via = known(res, name)
        return ko or name

    out = []
    for tag, (name, start, fresh) in info.items():
        origin = origins.get(tag, "")
        if tag not in keys and origin not in keys:
            continue        # 글이 하나도 없는 이벤트는 예전처럼 목록에 넣지 않는다 (범위 밖 글뿐이면 글 수 0 으로 넣는다)
        own = keys.get(tag, set())
        count = len(own | keys.get(origin, set())) if origin else len(own)
        label = shown(name)
        origin_name = origin_start = ""
        if origin:
            o_name, origin_start, o_fresh = info[origin]
            origin_name = shown(o_name)
            if not tn.has_hangul(name) and tn.has_hangul(origin_name):
                # 한국 서버에 아직 없는 복각은 이름이 중국어뿐이다. 기계 번역('墟·复刻' → '시장·리메이크')보다
                # 공식 원본 이름이 낫다 → '폐허 (재개방)'
                label = f"{origin_name} (재개방)"
            fresh = fresh and o_fresh       # 원본이 한국 서버에 나왔으면 복각 글도 공식 번역이 있다
        out.append(Event(tag, label, name, start, fresh, count, origin, origin_name, int(origin_start or 0),
                         complete))
    out.sort(key=lambda e: e.start, reverse=True)
    if keys.get(ENEMY_TAG):
        out.insert(0, Event(ENEMY_TAG, ENEMY_LABEL, "", 0, True, len(keys[ENEMY_TAG]), complete=complete))
    return out


def known(res, zh: str, official: str | None = None, deep: bool = True) -> tuple[str | None, str]:
    """(번역, 출처). 오버레이와 같은 순서: 내 용어집 → 공식 → 번역 묶음 → 번역캐시. 여러 줄 글은 줄마다 다시 찾는다."""
    zh = _plain(zh)
    k = tn.key(zh)
    if not k or not tn.has_cjk(zh):
        return zh, "same"
    nick = res.cfg.get("nickname", "박사")
    found = res.user.get(k)
    if found:
        return found[0], "user"
    if official is None:
        try:
            _in_db, official = res.db.text_ko(zh)
        except sqlite3.Error:
            official = None
    if official and tn.has_hangul(official):
        return tn.display_ko(official, nick).strip(), "official"
    found = res.pack.get(k)
    if found:
        return tn.display_ko(found[0], nick).strip(), "pack"
    found = res.cache.get(k)
    if found:
        return found[0], "cache"
    lines = _lines(zh)
    if deep and len(lines) > 1:
        parts = [known(res, line) for line in lines]
        if all(ko for ko, _via in parts):
            order = ["missing", "cache", "pack", "official", "user", "same"]
            weakest = min((via for _ko, via in parts), key=lambda v: order.index(v) if v in order else 0)
            return "\n".join(ko for ko, _via in parts), weakest
    return None, "missing"


def load_event(res, event: Event) -> EventDoc:
    """이벤트 하나의 글 가운데 범위 안 글을 구역으로 나눈다: 작전 기믹·규칙 / 적 이름·능력.
    맵 표가 있는 새 DB 면 _stage_sections 가, 옛 DB 면 아래처럼 글 모양으로 나눈다.

    stage_table 은 작전 설명 전체(분위기 글 + 기믹 줄)와 그 줄 하나하나를 따로 담고 있다. 기믹은 여러 줄 글에서 첫 기믹
    표시 줄부터 끝까지를 줄마다 한 번씩만 모으고 ('<@lv.fs>附加条件：</>' 처럼 제목만 있는 줄은 다음 줄과 한 항목),
    같은 줄의 한 줄 글은 건너뛴다 (안 그러면 같은 기믹이 세 번씩 나온다). 분위기 줄·이벤트 화면 글 등은 보이지 않는다.
    """
    # 복각은 제 글(복각 임무·화면 글 몇 줄)에 원본 이벤트의 글(작전·기믹)을 합쳐 보인다
    tags = (event.tag, event.origin) if event.origin else (event.tag,)
    marks = ",".join("?" * len(tags))
    db = _connect(res)
    try:
        rows = db.execute(f"SELECT t.src, t.zh, t.ko FROM texts t WHERE t.k IN "
                          f"(SELECT k FROM tags WHERE tag IN ({marks})) ORDER BY t.id", tags).fetchall()
        story = db.execute(f"SELECT COUNT(*) FROM story_tags WHERE tag IN ({marks})", tags).fetchone()[0]
        linked = _stage_rows(db, tags) if event.tag != ENEMY_TAG else None
    finally:
        db.close()
    doc = EventDoc(event, story_files=story)
    if linked is not None:
        _stage_sections(res, doc, *linked)
        fill(res, doc)
        return doc
    if event.tag == ENEMY_TAG:
        # 적 도감 표 순서(이름 다음에 그 적의 능력 줄)대로. 배경 이야기는 뺀다
        items = [Item(_plain(zh), ko) for _src, zh, ko in rows if len(_lines(zh)) == 1 and enemy_line_wanted(zh)]
        if items:
            doc.sections.append((SEC_ENEMY, items))
        fill(res, doc)
        return doc
    keys = {tn.key(zh) for _src, zh, _ko in rows}
    gimmick_keys, name_keys = event_kinds((src, zh) for src, zh, _ko in rows)
    titles = {tn.key(event.zh_name), tn.key(event.name)}    # 이벤트 이름은 창 제목에 있다

    def whole(zh: str, ko: str | None) -> bool:
        """공식 번역이 있는데 줄 단위로는 없는 여러 줄 글 (중국·한국 서버 줄 수가 달라 DB 가 줄로 나누지 못했다).
        줄로 쪼개면 줄마다 '번역 없음' 이 되어 기계 번역까지 부르므로 통째로 공식 번역을 보인다.
        2026-12-01 DB: 번역 있는 stage·activity 여러 줄 글 1,731개 중 103개 (기믹 줄이 든 것 26개)."""
        lines = _lines(zh)
        return bool(ko) and len(lines) > 1 and any(tn.key(line) and tn.key(line) not in keys for line in lines)

    gimmicks: dict[str, Item] = {}
    seen: set[str] = set()      # 이미 보인 줄의 키 (항목 안의 줄까지)

    def add_gimmick(item: Item) -> None:
        parts = {tn.key(line) for line in item.zh.split("\n")} - {""}
        k = tn.key(item.zh)
        if k and k not in gimmicks and not parts <= seen:
            gimmicks[k] = item
            seen.update(parts | {k})

    # 1) 여러 줄 작전 설명의 기믹 부분 (줄로 나뉘지 않은 공식 번역 통짜 글은 분위기 글째 그대로 보인다)
    for _src, zh, ko in rows:
        lines = _lines(zh)
        if len(lines) < 2 or not any(GIMMICK_MARK.search(line) for line in lines):
            continue
        if whole(zh, ko):
            add_gimmick(Item(_plain(zh), ko))
            continue
        marked, i = False, 0
        while i < len(lines):
            line = lines[i]
            marked = marked or bool(GIMMICK_MARK.search(line))
            if marked:
                plain = _plain(line)
                if plain.endswith(("：", ":")) and i + 1 < len(lines):
                    plain = plain + "\n" + _plain(lines[i + 1])
                    i += 1
                add_gimmick(Item(plain))
            i += 1
    # 2) 한 줄 글: 기믹 / 적 이름·능력. 범위 밖(이벤트 화면 글·분위기 글·아이템·구역)은 보이지 않는다.
    #    작전 이름은 따로 보이지 않는다 (맵 표가 있는 새 DB 에서는 기믹 줄 앞의 맵 표기로만 쓴다)
    enemies = []
    for src, zh, ko in rows:
        k = tn.key(zh)
        if len(_lines(zh)) != 1 or not k or k in seen or k in titles or k in name_keys:
            continue
        if src == ENEMY_TABLE:
            if enemy_line_wanted(zh):
                enemies.append(Item(_plain(zh), ko))
                seen.add(k)
        elif k in gimmick_keys:
            add_gimmick(Item(_plain(zh), ko))
    for title, items in ((SEC_GIMMICK, list(gimmicks.values())), (SEC_ENEMY, enemies)):
        if items:
            doc.sections.append((title, items))
    fill(res, doc)
    return doc


def _stage_rows(db: sqlite3.Connection, tags: tuple) -> tuple[list, list] | None:
    """맵 표(build_db.STAGE_SCHEMA)가 있는 DB 면 (이벤트의 작전들, 그 작전에 나오는 적의 도감 줄). 없으면 None."""
    try:
        if not db.execute("SELECT value FROM meta WHERE name = 'stage_links'").fetchone():
            return None
        marks = ",".join("?" * len(tags))
        stages = db.execute(f"SELECT stage_id, base, code, name, description, hard FROM stages WHERE act IN ({marks}) "
                            f"ORDER BY sort", tags).fetchall()
        enemies = db.execute(
            f"SELECT e.enemy_id, e.idx, e.zh FROM enemies e JOIN (SELECT se.enemy_id, MIN(s.sort) AS first "
            f"FROM stage_enemies se JOIN stages s ON s.stage_id = se.stage_id WHERE s.act IN ({marks}) "
            f"GROUP BY se.enemy_id) o ON o.enemy_id = e.enemy_id ORDER BY o.first, e.enemy_id, e.idx", tags).fetchall()
    except sqlite3.Error:
        return None
    return stages, enemies


def _stage_sections(res, doc: EventDoc, stages: list, enemies: list) -> None:
    """맵 표로 구역을 만든다.

    작전 기믹·규칙  작전 설명의 기믹 줄. 줄 앞에 어느 맵의 것인지 적는다 ('OS-EX-1 맑은 물을 마셔라 · 하드').
                   같은 줄이 여러 맵에 나오면 한 번만, 맵 표기를 'OS-1 외 12곳' 처럼 줄인다
    적 이름·능력     그 이벤트 작전에 나오는 적 (이름 줄 다음에 능력 줄). 배경 이야기는 적 표에 넣지 않았다
    """
    gimmick_keys, _names = event_kinds((STAGE_TABLE, desc) for _sid, _b, _c, _n, desc, _h in stages)
    label_of: dict[str, str] = {}
    order: dict[str, Item] = {}
    where: dict[str, list[str]] = {}
    for sid, _base, code, name, desc, hard in stages:
        if sid not in label_of:
            shown_name = (known(res, name)[0] or name) if name else ""
            label_of[sid] = " ".join(p for p in (code, shown_name) if p) + (" · 하드" if hard else "")
        lines = _lines(desc)
        marked, i = False, 0
        while i < len(lines):
            line = lines[i]
            marked = marked or bool(GIMMICK_MARK.search(line))
            if marked or tn.key(line) in gimmick_keys:
                plain = _plain(line)
                if plain.endswith(("：", ":")) and i + 1 < len(lines):
                    plain = plain + "\n" + _plain(lines[i + 1])
                    i += 1
                k = tn.key(plain)
                if k:
                    order.setdefault(k, Item(plain))
                    if label_of[sid] not in where.setdefault(k, []):
                        where[k].append(label_of[sid])
            i += 1
    items = []
    for k, item in order.items():
        maps = where[k]
        item.label = maps[0] if len(maps) == 1 else f"{maps[0].split(' ')[0]} 외 {len(maps) - 1}곳"
        items.append(item)
    if items:
        doc.sections.append((SEC_GIMMICK, items))
    foes = []
    for eid, idx, zh in enemies:
        if enemy_line_wanted(zh):
            foes.append(Item(_plain(zh), bullet=idx > 0, enemy_id="" if idx else eid))
    if foes:
        doc.sections.append((SEC_ENEMY, foes))


def fill(res, doc: EventDoc) -> None:
    for _title, items in doc.sections:
        for item in items:
            item.ko, item.via = known(res, item.zh, item.official)


def missing(doc: EventDoc) -> list[Item]:
    seen, out = set(), []
    for _title, items in doc.sections:
        for item in items:
            k = tn.key(item.zh)
            if not item.ko and item.wanted and k not in seen:
                seen.add(k)
                out.append(item)
    return out


class EnemyIcons:
    """적 아이콘 받기·캐시. 뒤 스레드에서 부른다 (get). 같은 적은 한 번만 받고, 받은 파일이 있으면 네트워크를 쓰지 않는다.
    못 받은 적은 이번 실행 동안 다시 시도하지 않는다 (요청마다 한 번 더 시도)."""

    def __init__(self, folder: str):
        self.folder = folder
        self.failed: set[str] = set()
        self.lock = threading.Lock()
        self.fetched = 0            # 이번 실행에서 네트워크로 받은 수 (시험용)

    def path(self, enemy_id: str) -> str:
        return os.path.join(self.folder, enemy_id + ".png")

    def get(self, enemy_id: str) -> str | None:
        if not _ENEMY_ID.fullmatch(enemy_id or ""):
            return None
        path = self.path(enemy_id)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
        none = path + ".none"       # 저장소에 그림이 없는 적 (404). 다음 실행에도 다시 묻지 않는다
        with self.lock:
            if enemy_id in self.failed or os.path.exists(none):
                return None
        for _attempt in range(2):
            try:
                resp = requests.get(ENEMY_ICON_URL.format(enemy_id), headers=HEADERS, timeout=10)
                if resp.status_code == 404:
                    try:
                        os.makedirs(self.folder, exist_ok=True)
                        open(none, "wb").close()
                    except OSError:
                        pass
                    break
                resp.raise_for_status()
                data = resp.content
                if not data.startswith(b"\x89PNG") or len(data) > ICON_MAX_BYTES:
                    break
                os.makedirs(self.folder, exist_ok=True)
                part = path + ".part"
                with open(part, "wb") as f:
                    f.write(data)
                os.replace(part, path)
                with self.lock:
                    self.fetched += 1
                return path
            except (requests.RequestException, OSError):
                continue
        with self.lock:
            self.failed.add(enemy_id)
        return None


# ------------------------------------------------------------------ 공지
class NoticeStore:
    """받은 공지와 그 번역. 같은 공지(cid+updatedAt)는 다시 받지 않고, 같은 문단은 다시 번역하지 않는다."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self.data = {"list": [], "items": {}, "ko": {}}
        try:
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                for key in self.data:
                    if isinstance(loaded.get(key), type(self.data[key])):
                        self.data[key] = loaded[key]
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        with self._lock:
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, ensure_ascii=False, indent=1)
                os.replace(tmp, self.path)
            except OSError:
                errlog.write("공지 번역 저장 실패", True)

    def ko(self, zh: str) -> tuple[str, str] | None:
        found = self.data["ko"].get(zh)
        return (found[0], found[1]) if isinstance(found, list) and len(found) == 2 else None

    def put_ko(self, zh: str, ko: str, label: str) -> None:
        with self._lock:
            self.data["ko"][zh] = [ko, label]


def fetch_list(store: NoticeStore) -> tuple[list[dict], str]:
    """(공지 목록, 알림). 못 받으면 지난번에 받은 목록을 돌려준다."""
    try:
        resp = requests.get(BULLETIN_LIST, headers=HEADERS, timeout=10)
        resp.raise_for_status()
        body = resp.json()
        items = (body.get("data") or {}).get("list")
        if body.get("code") != 0 or not isinstance(items, list):
            raise ValueError(f"응답 모양이 다릅니다 (code {body.get('code')})")
        items = [x for x in items if isinstance(x, dict) and x.get("cid")]
        store.data["list"] = items
        store.save()
        return items, ""
    except (requests.RequestException, ValueError) as exc:
        old = store.data.get("list") or []
        return old, f"공지 목록을 받지 못했습니다 ({type(exc).__name__}). " + ("지난번 목록을 보여 줍니다." if old else "")


def fetch_item(store: NoticeStore, entry: dict) -> dict:
    cid = str(entry.get("cid"))
    cached = store.data["items"].get(cid)
    if isinstance(cached, dict) and str(cached.get("updatedAt")) == str(entry.get("updatedAt")):
        return cached
    resp = requests.get(BULLETIN_ITEM.format(cid=cid), headers=HEADERS, timeout=10)
    resp.raise_for_status()
    body = resp.json()
    data = body.get("data")
    if body.get("code") != 0 or not isinstance(data, dict):
        raise ValueError(f"응답 모양이 다릅니다 (code {body.get('code')})")
    data["updatedAt"] = entry.get("updatedAt")
    with store._lock:
        store.data["items"][cid] = data
    store.save()
    return data


class _HtmlText(HTMLParser):
    """공지 본문 HTML → (문단 목록, 그림 주소 목록). 그림 자리는 '[그림 n]' 문단이 된다."""
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.images: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("• ")
        if tag == "img":
            src = dict(attrs).get("src")
            if src:
                self.images.append(src)
                self.parts.append(f"\n[그림 {len(self.images)}]\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def html_paragraphs(content: str) -> tuple[list[str], list[str]]:
    parser = _HtmlText()
    try:
        parser.feed(content or "")
        parser.close()
    except Exception:
        return [html.unescape(re.sub(r"<[^>]+>", "\n", content or ""))], []
    text = "".join(parser.parts).replace("\xa0", " ")
    paras = [re.sub(r"[ \t]+", " ", p).strip() for p in text.split("\n")]
    return [p for p in paras if p], parser.images


def _chunks(text: str) -> list[str]:
    if len(text) <= CHUNK:
        return [text]
    out, cur = [], ""
    for piece in _SENTENCE_END.split(text):
        while len(piece) > CHUNK:
            out.append(piece[:CHUNK])
            piece = piece[CHUNK:]
        if len(cur) + len(piece) > CHUNK and cur:
            out.append(cur)
            cur = ""
        cur += piece
    if cur:
        out.append(cur)
    return out


def translate_paragraphs(res, store: NoticeStore, paras: list[str], stop: threading.Event,
                         progress=None) -> list[tuple[str, str | None, str]]:
    """[(원문, 번역, 출처)]. 게임 글과 똑같은 문단은 공식·묶음 번역을 쓰고, 나머지는 기계 번역 (저장해 두고 다시 쓴다).

    번역기는 오버레이와 같은 것(res.engine)이라, 긴 공지가 구글 무료 경로를 몰아쳐 429(10분 쉼)가 나면 게임 화면 번역도
    멈춘다. 그래서 짧은 문단 여러 개를 줄바꿈으로 이어 한 번에 보내고(최대 CHUNK 자), 돌아온 줄 수가 다르면 그 묶음만
    문단 하나씩 다시 보낸다.
    """
    out: list[tuple[str, str | None, str] | None] = [None] * len(paras)
    todo: list[int] = []
    for n, para in enumerate(paras):
        if not tn.has_cjk(para) or para.startswith("[그림 "):
            out[n] = (para, para, "same")
            continue
        ko, via = known(res, para, deep=False)
        if ko:
            out[n] = (para, ko, via)
            continue
        saved = store.ko(para)
        if saved:
            out[n] = (para, saved[0], "cache")
            continue
        todo.append(n)

    batches: list[list[int]] = []
    for n in todo:
        last = batches[-1] if batches else None
        if last and len(paras[n]) < CHUNK and sum(len(paras[i]) + 1 for i in last) + len(paras[n]) <= CHUNK:
            last.append(n)
        else:
            batches.append([n])

    sent = [False]

    def send(text: str) -> tuple[str, str]:
        if sent[0]:
            time.sleep(MT_GAP)
        sent[0] = True
        return res.translate(text)

    def one(para: str) -> tuple[str, str]:
        pieces, label = [], ""
        for chunk in _chunks(para):
            ko, label = send(chunk)
            pieces.append(ko)
        return " ".join(pieces), label

    done = 0
    for batch in batches:
        if stop.is_set() or not batch:
            break
        try:
            if len(batch) > 1:
                ko, label = send("\n".join(paras[i] for i in batch))
                lines = [line.strip() for line in ko.split("\n") if line.strip()]
                results = list(zip(batch, lines, [label] * len(batch))) if len(lines) == len(batch) else None
            else:
                results = None
            if results is None:     # 하나짜리거나 줄 수가 어긋났다: 문단 하나씩
                results = []
                for i in batch:
                    if stop.is_set():
                        break
                    ko, label = one(paras[i])
                    results.append((i, ko, label))
            for i, ko, label in results:
                if ko and ko != mt_mod.FAILED:
                    store.put_ko(paras[i], ko, label)
                    out[i] = (paras[i], ko, "mt")
        except mt_mod.QuotaExhausted:
            stop.set()
        except Exception as exc:
            errlog.write("공지 번역 실패", True, note=f"원문: {paras[batch[0]][:80]}")
            if progress:
                progress(f"번역 실패: {exc}")
            stop.set()
        done += len(batch)
        if progress:
            progress(f"번역 중… {done}/{len(todo)}")
    store.save()
    return [x if x is not None else (paras[n], None, "missing") for n, x in enumerate(out)]


def bundled(bundle: dict[str, dict], entry: dict) -> dict | None:
    """번역 묶음의 공지 번역 가운데 목록 항목과 같은 공지(cid 와 updatedAt 이 같은 것). 공지가 고쳐졌으면 None."""
    found = bundle.get(str(entry.get("cid")))
    if found is not None and str(found.get("updatedAt")) == str(entry.get("updatedAt")):
        return found
    return None


def _pair(row) -> tuple[str, str | None]:
    if isinstance(row, (list, tuple)) and row:
        zh = str(row[0] or "")
        ko = row[1] if len(row) > 1 and isinstance(row[1], str) and row[1].strip() else None
        return zh, ko
    return "", None


def bundle_title(found: dict | None) -> str | None:
    return _pair(found.get("title"))[1] if found else None


def from_bundle(res, store: NoticeStore, found: dict, stop: threading.Event, progress=None):
    """묶음의 공지 번역으로 (제목, 머리, 문단 번역 목록, 그림 주소)를 만든다. 묶음에서 번역이 빠진 문단(배포자 쪽에서
    한도에 닿아 멈춘 것)만 translate_paragraphs 로 채운다. 다 들어 있으면 번역기를 부르지 않는다."""
    nick = res.cfg.get("nickname", "박사")
    rows = [_pair(found.get("title")), _pair(found.get("header"))] + [_pair(p) for p in found.get("paragraphs") or []]
    out: list[tuple[str, str | None, str]] = []
    todo: list[int] = []
    for n, (zh, ko) in enumerate(rows):
        if not tn.has_cjk(zh) or zh.startswith("[그림 "):
            out.append((zh, zh, "same"))
        elif ko:
            out.append((zh, tn.display_ko(ko, nick).strip(), "pack"))
        else:
            out.append((zh, None, "missing"))
            todo.append(n)
    if todo:
        filled = translate_paragraphs(res, store, [rows[n][0] for n in todo], stop, progress=progress)
        for n, row in zip(todo, filled):
            out[n] = row
    links = [str(u) for u in found.get("links") or [] if u]
    return out[0], out[1], out[2:], links


def load_bundle(folder: str, pack_url: str) -> dict[str, dict]:
    """번역 묶음의 공지 번역. 배포처에 새것이 있으면 먼저 받는다 (못 받으면 가진 것을 쓴다).
    공지만 바뀐 때는 묶음 판이 오르지 않아 '새 번역 묶음' 알림으로는 오지 않으므로 여기서 받는다."""
    if pack_url:
        try:
            pack_mod.fetch_notices(pack_url, folder, timeout=6.0)   # 느리면 목록이 늦게 뜨므로 짧게
        except Exception:       # 연결 실패·sha256 불일치: 가진 것을 쓴다
            pass
    return pack_mod.load_notices(folder)


def bundle_entries(bundle: dict[str, dict]) -> list[dict]:
    """공지 목록을 못 받았을 때 묶음의 공지로 만든 목록 항목 (목록 API 와 같은 칸)."""
    return [{"cid": cid, "updatedAt": item.get("updatedAt"), "title": _pair(item.get("title"))[0],
             "category": item.get("category"), "displayTime": item.get("displayTime", "")}
            for cid, item in bundle.items()]


def _title(raw: str) -> str:
    return " ".join(str(raw or "").replace("\\n", "\n").split())


def _date(epoch: int) -> str:
    if epoch <= 0:
        return ""
    return datetime.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ 창
class NewsWindow:
    """패널의 '소식·이벤트' 버튼으로 여는 창. 하나만 뜬다 (다시 누르면 앞으로 가져온다)."""

    def __init__(self, master: tk.Misc, cfg: dict, resolver, data_dir: str, on_close=None):
        self.cfg = cfg
        self.res = resolver
        self.hwnd = 0
        self.capture_excluded = False
        self.on_close = on_close or (lambda: None)
        self.store = NoticeStore(os.path.join(data_dir, NOTICE_FILE))
        self.q: queue.Queue = queue.Queue()
        self.events: list[Event] = []
        self.doc: EventDoc | None = None
        self.notices: list[dict] = []
        self.bundle: dict[str, dict] = {}   # 번역 묶음의 공지 번역 {cid: 공지} (pack/notices.json)
        self.notice_doc = None         # (제목, 머리, 문단 번역 목록, 그림 주소, 공지 정보)
        self._notice_pick = None        # 마지막으로 고른 공지 (받는 중이어도)
        self._event_pick = None         # 마지막으로 고른 이벤트 묶음 이름
        self.paste_doc = None           # 문단 번역 목록
        self.ev_stop = threading.Event()    # 이벤트 빈 줄 기계 번역 멈추기 (일마다 새로 만든다)
        self.no_stop = threading.Event()    # 공지 번역 멈추기
        self.tx_stop = threading.Event()    # 붙여넣기 번역 멈추기
        self.ev_busy = False
        self.tx_busy = False
        self.closed = False
        # 적 아이콘: 받는 일은 뒤 스레드 몇 개로, 그림(PhotoImage)은 주 스레드에서 만들어 참조를 붙잡아 둔다
        self.icons = EnemyIcons(os.path.join(data_dir, ICON_DIR))
        self._icon_pool = ThreadPoolExecutor(ICON_WORKERS, thread_name_prefix="enemy-icon")
        self._photos: dict[str, ImageTk.PhotoImage] = {}
        self._icon_gen = 0              # 이벤트를 바꿀 때마다 올린다 (지난 이벤트의 받기 결과는 버린다)
        self._icon_asked: set[str] = set()
        self._title_job = False

        win = self.win = tk.Toplevel(master)
        win.title("소식 · 이벤트 번역")
        win.configure(bg=theme.BG)
        win.minsize(640, 480)
        self.topmost = tk.BooleanVar(value=bool(cfg.get("news_topmost", True)))
        win.attributes("-topmost", self.topmost.get())
        geo = cfg.get("news_geometry")
        if geo:
            win.geometry(geo)
        else:
            master.update_idletasks()
            win.geometry(f"820x760+{master.winfo_rootx() + 30}+{master.winfo_rooty() + 40}")
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Configure>", self._remember)
        win.bind("<Control-f>", lambda _e: (self.search.focus_set(), self.search.select_range(0, "end"), "break")[-1])
        self.family = tkfont.nametofont("TkDefaultFont").actual("family")
        self._build()
        theme.dark_title_bar(win)
        self.hwnd = winutil.get_hwnd(win)
        # 게임 위에 띄워 두면 엔진의 화면 캡처에 이 창이 찍혀 OCR·기계 번역·오버레이가 이 창에 붙는다. 오버레이처럼
        # 캡처에서 빼고, 못 빼는 Windows 면 패널이 '우리 창' 으로 치지 않아 게임이 가려진 것으로 보고 쉰다
        self.capture_excluded = winutil.exclude_from_capture(self.hwnd, True)
        self._poll()
        self._run(self._load_events)
        self._run(self._load_notices)

    # ---------------------------------------------------------------- 뼈대
    def _build(self) -> None:
        outer = ttk.Frame(self.win)
        outer.pack(fill="both", expand=True, padx=10, pady=10)
        bar = ttk.Frame(outer, style="Card.TFrame")
        bar.pack(fill="x", ipady=6)
        ttk.Label(bar, text="찾기 (Ctrl+F, Enter 다음)", style="Card.TLabel").pack(side="left", padx=(10, 0))
        self.query = tk.StringVar()
        self.search = ttk.Entry(bar, textvariable=self.query, width=26)
        self.search.pack(side="left", padx=(6, 4))
        self.search.bind("<Return>", lambda _e: self._next_hit())
        self.query.trace_add("write", lambda *_a: self._on_query())
        self.hits_var = tk.StringVar()
        ttk.Label(bar, textvariable=self.hits_var, style="Muted.TLabel").pack(side="left", padx=(4, 0))
        self.show_zh = tk.BooleanVar(value=bool(self.cfg.get("news_show_zh", False)))
        ttk.Checkbutton(bar, text="맨 위에", variable=self.topmost,
                        command=self._on_topmost).pack(side="right", padx=(0, 10))
        # 이 창은 캡처에서 빠져 있어(엔진이 이 창의 중국어를 읽지 않게) 보통 스크린샷에 검게 나온다. 이 버튼이 대신 찍는다
        ttk.Button(bar, text="이 창 캡처", command=self._shot).pack(side="right", padx=(0, 10))
        ttk.Checkbutton(bar, text="원문 같이 보기", variable=self.show_zh,
                        command=self._on_show_zh).pack(side="right", padx=(0, 10))

        tabs = self.tabs = ttk.Notebook(outer)
        tabs.pack(fill="both", expand=True, pady=(8, 0))
        ev, no, pa = (ttk.Frame(tabs, style="Card.TFrame") for _ in range(3))
        tabs.add(ev, text="이벤트")
        tabs.add(no, text="공지 · 패치노트")
        tabs.add(pa, text="붙여넣기 번역")
        tabs.bind("<<NotebookTabChanged>>", lambda _e: self._on_query())
        self._build_events(ev)
        self._build_notices(no)
        self._build_paste(pa)

        self.status = tk.StringVar(value="불러오는 중…")
        ttk.Label(outer, textvariable=self.status, style="MutedBg.TLabel").pack(anchor="w", pady=(6, 0))

    def _reader(self, parent) -> tk.Text:
        """읽기 전용이지만 고르고 복사할 수 있는 글 상자."""
        box = ttk.Frame(parent, style="Card.TFrame")
        box.pack(fill="both", expand=True)
        text = tk.Text(box, wrap="word", bg=theme.FIELD, fg=theme.TEXT, relief="flat", borderwidth=0,
                       highlightthickness=0, padx=14, pady=10, font=(self.family, 11), spacing1=2, spacing3=4,
                       insertwidth=0, selectbackground=theme.SELECT, selectforeground=theme.TEXT,
                       inactiveselectbackground=theme.SELECT)
        bar = ttk.Scrollbar(box, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=bar.set, state="disabled")
        bar.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        f = self.family
        text.tag_configure("h1", font=(f, 15, "bold"), spacing1=4, spacing3=2)
        text.tag_configure("meta", foreground=theme.MUTED, font=(f, 9), spacing3=8)
        text.tag_configure("h2", foreground=theme.MARK, font=(f, 12, "bold"), spacing1=16, spacing3=6)
        text.tag_configure("name", font=(f, 11, "bold"), spacing1=8)
        text.tag_configure("zh", foreground=theme.MUTED, font=(f, 10), lmargin1=18, lmargin2=18)
        text.tag_configure("missing", foreground=theme.MUTED)
        text.tag_configure("link", foreground=theme.LINK, underline=True)
        text.tag_configure("hit", background="#5A4A12")
        text.tag_configure("hitnow", background="#9A7A12")
        for via, color in VIA_COLORS.items():
            text.tag_configure("via_" + via, foreground=color, font=(f, 8))
        text.tag_raise("sel")
        text.bind("<Button-1>", lambda _e: text.focus_set(), add="+")
        text.bind("<Control-c>", lambda _e: self._copy(text, selection=True))
        text.bind("<Control-a>", lambda _e: (text.tag_add("sel", "1.0", "end"), "break")[-1])
        return text

    def _build_events(self, parent) -> None:
        pane = ttk.PanedWindow(parent, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=8, pady=8)
        left = ttk.Frame(pane, style="Card.TFrame")
        right = ttk.Frame(pane, style="Card.TFrame")
        pane.add(left, weight=1)
        pane.add(right, weight=3)
        self.ev_tree = ttk.Treeview(left, columns=("date",), show="tree headings", selectmode="browse")
        self.ev_tree.heading("#0", text="이벤트", anchor="w")
        self.ev_tree.heading("date", text="시작", anchor="w")
        self.ev_tree.column("#0", width=170)
        self.ev_tree.column("date", width=108, stretch=False)
        self.ev_tree.tag_configure("fresh", foreground=theme.TEXT)
        self.ev_tree.tag_configure("old", foreground=theme.MUTED)
        self.ev_tree.pack(fill="both", expand=True)
        self.ev_tree.bind("<<TreeviewSelect>>", self._on_event)
        self.hide_small = tk.BooleanVar(value=True)
        ttk.Checkbutton(left, text=f"출석·로그인 등 글 {SMALL_EVENT}줄 미만 숨기기", variable=self.hide_small,
                        command=self._fill_events).pack(anchor="w", pady=(6, 0))
        row = ttk.Frame(right, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 6))
        # 번역 묶음에 아직 없는 줄이 있을 때만 보인다 (없으면 숨김). 멈추기는 번역이 돌 때만 보인다
        self.mt_box = ttk.Frame(row, style="Card.TFrame")
        self.mt_btn = ttk.Button(self.mt_box, text="빈 줄 기계 번역", command=self._mt_event, state="disabled")
        self.mt_btn.pack(side="left")
        self.stop_btn = ttk.Button(self.mt_box, text="멈추기", command=lambda: self.ev_stop.set())
        ttk.Button(row, text="전체 복사", style="Link.TButton",
                   command=lambda: self._copy(self.ev_text)).pack(side="right")
        self.ev_text = self._reader(right)
        self._message(self.ev_text, "왼쪽에서 이벤트를 고르세요. 위쪽이 최근(신규) 이벤트입니다.")

    def _build_notices(self, parent) -> None:
        pane = ttk.PanedWindow(parent, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=8, pady=8)
        left = ttk.Frame(pane, style="Card.TFrame")
        right = ttk.Frame(pane, style="Card.TFrame")
        pane.add(left, weight=1)
        pane.add(right, weight=3)
        self.no_tree = ttk.Treeview(left, columns=("date",), show="tree headings", selectmode="browse")
        self.no_tree.heading("#0", text="공지", anchor="w")
        self.no_tree.heading("date", text="날짜", anchor="w")
        self.no_tree.column("#0", width=170)
        self.no_tree.column("date", width=108, stretch=False)
        self.no_tree.pack(fill="both", expand=True)
        self.no_tree.bind("<<TreeviewSelect>>", self._on_notice)
        ttk.Button(left, text="새로고침", command=lambda: self._run(self._load_notices)).pack(anchor="w", pady=(6, 0))
        row = ttk.Frame(right, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 6))
        ttk.Button(row, text="전체 복사", style="Link.TButton",
                   command=lambda: self._copy(self.no_text)).pack(side="right")
        self.no_text = self._reader(right)

    def _build_paste(self, parent) -> None:
        box = ttk.Frame(parent, style="Card.TFrame")
        box.pack(fill="both", expand=True, padx=8, pady=8)
        ttk.Label(box, text="공지·패치노트·커뮤니티 글의 중국어를 붙여 넣고 '번역' 을 누르세요. 게임 글과 같은 문단은 "
                            "공식 번역을, 나머지는 기계 번역을 씁니다.",
                  style="Muted.TLabel", wraplength=740, justify="left").pack(anchor="w")
        self.paste_in = tk.Text(box, height=7, wrap="word", bg=theme.FIELD, fg=theme.TEXT, relief="flat",
                                insertbackground=theme.TEXT, highlightthickness=1, highlightbackground=theme.BORDER,
                                highlightcolor=theme.ACCENT, padx=8, pady=6, font=(self.family, 10))
        self.paste_in.pack(fill="x", pady=(6, 6))
        row = ttk.Frame(box, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 6))
        self.paste_btn = ttk.Button(row, text="번역 (Ctrl+Enter)", style="Accent.TButton", command=self._paste_go)
        self.paste_btn.pack(side="left")
        ttk.Button(row, text="지우기", command=lambda: self.paste_in.delete("1.0", "end")).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="전체 복사", style="Link.TButton",
                   command=lambda: self._copy(self.pa_text)).pack(side="right")
        self.paste_in.bind("<Control-Return>", lambda _e: (self._paste_go(), "break")[-1])
        self.pa_text = self._reader(box)

    # ---------------------------------------------------------------- 스레드 ↔ 화면
    def _run(self, fn, *args) -> None:
        def work():
            try:
                fn(*args)
            except Exception as exc:     # 창이 죽지 않게. 기록만 남기고 상태 줄에 알린다
                errlog.write("소식 창 오류", True)
                self._ui(self.status.set, f"오류: {type(exc).__name__}: {exc}")
        threading.Thread(target=work, name="news", daemon=True).start()

    def _ui(self, fn, *args) -> None:
        self.q.put((fn, args))

    def _poll(self) -> None:
        if self.closed:
            return
        try:
            while True:
                fn, args = self.q.get_nowait()
                fn(*args)
        except queue.Empty:
            pass
        self.win.after(80, self._poll)

    def lift(self) -> None:
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()

    def close(self) -> None:
        self.closed = True
        self.ev_stop.set()
        self.no_stop.set()
        self.tx_stop.set()
        self._icon_pool.shutdown(wait=False, cancel_futures=True)
        self.cfg["news_show_zh"] = self.show_zh.get()
        self.cfg["news_topmost"] = self.topmost.get()
        try:
            self.win.destroy()
        finally:
            self.on_close()

    def _remember(self, event) -> None:
        if event.widget is self.win:
            self.cfg["news_geometry"] = self.win.geometry()

    def _on_topmost(self) -> None:
        self.win.attributes("-topmost", self.topmost.get())

    def _shot(self) -> None:
        """이 창을 한 장 찍어 클립보드에 넣는다 (캡처 제외는 이 순간만 푼다)."""
        rect = winutil.frame_rect(self.hwnd) if self.hwnd else None
        if not rect:
            self.status.set("창 위치를 알 수 없어 캡처하지 못했습니다.")
            return
        was_excluded = self.capture_excluded
        try:
            self.win.lift()
            if was_excluded:
                winutil.exclude_from_capture(self.hwnd, False)
            self.win.update()
            time.sleep(0.15)
            img = capture.grab(rect)
        except Exception as exc:
            errlog.write("소식 창 캡처 실패", True, note=str(exc))
            self.status.set(f"창을 찍지 못했습니다: {exc}")
            return
        finally:
            if was_excluded:
                winutil.exclude_from_capture(self.hwnd, True)
        if capture.copy_to_clipboard(img):
            self.status.set("창을 클립보드에 복사했습니다.")
        else:
            self.status.set("클립보드에 복사하지 못했습니다 (다른 프로그램이 클립보드를 쓰는 중일 수 있습니다).")

    def _on_show_zh(self) -> None:
        self._draw_event()
        self._draw_notice()
        self._draw_paste()

    # ---------------------------------------------------------------- 이벤트
    def _load_events(self) -> None:
        try:
            events = list_events(self.res)
        except sqlite3.Error as exc:
            self._ui(self.status.set, f"공식 데이터를 읽지 못했습니다 ({exc}). 데이터 탭에서 공식 데이터를 받아 주세요.")
            return
        self._ui(self._got_events, events)

    def _got_events(self, events: list[Event]) -> None:
        self.events = events
        self._fill_events()
        fresh = sum(1 for e in events if e.fresh and e.count >= SMALL_EVENT)
        self.status.set(f"이벤트 {len(events)}개 (한국 서버 미출시 {fresh}개). 공식 데이터 "
                        f"{self.res.db.meta.get('built_at', '?')} 기준")

    def _fill_events(self) -> None:
        tree = self.ev_tree
        picked = tree.selection()
        tree.delete(*tree.get_children())
        q = self.query.get().strip().lower() if self.tabs.index("current") == 0 else ""
        for n, e in enumerate(self.events):
            if self.hide_small.get() and e.count < SMALL_EVENT:
                continue
            if q and q not in e.name.lower() and q not in e.zh_name.lower():
                continue
            label = ("● " if e.fresh else "   ") + e.name
            if e.origin and not _RERUN_MARK.search(e.name):
                label += " (재개방)"     # 'act46sre' 는 이름이 원본과 똑같다
            tree.insert("", "end", iid=str(n), text=label, values=(_date(e.start),),
                        tags=("fresh" if e.fresh else "old",))
        if picked and tree.exists(picked[0]):
            tree.selection_set(picked[0])

    def _on_event(self, _e=None) -> None:
        sel = self.ev_tree.selection()
        if not sel:
            return
        event = self.events[int(sel[0])]
        if event.tag == self._event_pick:
            return
        self._event_pick = event.tag
        self._message(self.ev_text, f"{event.name} 불러오는 중…")
        self._run(self._load_event, event)

    def _load_event(self, event: Event) -> None:
        doc = load_event(self.res, event)
        self._ui(self._got_event, doc)

    def _got_event(self, doc: EventDoc) -> None:
        if doc.event.tag != self._event_pick:
            return      # 그 사이 다른 이벤트를 골랐다
        self._icon_gen += 1
        self._icon_asked = set()
        self.doc = doc
        self._draw_event()

    def _draw_event(self) -> None:
        doc = self.doc
        if doc is None:
            return
        text = self.ev_text
        y = text.yview()[0]
        e = doc.event
        self._begin(text)
        for mark in [m for m in text.mark_names() if m.startswith("icon:")]:
            text.mark_unset(mark)     # 지난 그리기의 아이콘 자리
        text.insert("end", e.name + "\n", "h1")
        meta = [f"시작 {_date(e.start)}" if e.start > 0 else ""]
        if e.origin:
            when = f", {_date(e.origin_start)}" if e.origin_start > 0 else ""
            meta.append(f"복각 · 원본: {e.origin_name}{when}"
                        + (" (한국 서버 미출시)" if e.fresh else " (한국 서버 출시됨 — 공식 번역)"))
        else:
            meta.append("한국 서버 미출시" if e.fresh else "한국 서버 출시됨")
        if e.zh_name != e.name:
            meta.append(e.zh_name)
        if doc.story_files:
            meta.append(f"스토리 {doc.story_files}편 (게임 중 '스토리' 탭에서 번역문으로 볼 수 있습니다)")
        text.insert("end", "   ".join(m for m in meta if m) + "\n", "meta")
        if not e.complete and (e.origin or not e.fresh or doc.sections):
            # 옛 공식 데이터는 번역이 없는 글만 이벤트에 묶어 두었다 (공식 번역이 있는 기믹·설명은 빠진다)
            text.insert("end", "이 공식 데이터에는 공식 번역이 있는 이벤트 글이 빠져 있습니다. 데이터 탭에서 공식 데이터를 "
                               "새로 받으면 모두 보입니다.\n", "missing")
        if not doc.sections:
            text.insert("end", "\n이 이벤트에는 표시할 설명 글이 없습니다.", "missing")
        for title, items in doc.sections:
            text.insert("end", f"{title}  ({len(items)})\n", "h2")
            for item in items:
                bullet = title.startswith("작전 기믹") if item.bullet is None else item.bullet
                self._item(text, item.zh, item.ko, item.via, bullet=bullet, label=item.label,
                           enemy_id=item.enemy_id)
        self._end(text, y)
        self._want_icons(doc)
        left = len(missing(doc))
        self.mt_btn.configure(text=f"빈 줄 기계 번역 ({left}줄)",
                              state="normal" if left and not self.ev_busy else "disabled")
        if left or self.ev_busy:
            self.mt_box.pack(side="left")
        else:
            self.mt_box.pack_forget()

    def _item(self, text: tk.Text, zh: str, ko: str | None, via: str, bullet: bool = False,
              label: str = "", enemy_id: str = "") -> None:
        if enemy_id:    # 적 이름 줄: 받아 둔 아이콘을 앞에 넣고, 아직이면 자리(표지)만 두었다가 받는 대로 끼워 넣는다
            photo = self._photos.get(enemy_id)
            if photo is not None:
                text.image_create("end", image=photo, padx=4, pady=2, align="center")
            else:
                mark = "icon:" + enemy_id
                text.mark_set(mark, "end-1c")
                text.mark_gravity(mark, "left")
        short = len(zh) <= SHORT and "\n" not in zh and not re.search(r"[。，！？；：,.!?;]", zh)
        head = "• " if bullet else ""
        if bullet:      # '제한 조건:' 처럼 제목만 있는 첫 줄은 내용과 한 줄로
            ko = re.sub(r"([:：])\n", r"\1 ", ko) if ko else ko
            zh = re.sub(r"([:：])\n", r"\1", zh)
        if label:       # 어느 맵의 기믹인지 ('[OS-EX-1 맑은 물을 마셔라 · 하드] ')
            text.insert("end", head)
            text.insert("end", f"[{label}] ", "meta")
            head = ""
        if ko:
            text.insert("end", head + ko, ("name",) if short and not bullet else ())
        else:
            text.insert("end", head + zh, ("missing",))
        text.insert("end", "\n")
        if self.show_zh.get() and ko and via != "same":
            text.insert("end", zh + "\n", "zh")

    def _want_icons(self, doc: EventDoc) -> None:
        """이 이벤트의 적 아이콘 가운데 아직 없는 것을 받으러 보낸다 (이미 보낸 것은 다시 보내지 않는다)."""
        gen = self._icon_gen
        for _title, items in doc.sections:
            for item in items:
                eid = item.enemy_id
                if eid and eid not in self._photos and eid not in self._icon_asked:
                    self._icon_asked.add(eid)
                    try:
                        self._icon_pool.submit(self._icon_work, gen, eid)
                    except RuntimeError:    # 창을 닫는 중
                        return

    def _icon_work(self, gen: int, enemy_id: str) -> None:
        if self.closed or gen != self._icon_gen:
            return      # 그 사이 다른 이벤트를 골랐다
        path = self.icons.get(enemy_id)
        if not path or self.closed:
            return      # 못 받았으면 글만 보인다
        try:
            with Image.open(path) as im:
                img = im.convert("RGBA").resize((ICON_SIZE, ICON_SIZE), Image.LANCZOS)
        except (OSError, ValueError):
            return
        self._ui(self._icon_ready, gen, enemy_id, img)

    def _icon_ready(self, gen: int, enemy_id: str, img) -> None:
        if self.closed:
            return
        text = self.ev_text
        if enemy_id not in self._photos:
            # 글 상자 바탕색에 미리 합성해 둔다 (투명한 가장자리가 어두운 테마에서 흰 테두리로 보이지 않게)
            r, g, b = (v // 257 for v in self.win.winfo_rgb(text.cget("background")))
            base = Image.new("RGBA", img.size, (r, g, b, 255))
            base.alpha_composite(img)
            self._photos[enemy_id] = ImageTk.PhotoImage(base.convert("RGB"), master=self.win)
        mark = "icon:" + enemy_id
        if gen != self._icon_gen or mark not in text.mark_names():
            return
        text.configure(state="normal")
        text.image_create(mark, image=self._photos[enemy_id], padx=4, pady=2, align="center")
        text.mark_unset(mark)
        text.configure(state="disabled")

    def _mt_event(self) -> None:
        if not self.doc or self.ev_busy:
            return
        items = missing(self.doc)
        if not items:
            return
        self.ev_busy = True
        stop = self.ev_stop = threading.Event()
        self.mt_btn.configure(state="disabled")
        self.stop_btn.pack(side="left", padx=(6, 0))
        self._run(self._mt_event_work, self.doc, items, stop)

    def _mt_event_work(self, doc: EventDoc, items: list[Item], stop: threading.Event) -> None:
        done = 0
        note = ""
        try:
            for n, item in enumerate(items):
                if stop.is_set() or self.closed:
                    note = "멈췄습니다."
                    break
                if n:
                    time.sleep(MT_GAP)
                try:
                    ko, label = self.res.translate(item.zh)
                except mt_mod.QuotaExhausted:
                    note = "번역기 한도를 다 써서 멈췄습니다 (설정 탭에서 번역기를 바꿀 수 있습니다)."
                    break
                except Exception as exc:
                    errlog.write("이벤트 글 기계 번역 실패", True, note=f"원문: {item.zh[:80]}")
                    note = f"번역 실패로 멈췄습니다: {exc}"
                    break
                if ko and ko != mt_mod.FAILED:
                    # 오버레이와 같은 번역캐시에 적는다 (게임 화면에 같은 글이 나오면 바로 쓰인다)
                    self.res.cache.put(item.zh, ko, label)
                    done += 1
                if n % 5 == 4:
                    self._ui(self.status.set, f"기계 번역 중… {n + 1}/{len(items)}")
            fill(self.res, doc)
        finally:
            self._ui(self._mt_event_done, doc, done, note)

    def _mt_event_done(self, doc: EventDoc, done: int, note: str) -> None:
        self.ev_busy = False
        self.stop_btn.pack_forget()
        self.status.set(f"{done}줄을 기계 번역해 번역캐시에 적었습니다. {note}".strip())
        if self.doc is doc:
            self._draw_event()
        else:
            self.mt_btn.configure(state="normal")

    # ---------------------------------------------------------------- 공지
    def _load_notices(self) -> None:
        bundle = load_bundle(self.res.pack.folder, self.cfg.get("pack_url", ""))
        items, note = fetch_list(self.store)
        if not items and bundle:
            # 공지 목록을 못 받았고 지난번 목록도 없다: 묶음에 든 공지라도 보인다
            items = bundle_entries(bundle)
            note = note + " 번역 묶음에 든 공지를 보여 줍니다."
        self._ui(self._got_notices, items, note, bundle)
        # 묶음에 없는 공지의 제목만 목록째 한 번 기계 번역해 둔다 (저장되므로 다음부터는 요청이 없다)
        titles = [_title(x.get("title")) for x in items if bundled(bundle, x) is None]
        if any(not self.store.ko(t) and tn.has_cjk(t) for t in titles):
            translate_paragraphs(self.res, self.store, titles, threading.Event())
            self._ui(self._fill_notices)

    def _got_notices(self, items: list[dict], note: str, bundle: dict[str, dict]) -> None:
        self.bundle = bundle
        self.notices = items
        self._fill_notices()
        if note:
            self.status.set(note)
            if not items:
                self._message(self.no_text, note + "\n\n공지 사이트의 글을 '붙여넣기 번역' 탭에 붙여 넣어 번역할 수 있습니다.")

    def _fill_notices(self) -> None:
        tree = self.no_tree
        picked = tree.selection()
        tree.delete(*tree.get_children())
        q = self.query.get().strip().lower() if self.tabs.index("current") == 1 else ""
        for n, x in enumerate(self.notices):
            zh = _title(x.get("title"))
            saved = bundle_title(bundled(self.bundle, x)) or (self.store.ko(zh) or [None])[0]
            label = saved or zh
            if q and q not in label.lower() and q not in zh.lower():
                continue
            cat = CATEGORY.get(x.get("category"), "")
            tree.insert("", "end", iid=str(n), text=f"[{cat}] {label}" if cat else label,
                        values=(x.get("displayTime", ""),))
        if picked and tree.exists(picked[0]):
            tree.selection_set(picked[0])

    def _on_notice(self, _e=None) -> None:
        sel = self.no_tree.selection()
        if not sel:
            return
        entry = self.notices[int(sel[0])]
        # 목록을 다시 채우면(제목 번역·찾기) 같은 줄이 다시 골라진다. 그때는 받기·번역을 새로 시작하지 않는다
        if entry is self._notice_pick:
            return
        self._notice_pick = entry
        self.no_stop.set()      # 앞서 고른 공지 번역은 그만둔다 (번역한 문단은 저장돼 있다)
        self._message(self.no_text, f"{_title(entry.get('title'))}\n받아서 번역하는 중…")
        stop = self.no_stop = threading.Event()
        self._run(self._load_notice, entry, stop)

    def _load_notice(self, entry: dict, stop: threading.Event) -> None:
        found = bundled(self.bundle, entry)
        if found is not None:   # 배포자가 번역해 둔 공지: 본문을 받지 않고 그 번역을 쓴다
            title, header, paras, links = from_bundle(self.res, self.store, found, stop,
                                                      progress=lambda s: self._ui(self.status.set, s))
            self._ui(self._got_notice, (title, header, paras, links, entry))
            return
        try:
            item = fetch_item(self.store, entry)
        except (requests.RequestException, ValueError) as exc:
            self._ui(self._notice_failed, entry, f"공지를 받지 못했습니다 ({type(exc).__name__}).\n"
                                                 "잠시 뒤 다시 고르거나, 공지 글을 '붙여넣기 번역' 탭에 붙여 넣어 주세요.")
            return
        paras, images = html_paragraphs(item.get("content") or "")
        title = _title(item.get("title") or entry.get("title"))
        header = _title(item.get("header"))
        done = translate_paragraphs(self.res, self.store, [title, header] + paras, stop,
                                    progress=lambda s: self._ui(self.status.set, s))
        links = images + [u for u in (item.get("jumpLink"), item.get("bannerImageUrl")) if u]
        self._ui(self._got_notice, (done[0], done[1], done[2:], links, entry))

    def _notice_failed(self, entry: dict, msg: str) -> None:
        if entry is self._notice_pick:
            self._notice_pick = None        # 같은 공지를 다시 고르면 다시 받는다
            self._message(self.no_text, msg)

    def _got_notice(self, doc) -> None:
        if doc[4] is not self._notice_pick:
            return      # 그 사이 다른 공지를 골랐다
        self.notice_doc = doc
        left = sum(1 for _zh, ko, _via in doc[2] if not ko)
        self.status.set("번역했습니다." if not left else
                        f"번역 못 한 문단 {left}개 (다른 공지를 골랐다가 다시 고르면 이어서 번역합니다).")
        self._fill_notices()
        self._draw_notice()

    def _draw_notice(self) -> None:
        if not self.notice_doc:
            return
        title, header, paras, links, entry = self.notice_doc
        text = self.no_text
        y = text.yview()[0]
        self._begin(text)
        text.insert("end", (title[1] or title[0]) + "\n", "h1")
        meta = [entry.get("displayTime", ""), CATEGORY.get(entry.get("category"), "")]
        if self.show_zh.get() and title[1]:
            meta.append(title[0])
        text.insert("end", "   ".join(m for m in meta if m) + "\n", "meta")
        if header[0] and header[0] != title[0]:
            self._item(text, header[0], header[1], header[2])
            text.insert("end", "\n")
        if not paras:
            text.insert("end", "글이 없는 공지입니다 (그림으로 된 공지).\n", "missing")
        for zh, ko, via in paras:
            m = re.fullmatch(r"\[그림 (\d+)\]", zh)
            if m and int(m.group(1)) <= len(links):
                url = links[int(m.group(1)) - 1]
                tag = f"url{m.group(1)}"
                text.insert("end", f"[그림 {m.group(1)} 열기 ↗]\n", ("link", tag))
                text.tag_bind(tag, "<Button-1>", lambda _e, u=url: webbrowser.open(u))
                continue
            self._item(text, zh, ko, via)
        self._end(text, y)

    # ---------------------------------------------------------------- 붙여넣기
    def _paste_go(self) -> None:
        raw = self.paste_in.get("1.0", "end").strip()
        if not raw or self.tx_busy:
            return
        paras = [re.sub(r"[ \t]+", " ", p).strip() for p in raw.splitlines()]
        paras = [p for p in paras if p]
        self.tx_stop.set()
        stop = self.tx_stop = threading.Event()
        self.tx_busy = True
        self.paste_btn.configure(state="disabled")
        self._message(self.pa_text, "번역하는 중…")
        self._run(self._paste_work, paras, stop)

    def _paste_work(self, paras: list[str], stop: threading.Event) -> None:
        try:
            done = translate_paragraphs(self.res, self.store, paras, stop,
                                        progress=lambda s: self._ui(self.status.set, s))
        except Exception:
            self._ui(self._got_paste, [(p, None, "missing") for p in paras])
            raise
        self._ui(self._got_paste, done)

    def _got_paste(self, done) -> None:
        self.paste_doc = done
        self.tx_busy = False
        self.paste_btn.configure(state="normal")
        left = sum(1 for _zh, ko, _via in done if not ko)
        self.status.set("번역했습니다." if not left else f"번역 못 한 문단 {left}개.")
        self._draw_paste()

    def _draw_paste(self) -> None:
        if not self.paste_doc:
            return
        text = self.pa_text
        self._begin(text)
        for zh, ko, via in self.paste_doc:
            self._item(text, zh, ko, via)
        self._end(text, 0.0)

    # ---------------------------------------------------------------- 글 상자 도우미
    def _begin(self, text: tk.Text) -> None:
        text.configure(state="normal")
        text.delete("1.0", "end")

    def _end(self, text: tk.Text, y: float) -> None:
        text.configure(state="disabled")
        text.yview_moveto(y)
        self._highlight(text)

    def _message(self, text: tk.Text, msg: str) -> None:
        self._begin(text)
        text.insert("end", msg, "missing")
        text.configure(state="disabled")

    def _copy(self, text: tk.Text, selection: bool = False):
        try:
            data = text.get("sel.first", "sel.last") if selection else text.get("1.0", "end").strip()
        except tk.TclError:
            data = "" if selection else text.get("1.0", "end").strip()
        if data:
            self.win.clipboard_clear()
            self.win.clipboard_append(data)
            if not selection:
                self.status.set("글 전체를 클립보드에 복사했습니다.")
        return "break"

    def _current_text(self) -> tk.Text:
        return (self.ev_text, self.no_text, self.pa_text)[self.tabs.index("current")]

    def _on_query(self) -> None:
        tab = self.tabs.index("current")
        if tab == 0:
            self._fill_events()
        elif tab == 1:
            self._fill_notices()
        for text in (self.ev_text, self.no_text, self.pa_text):
            self._highlight(text)

    def _highlight(self, text: tk.Text) -> None:
        text.tag_remove("hit", "1.0", "end")
        text.tag_remove("hitnow", "1.0", "end")
        q = self.query.get().strip()
        if not q:
            self.hits_var.set("")
            return
        count, start = 0, "1.0"
        while True:
            pos = text.search(q, start, stopindex="end", nocase=True)
            if not pos:
                break
            end = f"{pos}+{len(q)}c"
            text.tag_add("hit", pos, end)
            start = end
            count += 1
        if text is self._current_text():
            self.hits_var.set(f"{count}곳" if count else "없음")

    def _next_hit(self) -> str:
        text = self._current_text()
        ranges = text.tag_ranges("hit")
        if not ranges:
            return "break"
        now = text.tag_ranges("hitnow")
        after = now[1] if now else "1.0"
        text.tag_remove("hitnow", "1.0", "end")
        starts = ranges[0::2]
        pick = next((i for i, s in enumerate(starts) if text.compare(s, ">=", after)), 0)
        text.tag_add("hitnow", starts[pick], ranges[pick * 2 + 1])
        text.see(starts[pick])
        self.hits_var.set(f"{pick + 1}/{len(starts)}곳")
        return "break"
