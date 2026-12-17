/* [fork-only: doc_decision] Decision 2 레이더·검증 배지·⚙ 설정 섹션.
   대시보드 코어 스크립트와 분리된 별도 <script> 로 주입된다. DOM API(createElement·textContent)만 쓴다. */
(function () {
  'use strict';
  if (window.lookoutForkDocDecision) return;
  window.lookoutForkDocDecision = true;

  var API = '/api/fork/doc-decision';
  var HEADERS = { 'X-Lookout-Action': '1', 'Content-Type': 'application/json' };
  var STATE_TTL_MS = 30000;
  var RISK_KO = {
    cross_doc_contradiction: '문서 간 충돌',
    missing_contract: '구현 계약 누락',
    state_or_logic_error: '상태·논리 결함',
    untestable_spec: '검증 불가 시나리오',
    stale_or_nongoal_drift: '옛 내용·비목표 잔존',
    ready_no_major_risk: '주요 위험 없음',
    unknown: '분류 불명'
  };
  var AXIS_KO = {
    q_internal_contradiction: '내부·교차 문서 모순',
    q_nongoal_leak: '비목표 누수',
    q_agent_branch_ambiguity: '미결정 분기',
    q_missing_key_contract: '키·계약 누락',
    q_state_transition_gap: '상태 전이 공백',
    q_error_edge_gap: '오류·경계 공백',
    q_untestable_ac: '검증 불가 AC',
    q_stale_artifact_drift: '옛 산출물 잔존',
    q_migration_compat_gap: '이관·호환 공백',
    q_ungrounded_assumption: '미확정 가정'
  };
  var REASON_KO = {
    ok: '사용 중', disabled: '꺼짐', missing_vertex_project: 'Vertex 프로젝트 미설정', unsupported_backend: '지원하지 않는 백엔드'
  };

  var busy = false;
  var scheduled = false;
  var observer = null;
  var state = null;
  var stateAt = 0;
  var loading = false;
  var saving = false;
  var lastError = '';

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }
  function num(v) { return (typeof v === 'number' && Number.isFinite(v)) ? v : null; }
  function pct(v) { var n = num(v); return n === null ? '–' : Math.round(n * 100) + '%'; }
  function fix2(v) { var n = num(v); return n === null ? '–' : n.toFixed(2); }
  function when(ts) {
    var n = num(ts);
    if (n === null) return '–';
    try { return new Date(n * 1000).toLocaleString(); } catch (e) { return '–'; }
  }

  // ---- 카드 모달 판별 (피드백 모달 배제) ----
  function openCard(m) {
    var c = window._OPEN_MODAL_CARD;
    if (!c || c.id === undefined || c.id === null) return null;
    var mpr = m.querySelector('.mhead .mpr');
    if (!mpr || mpr.textContent !== '#' + c.pr) return null;
    var tb = m.querySelector('#triageBriefBody[data-card-id]');
    if (tb) return Number(tb.getAttribute('data-card-id')) === Number(c.id) ? c : null;
    var code = m.querySelector('.mhead .mmeta code');
    if (code && code.textContent === String(c.head || '-') && m.querySelector('.mbody')) return c;
    return null;
  }

  function renderRadar(m, c) {
    var body = m.querySelector('.mbody');
    if (!body) return;
    var old = body.querySelector('[data-fork-dd="radar"]');
    var r = c.doc_decision_radar;
    if (!r || typeof r !== 'object' || !c.head_sha || r.head_sha !== c.head_sha) {
      if (old) old.remove();
      return;
    }
    var sig = String(c.id) + ':' + String(num(r.ran_at_ts));
    if (old && old.getAttribute('data-sig') === sig) return;
    if (old) old.remove();

    var box = el('div', 'msec fdd-radar');
    box.setAttribute('data-fork-dd', 'radar');
    box.setAttribute('data-sig', sig);
    var head = el('div', 'lbl fdd-head');
    head.appendChild(el('span', 'fdd-title', 'D2 사전 레이더'));
    head.appendChild(el('span', 'fdd-risk', RISK_KO[r.primary_risk] || RISK_KO.unknown));
    if (r.summary_only) head.appendChild(el('span', 'fdd-chip', '대형 PR 요약 모드'));
    if (r.truncated) head.appendChild(el('span', 'fdd-chip fdd-warn', '절단 주의'));
    box.appendChild(head);

    var scores = el('div', 'fdd-scores');
    [['모순 심각도', r.contradiction_severity], ['에이전트 준비도', r.agent_readiness], ['검증 가능성', r.testability]]
      .forEach(function (p) { scores.appendChild(el('span', 'fdd-score', p[0] + ' ' + fix2(p[1]) + '/4')); });
    box.appendChild(scores);

    var list = el('ol', 'fdd-axes');
    (Array.isArray(r.top3_axes) ? r.top3_axes : []).slice(0, 3).forEach(function (a) {
      if (!a || !AXIS_KO[a.key]) return;
      list.appendChild(el('li', null, AXIS_KO[a.key] + ' · ' + pct(a.p)));
    });
    box.appendChild(list);

    var foot = '직전 실행 ' + when(r.ran_at_ts) + ' · 렌즈 ' + (r.lens_injected ? '주입됨' : '미주입') +
      (r.cached ? ' · 캐시' : '') + ' · 리뷰 프롬프트 보조 신호(게시 안 됨)';
    box.appendChild(el('div', 'fdd-foot', foot));
    body.insertBefore(box, body.firstChild);
  }

  function badgeText(e) {
    if (e.verdict === 'reject_fp') return 'D2: 기각 ' + pct(e.p_rej);
    if (e.verdict === 'confirm_blocking') return 'D2: 차단 ' + pct(e.p_blk);
    if (e.verdict === 'confirm_should_fix') return 'D2: 권장 · 차단 ' + pct(e.p_blk);
    return 'D2: 판정 불명';
  }

  function renderBadges(m, c) {
    var map = (c.doc_decision_verify && typeof c.doc_decision_verify === 'object') ? c.doc_decision_verify : null;
    if (!map || !c.head_sha) return;
    m.querySelectorAll('.finding[data-finding-id]').forEach(function (fe) {
      if (fe.querySelector('[data-fork-dd="badge"]')) return;
      var fid = Number(fe.getAttribute('data-finding-id'));
      if (!Number.isFinite(fid)) return;
      var e = map[String(fid)];
      if (!e || typeof e !== 'object' || e.head_sha !== c.head_sha) return;
      var holder = fe.querySelector('.meta') || fe;
      var wrap = el('span', 'fdd-badges');
      wrap.setAttribute('data-fork-dd', 'badge');
      var b = el('span', 'fdd-badge fdd-v-' + (e.verdict === 'reject_fp' ? 'rej' : e.verdict === 'confirm_blocking' ? 'blk' : 'sf'), badgeText(e));
      b.title = '근거 ' + pct(e.p_grounded) + ' · 오탐 규칙 ' + pct(e.p_false_alarm) + ' · 영향 ' + fix2(e.agent_impact) +
        '/4 · shadow 관측(결과에 반영 안 됨)' + (e.would_fast_reject ? ' · 향후 빠른 기각 후보' : '');
      wrap.appendChild(b);
      if (e.truncated) wrap.appendChild(el('span', 'fdd-badge fdd-warn', '절단 주의'));
      holder.appendChild(wrap);
    });
  }

  // ---- ⚙ 설정 섹션 ----
  function loadState(force) {
    if (loading) return;
    if (!force && state && (Date.now() - stateAt) < STATE_TTL_MS) return;
    loading = true;
    fetch(API, { method: 'GET', headers: HEADERS, credentials: 'same-origin' })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (res.ok && res.j && res.j.ok) { state = res.j; lastError = ''; } else { lastError = '상태를 불러오지 못했습니다'; }
      })
      .catch(function () { lastError = '상태를 불러오지 못했습니다'; })
      .then(function () { stateAt = Date.now(); loading = false; refreshSettings(true); });
  }

  function save(sec) {
    if (saving) return;
    var en = sec.querySelector('input[data-fdd="enabled"]');
    var vm = sec.querySelector('select[data-fdd="verify_mode"]');
    if (!en || !vm) return;
    saving = true;
    fetch(API, { method: 'POST', headers: HEADERS, credentials: 'same-origin',
      body: JSON.stringify({ enabled: !!en.checked, verify_mode: String(vm.value) }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (res.ok && res.j && res.j.ok) { state = res.j; lastError = '저장했습니다'; } else { lastError = '저장하지 못했습니다'; }
      })
      .catch(function () { lastError = '저장하지 못했습니다'; })
      .then(function () { stateAt = Date.now(); saving = false; refreshSettings(true); });
  }

  function buildSettings() {
    var sec = el('div', 'msec fdd-settings');
    sec.setAttribute('data-fork-dd', 'settings');
    sec.appendChild(el('div', 'lbl', 'Doc Decision 2 · 포크 전용 보조 계층'));
    if (!state) {
      sec.appendChild(el('div', 'fdd-foot', lastError || '불러오는 중…'));
      return sec;
    }
    var status = el('div', 'fdd-status');
    status.appendChild(el('span', 'fdd-chip' + (state.effective_enabled ? ' fdd-on' : ''), REASON_KO[state.reason] || String(state.reason || '')));
    status.appendChild(el('span', 'fdd-chip', state.ready ? '설정 준비됨' : '설정 미비'));
    if (num(state.auth_warned_at) !== null) status.appendChild(el('span', 'fdd-chip fdd-warn', '최근 인증 경고 ' + when(state.auth_warned_at)));
    if (state.last_status && state.last_status.ok === false) status.appendChild(el('span', 'fdd-chip fdd-warn', '최근 실패: ' + String(state.last_status.error || '')));
    sec.appendChild(status);

    var row1 = el('label', 'fdd-row');
    var cb = el('input');
    cb.type = 'checkbox';
    cb.setAttribute('data-fdd', 'enabled');
    cb.checked = !!state.enabled;
    row1.appendChild(cb);
    row1.appendChild(el('span', null, '사용 (Vertex AI 호출 · 리뷰당 최대 ' + String(num(state.deadline_sec) || 45) + '초)'));
    sec.appendChild(row1);

    var row2 = el('label', 'fdd-row');
    row2.appendChild(el('span', null, '검증 관측 모드'));
    var sel = el('select');
    sel.setAttribute('data-fdd', 'verify_mode');
    (Array.isArray(state.verify_modes) ? state.verify_modes : ['off', 'shadow']).forEach(function (v) {
      var o = el('option', null, v === 'shadow' ? 'shadow (관측만)' : 'off');
      o.value = String(v);
      if (v === state.verify_mode) o.selected = true;
      sel.appendChild(o);
    });
    row2.appendChild(sel);
    sec.appendChild(row2);

    var act = el('div', 'fdd-row');
    var btn = el('button', 'go', saving ? '저장 중…' : 'Doc Decision 저장');
    btn.type = 'button';
    btn.disabled = saving;
    btn.addEventListener('click', function (ev) { ev.stopPropagation(); save(sec); });
    act.appendChild(btn);
    if (lastError) act.appendChild(el('span', 'fdd-foot', lastError));
    sec.appendChild(act);
    return sec;
  }

  function refreshSettings(rebuild) {
    var m = document.getElementById('modal');
    if (!m || !m.querySelector('#setSave')) return;
    var body = m.querySelector('.mbody');
    if (!body) return;
    var old = body.querySelector('[data-fork-dd="settings"]');
    if (old && !rebuild) return;
    busy = true;
    try {
      if (old) old.remove();
      body.appendChild(buildSettings());
    } finally {
      if (observer) observer.takeRecords();
      busy = false;
    }
  }

  function apply() {
    scheduled = false;
    var m = document.getElementById('modal');
    if (!m) return;
    busy = true;
    try {
      if (m.querySelector('#setSave')) {
        if (!m.querySelector('[data-fork-dd="settings"]')) {
          lastError = '';
          var body = m.querySelector('.mbody');
          if (body) body.appendChild(buildSettings());
          loadState(false);
        }
        return;
      }
      var c = openCard(m);
      if (!c) return;
      renderRadar(m, c);
      renderBadges(m, c);
    } catch (e) {
      /* 포크 UI 오류는 조용히 무시한다 — 코어 화면을 막지 않는다 */
    } finally {
      // 자기 삽입으로 생긴 변경 기록은 버려 재진입 루프를 막는다.
      if (observer) observer.takeRecords();
      busy = false;
    }
  }

  function schedule() {
    if (busy || scheduled) return;
    scheduled = true;
    window.requestAnimationFrame(apply);
  }

  function start() {
    var m = document.getElementById('modal');
    if (!m || typeof MutationObserver !== 'function') return;
    observer = new MutationObserver(schedule);
    observer.observe(m, { childList: true, subtree: true });
    schedule();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
