"""
위험 문구 매칭 (FD-014). Whisper 인식 텍스트에서 위험 문구를 찾아 0~1 점수를 낸다.

Whisper는 한국어 짧은 외침을 자주 틀리게 받아 적는다 (실측: "놔주세요" → "나 주세요", "살려줘" → "할려줘").
그래서 긴급 문구(FUZZY_PHRASES)만 정확히 일치하지 않아도 자모 1개 차이면 같은 문구로 본다(fuzzy_danger_match).
    - 모음 1개 차이:                  "살료주세요"·"도와주세여" → 일치
    - 소리가 비슷한 자음 1개 차이:      "할려줘"·"쌀려줘" ↔ "살려줘" (ㅅ/ㅆ/ㅎ) → 일치
      비슷한 자음: ㅅㅆㅎ, ㄱㄲㅋ, ㄷㄸㅌ, ㅂㅃㅍ, ㅈㅉㅊ (예사·된·거센소리, 마찰음)
    - 다른 자음:                      "알려주세요"·"빌려주세요"·"봐주세요"·"와주세요" → 불일치
    - 2개 이상 차이:                  "보여주세요" ↔ "도와주세요" → 불일치
음절 하나를 통째로 바꾸는 허용은 하지 않는다: "살려주세요"와 한 음절 차이인 일상어(알려·빌려·올려·내려·살펴주세요)가 많다.
대신 실측 오인식 중 일상에 없는 말은 KNOWN_MISHEARD로 따로 잡는다 ("살해 주세요").
일상 표현("그만해", "싫어요" 등)에는 유사도 매칭을 쓰지 않는다 (예: "넣으세요" ↔ "놓으세요").
"""

import re

# 문구 → 가중치. 일상 대화에도 흔히 나오는 표현은 낮게 둔다(위험 판정은 되지만 FD-018 종합 때 덜 반영).
#   "이 숙제 좀 도와줘", "장난 그만해", "그렇게 하지 마세요" 같은 일상 사용이 있어 0.7~0.8
# 띄어쓰기 없이 적는다(매칭 전에 텍스트의 띄어쓰기를 지운다).
# "살려"·"도와"·"놔"처럼 짧은 말은 "살려고"·"도와드릴까요"·"놔둬" 안에서도 잡혀 넣지 않는다.
DANGER_PHRASES: dict[str, float] = {
    # 구조 요청
    "살려주세요": 1.0,
    "살려줘": 1.0,
    "사람살려": 1.0,
    "도와주세요": 1.0,
    "도와줘": 0.8,
    "구해주세요": 1.0,
    "구해줘": 1.0,
    "신고해주세요": 1.0,
    "경찰불러": 1.0,   # 경찰 불러주세요 포함
    # 붙잡힘·신체 위협
    "놔주세요": 1.0,
    "놔줘": 1.0,       # 놔주세요의 반말형 (살려주세요/살려줘와 같은 짝)
    "놓으세요": 1.0,
    "놓아주세요": 1.0,
    "손대지마세요": 1.0,
    "때리지마": 1.0,   # 때리지 마세요 포함
    "따라오지마세요": 0.9,
    "가까이오지마세요": 0.9,
    "왜따라와요": 0.8,
    # 거부·저항
    "그만하세요": 0.9,
    "하지말라고": 0.9,
    "제발그만": 0.9,
    "그만해": 0.7,
    "하지마세요": 0.7,  # 실측에서 "하지 마세요 놔주세요" 중 뒷부분만 오인식되는 경우를 보완
}

# 보조 단어: 평소에도 흔한 말이라 혼자서는 위험이 아니다(SUPPORT_WEIGHT < 0.5).
# 다른 신호(큰 소리·움직임 등)와 함께면 FD-018 종합에서 위험도를 올리고,
# 한 창에 서로 다른 보조 단어가 SUPPORT_PAIR_MIN개 이상이면 위험(SUPPORT_PAIR_SCORE)으로 본다 (실측: "안돼요, 싫어요").
# "하지마"는 "걱정하지 마" 안에서도 잡혀 넣지 않는다. 같은 뜻의 다른 표기는 같은 묶음으로 센다.
SUPPORT_PHRASES: dict[str, str] = {
    "싫어요": "싫어",
    "싫다고요": "싫어",
    "안돼요": "안돼",
    "안되요": "안돼",  # Whisper가 실제로 이렇게 적음
    "무서워": "무서워",  # 무서워요 포함
    "만지지마세요": "만지지마",
    "제발": "제발",
}
SUPPORT_WEIGHT = 0.4
SUPPORT_PAIR_MIN = 2
SUPPORT_PAIR_SCORE = 0.7

# 유사도 매칭을 쓰는 긴급 문구. 짧은 말(놔줘·도와줘)과 일상 표현은 넣지 않는다.
FUZZY_PHRASES = ("살려주세요", "살려줘", "사람살려", "도와주세요", "구해주세요", "구해줘", "놔주세요")
FUZZY_MAX_COST = 1        # 허용하는 자모 차이 개수
FUZZY_PENALTY = 0.9       # 정확히 일치하지 않은 경우 점수에 곱한다
SIMILAR_CONSONANTS = ("ㅅㅆㅎ", "ㄱㄲㅋ", "ㄷㄸㅌ", "ㅂㅃㅍ", "ㅈㅉㅊ")
# 자모 1개 차이지만 일상에서 흔한 말 (유사도 매칭에서 뺀다): "시간 좀 내주세요"
DAILY_LOOKALIKES = {"내주세요"}
# 실측 오인식 중 자모 2개 이상 달라 유사도로는 못 잡지만 일상에는 없는 말 → 원래 문구
KNOWN_MISHEARD = {"살해주세요": "살려주세요"}

_CHO = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
_JONG = ("", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ", "ㄻ", "ㄼ", "ㄽ", "ㄾ", "ㄿ", "ㅀ", "ㅁ", "ㅂ", "ㅄ",
         "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ")

_HANGUL = re.compile(r"[가-힣]")


def to_jamo(ch: str) -> tuple[int, int, int]:
    """한글 음절 1개 → (초성, 중성, 종성) 번호. 종성이 없으면 0."""
    code = ord(ch) - 0xAC00
    return code // 588, (code % 588) // 28, code % 28


def _similar(a: str, b: str) -> bool:
    return a == b or any(a in g and b in g for g in SIMILAR_CONSONANTS)


def jamo_cost(a: str, b: str) -> int | None:
    """같은 길이 음절열의 자모 차이 개수. 모음 차이와 비슷한 자음끼리 차이는 1씩, 다른 자음이 섞이면 None."""
    diff = 0
    for x, y in zip(a, b):
        (cx, vx, jx), (cy, vy, jy) = to_jamo(x), to_jamo(y)
        if cx != cy:
            if not _similar(_CHO[cx], _CHO[cy]):
                return None
            diff += 1
        diff += vx != vy
        if jx != jy:
            if not _similar(_JONG[jx], _JONG[jy]):
                return None
            diff += 1
    return diff


def fuzzy_danger_match(compact: str, phrase: str) -> str | None:
    """정확히 일치하지 않은 긴급 문구를 자모 차이로 찾는다. 찾으면 들린 구간."""
    n = len(phrase)
    for start in range(0, len(compact) - n + 1):
        window = compact[start:start + n]
        if window in _DAILY_LOOKALIKES:
            continue
        cost = jamo_cost(window, phrase)
        if cost is not None and 0 < cost <= FUZZY_MAX_COST:
            return window
    return None


# 요즘 발음이 같은 모음: ㅐ→ㅔ, ㅒ→ㅖ, ㅙ·ㅚ→ㅞ. Whisper가 자주 바꿔 적는다("주새요", "하지마새요").
_SAME_SOUND = {1: 5, 3: 7, 10: 15, 11: 15}


def same_sound(text: str) -> str:
    """발음이 같은 모음을 하나로 맞춘다 (비교 전에 문구와 텍스트 양쪽에 쓴다)."""
    out = []
    for ch in text:
        if "가" <= ch <= "힣":
            c, v, j = to_jamo(ch)
            ch = chr(0xAC00 + c * 588 + _SAME_SOUND.get(v, v) * 28 + j)
        out.append(ch)
    return "".join(out)


_DAILY_LOOKALIKES = {same_sound(w) for w in DAILY_LOOKALIKES}


def compact_hangul(text: str) -> str:
    """띄어쓰기·문장부호·영문을 지우고 한글 음절만 남긴다 ("살려 주세요!" → "살려주세요")."""
    return "".join(_HANGUL.findall(text))


def match_phrase(compact: str, phrase: str) -> tuple[int, str] | None:
    """compact 안에서 phrase를 찾는다. 정확히 있으면 (0, phrase), 긴급 문구의 오인식이면 (1, 들린 구간)."""
    compact, target = same_sound(compact), same_sound(phrase)
    if target in compact:
        return 0, target
    for heard, original in KNOWN_MISHEARD.items():
        if original == phrase and same_sound(heard) in compact:
            return 1, same_sound(heard)
    if phrase in FUZZY_PHRASES:
        heard = fuzzy_danger_match(compact, target)
        if heard is not None:
            return 1, heard
    return None


def score_danger_phrase(text: str) -> tuple[float, list[dict]]:
    """텍스트의 위험 문구 점수(0~1)와 찾은 문구 목록. 점수는 찾은 문구 중 최댓값.

    보조 단어는 support=True로 SUPPORT_WEIGHT. 서로 다른 보조 단어 묶음이 SUPPORT_PAIR_MIN개 이상이면 SUPPORT_PAIR_SCORE.
    """
    compact = compact_hangul(text)
    matches = []
    for phrase, weight in DANGER_PHRASES.items():
        found = match_phrase(compact, phrase)
        if found is None:
            continue
        distance, heard = found
        score = weight * (1.0 if distance == 0 else FUZZY_PENALTY)
        matches.append({"phrase": phrase, "heard": heard, "exact": distance == 0, "score": round(score, 3)})
    groups = set()
    for phrase, group in SUPPORT_PHRASES.items():
        found = match_phrase(compact, phrase)
        if found is None:
            continue
        distance, heard = found
        groups.add(group)
        score = SUPPORT_WEIGHT * (1.0 if distance == 0 else FUZZY_PENALTY)
        matches.append({"phrase": phrase, "heard": heard, "exact": distance == 0, "score": round(score, 3),
                        "support": True})
    exact = [same_sound(m["phrase"]) for m in matches if m["exact"]]
    # "살려주세요" 안의 "살려주"가 "살려줘"의 오인식으로 또 잡히는 식의 중복은 뺀다
    matches = [m for m in matches if m["exact"] or not any(m["heard"] in p for p in exact)]
    matches.sort(key=lambda m: m["score"], reverse=True)
    best = matches[0]["score"] if matches else 0.0
    if len(groups) >= SUPPORT_PAIR_MIN:
        best = max(best, SUPPORT_PAIR_SCORE)
    return best, matches
