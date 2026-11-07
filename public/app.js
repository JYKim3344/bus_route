// 신가중 -> 조선대 초간결 실시간 최단동선 스크립트 (5분 미만 출발차 자동 제외)

const MIN_CATCH_MIN = 5; // 5분 미만 남은 출발 버스는 제외

let bundle = null;
let realtimeData = null;
let lastFetchedDate = null;

const els = {
  refreshBtn: document.getElementById("refreshBtn"),
  statusText: document.getElementById("statusText"),
  errorBox: document.getElementById("errorBox"),
  routeList: document.getElementById("routeList"),
};

// 버스 종류별 텍스트 색상 클래스
function busClass(name) {
  const s = String(name);
  if (s.includes("급행")) return "bus-num bus-exp";
  if (s.includes("마을")) return "bus-num bus-vil";
  return "bus-num";
}

// 예상 도착 시각 포맷팅 (오전/오후 HH:MM)
function formatClock(baseDate, addMinutes) {
  const d = new Date(baseDate.getTime() + Math.round(addMinutes * 60 * 1000));
  const h24 = d.getHours();
  const m = String(d.getMinutes()).padStart(2, "0");
  const ampm = h24 < 12 ? "오전" : "오후";
  const h12 = h24 % 12 === 0 ? 12 : h24 % 12;
  return `${ampm} ${h12}:${m}`;
}

// 특정 단방향 노선 구간에서 목표 정류장(targetIdx) 상류 차량들의 남은 정거장 수와 예상 도착 분 계산
function getUpcomingBuses(seg, targetIdx, busLocations) {
  if (!seg || !Array.isArray(busLocations) || busLocations.length === 0) {
    return [];
  }
  const targetCum = seg.stops[targetIdx].cum_min;
  const idToIdx = new Map();
  const seqToIdx = new Map();

  seg.stops.forEach((s, idx) => {
    idToIdx.set(Number(s.id), idx);
    if (s.seq) seqToIdx.set(Number(s.seq), idx);
  });

  const list = [];
  for (const b of busLocations) {
    const currId = Number(b.CURR_STOP_ID);
    const seq = Number(b.SEQ);
    const idx = idToIdx.has(currId) ? idToIdx.get(currId) : seqToIdx.get(seq);
    if (idx === undefined || idx >= targetIdx) continue;

    list.push({
      etaMin: Math.max(1, targetCum - seg.stops[idx].cum_min),
      stopsAway: targetIdx - idx,
      stopName: seg.stops[idx].name,
    });
  }

  list.sort((a, b) => a.etaMin - b.etaMin);
  return list;
}

// 1번 버스(신가중 승차) 실시간 도착 정보 및 5분 미만 필터링
function evalFirstBus(route) {
  const stopId = String(route.origin.id);
  const lineId = Number(route.line1.line_id);
  const seg1 = bundle.segments[route.line1.seg_key];
  const interval = Number(route.line1.run_interval || 12);

  const arrivals = (realtimeData?.arrivals?.[stopId] || []).filter(
    (a) => Number(a.LINE_ID) === lineId
  );
  const locs = realtimeData?.locations?.[String(lineId)] || [];
  const upcoming = getUpcomingBuses(seg1, route.line1.board_idx, locs);

  if (arrivals.length > 0) {
    const a = arrivals[0];
    const rMin =
      Number(a.ARRIVE_FLAG) === 1
        ? Math.min(1, Number(a.REMAIN_MIN || 1))
        : Number(a.REMAIN_MIN ?? 0);
    const rStop = Number(a.REMAIN_STOP ?? 0);

    // 5분 이상 남아 탈 수 있는 첫차
    if (rMin >= MIN_CATCH_MIN) {
      return {
        etaMin: rMin,
        statusHtml: `<span class="live">${rStop}정거장 전 · ${rMin}분 남음</span>`,
      };
    }

    // 5분 미만이라 첫차 제외 -> 뒤따라오는 다음 차 탐색
    const nextBus = upcoming.find((u) => u.etaMin >= Math.max(MIN_CATCH_MIN, rMin + 2.5));
    if (nextBus) {
      const nMin = Math.round(nextBus.etaMin);
      return {
        etaMin: nMin,
        statusHtml: `<span class="warn">${nextBus.stopsAway}정거장 전 · 약 ${nMin}분 남음</span> <span class="sub">(${rMin}분차 제외)</span>`,
      };
    }

    const estNext = Math.round(Math.max(MIN_CATCH_MIN + 2, rMin + interval));
    return {
      etaMin: estNext,
      statusHtml: `<span class="dim">기점대기 · 약 ${estNext}분 남음</span> <span class="sub">(${rMin}분차 제외)</span>`,
    };
  }

  // arriveInfo에 없을 때 실시간 위치로 탐색
  const catchable = upcoming.find((u) => u.etaMin >= MIN_CATCH_MIN);
  if (catchable) {
    const cMin = Math.round(catchable.etaMin);
    return {
      etaMin: cMin,
      statusHtml: `<span class="live">${catchable.stopsAway}정거장 전 · 약 ${cMin}분 남음</span>`,
    };
  }

  const fallback = Math.round(MIN_CATCH_MIN + interval * 0.7);
  return {
    etaMin: fallback,
    statusHtml: `<span class="dim">접근차량 없음 · 약 ${fallback}분 추정</span>`,
  };
}

// 2번 버스(환승역 승차) 환승역까지 남은 정거장 수 및 예상 도착 분 산출
function evalTransferBus(route, myArriveAtTransferMin) {
  const line2Id = String(route.line2.line_id);
  const seg2 = bundle.segments[route.line2.seg_key];
  const interval2 = Number(route.line2.run_interval || 15);
  const avgWait = interval2 / 2.0;

  const locs = realtimeData?.locations?.[line2Id] || [];
  const upcoming = getUpcomingBuses(seg2, route.line2.board_idx, locs);

  // 내가 환승역에 도착한 뒤(여유 1.5분) 탈 수 있는 주행 중인 버스 탐색
  const match = upcoming.find((u) => u.etaMin >= myArriveAtTransferMin + 1.5);

  if (match) {
    const busEta = Math.round(match.etaMin);
    // 근거리 환승(22분 이내)은 실시간 대기시간 반영, 먼 환승지는 과도한 오차 방지를 위해 평균배차와 보정
    const waitMin =
      myArriveAtTransferMin <= 22
        ? Math.min(interval2 * 1.2, Math.max(1.5, match.etaMin - myArriveAtTransferMin))
        : avgWait;

    return {
      waitMin,
      statusHtml: `<span class="live">환승역 ${match.stopsAway}정거장 전 · 약 ${busEta}분 남음</span>`,
    };
  }

  // 내가 도착하기 전에 지나갈 선두차만 도로 위에 있고, 내가 탈 차는 아직 기점 출발 전인 경우
  if (upcoming.length > 0) {
    const lead = upcoming[0];
    return {
      waitMin: avgWait,
      statusHtml: `<span class="dim">선두 ${lead.stopsAway}정거장 전(${Math.round(lead.etaMin)}분) · 내 차는 기점대기</span>`,
    };
  }

  return {
    waitMin: avgWait,
    statusHtml: `<span class="dim">기점 대기 중 (배차 ${interval2}분)</span>`,
  };
}

// 상위 후보 경로만 추려 계산 후 TOP 5만 렌더링
function getCoreRoutes() {
  if (!bundle) return [];
  return bundle.routes.filter((r) => r.origin.id === 858).slice(0, 8);
}

function render() {
  if (!bundle) return;
  const now = lastFetchedDate || new Date();

  const items = getCoreRoutes().map((r) => {
    const b1 = evalFirstBus(r);
    const arriveTrDrop = b1.etaMin + r.line1.drive_min;
    const arriveTrBoard = arriveTrDrop + r.transfer.walk_min;
    const b2 = evalTransferBus(r, arriveTrBoard);
    const totalMin = arriveTrBoard + b2.waitMin + r.line2.drive_min;

    return {
      r,
      b1,
      b2,
      arriveTrDrop: Math.round(arriveTrDrop),
      totalMin,
      etaClock: formatClock(now, totalMin),
    };
  });

  items.sort((a, b) => a.totalMin - b.totalMin);

  els.routeList.innerHTML = items
    .slice(0, 5)
    .map((it, idx) => renderCard(it, idx + 1))
    .join("");
}

// 심플 카드 HTML 생성
function renderCard(it, rank) {
  const { r, b1, b2, arriveTrDrop, totalMin, etaClock } = it;
  const sideLabel = r.origin.id === 858 ? "신가중 건너편(5188)" : "신가중 앞(5187)";

  const trMove = r.transfer.same_stop
    ? "내린자리 그대로"
    : `도보 ${r.transfer.walk_m}m 이동`;

  const moreStops =
    r.also_targets && r.also_targets.length > 1
      ? ` <span class="sub">(+${r.also_targets
          .slice(1)
          .map((t) => t.name.replace("조선대", ""))
          .join("·")})</span>`
      : "";

  return `
    <article class="card ${rank === 1 ? "top1" : ""}">
      <div class="card-top">
        <div class="route-main">
          <span class="rank">${rank}위</span>
          <span class="${busClass(r.line1.line_name)}">${r.line1.line_name}</span>
          <span class="arrow">→</span>
          <span class="${busClass(r.line2.line_name)}">${r.line2.line_name}</span>
        </div>
        <div class="eta">
          <span class="eta-time">${etaClock} 도착</span>
          <span class="eta-min">(${Math.round(totalMin)}분)</span>
        </div>
      </div>

      <div class="rows">
        <div class="row">
          <span class="tag">승차</span>
          <div class="row-body">
            <div class="place-line">${sideLabel} · <strong>${r.line1.line_name}번</strong></div>
            <div class="status-line">
              ${b1.statusHtml}
              <span class="sep">|</span>
              <span class="sub">환승역까지 ${r.line1.stops_count}정거장 (${arriveTrDrop}분 뒤 도착)</span>
            </div>
          </div>
        </div>

        <div class="row">
          <span class="tag">환승</span>
          <div class="row-body">
            <div class="place-line">${r.transfer.drop.name} <span class="sub">(${trMove})</span> · <strong>${r.line2.line_name}번</strong></div>
            <div class="status-line">${b2.statusHtml}</div>
          </div>
        </div>

        <div class="row">
          <span class="tag">하차</span>
          <div class="row-body">
            <div class="place-line"><strong>${r.dest.name}</strong>${moreStops}</div>
            <div class="status-line"><span class="sub">${r.line2.stops_count}정거장 이동 (약 ${Math.round(r.line2.drive_min)}분)</span></div>
          </div>
        </div>
      </div>
    </article>
  `;
}

// 실시간 데이터 호출 (호출량 최소화 + 45초 내 연타 보호)
async function fetchRealtime(isManual = false) {
  if (!bundle) return;

  if (isManual && lastFetchedDate) {
    const elapsedSec = Math.floor((Date.now() - lastFetchedDate.getTime()) / 1000);
    if (elapsedSec < 45) {
      els.statusText.textContent = `최근 조회 완료 (${45 - elapsedSec}초 후 재조회 가능 · 한도 보호)`;
      return;
    }
  }

  els.refreshBtn.disabled = true;
  els.refreshBtn.textContent = "조회중";
  els.errorBox.style.display = "none";

  try {
    const core = getCoreRoutes();
    const l1 = Array.from(new Set(core.map((r) => r.line1.line_id))).join(",");
    const l2 = Array.from(new Set(core.map((r) => r.line2.line_id))).join(",");
    const resp = await fetch(`/api/realtime?stops=858&l1=${l1}&l2=${l2}`);
    const data = await resp.json();
    if (!data.ok) throw new Error(data.error || "API 오류");

    realtimeData = data;
    lastFetchedDate = new Date();
    const hh = String(lastFetchedDate.getHours()).padStart(2, "0");
    const mm = String(lastFetchedDate.getMinutes()).padStart(2, "0");
    const ss = String(lastFetchedDate.getSeconds()).padStart(2, "0");
    els.statusText.textContent = `${hh}:${mm}:${ss} 기준 · 상위 5순위 (5분 미만 차 제외)`;

    if (data.errors && data.errors.length > 0) {
      els.errorBox.textContent = `일일 호출한도 초과 또는 지연 (평시 배차로 보완 표시 중)`;
      els.errorBox.style.display = "block";
    }
    render();
  } catch (e) {
    els.errorBox.textContent = `실시간 조회 실패(평시 배차로 표시): ${e.message}`;
    els.errorBox.style.display = "block";
    render();
  } finally {
    els.refreshBtn.disabled = false;
    els.refreshBtn.textContent = "새로고침";
  }
}

async function boot() {
  els.refreshBtn.addEventListener("click", () => fetchRealtime(true));
  const resp = await fetch("/routes_bundle.json");
  bundle = await resp.json();
  render();
  await fetchRealtime(false);
}

boot();
