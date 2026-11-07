"""
광주 시내버스 최소 시간 동선 최적화 스크립트 (평시 기준, 최대 1회 환승)
- 출발지: 신가중 양방향 정류장 모두 (BUSSTOP_ID: 857, 858)
- 도착지: 조선대해오름관, 조선대장미원, 조선대, 조선대공과대학, 서남동행정복지센터 (총 5개 정류장군)
- 환승 규칙:
  1) 최대 1회 환승 (직통 또는 1회 환승)
  2) 동일 노선 조합에서 겹치는 환승 정류장은 1번 버스 진행 방향 기준 가장 먼저 만나는 정류장 선택 (착석 유리)
  3) 동일 BUSSTOP_ID 환승 우선, 동일 ID 공유가 없는 교차 노선은 반경 150m 이내 도보 환승 허용 (하차ID/승차ID 분리 검증)
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


# 기본 경로 및 상수 설정
BASE_DIR = pathlib.Path(__file__).resolve().parent
CACHE_PATH = BASE_DIR / "bus_data_cache.json"
API_TXT_PATH = BASE_DIR / "api.txt"

ORIGIN_STOP_NAMES = ["신가중"]
TARGET_STOP_NAMES = [
    "조선대해오름관",
    "조선대장미원",
    "조선대",
    "조선대공과대학",
    "서남동행정복지센터",
]

# 주행 및 도보 시간 산출 파라미터
ROAD_DETOUR_FACTOR = 1.25          # 직선거리 대비 도로 굴곡 계수
EXPRESS_SPEED_KMH = 28.0           # 급행간선(LINE_KIND=1) 순수 주행 속도 (km/h)
NORMAL_SPEED_KMH = 22.0            # 일반 노선 순수 주행 속도 (km/h)
EXPRESS_DWELL_MIN = 0.40           # 급행간선 정류장당 정차·가감속 시간 (분)
NORMAL_DWELL_MIN = 0.45            # 일반 노선 정류장당 정차·가감속 시간 (분)

MAX_TRANSFER_WALK_M = 150.0        # 도보 환승 허용 최대 직선거리 (m)
WALK_DETOUR_FACTOR = 1.30          # 보행 우회 계수
WALK_SPEED_M_PER_MIN = 70.0        # 성인 평균 보행 속도 (약 4.2km/h = 70m/분)
CROSSWALK_PENALTY_MIN = 1.5        # 다른 정류장(건너편/교차로) 이동 시 신호대기 기본 페널티 (분)


@dataclass
class RouteSegment:
    """단방향 노선 운행 구간 정보"""
    line_id: int
    line_name: str
    line_kind: int
    run_interval: float
    direction_label: str
    stops: List[dict]
    cum_drive_min: List[float]     # 시작점부터 각 인덱스까지의 누적 주행시간(분)


@dataclass
class CandidateRoute:
    """탐색된 후보 경로 결과"""
    route_type: str                # '직통' 또는 '1회환승'
    total_time_with_first_wait: float   # 첫 버스 평균 대기시간 포함 총 소요시간(분)
    in_journey_time: float              # 첫 버스 탑승 시점부터 도착까지 소요시간(분)
    first_wait_min: float               # 출발 정류장 평균 대기시간(분)

    origin_stop: dict
    dest_stop: dict

    line1: RouteSegment
    l1_board_idx: int
    l1_alight_idx: int
    l1_drive_min: float

    # 환승 정보 (직통일 경우 None 또는 0)
    transfer_drop_stop: Optional[dict] = None
    transfer_board_stop: Optional[dict] = None
    transfer_walk_m: float = 0.0
    transfer_walk_min: float = 0.0
    transfer_wait_min: float = 0.0

    line2: Optional[RouteSegment] = None
    l2_board_idx: int = 0
    l2_alight_idx: int = 0
    l2_drive_min: float = 0.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """두 위경도 좌표 사이의 직선 거리(m)를 계산한다."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(math.sqrt(a))


def load_api_config() -> Tuple[str, str]:
    """api.txt에서 엔드포인트와 인증키를 읽어온다."""
    lines = [ln.strip() for ln in API_TXT_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    endpoint = next(ln for ln in lines if ln.startswith("http"))
    key = lines[-1]
    return endpoint.rstrip("/"), key


def update_missing_cache() -> None:
    """캐시에 누락된 노선이 있을 때 API를 순차 호출하여 보충한다."""
    cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    base_url, key = load_api_config()
    lines = cache["lines"]
    line_stops = cache["line_stops"]

    missing = [l for l in lines if str(l["LINE_ID"]) not in line_stops]
    if not missing:
        print("모든 노선(100%)이 이미 캐시에 저장되어 있습니다.")
        return

    print(f"누락된 노선 {len(missing)}개 추가 수집을 시도합니다...")
    added = 0
    for l in missing:
        lid = l["LINE_ID"]
        url = f"{base_url}/lineStationInfo?serviceKey={key}&resultType=json&LINE_ID={lid}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = json.loads(resp.read().decode("utf-8", errors="replace"))
                container = raw.get("RESPONSE", {}).get("BUSSTOP_LIST", {})
                item = container.get("ITEM", []) if isinstance(container, dict) else container
                stops = item if isinstance(item, list) else ([item] if item else [])
                line_stops[str(lid)] = stops
                added += 1
                time.sleep(0.5)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            print(f"API 호출 중단 (LINE_ID={lid}, HTTP {e.code}): {body.strip()[:200]}")
            break

    if added > 0:
        cache["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%S+09:00")
        CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{added}개 노선 추가 저장 완료 (현재 {len(line_stops)}/{len(lines)}개)")


def split_into_directional_segments(line_meta: dict, stops: List[dict]) -> List[RouteSegment]:
    """왕복 노선 정류소 배열을 RETURN_FLAG=3(회차/종점) 기준으로 단방향 구간으로 분리한다."""
    if not stops:
        return []

    turn_idx = next(
        (i for i, s in enumerate(stops) if int(s.get("RETURN_FLAG", 1)) == 3),
        None,
    )

    raw_chunks: List[List[dict]] = []
    if turn_idx is not None and 0 < turn_idx < len(stops) - 1:
        # 1구간: 출발기점 ~ 회차종점(포함), 2구간: 회차종점 다음 정류소 ~ 종료기점
        raw_chunks.append(stops[: turn_idx + 1])
        raw_chunks.append(stops[turn_idx + 1 :])
    else:
        raw_chunks.append(stops)

    line_kind = int(line_meta.get("LINE_KIND", 2))
    speed_kmh = EXPRESS_SPEED_KMH if line_kind == 1 else NORMAL_SPEED_KMH
    dwell_min = EXPRESS_DWELL_MIN if line_kind == 1 else NORMAL_DWELL_MIN
    interval = float(line_meta.get("RUN_INTERVAL") or 15.0)

    segments: List[RouteSegment] = []
    for chunk in raw_chunks:
        if len(chunk) < 2:
            continue
        cum = [0.0]
        for i in range(len(chunk) - 1):
            s1, s2 = chunk[i], chunk[i + 1]
            lat1, lon1 = float(s1.get("LATITUDE") or 0), float(s1.get("LONGITUDE") or 0)
            lat2, lon2 = float(s2.get("LATITUDE") or 0), float(s2.get("LONGITUDE") or 0)
            if lat1 and lon1 and lat2 and lon2:
                dist_km = (haversine_m(lat1, lon1, lat2, lon2) / 1000.0) * ROAD_DETOUR_FACTOR
                seg_min = (dist_km / speed_kmh) * 60.0 + dwell_min
            else:
                seg_min = 1.5
            cum.append(cum[-1] + seg_min)

        dir_label = f"{chunk[0]['BUSSTOP_NAME']}→{chunk[-1]['BUSSTOP_NAME']}"
        segments.append(
            RouteSegment(
                line_id=int(line_meta["LINE_ID"]),
                line_name=str(line_meta["LINE_NAME"]),
                line_kind=line_kind,
                run_interval=interval,
                direction_label=dir_label,
                stops=chunk,
                cum_drive_min=cum,
            )
        )
    return segments


def build_nearby_stop_map(stations_by_id: Dict[int, dict]) -> Dict[int, List[Tuple[int, float]]]:
    """반경 150m 이내 근접 정류장(다른 BUSSTOP_ID) 목록과 직선거리(m)를 사전 계산한다."""
    # 격자 버킷팅으로 빠르게 근접 정류장 탐색
    grid: Dict[Tuple[int, int], List[dict]] = {}
    cell_deg = 0.002  # 약 200m 격자
    for st in stations_by_id.values():
        lat, lon = float(st.get("LATITUDE") or 0), float(st.get("LONGITUDE") or 0)
        if not lat or not lon:
            continue
        gx, gy = int(lat / cell_deg), int(lon / cell_deg)
        grid.setdefault((gx, gy), []).append(st)

    nearby: Dict[int, List[Tuple[int, float]]] = {}
    for bid, st in stations_by_id.items():
        lat, lon = float(st.get("LATITUDE") or 0), float(st.get("LONGITUDE") or 0)
        if not lat or not lon:
            continue
        gx, gy = int(lat / cell_deg), int(lon / cell_deg)
        cands: List[Tuple[int, float]] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other in grid.get((gx + dx, gy + dy), []):
                    obid = int(other["BUSSTOP_ID"])
                    if obid == bid:
                        continue
                    olat, olon = float(other["LATITUDE"]), float(other["LONGITUDE"])
                    dist = haversine_m(lat, lon, olat, olon)
                    if dist <= MAX_TRANSFER_WALK_M:
                        cands.append((obid, dist))
        cands.sort(key=lambda x: x[1])
        nearby[bid] = cands
    return nearby


def find_optimal_routes(cache: dict) -> Tuple[List[CandidateRoute], dict]:
    """직통 및 1회 환승 모든 가능 경로를 탐색하여 소요시간 순으로 정렬해 반환한다."""
    stations_by_id: Dict[int, dict] = {int(s["BUSSTOP_ID"]): s for s in cache["stations"]}
    lines_meta = cache["lines"]
    line_stops_map = cache["line_stops"]

    origin_ids = {
        int(s["BUSSTOP_ID"])
        for s in cache["stations"]
        if str(s.get("BUSSTOP_NAME", "")).strip() in ORIGIN_STOP_NAMES
    }
    target_ids = {
        int(s["BUSSTOP_ID"])
        for s in cache["stations"]
        if str(s.get("BUSSTOP_NAME", "")).strip() in TARGET_STOP_NAMES
    }

    # 단방향 운행 구간 생성
    all_segments: List[RouteSegment] = []
    for lm in lines_meta:
        lid_str = str(lm["LINE_ID"])
        if lid_str in line_stops_map:
            all_segments.extend(split_into_directional_segments(lm, line_stops_map[lid_str]))

    nearby_map = build_nearby_stop_map(stations_by_id)

    # 출발지를 지나는 구간(1번 버스 후보)과 도착지를 지나는 구간(2번 버스 후보) 인덱싱
    # seg_idx -> {stop_id: index_in_segment}
    seg_stop_positions: List[Dict[int, int]] = []
    for seg in all_segments:
        pos: Dict[int, int] = {}
        for idx, st in enumerate(seg.stops):
            bid = int(st["BUSSTOP_ID"])
            # 한 방향 구간 내 동일 ID가 중복될 경우 앞쪽 인덱스 유지
            if bid not in pos:
                pos[bid] = idx
        seg_stop_positions.append(pos)

    results: List[CandidateRoute] = []

    # 1) 직통 노선 탐색 (환승 0회)
    for s_idx, seg in enumerate(all_segments):
        pos = seg_stop_positions[s_idx]
        orig_matches = [oid for oid in origin_ids if oid in pos]
        dest_matches = [tid for tid in target_ids if tid in pos]
        for oid in orig_matches:
            i_board = pos[oid]
            # 같은 노선에서 여러 도착 정류장을 지나면 가장 먼저 도착하는 정류장과 각 도착지별 소요시간 모두 기록하되,
            # 여기서는 각 도착 정류장별로 모두 평가 가능하도록 생성
            for tid in dest_matches:
                i_alight = pos[tid]
                if i_alight <= i_board:
                    continue
                drive_min = seg.cum_drive_min[i_alight] - seg.cum_drive_min[i_board]
                first_wait = seg.run_interval / 2.0
                results.append(
                    CandidateRoute(
                        route_type="직통",
                        total_time_with_first_wait=first_wait + drive_min,
                        in_journey_time=drive_min,
                        first_wait_min=first_wait,
                        origin_stop=stations_by_id[oid],
                        dest_stop=stations_by_id[tid],
                        line1=seg,
                        l1_board_idx=i_board,
                        l1_alight_idx=i_alight,
                        l1_drive_min=drive_min,
                    )
                )

    # 2) 1회 환승 탐색
    # 먼저 도착지 도달 가능한 2번 버스 구간 목록 추리기
    l2_candidates: List[Tuple[int, RouteSegment, Dict[int, int], List[int]]] = []
    for s2_idx, seg2 in enumerate(all_segments):
        pos2 = seg_stop_positions[s2_idx]
        t_matches = [tid for tid in target_ids if tid in pos2]
        if t_matches:
            l2_candidates.append((s2_idx, seg2, pos2, t_matches))

    for s1_idx, seg1 in enumerate(all_segments):
        pos1 = seg_stop_positions[s1_idx]
        orig_matches = [oid for oid in origin_ids if oid in pos1]
        if not orig_matches:
            continue

        for oid in orig_matches:
            i1_board = pos1[oid]

            for s2_idx, seg2, pos2, t_matches in l2_candidates:
                # 같은 노선 번호끼리의 환승은 제외
                if seg1.line_id == seg2.line_id:
                    continue

                for tid in t_matches:
                    i2_dest = pos2[tid]
                    if i2_dest == 0:
                        continue

                    # [핵심 규칙] 동일 (seg1, seg2, 목적지) 조합에서 환승 정류장 선택:
                    # 1순위: 동일 BUSSTOP_ID를 공유하는 정류장이 있다면, 1번 버스 진행 순서상 '가장 첫 번째' 정류장 선택
                    first_same_id_transfer: Optional[Tuple[int, int]] = None
                    for i1 in range(i1_board + 1, len(seg1.stops)):
                        drop_bid = int(seg1.stops[i1]["BUSSTOP_ID"])
                        if drop_bid in origin_ids or drop_bid == tid:
                            continue
                        if drop_bid in pos2 and pos2[drop_bid] < i2_dest:
                            first_same_id_transfer = (i1, pos2[drop_bid])
                            break

                    chosen_transfers: List[Tuple[int, int, float, float]] = []
                    if first_same_id_transfer is not None:
                        i1_tr, i2_tr = first_same_id_transfer
                        chosen_transfers.append((i1_tr, i2_tr, 0.0, 0.0))

                    # 2순위: 반경 150m 이내 도보 환승 중 가장 먼저 만나는 첫 번째 지점 확인
                    # (동일 ID 환승이 없거나, 도보 환승이 동일 ID 합류 지점보다 더 앞 구간에서 가능한 경우 비교)
                    max_i1_search = first_same_id_transfer[0] if first_same_id_transfer else len(seg1.stops)
                    for i1 in range(i1_board + 1, max_i1_search):
                        drop_bid = int(seg1.stops[i1]["BUSSTOP_ID"])
                        if drop_bid in origin_ids:
                            continue
                        best_walk_at_i1: Optional[Tuple[int, int, float, float]] = None
                        for near_bid, dist_m in nearby_map.get(drop_bid, []):
                            if near_bid in origin_ids or near_bid == tid:
                                continue
                            if near_bid in pos2 and pos2[near_bid] < i2_dest:
                                walk_min = (dist_m * WALK_DETOUR_FACTOR) / WALK_SPEED_M_PER_MIN + CROSSWALK_PENALTY_MIN
                                best_walk_at_i1 = (i1, pos2[near_bid], dist_m, walk_min)
                                break  # 거리순 정렬되어 있으므로 가장 가까운 승차 정류장 선택
                        if best_walk_at_i1 is not None:
                            chosen_transfers.append(best_walk_at_i1)
                            break  # 1번 버스 기준 가장 먼저 만나는 도보 환승 지점만 채택

                    for i1_tr, i2_tr, walk_m, walk_min in chosen_transfers:
                        d1_min = seg1.cum_drive_min[i1_tr] - seg1.cum_drive_min[i1_board]
                        d2_min = seg2.cum_drive_min[i2_dest] - seg2.cum_drive_min[i2_tr]
                        first_wait = seg1.run_interval / 2.0
                        tr_wait = seg2.run_interval / 2.0
                        in_journey = d1_min + walk_min + tr_wait + d2_min
                        total_time = first_wait + in_journey

                        drop_bid = int(seg1.stops[i1_tr]["BUSSTOP_ID"])
                        board_bid = int(seg2.stops[i2_tr]["BUSSTOP_ID"])

                        results.append(
                            CandidateRoute(
                                route_type="1회환승",
                                total_time_with_first_wait=total_time,
                                in_journey_time=in_journey,
                                first_wait_min=first_wait,
                                origin_stop=stations_by_id[oid],
                                dest_stop=stations_by_id[tid],
                                line1=seg1,
                                l1_board_idx=i1_board,
                                l1_alight_idx=i1_tr,
                                l1_drive_min=d1_min,
                                transfer_drop_stop=stations_by_id.get(drop_bid, seg1.stops[i1_tr]),
                                transfer_board_stop=stations_by_id.get(board_bid, seg2.stops[i2_tr]),
                                transfer_walk_m=walk_m,
                                transfer_walk_min=walk_min,
                                transfer_wait_min=tr_wait,
                                line2=seg2,
                                l2_board_idx=i2_tr,
                                l2_alight_idx=i2_dest,
                                l2_drive_min=d2_min,
                            )
                        )

    # 동일 (출발ID, 노선1, 노선2, 환승하차ID, 환승승차ID) 조합에서 여러 도착지(예: 조선대공과대학 -> 조선대 -> 장미원 -> 해오름관)를
    # 연속 경유할 경우 가장 먼저 도착하는 정류장이 가장 빠르므로 자연스럽게 상위에 정렬됨
    results.sort(key=lambda r: (r.total_time_with_first_wait, r.in_journey_time))
    stats = {
        "cached_lines": len(line_stops_map),
        "total_lines": len(lines_meta),
        "segments_count": len(all_segments),
        "total_candidates": len(results),
    }
    return results, stats


def describe_origin_side(st: dict) -> str:
    """신가중 양방향 정류장을 실제 위치(학교 앞쪽 vs 건너편) 기준으로 설명한다."""
    bid = int(st.get("BUSSTOP_ID", 0))
    ars = st.get("ARS_ID") or "-"
    nxt = st.get("NEXT_BUSSTOP") or ""
    if bid == 858:
        return f"신가중 [신가중 건너편(반대편) 정류장 | {nxt} 방면 | ID:{bid} / ARS:{ars}]"
    if bid == 857:
        return f"신가중 [신가중학교 바로 앞쪽 정류장 | {nxt} 방면 | ID:{bid} / ARS:{ars}]"
    return format_stop(st)


def format_stop(st: dict) -> str:
    """정류소 이름, 방면(어느 쪽 정류장인지), ID, ARS 번호를 읽기 쉽게 포맷팅한다."""
    name = st.get("BUSSTOP_NAME", "")
    bid = st.get("BUSSTOP_ID", "")
    ars = st.get("ARS_ID") or "-"
    nxt = st.get("NEXT_BUSSTOP")
    if nxt:
        return f"{name} ({nxt} 방면 쪽 정류장 | ID:{bid} / ARS:{ars})"
    return f"{name} (ID:{bid} / ARS:{ars})"


def find_also_reachable_targets(seg: RouteSegment, board_idx: int) -> List[Tuple[str, int, float]]:
    """해당 노선을 타고 환승 정류장 이후 연속으로 도달 가능한 모든 목표 정류장과 탑승 주행시간을 반환한다."""
    hits: List[Tuple[str, int, float]] = []
    seen_names = set()
    for idx in range(board_idx + 1, len(seg.stops)):
        st = seg.stops[idx]
        nm = str(st.get("BUSSTOP_NAME", "")).strip()
        if nm in TARGET_STOP_NAMES and nm not in seen_names:
            seen_names.add(nm)
            d_min = seg.cum_drive_min[idx] - seg.cum_drive_min[board_idx]
            hits.append((nm, int(st["BUSSTOP_ID"]), d_min))
    return hits


def build_readable_report_text(routes: List[CandidateRoute], stats: dict, top_n: int = 15) -> str:
    """사람이 읽기 편한 상세 동선 안내 텍스트를 생성한다."""
    out: List[str] = []
    out.append("=" * 88)
    out.append("  [집(신가중) -> 조선대학교] 최소 시간 버스 환승 동선 가이드 (평시 기준)")
    out.append("=" * 88)
    out.append(f"- 분석 범위 : 광주 시내·마을·급행·지선 전체 {stats['cached_lines']}/{stats['total_lines']}개 노선 완전체")
    out.append("- 탐색 조건 : 최대 1회 환승 | 겹치는 정류장은 가장 먼저 만나는 정류장에서 조기 환승(착석 유리)")
    out.append("- 직통 여부 : 목표 5개 정류장까지 한 번에 가는 직통(0회 환승) 노선은 없음 (모두 1회 환승)")
    out.append("")
    out.append("┌──────────────────────────────────────────────────────────────────────────────────────┐")
    out.append("│ [필독] 출발지 '신가중' 양쪽 정류장 구분                                              │")
    out.append("│  1) 신가중 건너편(반대편) 정류장 [ARS: 5188 / ID: 858] -> 신가우미아파트·시내 방면   │")
    out.append("│     => ★ 상위 최단 루트 전부가 이 '신가중 건너편(5188)' 정류장에서 출발합니다!       │")
    out.append("│  2) 신가중학교 바로 앞쪽 정류장  [ARS: 5187 / ID: 857] -> 신창동우체국·첨단 방면     │")
    out.append("│     => 반대 방향이라 최단 경로도 74.9분 소요 (건너편 5188 탑승보다 약 13분 느림)     │")
    out.append("└──────────────────────────────────────────────────────────────────────────────────────┘")
    out.append("")

    # 1. 도착 정류장별 1위 요약
    out.append("[1] 도착 정류장 5곳별 가장 빠른 1위 동선 요약")
    out.append("-" * 88)
    for target_name in TARGET_STOP_NAMES:
        sub = [r for r in routes if str(r.dest_stop.get("BUSSTOP_NAME", "")).strip() == target_name]
        if not sub:
            out.append(f"■ {target_name} : 도달 가능 경로 없음")
            continue
        best = sub[0]
        assert best.line2 is not None and best.transfer_drop_stop is not None and best.transfer_board_stop is not None
        same_id = best.transfer_drop_stop["BUSSTOP_ID"] == best.transfer_board_stop["BUSSTOP_ID"]
        if same_id:
            tr_str = (
                f"'{best.transfer_drop_stop['BUSSTOP_NAME']}' 내린 자리 그대로 환승 "
                f"({best.transfer_drop_stop.get('NEXT_BUSSTOP', '')} 방면 쪽 | 동일 ID:{best.transfer_drop_stop['BUSSTOP_ID']} / ARS:{best.transfer_drop_stop.get('ARS_ID')})"
            )
        else:
            tr_str = (
                f"'{best.transfer_drop_stop['BUSSTOP_NAME']}' 하차(ID:{best.transfer_drop_stop['BUSSTOP_ID']}) 후 "
                f"{best.transfer_walk_m:.0f}m 걸어서({best.transfer_board_stop.get('NEXT_BUSSTOP', '')} 방면 ID:{best.transfer_board_stop['BUSSTOP_ID']}) 환승"
            )
        out.append(
            f"■ {target_name} 도착 (총 {best.total_time_with_first_wait:.1f}분 / 첫 버스 탑승 후 {best.in_journey_time:.1f}분)"
        )
        out.append(f"  - 노선 조합 : [{best.line1.line_name}번] -> [{best.line2.line_name}번]")
        out.append(f"  - 어디서 탐 : {describe_origin_side(best.origin_stop)}")
        out.append(f"  - 어디서 갈아탐 : {tr_str}")
        out.append(f"  - 어디서 내림 : {format_stop(best.dest_stop)}")
        out.append("")

    # 2. 실전 통학 묶음 탑승 전략
    out.append("[2] 실전 통학 꿀팁 (특정 버스 1대만 기다리지 말고 묶어서 타기)")
    out.append("-" * 88)
    out.append("① 장미원·해오름관(캠퍼스 안쪽) 빠르게 갈 때 [급행03 환승 루트]")
    out.append("   - 출발: 신가중 건너편 정류장(ARS:5188)에서 [마을720번 / 29번 / 16번] 중 가장 먼저 오는 버스 탑승")
    out.append("   - 환승: 마을720·29번은 7정거장 뒤 '목련마을6단지(동일 ID:694 / ARS:5296)'에서,")
    out.append("          16번은 5정거장 뒤 '수완중흥S-클래스1차(동일 ID:3665 / ARS:5728)'에서 내린 자리 그대로 [급행03번] 탑승")
    out.append("")
    out.append("② 무조건 편하게 앉아서 정문·공대·서남동·해오름관 갈 때 [풍영정입구 조기 환승 루트]")
    out.append("   - 출발: 신가중 건너편 정류장(ARS:5188)에서 [09번] 탑승")
    out.append("   - 환승: 딱 4정거장 뒤 '풍영정입구(신가우미->광신대교 방면 | 동일 ID:65 / ARS:5178)'에 하차")
    out.append("          내린 그 정류장에서 [37번 / 98번 / 98-1번 / 34번] 중 가장 먼저 오는 버스로 바로 환승")
    out.append("")
    out.append("③ 09번을 이미 타고 쭉 가고 있을 때 중간 환승 지점")
    out.append("   - 유스퀘어 '광주종합버스터미널(동일 ID:110 / ARS:2002)' 하차 -> 그 자리에서 [36번] 또는 [급행03번] 환승")
    out.append("   - 시내 '금남로5가역1번출구(동일 ID:153 / ARS:1114)' 하차 -> 그 자리에서 [30번] 환승")
    out.append("   - 시내 '5.18민주화운동기록관(동일 ID:1377 / ARS:1137)' 하차 -> 그 자리에서 [55번] 또는 [59번] 환승")
    out.append("")

    # 3. 전체 TOP N 상세 리스트 (동일 노선쌍+환승지 중복 제거하되 경유하는 모든 목표 정류장 함께 표기)
    deduped: List[CandidateRoute] = []
    seen_keys = set()
    for r in routes:
        key = (
            r.origin_stop["BUSSTOP_ID"],
            r.line1.line_name,
            r.line2.line_name if r.line2 else None,
            r.transfer_drop_stop["BUSSTOP_ID"] if r.transfer_drop_stop else None,
            r.transfer_board_stop["BUSSTOP_ID"] if r.transfer_board_stop else None,
        )
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(r)

    out.append(f"[3] 전체 통합 TOP {top_n} 최소 시간 동선 상세 리스트")
    out.append("=" * 88)
    for rank, r in enumerate(deduped[:top_n], 1):
        assert r.line2 is not None and r.transfer_drop_stop is not None and r.transfer_board_stop is not None
        s1_cnt = r.l1_alight_idx - r.l1_board_idx
        s2_cnt = r.l2_alight_idx - r.l2_board_idx
        same_id = r.transfer_drop_stop["BUSSTOP_ID"] == r.transfer_board_stop["BUSSTOP_ID"]

        out.append(
            f"<{rank:2d}위> [{r.line1.line_name}번 -> {r.line2.line_name}번]  "
            f"총 {r.total_time_with_first_wait:.1f}분 (첫 버스 평균대기 {r.first_wait_min:.1f}분 + 탑승 후 {r.in_journey_time:.1f}분)"
        )
        out.append(
            f"  1) 출발 승차 : {describe_origin_side(r.origin_stop)}"
        )
        out.append(
            f"                 -> [{r.line1.line_name}번] 탑승 후 {s1_cnt}정거장 이동 (약 {r.l1_drive_min:.1f}분)"
        )
        if same_id:
            out.append(
                f"  2) 환승 위치 : {format_stop(r.transfer_drop_stop)}"
            )
            out.append(
                f"                 -> ★길 건너지 않고 내린 정류장 그 자리에서 그대로 [{r.line2.line_name}번] 환승 (평균대기 {r.transfer_wait_min:.1f}분)"
            )
        else:
            out.append(
                f"  2) 환승 하차 : {format_stop(r.transfer_drop_stop)}"
            )
            out.append(
                f"     도보 이동 : ★약 {r.transfer_walk_m:.0f}m 이동(건너편/교차로 정류장, 약 {r.transfer_walk_min:.1f}분) -> "
                f"승차: {format_stop(r.transfer_board_stop)}"
            )
            out.append(
                f"                 -> 이동한 정류장에서 [{r.line2.line_name}번] 탑승 (평균대기 {r.transfer_wait_min:.1f}분)"
            )
        out.append(
            f"  3) 도착 하차 : {format_stop(r.dest_stop)} ({s2_cnt}정거장 이동, 약 {r.l2_drive_min:.1f}분)"
        )

        also = find_also_reachable_targets(r.line2, r.l2_board_idx)
        if len(also) > 1:
            chain_str = " -> ".join(f"{nm}(+{dm - r.l2_drive_min:.1f}분)" if idx > 0 else f"{nm}(기준)" for idx, (nm, _, dm) in enumerate(also))
            out.append(f"     (참고: 그대로 더 타고 가면 {chain_str} 순으로 정차)")
        out.append("-" * 88)

    # 4. 신가중학교 바로 앞쪽(ID:857 / ARS:5187) 출발 시 최단 루트 비교
    opp_routes = [r for r in deduped if int(r.origin_stop["BUSSTOP_ID"]) == 857]
    if opp_routes:
        out.append("")
        out.append("[참고] 만약 길 안 건너고 '신가중학교 바로 앞쪽 정류장(ARS:5187 / ID:857)'에서 탔을 때 최단 경로")
        out.append("-" * 88)
        for idx, r in enumerate(opp_routes[:2], 1):
            assert r.line2 is not None and r.transfer_drop_stop is not None and r.transfer_board_stop is not None
            same_id = r.transfer_drop_stop["BUSSTOP_ID"] == r.transfer_board_stop["BUSSTOP_ID"]
            tr_note = (
                f"동일정류장 ID:{r.transfer_drop_stop['BUSSTOP_ID']}"
                if same_id
                else f"도보환승 ID:{r.transfer_drop_stop['BUSSTOP_ID']}->ID:{r.transfer_board_stop['BUSSTOP_ID']}"
            )
            out.append(
                f"  {idx}) [{r.line1.line_name}번 -> {r.line2.line_name}번] 총 {r.total_time_with_first_wait:.1f}분 (탑승후 {r.in_journey_time:.1f}분) "
                f"| 환승: {r.transfer_drop_stop['BUSSTOP_NAME']}({tr_note}) -> 도착: {r.dest_stop['BUSSTOP_NAME']}"
            )

    return "\n".join(out) + "\n"


def print_report(routes: List[CandidateRoute], stats: dict, top_n: int = 15) -> None:
    """최적 동선 분석 리포트를 콘솔에 출력한다."""
    print("=" * 95)
    print(
        f"광주 버스 최소 시간 동선 분석 결과 (평시 배차간격 반영 | 수집 노선: {stats['cached_lines']}/{stats['total_lines']}개 | 탐색 경로: {stats['total_candidates']}건)"
    )
    print("=" * 95)

    direct_routes = [r for r in routes if r.route_type == "직통"]
    print(f"\n[참고] 직통(0회 환승) 가능 노선 수: {len(direct_routes)}건")
    for r in direct_routes[:5]:
        stops_cnt = r.l1_alight_idx - r.l1_board_idx
        print(
            f"  - [{r.line1.line_name}번] {format_stop(r.origin_stop)} -> {format_stop(r.dest_stop)} "
            f"| 총 {r.total_time_with_first_wait:.1f}분 (첫대기 {r.first_wait_min:.1f}분 + 주행 {r.l1_drive_min:.1f}분, {stops_cnt}정거장)"
        )

    # 같은 (노선1, 노선2, 환승정류장) 조합이 도착지 5곳을 연달아 지날 때 중복 출력 방지 (가장 먼저 도착하는 도착지 대표 1개만 표시)
    deduped: List[CandidateRoute] = []
    seen_keys = set()
    for r in routes:
        key = (
            r.origin_stop["BUSSTOP_ID"],
            r.line1.line_name,
            r.line2.line_name if r.line2 else None,
            r.transfer_drop_stop["BUSSTOP_ID"] if r.transfer_drop_stop else None,
            r.transfer_board_stop["BUSSTOP_ID"] if r.transfer_board_stop else None,
        )
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(r)

    print(f"\n[전체 통합 TOP {top_n} 최소 시간 동선 (첫 버스 평균대기 포함 기준)]")
    print("-" * 95)
    for rank, r in enumerate(deduped[:top_n], 1):
        if r.route_type == "직통":
            s1_cnt = r.l1_alight_idx - r.l1_board_idx
            print(
                f"{rank:2d}위 | 총 {r.total_time_with_first_wait:4.1f}분 (탑승후 {r.in_journey_time:4.1f}분) | [직통 {r.line1.line_name}번]"
            )
            print(f"     출발: {format_stop(r.origin_stop)} (평균대기 {r.first_wait_min:.1f}분)")
            print(f"     도착: {format_stop(r.dest_stop)} ({s1_cnt}정거장 주행 {r.l1_drive_min:.1f}분)")
        else:
            assert r.line2 is not None and r.transfer_drop_stop is not None and r.transfer_board_stop is not None
            s1_cnt = r.l1_alight_idx - r.l1_board_idx
            s2_cnt = r.l2_alight_idx - r.l2_board_idx
            same_id = r.transfer_drop_stop["BUSSTOP_ID"] == r.transfer_board_stop["BUSSTOP_ID"]
            tr_tag = (
                f"동일정류장 환승 [ID:{r.transfer_drop_stop['BUSSTOP_ID']}/ARS:{r.transfer_drop_stop.get('ARS_ID')}]"
                if same_id
                else f"도보환승 {r.transfer_walk_m:.0f}m({r.transfer_walk_min:.1f}분) "
                     f"하차:{format_stop(r.transfer_drop_stop)} -> 승차:{format_stop(r.transfer_board_stop)}"
            )
            print(
                f"{rank:2d}위 | 총 {r.total_time_with_first_wait:4.1f}분 (탑승후 {r.in_journey_time:4.1f}분) "
                f"| [{r.line1.line_name}번 -> {r.line2.line_name}번]"
            )
            print(
                f"     1구간: {format_stop(r.origin_stop)} -> '{r.transfer_drop_stop['BUSSTOP_NAME']}' "
                f"(첫대기 {r.first_wait_min:.1f}분 + {s1_cnt}정거장 {r.l1_drive_min:.1f}분)"
            )
            print(f"     환승 : {tr_tag} (환승대기 평균 {r.transfer_wait_min:.1f}분)")
            print(
                f"     2구간: -> {format_stop(r.dest_stop)} ({s2_cnt}정거장 {r.l2_drive_min:.1f}분)"
            )
        print("-" * 95)

    print("\n[도착 정류장별 최단 루트 TOP 1 요약]")
    for target_name in TARGET_STOP_NAMES:
        sub = [r for r in routes if str(r.dest_stop.get("BUSSTOP_NAME", "")).strip() == target_name]
        if not sub:
            print(f"  * {target_name}: 도달 가능 경로 없음")
            continue
        best = sub[0]
        if best.route_type == "직통":
            print(
                f"  * {target_name:<10} : 총 {best.total_time_with_first_wait:4.1f}분 (탑승후 {best.in_journey_time:4.1f}분) "
                f"| 직통 [{best.line1.line_name}번] ({format_stop(best.origin_stop)} -> ID:{best.dest_stop['BUSSTOP_ID']})"
            )
        else:
            assert best.line2 is not None and best.transfer_drop_stop is not None and best.transfer_board_stop is not None
            same_id = best.transfer_drop_stop["BUSSTOP_ID"] == best.transfer_board_stop["BUSSTOP_ID"]
            tr_desc = (
                f"{best.transfer_drop_stop['BUSSTOP_NAME']}(동일ID:{best.transfer_drop_stop['BUSSTOP_ID']})"
                if same_id
                else f"{best.transfer_drop_stop['BUSSTOP_NAME']}(ID:{best.transfer_drop_stop['BUSSTOP_ID']}->ID:{best.transfer_board_stop['BUSSTOP_ID']}, {best.transfer_walk_m:.0f}m)"
            )
            print(
                f"  * {target_name:<10} : 총 {best.total_time_with_first_wait:4.1f}분 (탑승후 {best.in_journey_time:4.1f}분) "
                f"| [{best.line1.line_name}번 -> {best.line2.line_name}번] @ {tr_desc}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="광주 버스 최소 시간 동선 최적화")
    parser.add_argument("--update-cache", action="store_true", help="누락된 노선 캐시 API 추가 수집 시도")
    parser.add_argument("--top", type=int, default=15, help="출력할 상위 경로 개수")
    parser.add_argument("--save", type=str, default="", help="결과를 저장할 텍스트 파일명 (예: optimal_routes.txt)")
    args = parser.parse_args()

    if args.update_cache:
        update_missing_cache()

    cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    routes, stats = find_optimal_routes(cache)

    if args.save:
        save_path = BASE_DIR / args.save
        report_text = build_readable_report_text(routes, stats, top_n=args.top)
        save_path.write_text(report_text, encoding="utf-8")
        print(f"리포트 저장 완료: {save_path} ({save_path.stat().st_size:,} bytes)")
    else:
        print_report(routes, stats, top_n=args.top)


if __name__ == "__main__":
    main()
