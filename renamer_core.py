"""Shared logic for the DLsite renamer GUI (dlsite_renamer.py) and CLI (dlsite_renamer-cli.py).

The design notes are in scratchpad.md (sections 1.1 - 1.11).
"""
import errno
import json
import math
import os
import random
import re
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlsplit

# ---------------------------------------------------------------------------
# Work code (scratchpad 1.1, verified against DLsite 2026-11-11)
# Prefix RJ / RE / BJ / VJ, followed by exactly 6 or exactly 8 digits.
# ---------------------------------------------------------------------------
WORK_CODE = re.compile(r'(?<![A-Z0-9])(RJ|RE|BJ|VJ)(\d{8}|\d{6})(?!\d)')


def find_work_codes(name):
    """Return every distinct work code in a file/folder base name, in order."""
    codes = []
    for m in WORK_CODE.finditer(unicodedata.normalize('NFC', name).upper()):
        code = m.group(1) + m.group(2)
        if code not in codes:
            codes.append(code)
    return codes


# ---------------------------------------------------------------------------
# Name normalization (scratchpad 1.10, 1.11)
# ---------------------------------------------------------------------------
def _fullwidth(ch):
    return chr(ord(ch) + 0xFEE0)


# macOS SMB clients send NTFS-illegal characters as private-use code points
# (Samba source3/lib/string_replace.c).
_PUA_TABLE = {cp: None for cp in range(0xF001, 0xF020)}           # control chars 0x01-0x1F
_PUA_TABLE[0xF020] = '"'                                            # -> handled by the quote table
_PUA_TABLE.update({0xF021 + i: _fullwidth(c) for i, c in enumerate('*:<>?\\|')})
_PUA_TABLE[0xF028] = None                                           # trailing space
_PUA_TABLE[0xF029] = None                                           # trailing dot

# Every double-quote variant becomes an ASCII apostrophe; single quotes are kept.
_QUOTE_TABLE = {ord(c): "'" for c in '"“”„‟＂'}

# Remaining characters that are illegal on Windows/SMB -> full width; control chars removed.
_ILLEGAL_TABLE = {ord(c): _fullwidth(c) for c in '\\/:*?<>|'}
_ILLEGAL_TABLE.update({cp: None for cp in range(0x00, 0x20)})
_ILLEGAL_TABLE[0x7F] = None

_HALFWIDTH_KANA = re.compile(r'[｡-ﾟ]+')


def _widen_kana(match):
    s = unicodedata.normalize('NFC', unicodedata.normalize('NFKC', match.group()))
    # A voiced mark with nothing to attach to stays combining after NFKC: use the spacing form.
    return s.replace('゙', '゛').replace('゚', '゜')


def normalize_name(name, collapse_spaces=False):
    """Clean one file/folder name so it is identical everywhere (Mac, Windows, Linux NAS).

    collapse_spaces: also turn runs of whitespace into one space (used for template names,
    as the renamer always did; repair of existing names leaves inner spaces alone).
    Returns '' only if nothing usable is left.
    """
    s = unicodedata.normalize('NFC', name)
    s = s.translate(_PUA_TABLE)
    s = s.translate(_QUOTE_TABLE)
    s = _HALFWIDTH_KANA.sub(_widen_kana, s)
    s = s.translate(_ILLEGAL_TABLE)
    if collapse_spaces:
        s = ' '.join(s.split())
    s = s.strip(' ').rstrip(' .')
    return unicodedata.normalize('NFC', s)


def repair_name(name):
    """Normalized version of an existing name, or the name itself if nothing usable would be left."""
    return normalize_name(name) or name


def name_bytes(name):
    """Bytes the name needs on a share: the larger of its NFC and NFD UTF-8 lengths (scratchpad 1.8)."""
    return max(len(unicodedata.normalize(form, name).encode('utf-8')) for form in ('NFC', 'NFD'))


# ---------------------------------------------------------------------------
# Template rendering (scratchpad 1.7) and length limit (scratchpad 1.8)
# ---------------------------------------------------------------------------
KEYWORDS = re.compile(r'release_date|work_age|workno|circle|author|title|type|cv')
SCRAPED_KEYWORDS = ('title', 'circle', 'work_age', 'release_date', 'type')


class NameTooLong(Exception):
    pass


# Natural breaks for shortened titles (Phase 5). A cut is moved back to the nearest break that keeps
# at least MIN_KEEP of the longest title that fits.
MIN_KEEP = 0.6
_OPENING = set('「『【（([［〈《〔｛{“‘')
_BREAK_BEFORE = _OPENING | set('～〜')                            # subtitle markers start a new part
_BREAK_AFTER = set(' \u3000、。，．,!！?？…‥」』】）)］]〉》〕｝}♪★☆♡♥')
_TRAILING_JUNK = set(' \u3000、，,・/／|｜×✖⇒→＋+&＆#＃-－:：～〜~') | _OPENING


def _script(ch):
    """Script class for weak breaks; None = continues the previous run (ー, combining marks)."""
    if ch == 'ー' or unicodedata.combining(ch):
        return None
    o = ord(ch)
    if 0x30A0 <= o <= 0x30FF or 0x31F0 <= o <= 0x31FF:
        return 'kata'
    if 0x3040 <= o <= 0x309F:
        return 'hira'
    if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or ch in '々〆':
        return 'kanji'
    return 'latin' if ch.isalnum() else 'other'


def _weak_break(title, j):
    """After an emoji/symbol, or where the script changes (never kanji→hiragana: that splits okurigana)."""
    if unicodedata.category(title[j - 1]) == 'So':
        return True
    a, b = _script(title[j - 1]), _script(title[j])
    return bool(a and b and a != b and 'other' not in (a, b) and (a, b) != ('kanji', 'hira'))


def natural_cut(title, k):
    """Shorten title to at most k characters, ending at a natural break where possible."""
    if k >= len(title):
        return title
    low = max(1, int(k * MIN_KEEP))
    cut = k
    ok = [j for j in range(k, low - 1, -1) if not unicodedata.combining(title[j])]
    strong = [j for j in ok if title[j - 1] in _BREAK_AFTER or title[j] in _BREAK_BEFORE]
    if strong:
        cut = strong[0]
    else:
        weak = [j for j in ok if _weak_break(title, j)]
        if weak:
            cut = weak[0]
    t = title[:cut]
    while t and t[-1] in _TRAILING_JUNK:
        t = t[:-1]
    return t or title[:k].rstrip()


def prepare_template(template, fields):
    """Apply the existing empty-list rules to the template before substitution."""
    if not fields.get('author'):
        template = template.replace('(author)', '')
    if not fields.get('cv'):
        template = template.replace('(CV. cv)', '')
    return template


def missing_fields(template, fields):
    """Fields the template uses but DLsite did not provide.

    An empty CV/author list is normal (the template's "(CV. cv)" / "(author)" is removed);
    None means unknown (only basic data was available), which counts as missing.
    """
    raw = set(KEYWORDS.findall(template))
    used = set(KEYWORDS.findall(prepare_template(template, fields)))
    missing = [k for k in SCRAPED_KEYWORDS if k in used and not fields.get(k)]
    return missing + [k for k in ('cv', 'author') if k in raw and fields.get(k) is None]


def _render(template, values):
    # One pass over the template only: text that comes from a value is never scanned again.
    return KEYWORDS.sub(lambda m: values[m.group()], template)


def build_name(template, code, fields, ext, max_bytes):
    """Return (new_name, title_was_shortened). Raises NameTooLong.

    Only the title is shortened; every other field, the template text and the extension stay whole.
    """
    template = prepare_template(template, fields)
    values = {
        'workno': code,
        'circle': fields.get('circle') or '',
        'work_age': fields.get('work_age') or '',
        'release_date': fields.get('release_date') or '',
        'type': fields.get('type') or '',
        'author': ','.join(fields.get('author') or []),
        'cv': ','.join(fields.get('cv') or []),
    }
    ext = unicodedata.normalize('NFC', ext)
    title = normalize_name(fields.get('title') or '', collapse_spaces=True)

    def make(t):
        return normalize_name(_render(template, dict(values, title=t)), collapse_spaces=True) + ext

    full = make(title)
    if name_bytes(full) <= max_bytes:
        return full, False
    if 'title' not in KEYWORDS.findall(template):
        raise NameTooLong(full)

    # Valid cut points: never directly before a combining mark.
    cuts = [k for k in range(len(title)) if not unicodedata.combining(title[k])]
    lo, hi, best, best_k = 0, len(cuts) - 1, None, 0
    while lo <= hi:  # largest cut that fits (name length grows with the cut)
        mid = (lo + hi) // 2
        candidate = make(title[:cuts[mid]].rstrip())
        if name_bytes(candidate) <= max_bytes:
            best, best_k, lo = candidate, cuts[mid], mid + 1
        else:
            hi = mid - 1
    if best is None:
        raise NameTooLong(full)
    # Move the cut back to a natural break (never longer, so it still fits).
    natural = make(natural_cut(title, best_k))
    return (natural if name_bytes(natural) <= max_bytes else best), True


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DEFAULT_TEMPLATE = 'workno title '
DEFAULT_MAX_NAME_BYTES = 255
DEFAULT_REQUEST_DELAY = 1.0


@dataclass
class Config:
    templates: dict = field(default_factory=lambda: {'rj': DEFAULT_TEMPLATE, 'bj': DEFAULT_TEMPLATE,
                                                     'vj': DEFAULT_TEMPLATE})
    max_name_bytes: int = DEFAULT_MAX_NAME_BYTES
    request_delay: float = DEFAULT_REQUEST_DELAY   # seconds between DLsite requests (plus random jitter)
    asmr_one_fallback: bool = True                 # second fallback: ASMR.ONE (RJ/VJ voice works)

    def template_for(self, code):
        prefix = code[:2].lower()
        if prefix == 're':
            return self.templates.get('re', self.templates['rj'])
        return self.templates[prefix]


def load_config(basedir, log):
    """Read config.json (creating the default one if missing). The template format is unchanged."""
    fname = os.path.join(basedir, 'config.json')
    cfg = Config()
    if not os.path.exists(fname):
        default = {'replace_rules': [{'type': t, 'from': '', 'to': DEFAULT_TEMPLATE} for t in ('rj', 'bj', 'vj')]}
        try:
            with open(fname, 'w', encoding='utf-8') as f:
                json.dump(default, f, ensure_ascii=False, sort_keys=False, indent=4)
        except OSError as err:
            log(f"**無法建立配置文件: {err}")
        log("**使用默認命名模板:")
        log("  " + DEFAULT_TEMPLATE.strip() + "\n")
        return cfg
    try:
        with open(fname, 'r', encoding='utf-8') as f:
            config = json.load(f)
        for tag in config.get('replace_rules') or []:
            kind = str(tag.get('type', '')).lower()
            if 'workno' in tag.get('to', ''):
                cfg.templates[kind] = tag['to']
                log(f"**使用自定義{kind.upper()}命名模板:")
                log("  " + tag['to'].strip() + "\n")
            else:
                log("**模板格式錯誤: 模板中必須包含\"workno\"!")
                log("  使用默認命名模板: " + DEFAULT_TEMPLATE.strip() + "\n")
    except (OSError, ValueError, TypeError, AttributeError) as err:
        log(f"**配置文件讀取失敗, 使用默認設定: {err}\n")
        return Config()

    if 'max_name_bytes' in config:
        value = config['max_name_bytes']
        try:
            limit = int(value) if isinstance(value, str) else value
            if type(limit) is not int or limit < 1:
                raise ValueError
            cfg.max_name_bytes = limit
        except ValueError:
            log(f"**max_name_bytes 必須是正整數，使用預設值 {cfg.max_name_bytes}")
    if 'request_delay' in config:
        value = config['request_delay']
        try:
            delay = float(value)
            if isinstance(value, bool) or not math.isfinite(delay) or delay < 0:
                raise ValueError
            cfg.request_delay = delay
        except (TypeError, ValueError, OverflowError):
            log(f"**request_delay 必須是有限的非負數，使用預設值 {cfg.request_delay}")
    if 'asmr_one_fallback' in config:
        value = config['asmr_one_fallback']
        cfg.asmr_one_fallback = value is True
        if not isinstance(value, bool):
            log("**asmr_one_fallback 必須是 JSON 布林值，已停用 ASMR.ONE")
    return cfg


# ---------------------------------------------------------------------------
# DLsite access (scratchpad 1.3, 1.4 and the Phase 3 product.json research)
#   1. product.json  -> every field, every DLsite section, one request
#   2. blocked (403/429/503/529) -> back off, fresh session, retry
#   3. still blocked -> ajax product info (title, date, age, cover only)
# ---------------------------------------------------------------------------
PRODUCT_URL = 'https://www.dlsite.com/maniax/api/=/product.json'
INFO_URL = 'https://www.dlsite.com/maniax/product/info/ajax'
WORK_PAGE = 'https://www.dlsite.com/{site}/work/=/product_id/{code}.html'
BLOCKED_STATUSES = (403, 429, 503, 529)
RETRYABLE_STATUSES = (*BLOCKED_STATUSES, 500, 502, 504)
GAME_TYPES = ["アクション", "クイズ", "アドベンチャー", "ロールプレイング", "テーブル", "デジタルノベル",
              "シミュレーション", "タイピング", "シューティング", "パズル", "その他ゲーム"]
AGE_LABELS = {1: '全年齢', 2: 'R-15', 3: 'R18'}  # same text the work pages show


@dataclass
class WorkInfo:
    status: int           # 200 ok, 404 not on DLsite, 0 network error, else the HTTP status
    url: str
    fields: dict = None   # None unless status == 200
    error: str = ''       # network error message when status == 0
    partial: str = ''      # why only basic info is available ('' = full data)
    abort: 'BatchAborted' = None  # usable data with a stop decision for subsequent lookups
    asmr_rescued: bool = False   # ASMR.ONE made a previously unusable result usable for the template


class BatchAborted(Exception):
    """Stop asking DLsite for more works (still failing after the cool-down, or the fallback covers it)."""

    def __init__(self, message, fallback=False):
        super().__init__(message)
        self.fallback = fallback  # True: ASMR.ONE supplied the data, so no pause was needed


class ProcessingStopped(Exception):
    """The user stopped the batch before the current item could be applied."""


@dataclass(frozen=True)
class Activity:
    kind: str
    source: str = ''
    seconds: float = 0


def _emit_activity(callback, kind, source='', seconds=0):
    if callback is not None:
        callback(Activity(kind, source, seconds))


def _check_stop(stop):
    if stop is not None and stop.is_set():
        raise ProcessingStopped


def _wait(seconds, stop, sleep=time.sleep):
    if stop is None:
        sleep(seconds)
    elif stop.wait(seconds):
        raise ProcessingStopped


def _retry_after_seconds(value):
    try:
        if value.isascii() and value.isdigit():
            return float(value)
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0, when.timestamp() - time.time())
    except (ValueError, OverflowError, OSError):
        return None


def _yymmdd(date):
    m = re.match(r'(\d{4})-(\d{2})-(\d{2})', '' if date is None else date)
    return m.group(1)[2:] + m.group(2) + m.group(3) if m else None


def _cover_url(url):
    """Absolute cover URL, or '' for none (DLsite uses a no_img_main.gif placeholder for works without one)."""
    if not url or '/no_img' in url:
        return ''
    return 'https:' + url if url.startswith('//') else url


def _work_type(label):
    return "ゲーム" if label in GAME_TYPES else label


def fields_from_product(w):
    """Fields from one product.json entry."""
    creaters = w.get('creaters')
    voices = creaters.get('voice_by') if isinstance(creaters, dict) else None
    image = w.get('image_main')
    return {
        'title': w.get('work_name') or None,
        'circle': w.get('maker_name') or None,
        'cv': [v['name'] for v in voices or [] if isinstance(v, dict) and v.get('name')],
        'author': [a['author_name'] for a in w.get('author') or [] if isinstance(a, dict) and a.get('author_name')],
        'type': _work_type(w.get('work_type_string')) or None,
        'work_age': AGE_LABELS.get(w.get('age_category')),
        'release_date': _yymmdd(w.get('regist_date')),
        'img_url': _cover_url(image.get('url') if isinstance(image, dict) else ''),
        'site_id': w.get('site_id'),
    }


def _is_translation(t):
    return isinstance(t, dict) and bool(t.get('is_parent') or t.get('is_child'))


def fields_from_info(w):
    """Fields from the basic info endpoint. circle/cv/author/type are unknown (None)."""
    date = _yymmdd(w.get('regist_date'))
    return {
        'title': w.get('work_name') or None,
        'circle': None, 'cv': None, 'author': None, 'type': None,
        'work_age': AGE_LABELS.get(w.get('age_category')),
        'release_date': None if (w.get('regist_date') or '').startswith('5100') else date,  # 5100 = no date
        'img_url': _cover_url(w.get('work_image')),
        'site_id': w.get('site_id'),
        'translation': _is_translation(w.get('translation_info')),
    }


class SourceError(Exception):
    """One DLsite source could not answer. status: HTTP status, 0 = network error, -2 = unusable response."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


DEFAULT_SITE = {'RJ': 'maniax', 'RE': 'maniax', 'BJ': 'books', 'VJ': 'pro'}  # when basic info is unavailable
_WORK_PAGE_PATH = re.compile(r'/[\w-]+/(?:work|announce)/=/product_id/(\w+)\.html/?')


def _source_fields(parser, data):
    """Validate fields shared by the naming and cover pipelines."""
    try:
        fields = parser(data)
        for key in (*SCRAPED_KEYWORDS, 'site_id', 'img_url'):
            value = fields.get(key)
            if value is not None and not isinstance(value, str):
                raise TypeError(key)
        for key in ('cv', 'author'):
            value = fields.get(key)
            if value is not None and not all(isinstance(name, str) for name in value):
                raise TypeError(key)
        if not fields.get('title', '').strip():
            raise ValueError('missing work title')
    except (TypeError, ValueError, AttributeError) as err:
        raise SourceError(-2, f'unusable metadata: {err}') from err
    return fields


def _work_page_code(url, code):
    parts = urlsplit(url or '')
    if parts.scheme != 'https' or parts.netloc != 'www.dlsite.com':
        return None
    match = _WORK_PAGE_PATH.fullmatch(parts.path)
    if match and (match[1] == code or parse_qs(parts.query).get('translation') == [code]):
        return match[1]
    return None


def is_work_page(url, code):
    """The final URL after redirects represents this code or its translation's parent page."""
    return _work_page_code(url, code) is not None


_PAGE_CIRCLE_LABELS = ('サークル名', 'ブランド名', '出版社名')


def parse_work_page(content):
    """Fields from a DLsite work page; supports the legacy (th/td) and the new (dt/dd) layout.

    Labels are Japanese because the client sends the locale=ja_JP cookie.
    """
    from lxml import html
    if isinstance(content, bytes):  # DLsite pages are UTF-8; do not let lxml guess (it assumes Latin-1)
        content = content.decode('utf-8', 'replace')
    tree = html.fromstring(content)

    def clean(text):
        return re.sub(r'\s+', ' ', text or '').strip()

    def cell(*labels):
        for label in labels:
            for key in tree.xpath('//th | //dt'):
                if clean(key.text_content()) == label and key.getnext() is not None:
                    return key.getnext()
        return None

    def links(c):
        if c is None:
            return []
        values = [clean(a.text_content()) for a in c.xpath('.//a')]
        return [v for v in values if v and v != 'フォローする']

    def first_text(c):
        if c is None:
            return None
        values = links(c) or [clean(t) for t in c.xpath('.//span//text()') if clean(t)] or [clean(c.text_content())]
        return values[0] if values and values[0] else None

    h1 = tree.xpath('//h1[@id="work_name"]')
    cv_cell = cell('声優')
    cv = links(cv_cell) or ([v.strip() for v in clean(cv_cell.text_content()).split('/') if v.strip()]
                            if cv_cell is not None else [])
    date = re.search(r'(\d{4})年(\d{1,2})月(\d{1,2})日', clean(cell('販売日').text_content())
                     if cell('販売日') is not None else '')
    work_type = first_text(cell('作品形式'))
    og = tree.xpath('//meta[@property="og:image"]/@content')
    return {
        'title': clean(h1[0].text_content()) or None if h1 else None,
        'circle': first_text(cell(*_PAGE_CIRCLE_LABELS)),
        'cv': cv,
        'author': links(cell('著者')),
        'type': _work_type(work_type) if work_type else None,
        'work_age': first_text(cell('年齢指定')),
        'release_date': f'{date.group(1)[2:]}{int(date.group(2)):02d}{int(date.group(3)):02d}' if date else None,
        'img_url': _cover_url(og[0] if og else ''),
    }


class DlsiteClient:
    """Talks to DLsite with bounded HTTP retries and a fresh session after a block."""

    def __init__(self, log=print, sleep=time.sleep, backoff=(5, 15, 45), block_limit=3, cooldown=300,
                 timeout=(5, 20), session_factory=None, stop=None, clock=time.monotonic, activity=None):
        self.log, self.sleep = log, sleep
        self.stop = stop
        self.activity = activity
        self.backoff, self.block_limit, self.cooldown, self.timeout = backoff, block_limit, cooldown, timeout
        self._session_factory = session_factory or self._make_session
        self.blocked_streak = 0      # works in a row without full data (any source)
        self.cooled_down = False
        self.api_failures = 0        # product API failures in a row
        self.api_down = False        # skip the product API for the rest of the run
        self.rescued = 0             # works in the current failure streak that ASMR.ONE supplied
        self.clock = clock
        self.failback_at = None
        self.retry_after_until = 0
        self.session = self._session_factory()

    # -- session -----------------------------------------------------------
    def _make_session(self):
        import requests
        session = requests.Session()
        session.headers.update({
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'Accept-Language': 'ja,en;q=0.8',
            'Referer': 'https://www.dlsite.com/',
        })
        session.cookies.update({'adultchecked': '1', 'locale': 'ja_JP'})
        return session

    # -- requests ----------------------------------------------------------
    def _retry_after(self, response, attempt):
        delay = _retry_after_seconds(response.headers.get('Retry-After', ''))
        if delay is not None:
            return min(delay, self.cooldown)
        return self.backoff[attempt] + random.uniform(0, self.backoff[attempt] / 3)

    def _get(self, url, params, retry=True):
        """Retry configured HTTP statuses here. Transport errors reach fallback directly."""
        retries = len(self.backoff) if retry else 0
        for attempt in range(retries + 1):
            _check_stop(self.stop)
            _emit_activity(self.activity, 'lookup' if retry else 'probe', 'DLsite')
            response = self.session.get(url, params=params, timeout=self.timeout)
            if response.status_code in (429, 503):
                delay = _retry_after_seconds(response.headers.get('Retry-After', ''))
                if delay is not None:
                    self.retry_after_until = max(self.retry_after_until, self.clock() + delay)
            if response.status_code not in RETRYABLE_STATUSES or attempt == retries:
                return response
            wait = self._retry_after(response, attempt)
            self.log(f"**DLsite 回應 HTTP {response.status_code}, {wait:.0f} 秒後重試 "
                     f"({attempt + 1}/{len(self.backoff)})")
            _emit_activity(self.activity, 'retry', 'DLsite', wait)
            _wait(wait, self.stop, self.sleep)
            if response.status_code in BLOCKED_STATUSES:
                self.session = self._session_factory()
        return response

    def fetch(self, code):
        """Return a WorkInfo for one work code. Raises BatchAborted.

        product.json -> (if it fails in any way) basic info + the work's web page.
        """
        if self.api_down:
            api_error = SourceError(-2, 'skipped (product API failed earlier in this run)')
        else:
            try:
                product = self._product(code)
            except SourceError as err:
                api_error = err
                self._api_failed(err)
            else:
                self.api_failures = 0
                if product:
                    self._service_ok()
                    return product
                # Empty: no full data. Some listings (per-chapter comics 【話販売】, unreleased works) only have
                # basic info; unknown codes have nothing.
                return self._fallback(code, None)
        return self._fallback(code, api_error)

    def try_failback(self, code):
        """After a batch stop, probe the product endpoint once when the cooldown has elapsed."""
        if self.failback_at is None or self.clock() < self.failback_at:
            return None
        try:
            result = self._product(code, retry=False)
        except SourceError as err:
            self.log(f"**DLsite 試查失敗: {err.reason}")
            result = None
        if result is None:
            self.failback_at = max(self.clock() + self.cooldown, self.retry_after_until)
            _emit_activity(self.activity, 'paused', 'DLsite')
            return None
        self.failback_at = None
        self.api_down, self.api_failures = False, 0
        self._service_ok()
        self.log("**DLsite 試查成功，恢復查詢")
        _emit_activity(self.activity, 'restored', 'DLsite')
        return result

    # -- sources -------------------------------------------------------------
    def _request(self, url, params, retry=True):
        """GET (with the blocked back-off); network errors become SourceError."""
        try:
            return self._get(url, params, retry)
        except OSError as err:  # requests' network errors are OSError subclasses
            raise SourceError(0, f'network error: {err}')

    @staticmethod
    def _check(r):
        if r.status_code in BLOCKED_STATUSES:
            raise SourceError(r.status_code, f'HTTP {r.status_code} (blocked)')
        if r.status_code != 200:
            raise SourceError(r.status_code, f'HTTP {r.status_code}')

    @staticmethod
    def _json(r):
        try:
            return r.json()
        except ValueError:
            raise SourceError(-2, 'response is not JSON (maintenance page or API changed)')

    def _product(self, code, retry=True):
        """Validated product.json metadata, or None when the API returns an empty list."""
        r = self._request(PRODUCT_URL, {'workno': code}, retry)
        self._check(r)
        data = self._json(r)
        if not isinstance(data, list):
            raise SourceError(-2, 'unexpected product data format (API changed?)')
        if not data:
            return None
        matches = [row for row in data if isinstance(row, dict) and row.get('workno') == code]
        if len(matches) != 1:
            raise SourceError(-2, 'product data does not uniquely identify the requested work')
        fields = _source_fields(fields_from_product, matches[0])
        site = fields['site_id'] or DEFAULT_SITE[code[:2]]
        return WorkInfo(200, WORK_PAGE.format(site=site, code=code), fields)

    def _basic(self, code):
        """Basic-info fields, or None when DLsite does not know the code. Raises SourceError."""
        r = self._request(INFO_URL, {'product_id': code, 'cdn_cache_min': 1})
        self._check(r)
        data = self._json(r)
        if data == {} or data == []:
            return None
        if not isinstance(data, dict) or not isinstance(data.get(code), dict):
            raise SourceError(-2, 'unexpected basic info format')
        return _source_fields(fields_from_info, data[code])

    def _page(self, code, site):
        """Fields parsed from the work's own web page, or None if it has none. Raises SourceError."""
        url = WORK_PAGE.format(site=site, code=code)
        r = self._request(url, None)
        if r.status_code in (404, 410):
            return None
        self._check(r)
        page_code = _work_page_code(getattr(r, 'url', url), code)
        if page_code is None:
            return None  # redirected somewhere else (another site, a top page): not this work's data
        if page_code != code:
            return {'translation': True}
        try:
            from lxml.etree import LxmlError
        except ImportError:
            raise SourceError(-2, 'lxml is not installed (pip install -r requirements.txt)')
        try:
            return _source_fields(parse_work_page, r.content)
        except LxmlError as err:
            raise SourceError(-2, f'unusable work page: {err}') from err

    # -- combining sources -----------------------------------------------------
    def _fallback(self, code, api_error):
        if api_error and not self.api_down:
            self.log(f"**作品資料 API 失敗 ({api_error.reason}), 改用基本資料 + 網頁")
        errors = [f'product API: {api_error.reason}' if api_error else 'product data: none']
        failures = [api_error] if api_error else []
        info = None
        try:
            info = self._basic(code)
            if info is None:  # DLsite's basic info does not know this code either
                self._service_ok()
                return WorkInfo(404, WORK_PAGE.format(site=DEFAULT_SITE[code[:2]], code=code))
        except SourceError as err:
            errors.append(f'basic info: {err.reason}')
            failures.append(err)
        site = (info or {}).get('site_id') or DEFAULT_SITE[code[:2]]
        if info and api_error is None:
            self._service_ok()
            return WorkInfo(200, WORK_PAGE.format(site=site, code=code), info,
                            partial='DLsite has only basic info for this work')
        page = None
        try:
            page = self._page(code, site)
            if page is None:
                errors.append('web page: no work page')
        except SourceError as err:
            errors.append(f'web page: {err.reason}')
            failures.append(err)
        url = WORK_PAGE.format(site=site, code=code)

        if page:
            if page.get('translation'):
                fields = dict(info or {}, site_id=site, translation=True)
                reason = "translation redirects to its original work; only code-specific basic info is usable"
                self._service_ok()
                return WorkInfo(200, url, fields, partial=reason)
            fields = dict(page, site_id=site)
            reason = 'product API unavailable; data from the web page'
            if info:  # title always from the input code itself; fill gaps from basic info
                fields['title'] = info.get('title') or page.get('title')
                for key in ('work_age', 'release_date', 'img_url'):
                    fields[key] = fields.get(key) or info.get(key)
                if info.get('translation'):
                    # A translation's page shows the ORIGINAL circle, but the rule is the input code's own
                    # maker, which only the product API has: leave it unknown rather than write another circle.
                    fields['circle'] = None
                    fields['translation'] = True
                    reason += "; a translation's own circle is only in the product API"
            self._service_ok()
            return WorkInfo(200, url, fields, partial=reason)
        if info:
            result = WorkInfo(200, url, info, partial='product API and web page unavailable; only basic info')
            try:
                self._service_failed(errors)
            except BatchAborted as err:
                result.abort = err
            return result
        return self._failed(code, errors, failures)

    def _failed(self, code, errors, failures):
        """No usable data at all."""
        detail = '; '.join(errors)
        blocked = [f.status for f in failures if f.status in BLOCKED_STATUSES]
        if blocked:
            result = WorkInfo(blocked[0], WORK_PAGE.format(site=DEFAULT_SITE[code[:2]], code=code), error=detail)
        elif failures and all(f.status == 0 for f in failures):
            result = WorkInfo(0, '', error=detail)
        else:
            result = WorkInfo(-2, '', error=detail)
        self._service_failed(errors)
        return result

    # -- circuit breakers -------------------------------------------------------
    def _api_failed(self, err):
        """After block_limit product API failures in a row, skip the API for the rest of the run."""
        self.api_failures += 1
        if self.api_failures >= self.block_limit and not self.api_down:
            self.api_down = True
            self.log(f"**作品資料 API 連續 {self.api_failures} 次失敗 ({err.reason}), "
                     f"本次執行其餘作品改用基本資料 + 網頁")

    def _service_ok(self):
        self.blocked_streak = 0
        self.rescued = 0
        self.cooled_down = False

    def fallback_ok(self):
        """Called by process() when ASMR.ONE supplied the data for a work DLsite could not give."""
        self.rescued += 1

    def _service_failed(self, errors):
        """After block_limit works in a row without full data, cool down once; then stop."""
        self.blocked_streak += 1
        if self.blocked_streak < self.block_limit:
            return
        if self.rescued or self.cooled_down:
            self.failback_at = max(self.clock() + self.cooldown, self.retry_after_until)
            _emit_activity(self.activity, 'paused', 'DLsite')
        if self.rescued:
            # DLsite keeps failing but ASMR.ONE is supplying the data: stop asking DLsite now, without the
            # cool-down pause (it would only delay the run). Works ASMR.ONE does not have (e.g. BJ) are listed.
            raise BatchAborted(f'DLsite unavailable ({errors[-1]}); using ASMR.ONE for the remaining works',
                               fallback=True)
        if self.cooled_down:
            raise BatchAborted(f'DLsite still unavailable after a {self.cooldown}s cool-down ({errors[-1]})')
        self.log(f"**連續 {self.blocked_streak} 個作品無法從 DLsite 取得完整資料, 暫停 {self.cooldown} 秒...")
        _emit_activity(self.activity, 'cooldown', 'DLsite', self.cooldown)
        _wait(self.cooldown, self.stop, self.sleep)
        self.session = self._session_factory()
        self.cooled_down = True
        self.api_down, self.api_failures = False, 0  # give the product API another chance
        self.blocked_streak = self.block_limit - 1  # one more failure after the pause stops the batch

    def download_cover(self, img_url, store_path):
        """Download to a temporary file first, so a failed download never leaves a broken cover.jpg."""
        with tempfile.TemporaryDirectory(dir=os.path.dirname(store_path) or '.', prefix='.dlsite-cover-') as staging:
            part = os.path.join(staging, 'cover.part')
            with self.session.get(img_url, timeout=self.timeout, stream=True) as r:
                if r.status_code != 200:
                    raise OSError(f'HTTP {r.status_code} {img_url}')
                if not r.headers.get('Content-Type', 'image/').startswith('image/'):
                    raise OSError(f'not an image: {r.headers.get("Content-Type")} {img_url}')
                # The private directory protects the download while open() applies the normal file mode.
                with open(part, 'xb') as f:
                    for chunk in r.iter_content(65536):
                        f.write(chunk)
            try:
                _rename_exclusive(part, store_path)
            except FileExistsError:
                if not os.path.isfile(store_path):
                    raise


# ---------------------------------------------------------------------------
# ASMR.ONE (Phase 7): second fallback for RJ/VJ voice works when DLsite cannot give the work info.
# API notes: /Volumes/KioxiaG2/github/asmr.one-downloader/scratchpad.md ("ASMR.ONE API — full processing workflow").
# ---------------------------------------------------------------------------
ASMR_ONE_MIRRORS = ('https://api.asmr-200.com', 'https://api.asmr.one', 'https://api.asmr-100.com',
                    'https://api.asmr-300.com')
ASMR_ONE_PREFIXES = ('RJ', 'VJ')
# DLsite work_type code (found in ASMR.ONE work_attributes) -> DLsite label; verified against product.json.
WORK_TYPE_LABELS = {
    'SOU': 'ボイス・ASMR', 'MUS': '音楽', 'AMT': '音素材', 'IMT': '画像素材', 'ICG': 'CG・イラスト', 'MNG': 'マンガ',
    'TOL': 'ツール/アクセサリ', 'ETC': 'その他', 'ET3': 'その他', 'ACN': 'アクション', 'ADV': 'アドベンチャー',
    'RPG': 'ロールプレイング', 'SLN': 'シミュレーション', 'DNV': 'デジタルノベル', 'TBL': 'テーブル',
}
ASMR_ONE_AGES = {'general': '全年齢', 'r15': 'R-15', 'adult': 'R18'}
ASMR_ONE_TYPES = ('ボイス・ASMR', '音楽')  # what ASMR.ONE has; other DLsite types are never asked for CV/cover


def fields_from_asmr_one(w):
    """Fields from an ASMR.ONE workInfo response (no author; the title may be a Chinese translation)."""
    attrs = str(w.get('work_attributes') or '').split(',')
    code = next((a for a in attrs if a in WORK_TYPE_LABELS), None)
    circle = (w.get('circle') or {}).get('name') or w.get('name') or None
    cv = []
    for v in w.get('vas') or []:
        name = v.get('name') if isinstance(v, dict) else None
        if name and name not in cv:
            cv.append(name)
    translation = _is_translation(w.get('translation_info'))
    return {
        'title': w.get('title') or None,
        'circle': None if translation else circle,  # a translation's circle name is localized on ASMR.ONE
        'cv': cv,
        'author': None,
        'type': _work_type(WORK_TYPE_LABELS[code]) if code else None,
        'work_age': ASMR_ONE_AGES.get(w.get('age_category_string')),
        'release_date': _yymmdd(w.get('release')),
        'img_url': w.get('mainCoverUrl') or '',
        'translation': translation,
    }


class AsmrOneClient:
    """ASMR.ONE workInfo lookup over its mirrors. 404 = not on ASMR.ONE (authoritative)."""

    def __init__(self, log=print, sleep=time.sleep, timeout=(5, 20), fail_limit=3, session_factory=None,
                 mirrors=ASMR_ONE_MIRRORS, stop=None, activity=None):
        self.log, self.sleep, self.timeout, self.fail_limit, self.mirrors = log, sleep, timeout, fail_limit, mirrors
        self.session = (session_factory or self._make_session)()
        self.stop = stop
        self.activity = activity
        self.failures = 0
        self.down = False

    @staticmethod
    def _make_session():
        import requests
        session = requests.Session()
        session.headers.update({'Accept': 'application/json',
                                'Referer': 'https://asmr.one/', 'Origin': 'https://asmr.one'})
        return session

    def work(self, code):
        """Fields for code, or None if ASMR.ONE does not have it. Raises SourceError if unreachable."""
        if self.down:
            raise SourceError(-2, 'skipped (ASMR.ONE failed earlier in this run)')
        errors = []
        for base in self.mirrors:
            host = base.split('//')[1]
            for attempt in range(3):
                _check_stop(self.stop)
                _emit_activity(self.activity, 'fallback', 'ASMR.ONE')
                try:
                    r = self.session.get(f'{base}/api/workInfo/{code}', timeout=self.timeout)
                except OSError as err:
                    errors.append(f'{host}: network error ({err.__class__.__name__})')
                    break
                if r.status_code == 404:
                    self.failures = 0
                    return None
                if r.status_code == 429 and attempt < 2:
                    delay = _retry_after_seconds(r.headers.get('Retry-After', ''))
                    wait = min(delay, 60) if delay is not None else 4 * 2 ** attempt
                    _emit_activity(self.activity, 'retry', 'ASMR.ONE', wait)
                    _wait(wait, self.stop, self.sleep)
                    continue
                if r.status_code != 200:
                    errors.append(f'{host}: HTTP {r.status_code}')
                    break
                try:
                    w = r.json()
                except ValueError:
                    errors.append(f'{host}: not JSON')
                    break
                if not isinstance(w, dict) or not w.get('title'):
                    errors.append(f'{host}: unexpected format')
                    break
                if str(w.get('source_id') or code).upper() != code:
                    return None  # resolved to a different work: not this one
                try:
                    fields = _source_fields(fields_from_asmr_one, w)
                except SourceError as err:
                    errors.append(f'{host}: {err.reason}')
                    break
                self.failures = 0
                return fields
        self.failures += 1
        if self.failures >= self.fail_limit and not self.down:
            self.down = True
            self.log(f"**ASMR.ONE 連續 {self.failures} 次無法連線, 本次執行不再使用 (可能有地區限制)")
        raise SourceError(-2, 'ASMR.ONE unavailable: ' + '; '.join(errors))


def with_asmr_one(code, info, template, asmr, cache, log, want_cover=False):
    """Second fallback (Phase 7): fill what DLsite could not give from ASMR.ONE.

    - DLsite data cannot satisfy the template -> preserve DLsite fields and fill from ASMR.ONE where possible.
    - For voice/music works, fill CV or cover if the template or cover option needs it.
    """
    if asmr is None or code[:2] not in ASMR_ONE_PREFIXES:
        return info
    full = info.status == 200 and not info.partial
    base = info.fields if info.status == 200 and info.fields else {}
    voice = base.get('type') in ASMR_ONE_TYPES
    need_cv = voice and not base.get('cv') and 'cv' in KEYWORDS.findall(template)
    need_cover = (not full or voice) and want_cover and not base.get('img_url')
    missing = set(missing_fields(template, base))
    fillable = missing - ({'author', 'circle'} if base.get('translation') else {'author'})
    needs_metadata = not full and (info.status != 200 or bool(fillable))
    if not (needs_metadata or need_cv or need_cover):
        return info
    key = 'asmr.one:' + code
    if key not in cache:
        try:
            cache[key] = asmr.work(code)
        except SourceError as err:
            cache[key] = err
    found = cache[key]
    if not isinstance(found, dict):
        note = 'not on ASMR.ONE' if found is None else found.reason
        if not full:
            log(f"  ASMR.ONE: {note}")
            if info.status == 200:
                return WorkInfo(info.status, info.url, info.fields, info.error, f'{info.partial}; {note}')
            return WorkInfo(info.status, info.url, info.fields, f'{info.error}; {note}' if info.error else info.error)
        return info
    if not needs_metadata:
        fields = dict(base)
        if need_cv and found['cv']:
            fields['cv'] = found['cv']
            log("  CV 來自 ASMR.ONE (DLsite 沒有 CV 資料)")
        if need_cover and found['img_url']:
            fields['img_url'] = found['img_url']
            log("  封面來自 ASMR.ONE (DLsite 沒有封面)")
        return info if fields == base else replace(info, fields=fields)

    fields = {k: base.get(k) or found.get(k) for k in ('circle', 'type', 'work_age', 'release_date', 'img_url')}
    fields['title'] = base.get('title') or found['title']
    if not base.get('title'):
        log("**標題來自 ASMR.ONE, 可能與 DLsite 不同 (例如中文標題)")
    fields['cv'] = base.get('cv') or found['cv']
    fields['author'] = base.get('author')
    fields['site_id'] = base.get('site_id')
    if base.get('translation') or found['translation']:
        fields['circle'] = base.get('circle')  # only DLsite's own maker name is valid for a translation
    dlsite = info.partial or info.error or ('not found' if info.status == 404 else f'HTTP {info.status}')
    log("  資料來源: ASMR.ONE (DLsite: " + dlsite + ")")
    url = info.url or WORK_PAGE.format(site='maniax', code=code)
    rescued = not missing_fields(template, fields)
    return WorkInfo(200, url, fields, partial=f'data from ASMR.ONE; DLsite: {dlsite}', asmr_rescued=rescued)


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------
@dataclass
class Options:
    delete_brackets: bool = False   # remove 【...】 from the title
    download_cover: bool = False
    recursive: bool = False
    dry_run: bool = False


# Order of categories in the end-of-run list (scratchpad 1.6)
CATEGORIES = ['missing fields', 'name too long', 'not found', 'blocked', 'unavailable', 'http error', 'network error',
              'conflict', 'rename failed', 'error']


@dataclass
class Problem:
    code: str
    category: str
    detail: str
    path: str


@dataclass(frozen=True)
class ItemResult:
    status: str
    name: str
    problem: Problem = None
    warning: Problem = None


@dataclass
class Report:
    renamed: int = 0
    repaired: int = 0
    unchanged: int = 0
    shortened: int = 0
    stopped: int = None   # number of items processed when the run was stopped, None = ran to the end
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    def add(self, code, category, detail, path):
        self.problems.append(Problem(code or '-', category, detail, path))

    def summary_lines(self, dry_run=False):
        verb = "將" if dry_run else "已"
        lines = ["===== 結果" + (" (預覽, 未更改任何檔案)" if dry_run else "") + " =====",
                 f"{verb}重命名: {self.renamed}   {verb}修復檔名: {self.repaired}   "
                 f"未變更: {self.unchanged}   標題已縮短: {self.shortened}"]
        if self.stopped is not None:
            lines.append(f"已停止 (處理了 {self.stopped} 個項目)")
        if self.problems:
            lines.append(f"\n未重命名 ({len(self.problems)}):")
            for p in sorted(self.problems, key=lambda p: CATEGORIES.index(p.category)):
                lines.append(f"  {p.code:<11} {p.category}: {p.detail}")
                lines.append(f"  {'':<11} {p.path}")
        if self.warnings:
            lines.append(f"\n警告 ({len(self.warnings)}):")
            for warning in self.warnings:
                lines.append(f"  {warning.code}: {warning.category}: {warning.detail}")
                lines.append(f"  {warning.path}")
        return lines


# Folders that belong to the OS / NAS / tools, never to the user's works: never entered, never renamed.
SYSTEM_DIRS = {
    '@eaDir', '#recycle', '#snapshot',                 # Synology (thumbnails / extended attributes, recycle bin)
    '@Recycle', '@Recently-Snapshot',                  # QNAP
    '$RECYCLE.BIN', 'System Volume Information',       # Windows
}


def is_skipped(name):
    """Hidden entries (.git, .DS_Store, ._ AppleDouble, …) and OS/NAS system folders."""
    return name.startswith('.') or name in SYSTEM_DIRS


def iter_entries(root, recursive, stop=None):
    """(directory, name) pairs. Bottom-up, so a folder is handled after everything inside it.

    Hidden and system folders are pruned: nothing inside them is visited (os.walk can only prune
    top-down, so the walk is collected top-down and replayed in reverse).
    """
    if recursive:
        walked = []
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            _check_stop(stop)
            dirnames[:] = sorted(d for d in dirnames if not is_skipped(d))
            walked.append((dirpath, sorted(filenames), list(dirnames)))
        for dirpath, filenames, dirnames in reversed(walked):
            for name in filenames + dirnames:
                yield dirpath, name
    else:
        for name in sorted(os.listdir(root)):
            yield root, name


def conflicts(src, dst):
    """True if dst is an existing entry distinct from the source name."""
    if not os.path.lexists(dst):
        return False
    try:
        if not os.path.samefile(src, dst):
            return True
        # A separate directory entry can point to the same inode through a hard link.
        return os.path.basename(dst) in os.listdir(os.path.dirname(dst) or '.')
    except OSError:
        return True


def _rename_exclusive(src, dst):
    """Rename within a filesystem, failing atomically if the destination is occupied."""
    if os.name == 'nt':
        os.rename(src, dst)
        return

    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    source, target = os.fsencode(src), os.fsencode(dst)
    if sys.platform == 'darwin' and hasattr(libc, 'renamex_np'):
        result = libc.renamex_np(source, target, 4)  # RENAME_EXCL
    elif sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
        result = libc.renameat2(-100, source, -100, target, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, 'atomic no-overwrite rename is unavailable', str(dst))
    if result != 0:
        number = ctypes.get_errno()
        if number in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            raise OSError(number, 'filesystem rejected atomic no-overwrite rename', str(dst))
        raise OSError(number, os.strerror(number), str(src), None, str(dst))


def _rename_entry(src, dst):
    try:
        _rename_exclusive(src, dst)
        return
    except FileExistsError:
        source = unicodedata.normalize('NFC', src).casefold()
        target = unicodedata.normalize('NFC', dst).casefold()
        if source != target or not os.path.lexists(dst) or conflicts(src, dst):
            raise

    # Some filesystems return EEXIST for an alias of the source. Stage the entry
    # on the same filesystem so the final move still cannot overwrite anything.
    staging = tempfile.mkdtemp(prefix='.dlsite-rename-', dir=os.path.dirname(src) or '.')
    staged = os.path.join(staging, 'entry')
    try:
        _rename_exclusive(src, staged)
        try:
            _rename_exclusive(staged, dst)
        except OSError as err:
            try:
                _rename_exclusive(staged, src)
            except OSError as rollback:
                raise OSError(f'rename and rollback failed: {err}; source retained at {staged}') from rollback
            raise
    finally:
        try:
            os.rmdir(staging)
        except OSError:
            pass  # Keep a staged entry available for recovery if rollback failed.


def list_items(root, recursive, stop=None):
    """Paths the run will visit, in processing order (hidden/system entries and broken symlinks left out)."""
    items = []
    _check_stop(stop)
    for directory, name in iter_entries(root, recursive, stop):
        _check_stop(stop)
        path = os.path.join(directory, name)
        if is_skipped(name) or (os.path.islink(path) and not os.path.exists(path)):
            continue
        items.append(path)
    return items


def process(root, options, config, log, fetcher=None, delay=None, asmr=None, progress=None, stop=None, activity=None):
    """Rename DLsite works and repair every other visited name. Returns a Report.

    asmr: ASMR.ONE client for the second fallback; created automatically (if enabled in the config)
    only when fetcher is also created here, so tests with a fake fetcher never reach the network.
    progress: optional callback(event, index, total, path, detail) for a GUI:
        ('begin', 0, total, root, [paths])          before the first item
        ('start', i, total, path, code or '')       an item starts (i = 0-based)
        ('result', i, total, path, ItemResult)     filesystem result, lookup problem and cover warning
    stop: optional threading.Event; interrupts waiting and stops before the next filesystem operation.
    activity: optional callback for scan and HTTP Activity events from the default clients.
    """
    report = Report()
    if fetcher is None:
        fetcher = DlsiteClient(log=log, stop=stop, activity=activity)
        if asmr is None and config.asmr_one_fallback:
            asmr = AsmrOneClient(log=log, stop=stop, activity=activity)
    if not config.asmr_one_fallback:
        asmr = None
    if delay is None:
        delay = config.request_delay
    cache = {}
    preview_paths = {} if options.dry_run else None
    log("選擇路徑: " + root + ("   [預覽模式]" if options.dry_run else "") + "\n")
    _emit_activity(activity, 'scanning')
    try:
        items = list_items(root, options.recursive, stop)
    except ProcessingStopped:
        items = []
        report.stopped = 0
        log("**已停止掃描，尚未處理任何項目")
    total = len(items)
    if progress:
        progress('begin', 0, total, root, items)

    for index, src in enumerate(items):
        if stop is not None and stop.is_set():
            report.stopped = index
            log(f"**已停止: 已處理 {index} / {total}")
            break
        directory, name = os.path.split(src)
        codes = find_work_codes(name)
        code = codes[0] if codes else None
        if progress:
            progress('start', index, total, src, code or '')
        problems_before = len(report.problems)
        warnings_before = len(report.warnings)
        result = ('problem', name)
        try:
            result = _process_item(src, directory, name, codes, code, options, config, log, fetcher, cache,
                                   report, delay, asmr, preview_paths, stop)
        except ProcessingStopped:
            del report.problems[problems_before:]
            report.stopped = index
            log(f"**已停止: 已處理 {index} / {total}")
            if progress:
                progress('result', index, total, src, ItemResult('waiting', name))
            break
        except OSError as err:
            if err.errno == errno.ENAMETOOLONG:
                detail = 'name too long for this file system'
            else:
                detail = str(err)
            log(f"**重命名失敗: {detail}")
            report.add(code, 'rename failed', detail, src)
        except Exception as err:  # one bad item must never stop the run
            log(f"**處理時出現錯誤: {err!r}")
            report.add(code, 'error', repr(err), src)
        if progress:
            problem = report.problems[-1] if len(report.problems) > problems_before else None
            warning = report.warnings[-1] if len(report.warnings) > warnings_before else None
            progress('result', index, total, src, ItemResult(*result, problem, warning))

    for line in report.summary_lines(options.dry_run):
        log(line)
    log("*******完成!*******\n")
    return report


def _process_item(src, directory, name, codes, code, options, config, log, fetcher, cache, report, delay, asmr,
                  preview_paths, stop):
    """Rename or repair one item. Returns (status, new name); problems go to the report."""
    cover_url = ''
    if code is None:
        new_name, kind = repair_name(name), 'repair'
    else:
        if len(codes) > 1:
            log(f"**名稱中有多個作品編號, 使用 {code}: {name}")
        new_name, kind, cover_url = _new_name_for(src, name, code, options, config, log, fetcher, cache,
                                                 report, delay, asmr, stop)
    _check_stop(stop)
    if new_name == name:
        report.unchanged += 1
        if cover_url and (stop is None or not stop.is_set()):
            _save_cover(src, cover_url, code, fetcher, report, log)
        return 'unchanged', name
    dst = os.path.join(directory, new_name)
    src_key, dst_key = os.path.normcase(src), os.path.normcase(dst)
    if preview_paths is not None and dst_key in preview_paths:
        occupied = preview_paths[dst_key] and src_key != dst_key
    else:
        occupied = conflicts(src, dst)
    if not occupied and preview_paths is None:
        try:
            _rename_entry(src, dst)
        except FileExistsError:
            occupied = True
    if occupied:
        log(f"**目標已存在, 跳過: {new_name}")
        report.add(code, 'conflict', f'another item is already named "{new_name}"', src)
        return 'problem', name
    label = "修復檔名" if kind == 'repair' else "重命名"
    if kind == 'rename_shortened':
        log(f"  標題已縮短以符合 {config.max_name_bytes} bytes 限制")
        report.shortened += 1
    log(f"  {'[預覽] ' if options.dry_run else ''}{label}: {name}\n    -> {new_name}")
    if preview_paths is not None:
        # shortcut: virtual aliases follow os.path.normcase, extend if supporting custom share collation.
        preview_paths[src_key] = False
        preview_paths[dst_key] = True
    if kind == 'repair':
        report.repaired += 1
        return 'repaired', new_name
    report.renamed += 1
    if cover_url and (stop is None or not stop.is_set()):
        _save_cover(dst, cover_url, code, fetcher, report, log)
    return 'renamed', new_name


def _save_cover(directory, url, code, fetcher, report, log):
    path = os.path.join(directory, 'cover.jpg')
    if os.path.isfile(path):
        return
    try:
        log("  下載封面...")
        fetcher.download_cover(url, path)
    except OSError as err:
        log(f"**下載封面失敗: {err}")
        report.warnings.append(Problem(code, 'cover download failed', str(err), path))


def _new_name_for(src, name, code, options, config, log, fetcher, cache, report, delay, asmr, stop):
    """Return the candidate name, operation kind and any cover URL to download after applying it."""
    log('Processing: ' + code)

    asked_dlsite = False
    _check_stop(stop)
    info = cache.get(code)
    if info is None:
        aborted = cache.get('__aborted__')
        if aborted:
            probe = getattr(fetcher, 'try_failback', None)
            recovered = probe(code) if probe else None
            if recovered is None:
                info = WorkInfo(-1, '', error=aborted)
            else:
                del cache['__aborted__']
                info = cache[code] = recovered
                asked_dlsite = True
        else:
            asked_dlsite = True
            try:
                info = fetcher.fetch(code)
            except BatchAborted as err:
                info = WorkInfo(-1, '', error=str(err), abort=err)
            except OSError as err:  # requests' network errors are OSError subclasses
                info = WorkInfo(0, '', error=str(err))
            cache[code] = info
            abort = info.abort
            if abort:
                if abort.fallback:
                    log("**DLsite 無法使用, 其餘作品不再查詢 DLsite, 改用 ASMR.ONE")
                else:
                    log(f"**DLsite 持續無法使用, 停止查詢其餘作品: {abort}")
                cache['__aborted__'] = str(abort)
        if delay and asked_dlsite:
            _wait(delay + random.uniform(0, delay / 2), stop)
    _check_stop(stop)
    template = config.template_for(code)
    store_path = os.path.join(src, 'cover.jpg')
    want_cover = (options.download_cover and not options.dry_run and os.path.isdir(src)
                  and not os.path.isfile(store_path))
    info = with_asmr_one(code, info, template, asmr, cache, log, want_cover)
    if asked_dlsite and info.asmr_rescued and hasattr(fetcher, 'fallback_ok'):
        fetcher.fallback_ok()  # lets the DLsite breaker skip its pause

    if info.status != 200:
        if info.status == 404:
            log("**DLsite 上找不到本作!\n  請檢查本作是否已經下架, 尚未發售或被收入合集")
            report.add(code, 'not found', 'not on DLsite (removed, unreleased or merged into a bundle)', src)
        elif info.status == -1:
            report.add(code, 'unavailable', f'not looked up: {info.error}', src)
        elif info.status in BLOCKED_STATUSES:
            log(f"**DLsite 拒絕連線 (HTTP {info.status}), 已重試仍失敗")
            report.add(code, 'blocked', info.error or f'HTTP {info.status} after retries', src)
        elif info.status == -2:
            log(f"**無法從 DLsite 取得資料: {info.error}")
            report.add(code, 'unavailable', info.error, src)
        elif info.status == 0:
            log("**請求失敗! 請檢查網絡連接")
            report.add(code, 'network error', info.error, src)
        else:
            log(f"**爬取DLsite過程中出現錯誤!\n  網頁 URL: {info.url}\n  HTTP 狀態碼: {info.status}")
            report.add(code, 'http error', f'HTTP {info.status} {info.url}', src)
        return repair_name(name), 'repair', ''

    fields = dict(info.fields)
    if options.delete_brackets and fields.get('title'):
        fields['title'] = re.sub(r'【.*?】', '', fields['title'])

    missing = missing_fields(template, fields)
    if missing:
        log("**缺少欄位, 不重命名: " + ', '.join(missing))
        detail = ', '.join(missing)
        if info.partial:
            detail += f' ({info.partial})'
        report.add(code, 'missing fields', detail, src)
        return repair_name(name), 'repair', ''

    ext = os.path.splitext(name)[1] if os.path.isfile(src) else ''
    try:
        new_name, shortened = build_name(template, code, fields, ext, config.max_name_bytes)
    except NameTooLong as err:
        log(f"**名稱過長, 即使縮短標題仍超過 {config.max_name_bytes} bytes, 不重命名")
        report.add(code, 'name too long', f'too long even after shortening the title: {err}', src)
        return repair_name(name), 'repair', ''
    return new_name, ('rename_shortened' if shortened else 'rename'), (fields.get('img_url') if want_cover else '')
