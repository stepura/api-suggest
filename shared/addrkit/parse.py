"""Парсер адресных запросов: «мск тверская 1» -> структура полей DaData.

Алгоритм (два прохода, без обращений к БД):

1. **Подготовка.** Исправление раскладки, нормализация, разбиение на токены,
   разлипание слипшихся маркеров (``д5`` -> ``д``, ``5``).
2. **Хвост справа налево.** Индекс, регион-код, затем дом/корпус/строение —
   они всегда в конце записи. Квартира/офис отбрасываются (DaData их не
   отдаёт в адресной подсказке).
3. **Голова.** Оставшиеся токены превращаются в сегменты «маркер + слова».
   Маркер может стоять и перед названием («ул Тверская»), и после
   («Тверская улица», «Красный проспект»). Уровни раздаются справа налево:
   самый правый сегмент — улица, следующий свободный — город, затем регион.

Правило «справа налево» важно: именно оно позволяет отличать «д 5» (дом)
от «д Солнечное» (деревня) и понимать, что «Московская область» — регион,
а не улица.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .gar.types import Level, marker_levels
from .text.layout import fix_layout
from .text.normalize import normalize_query_text, normalize_token, tokenize

# Вежливые слова, которые не несут адресной информации.
STOPWORDS = frozenset({"россия", "рф", "российская", "федерация", "адрес"})

# Маркеры типов объектов: значение — канонический код типа.
TYPE_MARKERS: dict[str, str] = {
    # регион
    "обл": "обл", "область": "обл", "об": "обл",
    "край": "край", "кр": "край",
    "респ": "респ", "республика": "респ",
    "ао": "ао", "автономный": "ао", "округ": "ао",
    # район
    "р-н": "р-н", "район": "р-н", "рн": "р-н", "мр": "р-н",
    # город
    "г": "г", "город": "г", "гор": "г", "гфз": "г",
    # населённый пункт
    "п": "п", "пос": "п", "поселок": "п", "посёлок": "п",
    "с": "с", "село": "с",
    "д": "д", "дер": "д", "деревня": "д", "древ": "д",
    "пгт": "пгт", "рп": "рп", "х": "х", "хутор": "х",
    "ст": "ст-ца", "ст-ца": "ст-ца", "станица": "ст-ца", "сл": "сл", "слобода": "сл",
    "дп": "дп", "снт": "снт", "тсн": "снт",
    # планировочная структура
    "мкр": "мкр", "микрорайон": "мкр", "кв-л": "кв-л", "квартал": "кв-л",
    "тер": "тер", "территория": "тер",
    # улица
    "ул": "ул", "улица": "ул",
    "пр-кт": "пр-кт", "пр-т": "пр-кт", "пр": "пр-кт", "просп": "пр-кт", "проспект": "пр-кт",
    "пер": "пер", "переулок": "пер", "пер-к": "пер",
    "наб": "наб", "набережная": "наб",
    "ш": "ш", "шоссе": "ш",
    "пл": "пл", "площадь": "пл",
    "б-р": "б-р", "бул": "б-р", "бульв": "б-р", "бульвар": "б-р",
    "пр-д": "пр-д", "проезд": "пр-д",
    "туп": "туп", "тупик": "туп",
    "аллея": "аллея", "линия": "линия", "пасс": "пасс", "пассаж": "пасс",
}

# Детали дома: «корп 2», «стр 1», «лит А».
HOUSE_PART_MARKERS: dict[str, str] = {
    "корп": "block", "корпус": "block", "к": "block",
    "стр": "build", "строение": "build", "соор": "build", "сооружение": "build",
    "лит": "litera", "литера": "litera",
    "влд": "vlad", "владение": "vlad", "двлд": "vlad", "домовладение": "vlad",
    "зд": "build", "здание": "build",
}
# Помещения — DaData не отдаёт их в подсказке адреса, но чистильщик сохраняет.
PREMISE_MARKERS: dict[str, str] = {
    "кв": "flat", "квартира": "flat",
    "оф": "office", "офис": "office",
    "пом": "premise", "помещение": "premise",
    "эт": "floor", "этаж": "floor",
}

# Номер дома в конце строки НЕ является домом после этих маркеров.
_NON_HOUSE_MARKERS = frozenset(
    {"г", "город", "обл", "область", "край", "респ", "республика", "ао",
     "р-н", "район", "с", "п", "д", "пгт", "рп", "х", "снт", "дп"}
)

_NUMBER_RE = re.compile(r"^\d{1,4}[а-я]?$")
_HOUSE_LIKE_RE = re.compile(r"^(\d{1,4})(?:[/\-](\d{1,3}))?([а-я])?$")
_SLIPPED_RE = re.compile(r"^([а-я]{1,7})[.\-]?(\d{1,4}[а-я]?)$")
# Названия вида «1-я», «2-й», «40» в начале улицы — не номер дома.
# Двузначные коды субъектов РФ: нужны, чтобы не спутать код региона с домом.
REGION_CODES = frozenset(
    {
        "01", "02", "03", "04", "05", "06", "07", "08", "09", "10", "11", "12",
        "13", "14", "15", "16", "17", "18", "19", "20", "21", "22", "23", "24",
        "25", "26", "27", "28", "29", "30", "31", "32", "33", "34", "35", "36",
        "37", "38", "39", "40", "41", "42", "43", "44", "45", "46", "47", "48",
        "49", "50", "51", "52", "53", "54", "55", "56", "57", "58", "59", "60",
        "61", "62", "63", "64", "65", "66", "67", "68", "69", "70", "71", "72",
        "73", "74", "75", "76", "77", "78", "79", "80", "81", "82", "83", "84",
        "85", "86", "87", "88", "89", "90", "91", "92", "93", "94", "95", "96",
        "97", "98", "99",
    }
)
_NUMBER_PREFIX_RE = re.compile(r"^\d{1,4}(?:-?[а-я]{1,2})?$")
_REGION_CODE_RE = re.compile(r"^\d{2}$")
_POSTAL_RE = re.compile(r"^\d{6}$")

# Порядок уровней в иерархии: от общего к частному.
_LADDER: tuple[Level, ...] = (
    Level.REGION,
    Level.CITY,
    Level.SETTLEMENT,
    Level.STREET,
)

# Города/регионы, которые пишут без маркера типа. Служат подсказкой для
# разбора «санкт петербург невский 1» (два слова — один город).
KNOWN_PLACES = frozenset(
    {
        "москва", "санкт-петербург", "новосибирск", "екатеринбург", "казань",
        "нижний новгород", "челябинск", "самара", "омск", "ростов-на-дону",
        "уфа", "красноярск", "воронеж", "пермь", "волгоград", "краснодар",
        "саратов", "тюмень", "тольятти", "ижевск", "барнаул", "ульяновск",
        "иркутск", "хабаровск", "ярославль", "владивосток", "махачкала",
        "томск", "оренбург", "кемерово", "новокузнецк", "рязань", "астрахань",
        "пенза", "липецк", "киров", "чебоксары", "калининград", "тула",
        "курск", "ставрополь", "сочи", "тверь", "магнитогорск", "иваново",
        "брянск", "белгород", "сургут", "владимир", "нижний тагил", "архангельск",
        "чита", "калуга", "смоленск", "волжский", "курган", "орел", "череповец",
        "вологда", "саранск", "владикавказ", "мурманск", "тамбов",
    }
)


@dataclass(slots=True)
class NameCandidate:
    """Имя адресного объекта, найденное в запросе (например, «тверская»)."""

    name: str                       # нормализованное имя
    raw: str                        # как написал пользователь (после нормализации)
    type_hint: str | None = None    # явный тип: «ул», «г», «обл»
    position: int = 0               # порядковый номер в запросе


@dataclass(slots=True)
class ParsedQuery:
    """Разобранный запрос: кандидаты по уровням + детали дома."""

    query: str
    normalized: str
    tokens: tuple[str, ...]
    region: list[NameCandidate] = field(default_factory=list)
    city: list[NameCandidate] = field(default_factory=list)
    settlement: list[NameCandidate] = field(default_factory=list)
    street: list[NameCandidate] = field(default_factory=list)
    house: str | None = None
    house_parts: dict[str, str] = field(default_factory=dict)
    premises: dict[str, str] = field(default_factory=dict)
    region_code: str | None = None
    postal_code: str | None = None
    layout_fixed: bool = False
    leftovers: list[str] = field(default_factory=list)

    @property
    def has_street(self) -> bool:
        return any(len(c.name) >= 2 for c in self.street)

    @property
    def best_street(self) -> NameCandidate | None:
        return self.street[0] if self.street else None

    @property
    def best_city(self) -> NameCandidate | None:
        return self.city[0] if self.city else None

    @property
    def best_region(self) -> NameCandidate | None:
        return self.region[0] if self.region else None

    @property
    def best_locality(self) -> NameCandidate | None:
        """Самый конкретный населённый пункт запроса (город или посёлок)."""
        return self.best_city or (self.settlement[0] if self.settlement else None)

    def all_name_tokens(self) -> list[str]:
        return [c.name for c in (*self.region, *self.city, *self.settlement, *self.street)]


def parse_query(query: str) -> ParsedQuery:
    """Разобрать адресную строку. Чистая функция, результат кешируется в Redis."""
    fixed = fix_layout(query)
    normalized = normalize_query_text(fixed)
    tokens = _explode_tokens(tokenize(normalized))

    parsed = ParsedQuery(
        query=query,
        normalized=" ".join(tokens),
        tokens=tuple(tokens),
        layout_fixed=fixed != query,
    )

    work: list[str] = []
    for position, tok in enumerate(tokens):
        if _POSTAL_RE.match(tok) and parsed.postal_code is None:
            parsed.postal_code = tok
            continue
        # Код региона — только в начале записи: иначе «10» в «Тверская 10»
        # было бы принято за субъект.
        if (
            _REGION_CODE_RE.match(tok)
            and parsed.region_code is None
            and position == 0
            and len(tokens) > 1
            and tok in REGION_CODES
        ):
            parsed.region_code = tok
            continue
        work.append(tok)

    work = _strip_tail(work, parsed)
    _assign_levels(work, parsed)
    return parsed


def _explode_tokens(tokens: list[str]) -> list[str]:
    """«д5» -> «д 5», «корп.2» -> «корп 2», «ул.тверская» -> «ул тверская»."""
    out: list[str] = []
    for tok in tokens:
        match = _SLIPPED_RE.match(tok)
        if match and match.group(1) in TYPE_MARKERS | HOUSE_PART_MARKERS.keys():
            out.extend(match.groups())
        else:
            out.append(tok)
    return out


def _strip_tail(tokens: list[str], parsed: ParsedQuery) -> list[str]:
    """Снять с конца запроса помещения, детали дома и сам номер дома."""
    work = list(tokens)

    # 1. Помещения (квартира/офис/этаж) — в подсказке адреса не нужны.
    i = len(work) - 1
    while i > 0:
        key = PREMISE_MARKERS.get(work[i - 1])
        if key and (_NUMBER_RE.match(work[i]) or work[i].isdigit()):
            parsed.premises[key] = work[i]
            del work[i - 1 : i + 1]
            i = min(i - 1, len(work) - 1)
            continue
        i -= 1

    # 2. Детали дома: корпус/строение/литера (могут идти до или после номера).
    i = len(work) - 1
    while i > 0:
        key = HOUSE_PART_MARKERS.get(work[i - 1])
        if key and (_NUMBER_RE.match(work[i]) or work[i].isdigit()):
            parsed.house_parts.setdefault(key, work[i])
            del work[i - 1 : i + 1]
            i = min(i - 1, len(work) - 1)
            continue
        i -= 1

    # 3. Номер дома: последний токен-число. «д 5» — тоже дом.
    if work:
        last = work[-1]
        prev = work[-2] if len(work) > 1 else None
        is_house_number = bool(_HOUSE_LIKE_RE.match(last))
        explicit_dom = prev in {"д", "дом"}
        if is_house_number and (explicit_dom or prev not in _NON_HOUSE_MARKERS) and (
            len(work) > 1 or explicit_dom
        ):
            number = work.pop()
            if explicit_dom:
                work.pop()          # снять сам маркер «д»
            _set_house(parsed, number)
    return work


def _set_house(parsed: ParsedQuery, value: str) -> None:
    match = _HOUSE_LIKE_RE.match(value)
    if not match:
        parsed.house = value
        return
    number, second, letter = match.groups()
    parsed.house = number + (letter or "")
    if second:
        parsed.house_parts.setdefault("block", second)


@dataclass(slots=True)
class _Segment:
    """Группа слов с маркером типа (или без него)."""

    words: list[str]
    marker: str | None
    position: int
    marker_suffix: bool = False     # маркер стоял после названия («Тверская улица»)


_TYPE_KEYS = frozenset(TYPE_MARKERS) | frozenset(HOUSE_PART_MARKERS)


# Маркеры, которые почти всегда стоят ПЕРЕД названием («г Москва», «обл …»).
_PREFIX_MARKERS = frozenset(
    {"г", "город", "гор", "обл", "область", "край", "респ", "республика",
     "ао", "р-н", "район", "п", "пос", "поселок", "с", "село", "д", "дер",
     "деревня", "пгт", "рп", "х", "хутор", "мкр", "кв-л", "тер", "снт", "дп", "сл"}
)


def _segments(tokens: list[str], parsed: ParsedQuery) -> list[_Segment]:
    """Нарезать токены на сегменты «маркер + слова» (маркер спереди или сзади)."""
    segments: list[_Segment] = []
    buffer: list[str] = []
    buffer_start = 0
    pending: str | None = None      # маркер перед названием: «ул» Тверская
    pending_pos = 0

    for idx, tok in enumerate(tokens):
        if tok in STOPWORDS:
            continue

        marker = TYPE_MARKERS.get(tok)
        if marker is None:
            if not buffer:
                buffer_start = idx
            buffer.append(tok)
            continue

        if parsed.house is not None and marker in {"д", "п", "с"} and not buffer:
            continue        # «д» уже отработал как дом, не путать с деревней

        if buffer and marker not in _PREFIX_MARKERS and pending is None:
            # «нижний новгород ул ленина»: буфер — это целиком известный
            # топоним, значит маркер относится к следующему названию, а не
            # закрывает город. Иначе «новгород» стал бы улицей.
            if _known_place_length(buffer) == len(buffer) and _marker_level(marker) == Level.STREET:
                segments.append(_Segment(buffer, None, buffer_start))
                buffer, buffer_start = [], 0
                pending, pending_pos = marker, idx
                continue
            # Суффиксный маркер: «Тверская улица», «Красный проспект».
            segments.extend(_close_with_suffix(buffer, buffer_start, marker, idx))
            buffer, buffer_start = [], 0
            continue
        if buffer and pending is not None:
            # «г Санкт-Петербург Невский проспект»: маркер «проспект» заканчивает
            # название, а накопленный «г» относится к топониму в начале.
            segments.extend(_split_place_then_suffix(buffer, buffer_start, pending, marker, idx))
            buffer, buffer_start, pending = [], 0, None
            continue
        if buffer:
            # «москва г тверская»: город уже назван, лишний «г» — шум.
            known = _known_place_length(buffer) == len(buffer)
            segments.append(_Segment(buffer, None, buffer_start))
            buffer, buffer_start = [], 0
            if known and marker in {"г", "город"}:
                continue
        pending, pending_pos = marker, idx

    if buffer:
        place_len = _known_place_length(buffer)
        if 0 < place_len < len(buffer) and pending is None:
            segments.append(_Segment(buffer[:place_len], None, buffer_start))
            segments.append(
                _Segment(buffer[place_len:], None, buffer_start + place_len)
            )
        else:
            segments.append(_Segment(buffer, pending, pending_pos if pending else buffer_start))
    elif pending is not None and segments:
        segments[-1].marker = pending
        segments[-1].marker_suffix = True

    _merge_numbered_segments(segments)
    return segments


def _close_with_suffix(
    buffer: list[str], start: int, marker: str, marker_pos: int
) -> list[_Segment]:
    """Закрыть название суффиксным маркером: «8 Марта ул» -> улица «8 марта»."""
    out: list[_Segment] = []
    rest, rest_pos = buffer, start
    place_len = _known_place_length(buffer)
    if 0 < place_len < len(buffer):
        out.append(_Segment(buffer[:place_len], None, start))
        rest, rest_pos = buffer[place_len:], start + place_len
    name_words = _take_name_words(rest)
    head = rest[: len(rest) - len(name_words)]
    if head:
        out.append(_Segment(head, None, rest_pos))
    out.append(_Segment(name_words, marker, marker_pos))
    return out


def _split_place_then_suffix(
    buffer: list[str], start: int, pending: str, marker: str, marker_pos: int
) -> list[_Segment]:
    """«г Санкт-Петербург Невский проспект» -> город + улица."""
    out: list[_Segment] = []
    place_len = _known_place_length(buffer)
    if 0 < place_len < len(buffer):
        out.append(_Segment(buffer[:place_len], pending, start))
        out.extend(_close_with_suffix(buffer[place_len:], start + place_len, marker, marker_pos))
    else:
        out.append(_Segment(buffer, pending, start))
    return out


def _take_name_words(buffer: list[str]) -> list[str]:
    """Взять хвост названия, к которому относится суффиксный маркер.

    «1-я Тверская-Ямская ул» -> ['1-я', 'тверская-ямская'],
    «8 Марта ул» -> ['8', 'марта'], «Невский проспект» -> ['невский'].
    """
    if not buffer:
        return []
    words = [buffer[-1]]
    i = len(buffer) - 2
    while i >= 0 and _NUMBER_PREFIX_RE.match(buffer[i]) and len(words) < 3:
        words.insert(0, buffer[i])
        i -= 1
    return words


def _merge_numbered_segments(segments: list[_Segment]) -> None:
    """Склеить составные названия: «1-я» + «тверская-ямская», «40» + «лет» + «октября».

    Названия улиц часто начинаются с числа, которое не является домом, потому
    что за ним следует ещё одно слово: «1-я Тверская-Ямская», «улица 8 Марта».
    """
    i = 1
    while i < len(segments):
        prev, cur = segments[i - 1], segments[i]
        starts_with_digit = prev.words and prev.words[-1][:1].isdigit()
        if starts_with_digit and prev.marker is None and cur.marker != "г":
            cur.words = prev.words + cur.words
            cur.position = prev.position
            cur.marker = cur.marker or prev.marker
            del segments[i - 1]
            continue
        i += 1


def _marker_level(marker: str) -> Level | None:
    levels = marker_levels(marker)
    if not levels:
        return None
    if Level.SETTLEMENT in levels and Level.HOUSE not in levels:
        return Level.SETTLEMENT
    if Level.HOUSE in levels and Level.SETTLEMENT in levels:
        # «д Солнечное» — деревня (дом уже снят в хвосте).
        return Level.SETTLEMENT
    return next(iter(levels))


def _assign_levels(tokens: list[str], parsed: ParsedQuery) -> None:
    """Раздать уровни сегментам справа налево и заполнить поля запроса."""
    segments = _segments(tokens, parsed)
    if not segments:
        return

    pointer = len(_LADDER) - 1          # индекс самого правого свободного уровня
    assigned: list[tuple[Level, _Segment]] = []

    def push(level: Level, seg: _Segment) -> None:
        nonlocal pointer
        assigned.append((level, seg))
        idx = _LADDER.index(level) if level in _LADDER else 0
        pointer = max(min(pointer, idx) - 1, 0)

    for seg in reversed(segments):
        level: Level | None = _marker_level(seg.marker) if seg.marker else None

        # Повторный маркер в одном уровне — это часть названия, а не новый
        # уровень: «Бульвар Бульвар Адмирала Ушакова» встречается в ГАР.
        if level is not None and level in _LADDER and _LADDER.index(level) > pointer:
            level = None

        if level is None and len(seg.words) > 1 and seg.marker is None:
            place_len = _known_place_length(seg.words)
            if place_len and place_len < len(seg.words):
                # «санкт петербург невский» -> город + улица.
                push(Level.STREET, _Segment(seg.words[place_len:], None, seg.position + place_len))
                rest = seg.words[:place_len]
                push(_place_level(rest), _Segment(rest, None, seg.position))
                continue
            if not place_len and not _NUMBER_PREFIX_RE.match(seg.words[0]):
                # «москва тверская»: первое слово — населённый пункт.
                push(Level.STREET, _Segment(seg.words[1:], None, seg.position + 1))
                rest = seg.words[:1]
                push(_place_level(rest), _Segment(rest, None, seg.position))
                continue

        if level is None:
            if pointer >= _LADDER.index(Level.STREET):
                if _known_place_length(seg.words) == len(seg.words):
                    level = _place_level(seg.words)
                else:
                    level = Level.STREET
            elif pointer >= _LADDER.index(Level.CITY):
                level = Level.CITY
            else:
                level = Level.REGION

        push(level, seg)

    for level, seg in _cleanup(assigned):
        # Известный топоним приводим к написанию ГАР: «санкт петербург» →
        # «санкт-петербург», иначе SQL-сравнение по name_norm не найдёт город.
        joined = " ".join(seg.words)
        if joined not in KNOWN_PLACES and "-".join(seg.words) in KNOWN_PLACES:
            joined = "-".join(seg.words)
        candidate = NameCandidate(
            name=normalize_token(joined),
            raw=" ".join(seg.words),
            type_hint=seg.marker,
            position=seg.position,
        )
        target = {
            Level.REGION: parsed.region,
            Level.CITY: parsed.city,
            Level.SETTLEMENT: parsed.settlement,
            Level.STREET: parsed.street,
        }.get(level)
        if target is None:
            parsed.leftovers.append(candidate.raw)
            continue
        target.insert(0, candidate)


def _cleanup(assigned: list[tuple[Level, _Segment]]) -> list[tuple[Level, _Segment]]:
    """Склеить соседние сегменты одного уровня в порядке появления."""
    merged: list[tuple[Level, _Segment]] = []
    for level, seg in reversed(assigned):     # assigned собран справа налево
        if merged and merged[-1][0] is level:
            prev_level, prev_seg = merged[-1]
            prev_seg.words = prev_seg.words + seg.words
            prev_seg.marker = prev_seg.marker or seg.marker
            continue
        merged.append((level, _Segment(list(seg.words), seg.marker, seg.position, seg.marker_suffix)))
    merged.reverse()
    return merged


def _place_level(words: list[str]) -> Level:
    """Уровень известного топонима: короткие имена — города, прочие — посёлки."""
    joined = " ".join(words)
    if joined in KNOWN_PLACES or "-".join(words) in KNOWN_PLACES or len(words) <= 2:
        return Level.CITY
    return Level.SETTLEMENT


def _known_place_length(words: list[str]) -> int:
    """Длина известного топонима в начале списка слов (0 — не найден).

    Топонимы с дефисом в ГАР пишутся слитно («Санкт-Петербург»), но люди
    часто ставят пробел («санкт петербург невский»). Поэтому проверяем обе
    формы: через пробел и через дефис.
    """
    for size in (3, 2, 1):
        if len(words) < size:
            continue
        head = words[:size]
        if " ".join(head) in KNOWN_PLACES or "-".join(head) in KNOWN_PLACES:
            return size
    return 0


def split_city_street(text: str) -> tuple[str | None, str | None]:
    """Разделить «москва тверская» на город и улицу (для /clean/address)."""
    parsed = parse_query(text)
    city = parsed.best_city.name if parsed.best_city else None
    street = parsed.best_street.name if parsed.best_street else None
    return city, street
