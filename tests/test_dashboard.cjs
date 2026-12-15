const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(require('node:path').join(__dirname, '../static/index.html'), 'utf8');
const script = new vm.Script(html.split('<script>')[1].split('</script>')[0]);
const nextTurn = () => new Promise(resolve => setImmediate(resolve));

function harness(fetch) {
  const elements = new Map();
  let socket;
  const get = id => {
    if (!elements.has(id)) elements.set(id, {textContent: '', style: {setProperty() {}},
      classList: {toggle() {}}, setAttribute() {}});
    return elements.get(id);
  };
  script.runInNewContext({
    document: {getElementById: get, documentElement: {dataset: {}}},
    matchMedia: () => ({matches: false, addEventListener() {}}),
    location: {protocol: 'http:', host: 'localhost'},
    localStorage: {getItem: () => null, setItem() {}},
    WebSocket: class {constructor() {socket = this;}},
    fetch, AbortSignal, setTimeout() {}, setInterval() {},
  });
  return {get, socket};
}

function snapshot(remaining) {
  return {codex: {status: 'ok', five_hour_remaining: remaining, last_provider_update: new Date().toISOString()}};
}

const response = data => ({ok: true, json: async () => data});

test('fresh dashboard loads over HTTP without WebSocket upgrades', async () => {
  const {get} = harness(async url => {
    assert.equal(url, '/api/usage');
    return response(snapshot(87));
  });
  await nextTurn();
  assert.equal(get('codex-five').textContent, '87.0%');
});

test('a slow HTTP fallback cannot overwrite a newer WebSocket snapshot', async () => {
  let finish;
  const {get, socket} = harness(() => new Promise(resolve => {finish = resolve;}));
  socket.onmessage({data: JSON.stringify(snapshot(90))});
  finish(response(snapshot(60)));
  await nextTurn();
  assert.equal(get('codex-five').textContent, '90.0%');
});
