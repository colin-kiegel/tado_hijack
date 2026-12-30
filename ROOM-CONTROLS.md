# X room controls fork

Installation candidate based on [Hijack 5.14.0](https://github.com/banter240/tado_hijack/commit/0fb4099607f10ee3800179a22f4958075ea97100).
The upstream licence and history apply. This fork was modified on
2026-12-30. Do not report fork-specific failures to the upstream maintainer
without first reproducing them on an unmodified release.

## Two mutually exclusive configurations

Existing installations keep their normal startup. In recovery options,
turning off **Automatic X heating recovery** suppresses the deferred and
local recovery paths covered by this series. It leaves normal services,
explicit controls and the independent window controller in place. It is
not sufficient by itself to provide an exclusive external writer.

On a **new**, single-home X setup verify that **Exclusive X room interface**
is selected in the hardware step. It is preselected for a detected X home. Use the normal direct login for that installation.
This mode does not start the polling coordinator, local climate listener,
window policies, platform entities, ordinary services or an automatic
fallback. Both write capabilities start disabled. Setup authenticates,
selects the home and persists rotated credentials in the config entry.
Only a separate, reviewed HA component should call the in-process port.
There is no new HTTP or general-purpose service.

In Options the two capabilities are independent. Room controls allow
timed and indefinite targets, next block and resume. Schedule access
enables one conditional Home day write per invocation. Both can affect
the real installation. Never enable writes to perform a UI preview.
Use a dedicated non-production instance and synthetic transports first.
To exit this mode, disconnect the external owner, verify the state of
existing holds, then remove the entry with separate operator approval.
Never install both trees under the same integration domain.

## Contract

The sole loaded entry exposes its object in
`hass.data["tado_hijack.room_ports"][entry_id]` and announces changes via
`tado_hijack_room_ports_changed`. Consumers must validate a single, selected
entry and `protocol == "tado-x-room/1"`. Never infer the account from order.
The in-process interface is for trusted HA code, not a privilege boundary.

* `async_rooms(guard)` returns a minimal operational view keyed by room ID.
* `async_week(room, name, guard)` reads seven complete days. Each list item
  is a pair of start minutes and Celsius target, with integer zero reserved
  for OFF. Unrepresentable data is rejected. Confirm units separately.
* `async_control(room, expected, target, mode, end, guard)` compares a fresh
  room observation, rechecks permission, then sends one room action and
  reads back. A timer uses an absolute UTC epoch in seconds. Recompute
  remaining seconds after authentication. Never translate to local heat.
* `async_day(room, name, expected, day, values, guard)` uses zero-based Monday.
  It checks the full expected week and refuses a protected room or an active
  manual hold before replacing
  one day and verifies the entire week afterward. The server comparison is
  not atomic. A race with another application is still possible.
* A synchronous guard must recheck the selected port, authority, scope,
  current window contacts, owner and intent on every call. No queue survives
  a reload. A lost acknowledgement is uncertain. Reconcile from a fresh read
  before making another decision. Never replay a batch after a partial result.

Read requests cost one operation each. A room change normally needs three
requests and a changed day needs four. Unknown remaining quota blocks writes.
Keep at least five spare operations. A 429 pauses the port. If no valid wait
is returned the conservative fallback is 24 hours. An exhausted local budget
may require a separately authorized reload after a confirmed refill.
The account may be used by other clients. This interface cannot enforce a
global quota, unique writer across applications or the physical expiry of a
timer while the device is unavailable.

## Entry lifecycle and diagnostics

Before and after authentication the exclusive interface checks that the
same single entry is registered, the selected home and both typed grants
are unchanged and no proxy is selected. Client and configured home must
match. A refresh-token rotation alone does not invalidate this check.
Closing the port invalidates new calls. A write already accepted by the
server may outlive unload.

In this mode entry diagnostics report only registration, availability
and the two effective grant flags. No normal coordinator is expected.
The ordinary mode retains upstream diagnostics. Application logs and
the HA event bus still require independent review.

## Changes to the regular coordinator

* A timed OFF and a 25 °C timer on the only active heating room remain
  per-room commands. The same applies to matching targets in several rooms.
  Each deadline is kept separately. Dispatch rechecks time after login.
  This can cost more API calls when multiple rooms are involved.
* Pending commands with stale or missing timer deadlines are discarded.
  Timed changes are never applied as indefinite local overrides.
  An ambiguous house/room batch is rejected. An explicit house boost
  requires an online connection.
* Reopening a window cancels an older linked resume for that room,
  including an unsent resume still queued for the worker. A stale
  callback cannot complete a replacement hold. A second closed contact
  cannot establish that an unavailable first contact has closed.
  A write already handed to the network cannot be withdrawn.
* In exclusive mode the regular coordinator, background polling, local
  actuation and process-wide compatibility patches stay inactive.
  The fork rejects HTTP redirects on its API and token refresh requests.
  The upstream dependency still handles the initial device login.

## Verification

Run the repository tests in a disposable, offline HA environment with
the declared dependency. The room tests cover synthetic login and token
rotation, selection of a second home, read-only operation and teardown,
conditional room and day writes, quota, lost responses, delayed delivery,
window contacts and timers. They do not prove physical expiry, production
startup or the behavior of another controller. Keep the two write options
off for commissioning. A manual button press in the regular integration or
an independent automation may still change the heating.

## Installation scope

Use the reviewed commit of this fork. Only the complete directory
`custom_components/tado_hijack/` belongs in the corresponding Home Assistant
custom components directory. Do not mix it with an upstream checkout or
automatic updates of the same domain. Leave Matter in place. Check for an
existing Tado cloud entry before connecting. A new login stores a refresh
token in Home Assistant. Protect the configuration and its backups.
The upstream README below the fork notice describes upstream releases.
