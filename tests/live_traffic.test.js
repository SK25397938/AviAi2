const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const html = fs.readFileSync(path.join(__dirname, "../static/sim.html"), "utf8");
const fn = name => html.match(new RegExp("function " + name + "\\([^]*?^}", "m"))[0];

test("clock-free snapshots update existing markers, traffic rows and pause control", () => {
  const elements = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(m => [m[1], {}]));
  const requests = [];
  const ctx = {
    document: {getElementById: id => elements.get(id)}, location: {host: "localhost"},
    WebSocket: class {}, performance, wsTextEncoder: new TextEncoder(), aviPerf: null,
    acData: [], selectedCs: null, testSessionId: null, markers: {}, map: {},
    applyTestSessionState() {}, renderDepartureQueue() {}, updateHoldingVisualization() {},
    recordAircraftPositions() {}, updateAircraftMarkers() {}, makeIcon: () => ({style: {}}),
    maplibregl: {Marker: class {
      setLngLat(position) { this.position = Array.from(position); return this; }
      addTo() { return this; }
    }},
    fetch: (url, options) => requests.push([url, options.method]),
  };
  vm.runInNewContext(["loadAircraft", "addAircraftMarkers", "renderTrafficList", "togglePause"]
    .map(fn).join("\n") + "\nloadAircraft()", ctx);
  const aircraft = [
    {callsign: "SAS161", phase: "DEPARTURE", type: "A320", lon: 72.87, lat: 19.09},
    {callsign: "UAE120", phase: "ARRIVAL", type: "B777", lon: 73.12, lat: 19.24},
  ];
  const send = running => ctx.socket.onmessage({data: JSON.stringify({
    clock: {running, speed: 1, simulation_time: "2026-12-02T10:20:30"}, aircraft,
    session: {session_mode: "NORMAL"}, departure_queue: [], runway_occupancy: {},
  })});
  assert.doesNotMatch(html, /data-speed=|onclick="setSpeed/);
  assert.match(html, /id="ppBtn" onclick="togglePause\(\)"/);
  send(true);
  const markers = aircraft.map(ac => ctx.markers[ac.callsign].marker);
  aircraft.forEach((ac, i) => {
    assert.deepEqual(markers[i].position, [ac.lon, ac.lat]);
    assert.ok(elements.get("trafficBody").innerHTML.includes('data-cs="' + ac.callsign + '"'));
  });
  assert.equal(elements.has("simClock"), false);
  assert.equal(elements.get("ppBtn").innerHTML, "&#9208;");
  ctx.togglePause();
  send(false);
  assert.equal(elements.get("ppBtn").innerHTML, "&#9654;");
  ctx.togglePause();
  aircraft.forEach((ac, i) => assert.equal(ctx.markers[ac.callsign].marker, markers[i]));
  assert.deepEqual(requests, [["/simulation/pause", "POST"], ["/simulation/resume", "POST"]]);
});
