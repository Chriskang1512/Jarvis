# Jarvis v1.6 Bugfix — Orphan Runtime Projection Recovery

## Contract

On Runtime startup, every persisted non-terminal Dashboard session belongs to a previous process and cannot be treated as live. It is recovered as:

- status: `Interrupted`
- execution status: `Interrupted`
- current active node: cleared
- permission wait: cleared
- completed time: recovery time
- reason: `runtime_restart_without_terminal_event`

The final elapsed value is therefore frozen. Completed, Failed, Cancelled, and already Interrupted sessions are not rewritten.

## WebSocket liveness

Only an open WebSocket can drive live presentation. On close, Dashboard:

- disables text, send, and microphone controls;
- changes interaction state to OFFLINE;
- removes stale Planning/Executing presentation;
- freezes the last elapsed value;
- reconnects and reloads the authoritative projection before restoring interaction.

## Deferred

Turn Lock hard-timeout forced recovery remains a separate watchdog issue. This bugfix does not weaken cooperative cancellation or force-release a provider call that may still be mutating state.
