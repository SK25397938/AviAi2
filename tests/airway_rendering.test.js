const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const html = fs.readFileSync(path.join(__dirname, "..", "static", "sim.html"), "utf8");

function extractFunction(name) {
  const match = html.match(new RegExp(`(?:async )?function ${name}\\([\\s\\S]*?\\n\\}`));
  assert.ok(match, `${name} exists`);
  return match[0];
}

test("airway line and label layers are registered on visible GeoJSON sources", () => {
  const sources = new Map();
  const layers = new Map();
  const map = {
    __mumbaiAirwayHandlersBound: false,
    addSource: (id, source) => sources.set(id, source),
    getSource: id => sources.get(id),
    addLayer: layer => layers.set(layer.id, layer),
    getLayer: id => layers.get(id),
    on: () => {},
    getCanvas: () => ({style: {}}),
  };
  class Popup {
    setLngLat() { return this; }
    setHTML() { return this; }
    addTo() { return this; }
  }
  const initialize = new Function("map", "maplibregl", "escapeLogText",
    `${extractFunction("initializeMumbaiAirwayLayers")}; return initializeMumbaiAirwayLayers;`)(
      map, {Popup}, value => String(value),
    );
  initialize();

  assert.equal(sources.get("mumbai-fir-airways").type, "geojson");
  assert.equal(layers.get("mumbai-fir-airways-line").source, "mumbai-fir-airways");
  assert.equal(layers.get("mumbai-fir-airways-line").type, "line");
  assert.equal(layers.get("mumbai-fir-airways-labels").source, "mumbai-fir-airways");
  assert.deepEqual(layers.get("mumbai-fir-airways-labels").layout["text-field"],
    ["get", "airway_label"]);
  assert.equal(layers.get("mumbai-fir-airways-labels").layout["text-allow-overlap"], true);
  assert.equal(layers.get("mumbai-fir-airways-line").layout.visibility, undefined);
  assert.match(html, /type="checkbox" checked data-layer="airwayNetwork"/);
});

test("airway API LineStrings are passed intact to the MapLibre source", async () => {
  const calls = [];
  const feature = {
    type: "Feature",
    properties: {airway: "TEST", airway_label: "TEST"},
    geometry: {type: "LineString", coordinates: [[72, 19], [73, 20]]},
  };
  const data = {
    connections: {type: "FeatureCollection", features: [feature]},
    waypoints: {type: "FeatureCollection", features: []},
    conflicts: {type: "FeatureCollection", features: []},
    rendered_airways: ["TEST"],
    summary: {connection_features: 1},
  };
  const sources = {
    "mumbai-fir-airways": {setData: value => calls.push(["lines", value])},
    "mumbai-fir-airway-waypoints": {setData: value => calls.push(["waypoints", value])},
    "mumbai-fir-airway-conflicts": {setData: value => calls.push(["conflicts", value])},
  };
  const map = {getSource: id => sources[id]};
  const fetch = async url => {
    assert.equal(url, "/simulation/mumbai-fir-airways");
    return {ok: true, json: async () => data};
  };
  const load = new Function("fetch", "map", "console",
    `${extractFunction("loadMumbaiFIRAirways")}; return loadMumbaiFIRAirways;`)(
      fetch, map, {info() {}, error(error) { throw error; }},
    );

  await load();
  assert.deepEqual(calls[0], ["lines", data.connections]);
  assert.equal(calls[0][1].features[0].geometry.type, "LineString");
  assert.equal(calls[0][1].features[0].properties.airway_label, "TEST");
});
