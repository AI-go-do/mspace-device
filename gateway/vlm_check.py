"""VLM(사진을 보고 말로 답하는 AI)으로 정리 확인을 한 번 더 본다 (10판 1등: Qwen3-VL-2B, VLM_RULE=or, 87.2%).

젯슨에서 llama.cpp의 llama-server를 띄워 두고(127.0.0.1에서만), 입실 사진과 퇴실 사진 두 장을 보내
"새로 생긴 물건이 있나?"를 YES/NO로 묻는다. 사진은 젯슨 안에서만 오가고 밖으로 나가지 않는다.

VLM_URL   llama-server 주소 (예: http://127.0.0.1:8080). 없으면 VLM을 쓰지 않는다
VLM_RULE  YOLO 결과와 합치는 방법 (기본 or)
          vlm: VLM 답만 쓴다 (VLM 혼자 실력 재기)
          and: 둘 다 "남음"일 때만 남음 (잘못 신고 줄이기)
          or : 둘 중 하나라도 "남음"이면 남음 (놓침 줄이기)
VLM_SIDE  보내기 전 사진 긴 변 크기 (기본 768)
VLM_EQ    1이면 어두운 사진을 밝게 펴서 보낸다 (불 꺼진 방)
게이트웨이는 퇴실 뒤 첫 확인(FIRST) 때만 묻고, 카메라 스레드를 막지 않게 따로 묻는다 (room_camera.ask_vlm_then_finish).
VLM_LOCATE 1이면 VLM만 물건을 찾아 동그라미가 없을 때 위치를 한 번 더 물어 사진에 동그라미만 더한다
          (11/16 수연, 기본 꺼짐). 결과·확신도·정확도는 안 바뀐다. 사진은 1408×768로 크게 보낸다
VLM_CACHE 답을 적어 둘 파일 (채점 전용). 같은 사진·질문·모델이면 다시 묻지 않아 후보를 여러 개 돌려도 빠르다.
          사진은 적지 않고, 사진의 해시와 답·걸린 시간만 적는다
"""
import base64
import hashlib
import json
import math
import os
import re
import time
import urllib.request

RULES = ("vlm", "and", "or")
SIDE = 768
TIMEOUT = 300  # 채점(tidy_eval)용. 젯슨 CPU에서 한 번에 30초쯤이라 넉넉히 기다린다
GATEWAY_TIMEOUT = 90  # 게이트웨이용. 오래 기다리는 사이 다음 예약이 퇴실하면 core가 앞 예약 결과를 안 받는다. 넘으면 YOLO 결과만 보낸다

PROMPT = (
    "Image 1 is a study room right after the guest checked in. "
    "Image 2 is the same room, from the same camera, after the guest left. "
    "Ignore changes in lighting, shadows and brightness. "
    "Ignore a TV remote control that was moved or flipped, and chairs that were moved. "
    "Ignore objects that were in image 1 but are gone in image 2. "
    "Is there any object in image 2 that was NOT in image 1, such as a cup, bottle, phone, bag, "
    "laptop, paper, trash or food, on the desk, chair or floor? Look carefully at small and far objects. "
    "Answer with only one word: YES or NO."
)

# VLM_MARKS=1 (2단계 확인, 11/14 수연): 동그라미 자리만 잘라 입실 전·퇴실 뒤를 보여 주고 다시 묻는다
MARK_PROMPT = (
    "Image 1 and image 2 show the same small part of a study room, from the same camera. "
    "Image 1 was taken before a guest used the room, image 2 after the guest left. "
    "Ignore changes in lighting, shadows and brightness. "
    "Ignore an object that is in both images but was moved a little, turned or flipped, and ignore chairs. "
    "Ignore objects that are in image 1 but gone in image 2. "
    "Is there an object in image 2 that was NOT in image 1? "
    "Answer with only one word: YES or NO."
)
# VLM_LOCATE=1 (11/16 수연): VLM만 "있음"이라 해서 동그라미가 없을 때 어디인지 묻는다
LOCATE_PROMPT = (
    "Image 1 is an empty room before use. Image 2 is the same room after use. "
    "Find every object in Image 2 that is new (not in Image 1) or left behind. "
    "Ignore lighting changes and furniture that only moved. "
    'Answer only JSON: [{"bbox_2d": [x1, y1, x2, y2], "label": "name"}] '
    "with coordinates in Image 2 scaled 0-1000. Answer [] if nothing is new."
)
# 위치를 물을 때만 크게 보낸다 (가로, 32의 배수: 이미지 조각 약 1056개). 작게(긴 변 768) 보내면 동그라미가 어긋났다
# (11/16 맥북 시험, VLM만 찾은 14쌍: 2B 작은 사진 3.4초 · 큰 사진 10.2초, 8B 큰 사진 41.5초)
LOCATE_SIZE = (1408, 768)
LOCATE_TOKENS = 300
_NUM = r"\s*(-?[\d.]+)\s*"
BOX_RE = re.compile(r'"bbox_2d"\s*:\s*\[' + ",".join([_NUM] * 4) + r"\]")

MARK_GROW = 2.0    # 동그라미 상자를 이 배로 넓혀 자른다 (주변이 조금 보여야 무엇이 달라졌는지 안다)
MARK_MIN = 160     # 자른 조각의 가장 짧은 변 (원래 화면 픽셀). 너무 작으면 VLM이 못 본다
MARK_SIDE = 448    # 자른 조각을 VLM에 보낼 때 긴 변 (작으면 이만큼 키운다)


def mark_crop(img, box, grow=MARK_GROW, least=MARK_MIN):
    """동그라미 상자(x, y, w, h, 화면 좌표) 주변을 잘라 낸다. 입실 전·퇴실 뒤에 같은 자리를 쓴다."""
    h, w = img.shape[:2]
    x, y, bw, bh = box
    cw = min(w, max(bw * grow, least))
    ch = min(h, max(bh * grow, least))
    cx, cy = x + bw / 2, y + bh / 2
    x1 = int(max(0, min(w - cw, cx - cw / 2)))
    y1 = int(max(0, min(h - ch, cy - ch / 2)))
    return img[y1:y1 + int(ch), x1:x1 + int(cw)]


def touching(box, others):
    """VLM_MARKS=3: 동그라미 상자와 겹치는 사진 비교 '달라진 곳'까지 합친 상자 (x, y, w, h).
    물건을 옆으로 옮겼거나 입실 전에 다른 물건에 가려져 있었으면 원래 자리도 달라진 곳에 같이 잡히니,
    그 자리까지 잘라 보여 줘야 VLM이 "원래 있던 물건"인지 알 수 있다 (11/15 1차 044 컵)."""
    x1, y1, w, h = box
    x2, y2 = x1 + w, y1 + h
    for ox, oy, ow, oh in others or []:
        if ox < x2 and x1 < ox + ow and oy < y2 and y1 < oy + oh:
            x1, y1, x2, y2 = min(x1, ox), min(y1, oy), max(x2, ox + ow), max(y2, oy + oh)
    return (x1, y1, x2 - x1, y2 - y1)


def prepare_mark(img, side=MARK_SIDE):
    """자른 조각 → JPEG. 긴 변을 side로 맞춘다 (작으면 키움)."""
    import cv2
    h, w = img.shape[:2]
    scale = side / max(h, w)
    img = cv2.resize(img, (max(1, round(w * scale)), max(1, round(h * scale))),
                     interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
    ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not ok:
        raise RuntimeError("사진을 JPEG로 못 바꿨어요")
    return jpg.tobytes()


def prepare(img, side=SIDE, eq=False):
    """사진(BGR) → JPEG 바이트. 긴 변을 side로 줄이고, eq면 밝기를 편다."""
    import cv2
    h, w = img.shape[:2]
    scale = side / max(h, w)
    if scale < 1:
        img = cv2.resize(img, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
    if eq:
        lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
        lab[:, :, 0] = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(lab[:, :, 0])
        img = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
    ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not ok:
        raise RuntimeError("사진을 JPEG로 못 바꿨어요")
    return jpg.tobytes()


def prepare_locate(img, size=LOCATE_SIZE):
    """위치 묻기용 큰 JPEG. 세로 사진이면 가로·세로를 바꾼다."""
    import cv2
    h, w = img.shape[:2]
    tw, th = size if w >= h else size[::-1]
    img = cv2.resize(img, (tw, th), interpolation=cv2.INTER_AREA if tw * th < w * h else cv2.INTER_CUBIC)
    ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not ok:
        raise RuntimeError("사진을 JPEG로 못 바꿨어요")
    return jpg.tobytes()


def parse_boxes(text, width, height):
    """위치 답(bbox_2d, 0~1000) → 원래 화면 좌표 상자 [(x, y, w, h)]. 못 읽으면 []."""
    boxes = []
    for m in BOX_RE.finditer(text or ""):
        try:
            x1, y1, x2, y2 = (max(0.0, min(1000.0, float(v))) for v in m.groups())
        except ValueError:
            continue
        x1, x2 = sorted((x1, x2))
        y1, y2 = sorted((y1, y2))
        if x2 - x1 < 1 or y2 - y1 < 1:
            continue
        boxes.append((x1 * width / 1000, y1 * height / 1000, (x2 - x1) * width / 1000, (y2 - y1) * height / 1000))
    return boxes


def parse(text):
    """VLM 답 → True(새 물건 있음) / False(없음) / None(알아듣지 못함)."""
    words = (text or "").strip().upper().replace(".", " ").replace(",", " ").split()
    for w in words:
        if w in ("YES", "Y"):
            return True
        if w in ("NO", "N"):
            return False
    return None


# 환경변수 프록시(http_proxy 등)를 쓰지 않는 전송. 127.0.0.1로 보내도 프록시를 거치면 사진이 젯슨 밖으로 나간다
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def yes_probability(choice):
    """첫 단어가 YES일 확률 (0~1). llama-server가 준 첫 토큰 후보(top_logprobs)에서 YES·NO 몫만 비교한다.

    이 사진 두 장에 대해 VLM이 "새 물건 있음"을 얼마나 확신했나. 후보가 없으면(옛 서버) None.
    """
    try:
        tops = choice["logprobs"]["content"][0]["top_logprobs"]  # 고른 토큰 하나만으로는 반대쪽 몫을 몰라서 안 쓴다
    except (KeyError, IndexError, TypeError):
        return None
    yes = no = 0.0
    for t in tops:
        try:
            word = str(t["token"]).strip().upper()
            p = math.exp(float(t["logprob"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if word in ("YES", "Y"):
            yes += p
        elif word in ("NO", "N"):
            no += p
    if yes + no <= 0:
        return None
    return round(yes / (yes + no), 3)


def post(url, body, timeout=TIMEOUT):
    """(답 글자, YES일 확률 또는 None)."""
    req = urllib.request.Request(url.rstrip("/") + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with DIRECT.open(req, timeout=timeout) as res:
        data = json.loads(res.read().decode())
    choice = data["choices"][0]
    return choice["message"]["content"], yes_probability(choice)


def model_name(url, timeout=10):
    """서버가 띄운 모델 이름 (캐시 열쇠와 기록용). 못 읽으면 빈 문자열."""
    try:
        with DIRECT.open(url.rstrip("/") + "/v1/models", timeout=timeout) as res:
            data = json.loads(res.read().decode())
        return data["data"][0]["id"]
    except Exception:
        return ""


def image_part(jpg):
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpg).decode()}}


class VlmCheck:
    def __init__(self, url, rule="or", side=SIDE, eq=False, cache=None, send=post, clock=time.perf_counter,
                 timeout=TIMEOUT, marks=False, locate=False):
        if rule not in RULES:
            raise ValueError(f"VLM_RULE는 {', '.join(RULES)} 중 하나예요: {rule!r}")
        self.url, self.rule, self.side, self.eq = url, rule, side, eq
        self.marks = marks  # VLM_MARKS (2차 판단): "1" 동그라미 자리를 잘라서 / "3" 겹치는 달라진 곳까지 넓혀 잘라서 한 번 더 묻는다 (채점에서 먼저 시험)
        self.locate = locate  # VLM_LOCATE: 동그라미가 없을 때 위치를 물어 사진에만 그린다
        self.cache_path = cache
        self.send, self.clock = send, clock
        self.model = model_name(url) if send is post else "test"
        self.timeout = timeout
        if send is post:
            self.send = lambda u, body: post(u, body, timeout=timeout)
        self.cache = {}
        if cache and os.path.exists(cache):
            with open(cache, encoding="utf-8") as f:
                self.cache = json.load(f)

    def key(self, a, b, prompt=PROMPT):
        h = hashlib.sha256()
        for part in (self.model, prompt, str(self.side), str(self.eq)):
            h.update(part.encode() + b"\0")
        h.update(a)
        h.update(b)
        return h.hexdigest()

    def prepare(self, img):
        """화면 한 장 → 이 설정(VLM_SIDE·VLM_EQ)으로 줄인 JPEG. 게이트웨이는 입실 전 사진을 이 크기로만 메모리에 둔다."""
        return prepare(img, self.side, self.eq)

    def ask(self, before, after):
        """(새 물건 있음? True/False/None, 걸린 초, 캐시에서 꺼냈나)."""
        return self.ask_prepared(self.prepare(before), self.prepare(after))

    def ask_jpeg(self, a, b):
        """prepare로 만든 JPEG 두 장으로 묻는다 (게이트웨이). (답, 걸린 초, YES일 확률 또는 None)."""
        new_item, seconds, _, yes = self.ask_with_yes(a, b)
        return new_item, seconds, yes

    def ask_prepared(self, a, b):
        """(답, 걸린 초, 캐시에서 꺼냈나)."""
        return self.ask_with_yes(a, b)[:3]

    def ask_mark(self, before, after, box):
        """2단계 확인 (VLM_MARKS): 동그라미 한 곳을 잘라 묻는다. (답, 걸린 초, YES일 확률 또는 None)."""
        a = prepare_mark(mark_crop(before, box))
        b = prepare_mark(mark_crop(after, box))
        new_item, seconds, _, yes = self.ask_with_yes(a, b, prompt=MARK_PROMPT)
        return new_item, seconds, yes

    def ask_locate(self, before, after):
        """VLM_LOCATE: 퇴실 뒤 사진에서 새 물건 자리를 묻는다. (상자 [(x, y, w, h)] 퇴실 뒤 화면 좌표, 걸린 초).
        캐시는 쓰지 않는다 (게이트웨이 전용)."""
        h, w = after.shape[:2]
        body = {"messages": [{"role": "user", "content": [
                    {"type": "text", "text": "Image 1:"}, image_part(prepare_locate(before)),
                    {"type": "text", "text": "Image 2:"}, image_part(prepare_locate(after)),
                    {"type": "text", "text": LOCATE_PROMPT}]}],
                "temperature": 0, "max_tokens": LOCATE_TOKENS}
        started = self.clock()
        reply = self.send(self.url, body)
        seconds = self.clock() - started
        text = reply[0] if isinstance(reply, tuple) else reply
        return parse_boxes(text, w, h), seconds

    def ask_with_yes(self, a, b, prompt=PROMPT):
        """(답, 걸린 초, 캐시에서 꺼냈나, YES일 확률 또는 None). 확률을 바로 돌려줘서 두 스레드가 물어도 안 섞인다."""
        key = self.key(a, b, prompt)
        if key in self.cache and "yes" in self.cache[key]:  # 확률을 적기 전(#70 전) 캐시는 다시 묻는다
            hit = self.cache[key]
            return parse(hit["text"]), hit["seconds"], True, hit.get("yes")
        body = {"messages": [{"role": "user", "content": [
                    {"type": "text", "text": "Image 1:"}, image_part(a),
                    {"type": "text", "text": "Image 2:"}, image_part(b),
                    {"type": "text", "text": prompt}]}],
                "temperature": 0, "max_tokens": 5, "logprobs": True, "top_logprobs": 10}
        started = self.clock()
        reply = self.send(self.url, body)
        seconds = self.clock() - started
        text, yes = reply if isinstance(reply, tuple) else (reply, None)
        if self.cache_path:
            self.cache[key] = {"text": text, "seconds": round(seconds, 3), "yes": yes}
            tmp = self.cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.cache, f)
            os.replace(tmp, self.cache_path)
        return parse(text), seconds, False, yes

    def combine(self, status, new_item):
        """YOLO 결과(status)와 VLM 답을 합친다. VLM이 알아듣지 못한 답이면 YOLO 결과 그대로."""
        if new_item is None:
            return status
        vlm = "LEFT_ITEMS" if new_item else "CLEAN"
        if self.rule == "vlm":
            return vlm
        if self.rule == "and":
            return status if new_item else "CLEAN"  # VLM도 "있다"고 해야 남음
        return status if status != "CLEAN" else vlm  # or


def is_local(url):
    """젯슨 안(127.0.0.1·localhost·::1) 주소인가. 사진이 밖으로 나가지 않게 이 주소에만 보낸다."""
    from urllib.parse import urlparse
    try:
        return urlparse(url).hostname in ("127.0.0.1", "localhost", "::1")
    except ValueError:
        return False


def from_env(env):
    url = (env.get("VLM_URL") or "").strip()
    if not url:
        return None
    if not is_local(url):
        raise ValueError(f"VLM_URL은 젯슨 안(127.0.0.1)만 돼요. 사진이 밖으로 나가지 않게 멈춰요: {url}")
    marks = (env.get("VLM_MARKS") or "").strip()
    if marks and marks not in ("1", "3"):  # 오타·뺀 값(2)이 조용히 꺼지면 채점 설정 실수를 모른다 (#87 리뷰)
        raise ValueError(f"VLM_MARKS는 1 또는 3이에요 (끄려면 비워요): {marks!r}")
    return VlmCheck(url, rule=(env.get("VLM_RULE") or "or").strip().lower(),
                    side=int(env.get("VLM_SIDE") or SIDE), eq=env.get("VLM_EQ") == "1",
                    cache=(env.get("VLM_CACHE") or None), marks=marks or False,
                    locate=env.get("VLM_LOCATE") == "1")
