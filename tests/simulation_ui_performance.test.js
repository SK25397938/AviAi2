const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const page = fs.readFileSync(path.join(__dirname, "..", "static", "sim.html"), "utf8");

function instructionRenderer() {
  const html = fs.readFileSync(path.join(__dirname, "..", "static", "commands.html"), "utf8");
  const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  let writes = 0;
  class Element {
    constructor(id) {
      this.id = id;
      this.children = [];
      this.text = "";
    }
    get connected() { return this === feed || Boolean(this.parent?.connected); }
    set textContent(value) {
      if (this.connected) writes++;
      this.text = value;
    }
    append(...nodes) {
      if (this.connected) writes++;
      for (const node of nodes) {
        node.parent = this;
        this.children.push(node);
      }
    }
    replaceChildren(...nodes) {
      this.children = [];
      this.append(...nodes);
    }
    cloneNode() {
      const copy = new Element(this.id);
      copy.append(...this.children.map(child => child.cloneNode(true)));
      return copy;
    }
    *walk() {
      yield this;
      for (const child of this.children) yield* child.walk();
    }
    querySelector(selector) {
      return [...this.walk()].find(node => "#" + node.id === selector);
    }
  }
  const feed = new Element("main");
  feed.append(...["depCount", "depList", "arrCount", "arrList"].map(id => new Element(id)));
  writes = 0;
  let socket;
  vm.runInNewContext(script, {
    window: {}, location: {protocol: "http:", host: "localhost"},
    WebSocket: class { constructor() { socket = this; } },
    document: {
      querySelector: () => feed, getElementById: () => new Element(),
      createElement: () => new Element()
    },
    console: {error: (...args) => assert.fail(args.join(" "))}
  });
  return {
    send(log, aircraft = []) {
      socket.onmessage({data: JSON.stringify({instruction_log: log, aircraft})});
    },
    writes: () => writes,
    rows: id => [...feed.querySelector("#" + id).walk()]
      .filter(node => node.className === "instruction").map(node => node.text)
  };
}

test("500-entry WebSocket instruction snapshots use one DOM write and skip repeats", () => {
  const {send, writes, rows} = instructionRenderer();
  const entries = Array.from({length: 500}, (_, index) => ({
    time: `12:00:${String(index % 60).padStart(2, "0")}`,
    callsign: `AC${index}`,
    controller: "Arrival",
    instruction: `Proceed to FIX${index}`
  }));

  entries[0].controller = "ATC";
  const active = [{callsign: "AC0", phase: "DEPARTURE"}];
  send(entries, active);
  assert.equal(writes(), 1);
  assert.deepEqual(rows("depList"), ["Proceed to FIX0"]);
  assert.equal(rows("arrList").length, 499);
  send(entries, active);
  assert.equal(writes(), 1, "freshly parsed identical snapshot causes no DOM writes");

  active[0].phase = "FINAL";
  send(entries, active);
  assert.equal(writes(), 2);
  assert.equal(rows("arrList").length, 500);
  const next = entries.slice(1).concat({
    time: "12:01:00", callsign: "AC500", controller: "Arrival", instruction: "Proceed to APP32"
  });
  send(next, active);
  assert.equal(writes(), 3);
  assert.equal(rows("arrList").length, 500);
  assert.equal(rows("arrList")[0], "Proceed to APP32");
  assert.ok(!rows("arrList").includes("Proceed to FIX0"));
});

test("WebSocket handler does not dump full aircraft payloads to the console", () => {
  assert.doesNotMatch(page, /console\.log\([\s\S]{0,100}"Aircraft received:"[\s\S]{0,100}acData/);
});

test("aircraft guidance is indexed and submitted once per WebSocket map update", () => {
  const update = page.match(/function updateAircraftMarkers\(\)\s*\{[\s\S]*?\n\}/);
  const guidance = page.match(/function updateGuidance\(ac\)\s*\{[\s\S]*?\n\}/);
  assert.ok(update && guidance, "aircraft update functions exist");
  assert.match(update[0], /new Map\(acData\.map/);
  assert.match(page, /new Map\(airportGraph\.nodes\.map/);
  assert.match(page, /new Map\(points\.map/);
  assert.equal((update[0].match(/\.setData\(/g) || []).length, 1,
    "guidance source receives one full collection after all simulated aircraft are processed");
  assert.doesNotMatch(guidance[0], /\.setData\(/,
    "per-aircraft guidance calculation does not submit a full GeoJSON source");
});

test("the animation frame does not rewrite static WebSocket marker positions", () => {
  const tick = page.match(/async function tick\(now\)\s*\{[\s\S]*?\n\}/);
  assert.ok(tick, "animation loop exists");
  assert.doesNotMatch(tick[0], /interpolateAircraftMarkers|setLngLat/);
  assert.match(page, /new URLSearchParams\(location\.search\)\.has\("perf"\)/,
    "detailed performance reporting is opt-in");
  assert.match(page, /\["zoomstart","zoom","zoomend","move","moveend","resize","render","idle"\]/,
    "MapLibre zoom, pan and resize events are included in performance diagnostics");
});

test("simulation and legacy pages contain no terrain elevation feature or module", () => {
  const legacyPages = ["bakup.html", "fff.html"].map(name =>
    fs.readFileSync(path.join(__dirname, "..", name), "utf8"));
  for (const [name, source] of [["simulation page", page], ...legacyPages.map((source, index) =>
    [["backup page", "alternate legacy page"][index], source])]) {
    assert.doesNotMatch(source, /terrain[_ -]?(elevation|controller|status|threshold|panel|scale)|TerrainElevation|data-layer="terrain"/i,
      `${name} has no terrain elevation UI, loader, or controller`);
  }
  assert.equal(fs.existsSync(path.join(__dirname, "..", "app", "static", "js", "terrain_elevation.js")), false,
    "terrain renderer module is removed");
});

test("Tower history stays chronological and separate from arrivals after aircraft leave", () => {
  const {send, rows} = instructionRenderer();
  const events = ["Cleared for takeoff", "Takeoff clearance revoked", "Cleared for takeoff", "Takeoff roll commenced"];
  const log = events.map(instruction => ({controller: "Tower", callsign: "KLM158", instruction}));
  log.splice(2, 0, {controller: "Approach", callsign: "DLH150", instruction: "Proceed to FAF"});
  send(log);
  assert.deepEqual(rows("depList"), events);
  assert.deepEqual(rows("arrList"), ["Proceed to FAF"]);
});
