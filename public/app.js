// 신가중 -> 조선대 초간결 실시간 최단동선 스크립트
// - 5분 미만 출발차 자동 제외 (조회 시점 기준 스냅샷 확정)
// - 유령 버스(미운행 추정치) 역전 차단
// - 근거리 환승 실제 도착시간 일치 / 원거리 환승 평균대기 명시
// - API 추가 호출 없는 실시간 카운트다운 및 경과 시간 표시

const MIN_CATCH_MIN = 5; // 조회 시점에 5분 미만 남은 출발 버스는 제외

let bundle = null;
let realtimeData = null;
let lastFetchedDate = null;
let snapshotItems = []; // 조회 시점에 확정된 상위 경로 스냅샷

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

// 1번 버스(신가중 승차) 실시간 도착 평가 (유령 버스 역전 방지 적용)
function evalFirstBus(route) {
  const stopId = String(route.origin.id);
  const lineId = Number(route.line1.line_id);
  const seg1 = bundle.segments[route.line1.seg_key];
  const interval = Number(route.line1.run_interval || 12);
  // 기점에서 신가중까지의 물리적 최소 주행시간(분)
  const fromDepotMin = seg1 ? Number(seg1.stops[route.line1.board_idx]?.cum_min || 20) : 20;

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

    // 1) 5분 이상 남아 탈 수 있는 공식 도착예정 첫차
    if (rMin >= MIN_CATCH_MIN) {
      return {
        isLive: true,
        kind: "live_first",
        etaMin: rMin,
        stopsAway: rStop,
        skippedMin: null,
      };
    }

    // 2) 5분 미만이라 첫차 제외 -> 상류에서 실제로 주행 중인 다음 차 탐색
    const nextBus = upcoming.find((u) => u.etaMin >= Math.max(MIN_CATCH_MIN, rMin + 2.5));
    if (nextBus) {
      return {
        isLive: true,
        kind: "live_second",
        etaMin: Math.round(nextBus.etaMin),
        stopsAway: nextBus.stopsAway,
        skippedMin: rMin,
      };
    }

    // 3) 다음 차가 아직 기점 출발 전인 경우 -> 기점 주행시간을 반영해 역전 방지
    const estNext = Math.round(Math.max(fromDepotMin, rMin + interval));
    return {
      isLive: false,
      kind: "depot_after_skip",
      etaMin: estNext,
      stopsAway: null,
      skippedMin: rMin,
    };
  }

  // 4) arriveInfo에는 없지만 상류 구간에 주행 차량이 확인된 경우
  const catchable = upcoming.find((u) => u.etaMin >= MIN_CATCH_MIN);
  if (catchable) {
    return {
      isLive: true,
      kind: "live_loc",
      etaMin: Math.round(catchable.etaMin),
      stopsAway: catchable.stopsAway,
      skippedMin: null,
    };
  }

  // 5) 상류 구간에 주행 차량이 0대인 경우 -> 기점~신가중 최소 주행시간 + 평균대기로 보수 산출 (유령 역전 완벽 차단)
  const fallback = Math.round(fromDepotMin + interval * 0.5);
  return {
    isLive: false,
    kind: "no_bus",
    etaMin: fallback,
    stopsAway: null,
    skippedMin: null,
  };
}

// 2번 버스(환승역 승차) 평가 (근거리 실제 도착시간 일치 / 원거리 평균대기 명시)
function evalTransferBus(route, myArriveAtTransferMin) {
  const line2Id = String(route.line2.line_id);
  const seg2 = bundle.segments[route.line2.seg_key];
  const interval2 = Number(route.line2.run_interval || 15);
  const avgWait = Math.round((interval2 / 2.0) * 10) / 10;

  const locs = realtimeData?.locations?.[line2Id] || [];
  const upcoming = getUpcomingBuses(seg2, route.line2.board_idx, locs);

  // [근거리 환승역: 22분 이내 도착] 상류 주행 차량이 있으면 실제 도착 예정 시간을 총 도착 시각에 그대로 반영
  if (myArriveAtTransferMin <= 22) {
    const match = upcoming.find(
      (u) =>
        u.etaMin >= myArriveAtTransferMin + 1.5 &&
        u.etaMin - myArriveAtTransferMin <= interval2 * 1.6
    );
    if (match) {
      const busEta = Math.round(match.etaMin);
      const waitMin = Math.max(1.5, busEta - myArriveAtTransferMin);
      return {
        kind: "near_live",
        waitMin,
        busEtaMin: busEta,
        stopsAway: match.stopsAway,
        avgWait,
        interval2,
      };
    }
  }

  // [원거리 환승역(>22분) 또는 매칭 차량 기점 대기] 평균대기를 적용하고 선두차 현황과 평균대기 분수를 투명하게 표시
  if (upcoming.length > 0) {
    const lead = upcoming[0];
    return {
      kind: "avg_with_lead",
      waitMin: avgWait,
      leadEtaMin: Math.round(lead.etaMin),
      leadStopsAway: lead.stopsAway,
      avgWait,
      interval2,
    };
  }

  return {
    kind: "avg_depot",
    waitMin: avgWait,
    avgWait,
    interval2,
  };
}

// 상위 후보 경로 추출
function getCoreRoutes() {
  if (!bundle) return [];
  return bundle.routes.filter((r) => r.origin.id === 858).slice(0, 8);
}

// 조회 시점 기준으로 상위 5개 경로 스냅샷 확정
function buildSnapshot() {
  if (!bundle) return;
  const baseDate = lastFetchedDate || new Date();

  const evaluated = getCoreRoutes().map((r) => {
    const b1 = evalFirstBus(r);
    const arriveTrDrop = b1.etaMin + r.line1.drive_min;
    const arriveTrBoard = arriveTrDrop + r.transfer.walk_min;
    const b2 = evalTransferBus(r, arriveTrBoard);
    const totalMin = arriveTrBoard + b2.waitMin + r.line2.drive_min;

    return {
      r,
      b1,
      b2,
      arriveTrDrop,
      totalMin,
      etaClock: formatClock(baseDate, totalMin),
    };
  });

  // 1순위: 실제 운행 차량이 확인된 경로(isLive=true) 우선, 2순위: 총 도착시간 최단 순
  evaluated.sort((a, b) => {
    if (a.b1.isLive !== b.b1.isLive) {
      return a.b1.isLive ? -1 : 1;
    }
    return a.totalMin - b.totalMin;
  });

  snapshotItems = evaluated.slice(0, 5);
}

// 경과 시간(분)을 반영해 스냅샷 카운트다운 렌더링 (API 추가 호출 없음)
function renderCountdown() {
  if (!bundle || snapshotItems.length === 0) return;

  const elapsedMs = lastFetchedDate ? Math.max(0, Date.now() - lastFetchedDate.getTime()) : 0;
  const elapsedMin = elapsedMs / 60000;
  const elapsedWholeMin = Math.floor(elapsedMin);

  if (lastFetchedDate && (!els.errorBox.style.display || els.errorBox.style.display === "none")) {
    const hh = String(lastFetchedDate.getHours()).padStart(2, "0");
    const mm = String(lastFetchedDate.getMinutes()).padStart(2, "0");
    const agoTxt = elapsedWholeMin === 0 ? "방금 조회" : `${elapsedWholeMin}분 지남 · 자동 차감 중`;
    els.statusText.textContent = `${hh}:${mm} 기준 (${agoTxt}) · 5분 미만 차 제외`;
  }

  els.routeList.innerHTML = snapshotItems
    .map((it, idx) => renderCard(it, idx + 1, elapsedMin))
    .join("");
}

// 경과 시간이 반영된 1번 버스 상태 문구 생성
function formatB1Status(b1, elapsedMin) {
  const rem = Math.max(0, Math.round(b1.etaMin - elapsedMin));
  const remTxt = rem === 0 ? "곧 도착/통과" : `${rem}분 남음`;

  if (b1.kind === "live_first" || b1.kind === "live_loc") {
    return `<span class="live">${b1.stopsAway}정거장 전 · ${remTxt}</span>`;
  }
  if (b1.kind === "live_second") {
    return `<span class="warn">${b1.stopsAway}정거장 전 · 약 ${remTxt}</span> <span class="sub">(${b1.skippedMin}분차 제외)</span>`;
  }
  if (b1.kind === "depot_after_skip") {
    return `<span class="dim">기점대기 · 최소 ${rem}분↑ 추정</span> <span class="sub">(${b1.skippedMin}분차 제외)</span>`;
  }
  return `<span class="dim">접근차량 없음 · 최소 ${rem}분↑ 추정</span>`;
}

// 경과 시간이 반영된 2번 환승 버스 상태 문구 생성
function formatB2Status(b2, elapsedMin) {
  if (b2.kind === "near_live") {
    const rem = Math.max(0, Math.round(b2.busEtaMin - elapsedMin));
    const remTxt = rem === 0 ? "환승역 도착/통과" : `약 ${rem}분 남음`;
    return `<span class="live">환승역 ${b2.stopsAway}정거장 전 · ${remTxt}</span> <span class="sub">(대기 약 ${Math.round(b2.waitMin)}분)</span>`;
  }
  if (b2.kind === "avg_with_lead") {
    const leadRem = Math.max(0, Math.round(b2.leadEtaMin - elapsedMin));
    const leadTxt = leadRem === 0 ? "선두차 통과중" : `선두 ${b2.leadStopsAway}정거장 전(${leadRem}분)`;
    return `<span class="dim">${leadTxt} · 평균대기 ${b2.avgWait}분 반영</span>`;
  }
  return `<span class="dim">기점대기 · 평균대기 ${b2.avgWait}분 반영 (배차 ${b2.interval2}분)</span>`;
}

// 심플 카드 HTML 생성
function renderCard(it, rank, elapsedMin) {
  const { r, b1, b2, arriveTrDrop, totalMin, etaClock } = it;
  const sideLabel = r.origin.id === 858 ? "신가중 건너편(5188)" : "신가중 앞(5187)";
  const trMove = r.transfer.same_stop ? "내린자리 그대로" : `도보 ${r.transfer.walk_m}m 이동`;

  const remainTotal = Math.max(1, Math.round(totalMin - elapsedMin));
  const remainTrArrive = Math.max(1, Math.round(arriveTrDrop - elapsedMin));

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
          <span class="eta-min">(${remainTotal}분)</span>
        </div>
      </div>

      <div class="rows">
        <div class="row">
          <span class="tag">승차</span>
          <div class="row-body">
            <div class="place-line">${sideLabel} · <strong>${r.line1.line_name}번</strong></div>
            <div class="status-line">
              ${formatB1Status(b1, elapsedMin)}
              <span class="sep">|</span>
              <span class="sub">환승역까지 ${r.line1.stops_count}정거장 (${remainTrArrive}분 뒤 도착)</span>
            </div>
          </div>
        </div>

        <div class="row">
          <span class="tag">환승</span>
          <div class="row-body">
            <div class="place-line">${r.transfer.drop.name} <span class="sub">(${trMove})</span> · <strong>${r.line2.line_name}번</strong></div>
            <div class="status-line">${formatB2Status(b2, elapsedMin)}</div>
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

    if (data.errors && data.errors.length > 0) {
      els.errorBox.textContent = `일일 호출한도 초과 또는 지연 (평시 배차로 보완 표시 중)`;
      els.errorBox.style.display = "block";
    }

    buildSnapshot();
    renderCountdown();
  } catch (e) {
    els.errorBox.textContent = `실시간 조회 실패(평시 배차로 표시): ${e.message}`;
    els.errorBox.style.display = "block";
    if (!lastFetchedDate) lastFetchedDate = new Date();
    buildSnapshot();
    renderCountdown();
  } finally {
    els.refreshBtn.disabled = false;
    els.refreshBtn.textContent = "새로고침";
  }
}

async function boot() {
  els.refreshBtn.addEventListener("click", () => fetchRealtime(true));

  // 15초마다 및 휴대폰 화면 잠금 해제 시 API 호출 없이 경과시간 카운트다운 갱신
  setInterval(renderCountdown, 15000);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      renderCountdown();
    }
  });

  const resp = await fetch("/routes_bundle.json");
  bundle = await resp.json();
  await fetchRealtime(false);
}

boot();
