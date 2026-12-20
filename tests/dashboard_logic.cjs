// Run the inline functions in an isolated context with an in-memory BLE stub.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const html = fs.readFileSync("web/geo_pet.html", "utf8");
const source = html.split("<script>")[1].split("/* ======================== Bootstrap")[0];
const radio = {};
const notices = [];
const players = [];
const requests = [];
const controls = {};
const radioEvents = [];
const sandbox = {
  TextEncoder, TextDecoder, navigator: { bluetooth: radio }, notices, requests, clearTimeout,
  setTimeout(fn, ms) { radioEvents.push(["wait", ms]); fn(); },
  window: { AudioContext: class {
    constructor() { throw Error("No audio context"); }
  }},
  document: { getElementById: id => controls[id] ||= {classList: {remove() {}, add() {}}} },
  Audio: class {
    constructor() { players.push(this); }
    pause() {}
    play() { return Promise.resolve(); }
  }
};
vm.runInNewContext(source + [
  "showToast = text => notices.push(text);",
  "pollState = async () => {};",
  "renderVisitTab = () => {};",
  "postJson = async path => requests.push(path);",
  "globalThis.api = {parsePassCard, connectWebBluetoothStreetPass, mapPoint, linkStatus, locationLabel,",
  "  toggleVisitAudio, toggleBrowserRecord, closeBrowserCapture};",
  "})();"
].join("\n"), sandbox);
const ui = sandbox.api;
const utf = new TextEncoder();
const valid = "PASS|test|团子|SZ|8|小鱼";
const card = new Uint8Array(160);
card.set(utf.encode(valid));
assert.equal(ui.parsePassCard(new DataView(card.buffer)).gift, "小鱼");
for (const s of ["", "PASS|test|猫|SH|2", valid + "|extra", valid.replace("|8|", "|0|")])
  assert.throws(() => ui.parsePassCard(utf.encode(s)));
const point = {lat: 22, lon: 114, gcj_lat: 22.1, gcj_lon: 114.1};
assert.deepEqual([...ui.mapPoint(point, true)], [22, 114]);
assert.deepEqual([...ui.mapPoint(point, false)], [22.1, 114.1]);
const pet = {online: true, net_online: true, mqtt_online: true, mqtt_tls: true};
assert.equal(ui.linkStatus(pet, {connected:true}).text, "4G MQTTS 在线");
for (const k of ["online", "net_online", "mqtt_online"])
  assert.equal(ui.linkStatus({...pet,[k]:false}, {connected:true}).online, false);
assert.equal(ui.linkStatus(pet, {connected:false}).online, false);
assert.equal(ui.linkStatus({...pet,is_demo:true}, {connected:true}).online, false);
assert.equal(ui.locationLabel({loc_source:"home_fallback"}), "默认位置");
assert.ok(!html.includes("api/streetpass/report"));
async function testGATT() {
  for (const mode of ["valid", "legacy", "bad", "failed"]) {
    radioEvents.length = 0;
    let closed = 0, writes = 0;
    const service = {getCharacteristic: async (id) => {
      assert.ok(id === 0xfff1 || id === 0xfff2);
      if (id === 0xfff1) return {readValue: async () => mode === "bad" ? utf.encode("no") : card};
      const write = method => async bytes => {
        ++writes;
        assert.equal(new TextDecoder().decode(bytes), "PASS|web_guest|网页擦肩猫|SH|5|生煎小鱼干");
        radioEvents.push(method);
        if (mode === "failed") throw Error("test");
      };
      return {
        writeValue: write("legacy"),
        writeValueWithResponse: mode === "legacy" ? undefined : write("confirmed")
      };
    }};
    const gatt = {
      connected: true,
      connect: async () => ({getPrimaryService: async id => {assert.equal(id, 0xfff0); return service;}}),
      disconnect: () => { ++closed; radioEvents.push("disconnect"); }
    };
    radio.requestDevice = async () => ({gatt});
    await ui.connectWebBluetoothStreetPass();
    assert.equal(closed, 1);
    assert.equal(writes, mode === "bad" ? 0 : 1);
    const msg = notices.pop();
    if (mode === "valid" || mode === "legacy") {
      assert.deepEqual(radioEvents, [mode === "legacy" ? "legacy" : "confirmed", ["wait", 500], "disconnect"]);
      assert.ok(msg.includes("团子 · SZ Lv.8 · 小鱼") && msg.includes("以掌机为准"));
    } else {
      assert.deepEqual(radioEvents, mode === "bad" ? ["disconnect"] : ["confirmed", "disconnect"]);
      assert.ok(msg.includes("未完成"));
    }
  }
}
async function testAudio() {
  ui.toggleVisitAudio("first", "");
  ui.toggleVisitAudio("second", "");
  players[0].onended();
  players[1].onerror();
  ui.toggleVisitAudio("third", "");
  ui.toggleVisitAudio("third", "");
  players[2].onended();
  assert.deepEqual(requests, []);
  ui.toggleVisitAudio("last", "");
  players[3].onended();
  players[3].onended();
  assert.deepEqual(requests, ["api/visits/last/played"]);

  // Synthetic tracks only, no browser or real microphone.
  let stops = 0;
  const stream = {getTracks: () => [{stop() { ++stops; }}]};
  sandbox.navigator.mediaDevices = {getUserMedia: async () => stream};
  await ui.toggleBrowserRecord();
  assert.equal(stops, 1);
  assert.equal(controls.btnSendVisit.disabled, false);
  let resolve;
  sandbox.navigator.mediaDevices.getUserMedia = () => new Promise(r => resolve = r);
  const pending = ui.toggleBrowserRecord();
  ui.closeBrowserCapture();
  resolve(stream);
  await pending;
  assert.equal(stops, 2);
  assert.equal(controls.btnRecBrowser.disabled, false);
  assert.deepEqual(requests, ["api/visits/last/played"]);
}
assert.equal(ui.locationLabel({loc_source:"gnss_live", is_demo:true}), "演示位置");
assert.equal(ui.locationLabel({loc_source:"gnss_live", online:false}), "上次定位");
testGATT().then(testAudio).catch(err => { console.error(err); process.exitCode = 1; });
