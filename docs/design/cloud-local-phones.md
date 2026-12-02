# 云手机和本机协同办事

Owner, 2026-12-02: 「云手机先按你建议的来吧，最好是云手机和本机协同完成任务的状态」.
Agreed scope: design now and a prototype on the cloud phone we already run; no hardware is bought in this round.

## Why

- A phone task occupies the person's own phone: its screen, its foreground app, its battery. Long errands (comparing
  shops, reading a hospital's whole report list) keep the phone busy for minutes.
- The person's phone is the only place where their logins, payment, SMS codes and face checks are. Those cannot move to
  a server-side device: tokens are bound to the device, and logging a patient's accounts into a shared machine is a risk
  the product does not take.

So one errand is split by what each place can do, and handed over at the point where identity is needed.

## Three places, one errand

| Place | Does | Never does |
|---|---|---|
| Server | public web search and page reading (live since 2026-12-02), records, bookings in the simulated hospital, the course map | operate apps |
| Cloud phone | errands in apps that need no login: search, compare, read, fill a cart up to the point of payment, wait in queues; long or slow work | log in to the person's accounts, pay, receive codes, hold patient data |
| The person's phone | everything that needs the person: their logged-in apps, payment, SMS codes, face and identity checks, calls, alarms, contacts | — |

The assistant plans the errand. The plan is a list of steps, each with a place; a step's place is a property of the
step (does it need the person's login, payment or identity?), decided by the model from the request, never by keyword
rules.

## Handover

A cloud step ends with a **handover**: what it found (shop, items, price, time slot) plus where to continue —
the app, the page and the choices made — in the most direct form the app supports:

1. an app link that opens the exact page (many apps publish one: shop pages, product pages, search results);
2. otherwise a web page of the same service that the person's app opens;
3. otherwise a short path for the local task to follow ("美团外卖 › 搜索「…」 › 店铺「…」 › 加购 2 份…").

The local step starts from the handover: the person's phone opens that point in their own logged-in app, finishes what
needs the login (address, coupon, order) and stops at the confirmation the person must give (payment, submit). The
existing confirmation rules stay: the person confirms every payment and every submission themselves.

## One progress view

The chat shows one errand, not two tasks: one task row whose steps say where they run ("在云手机上比价…", "在你的手机上下单…")
and one small window that shows whichever screen is working — the cloud phone's screen is streamed to the small window
while its step runs (frames relayed by the server), the person's phone shows its own virtual display as today.
The person can watch, stop, or take over either side.

## Cloud phone runtime

- Each cloud phone runs the same SuperLine app in **executor mode**: it signs in with a service account, takes steps
  from a server queue (the inbox it already polls), runs them with the same task loop, and reports events, frames and
  the handover back to the server.
- A cloud phone holds no patient data and no personal logins. After each errand it is reset (app data cleared from a
  clean snapshot). Apps used there are on a list of apps that work without login.
- The server keeps the pool: which cloud phone is free, which errand it serves, a time limit per step.

## Phases

| Phase | What | Needs |
|---|---|---|
| P0 prototype (this round) | executor mode in the app, the server queue and handover, the streamed small window; one errand end to end on the lab cloud phone (x86 redroid with an ARM bridge) plus a local phone | nothing to buy |
| P1 pilot | 3–5 rented ARM cloud phones; measure per app: success rate, risk-control prompts, time per errand | provider choice and a budget (owner) |
| P2 | a pool sized to use; per-app tiers (apps with strict risk control stay local only) | from P1's numbers |

## What P0 must show

One request such as 「帮我在美团外卖找评分高的烤串店，挑一家我确认后下单」: the cloud phone searches and compares while the
person's phone stays free; the chat shows the comparison; the person picks one; their own phone opens that shop in their
logged-in app, fills the cart and stops at payment. Measured: time on each side, steps, and whether the handover landed on
the right page.

## Open risks

- Apps that detect emulators or rate-limit anonymous browsing (P1 measures this per app).
- App links differ per app and version; the handover falls back to a path the local task follows.
- The streamed window costs bandwidth on mobile data: frames are sent only while the person has the chat open.

## P0 as built (2026-12-02)

- **Where a step runs is the chat model's choice.** While the server offers cloud errands (bootstrap `cloud_errands`, app build
  106 and later, an executor enrolled), `delegate_task` has a required `where`: `cloud` for what needs no login (search,
  compare, read), `local` for anything with the person's login, payment, codes or identity. No code reads the words. If the
  cloud cannot take the step (no executor online, queue full, server unreachable) it runs on the person's phone and the tool
  result tells the model so.
- **Executor mode.** An operator creates a service account (`python -m superline executor create`) and the cloud phone's app
  takes it over with the printed recovery code; its bootstrap then carries `executor` (only the server can set it) and the
  medical layer is off. Steps arrive as inbox rows of kind `errand_step`, which only executor accounts ever get. Each step runs
  in the same lean task loop as a delegated chat task; the server's brief keeps it away from logins and payment and asks it to
  end with the handover object. One step per executor, a queue position when busy, a 600 s limit per step; a page that needs a
  person ends the step as partial with what it found.
- **Handover.** `{summary, found: [{title, detail?, link?}], continue: {app?, link?, path?}}`, checked for structure and link
  schemes. The chat shows the summary and what was found, and the chat model gets one turn with the handover (links and paths
  included) to ask the person or start the local step, which opens the link or follows the path and stops at the confirmation.
- **One progress view.** The cloud step is the same task row (every line 「在云手机上…」) and the same small window, fed with the
  cloud phone's screen: JPEG about once a second, longest edge 480 px, relayed by the server only while the person's window
  shows it (a watch heartbeat every 10 s; frames are fetched by HTTP long-poll, so nothing new is needed in the app's client or
  the entry's proxy). Stop in the chat stops the cloud step.
- **What reaches the cloud phone:** the goal and title the chat model wrote, the server's brief and limits — never the
  person's id, records, memory, chat or original words. **Reset after each step:** the step's conversation and workspace, the
  built-in browser's cookies and web storage. Not reset in P0: apps the step opened, the browser cache, Mika's run records
  (P1: a clean snapshot per errand).
- Contract: `docs/contracts/08-app-and-web.md` (Cloud errands); operations and the end-to-end check: `ops/README.md`.
