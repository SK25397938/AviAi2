<div align="center">

# ✈️ AviAi

### Autonomous Aviation Intelligence & Airport Simulation

**An AI-powered airport digital twin that simulates aircraft operations, coordinates arrival traffic, predicts conflicts, manages holding patterns, dynamically allocates approach clearances and coordinates runway operations.**

![Python](https://img.shields.io/badge/Python-3.x-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-backend-009688?logo=fastapi&logoColor=white)
![MapLibre](https://img.shields.io/badge/MapLibre-maps-396CB2)
![Groq](https://img.shields.io/badge/LLM-Groq-FF7000)
![Redis](https://img.shields.io/badge/State-Redis-DC382D?logo=redis&logoColor=white)
![WebSockets](https://img.shields.io/badge/Realtime-WebSockets-4A154B)
![Tests](https://img.shields.io/badge/tests-pytest%20%2B%20JS-brightgreen)
![Status](https://img.shields.io/badge/status-experimental-orange)

**Current airport implementation:** Chhatrapati Shivaji Maharaj International Airport (VABB), Mumbai

</div>

---

## Table of Contents

1. [Project Overview](#1-project-overview)
2. [Recent Development Highlights](#2-recent-development-highlights)
3. [System Architecture](#3-system-architecture)
4. [VABB Airport Digital Twin](#4-vabb-airport-digital-twin)
5. [Airway Network and Cruise Routing](#5-airway-network-and-cruise-routing)
6. [Arrival Route Network](#6-arrival-route-network)
7. [Holding Pattern Network](#7-holding-pattern-network)
8. [Dynamic Approach Allocation](#8-dynamic-approach-allocation)
9. [Arrival Fallback Navigation](#9-arrival-fallback-navigation)
10. [Multi-Level Holding and Fairness](#10-multi-level-holding-and-fairness)
11. [Predictive Conflict Detection and Separation](#11-predictive-conflict-detection-and-separation)
12. [Runway Operations and Departure Queue](#12-runway-operations-and-departure-queue)
13. [Aircraft Navigation and Physics](#13-aircraft-navigation-and-physics)
14. [Hybrid AI and Deterministic Control](#14-hybrid-ai-and-deterministic-control)
15. [Simulation Engine and Real-Time Architecture](#15-simulation-engine-and-real-time-architecture)
16. [Synthetic Traffic Generation](#16-synthetic-traffic-generation)
17. [Test Mode and Simulation Isolation](#17-test-mode-and-simulation-isolation)
18. [Real-Time Operational Dashboard](#18-real-time-operational-dashboard)
19. [Technology Stack](#19-technology-stack)
20. [Project Structure](#20-project-structure)
21. [Installation and Setup](#21-installation-and-setup)
22. [Testing](#22-testing)
23. [Development Roadmap and Current Direction](#23-development-roadmap-and-current-direction)
24. [Project Scope and Safety](#24-project-scope-and-safety)
25. [References](#25-references)
26. [Author](#26-author)

---

## 1. Project Overview

AviAi is an autonomous aviation intelligence and air traffic control simulation platform that models the operational complexity of a modern airport and its surrounding terminal airspace.

Rather than being a conventional flight tracker, AviAi creates a continuously evolving simulation in which aircraft follow configured airport routes, interact with AI-driven controllers, receive dynamic traffic instructions, enter holding patterns, progress towards approach clearance and share runways with departing traffic.

Increasing air traffic makes arrival sequencing, shared navigation fixes, approach allocation, holding, runway coordination and aircraft separation harder to manage. AviAi addresses this with a **hybrid architecture**: an LLM *recommends* operational actions, while deterministic navigation, physics, trajectory prediction and safety validation *decide whether they are allowed*.

### Core capabilities

```mermaid
mindmap
  root((AviAi))
    Controllers
      Arrival
      Tower
      Ground
    Arrival Management
      Dynamic route progression
      Multi-aircraft approach allocation
      Global fallback navigation
    Holding
      Published holds
      Synthetic holds
      Multi-level distribution
    Safety
      Predictive conflict detection
      Separation management
      Deterministic validation
    Airport Operations
      Runway occupancy tracking
      FIFO departure queue
      Takeoff clearance lifecycle
    Airspace
      Verified airway network
      Bidirectional cruise traffic
      Airway transitions
    Simulation
      Aircraft physics
      Centralized publisher
      Isolated Test Mode
    Visualization
      MapLibre map
      Aircraft inspector
      ATC decision logs
```

---

## 2. Recent Development Highlights

A summary of the latest improvements. Each area is described in detail in its own section.

| Area | What changed | Details |
|---|---|---|
| 🛣️ **Airway network** | Expanded verified airway connections, connected transitions via shared fixes, bidirectional cruise routing, endpoint validation | [Section 5](#5-airway-network-and-cruise-routing) |
| 🧠 **AI ATC intelligence** | Broader decision coverage, richer context inputs, `gpt-oss-120b` primary / `gpt-oss-20b` fallback, event-triggered calls, queueing and retries | [Section 14](#14-hybrid-ai-and-deterministic-control) |
| 🎯 **Predictive separation** | ETA-based analysis at shared fixes, speed reduction before holding, smarter hold activation and release | [Section 11](#11-predictive-conflict-detection-and-separation) |
| 🛫 **Runway operations** | Occupancy tracking, FIFO queue, clearance revoke and reissue, persistent Tower command history | [Section 12](#12-runway-operations-and-departure-queue) |
| ⚙️ **Real-time engine** | Central simulation publisher, one-second physics steps, pause and resume, reusable map markers, rolling command feed | [Section 15](#15-simulation-engine-and-real-time-architecture) |
| 🚦 **Traffic generation** | Independent audit of arrivals, departures and cruise over a controlled 3,600 s run, OpenSky disabled by default | [Section 16](#16-synthetic-traffic-generation) |
| ✅ **Testing** | Regression coverage for airways, cursors, holding, runway clearance, publisher and frontend | [Section 22](#22-testing) |

---

## 3. System Architecture

AviAi separates operational intelligence, AI recommendations, simulation execution and visualization into distinct layers.

```mermaid
flowchart TB
    subgraph UI["Operational Interface"]
        MAP["MapLibre Simulation Map"]
        DASH["Airport Dashboard"]
        AIRCRAFT["Aircraft Inspector"]
        LOG["ATC Decision Logs and Command Feed"]
        TEST["Test Mode"]
    end

    subgraph API["Backend API"]
        FASTAPI["FastAPI"]
        PUB["Centralized Simulation Publisher"]
        WS["WebSocket Snapshot Streaming"]
        SESSION["Simulation Session Management"]
    end

    subgraph SIM["Simulation Engine"]
        WORLD["Simulation World"]
        PHYSICS["Aircraft Physics"]
        NAV["Navigation and Guidance"]
        HOLD["Holding Manager"]
        ALLOC["Approach Allocator"]
        RWY["Runway and Departure Queue"]
        TRAFFIC["Traffic Generation"]
    end

    subgraph INTEL["Aviation Intelligence"]
        ARR["Arrival Intelligence"]
        TOWER["Tower Intelligence"]
        GROUND["Ground Intelligence"]
        TRAJECTORY["Trajectory Prediction"]
        CONFLICT["Conflict Detection"]
        SEQUENCE["Arrival Sequencing"]
    end

    subgraph AI["AI Decision Layer"]
        GROQ["Groq LLM"]
        VALIDATION["Deterministic Safety Validation"]
    end

    subgraph DATA["Aviation Data"]
        ROUTES["Arrival, Departure and Airway Routes"]
        FIXES["Navigation Waypoints"]
        HOLDS["Holding Route Definitions"]
        STATE["Aircraft, Reservation and Tower History State"]
    end

    UI <--> API
    API <--> SIM
    SIM <--> INTEL
    INTEL <--> AI
    SIM <--> DATA
    INTEL <--> DATA
```

### Component responsibilities

| Component | Responsibility |
|---|---|
| **FastAPI** | Backend endpoints and operational APIs |
| **Simulation Publisher** | Single owner of world advancement; produces snapshots for all clients |
| **WebSockets** | Real-time aircraft and simulation state delivery |
| **Simulation World** | Active aircraft and simulation lifecycle |
| **Aircraft Physics** | Position, velocity, heading, speed and altitude |
| **Navigation Guidance** | Waypoint progression, route following and cursor synchronization |
| **Arrival Intelligence** | Arrival sequencing and approach decisions |
| **Tower Intelligence** | Runway occupancy, takeoff clearance and command history |
| **Holding Manager** | Holding entry, circuits, release and rejoin |
| **Approach Allocator** | Approach selection and reservation ownership |
| **Conflict Detection** | Predicted traffic separation |
| **Groq LLM** | Operational decision recommendations |
| **Safety Validator** | Validation before operational actions are committed |
| **MapLibre** | Interactive airport and airspace visualization |

---

## 4. VABB Airport Digital Twin

AviAi models the navigation environment around Mumbai Airport using structured aviation navigation data. The digital twin includes:

- Airport navigation waypoints
- Configured arrival route geometry
- Verified en-route airway segments
- Approach entry points
- Published holding fixes
- Simulation-generated (synthetic) holding fixes
- Holding racetrack geometry
- Route transitions and rejoin points
- Aircraft navigation profiles

### Operational map layers

| Layer | Content |
|---|---|
| Aircraft | Positions and callsign labels |
| Routes | Active arrival and departure routes |
| Airways | Configured airways (visualization set) |
| Fixes | Navigation fixes and waypoint labels |
| Approach | Approach entry markers |
| Holding | Holding pattern geometry |
| Guidance | Aircraft trails and guidance |
| Decisions | Operational decision information |
| Inspector | Aircraft-specific state inspection |

---

## 5. Airway Network and Cruise Routing

AviAi's airway network has been expanded so the simulation can generate, interpret and manage aircraft routes across the configured Mumbai FIR airspace.

### Capabilities

- Additional **verified airway connections** and navigation fixes
- **Connected airway transitions** using validated shared fixes
- **Bidirectional cruise traffic** across eligible airways
- Improved **route continuity** when aircraft move between connected airways
- Support for **terminal airway connections** and short airway segments
- Improved **route cursor synchronization**, so aircraft follow the correct active waypoint after route changes
- **Airway endpoint validation**, preventing spawns at invalid or disconnected locations
- Handling of airway continuation, including the **N571 → V2** transition (DOGET departures on N571 join V2 at SUGID)
- A clear separation between airways **available for map visualization** and those **eligible for cruise traffic spawning**

> The configured network supports the project's **verified airway set**. It does not attempt to represent every airway in the Mumbai FIR.

### Cruise airways and endpoint pairs

Cruise traffic spawns from verified, source-ordered geometry. Every route edge must exist before an airway is used.

| Airway | Forward endpoint | Reverse endpoint |
|---|---|---|
| V1 | KARKU | BBB |
| W14 | EXOLU | TAXUN |
| G450 | TAMID | ORLID |
| A474 | BODAR | MURUS |
| B459 | BBB | CLAVA |
| P751 | ANGAL | BBB |
| N571 | AGELA | DOGET |

Shared fixes can be endpoints on one airway and intermediate fixes on another.

```mermaid
flowchart LR
    classDef ok fill:#d4edda,stroke:#1e8449,color:#000
    classDef bad fill:#f8d7da,stroke:#c0392b,color:#000

    A["Verified airway data"] --> B["Validate endpoints<br/>and route edges"]
    B -->|valid| C["Eligible for cruise spawning"]:::ok
    B -->|invalid or disconnected| D["Rejected: no spawn"]:::bad
    C --> E["Spawn at selected end<br/>(forward / reverse)"]
    E --> F["Follow airway"]
    F --> G{"Connected airway<br/>at shared fix?"}
    G -->|Yes| H["Transition and<br/>sync route cursor"]
    H --> F
    G -->|No| I["Continue to airway end"]
```

---

## 6. Arrival Route Network

The active arrival route identifiers are **001–014**. A route ID identifies an *arrival route*; it is distinct from a *holding route ID* such as `H-GUTMU` or `H-BB263-SYN`. The two must never be treated as interchangeable.

> **Note:** Route `005` is not defined in the supplied route configuration; the tables below list only configured routes.

### Route families

| Route IDs | Group | Configured holds | Downstream navigation | Approach trigger |
|---|---|---|---|---|
| 001 | Western/northern | DOBVU; synthetic BB256 | BB255 → BB256 → BB257 → BB266 | BB266 |
| 002, 003 | Western/northern | GUTMU; synthetic NM668 | NM665 → NM667 → NM668 → BB264 → BB257 → BB266 | BB266 |
| 004 | Arrival group | VELKO | BB258 → BB259 → BB257 → BB266 | BB266 |
| 006, 007, 008 | Southern/eastern | UKETU; synthetic BB252 | BB251 → BB252 → BB253 → BB254 | BB254 |
| 009 – 014 | Southern/eastern | AKTOD; synthetic BB263 | BB260 → BB261 → BB262 → BB263 → BB253 → BB254 | BB254 |

The route families share navigation structure (`BB257 → BB266` and `BB253 → BB254`), but these are *not* complete waypoint sequences. Each aircraft follows its own assigned route definition.

Holding associations come from the configured `source_routes` and `route_after_hold` values. They do **not** mean an aircraft must hold on every flight: holding is a traffic-management option, selected when needed and validated against the aircraft's route and state.

### Route topology

```mermaid
flowchart LR
    classDef hold fill:#fff3cd,stroke:#d39e00,color:#000,stroke-dasharray: 4 3
    classDef synth fill:#f8d7da,stroke:#c0392b,color:#000,stroke-dasharray: 4 3
    classDef trig fill:#d4edda,stroke:#1e8449,color:#000,font-weight:bold
    classDef app fill:#cce5ff,stroke:#1a5fb4,color:#000

    subgraph WEST["Trigger BB266 · Routes 001 to 004"]
        direction LR
        R001["Route 001"] --> BB255 --> BB256 --> BB257
        R002["Routes 002, 003"] --> NM665 --> NM667 --> NM668 --> BB264 --> BB257
        R004["Route 004"] --> BB258 --> BB259 --> BB257
        BB257 --> BB266
    end

    subgraph EAST["Trigger BB254 · Routes 006 to 014"]
        direction LR
        R006["Routes 006 to 008"] --> BB251 --> BB252 --> BB253
        R009["Routes 009 to 014"] --> BB260 --> BB261 --> BB262 --> BB263 --> BB253
        BB253 --> BB254
    end

    BB266:::trig --> A1["APP32 / APP38"]:::app
    BB254:::trig --> A2["APP25 / APP32 / APP38"]:::app

    DOBVU["H-DOBVU"]:::hold -.-> BB255
    GUTMU["H-GUTMU"]:::hold -.-> NM665
    VELKO["H-VELKO"]:::hold -.-> BB258
    UKETU["H-UKETU"]:::hold -.-> BB251
    AKTOD["H-AKTOD"]:::hold -.-> BB260

    BB256:::synth
    NM668:::synth
    BB252:::synth
    BB263:::synth
```

*Legend: dashed yellow = published hold rejoining the route, dashed red = fix that also hosts a synthetic hold, green = approach trigger, blue = approach entries.*

### Shared-fix traffic management

Multiple aircraft may approach the same fix from different routes (for example `BB257` and `BB253`). AviAi monitors:

- Predicted arrival times and distance to the shared fix
- Aircraft speed and heading
- Predicted horizontal and vertical separation
- Current holding and approach assignments

The system can intervene *before* aircraft reach a shared fix through speed adjustment, altitude management, holding or resequencing (see [Section 11](#11-predictive-conflict-detection-and-separation)).

---

## 7. Holding Pattern Network

AviAi supports **five published** and **four synthetic** holding definitions for VABB, distributing arrival traffic across multiple locations instead of concentrating it at one fix.

> ⚠️ The `published` / `synthetic` flags matter. Synthetic holds are simulation-generated and are **not** presented as published real-world procedures.

### Published holding definitions

| Holding ID | Fix | Arrival routes | Turn | Leg length | Capacity | Holding levels |
|---|---|---|---|---|---:|---|
| `H-GUTMU` | GUTMU | 002, 003 | Right | 10 NM (adaptive 7 / 10 NM) | 3 | 12,000 / 14,000 / 16,000 / 18,000 ft |
| `H-DOBVU` | DOBVU | 001 | Left | 10 NM (adaptive 7 / 10 NM) | 3 | 12,000 / 14,000 / 16,000 / 18,000 ft |
| `H-VELKO` | VELKO | 004 | Left | 10 NM (adaptive 7 / 10 NM) | 3 | 12,000 / 14,000 / 16,000 / 18,000 ft |
| `H-AKTOD` | AKTOD | 009–014 | Left | 10 NM (adaptive 7 / 10 NM) | 3 | 12,000 / 14,000 / 16,000 / 18,000 ft |
| `H-UKETU` | UKETU | 006–008 | Right | 10 NM (adaptive 7 / 10 NM) | 3 | 12,000 / 14,000 / 16,000 / 18,000 ft |

Published holds use a configured **maximum holding speed of 230 kt** and a **turn radius of 3.66 NM**.

### Synthetic holding definitions

| Holding ID | Fix | Arrival routes | Turn | Leg length | Capacity | Altitude limits |
|---|---|---|---|---|---:|---|
| `H-BB263-SYN` | BB263 | 009–014 | Right | 5 NM | 2 | FL100 – FL180 |
| `H-NM668-SYN` | NM668 | 002, 003 | Right | 5 NM | 2 | FL100 – FL180 |
| `H-BB256-SYN` | BB256 | 001 | Right | 5 NM | 2 | FL100 – FL180 |
| `H-BB252-SYN` | BB252 | 006–008 | Right | 5 NM | 2 | FL100 – FL180 |

These are marked `published: false`, `synthetic: true` and `SYNTHETIC - NOT PUBLISHED`. Their geometry is for simulation only and is not an assertion that the patterns are authorized real-world procedures.

### Holding geometry and entry

Each holding definition carries:

- Fix coordinates and trigger waypoint
- Inbound magnetic and true courses (where specified)
- Turn direction, leg length and turn radius
- Maximum holding speed
- Entry fixes and entry type
- Arrival-specific entry courses
- Post-hold route and rejoin sequence
- Capacity and applicable altitude limits

Entry geometry is **not** identical for all arrivals. For example, GUTMU supports direct entries from EXOLU and IPNIB, while AKTOD has multiple arrival-specific entries and identifies SUGID as a parallel entry near a sector edge. The holding manager must use the configured entry mapping rather than assume every aircraft can enter every hold directly.

Holding entry transitions are **route-aware**: they are selected from the aircraft's inbound direction rather than a single fixed entry.

### Holding activation

Holding is not triggered as early as possible. The system:

1. Tries **speed reduction first**, where it can provide sufficient separation without crossing the configured minimum speed floor.
2. Activates a hold only when predicted separation cannot be maintained through available speed adjustments.
3. Handles **unavailable or incompatible** holding routes by rejecting them and evaluating alternatives.
4. Synchronizes the **active route, route cursor, assigned waypoint and clearance target** at activation.

### Holding release and route rejoin

After a hold is assigned, AviAi synchronizes the holding state with navigation guidance. The aircraft follows the configured entry transition and geometry, tracks completed circuits and reassesses approach availability. Aircraft resume their route when the required separation conditions are satisfied. The `route_after_hold` field defines the downstream sequence:

| Hold | Rejoin sequence |
|---|---|
| GUTMU | NM665 → NM667 → NM668 → BB264 → BB257 |
| DOBVU | BB255 → BB256 → BB257 |
| VELKO | BB258 → BB259 → BB257 |
| AKTOD | BB260 → BB261 → BB262 → BB263 → BB253 → BB254 |
| UKETU | BB251 → BB252 → BB253 → BB254 |

Synthetic patterns use their own shorter route extensions from the holding configuration.

> A release is not valid merely because the AI recommends it. The route must be restored, the rejoin node must be valid, and any approach clearance must be committed through the normal validation path.

The holding manager handles: fix selection, route selection, aircraft-specific entry transitions, altitude assignment, turn direction and geometry, circuit tracking, rejoin node assignment and route restoration after release.

---

## 8. Dynamic Approach Allocation

AviAi has three configured approach entries:

| Approach entry | Configured altitude |
|---|---:|
| APP25 | 5,000 ft |
| APP32 | 6,000 ft |
| APP38 | 7,000 ft |

### Compatibility

| Route trigger | Approach entries evaluated |
|---|---|
| BB254 | APP25, APP32, APP38 |
| BB266 | APP32, APP38 |

The allocator evaluates compatibility and traffic conditions before committing clearance. It considers existing reservations, previously committed assignments, route and entry compatibility, aircraft altitude and speed, ETA and sequencing, predicted separation, and approach geometry and reachability.

### Vertical profile: holding levels to approach entries

```mermaid
flowchart TB
    classDef h fill:#fff3cd,stroke:#d39e00,color:#000
    classDef a fill:#cce5ff,stroke:#1a5fb4,color:#000

    L18["18,000 ft · holding level"]:::h
    L16["16,000 ft · holding level"]:::h
    L14["14,000 ft · holding level"]:::h
    L12["12,000 ft · holding level"]:::h
    P38["7,000 ft · APP38"]:::a
    P32["6,000 ft · APP32"]:::a
    P25["5,000 ft · APP25"]:::a
    RWY["Final approach"]

    L18 --> L16 --> L14 --> L12 --> P38 --> P32 --> P25 --> RWY
```

*Published holds offer 12,000 to 18,000 ft levels; synthetic holds span FL100 to FL180. These are candidate levels, not fixed assignments.*

### Allocation lifecycle

```mermaid
flowchart TD
    A["Aircraft reaches approach trigger"] --> B["Evaluate compatible approach entries"]
    B --> C["Check APP25"]
    B --> D["Check APP32"]
    B --> E["Check APP38"]
    C --> F["Check availability and safety"]
    D --> F
    E --> F
    F --> G{"Safe entry available?"}

    G -->|Yes| H["Select best compatible entry"]
    H --> I["Reserve approach entry"]
    I --> J["Validate reservation and aircraft state"]
    J --> K["Commit approach clearance"]
    K --> L["Update route target and heading"]

    G -->|No| M["Evaluate global fallbacks: MB398, OLGUS"]
    M --> N{"Fallback safe?"}
    N -->|Yes| O["Extend route with fallback"]
    N -->|No| P["Compatible holding or waiting procedure"]
```

### Preference order at route end

1. Find a compatible approach entry that passes safety checks.
2. Reserve and commit it, and update navigation targets.
3. If none is safe, evaluate global fallbacks **MB398** and **OLGUS**.
4. If no fallback is safe, evaluate a compatible holding or waiting procedure.

A safe approach entry always takes priority over fallback navigation.

### Reservation ownership and recovery

Reservations must stay consistent with actual aircraft state. A cleared aircraft in `FINAL` targeting a configured approach entry **counts as occupying that entry even if its reservation record is missing or needs recovery**, preventing the same entry being assigned twice. At route end the allocator invokes the normal dynamic selection logic rather than waiting indefinitely for an earlier reservation.

---

## 9. Arrival Fallback Navigation

When no compatible approach entry can be safely allocated, AviAi uses global fallback candidates:

- **MB398**
- **OLGUS**

Fallback points need not appear in the aircraft's original STAR, but must exist in navigation data and pass reachability, turn-geometry and traffic-separation checks. **DOGAP is explicitly excluded.**

The system evaluates navigation data availability, aircraft position and reachability, inbound heading, turn geometry, route compatibility, predicted traffic separation and other aircraft trajectories. Once a candidate is chosen, AviAi appends the required waypoint and trigger to the active route (without repeatedly appending the same extension) and synchronizes the navigation cursor, assigned waypoint and guidance target so the aircraft keeps progressing instead of re-targeting a captured waypoint.

```mermaid
flowchart TD
    A["No safe approach entry"] --> B["Evaluate global fallback candidates"]
    B --> C["MB398"]
    B --> D["OLGUS"]
    X["DOGAP"] -. excluded .-> B

    C --> E["Validate reachability and turn geometry"]
    D --> F["Validate reachability and turn geometry"]
    E --> G["Predict traffic separation"]
    F --> H["Predict traffic separation"]

    G --> I{"MB398 valid?"}
    H --> J{"OLGUS valid?"}

    I -->|Yes| K["MB398 eligible"]
    J -->|Yes| L["OLGUS eligible"]
    I -->|No| M["Reject MB398"]
    J -->|No| N["Reject OLGUS"]

    K --> O["Select valid fallback"]
    L --> O
    O --> P["Extend active route"]
    P --> Q["Synchronize navigation state"]
    Q --> R["Continue aircraft movement"]

    M --> S["Evaluate remaining candidates"]
    N --> S
    S --> T["Compatible holding or waiting"]
```

The mechanism is meant to prevent route-end loops while preserving the priority of safe approach clearance.

---

## 10. Multi-Level Holding and Fairness

As traffic density rises, AviAi distributes suitable aircraft across compatible holding fixes and altitude levels instead of stacking everything at one location.

```mermaid
flowchart TB
    IN["Incoming Arrival Traffic"] --> E["Traffic and Conflict Evaluation"]
    E --> H1["Primary Holding - Level A"]
    E --> H2["Primary Holding - Level B"]
    E --> H3["Primary Holding - Level C"]
    H1 --> S["Continuous Separation Monitoring"]
    H2 --> S
    H3 --> S
    S --> R["Approach Availability Reassessment"]
    R --> A["APP25"]
    R --> B["APP32"]
    R --> C["APP38"]
    A --> OUT["Arrival Sequencing"]
    B --> OUT
    C --> OUT
```

*Conceptual allocation only, not fixed altitude assignments.*

### Holding candidate evaluation

A holding assignment considers current and target altitude, position, inbound heading, distance to the fix, route compatibility, entry transition, turn geometry, speed, predicted horizontal separation, required vertical separation, existing holding assignments and downstream approach traffic.

Higher altitude can make an aircraft a *suitable candidate*, but **altitude alone never authorizes a holding assignment.**

### Holding circuit lifecycle

```mermaid
stateDiagram-v2
    [*] --> Enroute
    Enroute --> HoldingEntry: Validated hold assignment
    HoldingEntry --> Holding: Entry completed
    Holding --> Reassessment: Circuit completed

    Reassessment --> ApproachRelease: Safe entry available
    Reassessment --> Holding: Continue holding
    Reassessment --> AlternativeHold: Alternative validated

    AlternativeHold --> ApproachRelease: Original aircraft release committed
    AlternativeHold --> Holding: Transfer rejected

    ApproachRelease --> Approach: Clearance committed
    Approach --> [*]
```

### Holding fairness roadmap *(planned)*

| Completed circuits | Planned policy |
|---|---|
| 1 | Reassess available approach entries |
| 2 | Increase release priority |
| 3 | High-priority release and alternative-holding evaluation |
| 4 | Maximum planned holding duration; escalate if safety prevents release |

```mermaid
flowchart LR
    C1["Circuit 1<br/>Reassess entries"] --> C2["Circuit 2<br/>Raise priority"] --> C3["Circuit 3<br/>High priority +<br/>alternative hold"] --> C4["Circuit 4<br/>Escalate"]
```

- The count must reflect **completed circuits**, not reassessment requests or holding-entry transitions.
- Circuit limits **never override separation**. If a release would create an unsafe conflict, the system keeps evaluating safe alternatives and records why release was rejected.

---

## 11. Predictive Conflict Detection and Separation

AviAi identifies potential conflicts **before** aircraft reach critical points in their routes, by analysing trajectories and expected positions at shared navigation fixes and approach merges.

### What is evaluated

- Shared route fixes and intersecting traffic streams
- **ETA-based separation analysis**: estimated spacing at future route intersections
- Distance to target waypoint, heading and speed
- Horizontal and vertical separation
- Conflicts between different arrival streams
- Approach entry occupancy and holding assignments
- Speed and altitude interventions

Grounded aircraft are **excluded** from airborne predictive separation calculations.

### Conflict-resolution lifecycle

```mermaid
flowchart TD
    A["Aircraft state updates"] --> B["Predict trajectories and ETAs"]
    B --> C["Evaluate shared fixes and approach merges"]
    C --> D["Estimate horizontal and vertical separation"]
    D --> E{"Conflict predicted?"}

    E -->|No| F["Continue monitoring"]
    F --> A

    E -->|Yes| G["Generate resolution candidates"]
    G --> H["Speed adjustment"]
    G --> I["Altitude adjustment"]
    G --> J["Holding assignment"]
    G --> K["Approach resequencing"]

    H --> L["Deterministic safety validation"]
    I --> L
    J --> L
    K --> L

    L --> M{"Candidate valid?"}
    M -->|Yes| N["Commit intervention"]
    M -->|No| O["Reject and evaluate alternative"]

    N --> A
    O --> G
```

### Intervention priority

1. **Speed reduction** — preferred when it provides sufficient separation without crossing the configured minimum speed floor.
2. **Altitude management** — where vertical separation can be established.
3. **Holding** — only when predicted separation cannot be maintained through available speed adjustments.
4. **Approach resequencing** — when approach entry availability changes.

The system continues to use deterministic conflict detection and validation so that an AI response can never override an identified safety constraint.

### Horizontal separation

AviAi uses a **6 NM** horizontal separation requirement as a conservative *project configuration*. It is not a universal real-world ATC minimum.

| Source | Horizontal minimum |
|---|---|
| **AviAi (configured)** | **6 NM** |
| AAI eAIP ENR 1.6, surveillance-based, general | 5 NM |
| AAI eAIP ENR 1.6, authorized within 40 NM of Mumbai ASR/MSSR head, at or below FL140 | 3 NM |

Actual application of real-world minima depends on airspace, authorization, surveillance conditions and operational rules. AviAi does not claim to reproduce them.

### Vertical separation

| Condition (Indian ATS guidance, for reference) | Nominal vertical separation |
|---|---|
| Below FL290 | 1,000 ft |
| At or above FL290 | 2,000 ft (unless RVSM provisions apply) |
| Designated RVSM airspace, qualifying aircraft | 1,000 ft |

The simulation's configured minimums and holding levels are implementation choices. They should be checked against the actual validation logic and not assumed to implement every real-world exception, aircraft approval requirement or airspace-specific procedure.

The system does **not** assume that different holding fixes automatically guarantee safe separation.

---

## 12. Runway Operations and Departure Queue

Runway operations coordinate arriving and departing aircraft, with full visibility into runway decisions.

### Capabilities

- Runway **occupancy tracking** and departure sequencing
- **FIFO** departure queue management
- Takeoff clearance handling when runway availability changes
- Takeoff clearance **revocation and reissue** when arrival priority requires the runway
- Tracking of aircraft transitioning from **waiting status to takeoff roll**
- **Persistent Tower command history** for important runway events (takeoff clearances, revocations, reissues and takeoff roll events, with aircraft and runway information), preserved even after an aircraft leaves the active simulation
- Tower **readback** handling that separates explicit altitude clearances from temporary predictive-separation adjustments

### Departure lifecycle

```mermaid
sequenceDiagram
    participant Q as Departure Queue (FIFO)
    participant T as Tower
    participant R as Runway
    participant A as Arriving Aircraft

    Q->>Q: Stage FIFO head at configured H10
    Q->>T: Request takeoff authorization
    T-->>Q: Authorization granted
    Note over Q,R: Wait 3 s, then recheck runway ownership
    Q->>R: Move to threshold

    alt Arrival needs the runway
        A->>T: Arrival priority
        T-->>Q: Revoke takeoff clearance
        T->>T: Record revocation in command history
        T-->>Q: Reissue when runway is free
        T->>T: Record reissue
    end

    Q->>R: Takeoff roll
    R->>T: Liftoff, runway released
    T->>T: Record takeoff roll event
    Note over Q: Next FIFO head can stage after 2 s
```

`DepartureQueue.add` rejects duplicate callsigns. Runway occupancy gates takeoff directly.

---

## 13. Aircraft Navigation and Physics

The engine moves aircraft through a closed-loop navigation and physics system covering waypoint progression and capture, heading guidance, turn transitions, speed and altitude control, vertical movement, holding navigation, approach transitions, route restoration after holding, and navigation cursor synchronization.

```mermaid
flowchart LR
    A["Aircraft State"] --> B["Navigation Guidance"]
    B --> C["Target Heading, Speed and Altitude"]
    C --> D["Aircraft Physics"]
    D --> E["Updated Position and Velocity"]
    E --> F["Waypoint Capture"]
    F --> G["Route Cursor and Target Update"]
    G --> A
```

The system keeps the **active route, assigned waypoint, route cursor, target node, heading and clearance state** synchronized. This matters most during airway transitions, holding activation, holding release and fallback route extension.

---

## 14. Hybrid AI and Deterministic Control

The LLM **recommends**; deterministic components **validate and execute**.

| AI responsibilities (Groq) | Deterministic responsibilities |
|---|---|
| HOLD / RELEASE | Aircraft identity and session |
| Approach sequencing | Current route and navigation state |
| Holding assignments | Approach entry compatibility |
| Speed interventions | Reservation ownership |
| Altitude interventions | Holding route compatibility |
| Traffic management actions | Entry and rejoin geometry |
| | Predicted traffic separation |
| | Clearance state |
| | Whether the decision is still valid |

```mermaid
sequenceDiagram
    participant E as Simulation Engine
    participant C as Controller Intelligence
    participant L as Groq LLM
    participant V as Safety Validator
    participant N as Navigation System

    E->>C: Aircraft and traffic state
    C->>L: Operational decision request
    L-->>C: Structured recommendation
    C->>V: Validate proposed action
    V->>V: Check route, geometry and separation

    alt Decision is valid
        V->>N: Commit approved instruction
        N->>E: Update aircraft navigation state
    else Decision is invalid or stale
        V-->>C: Reject with reason
        C->>E: Evaluate deterministic alternative
    end
```

### Expanded decision coverage and context

AI decision coverage now includes aircraft approaching **shared navigation fixes** and **intersecting traffic streams**, with improved coordination between arrival sequencing, traffic monitoring and holding decisions.

Decision requests carry richer context: aircraft position, route, altitude, groundspeed, distance to navigation fixes and surrounding traffic. Prompts are structured and responses use explicit commands.

### Model configuration and request management

| Aspect | Behavior |
|---|---|
| **Primary model** | `openai/gpt-oss-120b` (Groq-hosted) |
| **Fallback model** | `openai/gpt-oss-20b` (Groq-hosted) |
| **Invocation** | Event-triggered, avoiding unnecessary model requests |
| **Request control** | Deduplication, queue management, concurrency controls |
| **Resilience** | Timeouts, retries and backoff |
| **Unavailable AI** | Deterministic fallback behavior is retained |

**Malformed, delayed or unavailable AI responses must never bypass deterministic safety validation.** Safety-critical validation and aircraft state management stay within the simulation engine rather than relying on model-generated decisions. Simulation-session identifiers also scope controller decisions so stale or cross-session decisions cannot affect the wrong aircraft.

---

## 15. Simulation Engine and Real-Time Architecture

The simulation architecture provides consistent aircraft updates and reliable synchronization between connected clients.

### Centralized simulation publisher

A single publisher advances the shared simulation world. Simulation updates are **separated from WebSocket snapshot delivery**, so multiple clients never independently advance the same world.

```mermaid
flowchart LR
    P["Centralized Simulation Publisher"] -->|"1 s physics step"| W["Shared Simulation World"]
    W --> S["Snapshot"]
    S --> C1["WebSocket Client 1"]
    S --> C2["WebSocket Client 2"]
    S --> C3["WebSocket Client N"]
```

### Engine behavior

- Simulation advancement is standardized around **one-second physics steps**
- **Pause and resume** are retained; simulation speed controls were removed
- Each step calls `SimulationEngine.update` in `app/simulation/engine.py`, which processes arrivals, departure demand, the departure queue and then cruise generation **before** aircraft movement
- Snapshots show positions *after* movement

### Frontend improvements

- Fixed a WebSocket handler issue that prevented aircraft markers and the Active Traffic panel from updating
- MapLibre markers are **reused**: existing instances are updated with new coordinates rather than recreated on every update
- Repeated automatic map movements were removed, so users can pan and zoom without interference
- Command-feed rendering reduces unnecessary DOM updates
- Rolling command history is capped at **500 entries**

---

## 16. Synthetic Traffic Generation

Traffic generation was audited and tested to understand the existing traffic flow and its effect on simulation capacity. Arrivals, departures and cruise were audited **independently**, covering spawn locations, route initialization, intervals, wave sizes and admission thresholds.

- Manual test sessions suspend normal generation
- External **OpenSky ingestion is disabled by default** (`OPENSKY_ENABLED=false`); synthetic generation runs independently of it
- No traffic-volume increase was applied as part of the audit; the baseline is approximately **20 aircraft per hour** across arrivals, departures and cruise

### Scheduler audit

| Scheduler | Timing and eligibility | Position and initial state |
|---|---|---|
| Arrivals · `app/simulation/traffic_manager.py`, `TrafficManager.update` and `spawn_initial_arrivals` | First arrival after a uniform 2–18 s. The repeating 510 s cycle has 210 s low, 180 s medium and 120 s high waves. Uniform gaps after the 0.90 scale are 63–94.5, 37.8–64.8 and 25.2–43.2 s. Wave caps are 5, 9 and 13. | `SimulationEngine.spawn_due_arrivals`, `_arrival_route_for`, `spawn` and `_initialize_arrival_route` use the first named waypoint of a randomly chosen least-loaded STAR. The entry must be at least 6 NM from other active traffic. The CSV profile initializes altitude, with type performance as fallback. Initial speed comes from type performance. The speed target uses the arrival schedule and first-fix IAS constraint converted to TAS. |
| Departures · `app/simulation/traffic_scheduler.py`, `TrafficScheduler.initialize_schedule` and `get_due_departures` | On fresh initialization, shuffle unscheduled parked aircraft, release the first immediately and spread the rest by random integer gaps of 55–115 s. Poll every tick. All due aircraft can queue together when the active count is below the wave and global caps. Turnaround after landing is 2,700–7,200 s. Completed departures recycle to waiting arrivals after 35–70 s. | `SimulationEngine.process_due_departures` matches destination to a configured runway-compatible SID. `DepartureQueue.add` rejects duplicate callsigns. `_stage_next_departure` materializes only the FIFO head, at configured H10, stationary at its runway-profile height or 20 ft. `_process_departure_queue` obtains Tower authorization, waits 3 s and rechecks runway ownership before moving to the threshold. An arrival can revoke authorization. At liftoff the runway is released and the next head can stage after 2 s. |
| Cruise · `SimulationEngine._process_cruise_spawns`, `_cruise_route_for_airway` and `spawn_cruising_aircraft` | Independent 60 s timer. At capacity or without a usable route, keep the timer due and retry next tick. Round-robin over forward then reverse direction for V1, W14, G450, A474, B459, P751 and N571. Type rotation is A320, B737, A359, B788, B77W, B748 and A388. | Spawn at the selected end of verified source-ordered geometry. Every route edge must exist. Level is selected from type- and direction-compatible FL310–390 levels. Initial speed is the type's cruise Mach converted to TAS. DOGET departures on N571 still join V2 at SUGID. |

### Roster and capacity

The roster limit is 100. Its 81 configured entries seed 57 waiting arrivals and 24 parked departures in a fresh database. Arrival entry fixes are AKTIV, IPNIB, EXOLU, OPAKA, AGELA, BEDOL, EPKOS, BISET, DARMI, ERVIS, GUNDI, KABSO and SUGID. Arrivals select a waiting roster entry at random. There is no additional per-tick probability roll.

The arrival wave count excludes STAR aircraft on final, while its global gate of 13 counts all active aircraft. Departure admission and cruise count all active aircraft for both gates. A queued departure can subsequently stage when the gates are full, so the observed active total can exceed 13. Approach reservations and holding capacity affect traffic residence time.

The STAR profile interpolation calculates height only. Manual test arrivals can start at a selected configured waypoint with a uniquely resolved continuation and compatible profile.

### Measured simulated hour

An isolated fresh roster ran for 3,600 one-second engine updates with random seed 42 for traffic and departure scheduling, simulated wall time for database timers, and the remote model offline. Counts were recorded at aircraft insertion. Queued demand alone does not count as a spawn. The baseline and corrected runs yielded the same counts.

| Metric | Arrivals | Departures | Cruise |
|---|---:|---:|---:|
| Spawned during the hour | 4 | 12 | 4 |
| Active at 15 min | 4 | 5 | 4 |
| Active at 30 min | 4 | 12 | 3 |
| Active at 45 min | 3 | 10 | 3 |
| Active at 60 min | 2 | 9 | 3 |

Both runs logged four aircraft-update errors naming APP32, APP38 (twice) and APP25. The table includes those runs as observed. Persisted demand, timing, model decisions and traffic occupying the shared capacity can produce different hourly totals.

---

## 17. Test Mode and Simulation Isolation

An isolated Test Mode supports controlled traffic experiments. Users select eligible arrival nodes on the map and spawn test aircraft with compatible route and navigation configurations.

**Capabilities:** direct arrival-node selection, automatic test aircraft, unique test callsigns, multiple simultaneous aircraft, individual removal, live route progression, and testing of approach allocation, holding, conflict detection and separation management, followed by restoration of the normal simulation.

Test Mode uses **the same engine and intelligence logic** as the normal simulation, with no simplified or separate ATC implementation.

```mermaid
flowchart TD
    A["Normal Simulation"] --> B["Enable Test Mode"]
    B --> C["Preserve Normal Simulation"]
    C --> D["Create Isolated Test Session"]
    D --> E["Select Arrival Node"]
    E --> F["Spawn Test Aircraft"]

    F --> G["Shared Simulation Logic"]
    G --> H["Aircraft Physics"]
    G --> I["Navigation"]
    G --> J["ATC Intelligence"]
    G --> K["Conflict Management"]

    H --> L["Test Simulation"]
    I --> L
    J --> L
    K --> L

    L --> M{"Exit Test Mode?"}
    M -->|No| E
    M -->|Yes| N["Tear Down Test Session"]
    N --> O["Restore Normal Simulation"]
```

> A successful API spawn alone does not prove an aircraft progressed correctly. During scenario verification, check the **route cursor, target waypoint, holding state, clearance and decision-commit events**.

---

## 18. Real-Time Operational Dashboard

The frontend uses MapLibre to visualize the simulation. Aircraft markers persist across updates, and the interface supports aircraft inspection, navigation visualization and operational monitoring.

| Information | Description |
|---|---|
| Aircraft callsign | Unique aircraft identification |
| Aircraft type | Simulated aircraft profile |
| Position | Current geographic position |
| Heading | Current and target heading |
| Altitude | Current and target altitude |
| Speed | Current and target speed |
| Vertical speed | Climb or descent rate |
| Target node | Active navigation target |
| Holding state | Holding fix, route and circuit count |
| Approach state | Arrival phase and clearance |
| ATC instruction | Latest operational instruction |
| Decision logs | Controller decisions and validation events |
| Tower command history | Takeoff clearances, revocations, reissues and takeoff roll events |
| Active Traffic panel | Live list of active aircraft |

---

## 19. Technology Stack

| Layer | Technologies |
|---|---|
| Backend | Python, FastAPI |
| Frontend | HTML, CSS, JavaScript |
| Interactive maps | MapLibre |
| Real-time communication | WebSockets, centralized simulation publisher |
| AI decision-making | Groq LLM (`openai/gpt-oss-120b` primary, `openai/gpt-oss-20b` fallback) |
| Simulation | Custom Python aircraft simulation engine |
| Navigation | Configured routes, verified airways and waypoint geometry |
| State management | Redis and in-memory simulation state |
| Data processing | Python, NumPy, JSON |
| External data | OpenSky ingestion (optional, disabled by default) |
| Testing | Pytest and JavaScript test suites |

---

## 20. Project Structure

```text
AviAi/
│
├── app/
│   ├── api/
│   │   └── simulation.py
│   │
│   ├── intelligence/
│   │   ├── approach_ai.py
│   │   ├── guidance_ai.py
│   │   ├── fallback_selection.py
│   │   ├── trajectory.py
│   │   ├── behavior.py
│   │   ├── event_engine.py
│   │   └── mistral/
│   │
│   ├── navigation/
│   │   └── routes/
│   │
│   ├── simulation/
│   │   ├── engine.py
│   │   ├── world.py
│   │   ├── holding_manager.py
│   │   ├── traffic_manager.py
│   │   └── traffic_scheduler.py
│   │
│   └── parser/
│
├── data/
│   └── navigation/
│       └── VABB/
│
├── frontend/
├── static/
├── tests/
├── holding_routes.json
├── requirements.txt
└── README.md
```

---

## 21. Installation and Setup

**1. Clone the repository**

```bash
git clone https://github.com/SK25397938/AviAi.git
cd AviAi
```

**2. Create a virtual environment**

```bash
python -m venv venv
```

Windows:

```bash
venv\Scripts\activate
```

macOS / Linux:

```bash
source venv/bin/activate
```

**3. Install dependencies**

```bash
pip install -r requirements.txt
```

**4. Configure environment variables**

Create a `.env` file in the project root:

```env
GROQ_API_KEY=
OPENSKY_ENABLED=false
```

Configure Redis and any other services according to your environment.

**5. Start the backend**

```bash
uvicorn app.main:app --reload
```

Default development address: `http://127.0.0.1:8000`. Use the configured entry point and port if your setup differs.

**6. Launch the frontend**

Start the frontend with the project's configured development server, or serve its static files according to the existing frontend setup.

---

## 22. Testing

Regression tests cover simulation, navigation, intelligence, runway and frontend components.

| Area | Coverage |
|---|---|
| **Approach allocation** | Entry allocation and reservation ownership; recovery of committed reservations; route-end allocation |
| **Fallback navigation** | Global fallback selection, reachability and geometry; DOGAP exclusion; duplicate route-extension prevention |
| **Airways** | Airway connectivity and transitions; bidirectional cruise routing; N571-to-V2 continuation |
| **Route progression** | Route progression; route cursor synchronization |
| **Holding** | Route compatibility, lifecycle and release validation; holding activation; predictive separation and holding release behavior |
| **Runway operations** | Clearance, revocation and reissue scenarios; Tower command history persistence |
| **Real-time engine** | Simulation publisher with multiple WebSocket clients; pause and resume; simulation state management |
| **Frontend** | Aircraft marker updates; Active Traffic panel rendering; command-feed performance and rolling history limit |
| **Test Mode** | Isolation from the normal simulation |
| **Traffic generation** | Controlled-period audit; continued synthetic generation with OpenSky disabled |

```bash
pytest tests/
```

Report results against your actual local test run. Passing tests are **not** proof of certified real-world ATC performance.

---

## 23. Development Roadmap and Current Direction

### Current focus

- Expanding verified airway connectivity and route intelligence
- Improving coordination between AI ATC decision-making and deterministic simulation logic
- Strengthening predictive traffic separation and arrival sequencing
- Improving holding pattern activation, monitoring and release
- Enhancing runway coordination and departure queue management
- Improving the reliability of the simulation engine and real-time frontend
- Increasing confidence in traffic generation through controlled testing and validation

The overall objective is an integrated aviation simulation platform in which aircraft navigation, traffic management, runway operations and AI-assisted ATC decisions operate together within a consistent airport environment.

### Roadmap

```mermaid
flowchart LR
    subgraph H["Holding management"]
        H1["Progressive circuit limits"]
        H2["Holding-time fairness"]
        H3["Alternative hold evaluation"]
        H4["Better delay distribution"]
    end
    subgraph A["Arrival management"]
        A1["Advanced multi-aircraft sequencing"]
        A2["Approach allocation at high density"]
        A3["Enhanced conflict resolution"]
        A4["Traffic-flow optimization"]
    end
    subgraph O["Airport operations"]
        O1["Tower and Ground autonomy"]
        O2["Airport surface movement"]
        O3["Runway and taxiway logic"]
    end
    subgraph S["Simulation and analytics"]
        S1["Traffic performance metrics"]
        S2["Decision analytics"]
        S3["Additional airport twins"]
        S4["Multi-aircraft stress testing"]
    end
    H --> A --> O --> S
```

---

## 24. Project Scope and Safety

AviAi is an **experimental aviation simulation and research platform** for software development, simulation and exploration of AI-assisted aviation operations.

It is **not a certified air traffic control system** and must **not** be used to issue real-world ATC instructions or replace qualified aviation personnel.

Published navigation data and simulation-generated geometry must remain clearly distinguished. Synthetic holding patterns are for simulation purposes and do not represent authorized real-world procedures. The airway network covers the project's verified airway set only.

---

## 25. References

These are reference material for the design rationale only:

- Airports Authority of India, [eAIP ENR 1.6: ATS Surveillance Services and Procedures](https://aim-india.aai.gov.in/eaip/eaip-v2-03-2026/eAIP/IN-ENR%201.6-en-GB.html)
- Airports Authority of India, [eAIP ENR 1.9: Additional Rules and Procedures (RVSM)](https://aim-india.aai.gov.in/eaip-v2-02-2024/eAIP/IN-ENR%201.9-en-GB.html)
- Airports Authority of India, [Manual of Air Traffic Services, Part 1](https://aim-india.aai.aero/sites/default/files/ais_docs/Manual%20of%20Air%20Traffic%20Services%2C%20Part-1%20Edition%206.2.pdf)

---

## 26. Author

**Subodh Koli**
B.Tech, Artificial Intelligence & Data Science, SIES Graduate School of Technology

Interests: AI Engineering, Autonomous Systems, Aviation Intelligence, Simulation Architecture, Predictive Analytics and Applied Machine Learning.

[GitHub](https://github.com/SK25397938) · [LinkedIn](https://linkedin.com/in/subodh-koli-9266a237a/)

---

## Vision

AviAi explores how autonomous intelligence, predictive analytics and digital twins can transform the simulation and coordination of complex airport operations: from individual aircraft navigation to multi-aircraft arrival sequencing, predictive separation, runway coordination and multi-level holding allocation, building an environment where traffic is continuously evaluated, intelligently coordinated and safely managed.