// Vercel 서버리스 함수: 광주광역시 BIS 실시간 도착정보 및 버스위치 중계 API
const fs = require("fs");
const path = require("path");

const BASE_URL = "https://apis.data.go.kr/6290000/gj_bis";
const CACHE_TTL_MS = 30 * 1000; // 새로고침 연타 방지용 30초 메모리 캐시
const memoryCache = new Map();

// 환경변수 우선 조회, 로컬 테스트 환경일 경우에만 api.txt 폴백
function getServiceKey() {
  if (process.env.GJ_BIS_API_KEY) {
    return process.env.GJ_BIS_API_KEY.trim();
  }
  try {
    const txtPath = path.join(process.cwd(), "api.txt");
    const lines = fs
      .readFileSync(txtPath, "utf-8")
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean);
    return lines[lines.length - 1];
  } catch (_) {
    return "";
  }
}

// XML-to-JSON 단일/배열 래퍼 정규화
function unwrapItems(container) {
  if (!container) return [];
  if (Array.isArray(container)) return container;
  if (typeof container === "object" && container.ITEM) {
    return Array.isArray(container.ITEM) ? container.ITEM : [container.ITEM];
  }
  return [];
}

// 캐시를 거친 단일 엔드포인트 호출
async function fetchBisJson(cacheKey, url) {
  const now = Date.now();
  const hit = memoryCache.get(cacheKey);
  if (hit && now - hit.ts < CACHE_TTL_MS) {
    return { data: hit.data, cached: true };
  }

  const resp = await fetch(url, {
    headers: { "User-Agent": "Mozilla/5.0" },
  });
  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error(`HTTP ${resp.status}: ${errText.slice(0, 180)}`);
  }
  const json = await resp.json();
  const body = json.RESPONSE || json;
  memoryCache.set(cacheKey, { ts: now, data: body });
  return { data: body, cached: false };
}

module.exports = async function handler(req, res) {
  res.setHeader("Cache-Control", "s-maxage=20, stale-while-revalidate=15");

  const serviceKey = getServiceKey();
  if (!serviceKey) {
    return res.status(500).json({
      ok: false,
      error: "서버 환경변수(GJ_BIS_API_KEY)가 설정되지 않았습니다.",
    });
  }

  // 조회할 정류소 ID 및 노선 ID 파싱
  const stopIds = String(req.query.stops || "858,857")
    .split(",")
    .map((s) => parseInt(s.trim(), 10))
    .filter((n) => Number.isFinite(n) && n > 0)
    .slice(0, 4);

  const lineIds = String(req.query.lines || "")
    .split(",")
    .map((s) => parseInt(s.trim(), 10))
    .filter((n) => Number.isFinite(n) && n > 0)
    .slice(0, 20);

  const arrivals = {};
  const locations = {};
  const errors = [];
  let apiCalls = 0;

  // 1) 출발 정류소 도착정보 병렬 조회
  await Promise.all(
    stopIds.map(async (sid) => {
      try {
        const url = `${BASE_URL}/arriveInfo?serviceKey=${serviceKey}&resultType=json&BUSSTOP_ID=${sid}`;
        const { data, cached } = await fetchBisJson(`arr_${sid}`, url);
        if (!cached) apiCalls += 1;
        arrivals[sid] = unwrapItems(data.ARRIVE_LIST || data.BUSSTOP_LIST);
      } catch (e) {
        errors.push(`arriveInfo(${sid}): ${e.message}`);
        arrivals[sid] = [];
      }
    })
  );

  // 2) 요청된 노선의 실시간 버스 위치 병렬 조회
  await Promise.all(
    lineIds.map(async (lid) => {
      try {
        const url = `${BASE_URL}/busLocationInfo?serviceKey=${serviceKey}&resultType=json&LINE_ID=${lid}`;
        const { data, cached } = await fetchBisJson(`loc_${lid}`, url);
        if (!cached) apiCalls += 1;
        locations[lid] = unwrapItems(data.BUSLOCATION_LIST);
      } catch (e) {
        errors.push(`busLocationInfo(${lid}): ${e.message}`);
        locations[lid] = [];
      }
    })
  );

  return res.status(200).json({
    ok: true,
    fetchedAt: new Date().toISOString(),
    apiCallsUsed: apiCalls,
    arrivals,
    locations,
    errors,
  });
};
