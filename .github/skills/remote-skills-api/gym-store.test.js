const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');

const { createGymStore, localDateString } = require('./gym-store');

function fixture() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'gym-'));
  const write = (rel, obj) => {
    const target = path.join(root, rel);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, JSON.stringify(obj), 'utf8');
  };
  write('profiles.json', {
    programWeeks: 12,
    profiles: [
      { id: 'athlete-a', name: 'Athlete A', startDate: '2026-09-07' },
      { id: 'athlete-b', name: 'Athlete B', startDate: '2026-09-07' },
    ],
  });
  write('exercises.json', {
    'back-squat': { key: 'back-squat', name: 'Back squat', group: 'Lower', why: 'w', how: 'h', cues: 'c', video: 'https://v' },
  });
  const week = (n) => ({
    week: n, block: 'test', blockLabel: 'Test week', goal: 'g', retest: true,
    loadsResolved: n === 1, generatedAt: null,
    days: [1, 2, 3].map((day) => ({
      day, title: `Day ${day}`, estMinutes: 50, warmup: ['bike'],
      items: [{
        id: 'a-back-squat', block: 'A', exerciseKey: 'back-squat', label: 'Back squat',
        sets: 3, reps: 3, resultType: 'reps', loadType: 'kg', targetLoad: null,
        targetPct: null, loadNote: '', targetRpe: 9.5, restSec: 180,
        isRamp: true, setsAreOptional: true, pairedWith: null,
      }],
    })),
  });
  for (const profile of ['athlete-a', 'athlete-b']) {
    for (let n = 1; n <= 12; n += 1) write(`${profile}/weeks/W${n}.json`, week(n));
    write(`${profile}/maxes.json`, { 'back-squat': { threeRm: 70, e1rm: 75.6, loadType: 'kg', testedWeek: 1 } });
  }
  write('athlete-a/logs/W1D1.json', {
    profileId: 'athlete-a', week: 1, day: 1, status: 'complete', performedOn: '2026-09-09',
    startedAt: '2026-09-09T17:05:00Z', completedAt: '2026-09-09T18:02:00Z',
    entries: [{ itemId: 'a-back-squat', set: 1, load: 40, loadType: 'kg', reps: 3, rpe: 7, note: '' }],
    dayNotes: 'baseline',
  });
  return root;
}

function expectCode(fn, code) {
  assert.throws(fn, (err) => err.code === code, `expected error code ${code}`);
}

test('isEnabled is false when the data root does not exist', () => {
  const store = createGymStore(path.join(os.tmpdir(), 'gym-does-not-exist'));
  assert.equal(store.isEnabled(), false);
});

test('every read throws gym_not_configured when disabled', () => {
  const store = createGymStore(path.join(os.tmpdir(), 'gym-does-not-exist'));
  expectCode(() => store.listProfiles(), 'gym_not_configured');
  expectCode(() => store.getWeek('athlete-a', 1), 'gym_not_configured');
});

test('listProfiles returns both profiles with a current week', () => {
  const store = createGymStore(fixture());
  const profiles = store.listProfiles('2026-09-09');
  assert.deepEqual(profiles.map((p) => p.id), ['athlete-a', 'athlete-b']);
  assert.equal(profiles[0].name, 'Athlete A');
  assert.equal(profiles[0].currentWeek, 1);
});

test('getWeek annotates each day with its log status', () => {
  const store = createGymStore(fixture());
  const week = store.getWeek('athlete-a', 1);
  assert.equal(week.week, 1);
  assert.deepEqual(week.days.map((d) => d.logStatus), ['complete', 'not_started', 'not_started']);
  assert.equal(week.days[0].performedOn, '2026-09-09');
  assert.equal(week.days[0].loggedSets, 1);
  assert.equal(week.bounds, undefined);
  assert.deepEqual(week.span, { first: '2026-09-09', last: '2026-09-09' });
});

test('getWeek reports a profile with no logs as untouched', () => {
  const store = createGymStore(fixture());
  const week = store.getWeek('athlete-b', 1);
  assert.deepEqual(week.days.map((d) => d.logStatus), ['not_started', 'not_started', 'not_started']);
  assert.equal(week.days[0].performedOn, null);
});

test('getWeek rejects an unknown profile and an out-of-range week', () => {
  const store = createGymStore(fixture());
  expectCode(() => store.getWeek('stan', 1), 'gym_profile_required');
  expectCode(() => store.getWeek('athlete-a', 0), 'gym_week_not_found');
  expectCode(() => store.getWeek('athlete-a', 99), 'gym_week_not_found');
});

test('getSession merges the prescription with the saved log', () => {
  const store = createGymStore(fixture());
  const session = store.getSession('athlete-a', 1, 1);
  assert.equal(session.day.title, 'Day 1');
  assert.equal(session.log.status, 'complete');
  assert.equal(session.log.entries.length, 1);
  assert.equal(session.week.blockLabel, 'Test week');
});

test('getSession returns an empty in-progress log when nothing is saved', () => {
  const store = createGymStore(fixture());
  const session = store.getSession('athlete-b', 1, 2);
  assert.equal(session.log.status, 'in_progress');
  assert.deepEqual(session.log.entries, []);
  assert.equal(session.log.dayNotes, '');
});

test('getSession shows what was lifted the last time the exercise came up', () => {
  const store = createGymStore(fixture());
  assert.deepEqual(store.getSession('athlete-a', 1, 2).previous, {
    'a-back-squat': {
      week: 1, day: 1, performedOn: '2026-09-09', isRamp: true,
      sets: [{ set: 1, load: 40, reps: 3, rpe: 7 }],
    },
  });
  // Nothing before the first session, and nothing for an athlete with no history.
  assert.deepEqual(store.getSession('athlete-a', 1, 1).previous, {});
  assert.deepEqual(store.getSession('athlete-b', 1, 2).previous, {});
});

test('previous skips unfinished logs and sessions without the exercise, and matches by exercise not item id', () => {
  const root = fixture();
  const write = (rel, obj) => fs.writeFileSync(path.join(root, rel), JSON.stringify(obj), 'utf8');
  // W1 D2 prescribes the squat under a different item id and drops it from D3.
  const w1 = JSON.parse(fs.readFileSync(path.join(root, 'athlete-a/weeks/W1.json'), 'utf8'));
  w1.days[1].items[0].id = 'b-back-squat';
  w1.days[2].items[0] = { ...w1.days[2].items[0], id: 'a-plank', exerciseKey: 'plank', label: 'Plank' };
  write('athlete-a/weeks/W1.json', w1);
  write('athlete-a/logs/W1D2.json', {
    profileId: 'athlete-a', week: 1, day: 2, status: 'complete', performedOn: '2026-09-11',
    entries: [
      { itemId: 'b-back-squat', set: 2, load: 50, loadType: 'kg', reps: 3, rpe: 8, note: '' },
      { itemId: 'b-back-squat', set: 1, load: 45, loadType: 'kg', reps: 3, rpe: null, note: '', assumed: ['load'] },
    ],
  });
  write('athlete-a/logs/W1D3.json', {
    profileId: 'athlete-a', week: 1, day: 3, status: 'complete', performedOn: '2026-09-13',
    entries: [{ itemId: 'a-plank', set: 1, load: null, loadType: 'bodyweight', reps: 60, rpe: null, note: '' }],
  });
  // Started but never finished: not a previous session yet.
  write('athlete-a/logs/W2D1.json', {
    profileId: 'athlete-a', week: 2, day: 1, status: 'in_progress', performedOn: null,
    entries: [{ itemId: 'a-back-squat', set: 1, load: 99, loadType: 'kg', reps: 3, rpe: null, note: '' }],
  });
  const store = createGymStore(root);
  assert.deepEqual(store.getSession('athlete-a', 2, 2).previous, {
    'a-back-squat': {
      week: 1, day: 2, performedOn: '2026-09-11', isRamp: true,
      sets: [{ set: 1, load: 45, reps: 3, rpe: null }, { set: 2, load: 50, reps: 3, rpe: 8 }],
    },
  });
});

test('a podcast picked for a session shows on that day only, for that profile only', () => {
  const root = fixture();
  const pick = { show: 'Show', title: 'Episode', url: 'https://open.spotify.com/episode/x', why: 'w' };
  fs.writeFileSync(path.join(root, 'athlete-a', 'podcasts.json'), JSON.stringify({ W1D2: pick }), 'utf8');
  const store = createGymStore(root);
  assert.deepEqual(store.getWeek('athlete-a', 1).days.map((d) => d.podcast), [null, pick, null]);
  assert.deepEqual(store.getSession('athlete-a', 1, 2).podcast, pick);
  assert.equal(store.getSession('athlete-a', 1, 1).podcast, null);
  assert.equal(store.getSession('athlete-b', 1, 2).podcast, null);
});

// A day carrying one of each kind of item the finish defaults treat differently.
function defaultsFixture() {
  const root = fixture();
  const item = (over) => ({
    block: 'B', sets: 3, reps: 8, resultType: 'reps', loadType: 'kg', targetLoad: null,
    targetPct: null, loadNote: '', targetRpe: 7, restSec: 90,
    isRamp: false, isBaseline: false, setsAreOptional: false, pairedWith: null, ...over,
  });
  const weekFile = path.join(root, 'athlete-b', 'weeks', 'W1.json');
  const week = JSON.parse(fs.readFileSync(weekFile, 'utf8'));
  week.days[0].items = [
    item({ id: 'a-back-squat', exerciseKey: 'back-squat', label: 'Back squat', reps: 3, targetRpe: 9.5, isRamp: true, setsAreOptional: true }),
    item({ id: 'b-hip-thrust', exerciseKey: 'barbell-hip-thrust', label: 'Barbell hip thrust' }),
    item({ id: 'b-rdl', exerciseKey: 'romanian-deadlift-rdl', label: 'Romanian deadlift' }),
    item({ id: 'c-row', exerciseKey: 'single-arm-dumbbell-row', label: 'Row', resultType: 'reps_per_side', reps: 10 }),
    item({ id: 'c-pull-up', exerciseKey: 'pull-up-weighted', label: 'Pull-up', loadType: 'bodyweight_plus_kg', reps: 6 }),
    item({ id: 'd-side-plank', exerciseKey: 'side-plank', label: 'Side plank', loadType: 'bodyweight', resultType: 'seconds', reps: 45, targetRpe: null }),
    item({ id: 'd-front-plank', exerciseKey: 'front-plank', label: 'Front plank', loadType: 'bodyweight', resultType: 'seconds', reps: 120, targetRpe: null, isBaseline: true }),
    item({ id: 'e-carry', exerciseKey: 'farmers-carry', label: 'Carry', loadType: 'kg_total_pair', resultType: 'metres', reps: 30 }),
    item({ id: 'f-squat-work', exerciseKey: 'back-squat', label: 'Squat, working sets', targetLoad: 60 }),
    item({ id: 'f-pin-row', exerciseKey: 'seated-row', label: 'Seated row', loadType: 'setting', targetLoad: 7, reps: 10 }),
    item({ id: 'f-goblet', exerciseKey: 'goblet-squat', label: 'Goblet squat', loadType: 'kg_total_pair', targetLoad: 24 }),
    item({ id: 'f-pull-up-loaded', exerciseKey: 'pull-up-weighted', label: 'Weighted pull-up', loadType: 'bodyweight_plus_kg', targetLoad: 5, reps: 6 }),
  ];
  fs.writeFileSync(weekFile, JSON.stringify(week), 'utf8');
  const library = path.join(root, 'exercises.json');
  fs.writeFileSync(library, JSON.stringify({
    'back-squat': { key: 'back-squat', name: 'Back squat', barKg: 20 },
    'barbell-hip-thrust': { key: 'barbell-hip-thrust', name: 'Barbell hip thrust', barKg: 10 },
    'romanian-deadlift-rdl': { key: 'romanian-deadlift-rdl', name: 'Romanian deadlift', barKg: 20 },
  }), 'utf8');
  fs.rmSync(path.join(root, 'athlete-b', 'logs'), { recursive: true, force: true });
  return { root, store: createGymStore(root, { libraryPath: library }) };
}

const set = (itemId, n, over) => ({ itemId, set: n, load: null, loadType: 'kg', reps: null, rpe: null, note: '', ...over });
const findSet = (log, itemId, n) => log.entries.find((e) => e.itemId === itemId && e.set === n);

test('finishing fills blank reps with the prescription and marks them assumed', () => {
  const { store } = defaultsFixture();
  store.saveSession('athlete-b', 1, 1, { entries: [
    set('b-rdl', 1, { load: 60, rpe: 7 }),
    set('b-rdl', 2, { load: 60, reps: 6, rpe: 8 }),
    set('c-row', 1, { load: 20, rpe: 7 }),
    set('d-side-plank', 1, { loadType: 'bodyweight', rpe: 6 }),
  ] });
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  assert.equal(findSet(log, 'b-rdl', 1).reps, 8);
  assert.deepEqual(findSet(log, 'b-rdl', 1).assumed, ['reps']);
  assert.equal(findSet(log, 'b-rdl', 2).reps, 6, 'a typed rep count is never replaced');
  assert.equal(findSet(log, 'b-rdl', 2).assumed, undefined);
  assert.equal(findSet(log, 'c-row', 1).reps, 10);
  assert.equal(findSet(log, 'd-side-plank', 1).reps, 45, 'a prescribed hold counts like prescribed reps');
});

test('finishing never assumes a baseline or a jump height', () => {
  const { root, store } = defaultsFixture();
  const weekFile = path.join(root, 'athlete-b', 'weeks', 'W1.json');
  const week = JSON.parse(fs.readFileSync(weekFile, 'utf8'));
  week.days[0].items.push({
    id: 'e-box-jump', block: 'E', exerciseKey: 'box-jump', label: 'Box jump', sets: 3, reps: 3,
    resultType: 'cm', loadType: 'bodyweight', targetLoad: null, targetPct: null, loadNote: '',
    targetRpe: null, restSec: 60, isRamp: false, isBaseline: false, setsAreOptional: false, pairedWith: null,
  });
  fs.writeFileSync(weekFile, JSON.stringify(week), 'utf8');
  store.saveSession('athlete-b', 1, 1, { entries: [
    set('d-front-plank', 1, { loadType: 'bodyweight', rpe: 9 }),
    set('e-box-jump', 1, { loadType: 'bodyweight', rpe: 7 }),
  ] });
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  for (const id of ['d-front-plank', 'e-box-jump']) {
    assert.equal(findSet(log, id, 1).reps, null, id);
    assert.equal(findSet(log, id, 1).assumed, undefined, id);
  }
});

test('a carry left blank is the prescribed distance, like reps', () => {
  const { store } = defaultsFixture();
  store.saveSession('athlete-b', 1, 1, { entries: [
    set('e-carry', 1, { loadType: 'kg_total_pair', load: 40, rpe: 7 }),
  ] });
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  assert.equal(findSet(log, 'e-carry', 1).reps, 30, 'the card said 30 m');
  assert.deepEqual(findSet(log, 'e-carry', 1).assumed, ['reps']);
  assert.equal(findSet(log, 'e-carry', 2).reps, 30, 'an untouched set is the card too');
});

test('finishing puts the bar on a barbell set left blank or at 0, using that exercise\'s bar', () => {
  const { store } = defaultsFixture();
  store.saveSession('athlete-b', 1, 1, { entries: [
    set('a-back-squat', 1, { load: 0, reps: 5, rpe: 2 }),
    set('b-hip-thrust', 1, { reps: 8, rpe: 5 }),
    set('b-rdl', 1, { load: 61.235, reps: 8, rpe: 7 }),
    set('c-row', 1, { reps: 10, rpe: 7 }),
  ] });
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  assert.equal(findSet(log, 'a-back-squat', 1).load, 20, '20 kg bar');
  assert.deepEqual(findSet(log, 'a-back-squat', 1).assumed, ['load']);
  assert.equal(findSet(log, 'b-hip-thrust', 1).load, 10, '10 kg hip-thrust bar');
  assert.equal(findSet(log, 'b-rdl', 1).load, 61.235, 'a typed total already includes the bar');
  assert.equal(findSet(log, 'c-row', 1).load, null, 'a dumbbell has no bar to assume');
});

test('a blank added load on a weighted pull-up means bodyweight', () => {
  const { store } = defaultsFixture();
  store.saveSession('athlete-b', 1, 1, { entries: [
    set('c-pull-up', 1, { loadType: 'bodyweight_plus_kg', reps: 6, rpe: 8 }),
  ] });
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  assert.equal(findSet(log, 'c-pull-up', 1).load, 0);
});

test('units are app-wide, read from profiles.json, and default to kg', () => {
  const root = fixture();
  assert.equal(createGymStore(root).getUnits(), 'kg');
  const file = path.join(root, 'profiles.json');
  fs.writeFileSync(file, JSON.stringify({ ...JSON.parse(fs.readFileSync(file, 'utf8')), units: 'lb' }), 'utf8');
  assert.equal(createGymStore(root).getUnits(), 'lb');
});

test('getSession rejects a day outside 1 to 3', () => {
  const store = createGymStore(fixture());
  expectCode(() => store.getSession('athlete-a', 1, 4), 'gym_session_not_found');
});

test('getExercises reads the library path it is given, not the data root', () => {
  const root = fixture();
  const store = createGymStore(root, { libraryPath: path.join(root, 'exercises.json') });
  assert.equal(store.getExercises()['back-squat'].name, 'Back squat');
});

test('getExercises defaults to the tracked library, which has a video for every exercise', () => {
  const entries = Object.values(createGymStore(fixture()).getExercises());
  assert.ok(entries.length >= 42);
  for (const entry of entries) {
    assert.match(entry.video, /^https:\/\/www\.youtube\.com\/watch\?v=/, entry.key);
  }
});

test('corrupt JSON reports the file rather than throwing a parse error', () => {
  const root = fixture();
  fs.writeFileSync(path.join(root, 'athlete-a', 'weeks', 'W2.json'), '{ not json', 'utf8');
  const store = createGymStore(root);
  assert.throws(() => store.getWeek('athlete-a', 2), (err) => {
    assert.equal(err.code, 'gym_data_corrupt');
    assert.match(err.message, /W2\.json/);
    return true;
  });
});

test('a week file that is valid JSON but has no days array is reported as corrupt', () => {
  const root = fixture();
  fs.writeFileSync(path.join(root, 'athlete-a', 'weeks', 'W3.json'), JSON.stringify({ week: 3 }), 'utf8');
  const store = createGymStore(root);
  assert.throws(() => store.getWeek('athlete-a', 3), (err) => {
    assert.equal(err.code, 'gym_data_corrupt');
    assert.match(err.message, /days array/);
    return true;
  });
});

test('a profiles file holding null is reported as corrupt, not a TypeError', () => {
  const root = fixture();
  fs.writeFileSync(path.join(root, 'profiles.json'), 'null', 'utf8');
  const store = createGymStore(root);
  assert.throws(() => store.listProfiles(), (err) => err.code === 'gym_data_corrupt');
});

test('an unusable startDate throws a coded error instead of returning NaN', () => {
  const root = fixture();
  fs.writeFileSync(path.join(root, 'profiles.json'), JSON.stringify({
    programWeeks: 12,
    profiles: [{ id: 'athlete-a', name: 'Athlete A', startDate: 'not-a-date' }],
  }), 'utf8');
  const store = createGymStore(root);
  assert.throws(() => store.listProfiles('2026-09-09'), (err) => err.code === 'gym_data_corrupt');
  assert.throws(() => store.getStats('athlete-a', '2026-09-09'), (err) => err.code === 'gym_data_corrupt');
});

test('a session file that is valid JSON but not an object is reported as corrupt', () => {
  const root = fixture();
  fs.writeFileSync(path.join(root, 'athlete-a', 'logs', 'W1D1.json'), '42', 'utf8');
  const store = createGymStore(root);
  assert.throws(() => store.getSession('athlete-a', 1, 1), (err) => err.code === 'gym_data_corrupt');
});

test('estimateOneRm matches the Python seed helper', () => {
  const store = createGymStore(fixture());
  assert.equal(store.estimateOneRm(70), 75.6);
  assert.equal(store.estimateOneRm(80), 86.4);
  assert.equal(store.estimateOneRm(50), 54.0);
  assert.equal(store.estimateOneRm(77.5), 83.7);
});

test('saveSession creates a log and stamps startedAt once', () => {
  const store = createGymStore(fixture());
  const first = store.saveSession('athlete-b', 1, 2, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 30, loadType: 'kg', reps: 3, rpe: 5, note: '' }],
  });
  assert.equal(first.status, 'in_progress');
  assert.ok(first.startedAt);
  const second = store.saveSession('athlete-b', 1, 2, { dayNotes: 'felt good' });
  assert.equal(second.startedAt, first.startedAt);
  assert.equal(second.dayNotes, 'felt good');
});

test('saveSession replaces entries wholesale rather than merging them', () => {
  const store = createGymStore(fixture());
  store.saveSession('athlete-b', 1, 2, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 30, loadType: 'kg', reps: 3, rpe: 5, note: '' },
              { itemId: 'a-back-squat', set: 2, load: 40, loadType: 'kg', reps: 3, rpe: 6, note: '' }],
  });
  const after = store.saveSession('athlete-b', 1, 2, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 32.5, loadType: 'kg', reps: 3, rpe: 5, note: '' }],
  });
  assert.equal(after.entries.length, 1);
  assert.equal(after.entries[0].load, 32.5);
});

test('saveSession round-trips through the filesystem', () => {
  const root = fixture();
  createGymStore(root).saveSession('athlete-b', 1, 3, { dayNotes: 'slept badly' });
  assert.equal(createGymStore(root).getSession('athlete-b', 1, 3).log.dayNotes, 'slept badly');
});

test('saveSession rejects an entry whose itemId is not in that day', () => {
  const store = createGymStore(fixture());
  expectCode(() => store.saveSession('athlete-b', 1, 2, {
    entries: [{ itemId: 'z-nope', set: 1, load: 30, loadType: 'kg', reps: 3, rpe: 5, note: '' }],
  }), 'gym_invalid_entry');
});

test('saveSession refuses to touch a finished session', () => {
  const store = createGymStore(fixture());
  expectCode(() => store.saveSession('athlete-a', 1, 1, { dayNotes: 'x' }), 'gym_session_complete');
});

test('finishSession marks the log complete and dates it today', () => {
  const store = createGymStore(fixture());
  store.saveSession('athlete-b', 1, 2, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 60, loadType: 'kg', reps: 3, rpe: 9, note: '' }],
  });
  const { log } = store.finishSession('athlete-b', 1, 2, new Date('2026-09-11T19:00:00Z'));
  assert.equal(log.status, 'complete');
  assert.equal(log.performedOn, '2026-09-11');
  assert.ok(log.completedAt.startsWith('2026-09-11T'));
});

test('finishSession takes the heaviest clean triple as the new 3RM', () => {
  const store = createGymStore(fixture());
  store.saveSession('athlete-b', 1, 2, {
    entries: [
      { itemId: 'a-back-squat', set: 1, load: 50, loadType: 'kg', reps: 3, rpe: 7, note: '' },
      { itemId: 'a-back-squat', set: 2, load: 60, loadType: 'kg', reps: 3, rpe: 9, note: '' },
    ],
  });
  const { maxes } = store.finishSession('athlete-b', 1, 2, new Date('2026-09-11T19:00:00Z'));
  assert.equal(maxes['back-squat'].threeRm, 60);
  assert.equal(maxes['back-squat'].e1rm, 64.8);
  assert.equal(maxes['back-squat'].testedWeek, 1);
  assert.equal(maxes['back-squat'].testedOn, '2026-09-11');
});

test('a set above RPE 9.5 or short on reps is not a clean triple', () => {
  const store = createGymStore(fixture());
  store.saveSession('athlete-b', 1, 2, {
    entries: [
      { itemId: 'a-back-squat', set: 1, load: 50, loadType: 'kg', reps: 3, rpe: 8, note: '' },
      { itemId: 'a-back-squat', set: 2, load: 60, loadType: 'kg', reps: 2, rpe: 10, note: 'failed' },
      { itemId: 'a-back-squat', set: 3, load: 62.5, loadType: 'kg', reps: 3, rpe: 10, note: 'grind' },
    ],
  });
  const { maxes } = store.finishSession('athlete-b', 1, 2, new Date('2026-09-11T19:00:00Z'));
  assert.equal(maxes['back-squat'].threeRm, 50);
});

test('finishSession leaves maxes alone when the day has no ramp', () => {
  const root = fixture();
  const noRamp = JSON.parse(fs.readFileSync(path.join(root, 'athlete-b', 'weeks', 'W2.json'), 'utf8'));
  noRamp.days.forEach((d) => d.items.forEach((i) => { i.isRamp = false; }));
  fs.writeFileSync(path.join(root, 'athlete-b', 'weeks', 'W2.json'), JSON.stringify(noRamp), 'utf8');
  const store = createGymStore(root);
  store.saveSession('athlete-b', 2, 1, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 200, loadType: 'kg', reps: 3, rpe: 5, note: '' }],
  });
  const { maxes } = store.finishSession('athlete-b', 2, 1, new Date('2026-09-18T19:00:00Z'));
  assert.equal(maxes['back-squat'].threeRm, 70);
});

// The base fixture's only item is a max-test ramp, so its day has no
// prescription to fall back on — the one case that is still empty at finish.
test('finishSession refuses a day where every item is a measurement', () => {
  const store = createGymStore(fixture());
  expectCode(() => store.finishSession('athlete-b', 1, 3), 'gym_session_empty');
});

test('finishing with nothing typed logs every prescribed set as prescribed', () => {
  const { store } = defaultsFixture();
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  assert.equal(log.status, 'complete');
  assert.equal(findSet(log, 'b-rdl', 3).reps, 8, 'set 3 was never touched and still counts');
  assert.equal(findSet(log, 'b-rdl', 3).load, 20, 'no prescribed weight, so the bar');
  assert.deepEqual(findSet(log, 'f-squat-work', 2).assumed, ['load', 'reps']);
  assert.equal(findSet(log, 'f-squat-work', 2).load, 60);
  assert.equal(findSet(log, 'f-squat-work', 2).rpe, null, 'how hard it felt is never assumed');
  assert.equal(findSet(log, 'd-side-plank', 3).reps, 45);
  assert.equal(findSet(log, 'e-carry', 3).reps, 30, 'a carry left alone went the prescribed distance');
  for (const id of ['a-back-squat', 'd-front-plank']) {
    assert.equal(findSet(log, id, 1), undefined, `${id} is a measurement, not a prescription`);
  }
});

test('an untouched set sits in card order, after the sets that were typed', () => {
  const { store } = defaultsFixture();
  store.saveSession('athlete-b', 1, 1, { entries: [set('b-rdl', 2, { load: 60, reps: 8, rpe: 8 })] });
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  const rdl = log.entries.filter((e) => e.itemId === 'b-rdl').map((e) => e.set);
  assert.deepEqual(rdl, [1, 2, 3]);
  assert.equal(findSet(log, 'b-rdl', 2).assumed, undefined, 'a typed set is left alone');
});

test('a blank load takes the prescribed weight, whatever the card prescribes', () => {
  const { store } = defaultsFixture();
  store.saveSession('athlete-b', 1, 1, { entries: [
    set('f-squat-work', 1, { rpe: 7 }),
    set('f-pin-row', 1, { loadType: 'setting', rpe: 7 }),
    set('f-goblet', 1, { loadType: 'kg_total_pair', rpe: 7 }),
    set('f-pull-up-loaded', 1, { loadType: 'bodyweight_plus_kg', rpe: 8 }),
  ] });
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  assert.equal(findSet(log, 'f-squat-work', 1).load, 60, 'the prescription, not the empty bar');
  assert.deepEqual(findSet(log, 'f-squat-work', 1).assumed, ['load', 'reps']);
  assert.equal(findSet(log, 'f-pin-row', 1).load, 7, 'the prescribed pin');
  assert.equal(findSet(log, 'f-goblet', 1).load, 24, 'the prescribed pair total');
  assert.equal(findSet(log, 'f-pull-up-loaded', 1).load, 5, 'the prescribed added load');
});

test('in pounds, a blank load is the weight the card showed, not the unrounded kg target', () => {
  const { root, store } = defaultsFixture();
  const file = path.join(root, 'profiles.json');
  fs.writeFileSync(file, JSON.stringify({ ...JSON.parse(fs.readFileSync(file, 'utf8')), units: 'lb' }), 'utf8');
  const weekFile = path.join(root, 'athlete-b', 'weeks', 'W1.json');
  const week = JSON.parse(fs.readFileSync(weekFile, 'utf8'));
  week.days[0].items.find((i) => i.id === 'f-squat-work').targetLoad = 50;
  fs.writeFileSync(weekFile, JSON.stringify(week), 'utf8');
  store.saveSession('athlete-b', 1, 1, { entries: [
    set('f-squat-work', 1, { rpe: 7 }),
    set('f-pin-row', 1, { loadType: 'setting', rpe: 7 }),
    set('f-goblet', 1, { loadType: 'kg_total_pair', rpe: 7 }),
    set('f-pull-up-loaded', 1, { loadType: 'bodyweight_plus_kg', rpe: 8 }),
  ] });
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  // 50 kg on a 20 kg bar is 66.1 lb of plates; the card said 65.
  assert.equal(findSet(log, 'f-squat-work', 1).load, 49.484, '65 lb of plates plus the bar');
  assert.equal(findSet(log, 'f-pin-row', 1).load, 7, 'a pin is not a weight');
  // 24 kg a pair is 26.5 lb a hand; the card said 25 a hand, 50 the pair.
  assert.equal(findSet(log, 'f-goblet', 1).load, 22.68, 'the pair the card showed');
  assert.equal(findSet(log, 'f-pull-up-loaded', 1).load, 4.536, '11 lb shown as 10');
});

test('a ramp set with a load and blank reps is the prescribed triple, and sets the max', () => {
  const { root, store } = defaultsFixture();
  store.saveSession('athlete-b', 1, 1, { entries: [
    set('a-back-squat', 1, { load: 50, rpe: 6 }),
    set('a-back-squat', 2, { load: 58.555, rpe: 9 }),
    set('a-back-squat', 3, { rpe: 9.5 }),
  ] });
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  assert.equal(findSet(log, 'a-back-squat', 2).reps, 3, 'the card said 3');
  assert.deepEqual(findSet(log, 'a-back-squat', 2).assumed, ['reps']);
  assert.equal(findSet(log, 'a-back-squat', 3).reps, null, 'no load means the set went unrecorded');
  const maxes = JSON.parse(fs.readFileSync(path.join(root, 'athlete-b', 'maxes.json'), 'utf8'));
  assert.equal(maxes['back-squat'].threeRm, 58.555);
});

test('a load typed as 0 is still the empty bar, even where a weight was prescribed', () => {
  const { store } = defaultsFixture();
  store.saveSession('athlete-b', 1, 1, { entries: [set('f-squat-work', 1, { load: 0, reps: 8, rpe: 4 })] });
  const { log } = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T18:00:00'));
  assert.equal(findSet(log, 'f-squat-work', 1).load, 20, '20 kg bar');
});

test('finishSession is idempotent-safe: a finished session cannot be finished twice', () => {
  const store = createGymStore(fixture());
  expectCode(() => store.finishSession('athlete-a', 1, 1), 'gym_session_complete');
});

test('finishSession records a baseline result that has no load', () => {
  const root = fixture();
  const week = JSON.parse(fs.readFileSync(path.join(root, 'athlete-b', 'weeks', 'W1.json'), 'utf8'));
  week.days[2].items = [{
    id: 'e-front-plank', block: 'E', exerciseKey: 'front-plank', label: 'Front plank — baseline',
    sets: 1, reps: 120, resultType: 'seconds', loadType: 'bodyweight', targetLoad: null,
    targetPct: null, loadNote: '', targetRpe: null, restSec: 0,
    isRamp: false, isBaseline: true, setsAreOptional: false, pairedWith: null,
  }];
  fs.writeFileSync(path.join(root, 'athlete-b', 'weeks', 'W1.json'), JSON.stringify(week), 'utf8');
  const store = createGymStore(root);
  store.saveSession('athlete-b', 1, 3, {
    entries: [
      // Best first, so a buggy "last wins" reduce cannot pass this test.
      { itemId: 'e-front-plank', set: 1, load: null, loadType: 'bodyweight', reps: 95, rpe: null, note: '' },
      { itemId: 'e-front-plank', set: 2, load: null, loadType: 'bodyweight', reps: 78, rpe: null, note: '' },
    ],
  });
  const { maxes } = store.finishSession('athlete-b', 1, 3, new Date('2026-09-12T19:00:00Z'));
  assert.equal(maxes['front-plank'].seconds, 95);
  assert.equal(maxes['front-plank'].testedOn, '2026-09-12');
  assert.equal(maxes['front-plank'].threeRm, undefined);
});

test('reopenSession makes a finished session editable again', () => {
  const store = createGymStore(fixture());
  const reopened = store.reopenSession('athlete-a', 1, 1);
  assert.equal(reopened.status, 'in_progress');
  assert.equal(reopened.completedAt, null);
  assert.equal(reopened.entries.length, 1);
  const saved = store.saveSession('athlete-a', 1, 1, { dayNotes: 'corrected the squat load' });
  assert.equal(saved.dayNotes, 'corrected the squat load');
});

test('reopenSession refuses a session that was never logged', () => {
  const store = createGymStore(fixture());
  expectCode(() => store.reopenSession('athlete-b', 4, 2), 'gym_session_not_found');
});

test('a ramp set logged with no load is ignored when picking the max', () => {
  const store = createGymStore(fixture());
  store.saveSession('athlete-b', 1, 2, {
    entries: [
      { itemId: 'a-back-squat', set: 1, load: 55, loadType: 'kg', reps: 3, rpe: 8, note: '' },
      { itemId: 'a-back-squat', set: 2, load: null, loadType: 'kg', reps: 3, rpe: 9, note: 'forgot to write it down' },
    ],
  });
  const { maxes } = store.finishSession('athlete-b', 1, 2, new Date('2026-09-11T19:00:00Z'));
  assert.equal(maxes['back-squat'].threeRm, 55);
});

test('recomputing a max leaves a sibling exercise and its injury flags untouched', () => {
  const root = fixture();
  const store = createGymStore(root);
  const bench = {
    threeRm: 80, loadType: 'kg_total_pair', e1rm: 86.4, testedWeek: 1, testedOn: '2026-09-09',
    watch: true, note: 'Watch note carried through recompute.',
  };
  store._writeJson(path.join(root, 'athlete-b', 'maxes.json'), {
    'back-squat': { threeRm: 70, loadType: 'kg', e1rm: 75.6, testedWeek: 1, watch: false, note: '' },
    'dumbbell-bench-press': bench,
  });
  store.saveSession('athlete-b', 1, 2, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 65, loadType: 'kg', reps: 3, rpe: 8, note: '' }],
  });
  const { maxes } = store.finishSession('athlete-b', 1, 2, new Date('2026-09-11T19:00:00Z'));
  assert.equal(maxes['back-squat'].threeRm, 65);
  assert.equal(maxes['back-squat'].watch, false);
  assert.deepEqual(maxes['dumbbell-bench-press'], bench);
});

test('saveSession rejects a malformed entries payload with a coded error', () => {
  const store = createGymStore(fixture());
  expectCode(() => store.saveSession('athlete-b', 1, 2, { entries: null }), 'gym_invalid_entry');
  expectCode(() => store.saveSession('athlete-b', 1, 3, { entries: 'nope' }), 'gym_invalid_entry');
});

test('getStats summarises each week that has any log', () => {
  const store = createGymStore(fixture());
  const stats = store.getStats('athlete-a');
  const week1 = stats.weeks.find((w) => w.week === 1);
  assert.equal(week1.sessionsCompleted, 1);
  assert.equal(week1.sessionsPlanned, 3);
  assert.equal(week1.tonnage, 120);          // 40 kg × 3 reps × 1 set
  assert.equal(week1.avgRpe, 7);
  assert.equal(week1.blockLabel, 'Test week');
});

test('getStats reports zero for weeks with no logs', () => {
  const store = createGymStore(fixture());
  const week2 = store.getStats('athlete-a').weeks.find((w) => w.week === 2);
  assert.equal(week2.sessionsCompleted, 0);
  assert.equal(week2.tonnage, 0);
  assert.equal(week2.avgRpe, null);
});

test('getStats excludes bodyweight and cable work from tonnage', () => {
  const store = createGymStore(fixture());
  store.saveSession('athlete-b', 1, 2, {
    entries: [
      { itemId: 'a-back-squat', set: 1, load: 50, loadType: 'kg', reps: 3, rpe: 7, note: '' },
      { itemId: 'a-back-squat', set: 2, load: 70, loadType: 'setting', reps: 10, rpe: 7, note: '' },
      { itemId: 'a-back-squat', set: 3, load: null, loadType: 'bodyweight', reps: 8, rpe: 7, note: '' },
    ],
  });
  store.finishSession('athlete-b', 1, 2, new Date('2026-09-11T19:00:00Z'));
  assert.equal(store.getStats('athlete-b').weeks.find((w) => w.week === 1).tonnage, 150);
});

test('getStats tracks the estimated 1RM trend per tested lift', () => {
  const store = createGymStore(fixture());
  const trend = store.getStats('athlete-a').maxTrend;
  assert.deepEqual(trend['back-squat'], [{ week: 1, e1rm: 75.6, threeRm: 70 }]);
});

test('getStats surfaces the jump and plank baselines', () => {
  const root = fixture();
  const store = createGymStore(root);
  const maxes = store._readJson(path.join(root, 'athlete-a', 'maxes.json'), {});
  maxes['standing-broad-jump'] = { cm: 210, testedWeek: 1 };
  maxes['front-plank'] = { seconds: 95, testedWeek: 1 };
  store._writeJson(path.join(root, 'athlete-a', 'maxes.json'), maxes);
  const baselines = createGymStore(root).getStats('athlete-a').baselines;
  assert.equal(baselines['standing-broad-jump'].cm, 210);
  assert.equal(baselines['front-plank'].seconds, 95);
});

test('writeAssessment then listAssessments round-trips newest first', () => {
  const store = createGymStore(fixture());
  store.writeAssessment('athlete-a', 1, 1, '# W1 D1\n\nSolid baseline.');
  store.writeAssessment('athlete-a', 1, 2, '# W1 D2\n\nGood.');
  store.writeAssessment('athlete-a', 2, 1, '# W2 D1\n\nHeavier.');
  const list = store.listAssessments('athlete-a');
  assert.deepEqual(list.map((a) => `${a.week}-${a.day}`), ['2-1', '1-2', '1-1']);
  assert.match(list[2].body, /Solid baseline/);
});

test('listAssessments is empty rather than throwing when none exist', () => {
  assert.deepEqual(createGymStore(fixture()).listAssessments('athlete-b'), []);
});

test('a ramp item whose every set has no load leaves that max untouched', () => {
  const root = fixture();
  const store = createGymStore(root);
  const before = store._readJson(path.join(root, 'athlete-b', 'maxes.json'), {});
  store.saveSession('athlete-b', 1, 2, {
    entries: [
      { itemId: 'a-back-squat', set: 1, load: null, loadType: 'kg', reps: 3, rpe: 8, note: '' },
      { itemId: 'a-back-squat', set: 2, load: null, loadType: 'kg', reps: 3, rpe: 9, note: '' },
    ],
  });
  const { maxes } = store.finishSession('athlete-b', 1, 2, new Date('2026-09-11T19:00:00Z'));
  assert.deepEqual(maxes['back-squat'], before['back-squat']);
});

test('getStats reports a corrupt week file with a coded error, not a TypeError', () => {
  const root = fixture();
  fs.writeFileSync(path.join(root, 'athlete-a', 'weeks', 'W4.json'), JSON.stringify({ week: 4 }), 'utf8');
  const store = createGymStore(root);
  assert.throws(() => store.getStats('athlete-a'), (err) => {
    assert.equal(err.code, 'gym_data_corrupt');
    assert.match(err.message, /W4\.json/);
    return true;
  });
});

test('maxTrend merges stored history with the current value, oldest week first', () => {
  const root = fixture();
  createGymStore(root)._writeJson(path.join(root, 'athlete-a', 'maxes.json'), {
    'back-squat': {
      threeRm: 80, loadType: 'kg', e1rm: 86.4, testedWeek: 9,
      history: [{ week: 5, e1rm: 81.0, threeRm: 75 }, { week: 1, e1rm: 75.6, threeRm: 70 }],
    },
    'trap-bar-deadlift': { threeRm: null, loadType: 'kg', e1rm: null },
  });
  const trend = createGymStore(root).getStats('athlete-a').maxTrend;
  assert.deepEqual(trend['back-squat'].map((p) => p.week), [1, 5, 9]);
  assert.equal(trend['back-squat'][2].threeRm, 80);
  // A lift that has never been tested is absent, not present with nulls.
  assert.equal(trend['trap-bar-deadlift'], undefined);
});

test('tonnage counts a dumbbell pair total once and ignores cable and bodyweight work', () => {
  const store = createGymStore(fixture());
  store.saveSession('athlete-b', 1, 2, {
    entries: [
      { itemId: 'a-back-squat', set: 1, load: 60, loadType: 'kg_total_pair', reps: 5, rpe: 8, note: '' },
      { itemId: 'a-back-squat', set: 2, load: 70, loadType: 'setting', reps: 10, rpe: null, note: '' },
      { itemId: 'a-back-squat', set: 3, load: null, loadType: 'bodyweight', reps: 12, rpe: 6, note: '' },
    ],
  });
  store.finishSession('athlete-b', 1, 2, new Date('2026-09-11T19:00:00Z'));
  const week1 = store.getStats('athlete-b').weeks.find((w) => w.week === 1);
  assert.equal(week1.tonnage, 300);   // 60 x 5, counted once; the setting and bodyweight rows add nothing
  assert.equal(week1.avgRpe, 7);      // (8 + 6) / 2 — the set with no RPE is skipped, not counted as zero
});

test('re-testing a lift archives the outgoing max onto history', () => {
  const root = fixture();
  const store = createGymStore(root);
  store._writeJson(path.join(root, 'athlete-b', 'maxes.json'), {
    'back-squat': { threeRm: 70, loadType: 'kg', e1rm: 75.6, testedWeek: 1, testedOn: '2026-09-09' },
  });
  store.saveSession('athlete-b', 5, 1, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 80, loadType: 'kg', reps: 3, rpe: 9, note: '' }],
  });
  const { maxes } = store.finishSession('athlete-b', 5, 1, new Date('2026-10-06T19:00:00Z'));
  assert.equal(maxes['back-squat'].threeRm, 80);
  assert.equal(maxes['back-squat'].testedWeek, 5);
  assert.deepEqual(maxes['back-squat'].history, [{ week: 1, threeRm: 70, e1rm: 75.6 }]);
});

test('the archived history is what getStats draws its trend from', () => {
  const root = fixture();
  const store = createGymStore(root);
  store._writeJson(path.join(root, 'athlete-b', 'maxes.json'), {
    'back-squat': { threeRm: 70, loadType: 'kg', e1rm: 75.6, testedWeek: 1, testedOn: '2026-09-09' },
  });
  store.saveSession('athlete-b', 5, 1, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 80, loadType: 'kg', reps: 3, rpe: 9, note: '' }],
  });
  store.finishSession('athlete-b', 5, 1, new Date('2026-10-06T19:00:00Z'));
  const trend = store.getStats('athlete-b').maxTrend['back-squat'];
  assert.deepEqual(trend.map((p) => p.week), [1, 5]);
  assert.deepEqual(trend.map((p) => p.threeRm), [70, 80]);
});

test('re-finishing the same week corrects it in place instead of duplicating history', () => {
  const root = fixture();
  const store = createGymStore(root);
  store._writeJson(path.join(root, 'athlete-b', 'maxes.json'), {
    'back-squat': { threeRm: 70, loadType: 'kg', e1rm: 75.6, testedWeek: 1, testedOn: '2026-09-09' },
  });
  store.saveSession('athlete-b', 5, 1, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 80, loadType: 'kg', reps: 3, rpe: 9, note: '' }],
  });
  store.finishSession('athlete-b', 5, 1, new Date('2026-10-06T19:00:00Z'));
  store.reopenSession('athlete-b', 5, 1);
  store.saveSession('athlete-b', 5, 1, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 82.5, loadType: 'kg', reps: 3, rpe: 9, note: '' }],
  });
  const { maxes } = store.finishSession('athlete-b', 5, 1, new Date('2026-10-06T20:00:00Z'));
  assert.equal(maxes['back-squat'].threeRm, 82.5);
  assert.deepEqual(maxes['back-squat'].history, [{ week: 1, threeRm: 70, e1rm: 75.6 }]);
});

test('a first-ever test archives nothing, and a baseline archives its own unit', () => {
  const root = fixture();
  const store = createGymStore(root);
  store._writeJson(path.join(root, 'athlete-b', 'maxes.json'), {
    'back-squat': { threeRm: null, loadType: 'kg', e1rm: null, testedWeek: null },
  });
  store.saveSession('athlete-b', 1, 1, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 60, loadType: 'kg', reps: 3, rpe: 8, note: '' }],
  });
  const first = store.finishSession('athlete-b', 1, 1, new Date('2026-09-09T19:00:00Z')).maxes;
  assert.deepEqual(first['back-squat'].history, []);

  const week = JSON.parse(fs.readFileSync(path.join(root, 'athlete-b', 'weeks', 'W9.json'), 'utf8'));
  week.days[0].items = [{
    id: 'a-standing-broad-jump', block: 'A', exerciseKey: 'standing-broad-jump',
    label: 'Standing broad jump', sets: 3, reps: 1, resultType: 'cm', loadType: 'bodyweight',
    targetLoad: null, targetPct: null, loadNote: '', targetRpe: null, restSec: 60,
    isRamp: false, isBaseline: true, setsAreOptional: false, pairedWith: null,
  }];
  fs.writeFileSync(path.join(root, 'athlete-b', 'weeks', 'W9.json'), JSON.stringify(week), 'utf8');
  const s2 = createGymStore(root);
  s2._writeJson(path.join(root, 'athlete-b', 'maxes.json'), {
    'standing-broad-jump': { cm: 205, testedWeek: 1, testedOn: '2026-09-11' },
  });
  s2.saveSession('athlete-b', 9, 1, {
    entries: [{ itemId: 'a-standing-broad-jump', set: 1, load: null, loadType: 'bodyweight', reps: 218, rpe: null, note: '' }],
  });
  const { maxes } = s2.finishSession('athlete-b', 9, 1, new Date('2026-11-03T19:00:00Z'));
  assert.equal(maxes['standing-broad-jump'].cm, 218);
  assert.deepEqual(maxes['standing-broad-jump'].history, [{ week: 1, cm: 205 }]);
});

test('a seconds item without the baseline flag is prescribed work, not a max', () => {
  const root = fixture();
  const week = JSON.parse(fs.readFileSync(path.join(root, 'athlete-b', 'weeks', 'W1.json'), 'utf8'));
  // Side plank is 2×30 s of prescribed accessory work. The unit says seconds,
  // the intent does not say baseline — so nothing about it belongs in maxes.json.
  week.days[2].items = [{
    id: 'd-side-plank', block: 'D', exerciseKey: 'side-plank', label: 'Side plank',
    sets: 2, reps: 30, resultType: 'seconds', loadType: 'bodyweight', targetLoad: null,
    targetPct: null, loadNote: 'Per side.', targetRpe: null, restSec: 30,
    isRamp: false, isBaseline: false, setsAreOptional: false, pairedWith: null,
  }];
  fs.writeFileSync(path.join(root, 'athlete-b', 'weeks', 'W1.json'), JSON.stringify(week), 'utf8');
  const store = createGymStore(root);
  store.saveSession('athlete-b', 1, 3, {
    entries: [{ itemId: 'd-side-plank', set: 1, load: null, loadType: 'bodyweight', reps: 45, rpe: null, note: '' }],
  });
  const { maxes } = store.finishSession('athlete-b', 1, 3, new Date('2026-09-12T19:00:00Z'));
  assert.equal(maxes['side-plank'], undefined);
});

test('re-finishing a corrected session keeps the date it was actually performed', () => {
  const store = createGymStore(fixture());
  store.saveSession('athlete-b', 1, 2, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 60, loadType: 'kg', reps: 3, rpe: 9, note: '' }],
  });
  const first = store.finishSession('athlete-b', 1, 2, new Date('2026-09-09T19:00:00Z'));
  assert.equal(first.log.performedOn, '2026-09-09');
  assert.equal(first.maxes['back-squat'].testedOn, '2026-09-09');

  // Two days later the transcribed load is corrected, or the assessment is retried.
  store.reopenSession('athlete-b', 1, 2);
  store.saveSession('athlete-b', 1, 2, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 62.5, loadType: 'kg', reps: 3, rpe: 9, note: 'read the paper properly' }],
  });
  const again = store.finishSession('athlete-b', 1, 2, new Date('2026-09-11T08:30:00Z'));
  assert.equal(again.log.performedOn, '2026-09-09');
  assert.equal(again.maxes['back-squat'].threeRm, 62.5);
  assert.equal(again.maxes['back-squat'].testedOn, '2026-09-09');
  // completedAt is the audit trail of when the record was last written, so it does move.
  assert.ok(again.log.completedAt.startsWith('2026-09-11T'));
});

test('tonnage ignores a distance carry and counts a per-side item on both sides', () => {
  const root = fixture();
  const week = JSON.parse(fs.readFileSync(path.join(root, 'athlete-b', 'weeks', 'W1.json'), 'utf8'));
  week.days[1].items = [
    {
      id: 'e-farmers-carry', block: 'E', exerciseKey: 'farmers-carry', label: "Farmer's carry",
      sets: 3, reps: 30, resultType: 'metres', loadType: 'kg_total_pair', targetLoad: null,
      targetPct: null, loadNote: 'Heavy.', targetRpe: 8, restSec: 60,
      isRamp: false, isBaseline: false, setsAreOptional: false, pairedWith: null,
    },
    {
      id: 'b-bulgarian-split-squat', block: 'B', exerciseKey: 'bulgarian-split-squat',
      label: 'Bulgarian split squat', sets: 2, reps: 8, resultType: 'reps_per_side',
      loadType: 'kg_total_pair', targetLoad: null, targetPct: null, loadNote: '',
      targetRpe: 7, restSec: 90, isRamp: false, isBaseline: false,
      setsAreOptional: false, pairedWith: null,
    },
  ];
  fs.writeFileSync(path.join(root, 'athlete-b', 'weeks', 'W1.json'), JSON.stringify(week), 'utf8');
  const store = createGymStore(root);
  store.saveSession('athlete-b', 1, 2, {
    entries: [
      // 60 kg carried 30 m is 1800 kg·m, and 0 kg lifted.
      { itemId: 'e-farmers-carry', set: 1, load: 60, loadType: 'kg_total_pair', reps: 30, rpe: 8, note: '' },
      // 8 per side against 50 kg is 16 reps, so 800 kg.
      { itemId: 'b-bulgarian-split-squat', set: 1, load: 50, loadType: 'kg_total_pair', reps: 8, rpe: 7, note: '' },
    ],
  });
  store.finishSession('athlete-b', 1, 2, new Date('2026-09-11T19:00:00Z'));
  assert.equal(store.getStats('athlete-b').weeks.find((w) => w.week === 1).tonnage, 800);
});

test('a bodyweight lift reports its reps, and a 1RM that counts the athlete', () => {
  const root = pullUpFixture();
  const store = createGymStore(root);
  const pull = (set, reps, load = 0) => ({ itemId: 'c-pull-up-weighted', set, load, loadType: 'bodyweight_plus_kg', reps, rpe: 9, note: '' });
  const lift = () => createGymStore(root).getStats('athlete-b').bodyweightLifts['pull-up-weighted'];
  const log = (week, day, entries) => store._writeJson(path.join(root, 'athlete-b', 'logs', `W${week}D${day}.json`),
    { profileId: 'athlete-b', week, day, status: 'complete', performedOn: '2026-09-11', entries });
  const max = (threeRm) => {
    const file = path.join(root, 'athlete-b', 'maxes.json');
    const maxes = store._readJson(file, {});
    maxes['pull-up-weighted'] = { threeRm, loadType: 'bodyweight_plus_kg', testedWeek: 5 };
    store._writeJson(file, maxes);
  };
  log(1, 1, [pull(1, 2), pull(2, 1)]);
  log(3, 1, [pull(1, 2)]);                        // no better, so no new point
  log(5, 1, [pull(1, 3), pull(2, 8, 5)]);         // the 8 had 5 kg added: not strict bodyweight reps
  log(5, 2, [pull(1, 6)]);                        // better later the same week: one point, not two
  max(0);
  assert.deepEqual(lift(), { e1rm: null, points: [{ week: 1, reps: 2 }, { week: 5, reps: 6 }] });

  const profiles = store._readJson(path.join(root, 'profiles.json'), {});
  profiles.profiles.find((p) => p.id === 'athlete-b').bodyweightKg = 70;
  store._writeJson(path.join(root, 'profiles.json'), profiles);
  assert.equal(lift().e1rm, 75.6);                // 70 × 1.08
  max(5);
  assert.equal(lift().e1rm, 81);                  // (70 + 5) × 1.08
  max(null);
  assert.equal(lift().e1rm, null);                // never a clean triple: nothing to estimate from
  assert.ok(createGymStore(root).listProfiles('2026-09-14').every((p) => !('bodyweightKg' in p)));
});

test('tonnage counts the athlete on a pull-up, once their weight is known', () => {
  const root = pullUpFixture();
  const store = createGymStore(root);
  const file = path.join(root, 'athlete-b', 'weeks', 'W1.json');
  const week = store._readJson(file, null);
  week.days[0].items.push({ ...week.days[0].items[1], id: 'd-back-extension', exerciseKey: '45-back-extension' });
  store._writeJson(file, week);
  const set = (itemId, n, load, reps) => ({ itemId, set: n, load, loadType: 'bodyweight_plus_kg', reps, rpe: 9, note: '' });
  store._writeJson(path.join(root, 'athlete-b', 'logs', 'W1D1.json'), {
    profileId: 'athlete-b', week: 1, day: 1, status: 'complete', performedOn: '2026-09-11',
    entries: [set('c-pull-up-weighted', 1, 0, 4), set('c-pull-up-weighted', 2, 5, 3), set('d-back-extension', 1, 5, 10)],
  });
  const tonnage = () => createGymStore(root).getStats('athlete-b').weeks[0].tonnage;
  assert.equal(tonnage(), 0);                     // no weight on file: as before
  const profiles = store._readJson(path.join(root, 'profiles.json'), {});
  profiles.profiles.find((p) => p.id === 'athlete-b').bodyweightKg = 70;
  store._writeJson(path.join(root, 'profiles.json'), profiles);
  assert.equal(tonnage(), 70 * 4 + 75 * 3);       // the back extension still adds nothing
});

test('estimateOneRm rounds a half-way case up, the way gymlib.py does', () => {
  // 18.75 × 1.08 is exactly 20.25. Half-to-even would give 20.2 and disagree
  // with the Stats view, which shows whatever this function wrote.
  assert.equal(createGymStore(fixture()).estimateOneRm(18.75), 20.3);
});

/**
 * Week 1 tells an athlete who cannot do five strict pull-ups to log max clean
 * bodyweight reps instead of ramping. Until now that number had nowhere to go:
 * the ramp found no clean triple, recomputeMaxes wrote nothing, and the entry
 * sat at `threeRm: null` forever with no record of what the athlete could do.
 */
function pullUpFixture() {
  const root = fixture();
  // Every week, not just W1: the retest weeks run the same ramp, and the
  // archiving tests need a W1 test and a W5 retest of the same item.
  for (let n = 1; n <= 12; n += 1) {
    const file = path.join(root, 'athlete-b', 'weeks', `W${n}.json`);
    const week = JSON.parse(fs.readFileSync(file, 'utf8'));
    for (const day of week.days) {
      day.items.push({
        id: 'c-pull-up-weighted', block: 'C', exerciseKey: 'pull-up-weighted',
        label: 'Weighted pull-up — 3RM ramp', sets: 4, reps: 3, resultType: 'reps',
        loadType: 'bodyweight_plus_kg', targetLoad: null, targetPct: null,
        loadNote: 'If you cannot do 5 clean bodyweight pull-ups, log max clean reps instead.',
        targetRpe: 9.5, restSec: 120, isRamp: true, isBaseline: false,
        setsAreOptional: true, pairedWith: null,
      });
    }
    fs.writeFileSync(file, JSON.stringify(week), 'utf8');
  }
  return root;
}

/** A pull-up entry as week 1 leaves it when the ramp found no clean triple. */
function testedAtTwoBodyweightReps() {
  return {
    'pull-up-weighted': {
      threeRm: null, loadType: 'bodyweight_plus_kg', e1rm: null, bodyweightReps: 2,
      testedWeek: 1, testedOn: '2026-09-12', note: '', watch: false,
    },
  };
}

test('a pull-up ramp that clears three reps sets a 3RM and clears any bodyweightReps', () => {
  const root = pullUpFixture();
  const store = createGymStore(root);
  store._writeJson(path.join(root, 'athlete-b', 'maxes.json'), {
    'pull-up-weighted': {
      threeRm: null, loadType: 'bodyweight_plus_kg', e1rm: null,
      bodyweightReps: 2, testedWeek: null, testedOn: null, note: '', watch: false,
    },
  });
  store.saveSession('athlete-b', 1, 2, {
    entries: [
      { itemId: 'c-pull-up-weighted', set: 1, load: 0, loadType: 'bodyweight_plus_kg', reps: 3, rpe: 8, note: '' },
      { itemId: 'c-pull-up-weighted', set: 2, load: 5, loadType: 'bodyweight_plus_kg', reps: 3, rpe: 9, note: '' },
    ],
  });
  const { maxes } = store.finishSession('athlete-b', 1, 2, new Date('2026-09-12T19:00:00Z'));
  assert.equal(maxes['pull-up-weighted'].threeRm, 5);
  assert.equal(maxes['pull-up-weighted'].e1rm, 5.4);
  assert.equal('bodyweightReps' in maxes['pull-up-weighted'], false);
});

test('a pull-up ramp that never clears three records the best bodyweight rep count', () => {
  const root = pullUpFixture();
  const store = createGymStore(root);
  store.saveSession('athlete-b', 1, 2, {
    entries: [
      { itemId: 'c-pull-up-weighted', set: 1, load: 0, loadType: 'bodyweight_plus_kg', reps: 2, rpe: 10, note: '' },
      { itemId: 'c-pull-up-weighted', set: 2, load: 0, loadType: 'bodyweight_plus_kg', reps: 2, rpe: 10, note: '' },
      { itemId: 'c-pull-up-weighted', set: 3, load: 0, loadType: 'bodyweight_plus_kg', reps: 1, rpe: 10, note: '' },
      { itemId: 'c-pull-up-weighted', set: 4, load: 0, loadType: 'bodyweight_plus_kg', reps: 1, rpe: 10, note: '' },
    ],
  });
  const { maxes } = store.finishSession('athlete-b', 1, 2, new Date('2026-09-12T19:00:00Z'));
  assert.equal(maxes['pull-up-weighted'].bodyweightReps, 2);
  assert.equal(maxes['pull-up-weighted'].threeRm, null);
  assert.equal(maxes['pull-up-weighted'].e1rm, null);
  assert.equal(maxes['pull-up-weighted'].testedWeek, 1);
  assert.equal(maxes['pull-up-weighted'].testedOn, '2026-09-12');
});

test('a retested bodyweight rep count is archived onto history before the new one lands', () => {
  const root = pullUpFixture();
  const store = createGymStore(root);
  store._writeJson(path.join(root, 'athlete-b', 'maxes.json'), testedAtTwoBodyweightReps());
  store.saveSession('athlete-b', 5, 2, {
    entries: [
      { itemId: 'c-pull-up-weighted', set: 1, load: 0, loadType: 'bodyweight_plus_kg', reps: 4, rpe: 10, note: '' },
      { itemId: 'c-pull-up-weighted', set: 2, load: 0, loadType: 'bodyweight_plus_kg', reps: 3, rpe: 10, note: 'last one was a struggle' },
    ],
  });
  const { maxes } = store.finishSession('athlete-b', 5, 2, new Date('2026-10-10T19:00:00Z'));
  assert.deepEqual(maxes['pull-up-weighted'].history, [{ week: 1, bodyweightReps: 2 }]);
  assert.equal(maxes['pull-up-weighted'].bodyweightReps, 4);
  assert.equal(maxes['pull-up-weighted'].threeRm, null);
  assert.equal(maxes['pull-up-weighted'].testedWeek, 5);
});

/**
 * The transition the program is actually aiming at: two strict bodyweight reps
 * in week 1, a tested triple by the retest. The archived point is the only
 * record that the athlete started at two, so losing it here would erase the
 * whole reason the rep count is stored.
 */
test('a pull-up that progresses from bodyweight reps to a real 3RM archives the old rep count', () => {
  const root = pullUpFixture();
  const store = createGymStore(root);
  store._writeJson(path.join(root, 'athlete-b', 'maxes.json'), testedAtTwoBodyweightReps());
  store.saveSession('athlete-b', 5, 2, {
    entries: [
      { itemId: 'c-pull-up-weighted', set: 1, load: 0, loadType: 'bodyweight_plus_kg', reps: 3, rpe: 8, note: '' },
      { itemId: 'c-pull-up-weighted', set: 2, load: 5, loadType: 'bodyweight_plus_kg', reps: 3, rpe: 9.5, note: '' },
    ],
  });
  const { maxes } = store.finishSession('athlete-b', 5, 2, new Date('2026-10-10T19:00:00Z'));
  assert.deepEqual(maxes['pull-up-weighted'].history, [{ week: 1, bodyweightReps: 2 }]);
  assert.equal(maxes['pull-up-weighted'].threeRm, 5);
  assert.equal(maxes['pull-up-weighted'].e1rm, 5.4);
  assert.equal('bodyweightReps' in maxes['pull-up-weighted'], false);
});

// Calendar dates are local, not UTC.
// Athlete A finished a session at 21:28 EDT on Friday 11 September, which is 01:28
// UTC on Saturday. None of these tests depend on the machine's timezone: the
// phone's date is injected as a hint, and any server-side fallback is compared
// against localDateString rather than a hard-coded day.

const FRIDAY_EVENING_TORONTO = new Date('2026-09-12T01:28:00Z');

function logOneTriple(store) {
  store.saveSession('athlete-b', 1, 2, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 60, loadType: 'kg', reps: 3, rpe: 9, note: '' }],
  });
}

const shiftDays = (ymd, days) => new Date(Date.parse(`${ymd}T00:00:00Z`) + days * 86400000)
  .toISOString().slice(0, 10);

test('localDateString reads the local calendar, not the UTC one', () => {
  // Built from local components, so it is 21:28 on the 11th on every machine.
  assert.equal(localDateString(new Date(2026, 8, 11, 21, 28)), '2026-09-11');
  assert.equal(localDateString(new Date(2026, 0, 5, 0, 0)), '2026-01-05');
});

test('finishing with the phone date of a late evening stores that date, not the UTC one', () => {
  const store = createGymStore(fixture());
  logOneTriple(store);
  const { log, maxes } = store.finishSession('athlete-b', 1, 2, FRIDAY_EVENING_TORONTO, '2026-09-11');
  assert.equal(log.performedOn, '2026-09-11');
  assert.equal(maxes['back-squat'].testedOn, log.performedOn);
  assert.equal(store.getWeek('athlete-b', 1).days[1].performedOn, '2026-09-11');
});

test('an untrustworthy phone date falls back to the server calendar rather than being stored', () => {
  const cases = [
    ['garbage', FRIDAY_EVENING_TORONTO],
    ['2026-9-11', FRIDAY_EVENING_TORONTO],
    [20260911, FRIDAY_EVENING_TORONTO],
    ['2026-09-09', FRIDAY_EVENING_TORONTO],          // two or more days before
    ['2026-09-15', FRIDAY_EVENING_TORONTO],          // days ahead
    // An impossible date beside a real one. Rolled over it would be 2 March,
    // within a day of this clock in every timezone, so only the calendar check
    // can reject it.
    ['2026-02-30', new Date('2026-03-01T12:00:00Z')],
  ];
  for (const [hint, now] of cases) {
    const store = createGymStore(fixture());
    logOneTriple(store);
    const { log, maxes } = store.finishSession('athlete-b', 1, 2, now, hint);
    assert.notEqual(log.performedOn, hint, `hint ${hint} should have been rejected`);
    assert.equal(log.performedOn, localDateString(now), `hint ${hint} should fall back to the server date`);
    assert.equal(maxes['back-squat'].testedOn, log.performedOn);
  }
});

test('a phone date one day either side of the server date is accepted, two is not', () => {
  const now = FRIDAY_EVENING_TORONTO;
  const server = localDateString(now);
  for (const [offset, accepted] of [[-1, true], [1, true], [-2, false], [2, false]]) {
    const store = createGymStore(fixture());
    logOneTriple(store);
    const hint = shiftDays(server, offset);
    const { log } = store.finishSession('athlete-b', 1, 2, now, hint);
    assert.equal(log.performedOn, accepted ? hint : server, `offset ${offset}`);
  }
});

test('with no phone date the fallback is the server local date', () => {
  const store = createGymStore(fixture());
  logOneTriple(store);
  const { log } = store.finishSession('athlete-b', 1, 2, FRIDAY_EVENING_TORONTO);
  assert.equal(log.performedOn, localDateString(FRIDAY_EVENING_TORONTO));
});

test('reopen and refinish keeps the original date even when the phone sends a new one', () => {
  const store = createGymStore(fixture());
  logOneTriple(store);
  store.finishSession('athlete-b', 1, 2, FRIDAY_EVENING_TORONTO, '2026-09-11');
  store.reopenSession('athlete-b', 1, 2);
  const later = new Date('2026-09-14T19:00:00Z');
  const again = store.finishSession('athlete-b', 1, 2, later, localDateString(later));
  assert.equal(again.log.performedOn, '2026-09-11');
  assert.equal(again.maxes['back-squat'].testedOn, '2026-09-11');
});

// Program position is by session sequence, not by calendar.
// A session is done once it has ever been finished: its log carries a
// performedOn date. Every date below is injected, so none of these tests
// depends on the machine clock or its timezone.

/** Write a finished log straight into the fixture, dated `performedOn`. */
function markDone(root, profile, week, day, performedOn) {
  const target = path.join(root, profile, 'logs', `W${week}D${day}.json`);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, JSON.stringify({
    profileId: profile, week, day, status: 'complete', performedOn,
    startedAt: `${performedOn}T17:00:00Z`, completedAt: `${performedOn}T18:00:00Z`,
    entries: [], dayNotes: '',
  }), 'utf8');
}

test('listProfiles keeps an unfinished week current after its Sunday has passed', () => {
  const store = createGymStore(fixture());
  // athlete-a has done W1 D1 only. Months later, W1 is still where they are.
  for (const today of ['2026-09-13', '2026-09-14', '2026-12-25']) {
    const [a, b] = store.listProfiles(today);
    assert.equal(a.currentWeek, 1, today);
    assert.deepEqual(a.nextSession, { week: 1, day: 2 }, today);
    assert.equal(a.sessionsDone, 1);
    assert.deepEqual(b.nextSession, { week: 1, day: 1 });
    assert.equal(b.sessionsDone, 0);
  }
});

test('nextSession is W1 D1 when nothing is logged', () => {
  assert.deepEqual(createGymStore(fixture()).nextSession('athlete-b'), { week: 1, day: 1 });
});

test('nextSession is W1 D3 once W1 D1 and D2 are done', () => {
  const root = fixture();
  markDone(root, 'athlete-a', 1, 2, '2026-09-11');
  assert.deepEqual(createGymStore(root).nextSession('athlete-a'), { week: 1, day: 3 });
});

test('nextSession is null once all 36 sessions are done, and the profile moves past week 12', () => {
  const root = fixture();
  for (let week = 1; week <= 12; week += 1) {
    for (let day = 1; day <= 3; day += 1) markDone(root, 'athlete-b', week, day, '2026-11-20');
  }
  markDone(root, 'athlete-b', 12, 3, '2026-11-29');
  const store = createGymStore(root);
  assert.equal(store.nextSession('athlete-b'), null);
  const b = store.listProfiles('2026-12-01')[1];
  assert.equal(b.currentWeek, 13);
  assert.equal(b.nextSession, null);
  assert.equal(b.sessionsDone, 36);
  // Finished: the block ended on its last session, not on today.
  assert.equal(b.pace.projectedFinish, '2026-11-29');
  assert.equal(b.pace.projectionNote, null);
  assert.equal(b.pace.status, 'onPlan');
});

test('a session saved but never finished is not done, so it stays next', () => {
  const store = createGymStore(fixture());
  store.saveSession('athlete-a', 1, 2, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 60, loadType: 'kg', reps: 3, rpe: 8, note: '' }],
  });
  assert.deepEqual(store.nextSession('athlete-a'), { week: 1, day: 2 });
});

test('reopening a finished earlier session does not move the athlete backwards', () => {
  const root = fixture();
  const store = createGymStore(root);
  store.saveSession('athlete-a', 1, 2, {
    entries: [{ itemId: 'a-back-squat', set: 1, load: 60, loadType: 'kg', reps: 3, rpe: 8, note: '' }],
  });
  store.finishSession('athlete-a', 1, 2, new Date('2026-09-11T19:00:00Z'), '2026-09-11');
  assert.deepEqual(store.nextSession('athlete-a'), { week: 1, day: 3 });

  store.reopenSession('athlete-a', 1, 1);
  assert.equal(store.getSession('athlete-a', 1, 1).log.status, 'in_progress');
  assert.deepEqual(store.nextSession('athlete-a'), { week: 1, day: 3 });
  // Still writable, because it was done before it was reopened.
  store.assertInSequence('athlete-a', 1, 1);
});

test('assertInSequence allows the next session and any done one, and locks anything later', () => {
  const root = fixture();
  markDone(root, 'athlete-a', 1, 2, '2026-09-11');
  const store = createGymStore(root);
  store.assertInSequence('athlete-a', 1, 3);   // next
  store.assertInSequence('athlete-a', 1, 1);   // done
  store.assertInSequence('athlete-a', 1, 2);   // done
  for (const [week, day] of [[2, 1], [2, 3], [12, 3]]) {
    assert.throws(() => store.assertInSequence('athlete-a', week, day), (err) => {
      assert.equal(err.code, 'gym_session_out_of_sequence');
      assert.match(err.message, /W1 D3 is up next/);
      return true;
    }, `W${week} D${day}`);
  }
  assert.throws(() => store.assertInSequence('athlete-a', 2, 2), /unlocks after W2 D1/);
});

test('assertInSequence reports an unknown profile or a session outside the program as such', () => {
  const store = createGymStore(fixture());
  expectCode(() => store.assertInSequence('stan', 1, 1), 'gym_profile_required');
  expectCode(() => store.assertInSequence('athlete-a', 13, 1), 'gym_week_not_found');
  expectCode(() => store.assertInSequence('athlete-a', Number.NaN, 1), 'gym_week_not_found');
  expectCode(() => store.assertInSequence('athlete-a', 1, 4), 'gym_session_not_found');
});

test('getWeek marks exactly one day up next and every later day locked', () => {
  const store = createGymStore(fixture());
  const week1 = store.getWeek('athlete-a', 1);
  assert.deepEqual(week1.days.map((d) => d.upNext), [false, true, false]);
  assert.deepEqual(week1.days.map((d) => d.locked), [false, false, true]);
  const week2 = store.getWeek('athlete-a', 2);
  assert.deepEqual(week2.days.map((d) => d.upNext), [false, false, false]);
  assert.deepEqual(week2.days.map((d) => d.locked), [true, true, true]);
  assert.equal(week2.span, null);
});

test('getWeek span runs from the first to the last session performed that week', () => {
  const root = fixture();
  markDone(root, 'athlete-a', 1, 2, '2026-09-11');
  markDone(root, 'athlete-a', 1, 3, '2026-09-15');
  const week = createGymStore(root).getWeek('athlete-a', 1);
  assert.deepEqual(week.span, { first: '2026-09-09', last: '2026-09-15' });
  assert.deepEqual(week.days.map((d) => d.locked), [false, false, false]);
  assert.equal(createGymStore(root).getWeek('athlete-a', 2).days[0].upNext, true);
});

test('getSession says whether the session is locked or up next, and stays readable when locked', () => {
  const store = createGymStore(fixture());
  const next = store.getSession('athlete-a', 1, 2);
  assert.equal(next.upNext, true);
  assert.equal(next.locked, false);
  const later = store.getSession('athlete-a', 1, 3);
  assert.equal(later.locked, true);
  assert.equal(later.upNext, false);
  assert.equal(later.day.title, 'Day 3');
  assert.equal(store.getSession('athlete-a', 1, 1).locked, false);
});

// Tracker semantics. Three sessions are owed for each calendar week that has
// ended; the current week is granted its three without judgement. Behind means
// fewer than owed, ahead means more than owed plus the current week's three.

/** athlete-a's W1 D1 is in the fixture on 2026-09-09; add these after it, in order. */
function doneOn(root, dates) {
  let index = 1;                                          // W1 D2 is index 1
  for (const date of dates) {
    markDone(root, 'athlete-a', Math.floor(index / 3) + 1, (index % 3) + 1, date);
    index += 1;
  }
}

test('pace on the Sunday ending week 1 with two sessions done is on plan', () => {
  const root = fixture();
  doneOn(root, ['2026-09-11']);
  const { pace } = createGymStore(root).getStats('athlete-a', '2026-09-13');
  assert.equal(pace.sessionsDone, 2);
  assert.equal(pace.remainingSessions, 34);
  assert.equal(pace.expectedByNow, 0);                  // week 1 has not ended
  assert.equal(pace.status, 'onPlan');
  assert.equal(pace.gap, 0);
  assert.equal(pace.behindWeeks, null);
  assert.equal(pace.thisWeekDone, 2);
  assert.equal('delta' in pace, false);
  // No week has ended, so there is no pace and no projection yet.
  assert.equal(pace.calendarWeeksElapsed, 0);
  assert.equal(pace.sessionsPerWeek, null);
  assert.equal(pace.projectedFinish, null);
  assert.match(pace.projectionNote, /two full weeks/);
  assert.equal(pace.plannedFinish, '2026-11-30');       // 7 Sep plus 12 weeks
  assert.deepEqual(pace.sessionsPerCalendarWeek, [{ weekStart: '2026-09-07', count: 2 }]);
});

test('pace on the Monday of week 2 with the same two sessions is one behind', () => {
  const root = fixture();
  doneOn(root, ['2026-09-11']);
  const { pace } = createGymStore(root).getStats('athlete-a', '2026-09-14');
  assert.equal(pace.expectedByNow, 3);
  assert.equal(pace.status, 'behind');
  assert.equal(pace.gap, 1);
  assert.equal(pace.behindWeeks, 0.3);
  assert.equal(pace.thisWeekDone, 0);
  assert.equal(pace.calendarWeeksElapsed, 1);
  assert.equal(pace.sessionsPerWeek, 2);
  // One ended week is not enough to project from.
  assert.equal(pace.projectedFinish, null);
  assert.match(pace.projectionNote, /two full weeks/);
  assert.deepEqual(pace.sessionsPerCalendarWeek, [
    { weekStart: '2026-09-07', count: 2 },
    { weekStart: '2026-09-14', count: 0 },
  ]);
});

test('seven sessions during week 2 is one ahead', () => {
  const root = fixture();
  doneOn(root, ['2026-09-10', '2026-09-11', '2026-09-14', '2026-09-15', '2026-09-15', '2026-09-16']);
  const { pace } = createGymStore(root).getStats('athlete-a', '2026-09-16');
  assert.equal(pace.sessionsDone, 7);
  assert.equal(pace.expectedByNow, 3);
  assert.equal(pace.status, 'ahead');
  assert.equal(pace.gap, 1);
  assert.equal(pace.behindWeeks, null);
  assert.equal(pace.thisWeekDone, 4);
});

test('three sessions owed and three done is on plan, and so is six done during that week', () => {
  const root = fixture();
  doneOn(root, ['2026-09-10', '2026-09-11']);
  const store = createGymStore(root);
  const three = store.getStats('athlete-a', '2026-09-15').pace;
  assert.equal(three.expectedByNow, 3);
  assert.equal(three.status, 'onPlan');
  assert.equal(three.gap, 0);
  doneOn(root, ['2026-09-10', '2026-09-11', '2026-09-14', '2026-09-15', '2026-09-15']);
  const six = createGymStore(root).getStats('athlete-a', '2026-09-15').pace;
  assert.equal(six.sessionsDone, 6);
  assert.equal(six.status, 'onPlan');
});

test('the projected finish appears once two calendar weeks have ended', () => {
  const root = fixture();
  // Four sessions in the two ended weeks, one on the Monday of week 3.
  doneOn(root, ['2026-09-11', '2026-09-16', '2026-09-18', '2026-09-21']);
  const store = createGymStore(root);
  const sunday = store.getStats('athlete-a', '2026-09-20').pace;
  assert.equal(sunday.calendarWeeksElapsed, 1);
  assert.equal(sunday.projectedFinish, null);
  const monday = store.getStats('athlete-a', '2026-09-21').pace;
  assert.equal(monday.calendarWeeksElapsed, 2);
  assert.equal(monday.sessionsPerWeek, 2);              // 4 sessions over 2 ended weeks
  assert.equal(monday.remainingSessions, 31);           // every session done counts here
  // 31 sessions at 14 days per 4 sessions is 108.5, so 109 days after 21 Sep.
  assert.equal(monday.projectedFinish, '2027-01-08');
  assert.equal(monday.projectionNote, null);
  assert.equal(monday.expectedByNow, 6);
  assert.equal(monday.status, 'behind');
  assert.equal(monday.gap, 1);
});

test('pace ignores sessions performed in the current, unfinished week', () => {
  const ended = ['2026-09-11', '2026-09-16', '2026-09-18'];   // with W1 D1, four in ended weeks
  const without = fixture();
  doneOn(without, ended);
  const withCurrent = fixture();
  doneOn(withCurrent, [...ended, '2026-09-21', '2026-09-22']);

  const a = createGymStore(without).getStats('athlete-a', '2026-09-23').pace;
  const b = createGymStore(withCurrent).getStats('athlete-a', '2026-09-23').pace;
  assert.equal(a.sessionsPerWeek, 2);
  assert.equal(b.sessionsPerWeek, 2);
  assert.equal(b.thisWeekDone, 2);
  // Remaining sessions still count everything done: 32 against 30.
  assert.equal(a.projectedFinish, '2027-01-13');        // ceil(32 × 14 / 4) = 112 days
  assert.equal(b.projectedFinish, '2027-01-06');        // ceil(30 × 14 / 4) = 105 days
});

test('pace with nothing done has no projection rather than an infinite one', () => {
  const { pace } = createGymStore(fixture()).getStats('athlete-b', '2026-09-21');
  assert.equal(pace.sessionsDone, 0);
  assert.equal(pace.sessionsPerWeek, 0);
  assert.equal(pace.projectedFinish, null);
  assert.match(pace.projectionNote, /no pace to project from/);
  assert.equal(pace.plannedFinish, '2026-11-30');
  assert.equal(pace.expectedByNow, 6);
  assert.equal(pace.status, 'behind');
  assert.equal(pace.gap, 6);
  assert.equal(pace.behindWeeks, 2);
  assert.ok(Object.values(pace).every((v) => v === null || typeof v !== 'number' || Number.isFinite(v)));
});

test('pace before the start date owes nothing and divides by nothing', () => {
  const { pace } = createGymStore(fixture()).getStats('athlete-a', '2026-09-01');
  assert.equal(pace.calendarWeeksElapsed, 0);
  assert.equal(pace.sessionsPerWeek, null);
  assert.equal(pace.expectedByNow, 0);
  assert.equal(pace.status, 'onPlan');
});

test('thisWeekDone counts only sessions performed in the current calendar week', () => {
  const root = fixture();
  doneOn(root, ['2026-09-13', '2026-09-14', '2026-09-20']);   // Sunday wk 1, Monday and Sunday wk 2
  const { pace } = createGymStore(root).getStats('athlete-a', '2026-09-17');
  assert.equal(pace.thisWeekDone, 2);
  assert.deepEqual(pace.sessionsPerCalendarWeek.map((w) => w.count), [2, 2]);
  assert.equal(pace.expectedByNow, 3);
  assert.equal(pace.status, 'onPlan');
});

test('listProfiles gives every profile a compact pace object', () => {
  const root = fixture();
  doneOn(root, ['2026-09-11']);
  const profiles = createGymStore(root).listProfiles('2026-09-14');
  assert.equal(profiles.length, 2);
  for (const p of profiles) {
    assert.deepEqual(Object.keys(p.pace).sort(), [
      'behindWeeks', 'expectedByNow', 'gap', 'plannedFinish', 'projectedFinish', 'projectionNote',
      'sessionsDone', 'status', 'thisWeekDone',
    ]);
  }
  assert.deepEqual([profiles[0].pace.status, profiles[0].pace.gap], ['behind', 1]);
  assert.deepEqual([profiles[1].pace.status, profiles[1].pace.gap], ['behind', 3]);
  assert.equal(profiles[1].pace.behindWeeks, 1);
  assert.equal(profiles[1].pace.projectedFinish, null);
});

// ── Second program type: strength-tone ──
//
// A strength-tone athlete never ramps to a max. Their W1 records working sets
// and a handful of isBaseline measurements, some of them rep counts, so the
// store has to file a rep baseline (including a result of 0) and the stats
// view has to show something other than empty 3RM cards.

function toneItem(id, key, extra = {}) {
  return {
    id, block: id.charAt(0).toUpperCase(), exerciseKey: key, label: key, sets: 3, reps: 8,
    repsMax: 10, resultType: 'reps', loadType: 'kg', targetLoad: null, targetPct: null,
    loadNote: '', targetRpe: 7, restSec: 90, isRamp: false, isBaseline: false,
    setsAreOptional: false, pairedWith: null, ...extra,
  };
}

function toneFixture() {
  const root = fixture();
  const write = (rel, obj) => {
    const target = path.join(root, rel);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, JSON.stringify(obj), 'utf8');
  };
  const profiles = JSON.parse(fs.readFileSync(path.join(root, 'profiles.json'), 'utf8'));
  profiles.profiles.push({ id: 'athlete-c', name: 'Athlete C', startDate: '2026-09-14', program: 'strength-tone' });
  write('profiles.json', profiles);
  const baseline = (id, key, resultType) => toneItem(id, key, {
    sets: 2, reps: 1, repsMax: undefined, resultType, loadType: 'bodyweight', targetRpe: null, isBaseline: true,
  });
  const week = (n) => ({
    week: n, block: n === 1 ? 'baseline' : 'foundation', blockLabel: n === 1 ? 'Baseline week' : 'Foundation',
    goal: 'g', retest: n === 1 || n === 5, loadsResolved: n === 1, generatedAt: null,
    days: [
      { day: 1, title: 'Lower + core · knee', estMinutes: 50, warmup: ['rower'], items: [
        toneItem('a-goblet-squat', 'goblet-squat'),
        toneItem('b-dumbbell-step-up', 'dumbbell-step-up', { loadType: 'kg_total_pair', resultType: 'reps_per_side' }),
        toneItem('d-hip-abduction', 'hip-abduction', { loadType: 'setting', reps: 12, repsMax: 15 }),
        baseline('e-front-plank', 'front-plank', 'seconds'),
      ] },
      { day: 2, title: 'Upper + core · pull-up', estMinutes: 55, warmup: ['arm circles'], items: [
        baseline('a-dead-hang', 'dead-hang', 'seconds'),
        baseline('b-band-assisted-pull-up', 'band-assisted-pull-up', 'reps'),
        baseline('b-pull-up', 'pull-up', 'reps'),
        toneItem('c-lat-pulldown', 'lat-pulldown', { loadType: 'setting' }),
      ] },
      { day: 3, title: 'Lower + core · hip', estMinutes: 50, warmup: ['rower'], items: [
        toneItem('a-dumbbell-romanian-deadlift', 'dumbbell-romanian-deadlift', { loadType: 'kg_total_pair' }),
      ] },
    ],
  });
  for (let n = 1; n <= 12; n += 1) write(`athlete-c/weeks/W${n}.json`, week(n));
  write('athlete-c/maxes.json', {});
  return root;
}

const toneSet = (itemId, n, load, loadType, reps, rpe = null) => ({ itemId, set: n, load, loadType, reps, rpe, note: '' });

test('listProfiles passes the program through and treats a missing one as cycling', () => {
  const profiles = createGymStore(toneFixture()).listProfiles('2026-09-13');
  assert.deepEqual(profiles.map((p) => [p.id, p.program]), [
    ['athlete-a', 'cycling'], ['athlete-b', 'cycling'], ['athlete-c', 'strength-tone'],
  ]);
  const c = profiles[2];
  assert.deepEqual(c.nextSession, { week: 1, day: 1 });
  assert.equal(c.pace.status, 'onPlan');
});

test('a strength-tone week keeps the sequence rules: D1 up next, D2 and D3 locked', () => {
  const week = createGymStore(toneFixture()).getWeek('athlete-c', 1);
  assert.deepEqual(week.days.map((d) => [d.upNext, d.locked]), [[true, false], [false, true], [false, true]]);
  assert.equal(week.days[0].items[0].repsMax, 10);
});

test('rep-count baselines are filed, and a strict pull-up result of 0 is kept rather than dropped', () => {
  const root = toneFixture();
  const store = createGymStore(root);
  const days = {
    1: [toneSet('a-goblet-squat', 1, 12, 'kg', 10, 7), toneSet('e-front-plank', 1, null, 'bodyweight', 45)],
    2: [
      toneSet('a-dead-hang', 1, null, 'bodyweight', 18), toneSet('a-dead-hang', 2, null, 'bodyweight', 22),
      toneSet('b-band-assisted-pull-up', 1, null, 'bodyweight', 6),
      toneSet('b-pull-up', 1, null, 'bodyweight', 0), toneSet('b-pull-up', 2, null, 'bodyweight', 0),
      toneSet('c-lat-pulldown', 1, 5, 'setting', 10, 7),
    ],
  };
  for (const day of [1, 2]) {
    store.saveSession('athlete-c', 1, day, { entries: days[day] });
    store.finishSession('athlete-c', 1, day, new Date(`2026-09-1${4 + day}T18:00:00`));
  }
  const maxes = JSON.parse(fs.readFileSync(path.join(root, 'athlete-c', 'maxes.json'), 'utf8'));
  assert.deepEqual(Object.keys(maxes).sort(), ['band-assisted-pull-up', 'dead-hang', 'front-plank', 'pull-up']);
  assert.equal(maxes['dead-hang'].seconds, 22);
  assert.equal(maxes['band-assisted-pull-up'].reps, 6);
  assert.equal(maxes['pull-up'].reps, 0);
  assert.equal(maxes['front-plank'].seconds, 45);
  // Working sets are never promoted: no 3RM, no estimated 1RM, nothing for goblet squat.
  for (const value of Object.values(maxes)) {
    assert.equal(value.threeRm, undefined);
    assert.equal(value.e1rm, undefined);
  }
});

test('a re-checked rep baseline archives the earlier count onto history', () => {
  const root = toneFixture();
  const store = createGymStore(root);
  store._writeJson(path.join(root, 'athlete-c', 'maxes.json'), {
    'pull-up': { reps: 0, testedWeek: 1, testedOn: '2026-09-16', history: [] },
  });
  // W5 D2 reuses the same item shapes in this fixture.
  store.saveSession('athlete-c', 5, 2, { entries: [toneSet('b-pull-up', 1, null, 'bodyweight', 1)] });
  store.finishSession('athlete-c', 5, 2, new Date('2026-10-14T18:00:00'));
  const maxes = JSON.parse(fs.readFileSync(path.join(root, 'athlete-c', 'maxes.json'), 'utf8'));
  assert.deepEqual(maxes['pull-up'].history, [{ week: 1, reps: 0 }]);
  assert.equal(maxes['pull-up'].reps, 1);
  const trend = createGymStore(root).getStats('athlete-c', '2026-10-14').baselineTrend['pull-up'];
  assert.deepEqual(trend, { unit: 'reps', points: [{ week: 1, value: 0 }, { week: 5, value: 1 }] });
});

test('getStats for a strength-tone athlete has no 1RM trend but a working-load trend and baselines', () => {
  const root = toneFixture();
  const store = createGymStore(root);
  store.saveSession('athlete-c', 1, 1, { entries: [
    toneSet('a-goblet-squat', 1, 10, 'kg', 10, 6),
    toneSet('a-goblet-squat', 2, 12, 'kg', 10, 7),
    toneSet('a-goblet-squat', 3, 12, 'kg', 9, 7),
    toneSet('b-dumbbell-step-up', 1, 8, 'kg_total_pair', 10, 7),
    toneSet('d-hip-abduction', 1, 6, 'setting', 15, 7),
    toneSet('e-front-plank', 1, null, 'bodyweight', 40),
  ] });
  store.finishSession('athlete-c', 1, 1, new Date('2026-09-15T18:00:00'));
  const stats = createGymStore(root).getStats('athlete-c', '2026-09-15');
  assert.equal(stats.program, 'strength-tone');
  assert.deepEqual(stats.maxTrend, {});
  assert.deepEqual(stats.loadTrend['goblet-squat'],
    { label: 'goblet-squat', loadType: 'kg', points: [{ week: 1, load: 12, reps: 10 }] });
  assert.deepEqual(stats.loadTrend['dumbbell-step-up'].points, [{ week: 1, load: 8, reps: 10 }]);
  // A machine pin is not kilograms, so it has no load trend.
  assert.equal(stats.loadTrend['hip-abduction'], undefined);
  assert.equal(stats.baselines['front-plank'].seconds, 40);
  assert.deepEqual(stats.baselineTrend['front-plank'], { unit: 'seconds', points: [{ week: 1, value: 40 }] });
  // 12×10 + 10×10 + 12×9 on the squat, 8×10 per side on the step-up.
  assert.equal(stats.weeks[0].tonnage, 120 + 100 + 108 + 160);
});

test('a cycling athlete reports its program too, and its stats keep the 1RM trend', () => {
  const stats = createGymStore(toneFixture()).getStats('athlete-a', '2026-09-13');
  assert.equal(stats.program, 'cycling');
  assert.deepEqual(stats.maxTrend['back-squat'], [{ week: 1, e1rm: 75.6, threeRm: 70 }]);
  assert.deepEqual(stats.baselineTrend, {});
});
