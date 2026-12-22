# How Messages Become Entity Updates

This page follows one radio message from the moment rtl_433 decodes it until a
Home Assistant entity changes. Use it to work out why a reading did or did not
appear.

The overview shows the whole path. Each numbered stage has its own diagram below
with every condition that can stop or divert a message.

## Overview

```mermaid
flowchart TD
    A([rtl_433 decodes a message]) --> B["1. Read and classify<br/>Is it live or a replay?"]
    B --> C{"2. Has the user<br/>added this device?"}
    C -- No --> D["List it as a discovered device<br/>(live messages only)"]
    D -. User adds it .-> E
    C -- Yes --> E["3. Create any<br/>missing entities"]
    E --> F["4. Each entity decides<br/>what to do with the message"]
    F --> G["5. Work out availability<br/>and write the state"]
    H(["Timers and<br/>connection changes"]) --> G
```

Two terms matter throughout:

- A **live** message was just transmitted.
- A **replay** is an older message. rtl_433 resends recent messages each time
  Home Assistant connects. Exact repeats of a message, which many devices send in
  a burst, are treated the same way.

## 1. Read and Classify

The [`pyrtl_433`](https://github.com/rtl-433-hass/pyrtl_433) library reads each
WebSocket message and decides whether it is live.

```mermaid
flowchart TD
    A([WebSocket message]) --> B{Valid JSON object?}
    B -- No --> X1[/Ignored/]
    B -- Yes --> C{"Has a model, id,<br/>channel, or subtype?"}
    C -- No --> D{What is it?}
    D -- Shutdown notice --> X2["Mark the receiver<br/>disconnected"]
    D -- Server log line --> X3["Read noise levels<br/>if it has them"]
    D -- Anything else --> X1
    C -- Yes --> E["Build the device key and<br/>remove identity and skipped fields"]
    E --> F{Usable timestamp?}
    F -- No --> LIVE([Live])
    F -- Yes --> G{"Compared with this device's<br/>newest message so far?"}
    G -- Older --> REPLAY([Replay])
    G -- Same time --> H{"Same readings already<br/>seen at that time?"}
    H -- Yes --> REPLAY
    H -- No --> I
    G -- "Newer, or first message" --> I{More than 30 seconds old?}
    I -- Yes --> REPLAY
    I -- No --> J{"Sent more than 5 seconds<br/>before we connected?"}
    J -- Yes --> REPLAY
    J -- No --> LIVE
```

- The device key combines the model, id, channel, and subtype. If any of them
  changes, the message belongs to a different device.
- Signal readings (`rssi`, `snr`, `noise`, `freq`) are left out of the "same
  readings" check because they vary between repeats.
- Without usable timestamps, every message counts as live, so old button presses
  can fire again after a reconnect.
- The age checks compare the rtl_433 server's clock with Home Assistant's. If the
  server's clock is more than 30 seconds behind, every message looks like a
  replay.

## 2. Find the Device

```mermaid
flowchart TD
    A([Live or replay message]) --> B{"Has the user<br/>added this device?"}
    B -- No --> C{"Replay, or sent<br/>before we connected?"}
    C -- Yes --> X1[/Dropped/]
    C -- No --> D{On the ignore list?}
    D -- Yes --> X1
    D -- No --> E{Already listed?}
    E -- Yes --> F["Update its count, last heard<br/>time, and readings"]
    E -- No --> G["Add it to the discovered list<br/>and refresh the panel"]
    G -. User adds it .-> H["Create the device and entities<br/>from the readings so far"]
    F -. User adds it .-> H
    B -- Yes --> I["Store as the device's<br/>latest message"]
    I --> J{Live?}
    J -- Yes --> K["Set last heard to now<br/>and mark it available"]
    J -- No --> L["Leave last heard<br/>unchanged"]
    K --> M([Continue to stage 3])
    L --> M
```

- The discovered list is kept in memory, so it starts empty after a restart or
  reload. It holds 512 devices. When it is full, the device heard least recently
  is dropped.
- A replay never makes a silent device look active.

## 3. Create Missing Entities

Home Assistant normally creates a device's entities at startup from the fields it
has reported before. This stage covers a field that has no entity yet.

```mermaid
flowchart TD
    A([Message for an added device]) --> B[For each field in the message]
    B --> C{In the device library?}
    C -- Yes --> E
    C -- No --> X1["No entity. Listed as<br/>unmapped in diagnostics"]
    E{"Does the device already<br/>have this entity?"}
    E -- Yes --> G([Continue to stage 4])
    E -- No --> F["Create it and remember<br/>the field for next startup"]
    F --> H{Which kind?}
    H -- "Sensor or binary sensor" --> I["Starts with this reading"]
    H -- Event --> J{"Device's first message<br/>since startup?"}
    J -- Yes --> K["Fires for this message<br/>if it is live"]
    J -- No --> L["Does not fire until<br/>the next message"]
```

- A model-specific mapping takes priority over a general one. Your own mappings
  take priority over the shipped library.
- Two fields can map to the same entity, such as `rain_in` and `rain_mm`. Only
  the first in alphabetical order creates it.
- If a known device sends a new kind of event partway through a session, that
  first press creates the entity but does not fire it.

## 4. Update Each Entity

Every entity on the device receives the message and handles it according to its
type.

### Sensors and Binary Sensors

```mermaid
flowchart TD
    A([Message]) --> B{Live?}
    B -- Yes --> C{Has this entity's field?}
    C -- Yes --> D[Convert and store the value]
    D --> E{"Motion sensor<br/>turned on?"}
    E -- Yes --> F["Start or restart<br/>the clear timer"]
    E -- No --> W
    F --> W([Write the state now])
    C -- No --> W
    B -- No, replay --> G{Motion sensor with<br/>a clear timer?}
    G -- Yes --> X1[/Ignored/]
    G -- No --> H{Has this entity's field?}
    H -- No --> X1
    H -- Yes --> I{"At least as new as<br/>the value we hold?"}
    I -- No --> X1
    I -- Yes --> J[Convert and store the value]
    J --> K{Did the value change?}
    K -- No --> X1
    K -- Yes --> L(["Write the state<br/>within 1 second"])
```

- A live message without this entity's field still triggers a write, because the
  device was heard and its availability may have changed.
- Replayed changes wait up to one second so that a burst is recorded once, as its
  newest value. A live message in that time replaces the wait.

### Event Entities

```mermaid
flowchart TD
    A([Message]) --> B{Live?}
    B -- No, replay --> W([Write the state without firing])
    B -- Yes --> C{Has this entity's field?}
    C -- No --> W
    C -- Yes --> D["Look up the event type, or<br/>use the value itself"]
    D --> E{New event type?}
    E -- Yes --> F[Remember it]
    E -- No --> G
    F --> G([Fire the event and write the state])
```

Two live presses with the same value fire twice.

### Last Seen

A live message sets **Last seen** to the time Home Assistant received it. Replays
are ignored.

## 5. Work Out Availability

Each time an entity writes its state, it checks whether it is available. If it is
not, Home Assistant shows `unavailable` and the entity keeps its value for later.

```mermaid
flowchart TD
    A([Write the state]) --> B{Receiver connected?}
    B -- No --> U([unavailable])
    B -- Yes --> C{Last seen sensor?}
    C -- Yes --> D{Has a time to show?}
    D -- No --> U
    D -- Yes --> V([Show the value])
    C -- No --> E{"Timeout set to 0<br/>(never expire)?"}
    E -- Yes --> V
    E -- No --> F{"Last heard within<br/>the timeout?"}
    F -- Yes --> V
    F -- No --> U
```

[Timeout Sources](availability.md#timeout-sources) explains which timeout applies.

If neither the state nor its attributes changed, Home Assistant does not record a
new state. Fields mapped with `force_update` are the exception.

## Updates Without a Message

Some state changes do not come from a radio message.

```mermaid
flowchart TD
    A([Every 30 seconds]) --> B{"Device silent for longer<br/>than its timeout?"}
    B -- No --> X1[/Nothing to do/]
    B -- Yes --> K{"Any message from it<br/>since startup?"}
    K -- Yes --> W
    K -- No --> X2["Not rewritten yet, so the<br/>old value stays on screen"]
    C(["Receiver connects<br/>or disconnects"]) --> W["Rewrite the affected entities.<br/>Values stay the same and<br/>events do not fire"]
    D([Motion clear timer ends]) --> E[Turn the sensor off]
```

At startup, or when the receiver reloads:

```mermaid
flowchart TD
    F([Home Assistant starts<br/>or the receiver reloads]) --> G["Restore saved values and start<br/>each device's timeout from now"]
    G --> H{"Replay at least as new as<br/>the saved value?"}
    H -- Yes --> I[Use the replayed value]
    H -- No --> J[Keep the saved value]
```

- The timeout starts again at startup, so a restored value shows for at least one
  full timeout even if the device has stopped transmitting. If the device stays
  silent, the old value remains until something else rewrites the entity, such as
  the receiver reconnecting.
- Motion sensors with a clear timer are not restored as on, and event entities do
  not fire for restored or replayed messages.

## Follow a Message in the Logs

Turn on debug logging to see these decisions for your own devices:

```yaml
logger:
  logs:
    pyrtl_433: debug
    custom_components.rtl_433: debug
```

Look for lines that start with `pyrtl_433 RX`. Each one shows the device key, its
fields, and the live or replay decision from stage 1.
