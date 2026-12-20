const byId = id => document.getElementById(id);
const categories = {general_waste: 'General', paper: 'Paper', plastic: 'Plastic'};
const materials = {general_waste: 'Brown', paper: 'Paper / white', plastic: 'Blue cap'};
const cups = {general_waste: '1', paper: '2', plastic: '3'};

export function setupPlanner(studio, api, switchTab) {
  const goal = byId('plan-goal'), execute = byId('plan-execute');
  const start = byId('plan-start'), stop = byId('plan-stop');
  const slides = byId('plan-slides');
  let state, loading = false, posting = false, version = 0, slide = 0, lastEvents = '';
  let requestError = '', offline = false, supervisor = null;
  const compare = byId('plan-double');

  byId('open-planner').onclick = () => switchTab('planner');
  for (const [id, name] of Object.entries(categories)) {
    const card = document.createElement('div'), title = document.createElement('strong');
    title.textContent = `${cups[id]} · ${name}`;
    card.append(title, materials[id]);
    byId('cup-selects').append(card);
  }

  function showSlide() {
    const s = state || {};
    const content = [
      ['Observe', 'Find loose waste', s.summary || 'Use a wide view of the table and all three cup openings. A close-up can identify an item, but cannot confirm a clean table.'],
      ['Sort', 'Overhead · left to right', Object.entries(categories).map(([id, name]) =>
        `${cups[id]} ${name} · ${materials[id]}`).join('   /   ')],
      ['Verify', `${s.sorted?.length || 0} placements verified`, s.phase === 'Complete' ?
        'Two new full-table frames confirm the table is clear.' : 'Check the assigned cup after every move. Repeat until two full-table views show no loose waste.'],
    ];
    const [title, heading, copy] = content[slide];
    byId('slide-index').textContent = `0${slide+1} / 03    ${title}`;
    byId('slide-heading').textContent = heading;
    byId('slide-copy').textContent = copy;
    slides.querySelectorAll('i').forEach((dot,i) => dot.classList.toggle('on', i === slide));
  }
  const turn = delta => { slide = (slide + delta + 3) % 3; showSlide(); };
  byId('slide-prev').onclick = () => turn(-1);
  byId('slide-next').onclick = () => turn(1);
  slides.onkeydown = event => {
    if (event.key === 'ArrowLeft') turn(-1);
    if (event.key === 'ArrowRight') turn(1);
  };
  showSlide();

  function render() {
    const s = state;
    byId('plan-error').textContent = requestError;
    if (!s) return;
    const locked = s.active || posting;
    const rig = s.camera_rig;
    const multi = studio.robotId === rig?.robot || (s.station?.three_view && s.station.robot === studio.robotId);
    const camera = multi ? rig.cameras.overhead : studio.pinnedCamera;
    const required = multi ? Object.values(rig.cameras) : [camera];
    const ready = studio.robotId && required.every(name => studio.bootstrap?.cameras?.some(c => c.name === name && c.available !== false));
    const config = s.missing.length ? s.missing.join(', ') : '';
    const issue = config || (!ready ? (multi ? 'Overhead, worm’s-eye and wrist must all be available.' : 'Select a RUA camera with JPEG access in Main Frame.') : '');
    goal.disabled = byId('plan-cups').disabled = locked;
    byId('robot-select').disabled = byId('spotlight-cam-select').disabled = byId('arm-select').disabled = locked;
    byId('spotlight-media-slot').inert = locked;
    const station = s.station;
    const match = station && station.robot === studio.robotId && station.camera === camera && station.arm === studio.armName;
    const healthy = studio.health?.overall_status === 'ok' && studio.heldConnection?.connected &&
      studio.robotState?.arms?.find(arm => arm.arm === studio.armName)?.mode === 'holding' && !studio.interactiveRunId;
    const untimed = multi && s.robot === studio.robotId && !!s.timing_issue;
    const canMove = s.policy_installed && match && healthy && !issue && !offline && !untimed;
    if (s.active || !canMove) execute.checked = false;
    byId('plan-arm').hidden = !canMove || s.active;
    execute.disabled = locked || !canMove;
    byId('plan-compare').hidden = execute.checked || s.active;
    compare.disabled = locked;
    const authorized = s.active ? s.execute : execute.checked;
    byId('plan-policy').textContent = authorized ? 'Supervised sorting' : 'Vision only';
    byId('plan-policy').classList.toggle('armed', !!authorized);
    byId('plan-action').textContent = execute.checked ? 'Authorize & sort' : 'Inspect table';
    start.classList.toggle('armed', execute.checked);
    for (const tab of document.querySelectorAll('[data-control-tab="joints"],[data-control-tab="cartesian"]')) {
      tab.disabled = !!(s.active && s.execute);
    }
    byId('plan-model').title = `Planner model: ${s.model}`;
    byId('plan-camera').textContent = multi ? 'Overhead + worm’s-eye + wrist' : (s.active ? s.camera : camera) || 'No camera';
    byId('plan-phase').textContent = offline ? 'Offline' : s.phase;
    byId('plan-phase').dataset.phase = s.phase;
    byId('open-planner').classList.toggle('running', s.active);
    const reason = untimed ? 'Inspection only · ' + s.timing_issue : !station ? 'Motion locked · No calibrated station loaded.' : !match ?
      'Motion locked · Select the calibrated robot, arm and camera.' : !healthy ?
      'Motion locked · Check Health, session and arm readiness.' : 'Motion requires authorization for each run.';
    byId('plan-note').textContent = s.active ? (s.execute ?
      'Keep this tab visible. Stop planner cancels the run; E-STOP stops the arm.' : 'Inspecting camera frames in a new planner thread. No motion.') :
      issue || (execute.checked ? 'This run can move the arm. Keep this tab visible and the workspace clear.' :
      'New planner thread with live frames. ' + reason);
    start.hidden = s.active;
    stop.hidden = !s.active;
    stop.disabled = posting || s.phase === 'Stopping';
    start.disabled = locked || offline || !!issue || !goal.value.trim();
    byId('plan-progress').querySelectorAll('span').forEach(step => {
      step.classList.toggle('current', step.textContent === s.phase || s.phase === 'Complete');
    });
    byId('plan-result').hidden = !s.frame;
    if (s.frame) {
      const img = byId('plan-image'), box = byId('plan-box'), t = s.target;
      const url = `/api/planner/${s.id}/${s.frame}.jpg`;
      if (img.getAttribute('src') !== url) {
        img.hidden = true;
        img.onload = () => { img.hidden = false; };
        img.onerror = () => { img.alt = 'Frame unavailable'; img.hidden = false; };
        img.src = url;
      }
      byId('plan-views').hidden = !s.views;
      for (const role of ['wormeye','wrist']) {
        const still = byId('plan-'+role);
        const source = `/api/planner/${s.id}/${s.frame}-${role}.jpg`;
        if (s.views && still.getAttribute('src') !== source) {
          still.hidden = true;
          still.onload = () => { still.hidden = false; };
          still.src = source;
        }
      }
      byId('plan-frame-label').textContent = `Frame ${s.frame} · ${s.camera}`;
      byId('plan-coverage').textContent = s.cups_visible == null ? 'Analyzing' : `${s.cups_visible}/3 cups · ${s.full_table ? 'Full' : 'Partial'} view`;
      byId('plan-label').textContent = t ? `${t.label} → ${t.cup} ${categories[t.category]} · ${Math.round(t.confidence * 100)}%` : '';
      byId('plan-summary').textContent = s.summary || (s.active ? 'Waiting for vision analysis…' : 'No analysis received.');
      box.hidden = byId('plan-data').hidden = !t;
      byId('plan-json').textContent = t ? JSON.stringify(t, null, 2) : '';
      if (t) {
        const [l, top, r, b] = t.box;
        Object.assign(box.style, {left:`${l*100}%`, top:`${top*100}%`, width:`${(r-l)*100}%`, height:`${(b-top)*100}%`});
      }
    }
    const checks = [];
    if (s.timing_issue) checks.push(`Inspection only · ${s.timing_issue}`);
    if (s.partial_rims) {
      const found = Object.entries(s.partial_rims).filter(([,v]) => v.centre_px).map(([k]) => k);
      checks.push(`Partial rims · ${found.length ? 'cup ' + found.join(', ') : 'insufficient edges'} · inspection only`);
    }
    if (s.view_checks) checks.push(['overhead','wormeye','wrist'].map(k => `${k}: ${s.view_checks[k] || 'unknown'}`).join(' · '));
    if (s.outline) checks.push(`Bundle · ${s.outline.detail}`);
    if (s.consistent) checks.push('Planner · Two views agree on the target.');
    if (s.policy_result) {
      const result = s.policy_result;
      checks.push(`Bundle · ${result.phase}` + (result.attempts == null ? '' : ` · ${result.attempts} attempts`));
    }
    if (s.verification) checks.push(`Cup ${s.verification.cup} · ${s.verification.verdict} · ${s.verification.evidence}`);
    if (s.rechecks) checks.push(`Visual recheck ${s.rechecks} of ${s.max_rechecks}`);
    if (s.phase === 'Paused') checks.push(s.events.at(-1)?.[1]);
    const summary = checks.join('\n');
    if (byId('plan-checks').textContent !== summary) byId('plan-checks').textContent = summary;
    byId('plan-count').textContent = `${s.sorted.length} verified` + (s.actions ? ` / ${s.actions} dispatched` : '');
    const thread = byId('plan-thread');
    thread.hidden = !s.thread;
    if (s.thread) {
      thread.textContent = `Thread · ${s.thread.slice(0,8)}`;
      thread.title = s.thread;
    }
    const key = `${s.id}/${s.events.length}`;
    if (lastEvents !== key) {
      lastEvents = key;
      const events = byId('plan-events');
      events.replaceChildren();
      if (!s.events.length) events.textContent = 'Start a thread to see each observation and decision.';
      for (const [phase,text] of [...s.events].reverse()) {
        const row = document.createElement('div'), title = document.createElement('strong');
        title.textContent = phase;
        row.append(title,text);
        events.append(row);
      }
      events.scrollTop = 0;
    }
    showSlide();
  }

  async function sync(path='', body) {
    if (posting || (!path && loading)) return;
    if (path) { posting = true; version++; requestError = ''; render(); }
    else loading = true;
    const ticket = version;
    try {
      const renew = !path && state?.active && state.execute && supervisor &&
        state.phase !== 'Stopping' && !document.hidden && document.body.classList.contains('planning');
      const next = renew ? await api('/api/planner/supervise', {method:'POST',body:{id:state.id,supervisor}}) :
        await api('/api/planner' + path, path ? {method:'POST',body} : {});
      if (ticket !== version) return;
      if (offline || path) requestError = '';
      offline = false;
      if (next.id && next.id !== state?.id) {
        goal.value = next.goal;
        execute.checked = false;
      }
      state = next;
      if (!next.active || !next.execute) supervisor = null;
    } catch (err) {
      if (ticket !== version) return;
      if (path === '/start' || err.message.includes('Supervision expired')) supervisor = null;
      offline = !path;
      requestError = err.message;
    } finally {
      if (path) posting = false;
      else loading = false;
      render();
    }
  }
  byId('plan-form').onsubmit = event => {
    event.preventDefault();
    if (start.disabled) return;
    if (execute.checked && !window.confirm('Run the sorting policy on the connected arm? Stay at E-STOP and keep this tab visible.')) return;
    supervisor = execute.checked ? crypto.randomUUID() : null;
    const rig = state.camera_rig;
    const camera = studio.robotId === rig?.robot || (state.station?.three_view && state.station.robot === studio.robotId)
      ? rig.cameras.overhead : studio.pinnedCamera;
    sync('/start', {goal:goal.value, robot:studio.robotId, camera, arm:studio.armName,
      cups, execute:execute.checked, supervisor, double_check:compare.checked});
  };
  stop.onclick = () => { supervisor = null; sync('/stop', {id:state.id}); };
  function stopIfSupervising() {
    if (supervisor && state?.active && state.execute) {
      supervisor = null;
      fetch('/api/planner/stop', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({id:state.id}), keepalive:true}).catch(() => {});
    }
  }
  window.addEventListener('pagehide', stopIfSupervising);
  document.addEventListener('visibilitychange', () => { if (document.hidden) stopIfSupervising(); });
  goal.oninput = execute.onchange = render;
  for (const selector of ['spotlight-cam-select', 'robot-select']) {
    byId(selector).addEventListener('change', () => {
      execute.checked = false;
      render();
    });
  }
  sync();
  setInterval(() => {
    if (state?.active || (document.body.classList.contains('planning') && !document.hidden)) sync();
  }, 850);
}
