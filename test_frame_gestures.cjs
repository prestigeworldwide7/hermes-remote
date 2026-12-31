// Offline browser-event harness: the panel's real view model and gesture code,
// run against a stub stage. No network, no desktop input.
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const html = require('node:fs').readFileSync(__dirname + '/index.html', 'utf8');
function part(a, b) {
  const start = html.indexOf(a), end = html.indexOf(b, start + a.length);
  assert.ok(start !== -1 && end !== -1, `missing panel section: ${a} → ${b}`);
  return html.slice(start, end);
}
// Stage 250 x 200 CSS px at the origin; Mac screen 1440 x 900 points.
// At fit the screen is 250 x 156.25, centred: 21.875 px of letterbox above and below.
function panel() {
  const handlers = {}, actions = [], said = [], marks = [], timers = [];
  const rect = {left:0, top:0, width:250, height:200};
  const stage = {getBoundingClientRect:()=>rect, addEventListener:(t,f)=>handlers[t]=f,
    setPointerCapture(){}, releasePointerCapture(){}};
  let frames = [], clock = 1000;
  const flush = () => { const q = frames; frames = []; q.forEach(f => f(clock += 16)); };
  const ctx = vm.createContext({
    Math, Number, Object, Date, Promise, stage,
    world:{style:{}}, cursorEl:{style:{}, hidden:true}, zfit:{hidden:true, addEventListener(){}}, zoomLevel:{},
    scrollHint:{hidden:true, textContent:''}, kbInput:{focus(){ ctx.focused = true; }},
    document:{addEventListener(){}}, navigator:{},
    performance:{now:()=>clock},
    requestAnimationFrame:f=>frames.push(f), cancelAnimationFrame(){ frames = []; },
    setTimeout:(f,ms)=>{ timers.push({f,ms}); return timers.length; }, clearTimeout:id=>{ if (timers[id-1]) timers[id-1].f = null; },
    requestFrame(){ ctx.frameRequests = (ctx.frameRequests || 0) + 1; },
    post:(_,p)=>{ actions.push(JSON.parse(JSON.stringify(p))); return Promise.resolve({ok:true}); },  // plain objects from this realm
    say:t=>{ if (t) said.push(t); }, kbFieldAt:()=>null, kbRaise(){},
    syncMods(){ ctx.synced = (ctx.synced || 0) + 1; },
    ripple(){}, clearMarks(){ marks.length = 0; }, markAt:c=>{ marks.push(c); return {style:{}}; }, dragLine(){ marks.push('dragline'); },
  });
  // The page's real state flags, guard, geometry and gestures.
  vm.runInContext(part('  var captureId =', '  var pollTimers') +
    part('  function canDrive()', '  function discardInput()') +
    part('  /* ---- view model', '  /* ---- frame feed') +
    part('  /* ---- gestures', '  /* ---- zoom controls'), ctx);
  ctx.control = {mode:'human'};
  Object.assign(ctx, {captureId:'cap', frameW:1440, frameH:900});
  const event = (t,x,y,id=1,extra={}) => handlers['pointer'+t](Object.assign(
    {target:{closest:()=>null}, pointerType:'touch', clientX:x, clientY:y, pointerId:id, preventDefault(){}}, extra));
  const hold = () => timers.filter(t => t.f && t.ms === 500).forEach(t => { const f = t.f; t.f = null; f(); });
  const tick = ms => { clock += ms; };
  const idle = ms => timers.filter(t => t.f && t.ms === ms).forEach(t => { const f = t.f; t.f = null; f(); });
  return {ctx, actions, said, marks, event, flush, hold, tick, idle};
}
const near = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) < eps, `${a} !~ ${b}`);

test('a tap clicks the screen point under the finger, in the pixels of the live capture', () => {
  const {actions, event} = panel();
  event('down',125,100); event('up',125,100);
  assert.deepEqual(actions, [{action:'click', scope:'desktop', x:720, y:450, capture_id:'cap'}]);
});
test('without usable capture metadata a tap is sent in screen points, never raw pixels', () => {
  for (const [id,w] of [['',1440],['capture',0]]) {
    const {ctx, actions, event} = panel(); ctx.captureId = id; ctx.frameW = w;
    event('down',125,100); event('up',125,100);
    assert.deepEqual(actions, [{action:'click_at', scope:'desktop', x:720, y:450}]);
  }
});
test('a tap on the letterbox is not a click and says so', () => {
  const {actions, said, event} = panel();
  event('down',125,10); event('up',125,10);
  assert.deepEqual(actions, []); assert.match(said[0], /outside the Mac screen/);
});
for (const z of [1,2]) test(`touch jitter at ${z}x is one tap and does not move the view`, () => {
  const {ctx, actions, event} = panel(); ctx.zoom = z;
  const before = [ctx.viewCx, ctx.viewCy];
  event('down',100,100); event('move',104,103); event('up',104,103);
  assert.deepEqual([ctx.viewCx, ctx.viewCy], before);
  assert.deepEqual(actions.map(a => a.action), ['click']);
});
test('a tap maps through the zoomed, panned view exactly — no frame has to arrive first', () => {
  const {ctx, actions, event} = panel(); ctx.zoom = 4; ctx.viewCx = 400; ctx.viewCy = 300;
  const k = ctx.viewScale();
  event('down',25,60); event('up',25,60);
  assert.deepEqual([actions[0].x, actions[0].y], [Math.round(400 + (25-125)/k), Math.round(300 + (60-100)/k)]);
});
test('pinch zooms at once, keeps the pinched point under the fingers, and never clicks', () => {
  const {ctx, actions, event, flush} = panel();
  event('down',60,100); event('down',140,100,2);
  const anchor = {...ctx.screenAt(100,100)};
  event('move',20,100,1); event('move',180,100,2); flush();
  assert.ok(ctx.zoom > 1.5, 'zoomed without waiting for the network');
  const now = ctx.screenAt(100,100);
  near(now.x, anchor.x, 1e-4); near(now.y, anchor.y, 1e-4);
  assert.match(ctx.world.style.transform, /scale\(/);
  event('up',20,100,1); event('up',180,100,2);
  assert.deepEqual(actions, []);
  assert.ok(ctx.frameRequests > 0, 'sharp pixels are requested once the view rests');
});
test('pinching out past fit rubber-bands and springs back to the whole screen', () => {
  const {ctx, event, flush} = panel();
  event('down',20,100); event('down',180,100,2);
  event('move',80,100,1); event('move',120,100,2); flush();
  assert.ok(ctx.zoom < 1 && ctx.zoom >= 0.6);
  event('up',80,100,1); event('up',120,100,2);
  assert.equal(ctx.zoom, 1); near(ctx.viewCx, 720); near(ctx.viewCy, 450);
});
test('two-finger travel moves the view by the finger distance and tolerates spacing jitter', () => {
  for (const [dx,dy] of [[22,0],[-22,0],[0,18],[0,-18],[20,-15]]) {
    const {ctx, event, flush, actions} = panel(); ctx.zoom = 3; ctx.viewCx = 800; ctx.viewCy = 460;
    const k = ctx.viewScale();
    event('down',50,70); event('down',150,70,2);
    event('move',50+dx-1,70+dy); event('move',150+dx+1,70+dy,2); flush();
    assert.equal(ctx.zoom, 3);
    near(ctx.viewCx, 800 - dx/k, 1e-4); near(ctx.viewCy, 460 - dy/k, 1e-4);
    event('up',50+dx-1,70+dy); event('up',150+dx+1,70+dy,2); assert.deepEqual(actions, []);
  }
});
test('one finger moves a zoomed view with the finger and never touches the desktop', () => {
  const {ctx, actions, event, tick} = panel(); ctx.zoom = 3; ctx.viewCx = 800; ctx.viewCy = 460;
  const k = ctx.viewScale();
  event('down',100,100); event('move',112,100); event('move',142,100); tick(200); event('up',142,100);
  near(ctx.viewCx, 800 - 30/k, 1e-4);
  assert.deepEqual(actions, []);
});
test('a pan past the edge rubber-bands, then rests exactly on the edge', () => {
  const {ctx, event, tick} = panel(); ctx.zoom = 3; ctx.clampView();
  ctx.viewCx = ctx.viewSize().w / 2;                 // already at the left edge
  const edge = ctx.viewCx;
  event('down',50,100); event('move',50,115); event('move',90,160);   // mostly downwards, some rightwards pull
  assert.ok(ctx.viewCx < edge, 'follows the finger a little past the edge');
  tick(200); event('up',90,160);
  near(ctx.viewCx, edge);
});
test('a flick keeps the view gliding, then it stops', () => {
  const {ctx, event, flush, tick} = panel(); ctx.zoom = 4; ctx.viewCx = 900; ctx.viewCy = 450;
  event('down',200,100); tick(16); event('move',180,100); tick(16); event('move',150,100); tick(16); event('move',120,100); event('up',120,100);
  const released = ctx.viewCx;
  for (let i = 0; i < 400; i++) flush();
  assert.ok(ctx.viewCx > released + 20, 'kept moving after release');
  assert.equal(ctx.momentum, 0);
});
test('where the view cannot move, a swipe scrolls the Mac under the finger instead', () => {
  const {ctx, actions, event} = panel();           // fit: nothing to pan
  event('down',125,120); event('move',125,105); event('move',125,50); event('up',125,50);
  assert.equal(actions.length, 1);
  const a = actions[0];
  // Finger up -> content up -> wheel down; aimed where the swipe began.
  assert.deepEqual([a.action, a.direction, a.capture_id, a.x], ['scroll', 'down', 'cap', 720]);
  assert.ok(a.amount >= 1 && a.amount <= 30);
  assert.deepEqual([ctx.viewCx, ctx.viewCy], [720, 450]);
});
test('a zoomed view at its edge passes the swipe on as a scroll', () => {
  const {ctx, actions, event} = panel(); ctx.zoom = 3; ctx.viewCy = 900 - ctx.viewSize().h / 2;  // bottom edge
  event('down',125,150); event('move',125,135); event('move',125,60); event('up',125,60);
  assert.deepEqual(actions.map(a => [a.action, a.direction]), [['scroll','down']]);
});
test('a swipe scrolls the Mac about as far as the finger travelled, whatever the zoom', async () => {
  // One wheel notch moves a Mac page about 10pt, so notches * 10 should match the finger's travel in screen points.
  const settle = () => new Promise(r => setImmediate(r));       // let each request finish before the next move
  for (const zoomed of [false, true]) {
    const {ctx, actions, event} = panel();
    if (zoomed) { ctx.zoom = 3; ctx.viewCy = 900 - ctx.viewSize().h / 2; }   // at the bottom edge: nowhere to pan
    event('down',125,150);
    for (let y = 140; y >= 60; y -= 10) { event('move',125,y); await settle(); }
    event('up',125,60); await settle();
    assert.ok(actions.length > 1 && actions.every(a => a.action === 'scroll' && a.direction === 'down' && a.amount <= 30));
    // The first 20px only tell a swipe from a tap; the 70px after that are what scrolls.
    const moved = actions.reduce((n, a) => n + a.amount, 0) * 10, finger = 70 / ctx.viewScale();
    assert.ok(moved > finger * 0.8 && moved <= finger * 1.05, `${zoomed ? 'zoomed' : 'fit'}: page ${moved}pt for ${finger.toFixed(0)}pt of finger`);
  }
});
test('watching: a swipe at fit does nothing, a double-tap zooms, a single tap explains', () => {
  const {ctx, actions, said, event} = panel(); ctx.control = {mode:'agent'};
  event('down',125,120); event('move',125,60); event('up',125,60);
  event('down',125,100); event('up',125,100);
  assert.match(said[0], /take control first/);
  event('down',126,101); event('up',126,101);
  assert.ok(ctx.zoom > 2);
  assert.deepEqual(actions, []);
});
test('touch and hold is a right-click on release', () => {
  const {actions, marks, event, hold} = panel();
  event('down',125,100); hold();
  assert.deepEqual(marks, ['hold']);
  event('up',125,100);
  assert.deepEqual(actions, [{action:'click', scope:'desktop', x:720, y:450, capture_id:'cap', button:'right'}]);
});
test('hold, then drag, drags on the Mac from the held point to the release point', () => {
  const {ctx, actions, event, hold} = panel();
  event('down',100,100); hold(); event('move',120,100); event('move',150,100); event('up',150,100);
  const k = ctx.viewScale();
  assert.deepEqual(actions.map(a => a.action), ['drag']);
  assert.deepEqual([actions[0].from_x, actions[0].to_x, actions[0].capture_id],
                   [Math.round(720 - 25/k), Math.round(720 + 25/k), 'cap']);
});
test('a mouse drag at fit is a drag on the Mac', () => {
  const {actions, event} = panel(), mouse = {pointerType:'mouse', button:0, isPrimary:true};
  event('down',100,100,1,mouse); event('move',140,100,1,mouse); event('up',140,100,1,mouse);
  assert.deepEqual(actions.map(a => a.action), ['drag']);
});
test('a quick second tap in the same place is a double-click', () => {
  const {actions, event} = panel();
  event('down',125,100); event('up',125,100); event('down',127,101); event('up',127,101);
  assert.deepEqual(actions.map(a => [a.action, a.count]), [['click', undefined], ['click', 2]]);
});
test('controls laid over the stage never click the desktop', () => {
  const {actions, event} = panel(), over = {target:{closest:()=>({})}};
  event('down',110,100,1,over); event('up',110,100,1,over); assert.equal(actions.length, 0);
});
test('late pointerup after cancellation cannot finish another touch', () => {
  const {actions, event} = panel(); event('down',50,100); event('cancel',50,100); event('down',100,100,2);
  event('up',50,100); assert.equal(actions.length, 0); event('up',100,100,2); assert.equal(actions.length, 1);
});
test('a finger that lost its pointerup does not turn the next tap into a pinch', () => {
  const {actions, event} = panel();
  event('down',60,100,11,{isPrimary:true}); event('down',140,100,12); event('up',140,100,12);   // 11 never lifts
  event('down',125,100,13,{isPrimary:true}); event('up',125,100,13,{isPrimary:true});
  assert.deepEqual(actions.map(a => a.action), ['click']);
});
test('a gesture is not submitted when ownership changes before release', () => {
  const {ctx, actions, event} = panel();
  event('down',125,100); ctx.control = {mode:'agent'}; event('up',125,100);
  assert.equal(actions.length, 0);
});

// ---- held keys: ⌘-tap and ⇧-tap select several items -----------------------
test('a held key rides on every tap and stays held, so several items can be selected', () => {
  const {ctx, actions, event} = panel(); ctx.activeMods = ['cmd'];
  event('down',100,100); event('up',100,100);
  event('down',150,110); event('up',150,110);
  event('down',60,90); event('up',60,90);
  assert.deepEqual(actions.map(a => [a.action, a.modifier]), [['click',['cmd']],['click',['cmd']],['click',['cmd']]]);
  assert.deepEqual(ctx.activeMods, ['cmd'], 'a tap does not release the key');
});
test('with no key held a tap carries no modifier at all', () => {
  const {actions, event} = panel();
  event('down',125,100); event('up',125,100);
  assert.equal('modifier' in actions[0], false);
});
test('held keys also ride on a right-click, a tap without frame metadata and a drag', () => {
  let p = panel(); p.ctx.activeMods = ['shift','cmd'];
  p.event('down',125,100); p.hold(); p.event('up',125,100);
  assert.deepEqual([p.actions[0].button, p.actions[0].modifier], ['right',['shift','cmd']]);
  p = panel(); p.ctx.activeMods = ['shift']; p.ctx.captureId = '';
  p.event('down',125,100); p.event('up',125,100);
  assert.deepEqual([p.actions[0].action, p.actions[0].modifier], ['click_at',['shift']]);
  p = panel(); p.ctx.activeMods = ['cmd'];
  p.event('down',100,100); p.hold(); p.event('move',160,120); p.event('up',160,120);
  assert.deepEqual([p.actions[0].action, p.actions[0].modifier], ['drag',['cmd']]);
});
test('the payload gets its own copy: releasing the key later cannot change a tap already sent', () => {
  const {ctx, actions, event} = panel(); ctx.activeMods = ['cmd'];
  event('down',125,100); event('up',125,100);
  ctx.activeMods.length = 0;
  assert.deepEqual(actions[0].modifier, ['cmd']);
});
test('a key left held is released after a quiet spell, and each modified tap restarts the wait', () => {
  const {ctx, actions, event, idle} = panel(); ctx.activeMods = ['cmd'];
  event('down',125,100); event('up',125,100);
  event('down',130,100); event('up',130,100);
  idle(ctx.MOD_HOLD_MS);
  assert.equal(ctx.activeMods.length, 0);   // (an array from the panel's realm: compare by length)
  assert.ok(ctx.synced > 0, 'the chips are redrawn when the key lets go');
  event('down',125,100); event('up',125,100);
  assert.equal('modifier' in actions[2], false, 'the next tap is a plain click again');
});