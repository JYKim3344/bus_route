// Vercel 서버리스 함수: 광주광역시 BIS 실시간 도착정보 및 버스위치 최소 호출 중계 API
const fs = require("fs");
const path = require("path");

const BASE_URL = "https://apis.data.go.kr/6290000/gj_bis";
const CACHE_TTL_MS = 60 * 1000; // 60초 메모리 캐시로 호출 한도 보호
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

function parseIds(raw, limit = 10) {
  return String(raw || "")
    .split(",")
    .map((s) => parseInt(s.trim(), 10))
    .filter((n) => Number.isFinite(n) && n > 0)
    .slice(0, limit);
}

module.exports = async function handler(req, res) {
  // Vercel Edge CDN 및 브라우저 60초 캐싱
  res.setHeader("Cache-Control", "public, max-age=45, s-maxage=60, stale-while-revalidate=30");
  res.setHeader("CDN-Cache-Control", "public, s-maxage=60, stale-while-revalidate=30");

  const serviceKey = getServiceKey();
  if (!serviceKey) {
    return res.status(500).json({
      ok: false,
      error: "서버 환경변수(GJ_BIS_API_KEY)가 설정되지 않았습니다.",
    });
  }

  const stopIds = parseIds(req.query.stops || "858", 2);
  const l1Ids = parseIds(req.query.l1, 6);
  const l2Ids = parseIds(req.query.l2 || req.query.lines, 10);

  const arrivals = {};
  const locations = {};
  const errors = [];
  let apiCalls = 0;

  // 1) 출발 정류소 도착정보 먼저 조회 (보통 858 단 1회)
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

  // 2) 1번 출발 노선 중 이미 5분 이상 남은 첫차가 잡힌 노선은 busLocationInfo 호출 생략 (호출량 절약)
  const readyL1 = new Set();
  for (const list of Object.values(arrivals)) {
    for (const item of list) {
      const lid = Number(item.LINE_ID);
      const rMin = Number(item.ARRIVE_FLAG) === 1 ? 1 : Number(item.REMAIN_MIN ?? 0);
      if (rMin >= 5) readyL1.add(lid);
    }
  }
  const neededL1 = l1Ids.filter((id) => !readyL1.has(id));
  const targetLineIds = Array.from(new Set([...neededL1, ...l2Ids]));

  // 3) 꼭 필요한 노선만 실시간 위치 병렬 조회 (평균 5~6건)
  await Promise.all(
    targetLineIds.map(async (lid) => {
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
