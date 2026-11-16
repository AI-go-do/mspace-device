"""room_camera.py 테스트. 카메라·OpenCV·모델 없이 찾은 목록을 직접 넣는다."""
import json
import os

import numpy as np
import pytest

import gateway
import room_camera
from room_camera import (BEAT_SEC, DESK_DIFF_CONF, EMPTY_CHECK_SEC, ENTRY_EMPTY_SEC, PENDING_MAX_SEC, SETTLE_SEC, Detection, RoomWatcher, check_message, iou, nms,
                         parse_yolo, run_room_camera, tile_boxes, detect_tiled, cut_by_tile, tidy_body,
                         desk_box, detect_desk, merge)


def person(x=0):
    return Detection("person", 0.9, (x, 0, 50, 100))


def thing(label, x=200, y=200):
    return Detection(label, 0.8, (x, y, 40, 40))


@pytest.fixture(autouse=True)
def clean_globals():
    gateway.CAMERA_ROOMS.clear()
    gateway.LAST_PIR.clear()
    gateway.LAST_LIGHT.clear()
    yield
    gateway.CAMERA_ROOMS.clear()
    gateway.LAST_PIR.clear()
    gateway.LAST_LIGHT.clear()


# ---- 모델 출력 ----

def test_iou():
    assert iou((0, 0, 10, 10), (0, 0, 10, 10)) == 1
    assert iou((0, 0, 10, 10), (20, 20, 5, 5)) == 0
    assert iou((0, 0, 10, 10), (5, 0, 10, 10)) == pytest.approx(50 / 150)
    assert iou((0, 0, 0, 0), (0, 0, 0, 0)) == 0


def test_nms_keeps_best_of_overlapping_same_label():
    a, b = Detection("cup", 0.9, (0, 0, 10, 10)), Detection("cup", 0.5, (1, 1, 10, 10))
    c = Detection("bottle", 0.6, (1, 1, 10, 10))  # 다른 물건은 겹쳐도 남김
    assert nms([b, a, c]) == [a, c]


def test_nms_keeps_two_people_sitting_close():
    """겹침 0.54: 물건이면 하나로 합치지만, 사람은 붙어 앉은 두 명으로 남긴다."""
    p1, p2 = Detection("person", 0.9, (0, 0, 10, 10)), Detection("person", 0.8, (3, 0, 10, 10))
    assert nms([p1, p2]) == [p1, p2]
    c1, c2 = Detection("cup", 0.9, (0, 0, 10, 10)), Detection("cup", 0.8, (3, 0, 10, 10))
    assert nms([c1, c2]) == [c1]
    same = Detection("person", 0.7, (0.5, 0, 10, 10))  # 거의 같은 상자는 여전히 한 명
    assert nms([p1, same]) == [p1]


def test_nms_one_thing_with_two_names_keeps_higher_score():
    """11/7 방 사진 4장 모두: 책상 리모컨을 "리모컨"과 "휴대폰"으로 거의 같은 상자에 동시에 봄."""
    remote = Detection("remote", 0.65, (621, 461, 59, 55))
    phone = Detection("cell phone", 0.33, (620, 461, 59, 56))
    assert nms([phone, remote]) == [remote]


def test_nms_keeps_person_and_phone_in_hand():
    """사람과 손에 든 휴대폰은 상자가 많이 겹쳐도 따로 남긴다."""
    p = Detection("person", 0.9, (0, 0, 10, 10))
    phone = Detection("cell phone", 0.5, (0, 0, 10, 9))
    assert nms([p, phone]) == [p, phone]


def test_remote_also_seen_as_phone_is_not_left_phone():
    """방 비품 리모컨에 "휴대폰" 이름이 같이 붙어도 "휴대폰 두고 감"으로 알리지 않는다."""
    remote = Detection("remote", 0.65, (621, 461, 59, 55))
    phone = Detection("cell phone", 0.33, (620, 461, 59, 56))
    w = RoomWatcher(1)
    w.update([remote], now=0)
    for t in range(1, 6):
        w.update([person()], now=t)
    checks = [c for c in (w.update(nms([remote, phone]), now=6 + i)[1] for i in range(EMPTY_CHECK_SEC + 5)) if c]
    assert [c["status"] for c in checks] == ["CLEAN"]


def test_parse_yolo():
    out = np.zeros((1, 84, 3), dtype=np.float32)
    out[0, :4, 0] = [320, 320, 64, 128]   # 사람
    out[0, 4 + 0, 0] = 0.9
    out[0, :4, 1] = [100, 100, 20, 20]    # 컵 (cup = 41번)
    out[0, 4 + 41, 1] = 0.7
    out[0, 4 + 41, 2] = 0.1               # 점수 낮음 → 버림
    dets = parse_yolo(out, scale_x=2.0, scale_y=1.0)
    assert [d.label for d in dets] == ["person", "cup"]
    assert dets[0].box == pytest.approx((576.0, 256.0, 128.0, 128.0))


def test_parse_yolo_lower_bar_for_objects_than_people():
    out = np.zeros((1, 84, 3), dtype=np.float32)
    out[0, :4, :] = 100
    out[0, 4 + 0, 0] = 0.35    # 사람 0.35 → 안 셈 (사람은 0.4부터)
    out[0, 4 + 67, 1] = 0.35   # 휴대폰(67번) 0.35 → 잡음 (물건은 0.3부터)
    out[0, 4 + 67, 2] = 0.25   # 0.25 → 버림
    out[0, :4, 2] = [500, 500, 10, 10]
    assert [d.label for d in parse_yolo(out, 1, 1)] == ["cell phone"]


# ---- 인원 세기 ----

def test_event_shape_uses_existing_occupancy_api():
    w = RoomWatcher(1)
    event, _ = w.update([person(), person(100)], now=0, pir=1, now_iso="2026-11-06T12:00:00+09:00")
    assert event["kind"] == "OCCUPANCY" and event["roomId"] == 1 and event["deviceId"] == "camera-1"
    assert event["occupied"] is True
    assert event["sources"] == {"camera": True, "people": 2, "pir": True}
    assert event["observedAt"] == "2026-11-06T12:00:00+09:00"


def test_sends_on_change_and_every_10_seconds():
    w = RoomWatcher(1)
    sent = []
    t = 0
    for count in [0, 0, 0, 2, 2, 2, 2]:  # 가운데 값이라 2명이 3번 이상 보여야 바뀐다
        event, _ = w.update([person(i * 60) for i in range(count)], now=t)
        if event:
            sent.append((t, event["sources"]["people"]))
        t += 1
    assert sent == [(0, 0), (5, 2)]
    event, _ = w.update([person(), person(60)], now=5 + BEAT_SEC)
    assert event is not None  # 그대로여도 10초마다


def test_one_missed_frame_does_not_flip_count():
    w = RoomWatcher(1)
    for t in range(5):
        w.update([person()], now=t)
    event, _ = w.update([], now=5)  # 한 번 놓침
    assert event is None


def test_pir_alone_keeps_occupied():
    event, _ = RoomWatcher(1).update([], now=0, pir=1)
    assert event["occupied"] is True and event["sources"]["people"] == 0


# ---- 정리 확인 ----

def run_visit(w, after_dets, start=0):
    """처음 빈 방(기준) → 사람 들어옴 → 모두 나감 → 30초 뒤 확인 결과."""
    t = start
    for _ in range(3):
        w.update([thing("chair", 0, 0)], now=t)  # 깨끗한 빈 방 (의자는 원래 있음)
        t += 1
    for _ in range(5):
        w.update([person(), thing("chair", 0, 0)], now=t)
        t += 1
    check = None
    for _ in range(EMPTY_CHECK_SEC + 10):
        _, c = w.update(after_dets, now=t)
        check = check or c
        t += 1
    return check


def test_clean_room():
    check = run_visit(RoomWatcher(1), [thing("chair", 0, 0)])
    assert check["status"] == "CLEAN"
    assert check_message(check) == "정리 확인 1번 방: 깨끗함"


def test_trash_and_left_items():
    after = [thing("cup", 100, 100), thing("cup", 300, 100), thing("laptop", 500, 100)]
    check = run_visit(RoomWatcher(1), after)
    assert check["status"] == "LEFT_ITEMS"
    assert check["trash"] == {"cup": 2} and check["leftItems"] == {"laptop": 1}
    assert check_message(check).splitlines()[0] == "정리 확인 1번 방: 두고 간 물건 노트북 1 / 치울 것 컵 2"


def test_item_that_was_there_when_clean_is_ignored():
    w = RoomWatcher(1)
    t = 0
    for _ in range(3):
        w.update([thing("book", 10, 10)], now=t)  # 원래 꽂혀 있는 책
        t += 1
    for _ in range(5):
        w.update([person()], now=t)
        t += 1
    checks = [w.update([thing("book", 12, 10)], now=t + i)[1] for i in range(EMPTY_CHECK_SEC + 5)]
    assert [c["status"] for c in checks if c] == ["CLEAN"]


def test_no_check_while_pir_still_feels_someone():
    """카메라엔 0명이어도 PIR이 움직임을 느끼는 동안은 정리 확인을 미룬다 (사각지대에 사람이 있을 수 있음)."""
    w = RoomWatcher(1)
    t = 0
    for _ in range(3):
        w.update([], now=t)
        t += 1
    for _ in range(5):
        w.update([person()], now=t)
        t += 1
    for _ in range(EMPTY_CHECK_SEC + 30):
        assert w.update([thing("cup")], now=t, pir=1)[1] is None
        t += 1
    checks = [w.update([thing("cup")], now=t + i, pir=0)[1] for i in range(EMPTY_CHECK_SEC + 5)]
    assert [c["status"] for c in checks if c] == ["NEEDS_CLEANING"]  # PIR이 꺼진 뒤 30초에 한 번


def test_baseline_is_announced_when_saved():
    w = RoomWatcher(1)
    _, note = w.update([thing("book", 10, 10)], now=0)
    assert note["status"] == "BASELINE_SAVED" and note["objects"] == {"book": 1}
    assert check_message(note) == "깨끗한 방 기준 저장 1번 방: 물건 1개 (책 1)"
    assert w.update([thing("book", 10, 10)], now=1)[1] is None  # 한 번만 알림


def test_no_baseline_saves_one_instead_of_flagging_everything():
    """켤 때부터 사람이 있어 기준이 없으면, 퇴실 때 결과를 내지 않고 그때 모습을 기준으로 삼는다."""
    w = RoomWatcher(1)
    t = 0
    for _ in range(5):
        w.update([person()], now=t)
        t += 1
    notes = [w.update([thing("laptop")], now=t + i)[1] for i in range(EMPTY_CHECK_SEC + 5)]
    notes = [n for n in notes if n]
    assert [n["status"] for n in notes] == ["BASELINE_SAVED"]
    assert "기준이 없어" in check_message(notes[0])
    assert run_visit(w, [thing("laptop"), thing("cup", 400, 400)], start=1000)["trash"] == {"cup": 1}


def test_detail_is_used_only_for_baseline_and_check():
    calls = []

    def detail():
        calls.append(1)
        return [thing("cell phone", 900, 50)]  # 4조각으로 보니 멀리 있던 폰이 보임

    w = RoomWatcher(1)
    _, note = w.update([], now=0, detail=detail)
    assert note["objects"] == {"cell phone": 1} and len(calls) == 1
    t = 1
    for _ in range(5):
        w.update([person()], now=t, detail=detail)
        t += 1
    checks = [w.update([], now=t + i, detail=detail)[1] for i in range(EMPTY_CHECK_SEC + 5)]
    assert [c["status"] for c in checks if c] == ["CLEAN"]  # 기준과 같은 눈으로 봐서 원래 폰은 새 물건 아님
    assert len(calls) == 2  # 평소에는 부르지 않음


def test_tile_boxes_cover_screen_with_overlap():
    tiles = tile_boxes(1920, 1080)
    assert tiles[0] == (0, 0, 1056, 594) and tiles[3] == (864, 486, 1056, 594)
    assert tiles[0][2] > tiles[1][0]  # 왼쪽 조각 끝(1056)이 오른쪽 조각 시작(864)보다 뒤: 가운데가 겹침


def test_tile_grid_3_makes_nine_overlapping_tiles():
    """TILE_GRID=3: 9조각. 조각 하나 = 화면의 1/3 × 1.1, 옆 조각과 겹치고 화면 끝까지 덮는다 (책상 상자 없이 작은 물건 보기)."""
    tiles = tile_boxes(1920, 1080, grid=3)
    assert len(tiles) == 9 and tiles[0] == (0, 0, 704, 396) and tiles[-1] == (1216, 684, 704, 396)
    assert tiles[0][0] + tiles[0][2] > tiles[1][0]  # 첫 조각 끝(704)이 둘째 조각 시작(608)보다 뒤: 겹침
    assert tile_boxes(1920, 1080, grid=2) == tile_boxes(1920, 1080)  # 2는 지금까지와 똑같음


def test_tile_grid_setting():
    assert gateway.load_config({}).tile_grid == 2
    assert gateway.load_config({"TILE_GRID": "3"}).tile_grid == 3
    assert gateway.load_config({"TILE_GRID": "9"}).tile_grid == 2  # 범위(2~4) 밖이면 기본값


def test_detect_tiled_moves_boxes_back_and_merges():
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    sizes = []

    def detect(img):
        sizes.append(img.shape[:2])
        if img.shape[:2] == (1080, 1920):
            return [person(0)]
        return [thing("cell phone", 10, 10)]  # 조각 안 (10, 10)

    dets = detect_tiled(detect, frame)
    assert sizes[0] == (1080, 1920) and sizes[1:] == [(594, 1056)] * 4
    phones = sorted(d.box[:2] for d in dets if d.label == "cell phone")
    assert phones == [(10, 10), (10, 496), (874, 10), (874, 496)]  # 조각 위치만큼 옮겨짐
    assert [d.label for d in dets].count("person") == 1


def test_detect_tiled_skips_cut_and_already_found_objects():
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    calls = []

    def detect(img):
        calls.append(1)
        if len(calls) == 1:
            return [thing("laptop", 100, 100)]  # 한 장 전체에서 찾은 노트북
        if len(calls) == 2:  # 왼쪽 위 조각만 뭔가 찾았다고 치자
            return [Detection("laptop", 0.8, (1010, 300, 46, 40)),  # 조각 오른쪽 경계에 잘린 반쪽
                    Detection("laptop", 0.7, (105, 105, 20, 20)),   # 이미 찾은 노트북 안쪽
                    Detection("cup", 0.6, (500, 300, 20, 20))]      # 새로 보인 컵
        return []

    assert sorted(d.label for d in detect_tiled(detect, frame)) == ["cup", "laptop"]


def test_cut_by_tile_ignores_real_screen_edges():
    assert cut_by_tile((1040, 10, 16, 16), 0, 0, 1056, 594, 1920, 1080)        # 조각 오른쪽 경계 = 잘림
    assert not cut_by_tile((1040, 10, 16, 16), 864, 0, 1056, 594, 1920, 1080)  # 화면 끝이면 안 잘림
    assert not cut_by_tile((0, 0, 16, 16), 0, 0, 1056, 594, 1920, 1080)


def test_moved_item_is_not_new():
    """리모컨을 다른 자리로 옮겨도 개수가 같으면 원래 있던 것."""
    w = RoomWatcher(1)
    w.update([thing("remote", 10, 10)], now=0)  # 기준: 리모컨 1
    for t in range(1, 6):
        w.update([person()], now=t)
    checks = [w.update([thing("remote", 900, 600)], now=6 + i)[1] for i in range(EMPTY_CHECK_SEC + 5)]
    assert [c["status"] for c in checks if c] == ["CLEAN"]


def test_only_items_more_than_before_count():
    """방 비품 설정은 없다 (11/15 방 등록 삭제). 입실 전보다 늘어난 것만 세고, 줄어든 것은 괜찮다."""
    for before, seen, expected in [([thing("remote")], [], "CLEAN"),
                                   ([thing("remote")], [thing("remote", 600, 600)], "CLEAN"),
                                   ([], [thing("remote")], "LEFT_ITEMS")]:
        w = RoomWatcher(1)
        w.update(before, now=0)
        for t in range(1, 6):
            w.update([person()], now=t)
        checks = [c for c in (w.update(seen, now=6 + i)[1] for i in range(EMPTY_CHECK_SEC + 5)) if c]
        assert [c["status"] for c in checks] == [expected]
        if expected == "LEFT_ITEMS":
            assert checks[0]["leftItems"] == {"remote": 1}


def test_room_items_setting_is_gone():
    assert not hasattr(gateway.load_config({"ROOM_ITEMS": "remote:1"}), "room_items")
    assert not hasattr(gateway.load_config({}), "room_profile")


def visit_then_checkout(w, after, checkout_at=None, t0=0):
    """기준(빈 방 4초) → 사람 5초 → 나감. checkout_at초에 서버가 퇴실을 알려 줌. 결과 목록을 돌려준다."""
    out = []
    for i in range(ENTRY_EMPTY_SEC + 1):
        w.update([], now=t0 + i)  # 깨끗한 방 기준 + 입실 직전 빈 방 후보
    t = t0 + ENTRY_EMPTY_SEC + 1
    for _ in range(5):
        w.update([person()], now=t)
        t += 1
    for i in range(200):
        if checkout_at is not None and i == checkout_at:
            w.request_check(77, t)
        c = w.update(after, now=t)[1]
        if c:
            out.append(c)
        t += 1
    return out


def test_checkout_mode_waits_for_server_not_30_seconds():
    """퇴실 모드: 다 같이 나가도(화장실) 서버가 퇴실이라 하기 전엔 확인하지 않는다."""
    w = RoomWatcher(1, on_checkout=True)
    assert visit_then_checkout(w, [thing("cup")]) == []  # 200초 동안 비어 있어도 확인하지 않음


def test_checkout_mode_checks_after_settle_and_tags_reservation():
    w = RoomWatcher(1, on_checkout=True)
    checks = visit_then_checkout(w, [thing("cup"), thing("cell phone", 600, 600)], checkout_at=50)
    result = checks
    assert len(result) == 1 and result[0]["reservationId"] == 77
    assert result[0]["trash"] == {"cup": 1} and result[0]["leftItems"] == {"cell phone": 1}


def test_checkout_mode_waits_until_room_is_empty():
    """퇴실 알림이 와도 사람(또는 PIR)이 있으면 비고 10초 뒤에 확인한다."""
    w = RoomWatcher(1, on_checkout=True)
    for t in range(4):
        w.update([], now=t)
    assert w.update([person()], now=4)[1] is None  # 입실: 직전 빈 방이 예약 기준
    w.request_check(5, 5)
    assert w.update([person()], now=5)[1] is None
    assert all(w.update([], now=6 + i, pir=1)[1] is None for i in range(20))  # PIR 있음
    got = [w.update([], now=30 + i)[1] for i in range(15)]
    assert [g["reservationId"] for g in got if g] == [5]


def test_checkout_pending_expires_after_10_minutes(capsys):
    w = RoomWatcher(1, on_checkout=True)
    w.update([], now=0)
    w.request_check(5, 1)
    for t in range(1, 700, 10):
        w.update([person()], now=t)  # 다음 예약 사람이 계속 있음
    assert w.pending is None and "건너뜀" in capsys.readouterr().out


# ---- 예약 기준 (Q-22 B안: 사람이 처음 보이기 직전 빈 방과 비교) ----

class Room:
    """퇴실 모드 RoomWatcher를 1초씩 돌리는 도우미. 결과(check)만 모은다."""

    def __init__(self, w, t=0):
        self.w, self.t, self.out = w, t, []

    def run(self, dets, sec=1, pir=None):
        for _ in range(sec):
            c = self.w.update(dets, now=self.t, pir=pir)[1]
            if c and c["status"] != "BASELINE_SAVED":
                self.out.append(c)
            self.t += 1
        return self

    def checkout(self, rid):
        self.w.request_check(rid, self.t)
        return self


def test_next_team_is_not_blamed_for_what_the_last_team_left():
    """앞 팀이 컵을 두고 감 → 앞 팀 결과에 컵. 다음 팀은 입실 직전 빈 방(컵 있음)이 기준이라 깨끗."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("cup")], SETTLE_SEC + 6)
    assert [(c["reservationId"], c["trash"]) for c in r.out] == [(1, {"cup": 1})]
    r.run([thing("cup")], 30).run([person(), thing("cup")], 5).checkout(2).run([thing("cup")], SETTLE_SEC + 6)
    assert [(c["reservationId"], c["status"]) for c in r.out[1:]] == [(2, "CLEAN")]


def test_break_in_the_middle_keeps_the_first_baseline():
    """화장실에 다 같이 다녀와도 기준은 처음 입실 직전 빈 방 그대로 (그 사이 둔 컵도 잡힘)."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 3).run([thing("cup")], 20).run([person(), thing("cup")], 3)
    r.checkout(7).run([thing("cup")], SETTLE_SEC + 6)
    assert [(c["reservationId"], c["trash"]) for c in r.out] == [(7, {"cup": 1})]


def test_no_empty_moment_means_no_result(capsys):
    """방이 3초도 안 비고 사람이 보이면 기준이 없다. 결과는 SKIPPED라 서버로 안 간다 (어질러짐 신고가 받음)."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 2).run([person()], 5).checkout(3).run([thing("cup")], SETTLE_SEC + 6)
    assert [c["status"] for c in r.out] == ["SKIPPED"] and "reservationId" not in r.out[0]
    assert "기준이 없어" in check_message(r.out[0])


def test_next_team_walks_in_before_the_check_skips_the_last_team(capsys):
    """퇴실 알림 뒤 방이 3초는 비었지만 10초 전에 다음 팀이 들어오면: 앞 예약은 건너뛰고, 그 빈 방이 다음 기준."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("cup")], 5)
    r.run([person(), thing("cup")], 5)
    assert r.out == [] and r.w.pending is None and "예약 1 확인 전에" in capsys.readouterr().out
    r.checkout(2).run([thing("cup")], SETTLE_SEC + 6)
    assert [(c["reservationId"], c["status"]) for c in r.out] == [(2, "CLEAN")]


def test_expired_check_drops_that_teams_baseline():
    """퇴실 뒤 10분 동안 방이 안 비면(연달아 예약) 앞 팀 기준을 버린다. 다음 팀은 기준 없음 → SKIPPED."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(1).run([person()], PENDING_MAX_SEC + 5)
    assert r.w.entry is None
    r.checkout(2).run([thing("cup")], SETTLE_SEC + 6)
    assert [c["status"] for c in r.out] == ["SKIPPED"]


def test_long_pir_before_anyone_is_seen_drops_the_candidate(capsys):
    """카메라엔 안 보이는데 PIR이 오래 켜져 있다가(그 사이 컵을 둠) 사람이 보이면 그 전 후보는 쓰지 않는다."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([thing("cup")], 30, pir=True).run([person(), thing("cup")], 3, pir=True)
    assert r.w.entry is None and "PIR이 오래" in capsys.readouterr().out
    r.checkout(1).run([thing("cup")], SETTLE_SEC + 6)
    assert [c["status"] for c in r.out] == ["SKIPPED"]  # 컵을 이 팀 탓으로 하지 않음


def test_pir_just_before_the_camera_is_a_normal_entry():
    """문 열고 들어오면 PIR이 카메라보다 1~2초 먼저 켜질 수 있다. 그건 보통 입실이라 기준을 잡는다."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([], 2, pir=True).run([person()], 3, pir=True)
    assert r.w.entry is not None


def test_pir_just_before_the_camera_is_a_normal_entry_with_person_wait(monkeypatch):
    """ENTRY_PERSON_SEC(10초)를 기다려도 PIR이 먼저 켜진 시간은 처음 사람이 보인 때까지로 잰다 (CodeRabbit #79)."""
    monkeypatch.setattr(room_camera, "ENTRY_PERSON_SEC", 10)
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([], 2, pir=True).run([person()], 12, pir=True)
    assert r.w.entry is not None


def test_candidate_is_retaken_when_room_is_empty_again_after_pir():
    """PIR만 켜졌다 꺼지고 다시 3초 비면 후보를 바로 새로 찍는다 (그 사이 둔 컵이 기준에 들어감)."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([thing("cup")], 30, pir=True).run([thing("cup")], 5).run([person(), thing("cup")], 3)
    assert r.w.entry["objects"] == {"cup": 1}


def test_entry_baseline_survives_restart_and_is_deleted_after_check(tmp_path):
    base = str(tmp_path / "room_baseline.json")
    r = Room(RoomWatcher(1, on_checkout=True, baseline_path=base))
    r.run([], 5).run([person()], 3)
    entry = tmp_path / "room_baseline_entry.json"
    assert json.loads(entry.read_text())["objects"] == {}
    r2 = Room(RoomWatcher(1, on_checkout=True, baseline_path=base), t=100)  # 젯슨을 껐다 켬
    r2.run([person()], 3).checkout(4).run([thing("cup")], SETTLE_SEC + 6)
    assert [(c["reservationId"], c["trash"]) for c in r2.out] == [(4, {"cup": 1})]
    assert not entry.exists()  # 보냈으면 지움


def test_entry_loaded_after_restart_is_replaced_at_next_entry(tmp_path, capsys):
    """11/12 #47: 다시 켜기 전 기준(가짜 노트북 포함)을 그대로 써서 두고 간 노트북을 놓쳤다 → 다음 입실 때 새로 잡는다."""
    base = str(tmp_path / "room_baseline.json")
    r = Room(RoomWatcher(1, on_checkout=True, baseline_path=base))
    r.run([thing("laptop")], 5).run([person(), thing("laptop")], 3)
    assert r.w.entry["objects"] == {"laptop": 1}
    r2 = Room(RoomWatcher(1, on_checkout=True, baseline_path=base), t=100)  # 젯슨을 껐다 켬
    assert r2.w.entry.get("loaded")
    r2.run([], 5).run([person()], 3)  # 빈 방(노트북 없음) 뒤 사람이 들어옴: QR이 없어도 새로 잡는다
    assert r2.w.entry["objects"] == {} and not r2.w.entry.get("loaded")
    assert "다시 켜기 전 기준 대신" in capsys.readouterr().out
    r2.run([person()], 2).run([], 5).run([person()], 3)  # 그 뒤 화장실은 처음 기준 그대로
    assert r2.w.entry["objects"] == {}


def test_qr_entry_uses_empty_room_held_from_a_person_seen_just_before(capsys):
    """QR이 처리되기 직전 사람이 먼저 잡혀 빈 방 후보를 써 버려도, 그 후보로 기준을 다시 잡는다."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([thing("cup")], 5).run([person(), thing("cup")], 3)  # 앞 사람이 잡은 기준 (컵 있음)
    r.run([], 5)  # 빈 방 후보 (컵 치움)
    r.run([person()], 1)  # 문 앞에서 먼저 잡힘: 화장실 규칙으로 후보를 안 씀 (들고만 있음)
    assert r.w.entry["objects"] == {"cup": 1} and r.w.held_snapshot is not None
    r.w.door_opened("CHECKIN", r.t)
    r.run([person()], 2)
    assert r.w.entry["objects"] == {}
    assert "입실 문이 열려 그 직전 빈 방으로" in capsys.readouterr().out


def test_held_empty_room_is_not_used_when_too_old():
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([thing("cup")], 5).run([person(), thing("cup")], 3).run([], 5).run([person()], 1)
    r.run([person()], room_camera.HELD_SNAPSHOT_SEC + 5)
    r.w.door_opened("CHECKIN", r.t)
    r.run([person()], 2)
    assert r.w.entry["objects"] == {"cup": 1}


@pytest.mark.parametrize("text", ["{broken", "null", "[]", '"x"', "1", '{"roomId": 2, "objects": {}}',
                                  '{"roomId": 1, "objects": {"cup": Infinity}}'])
def test_broken_entry_file_is_ignored(tmp_path, capsys, text):
    """깨졌거나 모양이 다른 파일이면 켤 때 멈추지 않고 버린다."""
    base = tmp_path / "room_baseline.json"
    (tmp_path / "room_baseline_entry.json").write_text(text)
    w = RoomWatcher(1, on_checkout=True, baseline_path=str(base))
    assert w.entry is None and "못 읽어서" in capsys.readouterr().out
    assert not (tmp_path / "room_baseline_entry.json").exists()


def test_practice_mode_does_not_keep_entry_baseline():
    w = RoomWatcher(1)
    for t in range(5):
        w.update([], now=t)
    w.update([person()], now=5)
    assert w.entry is None and w.snapshot is None


def test_tidy_body_matches_server_format():
    """10차: 쓰레기든 물건이든 남으면 LEFT_ITEMS, 물건마다 이름(모델 이름)과 확신도."""
    check = {"roomId": 1, "status": "LEFT_ITEMS", "trash": {"cup": 2}, "reservationId": 9, "phase": "FIRST",
             "leftItems": {"umbrella": 1}, "confidence": {"cup": [0.41, 0.9], "umbrella": [0.93]},
             "checkedAt": "2026-11-06T17:00:00+09:00"}
    body = tidy_body(check, "camera-1", event_id="e1")
    assert body == {"eventId": "e1", "reservationId": 9, "deviceId": "camera-1", "phase": "FIRST",
                    "result": "LEFT_ITEMS",
                    "items": [{"name": "umbrella", "confidence": 0.93}, {"name": "cup", "confidence": 0.9},
                              {"name": "cup", "confidence": 0.41}],
                    "observedAt": "2026-11-06T17:00:00+09:00"}
    only_book = tidy_body({**check, "trash": {}, "leftItems": {"book": 1}, "confidence": {}}, "camera-1")
    assert only_book["result"] == "LEFT_ITEMS"  # 예전엔 책만 남으면 CLEAN이라 경고가 안 걸렸다
    assert only_book["items"] == [{"name": "book", "confidence": DESK_DIFF_CONF}]  # 점수 없으면 경고 기준 아래
    clean = tidy_body({**check, "trash": {}, "leftItems": {}, "phase": "RECHECK"}, "camera-1")
    assert clean["result"] == "CLEAN" and clean["items"] == [] and clean["phase"] == "RECHECK"


def test_tidy_body_keeps_most_confident_20():
    check = {"trash": {"cup": 25}, "leftItems": {}, "reservationId": 1, "checkedAt": "t",
             "confidence": {"cup": [round(i / 100, 2) for i in range(25)]}}
    items = tidy_body(check, "camera-1")["items"]
    assert len(items) == 20 and items[0]["confidence"] == 0.24 and items[-1]["confidence"] == 0.05


def test_check_uses_lowest_scores_for_new_items():
    """컵이 기준보다 1개 늘면, 어느 게 새것인지 모르니 낮은 점수를 쓴다 (확신도를 부풀리지 않게)."""
    w = RoomWatcher(1)
    w.baseline = {"cup": 1}
    dets = [Detection("cup", 0.9, (0, 0, 9, 9)), Detection("cup", 0.45, (50, 0, 9, 9)),
            Detection("umbrella", 0.88, (90, 0, 9, 9))]
    c = w.check(dets, "t")
    assert c["confidence"] == {"cup": [0.45], "umbrella": [0.88]}


def test_left_items_are_checked_again_after_two_hours():
    """첫 확인에서 남은 물건 → 서버가 다시 확인하라고 하면 같은 기준과 비교. 그대로면 LEFT, 가져갔으면 CLEAN."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella")], SETTLE_SEC + 6)
    assert [(c["phase"], c["status"]) for c in r.out] == [("FIRST", "LEFT_ITEMS")]
    assert r.w.entry is None and r.w.recheck_base == {"reservationId": 1, "objects": {}}
    r.w.request_check(1, r.t, "RECHECK")
    r.run([thing("umbrella")], SETTLE_SEC + 6)
    assert [(c["reservationId"], c["phase"], c["leftItems"]) for c in r.out[1:]] == [(1, "RECHECK", {"umbrella": 1})]
    assert "3시간 뒤 다시 확인" in check_message(r.out[1]) and r.w.recheck_base is None


def test_recheck_clean_when_taken_back():
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(4).run([thing("cup")], SETTLE_SEC + 6)
    r.w.request_check(4, r.t, "RECHECK")
    r.run([], SETTLE_SEC + 6)
    assert [(c["phase"], c["status"]) for c in r.out] == [("FIRST", "NEEDS_CLEANING"), ("RECHECK", "CLEAN")]
    assert tidy_body(r.out[1], "camera-1")["result"] == "CLEAN"


def test_recheck_without_base_is_skipped():
    """첫 확인이 깨끗했거나 젯슨이 꺼졌다 켜지면 기준이 없다 → 보내지 않는다 (경고 없음)."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(2).run([], SETTLE_SEC + 6)
    assert r.out[0]["status"] == "CLEAN" and r.w.recheck_base is None
    r.w.request_check(2, r.t, "RECHECK")
    r.run([thing("cup")], SETTLE_SEC + 6)
    assert r.out[1]["status"] == "SKIPPED" and "reservationId" not in r.out[1]


def test_recheck_wait_keeps_current_entry(capsys):
    """다시 확인을 기다리는 동안 누가 방에 계속 있어도, 그 사람의 예약 기준은 지우거나 바꾸지 않는다."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella")], SETTLE_SEC + 6)
    r.run([thing("umbrella")], 5).run([person(), thing("umbrella")], 3)  # 다음 사람 입실: 새 기준
    entry = dict(r.w.entry)
    r.w.request_check(1, r.t, "RECHECK")
    r.run([person(), thing("umbrella")], PENDING_MAX_SEC + 5)  # 10분 넘게 안 빔
    assert r.w.recheck_pending is None and r.w.entry == entry and "다시 확인 시각 뒤 10분" in capsys.readouterr().out
    assert [c["phase"] for c in r.out] == ["FIRST"]


def test_recheck_does_not_replace_waiting_first_check():
    """퇴실 확인(FIRST)을 기다리는 중에 다시 확인이 와도 퇴실 확인을 덮지 않는다. 퇴실 확인이 먼저.

    (예약 1 뒤에 다른 팀이 들어왔으면 서버는 다시 확인을 주지 않으니, 1의 다시 확인은 기준 없이 건너뛴다)
    """
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella")], SETTLE_SEC + 6)
    r.run([thing("umbrella")], 5).run([person(), thing("umbrella")], 3)
    r.checkout(2)
    r.w.request_check(1, r.t, "RECHECK")
    r.run([thing("umbrella")], SETTLE_SEC + 6).run([thing("umbrella")], SETTLE_SEC + 6)
    assert [(c.get("reservationId"), c.get("phase"), c["status"]) for c in r.out] == [
        (1, "FIRST", "LEFT_ITEMS"), (2, "FIRST", "CLEAN"), (None, None, "SKIPPED")]


def test_someone_entering_after_checkout_cancels_recheck(capsys):
    """다시 확인 전에 누가 들어오면(워크인 등) 그 뒤 물건은 누구 것인지 몰라 앞 예약은 다시 확인하지 않는다."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella")], SETTLE_SEC + 6)
    assert r.w.recheck_base is not None
    r.run([thing("umbrella")], 5).run([person(), thing("umbrella")], 3)  # 누가 들어옴
    assert r.w.recheck_base is None and "다시 확인은 하지 않음" in capsys.readouterr().out
    r.run([thing("umbrella"), thing("laptop")], 5)  # 그 사람이 노트북 두고 나감
    r.w.request_check(1, r.t, "RECHECK")
    r.run([thing("umbrella"), thing("laptop")], SETTLE_SEC + 6)
    assert [(c.get("phase"), c["status"]) for c in r.out] == [("FIRST", "LEFT_ITEMS"), (None, "SKIPPED")]


def test_long_pir_entry_also_cancels_recheck(capsys):
    """PIR이 오래 켜졌다가 사람이 보여 후보를 버리는 길에서도 앞 예약 다시 확인은 취소한다."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella")], SETTLE_SEC + 6)
    assert r.w.recheck_base is not None
    r.run([thing("umbrella")], 5).run([thing("umbrella")], 30, pir=True)
    r.run([person(), thing("umbrella")], 3, pir=True)
    out = capsys.readouterr().out
    assert "PIR이 오래" in out and "다시 확인은 하지 않음" in out and r.w.recheck_base is None


def test_postpone_recheck_keeps_base():
    w = RoomWatcher(1, on_checkout=True)
    w.recheck_base = {"reservationId": 1, "objects": {}}
    w.request_check(1, 0, "RECHECK")
    w.postpone_recheck(2)
    assert w.recheck_pending == (1, 0)
    w.postpone_recheck(1)
    assert w.recheck_pending is None and w.recheck_base is not None


def test_cancel_recheck_drops_only_that_reservation():
    w = RoomWatcher(1, on_checkout=True)
    w.request_check(1, 0, "RECHECK")
    w.cancel_recheck(2)
    assert w.recheck_pending == (1, 0)
    w.request_check(3, 0)
    w.cancel_recheck(1)
    assert w.recheck_pending is None and w.pending == (3, 0, "FIRST")


def test_run_room_camera_sends_only_reservation_checks(monkeypatch):
    sent = []

    class W(RoomWatcher):
        n = 0

        def update(self, dets, now, pir=None, now_iso=None, detail=None, photo=None):
            W.n += 1
            if W.n == 1:
                return None, {"roomId": 1, "status": "BASELINE_SAVED", "objects": {}, "checkedAt": "t"}
            return None, {"roomId": 1, "status": "CLEAN", "trash": {}, "leftItems": {}, "checkedAt": "t",
                          "reservationId": 3}

    with pytest.raises(StopIteration):
        run_room_camera(W(1), FakeCam(4), FakeDetector(), lambda e: None, log_path=os.devnull,
                        sleep=lambda s: None, send_check=sent.append)
    assert [b["reservationId"] for b in sent] == [3] and sent[0]["result"] == "CLEAN"


def test_check_only_once_per_visit_and_off_without_model():
    w = RoomWatcher(1)
    check = run_visit(w, [thing("cup")])
    assert check["status"] == "NEEDS_CLEANING"
    _, again = w.update([thing("cup")], now=10_000)
    assert again is None  # 다시 사람이 왔다 가야 확인한다
    assert run_visit(RoomWatcher(1, check_objects=False), [thing("cup")]) is None


# ---- 카메라 루프 ----

class FakeCam:
    def __init__(self, n):
        self.n = n

    def read(self):
        if self.n == 0:
            raise StopIteration
        self.n -= 1
        return (self.n % 2 == 0), object()  # 한 번씩 읽기 실패도 섞음


class FakeDetector:
    finds_objects = True

    def detect(self, frame):
        return [person()]


def test_run_room_camera_pushes_and_logs(tmp_path):
    pushed = []
    clock = iter(range(1000))
    with pytest.raises(StopIteration):
        run_room_camera(RoomWatcher(2), FakeCam(4), FakeDetector(), pushed.append, pir_now=lambda: 0,
                        log_path=tmp_path / "log.jsonl", clock=lambda: next(clock), sleep=lambda s: None)
    assert pushed and pushed[0]["roomId"] == 2 and pushed[0]["sources"]["people"] == 1


def test_run_room_camera_writes_check_log(tmp_path, monkeypatch):
    class OneCheck(RoomWatcher):
        def update(self, dets, now, pir=None, now_iso=None, detail=None, photo=None):
            return None, {"roomId": 1, "status": "CLEAN", "trash": {}, "leftItems": {}, "checkedAt": "t"}

    log = tmp_path / "log.jsonl"
    with pytest.raises(StopIteration):
        run_room_camera(OneCheck(1), FakeCam(1), FakeDetector(), lambda e: None, log_path=log,
                        sleep=lambda s: None)
    assert json.loads(log.read_text())["status"] == "CLEAN"


# ---- 게이트웨이 연결 ----

def test_load_config_room_camera(monkeypatch):
    monkeypatch.setattr(gateway, "find_port", lambda: None)
    c = gateway.load_config({"ROOM_CAMERA": "1", "ROOM_CAMERA_ROOM": "2", "YOLO_MODEL": "m.onnx"})
    assert (c.room_camera, c.room_camera_room, c.yolo_model) == ("1", 2, "m.onnx")
    c = gateway.load_config({})
    assert (c.room_camera, c.room_camera_room, c.yolo_model) == (None, 1, None)


def test_uno_occupancy_is_not_sent_when_camera_owns_room(capsys):
    class Sender:
        def __init__(self):
            self.bodies = []

        def push(self, b):
            self.bodies.append(b)

    line = json.dumps({"eventId": "1-1-1", "roomId": 1, "sensorType": "occupancy", "pir": 1, "light": 500})
    sender = Sender()
    gateway.CAMERA_ROOMS[1] = gateway.time.monotonic()
    gateway.handle_line(line, object(), sender)
    assert sender.bodies == [] and gateway.fresh_pir(1) == 1
    assert "카메라 이벤트에 합쳐" in capsys.readouterr().out
    gateway.CAMERA_ROOMS.clear()
    gateway.handle_line(line, object(), sender)
    assert len(sender.bodies) == 1  # 카메라가 없으면 원래대로 보냄


def test_camera_push_targets(capsys):
    body = {"kind": "OCCUPANCY"}
    got = []

    class Sender:
        def push(self, b):
            got.append(b)

    gateway.camera_push(gateway.Config(), Sender())(body)
    assert got == [body]
    gateway.camera_push(gateway.Config(dry_run=True), None)(body)
    gateway.camera_push(gateway.Config(), None)(body)
    out = capsys.readouterr().out
    assert "[DRY_RUN] POST /api/sensor-events" in out and "SEND_SENSORS=1로 켜기" in out


def test_start_room_camera(monkeypatch):
    called = {}

    class Det:
        finds_objects = False

    monkeypatch.setattr(room_camera, "make_detector", lambda path, desk=None, floor=None, grid=2, rotate=False: Det())
    monkeypatch.setattr(room_camera, "open_camera", lambda dev: "cam")

    def fake_run(watcher, cam, detector, push, pir_now, on_frame=None, preview=None, send_check=None,
                 send_photo=None):
        gateway.LAST_PIR[3] = (1, gateway.time.monotonic())
        on_frame()
        called.update(room=watcher.room_id, cam=cam, check=watcher.check_objects, pir=pir_now(),
                      checkout=watcher.on_checkout, send=send_check)

    monkeypatch.setattr(room_camera, "run_room_camera", fake_run)
    gateway.start_room_camera(gateway.Config(room_camera="1", room_camera_room=3), None).join(timeout=1)
    assert called == {"room": 3, "cam": "cam", "check": False, "pir": 1, "checkout": False, "send": None}
    assert gateway.camera_alive(3)


def test_start_room_camera_uses_checkout_mode_when_sending(monkeypatch):
    """서버로 보내는 중(sensors 있음)이면 퇴실 모드 + 예약 상태 묻기 + 결과 전송을 켠다."""
    called, polled = {}, []

    class Det:
        finds_objects = True

    monkeypatch.setattr(room_camera, "make_detector", lambda path, desk=None, floor=None, grid=2, rotate=False: Det())
    monkeypatch.setattr(room_camera, "open_camera", lambda dev: "cam")
    monkeypatch.setattr(gateway.SensorSender, "start", lambda self: self)
    monkeypatch.setattr(gateway.CheckoutPoller, "start", lambda self: polled.append(self.url) or self)

    def fake_run(watcher, cam, detector, push, pir_now, on_frame=None, preview=None, send_check=None,
                 send_photo=None):
        called.update(checkout=watcher.on_checkout, send=send_check is not None)

    monkeypatch.setattr(room_camera, "run_room_camera", fake_run)
    cfg = gateway.Config(room_camera="1", room_camera_room=2, server="https://x.example", device_token="t")
    gateway.start_room_camera(cfg, object()).join(timeout=1)
    assert called == {"checkout": True, "send": True}
    assert polled == ["https://x.example/api/rooms/2/current"]


def test_main_starts_room_camera(monkeypatch):
    from test_gateway import FakeSerial

    monkeypatch.setattr(gateway.time, "sleep", lambda s: None)
    monkeypatch.setattr(gateway.serial, "Serial", lambda *a, **k: FakeSerial([]))
    started = []
    monkeypatch.setattr(gateway, "start_room_camera", lambda config, sensors: started.append(config.room_camera))
    with pytest.raises(StopIteration):
        gateway.main(gateway.Config(port="/dev/fake", dry_run=True, room_camera="1"))
    assert started == ["1"]


def test_run_room_camera_keeps_going_after_error(tmp_path):
    class Flaky(FakeDetector):
        calls = 0

        def detect(self, frame):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise RuntimeError("모델 오류")
            return super().detect(frame)

    pushed = []
    clock = iter(range(1000))
    with pytest.raises(StopIteration):
        run_room_camera(RoomWatcher(2), FakeCam(6), Flaky(), pushed.append, pir_now=lambda: 0,
                        log_path=tmp_path / "log.jsonl", clock=lambda: next(clock), sleep=lambda s: None)
    assert Flaky.calls >= 2 and pushed  # 첫 장 오류 뒤에도 계속 셈


def test_yolo_detector_uses_onnxruntime(monkeypatch):
    """젯슨 OpenCV 4.6은 YOLOv8을 못 읽어서, onnxruntime이 있으면 그걸로 돌린다."""
    import sys
    import types

    import numpy as np

    out = np.zeros((1, 84, 1), dtype=np.float32)
    out[0, :4, 0] = [320, 320, 100, 200]  # 가운데 사람 하나
    out[0, 4, 0] = 0.9

    class Session:
        def __init__(self, path, sess_options, providers):
            self.providers = providers
            seen["threads"] = sess_options.intra_op_num_threads

        def get_inputs(self):
            return [types.SimpleNamespace(name="images")]

        def run(self, names, feed):
            assert "images" in feed
            return [out]

    seen = {}
    ort = types.SimpleNamespace(get_available_providers=lambda: ["CPUExecutionProvider"], InferenceSession=Session,
                                SessionOptions=types.SimpleNamespace)
    cv2 = types.SimpleNamespace(dnn=types.SimpleNamespace(blobFromImage=lambda *a, **k: "blob"), __version__="4.6.0")
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "cv2", cv2)
    from room_camera import YoloDetector

    monkeypatch.delenv("YOLO_THREADS", raising=False)
    det = YoloDetector("m.onnx")
    found = det.detect(np.zeros((640, 640, 3)))
    assert [d.label for d in found] == ["person"]
    assert seen["threads"] == 2  # VLM에 코어를 남긴다


# ---- 이상 탐지 (쓰러짐 의심) ----

def lying(x=100, y=300):
    return Detection("person", 0.9, (x, y, 200, 80))  # 가로가 넓은 상자 = 누운 자세


def test_main_runs_cameras_without_uno(monkeypatch, capsys):
    """우노가 없어도 카메라를 켰으면 끄지 않고 카메라만 돌린다. QR 답은 화면에 보여 준다."""
    started = []

    def fake_qr(config, verifier, on_reply):
        on_reply(b"OK\n")
        on_reply(b"NO\n")

    monkeypatch.setattr(gateway, "start_qr", fake_qr)
    monkeypatch.setattr(gateway, "start_room_camera", lambda config, sensors: started.append("room"))

    def stop(s):
        raise StopIteration

    monkeypatch.setattr(gateway.time, "sleep", stop)
    with pytest.raises(StopIteration):
        gateway.main(gateway.Config(port=None, dry_run=True, qr_camera="0", room_camera="2"))
    out = capsys.readouterr().out
    assert started == ["room"] and "우노 없음" in out and "초록(열림)" in out and "빨강(거부)" in out


def test_main_without_uno_or_camera_stops():
    with pytest.raises(SystemExit):
        gateway.main(gateway.Config(port=None, dry_run=True))


def test_camera_alive_and_fresh_pir_expire():
    gateway.CAMERA_ROOMS[1] = 100.0
    gateway.LAST_PIR[1] = (1, 100.0)
    assert gateway.camera_alive(1, now=110) and gateway.fresh_pir(1, now=110) == 1
    assert not gateway.camera_alive(1, now=131)     # 카메라가 30초 넘게 못 읽으면 우노가 다시 보냄
    assert gateway.fresh_pir(1, now=131) is None    # 우노 PIR도 30초 넘으면 안 씀
    assert not gateway.camera_alive(2) and gateway.fresh_pir(2) is None


def test_dead_camera_lets_uno_send_again():
    got = []

    class Sender:
        def push(self, b):
            got.append(b)

    line = json.dumps({"eventId": "1-1-1", "roomId": 1, "sensorType": "occupancy", "pir": 1, "light": 500})
    gateway.CAMERA_ROOMS[1] = gateway.time.monotonic() - 60
    gateway.handle_line(line, object(), Sender())
    assert len(got) == 1


def test_run_room_camera_warns_on_read_failure_and_log_error(tmp_path, capsys):
    class Cam:
        frames = [(False, None), (False, None)] + [(True, "f")] * 7

        def read(self):
            if not self.frames:
                raise StopIteration
            return self.frames.pop(0)

    class Det:
        finds_objects = True
        calls = 0

        def detect(self, frame):
            Det.calls += 1
            return [Detection("person", 0.9, (0, 0, 50, 100))] if Det.calls == 1 else []

    seen = []
    clock = iter(range(0, 1000, 20))
    with pytest.raises(StopIteration):
        run_room_camera(RoomWatcher(1), Cam(), Det(), lambda e: None,
                        log_path=tmp_path,  # 폴더라서 쓰기 실패
                        clock=lambda: next(clock), sleep=lambda s: None,
                        on_frame=lambda: seen.append(1), warn_every=100)
    out = capsys.readouterr().out
    assert out.count("사진을 못 읽어요") == 1       # 매 장마다 찍지 않음
    assert len(seen) == 7
    assert "깨끗한 방 기준 저장 1번 방" in out and "기록 파일에 못 썼어요" in out  # 기록 실패해도 카메라는 계속


def test_pir_change_sends_right_away():
    w = RoomWatcher(1, check_objects=False)
    assert w.update([], 0, pir=0)[0]["occupied"] is False
    assert w.update([], 1, pir=0)[0] is None
    event = w.update([], 2, pir=1)[0]               # 사람 수는 0 그대로, PIR만 바뀜
    assert event is not None and event["occupied"] is True


def test_failed_detection_does_not_count_as_alive():
    class Broken:
        finds_objects = False

        def detect(self, frame):
            raise RuntimeError("모델 오류")

    seen = []
    with pytest.raises(StopIteration):
        run_room_camera(RoomWatcher(1), FakeCam(3), Broken(), lambda e: None,
                        clock=iter(range(100)).__next__, sleep=lambda s: None, on_frame=lambda: seen.append(1))
    assert seen == []


def test_run_room_camera_feeds_preview():
    got = []

    class P:
        def update(self, frame, dets, people, area=None, floor=None):
            got.append((people, area))

    with pytest.raises(StopIteration):
        run_room_camera(RoomWatcher(1), FakeCam(2), FakeDetector(), lambda e: None,
                        clock=iter(range(100)).__next__, sleep=lambda s: None, preview=P())
    assert got  # 읽은 장마다 화면 보기에 넘김


def test_preview_error_does_not_stop_counting():
    class Broken:
        def update(self, frame, dets, people, area=None, floor=None):
            raise RuntimeError("인코딩 실패")

    pushed, seen = [], []
    with pytest.raises(StopIteration):
        run_room_camera(RoomWatcher(1), FakeCam(2), FakeDetector(), pushed.append,
                        clock=iter(range(100)).__next__, sleep=lambda s: None, preview=Broken(),
                        on_frame=lambda: seen.append(1))
    assert pushed and seen  # 화면 보기가 망가져도 인원 이벤트와 살아 있음 표시는 계속


# ---- 퇴실 알기 (서버 예약 상태) ----

class FakeResp:
    def __init__(self, status, body=None):
        self.status_code = status
        self.body = body

    def json(self):
        return self.body


def test_checkout_poller_fires_only_when_last_ended_changes(capsys):
    answers = [FakeResp(200, {"lastEnded": {"reservationId": 4}}),   # 켜기 전에 끝난 예약: 기억만
               FakeResp(200, {"lastEnded": {"reservationId": 4}}),
               FakeResp(200, {"current": {"reservationId": 5}, "lastEnded": {"reservationId": 4}}),
               FakeResp(200, {"lastEnded": {"reservationId": 5}}),   # 5번 퇴실!
               FakeResp(200, {"lastEnded": None})]
    fired, seen = [], []

    def get(url, **kw):
        seen.append((url, kw["headers"]["Authorization"], kw["allow_redirects"]))
        return answers.pop(0)

    p = gateway.CheckoutPoller("https://x", "tok", 2, fired.append, get=get)
    for _ in range(5):
        p.poll_once()
    assert fired == [5]
    assert seen[0] == ("https://x/api/rooms/2/current", "Bearer tok", False)


def test_checkout_poller_survives_errors_and_warns_once(capsys):
    def boom(url, **kw):
        raise gateway.requests.ConnectionError("끊김")

    answers = iter([FakeResp(401), FakeResp(200, {"lastEnded": {"reservationId": 1}}),
                    FakeResp(200, {"lastEnded": {"reservationId": 2}})])
    fired = []
    p = gateway.CheckoutPoller("https://x", "t", 1, fired.append, get=boom)
    p.poll_once()
    p.poll_once()
    p.get = lambda url, **kw: next(answers)
    p.poll_once()  # 401
    p.poll_once()  # 처음 성공: 기억만
    p.poll_once()
    out = capsys.readouterr().out
    assert out.count("못 물어요") == 1 and "다시 됨" in out
    assert fired == [2]


def test_checkout_poller_cancels_recheck_when_server_removes_it():
    """다음 팀이 입실해 서버가 recheck를 빼면, 시각이 지나도 부르지 않고 기다리던 다시 확인은 취소한다."""
    body = {"lastEnded": {"reservationId": 5}, "recheck": {"reservationId": 5, "at": "2026-11-10T14:00:00+09:00"}}
    at = gateway.parse_recheck(body["recheck"])[1]
    clock = [at - 30]
    answers = [FakeResp(200, body), FakeResp(200, {"lastEnded": {"reservationId": 5}, "recheck": None})]
    fired, gone = [], []
    p = gateway.CheckoutPoller("https://x", "t", 1, lambda rid: None, get=lambda url, **kw: answers.pop(0),
                               on_recheck=fired.append, on_recheck_gone=gone.append, now=lambda: clock[0])
    p.poll_once()
    clock[0] = at + gateway.RECHECK_MARGIN_SEC + 1
    p.poll_once()
    assert fired == [] and gone == [5]


def test_checkout_poller_follows_moved_recheck_time():
    """같은 예약의 at이 늦춰지면 기다리던 요청만 빼고, 새 시각이 지나면 다시 부른다."""
    first = {"reservationId": 5, "at": "2026-11-10T14:00:00+09:00"}
    later = {"reservationId": 5, "at": "2026-11-10T15:00:00+09:00"}
    at1, at2 = gateway.parse_recheck(first)[1], gateway.parse_recheck(later)[1]
    clock = [at1 + gateway.RECHECK_MARGIN_SEC]
    answers = [FakeResp(200, {"lastEnded": {"reservationId": 5}, "recheck": first})] + \
        [FakeResp(200, {"lastEnded": {"reservationId": 5}, "recheck": later})] * 2
    fired, moved, gone = [], [], []
    p = gateway.CheckoutPoller("https://x", "t", 1, lambda rid: None, get=lambda url, **kw: answers.pop(0),
                               on_recheck=fired.append, on_recheck_gone=gone.append,
                               on_recheck_moved=moved.append, now=lambda: clock[0])
    p.poll_once()  # 옛 시각으로 부름
    p.poll_once()  # 시각이 늦춰짐 → 기다리던 요청만 뺌
    clock[0] = at2 + gateway.RECHECK_MARGIN_SEC
    p.poll_once()  # 새 시각 지남 → 다시 부름
    assert fired == [5, 5] and moved == [5] and gone == []


def test_checkout_poller_rechecks_once_after_time():
    """서버가 recheck를 내려 주면 그 시각이 지난 뒤 한 번만 부른다. 서버가 빼면(다음 예약 시작) 안 부른다."""
    body = {"lastEnded": {"reservationId": 5}, "recheck": {"reservationId": 5, "at": "2026-11-10T14:00:00+09:00"}}
    at = gateway.parse_recheck(body["recheck"])[1]
    clock = [at - 30]
    answers = [FakeResp(200, body)] * 4 + [FakeResp(200, {"lastEnded": None})]
    fired = []
    p = gateway.CheckoutPoller("https://x", "t", 1, lambda rid: None, get=lambda url, **kw: answers.pop(0),
                               on_recheck=fired.append, now=lambda: clock[0])
    p.poll_once()           # 아직 시각 전
    clock[0] = at + gateway.RECHECK_MARGIN_SEC - 1
    p.poll_once()           # 시각은 지났지만 여유(시계 차이) 안 → 아직
    clock[0] = at + gateway.RECHECK_MARGIN_SEC
    p.poll_once()           # 여유까지 지남 → 부름
    p.poll_once()           # 같은 예약은 한 번만
    p.poll_once()
    assert fired == [5]


@pytest.mark.parametrize("value", [None, "x", {"reservationId": "5", "at": "2026-11-10T14:00:00+09:00"},
                                   {"reservationId": 5, "at": "2026-11-10T14:00:00"}, {"reservationId": 5, "at": "어제"},
                                   {"reservationId": True, "at": "2026-11-10T14:00:00Z"}])
def test_parse_recheck_rejects_bad_values(value):
    assert gateway.parse_recheck(value) is None


def test_parse_recheck_reads_z_time():
    assert gateway.parse_recheck({"reservationId": 3, "at": "2026-11-10T05:00:00Z"}) == (
        3, gateway.parse_recheck({"reservationId": 3, "at": "2026-11-10T14:00:00+09:00"})[1])


def test_tidy_sender_drops_404_and_409():
    s = gateway.SensorSender("https://x", "t", path="/api/rooms/1/tidy-checks", drop=gateway.TIDY_DROP)
    assert s.url == "https://x/api/rooms/1/tidy-checks"
    assert 404 in s.drop and 409 in s.drop and 404 not in gateway.SENSOR_DROP


def test_baseline_survives_restart(tmp_path, capsys):
    path = str(tmp_path / "base.json")
    w = RoomWatcher(1, baseline_path=path)
    w.update([thing("remote")], now=0, now_iso="2026-11-06T17:00:00+09:00")
    with open(path) as f:
        assert json.load(f) == {"roomId": 1, "objects": {"remote": 1}, "tileGrid": 2, "savedAt": "2026-11-06T17:00:00+09:00"}

    again = RoomWatcher(1, baseline_path=path)  # 껐다 켬
    assert again.baseline == {"remote": 1}
    assert "저장된 깨끗한 방 기준 불러옴 1번 방: 물건 1개 (리모컨 1)" in capsys.readouterr().out
    _, check = again.update([thing("remote")], now=0)
    assert check is None  # 빈 방으로 켜도 기준을 다시 찍지 않는다
    assert run_visit(again, [thing("remote"), thing("cup", 400, 400)], start=100)["trash"] == {"cup": 1}


def test_clean_check_keeps_baseline_file(tmp_path):
    path = str(tmp_path / "base.json")
    w = RoomWatcher(1, baseline_path=path)
    w.update([thing("remote")], now=0)
    assert run_visit(w, [], start=100)["status"] == "CLEAN"  # 줄어든 건 기준에서 빼지 않는다
    with open(path) as f:
        assert json.load(f)["objects"] == {"remote": 1}


@pytest.mark.parametrize("content", ["{broken", '{"roomId": 2, "objects": {"cup": 1}}', '{"roomId": 1}',
                                     '{"roomId": 1, "objects": ["cup"]}'])
def test_bad_baseline_file_takes_new_one(tmp_path, capsys, content):
    path = tmp_path / "base.json"
    path.write_text(content)
    w = RoomWatcher(1, baseline_path=str(path))
    assert w.baseline is None and "새로 찍어요" in capsys.readouterr().out
    w.update([thing("remote")], now=0)
    assert json.loads(path.read_text())["objects"] == {"remote": 1}


def test_saved_files_from_another_tile_grid_are_not_used(tmp_path, capsys):
    """TILE_GRID를 바꾸고 다시 켜면 다른 조각 수로 센 기준·예약 기준은 버린다 (CodeRabbit #78). 옛 파일은 기본(2)으로 센 것."""
    base, entry = tmp_path / "base.json", tmp_path / "base_entry.json"
    base.write_text('{"roomId": 1, "objects": {"cup": 1}}')
    entry.write_text('{"roomId": 1, "objects": {"cup": 1}}')
    w = RoomWatcher(1, baseline_path=str(base), on_checkout=True)
    assert w.baseline == {"cup": 1} and w.entry["objects"] == {"cup": 1}  # 옛 파일 + 기본 2: 그대로 씀
    w = RoomWatcher(1, baseline_path=str(base), on_checkout=True, tile_grid=3)
    out = capsys.readouterr().out
    assert w.baseline is None and w.entry is None and "다른 조각 수" in out
    w.update([thing("remote")], now=0)
    assert json.loads(base.read_text())["tileGrid"] == 3


def test_baseline_write_failure_keeps_running(tmp_path, capsys):
    w = RoomWatcher(1, baseline_path=str(tmp_path / "no-dir" / "base.json"))
    _, note = w.update([thing("remote")], now=0)
    assert note["status"] == "BASELINE_SAVED" and w.baseline == {"remote": 1}
    assert "기준 파일을 못 썼어요" in capsys.readouterr().out


def test_no_baseline_path_keeps_memory_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    RoomWatcher(1).update([thing("remote")], now=0)
    assert list(tmp_path.iterdir()) == []


# ---- 책상 확대 (DESK_AREA) ----

def test_desk_box_turns_ratio_into_pixels():
    assert desk_box(1920, 1080, (0.25, 0.2, 0.75, 0.8)) == (480, 216, 960, 648)


def test_detect_desk_moves_boxes_back_to_screen():
    frame = np.zeros((1000, 2000, 3), dtype=np.uint8)
    shapes = []

    def detect(img):
        shapes.append(img.shape[:2])
        return [Detection("cell phone", 0.6, (10, 20, 30, 15))] if len(shapes) == 1 else []

    found = detect_desk(detect, frame, (0.25, 0.2, 0.75, 0.8))
    assert shapes[0] == (600, 1000)  # 책상만 잘라서 본다 (+ 책상 4조각)
    assert len(shapes) == 5
    assert [(d.label, d.box) for d in found] == [("cell phone", (510, 220, 30, 15))]


def test_merge_counts_same_object_once():
    whole = [thing("cup", 100, 100)]
    desk = [Detection("cup", 0.9, (105, 105, 30, 30)), Detection("cell phone", 0.5, (400, 400, 20, 10))]
    assert sorted(d.label for d in merge(whole, desk)) == ["cell phone", "cup"]


def test_yolo_detailed_adds_desk_only_when_set():
    class Y(room_camera.YoloDetector):
        def __init__(self, desk_area, floor_area=None):
            self.desk_area = desk_area
            self.floor_area = floor_area
            self.calls = 0

        def detect(self, frame):
            self.calls += 1
            return []

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    plain, desk = Y(None), Y((0.2, 0.2, 0.8, 0.8))
    plain.detect_detailed(frame)
    desk.detect_detailed(frame)
    assert plain.calls == 5 and desk.calls == 10  # 전체+4조각, 책상+책상 4조각
    both = Y((0.2, 0.2, 0.8, 0.6), (0.0, 0.6, 1.0, 1.0))
    both.detect_detailed(frame)
    assert both.calls == 15  # 바닥(FLOOR_AREA)도 바닥+바닥 4조각


def test_tiny_area_skips_empty_tiles():
    seen = []

    def detect(img):
        assert img.shape[0] > 0 and img.shape[1] > 0  # 빈 사진은 모델에 넣지 않음
        seen.append(img.shape[:2])
        return []

    detect_tiled = room_camera.detect_tiled
    assert detect_tiled(detect, np.zeros((1, 1, 3), dtype=np.uint8)) == []
    assert seen == [(1, 1)]  # 전체 한 장만 보고 조각은 건너뜀


def test_preview_gets_desk_area_in_pixels():
    got = []

    class P:
        def update(self, frame, dets, people, area=None, floor=None):
            got.append((area, floor))

    class D(FakeDetector):
        desk_area = (0.5, 0.5, 1.0, 1.0)
        floor_area = (0.0, 0.5, 0.5, 1.0)

    class Cam:
        frames = [np.zeros((100, 200, 3), dtype=np.uint8)]

        def read(self):
            if not self.frames:
                raise StopIteration
            return True, self.frames.pop()

    with pytest.raises(StopIteration):
        run_room_camera(RoomWatcher(1), Cam(), D(), lambda e: None,
                        clock=iter(range(100)).__next__, sleep=lambda s: None, preview=P())
    assert got == [((100, 50, 100, 50), (0, 50, 100, 50))]


def test_camera_event_carries_uno_light():
    """카메라가 켜져 있어도 우노 조도가 카메라 재실 이벤트 sources.light로 간다."""
    sent, got = [], []

    class Sender:
        def push(self, b):
            sent.append(b)

    gateway.CAMERA_ROOMS[1] = gateway.time.monotonic()
    line = json.dumps({"eventId": "1-1-1", "roomId": 1, "sensorType": "occupancy", "pir": 0, "light": 321})
    gateway.handle_line(line, object(), Sender())
    assert sent == []  # 우노는 따로 안 보내고
    push = gateway.with_light(got.append, 1)
    push({"kind": "OCCUPANCY", "sources": {"camera": True, "people": 1}})
    push({"kind": "OTHER"})
    assert got[0]["sources"] == {"camera": True, "people": 1, "light": 321}
    assert got[1] == {"kind": "OTHER"}


def test_light_dropped_when_uno_stale():
    got = []
    gateway.LAST_LIGHT[1] = (500, gateway.time.monotonic() - 60)  # 우노가 30초 넘게 조용함
    gateway.with_light(got.append, 1)({"kind": "OCCUPANCY", "sources": {"camera": True}})
    assert got[0]["sources"] == {"camera": True}
    assert gateway.fresh_light(2) is None


# ---- 정리 확인 사진 (TIDY_PHOTOS, docs Q-27) ----

FRAME = np.full((720, 1280, 3), 120, np.uint8)


class PhotoRoom(Room):
    """지금 화면(photo)도 넣어 주는 Room."""

    def run(self, dets, sec=1, pir=None):
        for _ in range(sec):
            c = self.w.update(dets, now=self.t, pir=pir, photo=lambda: FRAME)[1]
            if c and c["status"] != "BASELINE_SAVED":
                self.out.append(c)
            self.t += 1
        return self


def test_entry_loaded_after_restart_still_asks_vlm_with_saved_photo(tmp_path):
    """다시 켜서 메모리의 VLM 사진이 없어도, 저장된 입실 전 사진으로 VLM에게 묻는다 (11/12 #47)."""
    import vlm_check as vc
    base = str(tmp_path / "room_baseline.json")
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, baseline_path=base, photos=True))
    r.run([], 5).run([person()], 3)
    vlm = vc.VlmCheck("http://127.0.0.1:1", send=lambda url, body: ("YES", 0.9))
    r2 = PhotoRoom(RoomWatcher(1, on_checkout=True, baseline_path=base, photos=True, vlm=vlm), t=100)
    assert r2.w.entry["jpg"] and not r2.w.entry.get("vlm")
    r2.run([person()], 3).checkout(5).run([thing("laptop")], SETTLE_SEC + 6)
    a, b = r2.out[0]["vlmPhotos"]
    assert a[:2] == b[:2] == b"\xff\xd8"


def is_jpeg(b):
    return isinstance(b, bytes) and b[:2] == b"\xff\xd8" and len(b) <= room_camera.PHOTO_MAX_BYTES


def test_tidy_photos_attach_entry_and_after_photos_to_first_check():
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella")], SETTLE_SEC + 6)
    photos = r.out[0]["photos"]
    assert list(photos) == ["FIRST", "ENTRY"] and all(is_jpeg(b) for b in photos.values())
    r.w.request_check(1, r.t, "RECHECK")
    r.run([thing("umbrella")], SETTLE_SEC + 6)
    assert list(r.out[1]["photos"]) == ["RECHECK"] and is_jpeg(r.out[1]["photos"]["RECHECK"])


def test_photo_logs_say_what_was_taken(capsys):
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=True))
    r.run([], 5).run([person()], 5)
    assert "입실 전 사진 찍음 (" in capsys.readouterr().out
    r.checkout(1).run([thing("umbrella")], SETTLE_SEC + 6)
    msg = room_camera.photo_message(r.out[0], r.out[0]["photos"])
    assert msg.startswith("정리 확인 사진 1번 방 예약 1: 입실 전 찍음 (") and "퇴실 뒤 찍음 (" in msg
    assert room_camera.photo_message({"roomId": 1, "reservationId": 2, "phase": "FIRST"}, {"ENTRY": b"x"}) == \
        "정리 확인 사진 1번 방 예약 2: 입실 전 찍음 (1KB), 퇴실 뒤 없음"
    assert "3시간 뒤 없음" in room_camera.photo_message({"roomId": 1, "reservationId": 2, "phase": "RECHECK"}, {})


def test_tidy_photos_off_by_default_and_skipped_without_photo():
    r = PhotoRoom(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("cup")], SETTLE_SEC + 6)
    assert "photos" not in r.out[0]
    r = Room(RoomWatcher(1, on_checkout=True, photos=True))  # 화면을 안 주면 (사진 없음) 결과만
    r.run([], 5).run([person()], 5).checkout(1).run([thing("cup")], SETTLE_SEC + 6)
    assert "photos" not in r.out[0] and r.out[0]["status"] == "NEEDS_CLEANING"


def test_tidy_photos_never_include_a_person():
    """자세히 찾기에서 사람이 보이면(가운데 값은 0명이어도) 그 장은 사진을 안 붙인다."""
    w = RoomWatcher(1, on_checkout=True, photos=True)
    r = PhotoRoom(w)
    r.run([], 5).run([person()], 5).checkout(1)
    c = None
    for t in range(r.t, r.t + SETTLE_SEC + 6):
        c = c or w.update([], now=t, photo=lambda: FRAME, detail=lambda: [person()])[1]
    assert c["phase"] == "FIRST" and list(c.get("photos", {})) == ["ENTRY"]
    assert w.room_photo(lambda: FRAME, [person()]) is None


def test_entry_photo_survives_restart_and_is_deleted_after_check(tmp_path):
    base = str(tmp_path / "room_baseline.json")
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, baseline_path=base, photos=True))
    r.run([], 5).run([person()], 3)
    jpg = tmp_path / "room_baseline_entry.jpg"
    saved = jpg.read_bytes()
    assert is_jpeg(saved)
    r2 = PhotoRoom(RoomWatcher(1, on_checkout=True, baseline_path=base, photos=True), t=100)  # 껐다 켬
    r2.run([person()], 3).checkout(4).run([], SETTLE_SEC + 6)
    assert r2.out[0]["photos"]["ENTRY"] == saved
    assert not jpg.exists() and not (tmp_path / "room_baseline_entry.json").exists()


def test_entry_photo_from_another_moment_is_not_used(tmp_path):
    """개수 파일의 지문과 사진이 다르면(사진만 바뀐 채 꺼짐) 입실 전 사진은 빼고 보낸다."""
    base = str(tmp_path / "room_baseline.json")
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, baseline_path=base, photos=True))
    r.run([], 5).run([person()], 3)
    (tmp_path / "room_baseline_entry.jpg").write_bytes(b"\xff\xd8other")
    w = RoomWatcher(1, on_checkout=True, baseline_path=base, photos=True)
    assert w.entry is not None and w.entry["jpg"] is None


def red_near(jpg, x, y, r=40):
    """사진의 (x, y) 둘레 r 픽셀 안에 빨간 픽셀이 있는지 (JPEG라 조금 번진 것도 빨강으로 본다)."""
    import cv2
    img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR).astype(int)
    part = img[max(0, y - r):y + r, max(0, x - r):x + r]
    r_, g, b_ = part[..., 2], part[..., 1], part[..., 0]
    return bool(((r_ > g + 60) & (r_ > b_ + 60)).any())


def test_draw_marks_circles_each_box_and_keeps_original():
    out = room_camera.draw_marks(FRAME, [(200, 200, 40, 40)])
    assert out is not FRAME and (FRAME == 120).all()  # 원본은 그대로 (VLM·책상 비교가 같은 화면을 씀)
    jpg = room_camera.photo_jpeg(out)
    assert red_near(jpg, 220, 220, r=60) and not red_near(jpg, 1000, 600)
    assert room_camera.draw_marks(FRAME, []) is FRAME
    assert room_camera.draw_marks(object(), [(0, 0, 1, 1)]) is not None  # 못 그려도 원래 것을 돌려줌


def test_draw_marks_keeps_big_or_edge_boxes_inside_the_photo():
    """화면 가장자리의 큰 상자도 타원이 화면 안에 보인다 (11/13 #57: 상자보다 크게 그려 가장자리 호만 보임)."""
    jpg = room_camera.photo_jpeg(room_camera.draw_marks(FRAME, [(900, 100, 600, 700)]))  # 오른쪽·아래가 화면 밖
    assert red_near(jpg, 900, 410, r=25)        # 타원 왼쪽 끝이 상자 왼쪽 근처에 보임
    assert red_near(jpg, 1090, 100, r=25)       # 위쪽 끝도 화면 안
    assert room_camera.draw_marks(FRAME, [(2000, 900, 50, 50)]) is not None  # 완전히 밖이면 건너뜀


def test_tidy_photos_circle_left_items_only_on_after_photos():
    """퇴실 뒤·3시간 뒤 사진에 남은 물건 자리를 빨간 동그라미로 (11/13 수연). 입실 전 사진·결과에는 안 넣는다."""
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella", x=600, y=300)], SETTLE_SEC + 6)
    photos = r.out[0]["photos"]
    assert red_near(photos["FIRST"], 620, 320, r=60) and not red_near(photos["ENTRY"], 620, 320, r=60)
    assert "marks" not in r.out[0]
    r.w.request_check(1, r.t, "RECHECK")
    r.run([thing("umbrella", x=600, y=300)], SETTLE_SEC + 6)
    assert red_near(r.out[1]["photos"]["RECHECK"], 620, 320, r=60)


def test_tidy_photos_circle_only_the_new_one_when_one_was_there_before():
    """입실 전에 우산 1개가 있었고 2개가 됐으면, 확신도와 같은 쪽(점수 낮은 것) 1개만 동그라미."""
    old = Detection("umbrella", 0.9, (100, 100, 40, 40))
    new = Detection("umbrella", 0.5, (900, 500, 40, 40))
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=True))
    r.run([old], 5).run([person()], 5).checkout(1).run([old, new], SETTLE_SEC + 6)
    jpg = r.out[0]["photos"]["FIRST"]
    assert red_near(jpg, 920, 520, r=60) and not red_near(jpg, 120, 120, r=30)


def test_tidy_photos_have_no_circle_when_clean():
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=True))
    r.run([], 5).run([person()], 5).checkout(1).run([], SETTLE_SEC + 6)
    assert r.out[0]["status"] == "CLEAN" and not red_near(r.out[0]["photos"]["FIRST"], 640, 360, r=360)


def test_photo_jpeg_shrinks_big_frames():
    import cv2
    jpg = room_camera.photo_jpeg(np.random.randint(0, 255, (2160, 3840, 3), np.uint8))
    assert is_jpeg(jpg)
    h, w = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR).shape[:2]
    assert max(h, w) == room_camera.PHOTO_MAX_SIDE
    assert room_camera.photo_jpeg(object()) is None  # 못 만들면 None (결과는 그대로)


def test_run_room_camera_sends_photos_after_result_and_keeps_them_out_of_log(tmp_path, capsys):
    class PhotoCheck(RoomWatcher):
        def update(self, dets, now, pir=None, now_iso=None, detail=None, photo=None):
            assert photo is not None and photo() is not None  # TIDY_PHOTOS면 화면을 넘긴다
            return None, {"roomId": 1, "status": "CLEAN", "trash": {}, "leftItems": {}, "checkedAt": "t",
                          "reservationId": 7, "phase": "FIRST", "photos": {"FIRST": b"a", "ENTRY": b"b"}}

    order = []
    log = tmp_path / "log.jsonl"
    with pytest.raises(StopIteration):
        run_room_camera(PhotoCheck(1, photos=True), FakeCam(1), FakeDetector(), lambda e: None, log_path=log,
                        sleep=lambda s: None, send_check=lambda b: order.append(("check", b["reservationId"])),
                        send_photo=lambda b: order.append((b["phase"], b["reservationId"], b["deviceId"], b["jpg"])))
    assert order == [("check", 7), ("FIRST", 7, "camera-1", b"a"), ("ENTRY", 7, "camera-1", b"b")]
    assert "정리 확인 사진 1번 방 예약 7: 입실 전 찍음 (1KB), 퇴실 뒤 찍음 (1KB)" in capsys.readouterr().out
    assert "photos" not in json.loads(log.read_text())


def test_start_room_camera_turns_on_photo_sender(monkeypatch):
    called = {}

    class Det:
        finds_objects = True

    monkeypatch.setattr(room_camera, "make_detector", lambda path, desk=None, floor=None, grid=2, rotate=False: Det())
    monkeypatch.setattr(room_camera, "open_camera", lambda dev: "cam")
    monkeypatch.setattr(gateway.SensorSender, "start", lambda self: self)
    monkeypatch.setattr(gateway.CheckoutPoller, "start", lambda self: self)

    def fake_run(watcher, cam, detector, push, pir_now, on_frame=None, preview=None, send_check=None,
                 send_photo=None):
        called.update(photos=watcher.photos, send=send_photo is not None)

    monkeypatch.setattr(room_camera, "run_room_camera", fake_run)
    cfg = gateway.Config(room_camera="1", server="https://x.example", device_token="t", tidy_photos=True)
    gateway.start_room_camera(cfg, object()).join(timeout=1)
    assert called == {"photos": True, "send": True}
    gateway.start_room_camera(cfg, None).join(timeout=1)  # 연습 모드는 사진 안 찍음
    assert called == {"photos": False, "send": False}
    assert gateway.load_config({"TIDY_PHOTOS": "1"}).tidy_photos and not gateway.load_config({}).tidy_photos


# ---------- 찾으러 온 뒤 다시 찍기 (11/12, core retrieve-pass) ----------

def left_umbrella(retrieve_sec=600):
    """예약 1이 우산을 두고 퇴실 → 첫 확인 LEFT_ITEMS, 다시 확인 기준이 남은 방."""
    r = Room(RoomWatcher(1, on_checkout=True, retrieve_sec=retrieve_sec))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella")], SETTLE_SEC + 6)
    r.run([thing("umbrella")], 5)  # 빈 방 후보가 잡힘
    assert r.w.recheck_base == {"reservationId": 1, "objects": {}}
    return r


def test_retrieve_qr_entry_keeps_recheck(capsys):
    """찾으러 온 QR(RETRIEVE)로 들어오면 앞 예약 다시 확인을 취소하지 않고, 그 빈 방을 다음 예약 기준으로 쓰지 않는다."""
    # given
    r = left_umbrella()
    # when
    r.w.door_opened("RETRIEVE", r.t)
    r.run([person(), thing("umbrella")], 3)
    # then
    out = capsys.readouterr().out
    assert r.w.recheck_base is not None and r.w.retrieve == {"reservationId": 1, "at": r.t - 3}
    assert "다시 확인은 하지 않음" not in out and "물건 찾으러 들어옴" in out
    assert r.w.entry is None  # 우산이 찍힌 빈 방을 다음 팀 기준으로 쓰지 않음


def test_retrieve_does_not_recheck_before_minutes_pass():
    """QR 뒤 10분이 안 됐으면 방이 비어도 찍지 않는다."""
    r = left_umbrella()
    r.w.door_opened("RETRIEVE", r.t)
    r.run([person(), thing("umbrella")], 30).run([], 300)  # 우산 들고 나감, 아직 5분대
    assert [c["phase"] for c in r.out] == ["FIRST"] and r.w.recheck_pending is None


def test_retrieve_rechecks_empty_room_after_minutes_and_sends_clean():
    """10분 뒤 빈 방이면 RECHECK를 찍어 보낸다. 가져갔으면 CLEAN, 3시간 뒤 확인 기준은 없앤다."""
    # given
    r = left_umbrella()
    r.w.door_opened("RETRIEVE", r.t)
    r.run([person(), thing("umbrella")], 30).run([], 600)
    # when
    r.run([], SETTLE_SEC + 2)
    # then
    rechecks = [c for c in r.out if c.get("phase") == "RECHECK"]
    assert [(c["reservationId"], c["status"]) for c in rechecks] == [(1, "CLEAN")]
    assert tidy_body(rechecks[0], "camera-1")["phase"] == "RECHECK" and "afterRetrieve" not in tidy_body(rechecks[0], "camera-1")
    assert "찾으러 온 뒤 다시 확인" in check_message(rechecks[0])
    assert r.w.recheck_base is None and r.w.retrieve is None and r.w.retrieve_rid is None


def test_retrieve_recheck_still_left_keeps_three_hour_base():
    """찾으러 왔는데 그대로 남았으면 LEFT_ITEMS를 보내고, 3시간 뒤 확인 기준은 지금 규칙대로 남긴다."""
    r = left_umbrella(retrieve_sec=60)
    r.w.door_opened("RETRIEVE", r.t)
    r.run([person(), thing("umbrella")], 20).run([thing("umbrella")], 60 + SETTLE_SEC)
    rechecks = [c for c in r.out if c.get("phase") == "RECHECK"]
    assert [c["status"] for c in rechecks] == ["LEFT_ITEMS"]
    assert r.w.recheck_base == {"reservationId": 1, "objects": {}}
    r.w.request_check(1, r.t, "RECHECK")  # 3시간 뒤 core가 다시 부름
    r.run([thing("umbrella")], SETTLE_SEC + 2)
    assert [c["status"] for c in r.out if c.get("phase") == "RECHECK"] == ["LEFT_ITEMS", "LEFT_ITEMS"]


def test_next_team_qr_before_retrieve_recheck_cancels(capsys):
    """10분이 지나기 전에 다른 QR(다음 팀)로 들어오면 지금처럼 다시 확인을 취소한다."""
    r = left_umbrella()
    r.w.door_opened("RETRIEVE", r.t)
    r.run([person(), thing("umbrella")], 30).run([], 60)
    r.w.door_opened(None, r.t)  # 다음 팀 예약 QR (purpose 없음)
    r.run([person()], 3).run([], 700)
    assert r.w.recheck_base is None and r.w.retrieve is None
    assert [c["phase"] for c in r.out] == ["FIRST"] and "다른 QR로 들어와 취소" in capsys.readouterr().out


def test_retrieve_qr_without_base_does_nothing(capsys):
    """첫 확인이 깨끗했으면(기준 없음) 찾으러 온 QR이 와도 다시 찍지 않는다."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(2).run([], SETTLE_SEC + 6)
    r.w.door_opened("RETRIEVE", r.t)
    r.run([], 700)
    assert r.w.retrieve is None and [c["phase"] for c in r.out] == ["FIRST"]
    assert "기준이 없어 다시 찍지 않음" in capsys.readouterr().out


def test_retrieve_recheck_waits_until_room_is_empty():
    """찾으러 온 뒤 10분 넘게 방이 안 비어도 건너뛰지 않고, 빌 때 찍는다 (core #130은 따로 다시 부르지 않음)."""
    r = left_umbrella(retrieve_sec=60)
    r.w.door_opened("RETRIEVE", r.t)
    r.run([person(), thing("umbrella")], 60 + PENDING_MAX_SEC + 5)  # 20분쯤 머무름
    assert [c["phase"] for c in r.out] == ["FIRST"] and r.w.recheck_pending is not None
    r.run([], SETTLE_SEC + 6)  # 물건 챙겨 나감
    assert [(c["phase"], c["status"]) for c in r.out] == [("FIRST", "LEFT_ITEMS"), ("RECHECK", "CLEAN")]


def test_door_notifying_verifier_passes_purpose_to_room():
    """문이 열리면(OPENED) 그 방 카메라에 purpose를 전하고, 거부면 안 전한다. 답은 그대로 돌려준다."""
    seen = []

    class Inner:
        def __init__(self, res):
            self.res = res

        def verify(self, body):
            return self.res

    listeners = {1: lambda purpose, at: seen.append((purpose, at))}
    v = gateway.DoorNotifyingVerifier(Inner({"result": "OPENED", "purpose": "RETRIEVE"}), listeners, clock=lambda: 7)
    assert v.verify({"roomId": 1})["purpose"] == "RETRIEVE"
    v.verify({"roomId": 2})  # 다른 방은 안 전함
    gateway.DoorNotifyingVerifier(Inner({"result": "DENIED"}), listeners).verify({"roomId": 1})
    gateway.DoorNotifyingVerifier(Inner(None), listeners).verify({"roomId": 1})
    assert seen == [("RETRIEVE", 7)]


def test_retrieve_recheck_minutes_setting():
    assert gateway.load_config({"PORT": "x"}).retrieve_recheck_min == 10
    assert gateway.load_config({"PORT": "x", "RETRIEVE_RECHECK_MIN": "15"}).retrieve_recheck_min == 15


def test_entry_baseline_is_the_empty_room_just_before_checkin_door():
    """퇴실 뒤 치우러 잠깐 들어갔다 나와도(QR 없이), 실제 입실 문이 열린 직전 빈 방이 기준이 된다 (11/12 #39)."""
    # given: 예약 1이 우산을 두고 퇴실
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella")], SETTLE_SEC + 6)
    r.run([thing("umbrella")], 5).run([person(), thing("umbrella")], 10)  # 치우러 들어감 (QR 없음)
    assert r.w.entry["objects"] == {"umbrella": 1}
    r.run([], 5)  # 우산 치우고 나감
    # when: 예약 2가 QR로 입실
    r.w.door_opened(None, r.t)
    r.run([person()], 3)
    # then
    assert r.w.entry["objects"] == {}


def test_bathroom_door_open_keeps_first_entry_baseline():
    """입실 뒤 화장실 다녀와 문을 다시 열어도 기준은 처음 입실 직전 그대로 (그 사이 둔 컵을 놓치지 않게)."""
    r = Room(RoomWatcher(1, on_checkout=True))
    r.run([], 5)
    r.w.door_opened(None, r.t)
    r.run([person()], 5)
    first = dict(r.w.entry)
    r.run([thing("cup")], 5)  # 컵 두고 화장실
    r.w.door_opened(None, r.t)
    r.run([person(), thing("cup")], 3)
    assert r.w.entry == first


def test_three_hour_recheck_during_retrieve_wait_is_replaced():
    """찾으러 온 뒤 확인을 기다리는 중에 3시간 확인이 와도 N분 전에 찍지 않고, 찾으러 온 뒤 확인이 대신한다."""
    # given
    r = left_umbrella(retrieve_sec=120)
    r.w.door_opened("RETRIEVE", r.t)
    r.run([person(), thing("umbrella")], 10)
    # when: 3시간 확인이 먼저 옴, 방은 바로 빔
    r.w.request_check(1, r.t, "RECHECK")
    r.run([], 60)
    # then: 아직 안 찍음, 기준 그대로
    assert [c["phase"] for c in r.out] == ["FIRST"] and r.w.recheck_base is not None
    r.run([], 60 + SETTLE_SEC)
    rechecks = [c for c in r.out if c.get("phase") == "RECHECK"]
    assert len(rechecks) == 1 and rechecks[0].get("afterRetrieve") and rechecks[0]["status"] == "CLEAN"


def test_yolo_threads_default_leaves_cores_for_vlm():
    from room_camera import yolo_threads, YOLO_THREADS
    assert yolo_threads({}) == YOLO_THREADS == 2
    assert yolo_threads({"YOLO_THREADS": "4"}) == 4
    assert yolo_threads({"YOLO_THREADS": "0"}) == 0  # onnxruntime 기본
    assert yolo_threads({"YOLO_THREADS": "abc"}) == 2


def test_check_message_shows_yolo_score_per_item():
    """11/12 수연: 서버엔 안 보내도 물건마다 YOLO 점수를 화면에서 보고 싶음."""
    msg = check_message({"roomId": 1, "status": "LEFT_ITEMS", "leftItems": {"cell phone": 1, "handbag": 1},
                         "trash": {"unknown": 1}, "confidence": {"cell phone": [0.72], "handbag": [0.6], "unknown": [None]}})
    assert "휴대폰 72%" in msg and "손가방 60%" in msg and "점수 없음" in msg


# ---- VLM 위치 묻기 (VLM_LOCATE=1, 11/16 수연) ----

def locate_vlm(answer="YES", where='[{"bbox_2d": [450, 400, 550, 500], "label": "cup"}]', asked=None):
    import vlm_check as vc

    def send(url, body):
        prompt = body["messages"][0]["content"][-1]["text"]
        if prompt == vc.LOCATE_PROMPT:
            if asked is not None:
                asked.append(body)
            if isinstance(where, Exception):
                raise where
            return where
        return (answer, 0.9)
    return vc.VlmCheck("http://127.0.0.1:1", send=send, locate=True)


def vlm_only_check(vlm, photos=True):
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=photos, vlm=vlm))
    r.run([], 5).run([person()], 5).checkout(1).run([], SETTLE_SEC + 6)
    check = r.out[0]
    pair = check.pop("vlmPhotos")
    sent, photos = [], {}
    room_camera.ask_vlm_then_finish(r.w, check, pair, None, sent.append,
                                    lambda b: photos.update({b["phase"]: b["jpg"]}))
    check["photos"] = photos
    return check, sent


def test_vlm_locate_circles_where_vlm_says_when_no_marks(monkeypatch):
    """동그라미가 없는데 VLM이 "있음"이면 위치를 물어 퇴실 뒤 사진에만 그린다. 결과·확신도는 그대로."""
    monkeypatch.setattr(room_camera, "safe_log", lambda *a: None)
    asked = []
    check, sent = vlm_only_check(locate_vlm(asked=asked))
    assert len(asked) == 1 and asked[0]["max_tokens"] == 300
    assert red_near(check["photos"]["FIRST"], 640, 324, r=80)  # 450~550 × 1280 = 576~704, 400~500 × 720 = 288~360
    assert check["vlmMarks"] == 1 and "locate" not in check
    assert sent[0]["result"] == "LEFT_ITEMS" and [i["confidence"] for i in sent[0]["items"]] == [0.9]


def test_vlm_locate_sends_big_photos():
    import cv2
    asked = []
    vlm = locate_vlm(asked=asked)
    vlm.ask_locate(FRAME, FRAME)
    import base64
    imgs = [p["image_url"]["url"] for p in asked[0]["messages"][0]["content"] if p["type"] == "image_url"]
    shapes = [cv2.imdecode(np.frombuffer(base64.b64decode(u.split(",", 1)[1]), np.uint8), cv2.IMREAD_COLOR).shape[:2]
              for u in imgs]
    assert shapes == [(768, 1408), (768, 1408)]


@pytest.mark.parametrize("answer,where", [("NO", '[{"bbox_2d": [450, 400, 550, 500]}]'), ("YES", "모르겠어요"),
                                          ("YES", "[]"), ("YES", TimeoutError())])
def test_vlm_locate_no_circle_when_vlm_says_no_or_bad_answer(monkeypatch, answer, where):
    monkeypatch.setattr(room_camera, "safe_log", lambda *a: None)
    asked = []
    check, sent = vlm_only_check(locate_vlm(answer, where, asked))
    assert len(asked) == (0 if answer == "NO" else 1)
    assert not red_near(check["photos"]["FIRST"], 640, 360, r=360) and "vlmMarks" not in check
    assert len(sent) == 1  # 위치를 못 물어도 결과는 보낸다


def test_vlm_locate_off_by_default_and_needs_photos(monkeypatch):
    import vlm_check as vc
    monkeypatch.setattr(room_camera, "safe_log", lambda *a: None)
    asked = []
    vlm = locate_vlm(asked=asked)
    vlm.locate = False
    vlm_only_check(vlm)
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=False, vlm=locate_vlm(asked=asked)))
    r.run([], 5).run([person()], 5).checkout(1).run([], SETTLE_SEC + 6)
    assert asked == [] and "locate" not in r.out[0]
    assert vc.from_env({"VLM_URL": "http://127.0.0.1:1"}).locate is False
    assert gateway.load_config({"VLM_LOCATE": "1"}).vlm_locate is True


def test_vlm_locate_not_asked_when_yolo_already_circled(monkeypatch):
    monkeypatch.setattr(room_camera, "safe_log", lambda *a: None)
    asked = []
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=True, vlm=locate_vlm(asked=asked)))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella", x=600, y=300)], SETTLE_SEC + 6)
    assert "locate" not in r.out[0] and asked == []


# ---- 넓혀 다시 묻기 (VLM_MARKS=1/3, 11/16 수연: 채점 코드에만 있던 2단계를 게이트웨이에도) ----

def marks_vlm(mark="NO", whole="NO", marks="3", asked=None, locate=False, where="[]"):
    import vlm_check as vc

    def send(url, body):
        prompt = body["messages"][0]["content"][-1]["text"]
        if asked is not None:
            asked.append(prompt)
        if prompt == vc.MARK_PROMPT:
            if isinstance(mark, Exception):
                raise mark
            return (mark, 0.8 if mark == "YES" else 0.1)
        if prompt == vc.LOCATE_PROMPT:
            return where
        return (whole, 0.9 if whole == "YES" else 0.2)
    return vc.VlmCheck("http://127.0.0.1:1", send=send, marks=marks, locate=locate)


def umbrella_check(vlm, photos=True):
    import vlm_check as vc
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=photos, vlm=vlm))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella", x=600, y=300)], SETTLE_SEC + 6)
    check = r.out[0]
    pair = check.pop("vlmPhotos")
    sent, got = [], {}
    room_camera.ask_vlm_then_finish(r.w, check, pair, None, sent.append, lambda b: got.update({b["phase"]: b["jpg"]}))
    check["photos"] = got
    return check, sent


def test_vlm_marks_drops_circle_vlm_says_no_then_asks_whole_photo(monkeypatch):
    """동그라미 자리만 잘라 물어 "없음"이면 빼고(깨끗함), 그다음 사진 전체를 묻는다 (채점 judge와 같은 순서)."""
    import vlm_check as vc
    monkeypatch.setattr(room_camera, "safe_log", lambda *a: None)
    asked = []
    check, sent = umbrella_check(marks_vlm("NO", "NO", asked=asked))
    assert asked == [vc.MARK_PROMPT, vc.PROMPT]
    assert check["markStatus"] == "LEFT_ITEMS" and check["markCleared"] and check["status"] == "CLEAN"
    assert sent[0]["result"] == "CLEAN" and "markAsk" not in check
    assert not red_near(check["photos"]["FIRST"], 640, 360, r=360)  # 빠진 동그라미는 사진에서도 지움


def test_vlm_marks_keeps_circle_vlm_says_yes(monkeypatch):
    monkeypatch.setattr(room_camera, "safe_log", lambda *a: None)
    check, sent = umbrella_check(marks_vlm("YES", "NO"))
    assert check["status"] == "LEFT_ITEMS" and check["markVotes"][0]["new"] is True and not check.get("markCleared")
    assert sent[0]["result"] == "LEFT_ITEMS"


def test_vlm_marks_cleared_but_whole_photo_yes_follows_or_rule(monkeypatch):
    """동그라미는 다 빠졌어도 사진 전체 VLM이 "있음"이면 or 규칙대로 남음 (채점과 같음). 위치 묻기도 켜져 있으면 묻는다."""
    monkeypatch.setattr(room_camera, "safe_log", lambda *a: None)
    check, sent = umbrella_check(marks_vlm("NO", "YES", locate=True, where='[{"bbox_2d": [450, 400, 550, 500]}]'))
    assert check["markCleared"] and check["status"] == "NEEDS_CLEANING" and check["vlmMarks"] == 1
    assert red_near(check["photos"]["FIRST"], 640, 324, r=80)


def test_vlm_marks_error_keeps_first_stage_result(monkeypatch):
    import vlm_check as vc
    monkeypatch.setattr(room_camera, "safe_log", lambda *a: None)
    asked = []
    check, sent = umbrella_check(marks_vlm(TimeoutError(), "NO", asked=asked))
    assert "markVotes" not in check and check["status"] == "LEFT_ITEMS" and asked[-1] == vc.PROMPT
    assert len(sent) == 1


def test_vlm_marks_off_by_default_and_needs_photos(monkeypatch):
    import vlm_check as vc
    monkeypatch.setattr(room_camera, "safe_log", lambda *a: None)
    asked = []
    umbrella_check(marks_vlm(marks=False, asked=asked))
    assert vc.MARK_PROMPT not in asked
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=False, vlm=marks_vlm()))
    r.run([], 5).run([person()], 5).checkout(1).run([thing("umbrella", x=600, y=300)], SETTLE_SEC + 6)
    assert "markAsk" not in r.out[0]  # 입실 전 사진(TIDY_PHOTOS)이 없으면 자를 사진이 없다
    r = PhotoRoom(RoomWatcher(1, on_checkout=True, photos=False, vlm=marks_vlm()))
    r.run([], 5).run([person()], 5)
    r.w.entry["jpg"] = b"saved"  # TIDY_PHOTOS=1 때 저장한 입실 전 사진이 남아 있어도 (load_entry)
    r.checkout(1).run([thing("umbrella", x=600, y=300)], SETTLE_SEC + 6)
    assert "markAsk" not in r.out[0]
    assert gateway.load_config({}).vlm_marks == ""
    assert gateway.load_config({"VLM_MARKS": "3"}).vlm_marks == "3"
    assert gateway.load_config({"VLM_MARKS": "2"}).vlm_marks == ""  # 잘못 적으면 끔


def test_ask_marks_widens_to_touching_changes_when_3():
    """3이면 동그라미와 겹치는 달라진 곳까지 넓혀 자르고, 1이면 동그라미 자리만."""
    import types
    import cv2
    shown = []
    for marks in ("1", "3"):
        vlm = marks_vlm("YES", marks=marks)
        vlm.ask_mark = lambda b, a, box, out=shown: out.append(box) or (True, 1.0, 0.8)
        w = types.SimpleNamespace(vlm=vlm, room_id=1, photos=False)
        check = {"status": "LEFT_ITEMS", "trash": {}, "leftItems": {"umbrella": 1}, "confidence": {}}
        jpg = cv2.imencode(".jpg", FRAME)[1].tobytes()
        room_camera.ask_marks(w, check, jpg, FRAME, [(100, 100, 50, 50)], [(130, 130, 100, 100)])
    assert shown == [(100, 100, 50, 50), (100, 100, 130, 130)]


def test_setup_key_tells_vlm_marks_apart():
    import model_score
    on = gateway.load_config({"VLM_URL": "http://127.0.0.1:1", "VLM_MARKS": "3"})
    off = gateway.load_config({"VLM_URL": "http://127.0.0.1:1"})
    assert model_score.setup_key(on) != model_score.setup_key(off)
    assert model_score.setup_key(gateway.load_config({})) == model_score.setup_key(gateway.load_config({"VLM_MARKS": "3"}))


def test_rotate_back_maps_box_to_original_frame():
    """90도 돌린 사진(시계 방향)의 상자를 원래 방향으로 (YOLO_ROTATE, 11/16 수연: 누운 병)."""
    import numpy as np
    import cv2
    frame = np.zeros((100, 200, 3), np.uint8)
    frame[10:30, 50:120] = 255  # 원래 사진: x 50~120, y 10~30 (가로로 누운 물건)
    turned = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
    ys, xs = np.where(turned[:, :, 0] > 0)
    box = (xs.min(), ys.min(), xs.max() - xs.min() + 1, ys.max() - ys.min() + 1)
    assert room_camera.rotate_back(box, 100) == (50, 10, 70, 20)


def test_detect_rotated_drops_people_and_returns_original_boxes():
    import numpy as np
    frame = np.zeros((100, 200, 3), np.uint8)

    def detect(img):
        if img.shape[:2] == (200, 100):  # 돌린 사진 전체
            return [room_camera.Detection("bottle", 0.6, (70, 50, 20, 70)),
                    room_camera.Detection("person", 0.9, (0, 0, 50, 50))]
        return []

    found = room_camera.detect_rotated(detect, frame)
    assert [(d.label, d.box) for d in found] == [("bottle", (50, 10, 70, 20))]
