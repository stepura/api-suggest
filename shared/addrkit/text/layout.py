"""Раскладка клавиатуры и транслитерация.

Пользователи часто вводят адрес, забыв переключить раскладку: «njhyfz» вместо
«то жная». Модуль умеет:

* определять, что слово набрано в неверной раскладке (``layout_score``);
* переводить слово из латинской раскладки в кириллическую и обратно;
* раскладывать кириллицу в латиницу (для сравнения с латинскими написаниями).

Всё работает оффлайн, без внешних зависимостей.
"""

from __future__ import annotations

# Физические клавиши ЙЦУКЕН -> QWERTY.
_RU_TO_EN = {
    "й": "q", "ц": "w", "у": "e", "к": "r", "е": "t", "н": "y", "г": "u",
    "ш": "i", "щ": "o", "з": "p", "х": "[", "ъ": "]", "ф": "a", "ы": "s",
    "в": "d", "а": "f", "п": "g", "р": "h", "о": "j", "л": "k", "д": "l",
    "ж": ";", "э": "'", "я": "z", "ч": "x", "с": "c", "м": "v", "и": "b",
    "т": "n", "ь": "m", "б": ",", "ю": ".", "ё": "`",
}
_EN_TO_RU = {v: k for k, v in _RU_TO_EN.items()}

# Транслитерация ГОСТ 7.79-2000 (система Б) — используется для сравнения
# кириллических названий с латинскими написаниями («moskva» ~ «москва»).
_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "j", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "shh",
    "ъ": "'", "ы": "y", "ь": "'", "э": "e", "ю": "yu", "я": "ya",
}

# Общие русские биграммы: по ним отличаем «настоящую» кириллицу от
# транслитерированного или случайного латинского ввода.
_RU_BIGRAMS = frozenset(
    """
    ст но то на ен ов ни ра ко ро по го пр ос ре ал ли ка та ер ор ан ат ел
    ва не ла ит те ет ьн ом ол да ьс ес ар ци он ск ий ят ый ой ая ие ул
    """.split()
)

# Латинские биграммы, характерные для английских/транслитерированных слов.
_EN_BIGRAMS = frozenset(
    """
    th he in er an re on at en nd ti es or te of ed is it al ar st to nt ng
    se ha as ou io le ve co me de hi ri ro ic ne ea ra ce li ch ll be ma
    """.split()
)


def to_cyrillic_layout(text: str) -> str:
    """Преобразовать слово, набранное в QWERTY, в кириллицу («ghbdtn» -> «привет»)."""
    return "".join(_EN_TO_RU.get(ch, ch) for ch in text)


def to_latin_layout(text: str) -> str:
    """Преобразовать кириллицу в символы латинской раскладки («привет» -> «ghbdtn»)."""
    return "".join(_RU_TO_EN.get(ch, ch) for ch in text)


def transliterate(text: str) -> str:
    """Транслитерировать кириллицу латиницей (ГОСТ 7.79-2000, система Б)."""
    return "".join(_TRANSLIT.get(ch, ch) for ch in text)


def _bigram_hits(text: str, bigrams: frozenset[str]) -> int:
    return sum(1 for i in range(len(text) - 1) if text[i : i + 2] in bigrams)


def _has_cyrillic(text: str) -> bool:
    return any("а" <= ch <= "я" or ch == "ё" for ch in text)


def _has_latin(text: str) -> bool:
    return any("a" <= ch <= "z" for ch in text)


def layout_score(text: str) -> float:
    """Вернуть уверенность (0..1) в том, что слово набрано не в той раскладке.

    Эвристика: слово целиком латинское, но после перевода раскладкой даёт
    правдоподобные русские биграммы и при этом почти не содержит английских.
    """
    word = text.lower()
    if not word or not _has_latin(word) or _has_cyrillic(word):
        return 0.0

    converted = to_cyrillic_layout(word)
    if not _has_cyrillic(converted):
        return 0.0

    ru_hits = _bigram_hits(converted, _RU_BIGRAMS)
    en_hits = _bigram_hits(word, _EN_BIGRAMS)
    pairs = max(len(word) - 1, 1)
    ru_density = ru_hits / pairs
    en_density = en_hits / pairs

    if ru_density >= 0.25 and ru_density > en_density:
        return min(1.0, ru_density * 2)
    # Односимвольные и очень короткие слова («lf» -> «да», «yt» -> «не»).
    if len(word) <= 3 and ru_density > 0 and en_density == 0:
        return 0.6
    return 0.0


def fix_layout(text: str) -> str:
    """Исправить раскладку строки целиком (пословно, с сохранением разделителей).

    Слово переводится только если ``layout_score`` уверен в ошибке.
    """
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        token = "".join(buf)
        out.append(to_cyrillic_layout(token) if layout_score(token) >= 0.5 else token)
        buf.clear()

    for ch in text:
        if ch.isalpha():
            buf.append(ch)
        else:
            flush()
            out.append(ch)
    flush()
    return "".join(out)
