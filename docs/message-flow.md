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
    subgraph S [Updates without a message]
        H(["Silence check,<br/>every 30 seconds"])
        I(["Receiver connects<br/>or disconnects"])
        J(["Motion timer<br/>runs out"])
        K(["Home Assistant starts<br/>or the receiver reloads"])
    end
    S --> G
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
    H -- Event --> J["Fires for this message<br/>if it is live"]
```

- A model-specific mapping takes priority over a general one. Your own mappings
  take priority over the shipped library.
- Two fields can map to the same entity, such as `rain_in` and `rain_mm`. Only
  the first in alphabetical order creates it.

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
    E -- Yes --> F["Start or restart<br/>the motion timer"]
    E -- No --> W
    F --> W([Write the state now])
    C -- No --> W
    B -- No, replay --> G{Motion sensor with<br/>a timer?}
    G -- Yes --> X1[/Ignored/]
    G -- No --> H{Has this entity's field?}
    H -- No --> X1
    H -- Yes --> I{"At least as new as<br/>the value we hold?"}
    I -- No --> X1
    I -- Yes --> J[Convert and store the value]
    J --> K{"Did the value change, or<br/>was it just confirmed?"}
    K -- No --> X1
    K -- Yes --> L(["Write the state<br/>within 1 second"])
```

- A live message without this entity's field still triggers a write, because the
  device was heard and its availability may have changed.
- A replay **confirms** a restored value if the reading is within the device's
  timeout. See [Startup or Reload](#startup-or-reload).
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

An entity's state changes only when the entity writes it. When no message
arrives, one of these triggers causes the write:

| Trigger | When it happens | What it can change |
| --- | --- | --- |
| Silence check | Every 30 seconds | Availability |
| Connection change | As soon as the receiver connects or disconnects | Availability |
| Motion timer | 90 seconds after the last detection, by default | The value, from on to off |
| Startup or reload | Once | The value and availability |

None of them fire events.

### Silence Check

Marks a device `unavailable` when it has not been heard for longer than its
timeout.

```mermaid
flowchart TD
    A([Every 30 seconds,<br/>for each device]) --> B{"Never expires?"}
    B -- Yes --> X1[/Nothing changes/]
    B -- No --> C{"Silent for longer<br/>than its timeout?"}
    C -- No --> X1
    C -- Yes --> E["Entities become<br/>unavailable"]
```

- A device can become unavailable up to 30 seconds after its timeout.
- **Last seen** keeps showing its time.

### Connection Changes

```mermaid
flowchart TD
    A([Receiver disconnects]) --> B["All its devices become<br/>unavailable immediately"]
    B --> C([Receiver reconnects])
    C --> D{"Never expires, or still<br/>within its timeout?"}
    D -- Yes --> E["Entities show their<br/>last value again"]
    D -- No --> F["Entities stay unavailable<br/>until a live message"]
```

- A disconnect affects every device, including those that never expire.
- After connecting, rtl_433 resends recent messages. They go through stage 1 like
  any other message and count as replays.

### Motion Timer

Some motion sensors report motion but never report that it stopped, so the
integration turns them off itself.

```mermaid
flowchart TD
    A([Live motion message]) --> B["Turn the sensor on and<br/>start the timer"]
    B --> C{"More motion before<br/>the timer runs out?"}
    C -- "Yes, restart the timer" --> B
    C -- No --> D[Turn the sensor off]
```

You can change the delay for each device in **Device settings**.

### Startup or Reload

```mermaid
flowchart TD
    A([Home Assistant starts<br/>or the receiver reloads]) --> B["Restore saved values"]
    B --> C{"Measurement sensor<br/>that can expire?"}
    C -- No --> D["Show the saved value"]
    C -- Yes --> E{"Was this a reload, and the<br/>value already confirmed?"}
    E -- Yes --> F["Show the saved value until<br/>its original timeout"]
    E -- No --> G["Unavailable until<br/>a message arrives"]
    G -- Live message --> H["Show the reading"]
    G -- Replay --> I{"At least as new as the saved<br/>value, and within the timeout?"}
    I -- Yes --> H
    I -- No --> J["Stay unavailable"]
```

- After a crash, the saved value can be older than the last one recorded, which is
  why a measurement waits to be confirmed.
- A restart starts each device's timeout again. A reload does not.
- Contacts and event entities also use the timeout, but show their saved state
  without waiting.
- Motion sensors with a timer are not restored as on, because the timer does not
  survive a restart.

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
