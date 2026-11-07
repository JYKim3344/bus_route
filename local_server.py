"""
배포 전 로컬 PC 및 같은 와이파이 휴대폰에서 웹앱을 바로 실행·검증하기 위한 경량 테스트 서버
- 정적 파일 루트: ./public
- API 엔드포인트: /api/realtime (Vercel api/realtime.js 와 동일한 응답 규격)
"""

from __future__ import annotations

import json
import os
import pathlib
import socket
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Tuple

BASE_DIR = pathlib.Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
API_TXT_PATH = BASE_DIR / "api.txt"
BIS_BASE_URL = "https://apis.data.go.kr/6290000/gj_bis"
CACHE_TTL_SEC = 30.0

_memory_cache: Dict[str, Tuple[float, dict]] = {}


def get_service_key() -> str:
    """환경변수 또는 api.txt에서 공공데이터 인증키를 읽는다."""
    env_key = os.environ.get("GJ_BIS_API_KEY", "").strip()
    if env_key:
        return env_key
    lines = [ln.strip() for ln in API_TXT_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return lines[-1]


def unwrap_items(container: Any) -> list:
    """XML-to-JSON 단일 객체/배열 구조를 리스트로 정규화한다."""
    if not container:
        return []
    if isinstance(container, list):
        return container
    if isinstance(container, dict) and "ITEM" in container:
        item = container["ITEM"]
        return item if isinstance(item, list) else ([item] if item else [])
    return []


def fetch_bis_json(cache_key: str, url: str) -> Tuple[dict, bool]:
    """30초 캐시를 적용하여 광주 BIS API를 호출한다."""
    now = time.time()
    if cache_key in _memory_cache:
        ts, data = _memory_cache[cache_key]
        if now - ts < CACHE_TTL_SEC:
            return data, True

    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
        body = parsed.get("RESPONSE", parsed)
        _memory_cache[cache_key] = (now, body)
        return body, False


class AppHandler(SimpleHTTPRequestHandler):
    """정적 웹앱 파일과 /api/realtime 중계 엔드포인트를 함께 처리하는 핸들러"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(PUBLIC_DIR), **kwargs)

    def do_GET(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        if parsed_url.path == "/api/realtime":
            self.handle_realtime_api(parsed_url.query)
            return
        super().do_GET()

    def handle_realtime_api(self, query_str: str) -> None:
        """실시간 도착정보 및 차량 위치를 병렬 조회하여 JSON으로 반환한다."""
        qs = urllib.parse.parse_qs(query_str)
        stops_raw = qs.get("stops", ["858"])[0]
        l1_raw = qs.get("l1", [""])[0]
        l2_raw = qs.get("l2", qs.get("lines", [""]))[0]
        merged_lines = ",".join(filter(None, [l1_raw, l2_raw]))

        stop_ids = [int(x) for x in stops_raw.split(",") if x.strip().isdigit()][:4]
        line_ids = list(dict.fromkeys(int(x) for x in merged_lines.split(",") if x.strip().isdigit()))[:20]

        key = get_service_key()
        arrivals: Dict[str, list] = {}
        locations: Dict[str, list] = {}
        errors: list = []
        api_calls = 0

        def job_stop(sid: int) -> Tuple[int, list, bool, str]:
            try:
                url = f"{BIS_BASE_URL}/arriveInfo?serviceKey={key}&resultType=json&BUSSTOP_ID={sid}"
                body, cached = fetch_bis_json(f"arr_{sid}", url)
                return sid, unwrap_items(body.get("ARRIVE_LIST") or body.get("BUSSTOP_LIST")), cached, ""
            except Exception as e:
                return sid, [], True, f"arriveInfo({sid}): {e}"

        def job_line(lid: int) -> Tuple[int, list, bool, str]:
            try:
                url = f"{BIS_BASE_URL}/busLocationInfo?serviceKey={key}&resultType=json&LINE_ID={lid}"
                body, cached = fetch_bis_json(f"loc_{lid}", url)
                return lid, unwrap_items(body.get("BUSLOCATION_LIST")), cached, ""
            except Exception as e:
                return lid, [], True, f"busLocationInfo({lid}): {e}"

        with ThreadPoolExecutor(max_workers=6) as pool:
            f_stops = [pool.submit(job_stop, s) for s in stop_ids]
            f_lines = [pool.submit(job_line, l) for l in line_ids]

            for f in f_stops:
                sid, items, cached, err = f.result()
                arrivals[str(sid)] = items
                if not cached:
                    api_calls += 1
                if err:
                    errors.append(err)

            for f in f_lines:
                lid, items, cached, err = f.result()
                locations[str(lid)] = items
                if not cached:
                    api_calls += 1
                if err:
                    errors.append(err)

        payload = json.dumps(
            {
                "ok": True,
                "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%S+09:00"),
                "apiCallsUsed": api_calls,
                "arrivals": arrivals,
                "locations": locations,
                "errors": errors,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def get_local_ip() -> str:
    """같은 공유기 휴대폰 접속용 내부 IP 주소를 확인한다."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), AppHandler)
    local_ip = get_local_ip()
    print("=" * 64)
    print(f"로컬 웹앱 서버 실행 중!")
    print(f"- PC 브라우저 접속   : http://localhost:{port}")
    print(f"- 같은 Wi-Fi 폰 접속 : http://{local_ip}:{port}")
    print("=" * 64)
    server.serve_forever()
