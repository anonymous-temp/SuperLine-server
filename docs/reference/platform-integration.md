# EviMed Science 平台接入事实（供 Super-Line 服务端）

- 代码依据：仓库 `/home/coder/orca/workspaces/EviMedScience/Super-Line` 的 `github/main`（commit `02e375484`，即 2026-11-18 01:24Z 上线的 `evimed-941a2ecbd71c-1` 对应源码）。下文所有 `path:line` 都指 `github/main`，路径省略前缀 `OpenScience/apps/server/src/` 的写作 `xxx.mjs:N`。
- 只读代码得出，未调用生产。凡代码定不了的写「代码里定不了」，并写明怎样才能定。
- 生产环境变量的实际取值不在仓库里。下文「生产取值」一栏凡未注明出处的都是默认值；本机记忆（`capsule-round-1117.md`）记录 11-18 版本的环境差异只有 `OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_ENABLED=true`，`OPEN_SCIENCE_AGENT_MEMORY_API_ENABLED` 仍关；另一条记忆说生产开着 `OPEN_SCIENCE_DATA_ANALYSIS_API_ENABLED`。这两点是记忆，不是代码事实。

## 0. 最影响决策的几条（先看这里）

1. **谁能用记忆 API**：生产是「内部模式」（公共开关 `OPEN_SCIENCE_AGENT_MEMORY_API_ENABLED` 关，`…_INTERNAL_ENABLED=true`）。判定只看**密钥所属账号的 id**：在 `OPEN_SCIENCE_OPERATOR_USERS` 名单里（因为 INTERNAL_ENABLED=true），或在 `OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS` 名单里，才放行（`agentMemoryAvailability.mjs:9-15`）。**没有角色、没有 operator 标志位，就是用户名清单**（本地账号的 id 就是注册时的 username，`store.mjs:1317`）。INTERNAL_USERS 为空时只有 OPERATOR_USERS 里的账号能过。**新注册的普通账号不行**：它能（在数据分析 API 开着时）铸出带 `memory.*` 范围的密钥，但每次调用记忆 API 都会得到 `503 agent_memory_disabled`（`agentMemoryRoutes.mjs:152`）。
2. **组织密钥（integration key）**：`POST /api/agent-keys`，body `{"name":"…","scopes":[…],"subjects":true}`，用浏览器会话 cookie `os_session` + 头 `X-Open-Science-CSRF` 调用（`agentKeyRoutes.mjs:43-53`，CSRF 在 `server.mjs:6965`）。返回一次性明文 `evk_…`（47 字符）。之后每个请求 `Authorization: Bearer evk_…` + `X-Subject: P043`，每个 subject 自动成为一个独立的无密码账号 `subj_<40hex>`（`agentApiKeys.mjs:113-115, 284-313`），彼此完全隔离。
3. **不带 X-Subject 的请求读写的是铸钥账号本人的记忆**（`agentMemoryRoutes.mjs:183-184`）。如果用运维账号铸钥，一次漏带头就会读写运维本人的科研记忆。**强烈建议**用一个专用机构账号（如 `superline-org`）铸钥，并把它写进 `OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS`——这要改生产 env 并按发布流程重建 `open-science-web`（`OpenScience/docs/AGENT_MEMORY_API.md:40-45`），需要 owner 拍板。
4. **新 subject 的首个请求不能是 `/remember`**：`/remember` 用 `accountFor({create:false})`，从未写过的 subject 会得到 `404 memory_not_found`（`agentMemoryRoutes.mjs:261-262`）。会建账号的只有 `/note`、`/episodes`、`/observations`、`PUT /settings`（`create:true`，`:381, :445, :476, :488`）。推荐首调 `PUT /settings {"learningPaused":false}`（幂等，需要 `memory.manage`）。
5. **自助注册在生产代码里是开的**（`config.mjs:2237-2240` 默认 true，compose 默认 `1`），`POST /api/auth/register {username,password,name?}`，密码 ≥6 个 Unicode 字符（唯一的下限，已统一，`packages/domain/src/accountPolicy.mjs:2`），无邀请码、无邮箱/短信验证。服务端脚本不带 `Origin` 头即可通过登录 CSRF 检查（`security.mjs:242-248`）。
6. **患者招募匹配没有直接 API**：它是原生插件 `@evimed/dsh-patient-matching` 在平台对话里由模型调工具完成的（`OpenScience/packages/patient-matching-plugin/src/manifest.mjs:9-19`）。服务端可以纯 HTTP 驱动：登录 → 建项目 → 开会话 → 等插件 `effective` → `POST /api/agent-runs/dispatch` 发一条含患者摘要和试验号的消息 → SSE/轮询 → 从 `match_report` 产物读逐条判定（D1）。门槛：`OPEN_SCIENCE_VCR_ENABLED` 且 `OPEN_SCIENCE_VCR_AUDIENCE`（**默认 `operators`**）放行该账号（`vcrService.mjs:175-180`，`config.mjs:1085`）。每次 15–40 分钟、约 CNY 2–3，占一个运行时槽位。
7. **前沿动态只有 cookie 会话一条路**，没有 API Key 路线；读不调模型；按标签 `prostatic-neoplasms`/`urinary-incontinence` + 专科 `urology` 过滤最准，关键词检索是 OR 且噪声大（C 节）。

## A. 记忆 API（`/api/agent-memory/v1`，记忆胶囊）

### A0. 开关、准入与通用规则

| 事项 | 代码事实 | 位置 |
|---|---|---|
| 总开关 | `OPEN_SCIENCE_AGENT_MEMORY_API_ENABLED`（默认 false）、`…_INTERNAL_ENABLED`（默认 false）、`…_INTERNAL_USERS`（逗号分隔账号 id，默认空） | `config.mjs:3544-3549`；compose 透传 `OpenScience/deploy/web/docker-compose.yml:446-448` |
| 运维名单 | `OPEN_SCIENCE_OPERATOR_USERS`（逗号分隔账号 id） | `config.mjs:3427-3429`；compose `:1161` |
| 准入函数 | `agentMemoryAvailable(config,user)`：`user.id` 为空或是平台发布账号 → false；否则 `ENABLED===true` 或 id ∈ INTERNAL_USERS 或（INTERNAL_ENABLED 且 id ∈ OPERATOR_USERS）→ true | `agentMemoryAvailability.mjs:9-15` |
| 内部模式下密钥无效/吊销/过期/账号不在名单 | 一律 `503 agent_memory_disabled`（不是 401），不泄露密钥是否存在 | `agentMemoryRoutes.mjs:144-152`；文档 `OpenScience/docs/AGENT_MEMORY_API.md:47-53` |
| subject 账号的准入 | 只检查**铸钥账号**（机构）是否在名单里，subject 账号本身不需要在名单里 | `agentMemoryRoutes.mjs:151-152`（`keyAccount`） |
| 鉴权头 | `Authorization: Bearer evk_…`（正则 `^Bearer ([^\s]+)$`）；不吃 cookie、不需要 CSRF；路由挂在 CSRF 闸门之前 | `agentMemoryRoutes.mjs:144`；`server.mjs:6946-6954` |
| 速率 | 每把密钥每分钟 120 次（进程内存计数，固定窗口），超出 `429 agent_memory_rate_limited`；全进程最多跟踪 1 万把密钥，否则 `503 agent_memory_busy`。另外所有 `/api/*` 先过每 IP 每分钟 600 次（`429 rate_limited`，带 `Retry-After`） | `agentMemoryRoutes.mjs:65-66,160-167`；`server.mjs:8726-8734`；`config.mjs:2356-2357` |
| 请求体上限 | `min(OPEN_SCIENCE_MAX_JSON_BYTES, 256 KiB)` | `agentMemoryRoutes.mjs:238` |
| 未知字段 | 每个 body 白名单字段，多一个字段就 `400 agent_memory_payload_invalid` | `agentMemoryRoutes.mjs:82-108` |
| 错误体（实际） | `{"error":"<英文句子>","code":"<code>","requestId":"req_…","details"?:{…}}`，响应头 `X-Open-Science-Request-Id`。**注意 OpenAPI 里写的 `{"error":{"code","message"}}` 与实际不符**，按实际解析 `code` | `security.mjs:286-308`；OpenAPI 的 ERROR 定义 `agentMemoryOpenApi.mjs:20-30` |
| `details` | 只有声明过的 code 带：`memory_scope_denied` 带 `details.reason ∈ paused/trial/automated_run/clinical_context/engine_unavailable/memory_off/internal_project/before_reset/source_deleted/subagent` | `packages/domain/src/errorCodes.mjs:3771` |
| OpenAPI | `GET /api/agent-memory/v1/openapi.json`；公共开关关着时**也要**名单内账号的有效密钥 | `agentMemoryRoutes.mjs:138-156` |
| 引擎 | 记忆本体是 OpenViking 引擎的文件；引擎不可达 `503 memory_engine_unavailable` | `agentMemoryRoutes.mjs:199-203` |

### A1. 全部端点

所有端点都接受可选头 `X-Subject`（仅组织密钥可带，格式见 A2），统一错误：401/403/429/503 见上表。端点清单本身在 `agentMemoryRoutes.mjs:70-78`（合约测试把 OpenAPI 路径钉死为这份清单）。

| 方法 路径 | 范围 | 请求体 / 查询 | 成功响应 | 主要错误 | 新 subject 时 | 位置 |
|---|---|---|---|---|---|---|
| `GET /` | 任意 | — | `{data:{version:1,scopes,capabilities:{rawConversationRecall,openingContext,explicitRemember,statementForget,forgottenList,conversationIngest(false),workSignals(false),…},projectId,subjects,speaksFor:"subject"|"account",rateLimitPerMinute:120,endpoints,notes}}` | — | 不建 | `:569-605` |
| `GET /openapi.json` | 任意（内部模式需有效密钥） | — | OpenAPI 3.1 | — | — | `:138-156` |
| `POST /remember` | `memory.remember` | `{statement(1–2000，原话), source:{client(≤80), sessionId(≤200), messageId?(≤200), saidAt(ISO, ≤40)}, projectId?}` | `200 {data:{pending:{id,text,at,state,reason?},source,storage:"directly_stated"}}`，`state ∈ queued/submitting/pending/completed/failed/uncertain` | 400 `agent_memory_payload_invalid`/`memory_content_refused`（含身份证号/银行卡/密钥形状，或被隐私过滤改写）；409 `memory_content_refused`（之前撤回过）/`memory_conflict`（同一 source 键换了内容）；403 `memory_scope_denied`；**404 `memory_not_found`（subject 从未建档）** | **不建 → 404** | `:257-272`；`agentMemoryRemember.mjs:4-26`；`nativeMemoryStore.mjs:2409-2433`；`nativeMemoryOverlay.mjs:236-257` |
| `GET /context?projectId=` | `memory.read` | — | `{data:{projectId,platformText,layers:[{name,present,text|reason}],omittedEntries}}` | 404（subject 未建档） | 不建 → 404 | `:274-284`；`agentMemoryContext.mjs` |
| `POST /recall` | `memory.read`（`include:["history"]` 另需 `memory.history.read`） | `{query(1–2000), projectId?, limit?(1–50,默认10), factKinds?, since?, scope?("all"|"capsule"|"conversation"), capsuleIds?(1–8), methods?("all"|"own"|"capsules"|"none"), include?}` | `{data:{items:[{id,source:"memory"|"capsule",kind,scope,memoryType:"native",content,updatedAt,origin?,attribution,…,contextOnly:true}],mode,contextOnly,sources:{memory,capsule},searchStatus,methods:[…]}}` | 400；404 `capsule_not_found` | 不建，空结果 | `:310-374`；`agentMemoryRecall.mjs:75-99,209-262`；`memoryRecall.mjs:73-106` |
| `POST /note` | `memory.write` | `{factKind, content(1–8000), projectId?}` | `{data:{entry,reviewRequired:true,contextOnly:true}}`（只是待确认候选） | 400 | **建** | `:376-393` |
| `GET /records?scope=&kind=&status=&scopeId=&query=&pageSize=` | `memory.read` | `kind ∈ profile,person,note,preference,behavior,project_fact,analysis,decision,correction,follow_up,run_summary`；`pageSize` 1–200（默认 50） | `{data:[record…]}`（引擎文件，全部 active；`status` 不含 active 时恒为空） | 503 | 不建，`[]` | `:395-419` |
| `POST /episodes` | `memory.write` | `{projectId?, sessionId?(≤120), messages:[{role:"user"|"assistant", text(1–12000)}](1–200)}` | `202 {data:{episodeId,candidateId,proposed:1,extracted:0,activated:0,pending:1,rejected:0,state:"pending_confirmation",confirm:{path:"/api/agent-memory/v1/notes/<id>/confirm",expectedRevision}}}` | 400 | **建** | `:421-458` |
| `POST /notes/{id}/confirm` | `memory.manage` | `{expectedRevision}` | `{data:{id,revision,status,admission:{candidateId,revision,state,taskId?,archiveUri?,recordIds?,reason?}}}` | 404 `note_not_found`；409 `product_revision_conflict`/`memory_learning_paused` | 不建 | `:540-554`；`agentMemoryBoard.mjs:379-405` |
| `POST /notes/{id}/reject` | `memory.manage` | `{expectedRevision}` | 同上（status=retired） | 404/409 | 不建 | 同上 |
| `GET /dashboard` | `memory.read` | — | 见 A6 | 503 | 不建，空看板 | `:461-469`；`agentMemoryBoard.mjs:177-246` |
| `PUT /settings` | `memory.manage` | `{learningPaused?, recallPaused?}` | `{data:{learningPaused,recallPaused}}` | 400 `memory_settings_invalid` | **建**（幂等） | `:485-499`；`memorySettings.mjs:254-276` |
| `POST /observations` | `memory.observe` | 中医改方专用（证候 + 药名增删换），与本项目无关 | `202` | 400 `agent_observation_invalid` | **建** | `:472-483` |
| `PATCH /records/{id}` | `memory.manage` | `{expectedVersion, value}`（只给 summary 会 `400 memory_engine_unsupported`） | `{data:record}` | 404/409 `memory_conflict` | 不建 | `:501-520`；`agentMemoryBoard.mjs:263-290` |
| `POST /records/{id}/forget` | `memory.manage` | `{expectedVersion}` | `{data:record}`（status archived，可恢复） | 404/409 | 不建 | 同上 |
| `POST /records/{id}/undo` | `memory.manage` | `{expectedVersion}` | `{data:record|null}` | 404/409 | 不建 | 同上 |
| `POST /records/{id}/restore` | `memory.manage`，且密钥不绑项目 | `{expectedVersion}`（取自 `/forgotten`） | `{data:record}` | 403 `agent_key_project_denied`；404/409 | 不建 | `:508-510`；`agentMemoryBoard.mjs:269-272` |
| `POST /records/{id}/confirm` | `memory.manage` | `{expectedVersion}` | 恒 `409 memory_not_pending`（引擎文件写入即生效） | — | — | `agentMemoryBoard.mjs:275-277` |
| `POST /forget` | `memory.manage`，密钥不绑项目，且部署开 `OPEN_SCIENCE_MEMORY_FORGET_TARGETS_ENABLED` | `{recordId, lines?}` 或 `{statement}`（二选一） | `{data:{removed,removedLines,fileRemoved,missingLines?,availableLines?,historyRejected?,historyScanPending?}}` | 503 `memory_engine_unavailable`（开关关着时）；403；404 | 不建 → 404 | `:286-298`；`agentMemoryForget.mjs:6-55` |
| `GET /forgotten?projectId=` | `memory.read` | — | `{data:{items:[{id,text,version,forgottenAt,restore?:{path,expectedVersion}}]}}`（restore 仅 manage+不绑项目时给；最多约 100 条） | — | 不建，`[]` | `:300-308`；`agentMemoryForget.mjs:58-67` |
| `GET /methods/{id}`、`POST /methods/{id}/retire|restore|rollback` | read / manage | 学到的「做法」，与本项目基本无关 | — | — | — | `:522-538` |
| `DELETE /subject` | `memory.manage`，必须带 `X-Subject` | — | `{data:{deleted:true|false}}` | 400 `agent_subject_required` | — | `:558-567`；`agentApiKeys.mjs:365-389` |

`/remember` 返回示例（按 `nativeMemoryStore.mjs:2430-2431` 重建）：

```json
{"data":{"pending":{"id":"viking://user/…/session/evimed-page-…/archive/…","text":"我术后三个月还在用尿垫，一天两片","at":"2026-11-18T09:12:00+08:00","state":"pending"},
 "source":{"client":"superline","sessionId":"chat-P043-20261118","messageId":"m-1029","saidAt":"2026-11-18T09:12:00+08:00"},
 "storage":"directly_stated"}}
```

`/recall` 返回示例（按 `memoryRecall.mjs:78-93` 重建）：

```json
{"data":{"items":[{"id":"nm_0123456789abcdef01234567_89abcdef0123","source":"memory","kind":"profile","scope":"user","memoryType":"native",
  "content":"前列腺癌根治术后约 3 个月，仍有漏尿，每天约 2 片尿垫","updatedAt":"2026-11-18T01:12:14.000Z","origin":"engine",
  "attribution":{"schemaVersion":1,"origins":["engine"],"confirmed":false},"contextOnly":true}],
 "mode":"none","contextOnly":true,"sources":{"memory":1,"capsule":0},"searchStatus":{…},"methods":[]}}
```

### A2. 组织密钥（integration key，`subjects:true`）怎么发

| 事项 | 事实 | 位置 |
|---|---|---|
| 路由 | `GET /api/agent-keys`（列表 + 可选 scopes）、`POST /api/agent-keys`（铸钥）、`DELETE /api/agent-keys/<id>`（吊销） | `agentKeyRoutes.mjs:21,39-59` |
| 谁能调 | 已登录会话（cookie `os_session`）+ 非 GET 必须带头 `X-Open-Science-CSRF: <csrfToken>`（会话级 CSRF，路由在 CSRF 闸门之后）。**没有单独的 Origin 检查**（只有通用 CORS 头）；服务端脚本不带 Origin 即可 | `server.mjs:6965,7446`；`store.mjs:1277-1301` |
| 账号门槛 | `agentKeysAvailable(config,user) = DATA_ANALYSIS_API_ENABLED===true || agentMemoryAvailable(config,user)`。所以数据分析 API 开着时**任何账号都能铸钥**，但铸出来的钥匙只有账号在记忆名单内时才能调记忆 API | `agentMemoryAvailability.mjs:23-25`；`agentKeyRoutes.mjs:32-35` |
| body | 只允许 `name`(1–120)、`scopes`(去重；默认 `["memory.read"]`)、`projectId`、`expiresInDays`(1–730 整数，省略=永不过期)、`subjects`(boolean)；`subjects:true` 时不能带 `projectId`（`400 agent_key_subjects_unbound`） | `agentKeyRoutes.mjs:44-47`；`agentApiKeys.mjs:178-207` |
| 可选范围 | `memory.read`, `memory.history.read`, `memory.write`, `memory.remember`, `memory.manage`, `memory.observe`, `analysis.read`, `analysis.write`（封闭集合） | `agentApiKeys.mjs:58` |
| 密钥格式 | 明文 `evk_` + 32 字节 base64url（共 47 字符），**只在创建响应里出现一次**；库里存 SHA-256；前 12 字符明文存作前缀；记录 id `agk_` + 12 字符 | `agentApiKeys.mjs:60-61,197-206` |
| 响应 | `201 {data:{id,name,projectId:null,subjects:true,keyPrefix,scopes,createdAt,lastUsedAt:null,expiresAt,revokedAt:null,key:"evk_…"}}` | `agentApiKeys.mjs:150-164,206`；`agentKeyRoutes.mjs:51` |
| 吊销 | `DELETE /api/agent-keys/<agk_id>`（带 CSRF），立即生效（每次请求都查 `revoked_at`）；列表最多 200 条 | `agentApiKeys.mjs:220-228,257` |
| 审计 | 铸钥/吊销写审计（不含明文） | `agentKeyRoutes.mjs:48-50,56` |
| `X-Subject` 格式 | `^[A-Za-z0-9][A-Za-z0-9._:@/+=-]{0,127}$`（1–128 字符，首字符字母数字），不合规 `400 agent_subject_invalid`；非组织密钥带它 `400 agent_key_subject_unsupported`；数组形式（重复头）按非法处理 | `agentApiKeys.mjs:106,123-129`；`agentMemoryRoutes.mjs:171-175` |
| subject 账号 | id = `subj_` + sha256(机构账号id + `\0` + subject) 前 40 hex，确定性；`auth_type='subject'`、无密码，不能登录；库里只存摘要不存原始 subject；机构账号删除时连带删除 | `agentApiKeys.mjs:108-120,284-313` |
| subject 的项目 | 只有 `default`，传别的 `400 agent_subject_project_unsupported` | `agentMemoryRoutes.mjs:217-226` |
| 不带 X-Subject | 读写的就是铸钥账号（机构）本人的记忆 | `agentMemoryRoutes.mjs:183-184` |

### A3. 「内部账号」到底是谁

- 判定只有一条（`agentMemoryAvailability.mjs:9-15`）：账号 id 在 `OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS` 里，或（`…_INTERNAL_ENABLED=true` 且 id 在 `OPEN_SCIENCE_OPERATOR_USERS` 里），或公共开关开着。**没有角色字段，没有 operator 标志位**；`/api/me` 里的 `operator` 也只是 `config.operatorUsers.includes(user.id)` 的展示结果（`server.mjs:7327`）。
- 本地账号的 id 就是注册时的 `username`（`store.mjs:1317` `safeId(username)`），所以两个名单里写的就是用户名。
- INTERNAL_USERS 为空时：只有 OPERATOR_USERS 里的账号放行；OPERATOR_USERS 也为空则无人放行（准入函数在无用户时判 false，`:12`）。
- 文档明确：列入 INTERNAL_USERS 不赋予运维权限；INTERNAL_ENABLED 只把现有运维带进来（`OpenScience/docs/AGENT_MEMORY_API.md:35-38`）。
- **新注册的普通账号：不能用记忆 API**（除非把它的用户名加进 INTERNAL_USERS 并重建 web 容器）。
- 生产里 OPERATOR_USERS 具体是谁：**代码里定不了**。要看生产 `.env` 的 `OPEN_SCIENCE_OPERATOR_USERS`，或用候选账号登录后 `GET /api/me` 看 `data.features.agentMemoryApi` 是否为 true（`server.mjs:7341`）。本机记忆显示运维平时登录的是 bootstrap 账号，但它是否在 OPERATOR_USERS 里记忆没写。

### A4. 每个 subject 一个账号：首次请求、隔离、列举、删除

- **首次请求**：读操作（`/recall`、`/records`、`/dashboard`、`/forgotten`）对未建档 subject 不建账号，按空记忆回答；`/remember`、`/context`、`/forget`、`/records/{id}/*`、`/notes/{id}/*` 对未建档 subject 返回 404。建档只发生在 `/note`、`/episodes`、`/observations`、`PUT /settings`（`agentMemoryRoutes.mjs:183-192` 及各分支）。建档是一个数据库事务（加 advisory lock，插 `evimed_control.users` 和 `evimed_agent.subjects`），毫秒级；`default` 项目在首次 `requireProject` 时惰性创建（`store.mjs:1577-1579`）；引擎侧用户在第一次带该用户的请求时隐式登记（`openVikingSessions.mjs:256` 注释、`:483-495`）。
- **423 `plugin_apply_in_progress`**：只出现在运行时对话/插件路径（`pluginService.mjs:663`），**记忆 API 没有 423**。记忆 API 可重试的是 `429 agent_memory_rate_limited`（等到下一分钟窗口）、`503 memory_engine_unavailable/agent_memory_busy/agent_subject_unavailable`（指数退避）。并发两个首写同一 subject 会被 advisory lock 串行，不会建两个账号；理论上的 `409 agent_subject_conflict` 只在 id 撞车时出现（`agentApiKeys.mjs:300-301`）。
- **`/remember` 是异步的**：返回 `pending.state`，引擎大约 12 秒后写出文件（`nativeMemoryStore.mjs:2404-2406` 注释）。同一 `(client, sessionId, messageId)`（无 messageId 时用原话哈希）重复提交是幂等的，返回同一回执；同键换了内容 `409 memory_conflict`（`nativeMemoryOverlay.mjs:236-257`，文档 `AGENT_MEMORY_API.md:229-237`）。所以「查结果」的做法是：用同一 source 重发一次看 `state`，或轮询 `/records`/`/dashboard` 找 `evidence[].externalSource.messageId` 等于你的 messageId 的行。
- **隔离**：每个 subject 是独立账号，所有记忆表按账号分；测试 `OpenScience/apps/server/test/agentSubjects.integration.test.mjs:63-81` 验证了 doc-7 的待确认项、习惯在 doc-8 和机构账号下都看不到。
- **列举 subject**：**没有 API**。`subjectAccounts()` 只在删除时内部使用（`agentApiKeys.mjs:337-346`），库里也不存原始 subject。Super-Line 必须自己维护 subject 清单。
- **删除 subject**：`DELETE /api/agent-memory/v1/subject` + `X-Subject` + `memory.manage`，先删引擎记忆再删行，等同删号（`agentApiKeys.mjs:365-389`，`agentMemoryRoutes.mjs:558-567`）。

### A5. 「提交一段对话让平台抽取」

- 端点 `POST /episodes`（`agentMemoryRoutes.mjs:421-458`），body：`{"projectId"?: "default", "sessionId"?: "…", "messages":[{"role":"user","text":"…"},{"role":"assistant","text":"…"}]}`。只认 `user`/`assistant` 两种 role；1–200 轮，每轮 ≤12000 字符。
- **不会立刻抽取**：整段对话被存成一条「待确认候选」（capsule fact，`origin:"inferred"`、`review:true`），返回 `202 state:"pending_confirmation"`，`extracted:0`。
- 要生效必须确认：`POST /notes/{candidateId}/confirm {"expectedRevision": <返回的值>}`（`memory.manage`）。确认时**只取 role=user 的原话**，过隐私过滤（遮掩身份证号/卡号/密钥形状，`memoryGateway.mjs:343-360`），再交给引擎抽取；助手说的话永远不会变成用户事实（`agentMemoryBoard.mjs:390-401`）。没有可用的用户原话则 `admission.state:"skipped", reason:"no_user_content"`。
- 结果：确认响应带 `admission.state`（queued/submitting/pending/completed/failed/uncertain/suspended/cancelled），`completed` 才表示引擎已落盘，届时带 `recordIds`。重复调用同一确认是幂等的，用来查进度（OpenAPI 描述 `agentMemoryOpenApi.mjs:577`）。`/dashboard` 的 `pending` 里也带 `admission.state`（`agentMemoryBoard.mjs:197-200`）。
- 与 `/remember` 的区别：`/remember`（需 `memory.remember`）是「用户原话直接记」，一次一句，不需要确认步骤；`/episodes` 是「整段对话 → 待确认 → 引擎自己挑」。对 Super-Line 来说：小茵对话里患者明说的事实用 `/remember` 逐句送，比 `/episodes` + 自动确认更直接、溯源也更好。
- 写入还要过准入（`memoryAdmission.mjs:90-149`）：学习暂停、账号重置之前的话（`before_reset`，按 `saidAt` 判断）、引擎未就绪都会拒。

### A6. 记忆总览 / 看板（对应患者页「我的记忆」）

- `GET /dashboard`（`agentMemoryBoard.mjs:177-246`）返回：`switches`、`records`（生效中的记忆，每行见下）、`pending`（外部提出待确认的 note/episode）、`forgotten`（最多 20）、`habits`、`neverLearned`、`recentChanges`（30 天内最多 20 条，每条带撤销动作 `undo.path`）。
- 每条 `records[]`（`agentMemoryBoard.mjs:103-132`）：`id, kind, scope, summary, value, status, version, source(self|inferred|research…), sourceLabel(中文), basis, usage{count:0}, quotes[{quote,observedAt,sourceRef}], history[], wasTrue[], sensitive, createdAt, updatedAt`。
- **分类**：平台**没有**「关于我 / 我的习惯 / 我在办的事」这种分组。可用的是 `kind`（引擎文件类型映射，`nativeMemoryStore.mjs:75-88`）：`profile`（本人身份与**本人健康：诊断、用药、剂量、检查值、计划**都进这里，见模板 `OpenScience/deploy/web/openviking/memory-templates/profile.yaml` 的「Their own current health…」段）、`preference`、`correction`、`decision`、`follow_up`、`project_fact`、`note`、`person`。Super-Line 自己映射，例如：profile→关于我，preference/correction→我的习惯，follow_up/decision/project_fact→我在办的事。profile 文件按行拆成独立记录（id 形如 `nm_<24hex>_<12hex>`，`nativeMemoryStore.mjs:622-636`）。
- **按天、按句溯源**：
  - 日期：有。`/records` 返回完整记录，`evidence[]` 每条有 `observedAt`；经 `/remember` 写入的行，其 evidence 带 `externalSource:{client,sessionId,messageId?,saidAt}` 且 `observedAt=saidAt`（`nativeMemoryStore.mjs:639-647`）。看板的 `quotes[]` 是 evidence 末 3 条的 `{quote,observedAt,sourceRef}`（`agentMemoryBoard.mjs:123`）——**不带 externalSource**，要 messageId 得读 `/records`。
  - 原句：**没有**。引擎不保存引文，`quote` 恒为空字符串（`nativeMemoryStore.mjs:246` 注释「There is no quotation: the engine keeps none, and none is made up」，`:273,:278`）。而且引擎会改写（记录 `value` 是引擎写的句子，不是原话）。所以「这条来自哪天哪句话」要靠 Super-Line 自己存 `messageId → 原句`，再用 `evidence[].externalSource.messageId` 连回来。
- **不会出现在 API 里的记忆**（重要）：`privateByDefault` 过滤（`packages/domain/src/memoryPrivacy.mjs:42-47`）会把 `people`（他人，如「我老伴」「王医生」）和 `safety_notes` 类文件、来源不明的行全部挡掉；只有引擎从本人对话抽取、本人编辑或本人导入的行才算 ordinary 可外发（`nativeMemoryStore.mjs:381-393,675`）。用户在页面标了 `sensitive` 的也不返回。
- 平台网页端还有「记忆地图 / 主题」（`memoryMap*.mjs`、`memoryTopics.mjs`，模型分组），但那是 cookie 路由，**记忆 API 没有暴露**。

### A7. 忘记与恢复

| 动作 | 端点 | 怎么指定 | 备注 | 位置 |
|---|---|---|---|---|
| 忘一条 | `POST /records/{id}/forget {"expectedVersion":N}` | 记录 id（`nm_…`，从 `/records` 或 `/dashboard` 取）+ 其 `version` | 不依赖 FORGET_TARGETS 开关；可 undo；会记为「拒绝」，下次抽取不再写回 | `agentMemoryBoard.mjs:278-280` |
| 撤销上一次变化 | `POST /records/{id}/undo {"expectedVersion":N}` | 同上 | 新写入的记录 undo 等于删除并拒绝 | `agentMemoryBoard.mjs:264-268` |
| 按原话撤回 | `POST /forget {"statement":"…"}` 或 `{"recordId":"nm_…","lines":["…"]}` | 原话或精确行 | 需 `OPEN_SCIENCE_MEMORY_FORGET_TARGETS_ENABLED=true`（默认 false，compose 不设值；**生产是否开代码里定不了**，用 `GET /` 看 `capabilities.statementForget.available`）；不能用绑项目的密钥 | `agentMemoryForget.mjs:6-55`；`config.mjs:3094` |
| 已忘清单 | `GET /forgotten` | — | 含原文；带 `restore:{path,expectedVersion}`（仅 manage 且不绑项目） | `agentMemoryForget.mjs:58-67` |
| 恢复 | `POST /records/{id}/restore {"expectedVersion":N}` | id + `/forgotten` 给的 version | 存在；不绑项目的密钥才行 | `agentMemoryRoutes.mjs:508-510`；`agentMemoryBoard.mjs:269-272` |
| 整个人删掉 | `DELETE /subject` | `X-Subject` | 不可恢复 | `agentMemoryRoutes.mjs:558-567` |

## B. 账号与登录（服务端客户端视角）

### B1. 自助注册

| 事项 | 事实 | 位置 |
|---|---|---|
| 是否开放 | 代码默认开（owner 2026-09-29 开放）：`OPEN_SCIENCE_SELF_REGISTRATION_ENABLED` 默认 true，compose 默认 `1`；关时 `403 self_registration_disabled` | `config.mjs:2237-2240`；compose `:1055`；`server.mjs:7220-7222` |
| 前提 | `OPEN_SCIENCE_AUTH_MODE=local`（compose 默认 local），否则 `404 auth_method_disabled` | `server.mjs:7217-7219`；compose `:1054` |
| 路由 | `POST /api/auth/register`，JSON `{"username","password","name"?,"warm"?}` | `server.mjs:7213-7248` |
| 用户名 | `^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$`；不能以 `evimed_` 开头（`400 account_name_reserved`）；不能是平台发布账号的 id/显示名（`409 platform_account_reserved`）；重名 `409 user_exists`（经 `databaseConflict`） | `security.mjs:181-186`；`store.mjs:1316-1336`；`platformAccount.mjs:39-56` |
| 密码 | **≥6 个 Unicode 字符**（`Array.from(password).length`），≤4096；注册、改密、bootstrap 就绪检查、前端提示都读同一个常量 `MIN_PASSWORD_LENGTH=6`——旧记忆里「8 vs 6」的分歧在 github/main 已统一，没有更严的下限 | `packages/domain/src/accountPolicy.mjs:1-7`；`store.mjs:1320-1322`；`server.mjs:11566-11567`；`OpenScience/apps/web/src/app/routes/LoginPage.tsx:29,126` |
| 邀请 / 邮箱 / 短信 | 本地注册路径都没有。（`/api/auth/evimed/*` 是另一套对接 EviMed 账号中心的手机号+验证码流程，需单独配置，见 `evimedAccountService.mjs:7-13`、`config.mjs:2276-2287`） | — |
| 登录 CSRF 检查 | `assertSameSiteBrowserRequest`：带 `Origin` 时必须是 publicUrl / 请求自身 host / `OPEN_SCIENCE_CORS_ORIGINS` 之一；**不带 Origin 且非 `Sec-Fetch-Site: cross-site` 直接放行**（服务端脚本就是这种） | `security.mjs:242-257` |
| 成功 | `201 {data:{user:{…},csrfToken:"csrf_…"}}`，同时 `Set-Cookie: os_session=…`（注册即登录） | `server.mjs:7231-7238`；`store.mjs:1208-1257` |
| 限速 | login + register + evimed 会话交换共用：每 IP 每 5 分钟 20 次（`429 auth_rate_limited`）；另有每 IP 每分钟 600 次总限 | `server.mjs:8735-8757`；`config.mjs:2358-2363`；compose `:1336-1337` |
| IP 来源 | `OPEN_SCIENCE_TRUST_PROXY` compose 默认 true，按 `X-Forwarded-For` 第一个地址计 | `server.mjs:1077-1086`；compose `:1340` |

### B2. 非浏览器登录、CSRF、会话

| 事项 | 事实 | 位置 |
|---|---|---|
| 登录 | `POST /api/auth/login`，JSON `{"username","password","warm"?}`；`200 {data:{user,csrfToken}}`；失败 `401 invalid_credentials` | `server.mjs:7187-7211`；`store.mjs:1208-1218` |
| Cookie | 名字 `os_session`（`config.mjs:3575`），`Path=/; HttpOnly; SameSite=Lax; Max-Age=<TTL秒>`，publicUrl 为 https 时加 `Secure` | `security.mjs:213-225,259-271` |
| CSRF | 头名 `X-Open-Science-CSRF`，值 = 登录响应或 `GET /api/me` 的 `data.csrfToken`（会话级，固定不变）；所有非 GET/HEAD/OPTIONS 请求都要；错 `403 csrf_required`；会话失效 `401 unauthorized` | `store.mjs:1277-1301`；`server.mjs:7296-7322` |
| 项目头 | `X-Open-Science-Project: <projectId>`（或 `?projectId=`），缺省 `default` | `store.mjs:686-694` |
| 会话寿命 | `OPEN_SCIENCE_SESSION_TTL_MS` 默认 7 天（compose 604800000）；**到期即失效，不滑动续期**（`expires_at` 只在创建时写）；过期后重新登录 | `config.mjs:53,2170`；`store.mjs:1231-1257` |
| 登出 | `POST /api/auth/logout`（cookie + CSRF），删会话行、清 cookie | `server.mjs:7250-7258`；`store.mjs:1220-1229` |
| Bearer 设备令牌 | `OPEN_SCIENCE_APP_API_ENABLED`（默认关）开了才读 `Authorization`；平时 cookie 是唯一会话凭据 | `config.mjs:3659-3662`；`store.mjs:144-154` |

### B3. 新账号会碰到的人群 / 开关门槛

| 能力 | 门槛 | 默认 | 新注册普通账号 | 位置 |
|---|---|---|---|---|
| 记忆 API | 账号 id ∈ INTERNAL_USERS，或 INTERNAL_ENABLED 且 ∈ OPERATOR_USERS | 关 | **不可用** | `agentMemoryAvailability.mjs:9-15` |
| 密钥管理页 | `DATA_ANALYSIS_API_ENABLED` 或记忆人群 | 关 | 数据分析开着时可铸钥，但钥匙对记忆无效 | `agentMemoryAvailability.mjs:23-25` |
| 前沿动态 | `OPEN_SCIENCE_FRONTIER_ENABLED` 且（`FRONTIER_AUDIENCE=all` 或 ∈ OPERATOR_USERS/`FRONTIER_PREVIEW_USERS`） | 模块关、audience=all | 模块开着就可用 | `frontierService.mjs:227-232`；`config.mjs:452` |
| 患者匹配 / VCR | `OPEN_SCIENCE_VCR_ENABLED` 且（`VCR_AUDIENCE=all` 或 ∈ OPERATOR_USERS/`VCR_PREVIEW_USERS`）+ 发布目录 + 项目内插件生效 | 模块关、audience=operators | 取决于生产 audience | `vcrService.mjs:175-180`；`config.mjs:1085,1121` |
| 灵豆计费 | `OPEN_SCIENCE_EVIMED_CREDITS_ENABLED` 开时 dispatch 前查余额（`402 credits_exhausted`） | 生产值未知 | 余额决定能否跑对话 | `server.mjs:7864-7866` |

一次查清：新账号登录后 `GET /api/me`，看 `data.features.{frontier,vcr,agentMemoryApi}` 与 `data.operator`（`server.mjs:7327-7344`）。

## C. 前沿动态（`/api/frontier/*`）

### C1. 读条目的端点

成功体 `{data:…}`；列表、单条、`/status` 带 `ETag` + `Cache-Control: private, no-cache` + `Vary: Cookie`，带 `If-None-Match` 命中回 304（`frontierRoutes.mjs:23-26,118-127`）。`/zones*` 在 `evidenceZoneRoutes.mjs`，其余在 `frontierRoutes.mjs`。

| 用途 | 方法 路径 | 参数 | `data` | 位置 |
|---|---|---|---|---|
| 模块状态 | `GET /api/frontier/status` | — | `enabled, audience, plugin{…}, lastPublishedAt, lastDailyDay, counts, budget, capabilities{hot,daily,topics,forYou,abstractZh…}` | `frontierService.mjs:1313-1358` |
| **列表 + 关键词检索** | `GET /api/frontier/items` | `view=selected`(默认,只精选)\|`all`；`by=timeline\|published`；`lane`；`specialty=a,b`；`tag=<slug>`；`evidence`；`industryKind`；`channel=literature\|news\|social\|official\|all`；`window=24h\|3d\|7d\|30d`；`q`(≤200)；`sort=relevance\|time`；`follow=<id>\|all`；`starred/unread/safety=1`；`cursor`；`limit` 1–50(默认30)。非法值 `400 frontier_query_invalid` | `{items[],nextCursor,version,mode:"list"\|"keyword"\|"hybrid",related,listId}` | `frontierService.mjs:340-397,1059` |
| **单条详情** | `GET /api/frontier/items/:id`（id `^[a-z0-9]{12,32}$`） | — | `{item}`：列表卡片字段 + `lead, brief, body{zh,original,zhKind,complete,source}, abstract, abstractZh, enrichment{publicationTypes,mesh,journal,authorsShort,impactFactor,trialFacts…}, sameEvent, followups, zones[]` | `frontierService.mjs:1089-1122,1171-1194` |
| **热榜** | `GET /api/frontier/hot?window=current\|week\|month` | — | `{window,takenAt,since,events[{rank,id,title,latest,sourceCount72h,reportCount,heat,rankChange,badge,trend…}],listId}` | `frontierService.mjs:137,1770-1791` |
| 事件详情 | `GET /api/frontier/events/:id?order=asc\|desc` | — | `{event{id,title,digest,latest,status,lane,specialties,items[],…}}`；合并过的 id 回 308 + 相对 `Location` | `frontierRoutes.mjs:206-216`；`frontierService.mjs:1819-1854` |
| **日报** | `GET /api/frontier/dailies?limit=1–60&before=YYYY-MM-DD`；`GET /api/frontier/dailies/:YYYY-MM-DD` | — | 归档 `{dailies[{day,title,itemCount,generatedAt}],schedule,publication}`；单期 `{daily{day,windowStart,windowEnd,lead,sections[{lane,laneLabel,items[]}],safety[],markdown,itemCount…}}` | `frontierService.mjs:2076-2093,2213-2229`；`frontierDaily.mjs:658-665` |
| 周报/月报 | `GET /weeklies[/:monday]`、`/monthlies[/:YYYY-MM]` | `limit` | 同上模式 | `frontierRoutes.mjs:224-227` |
| **与你相关** | `GET /api/frontier/for-you` | — | `{state,basis,paused,onboarding,items[{item,reason{text,topic},slot}],listId}`，最多 8 条；依据是账号的关注/偏好画像 | `frontierService.mjs:1737-1745` |
| 偏好 | `GET`/`PUT /api/frontier/prefs` | `{role, specialties[≤3], interests[≤10], done, skipped}` | prefs | `frontierProfiles.mjs:1464-1497` |
| **关注** | `GET`/`POST /api/frontier/follows`，`DELETE /follows/:id`，`POST /follows/:id/seen` | POST `{kind, key, label?, muted?}`，kind ∈ `topic\|specialty\|drug\|source\|event\|tag\|query` | `{follows[{id,kind,key,label,muted,newItems?}]}`；读关注流用 `GET /items?follow=<id>\|all` | `frontierService.mjs:1495-1510,789-796`；`packages/domain/src/frontierVocabulary.mjs:767` |
| 标签 | `GET /api/frontier/tags?specialty=a,b\|q=…&limit≤60`；`/tags/:slug` | — | `{tags[{slug,name,count,specialties?}]}`；详情含 `broader/narrower/count30d` | `frontierService.mjs:1548-1574` |
| 证据专区 | `GET /api/frontier/zones?view=recommended\|mine\|community&q=&specialty=`；`/zones/:id`、`/zones/:id/items?window=7d\|30d\|90d\|all&q=&cursor=`；`POST /zones/draft`、`POST /zones`、`POST\|DELETE /zones/:id/follow` | — | 专区条目也是前沿卡片，每页 30 | `evidenceZoneRoutes.mjs:75-156`；`evidenceZoneReads.mjs:60-72,202-230` |
| 热点话题 | `GET /api/frontier/topics?status=active\|recent` | — | 百度/微博等热榜改写成医学问题，不是学科分类 | `frontierService.mjs:1885-1910` |

没有 `language` 参数；绝对日期只在日报（`day/before`）和 `track/approvals?from=` 上，条目列表只能用相对窗口。

条目卡片示例（字段名来自 `#item`，`frontierService.mjs:689-777`；**值为示意**）：

```json
{"id":"k3x9q2m7a1b4c8d0","title":"雄激素剥夺治疗联合…","titleRaw":"Androgen deprivation therapy plus … in prostate cancer","titleZh":"雄激素剥夺治疗联合…",
 "summary":"（2–3 句中文导读）","lang":"en","lane":"evidence","laneLabel":"临床证据","sourceType":"journal","channel":"journal",
 "evidenceType":"rct","specialties":[{"key":"urology","label":"泌尿外科"},{"key":"oncology","label":"肿瘤"}],
 "tags":[{"slug":"prostatic-neoplasms","name":"前列腺癌"}],"entities":{"drugs":[],"trials":[],"diseases":["前列腺癌"]},
 "source":{"id":"pubmed-…","name":"European Urology"},"url":"https://…","doi":"10.…","pmid":"…",
 "publishedAt":"2026-11-17T00:00:00.000Z","datePrecision":"day","timelineAt":"…","selected":false,"safetyAlert":false,
 "verification":"passed","score":58,"state":{"starred":false,"hidden":false,"read":false}}
```

必有字段：`id, titleRaw, title, url, lang, lane, sourceType, timelineAt, datePrecision, verification, selected, safetyAlert, genre`；可为 null：`titleZh, summary, publishedAt, doi, pmid, evidenceType, score*, event, channel`（`frontierPersistence.mjs:187-226`）。语言：`lang` 是原文语言；编辑模型给每条写中文标题和 2–3 句中文导读，英文原文留在 `titleRaw/abstract`（`frontierEditor.mjs:10-13`）。来源渠道：journal, preprint, news, regulator, registry, guideline, blog, x, wechat, social（`frontierService.mjs:142`）；PubMed/OpenAlex 按期刊成流。

### C2. 鉴权

- 所有 `/api/frontier/*` 都要登录会话（cookie `os_session`）；写操作还要 `X-Open-Science-CSRF`。检查顺序：模块关 → `404 frontier_not_enabled`；无会话 → `401 unauthorized`；CSRF；人群不符 → 也是 `404 frontier_not_enabled`（`frontierRoutes.mjs:107-111`）。
- **没有 API Key 路线**：agent 密钥只开数据分析和记忆两组路由（`server.mjs:6946-6954`）；设备令牌白名单里没有前沿（`channels/deviceTokens.mjs:42-58`）；运行时内部的 `/internal/frontier/v1/search` 只认运行时令牌且公网 404（`frontierGateway.mjs:387-393`，`deploy/web/Caddyfile:7-8`）。
- 唯一公开出口：`GET /evidence/z/<id|s/slug>/feed.xml`（官方 internet 可见专区的 RSS），需 `OPEN_SCIENCE_EVIDENCE_PUBLIC_WEB_ENABLED`（默认 false）（`evidencePublicRoutes.mjs:168-173,221-234`）。
- 人群（B3）：`frontierAudienceAllows` = 模块开 且（`OPEN_SCIENCE_FRONTIER_AUDIENCE=all`（默认 all）或 账号在 OPERATOR_USERS / `OPEN_SCIENCE_FRONTIER_PREVIEW_USERS`）（`frontierService.mjs:227-232`；`config.mjs:452`）。`OPEN_SCIENCE_FRONTIER_ENABLED` 默认 false，compose 不给默认值（`docker-compose.yml:684-686`）。**生产是否开、audience 是什么：代码里定不了**；新账号登录后看 `GET /api/me` 的 `data.features.frontier`（`server.mjs:7334`）即可定。

### C3. 按主题拿「前列腺癌 / ADT / 术后尿失禁 / 盆底训练」相关条目

- **关键词**：`GET /api/frontier/items?view=all&q=…&sort=relevance`。全文 + 标题三元组 + 向量三路融合，各取 50 候选（`frontierService.mjs:846-919`）。注意：全文索引只覆盖标题、中文导读、实体和标签，**不含摘要正文**（`frontierPipeline.mjs:974-978`）；查询词是 **OR**（`kbChunker.mjs:252-255`）；中文按二字切（`searchTokens.mjs:8-15`），`前列腺癌` 也会命中「腺癌」。`related:true` 表示一个词都没命中、只是语义近邻（`frontierService.mjs:1035-1036`）。结论：关键词检索可用但噪声大，要在 Super-Line 侧二次过滤。
- **标签（精确）**：`GET /api/frontier/items?view=all&tag=<slug>`，含合并与下位标签（`frontierSubscriptions.mjs:36-42`）。种子 `frontierTagSeed.json` 里 active 且贴题的：`prostatic-neoplasms`、`prostatic-neoplasms-castration-resistant`、`urinary-incontinence`、`stress-urinary-incontinence`、`prostate-specific-membrane-antigen`、`pelvic-organ-prolapse`、`rehabilitation`、`exercise-therapy`。**种子里没有 ADT 标签，也没有盆底训练标签**；恩扎卢胺/阿比特龙/盆底功能障碍/激素治疗只是 candidate（不可过滤）。种子装载一次后标签树会自己演化，线上以 `GET /api/frontier/tags?q=前列腺` 为准（`frontierTags.mjs:12-21,444-449`）。
- **专科**：`?specialty=urology,oncology`（30 个专科之一，`frontierVocabulary.mjs:129-160`）。
- **关注**：`POST /follows {kind:"tag"|"specialty"|"drug"|"topic", key}` 是读时 SQL 条件，不调模型、立即可见；上限 200（`frontierSubscriptions.mjs:12-29`，`frontierService.mjs:126,1639`）。`kind:"query"` 会建一个私有专区：一次 deepseek-flash 起草（70 s 超时，超 20 次/小时退回无模型草稿），回填 90 天，几分钟内出条目；每账号最多 30 个专区（`evidenceZoneDraft.mjs:7-22`，`evidenceZoneMembership.mjs:7-23`，`evidenceZoneWrites.mjs:11-12`）。
- 推荐组合：`tag=prostatic-neoplasms` + `tag=urinary-incontinence` + `specialty=urology` 三路拉 `window=7d`，再加 `q=盆底 OR 凯格尔`、`q=雄激素剥夺` 补漏，Super-Line 侧去重和打分。

### C4. 限速与成本

- 每 IP 每分钟 600（全 `/api/*`）；前沿读没有单独配额（`frontierRoutes.mjs:19-22`）；`POST /events` 300/分钟；`abstract-zh` 30 次/小时/读者（`frontierActions.mjs:25-34`）。
- **读不调对话模型**（`frontierService.mjs:39-44`）；带 `q` 的检索调一次 embedding（60 s 缓存）（`frontierService.mjs:876-893`）；`POST items/:id/abstract-zh` 首次调一次 LLM；建 `query` 专区调一次起草模型。
- 副作用：`GET /status`、`/items`、`/for-you` 会把账号记为活跃读者，进入日报推送和画像构建（画像构建花模型预算）（`frontierService.mjs:1690-1705`，`frontierDaily.mjs:49-51`，`frontierProfiles.mjs:82-83`）。用专用服务账号。
- 游标绑内容版本，`400 invalid_cursor` 时从第一页重来（`frontierService.mjs:416-430`）；每条 SQL 5 s 超时（`:90-92`）；日报窗口为前一天 07:00 至当天 07:00（上海），07:30 定稿（`frontierDaily.mjs:13-25`）。

## D. 患者招募匹配（2026-11-11 起在生产）

路径缩写：`core/` = `OpenScience/packages/patient-matching-core/src/`，`plugin/` = `OpenScience/packages/patient-matching-plugin/`，`R2` = `docs/superpowers/plans/2026-11-07-vcr-matching-round2-results.md`（生产实测记录）。D 节由子代理逐行核对，关键几处（门槛、路由、dispatch）我已复核。

### D1. 现在怎么调用

- **机制**：原生 DSH 插件 `@evimed/dsh-patient-matching` 0.1.15（`plugin/package.json:2-3`），给对话内核注册 9 个工具 `match_context / match_discover / match_evidence / match_compute / match_assess / match_job / match_results / match_correct / match_report` 和一个 skill `patient-matching`（`plugin/src/manifest.mjs:9-19`，`plugin/index.mjs:19-25`）。宿主侧网关 `POST /internal/patient-matching/v1/port`（`patientMatchingGateway.mjs:6`），只给运行时用。能力清单 `OpenScience/capabilities/vcr-matching/capability.yaml`（`listed:false`，`:3,16-25,69`），明写「单个病例可以从普通对话里的原始消息或附件开始」（`:10`）。生产实测就是在普通对话里跑的（R2:595-598）。
- **门槛（新账号会撞上的）**：

| 门 | 事实 | 位置 |
|---|---|---|
| 模块开关 | `OPEN_SCIENCE_VCR_ENABLED`，默认 false；关时 vcr、生命周期、网关全不存在或 503 | `config.mjs:1121`；`patientMatchingGateway.mjs:64` |
| 人群 | `OPEN_SCIENCE_VCR_AUDIENCE` ∈ `all`/`operators`，**默认 `operators`**；另有 `OPEN_SCIENCE_VCR_PREVIEW_USERS`；`vcrAudienceAllows` = 开 且（all 或 id ∈ OPERATOR_USERS / VCR_PREVIEW_USERS） | `config.mjs:1085-1088`；`vcrService.mjs:175-180` |
| 发布目录 | 需配 `OPEN_SCIENCE_PATIENT_MATCHING_CATALOGUE` | `config.mjs:1225`；`patientMatchingDeployment.mjs:4-9` |
| 按项目安装 | 项目从未选过时，首次起运行时自动排队装默认发布（内部项目除外），**项目空闲时才生效**，生效会重启运行时 | `patientMatchingLifecycle.mjs:32-52,160-164` |

  生产 `VCR_AUDIENCE` 实际值：**代码里定不了**（本机记忆说 10-04 设过 `all`，未核实）。专用账号登录后 `GET /api/me` 看 `data.features.vcr`（`server.mjs:7344`）即可定。

- **纯 API 驱动的完整顺序**（cookie `os_session` + 非 GET 带 `X-Open-Science-CSRF`；不要带 `Origin`）：

| # | 调用 | body / 头 | 返回与要点 | 位置 |
|---|---|---|---|---|
| 1 | `POST /api/auth/login` | `{username,password}` | `Set-Cookie: os_session`，`data.csrfToken` | `server.mjs:7187-7202` |
| 2 | `POST /api/projects` | `{name}` | `data.id`（每账号最多 20 个项目，`config.mjs:2339-2341`） | `server.mjs:8306-8313` |
| 3 | `POST /api/runtime/sessions` | 头 `X-Open-Science-Project: <pid>` | `data.id` = sessionId；会启动运行时并触发插件默认安装；运行时满了直接 `429 runtime_limit_exceeded`（不等待） | `server.mjs:8544-8549`；`runtimeManager.mjs:8096-8098` |
| 4 | `PUT /api/research-sessions/<sid>` | `{"mode":"open-domain"}` | 绑定会话模式 | `server.mjs:7607-7617`；`researchSessions.mjs:160-166` |
| 5 | `GET /api/patient-matching?projectId=<pid>`（轮询） | — | 等 `data.state==="effective"` 且 `data.effective` 非空；状态 `waiting/effective/disabled/uninstalled/rolled-back/failed`。失败/长期未装时 `POST /api/patient-matching?projectId=<pid>` `{action:"install", releaseId:data.releases[0].releaseId, expectedRevision:data.revision}` → 202。**默认安装失败不会自动重试**（R2:586）。生产实测首个普通 turn 后约 1 分 45 秒生效（R2:596） | `patientMatchingRoutes.mjs:6-18`；`patientMatchingLifecycle.mjs:64-92` |
| 6（可选） | `POST /api/files/upload` | `{path:"uploads/P043.txt", data, encoding:"utf8"|"base64"}` | `data.vcrInput.sourceId="upl_…"`；支持 txt/md/pdf/docx/图片 | `server.mjs:8669-8686`；`vcrUploadReceipts.mjs:11-14,75-108` |
| 7 | `POST /api/agent-runs/dispatch` | `{sessionId, dispatchId:"<唯一>", text:"<患者摘要 + NCT/ChiCTR 号 + 指令>", line:"answer", timeBudgetMinutes?}`；**不要** `automated:true` | `202 {data: run}`；同 `dispatchId` 重放返回同一个 run（幂等）；运行时满时最多等 180 s；同会话已有活动 run → `409 agent_run_active`；灵豆不足 `402 credits_exhausted` | `server.mjs:7731-7968,7864-7873`；`agentRuns.mjs:5482-5497` |
| 8 | `GET /api/runs/<runId>/events`（SSE）或轮询 `GET /api/agent-runs` | SSE 支持 `?since=`/`Last-Event-ID` 续传 | 收到 `question/requested` 要回 `POST /api/runs/<runId>/interactions/<eventId>` `{decision:"answer", answer:"…"}` | `server.mjs:8564-8584,8623-8650`；`runEventStream.mjs:164-179` |
| 9 | 判断真正完成 | — | run 终态不等于匹配完成：同会话可能自动续跑（`dispatchId` 形如 `pm_<jobId>_<round>`，最多 3 轮，之后 needs-attention + 站内通知） | `patientMatchingContinuation.mjs:66-82`；`patientMatchingHostAdapter.mjs:301-308` |
| 10 | 读结果 | — | ①`match_report` 工具输出里的 `data.artifact = /api/vcr/studies/<studyId>/matching/native/<taskId>/reports/<resultId>.json`，直接 GET；②`GET /api/runtime/sessions/<sid>/transcript`（工具调用带 `output`；运行时不在时 `409 runtime_not_running`）；③`GET /api/vcr/studies/<studyId>/jobs/<taskId>[/result]`。对话级 study 不在 `GET /api/vcr/studies` 列表里，studyId 实际只能从 artifact 路径里解析 | `patientMatchingHostAdapter.mjs:519-525`；`vcrRoutes.mjs:804-817,1465-1481`；`server.mjs:8552-8561`；`vcrStore.mjs:710-711` |

- 提示词要点：点名试验就只评这些试验（`plugin/skills/patient-matching/SKILL.md:8`）；要求最后调用 `match_report`（format json）；写明「不要提问，把缺失事实列在结果里」，否则有人值守时模型会问一次（`OpenScience/capabilities/vcr-matching/SKILL.md:22`）。病历必须在**人发的消息**里或作为上传文件：`automated` run 里的消息不被 `match_context` 采信（`vcrPatientContext.mjs:151-158`）。补充信息要在 run 结束后另发一条（`match_correct` 只认新的人类消息，`patientMatchingHostAdapter.mjs:450-456`）。

### D2. 直接的结构化路由？没有

| 路由 | 实际作用 | 位置 |
|---|---|---|
| `GET/POST /api/patient-matching` | 只管插件安装/启用/禁用/回滚 | `patientMatchingRoutes.mjs:3-18` |
| `POST /internal/patient-matching/v1/port` | 运行时专用：要模型网关令牌，且当前 turn 有对应的待处理工具调用；外部不可用 | `patientMatchingGateway.mjs:59-72`；`patientMatchingInvocation.mjs:9-33` |
| `POST /api/vcr/studies/:id/matching/judge` | patient→trial 方向只接受 `resume:true`，本质是在 study 自己的对话里排原生任务，仍是对话模型在判 | `vcrRoutes.mjs:867-891`；`patientMatchingLegacyBridge.mjs:10-16` |
| `GET …/matching/judged`、`…/matching/export` | 只读已保存判定（含证据原句） | `vcrRoutes.mjs:842-865,894-910` |
| `POST /api/vcr/studies/:id/jobs {kind:"match_criteria"}` | 另一套规则引擎：在已抽取事实上算方案结构化条款，需要 study + 方案版本 + 抽取好的事实，不是逐条 LLM 判定 | `vcrRoutes.mjs:1434-1440`；`vcrMatching.mjs:7-14` |
| `/api/data-analysis/v1`（Bearer） | 唯一 API-Key 接口，只绑统计分析，不能做匹配 | `dataAnalysisService.mjs:21-26` |

所有 `/api/vcr/*` 都要求 VCR 模块开且账号在人群内，否则 `404 vcr_not_enabled`（`vcrRoutes.mjs:420-423`）。

### D3. 判定格式与存储

- 每条标准：`verdict ∈ satisfied | not-satisfied | unknown | not-applicable`，`basis ∈ stated | silent | inferred | computed`，`evidenceIds[]`、`assumptions[]`、`reason`，可选 `missingFact`、`parts+rule`、`timing`（`core/contracts.mjs:264-274`；`core/criterionLogic.mjs:9-40`；`patientMatchingOutputSchema.mjs:8-18`）。
- 整体：`clinicalEligibility ∈ eligible | ineligible | uncertain | not-assessed`，与 `recommendation.priority`（0–1）独立（`core/contracts.mjs:5,258-263`）；投影结构由 `core/projection.mjs:59-129` 生成，带 `counts`、`openQuestions`（缺失事实汇总）。
- 存储：每个患者×试验一行 `evimed_vcr.match_judgments`（`answer.coreDecision` 是完整判定；旧字段 `verdict ∈ eligible/ineligible/insufficient`，`fit=priority×100`）（`vcrMatchJudgmentStore.mjs:176-185`）；任务引用在 `evimed_product.documents`（kind `patient-matching-task`）；对话级 study 在 `evimed_vcr.studies`（`scope='conversation'`）；病历原文存为数据平面源文件 `patient-context.*`（`vcrPatientContext.mjs:186-191`）；报告每次请求现渲染、不落盘（`patientMatchingReport.mjs:1-2`）。患者以平台生成的假名 `P-` + 6 位数表示（与我们的 `P043` 无关）。
- 示例（按 schema 重建，值为占位）：

```json
{"schemaVersion":"1","resultId":"pm_result_…","taskId":"matchTask_…","direction":"specified-pair",
 "selectedPairs":[{"subjectKey":"P-000123","trialId":"NCT01234567"}],
 "rows":[{"subjectKey":"P-000123","trialId":"NCT01234567","state":"complete","clinicalEligibility":"uncertain",
   "recommendation":{"priority":0.6,"rationale":"…"},
   "criteria":[
    {"criterionId":"criterion:1","kind":"inclusion","verdict":"satisfied","basis":"stated","evidenceIds":["e:1.2"],"assumptions":[],"reason":"…"},
    {"criterionId":"criterion:4","kind":"inclusion","verdict":"unknown","basis":"silent","evidenceIds":[],"assumptions":[],"reason":"…","missingFact":"ECOG performance status"},
    {"criterionId":"criterion:9","kind":"exclusion","verdict":"not-satisfied","basis":"stated","evidenceIds":["e:2.5"],"assumptions":[],"reason":"…",
     "timing":{"eventDate":"2025-03-01","referenceDate":"2026-10-20","windowDays":183,"relation":"within"}}],
   "unresolvedFacts":["ECOG performance status"],"producer":{"kind":"model","executionId":"pm_exec_…"}}],
 "counts":{"requested":1,"complete":1,"eligible":0,"ineligible":0,"uncertain":1,"notAssessed":0},"state":"complete",
 "openQuestions":[{"fact":"ECOG performance status","pairs":1,"trials":["NCT01234567"]}]}
```

  `e:<记录>.<句子>` 只是证据编号；原句在 judgments 行的 `answer.rows[].evidence`（`patientMatchingHostAdapter.mjs:368-374`），经 `/matching/judged` 读。

### D4. 试验来源

- 注册库：ClinicalTrials.gov（官方 API）、EU CTIS、ChiCTR（经 EviMed 证据 API）；不接 CDE、ICTRP（`vcrCandidateSearch.mjs:34-48`；`trialRegistryClient.mjs:45-79`）。试验号映射：`ChiCTR*`→chictr，`dddd-dddddd-dd`→ctis，其余当 ClinicalTrials.gov（`patientMatchingHostAdapter.mjs:23`）。
- 入排：取注册库原文，`segmentCriteria` 切成 inclusion/exclusion 条款（`vcrMatchJudge.mjs:253-276`），外加性别、年龄上下限（`trialRegistryClient.mjs:728-732,761`）。**没有分期、转移、既往治疗、ECOG 等结构化字段**，全由模型按条款文本判。
- 生产坑：ChiCTR 站点返回 405，拿不到入排原文，只能按列表信息判（R2:633,694）；CTIS 慢、经东京节点；注册库记录缓存 2 小时（`config.mjs:1218-1221`）。
- 可供 Super-Line 自己预筛的 HTTP（cookie，需 VCR 人群）：`GET /api/vcr/precedents/search?q=<病种>`（≤20 条）；`GET /api/vcr/precedents/record?registry=clinicaltrials.gov&registryId=NCT…` 返回 `record.pico.{sex,minimumAge,maximumAge,stdAges,healthyVolunteers}` 和 `eligibilityText` 原文（`vcrRoutes.mjs:619-630`；`vcrEvidence.mjs:1763-1795`）。结论：结构化预筛（分期/转移/ADT 史/ECOG）要 Super-Line 自己从 `eligibilityText` 抽，或直接用 ClinicalTrials.gov 官方 API。

### D5. 服务端账号会撞上的限制与成本

| 项 | 值 | 位置 |
|---|---|---|
| 运行时 | 一项目一运行时；每账号运行中上限 `OPEN_SCIENCE_MAX_RUNNING_RUNTIMES_PER_USER`（docker 默认 4、agentbay 默认 2，compose 默认 4）；超出 `429 runtime_limit_exceeded`（`retryAfterSeconds:5`），整机满 `429 runtime_capacity_full`。代码注释说生产账号是两个 slot | `config.mjs:2511`；`runtimeManager.mjs:6782-6802`；`server.mjs:6764-6765` |
| 并发 | 同会话一个活动 run；续跑和插件生效都要求整个项目空闲 → 一个项目同时只跑一个匹配；要并行开多个项目 | `agentRuns.mjs:5489-5497`；`patientMatchingContinuation.mjs:79` |
| 超时 | run 监控上限 24 h，15 min 无进展判停滞；`match_assess` 600 s、其他工具 120 s；discovery 90 s 后先回 pending，总上限 600 s | `config.mjs:2477-2479,3500-3502,1211-1215`；`plugin/index.mjs:17-19` |
| 423 | 插件设置应用中 `423 plugin_apply_in_progress`（重试即可）；项目被主动研究占用 `423 runtime_reserved_for_autopilot` | `pluginService.mjs:663`；`runtimeManager.mjs:4664-4666` |
| 实测耗时 | 匹配 turn 975–2311 s；约每分钟保存一条判定 | R2:596-597,645,693 |
| 模型 | 对话 `deepseek/${deepseekModel}`；逐条判定强制 DeepSeek V4.1 Flash（`deepseek-flash`，effort high，maxTokens 16000）；检索用 Qwen embedding/重排 + Jev | `server.mjs:7952`；`patientMatchingConfiguration.mjs:8-10`；`patientMatchingHostAdapter.mjs:46-50` |
| 成本 | 进 usage ledger（purpose `kernel`，module `patient-matching`）；单 run `GET /api/runs/:id/usage`；实测一次「匹配 + 补充」两 turn 内核成本 CNY 1.81–2.89 | `patientMatchingModels.mjs:115-116`；`server.mjs:8595-8621`；R2:598,650 |
| 灵豆 | dispatch 前查余额，不足 `402 credits_exhausted`/`simulated_credits_exhausted`；结束按实际成本结算；生产是否开计费**代码里定不了**（`OPEN_SCIENCE_EVIMED_CREDITS_ENABLED`） | `server.mjs:7864-7866`；`evimedCreditsService.mjs:1-24,411-440` |
| 规模 | 12 条并发 lane；每次执行 ≤24 条款、≤100 对；单任务 ≤10,000 对 | `plugin/src/handler.mjs:38`；`patientMatchingHostAdapter.mjs:237,258,275` |

## E. 服务端集成方还需要知道的

| 事项 | 事实 | 位置 |
|---|---|---|
| CORS | 只对 `OPEN_SCIENCE_CORS_ORIGINS`、publicUrl 同源（非生产再加 localhost）回 CORS 头；允许头 `Content-Type, Authorization, X-Open-Science-Project, X-Open-Science-CSRF`，暴露 `X-Open-Science-Request-Id`。服务端到服务端调用不涉及 CORS；**App 前端不要直连平台**，经 Super-Line 服务端转 | `server.mjs:595-616` |
| 请求 id | 可传 `X-Request-Id`（`^[a-zA-Z0-9_.:-]{1,128}$`），平台原样回在 `X-Open-Science-Request-Id`，错误体也带 `requestId`；建议每次调用都传，便于对日志 | `server.mjs:715-720,6818`；`security.mjs:294-296` |
| 项目头 | cookie 路由用 `X-Open-Science-Project`（缺省 `default`）；记忆 API 不用它，项目在 body/query 的 `projectId` | `store.mjs:686-694` |
| 错误体 | 全站统一 `{"error":"句子","code":"…","requestId":"…","details"?}`；按 `code` 分支，不要按句子 | `security.mjs:286-308` |
| `Retry-After` | 限速类错误带 `Retry-After` 秒数 | `security.mjs:291-293` |
| 维护窗口 | 发版排空期间，cookie 路由上的**写**请求回 `503 maintenance_active`；记忆 API 挂在维护闸门之前，不受影响 | `maintenanceService.mjs:261-283`；`server.mjs:6946-6968` |
| JSON vs SSE | 记忆、前沿、账号路由全部是普通 JSON；只有对话运行的事件流是 SSE（见 D 节） | — |
| 限速汇总 | 每 IP 600/分钟（全 `/api/*`）；登录/注册每 IP 20/5 分钟；记忆每密钥 120/分钟（进程内存，重启清零） | `config.mjs:2356-2363`；`agentMemoryRoutes.mjs:65` |
| 代理 IP | 按 `X-Forwarded-For` 第一跳计（compose 默认 `TRUST_PROXY=true`），Super-Line 服务端所有调用共用一个出口 IP 的 600/分钟 | `server.mjs:1077-1086` |
| TLS | 生产地址是裸 IP `https://82.156.128.153`；证书是什么（自签/IP 证书）**代码里定不了**，先用 `curl -v` 看一次，再决定 Python 端是否需要固定 CA | — |
| 账号即用户名 | 本地账号 id = username，名单类 env（OPERATOR_USERS、INTERNAL_USERS、FRONTIER_PREVIEW_USERS）写的都是它 | `store.mjs:1317` |
| 记忆隐私 | 平台在写入前拒收身份证号/银行卡/密钥形状（`memory_content_refused`），他人信息（`people` 类）对外 API 不可见；患者 ID 只用不含个人信息的 `P043` 这类编号当 `X-Subject` | `nativeMemoryStore.mjs:2412`；`packages/domain/src/memoryVocabulary.mjs:496-504`；`memoryPrivacy.mjs:42-47` |

## 推荐接法

### (1) 总指挥签发一把组织记忆密钥

前提（owner 决定）：建一个专用机构账号（例 `superline-org`），把它加进生产 `OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS` 并按发布流程重建 `open-science-web`；或者退而求其次，用一个已在 `OPEN_SCIENCE_OPERATOR_USERS` 里的账号（风险：漏带 `X-Subject` 会碰到运维本人的记忆，见第 0 节第 3 条）。

```
POST https://82.156.128.153/api/auth/register      # 账号还不存在时；不带 Origin 头
  {"username":"superline-org","password":"<≥6字符>","name":"Super-Line"}
  -> 201 {data:{user, csrfToken}}  + Set-Cookie: os_session=...
# 已存在则：POST /api/auth/login {"username","password"} -> 200 {data:{user,csrfToken}}

GET  /api/me            (Cookie)  -> 确认 data.features.agentMemoryApi == true，否则停下：账号不在名单
POST /api/agent-keys    (Cookie + X-Open-Science-CSRF: <csrfToken>, Content-Type: application/json)
  {"name":"superline-server","subjects":true,
   "scopes":["memory.read","memory.write","memory.remember","memory.manage"],
   "expiresInDays":365}
  -> 201 {data:{id:"agk_…", keyPrefix:"evk_xxxxxxxx", subjects:true, …, key:"evk_…"}}   # 明文只此一次
POST /api/auth/logout   (Cookie + X-Open-Science-CSRF)
```

把 `key` 存进 Super-Line 服务端的密钥文件（0600），不进代码、不进日志。吊销：`DELETE /api/agent-keys/<agk_id>`（Cookie + CSRF）。

### (2) Python 服务端用组织密钥为 `P043` 读写

```python
import requests, uuid, datetime
BASE = "https://82.156.128.153/api/agent-memory/v1"
S = requests.Session()
S.headers.update({"Authorization": f"Bearer {KEY}", "X-Subject": "P043", "Content-Type": "application/json"})
def call(m, path, **kw):
    r = S.request(m, BASE + path, headers={"X-Request-Id": f"sl-{uuid.uuid4().hex[:16]}"}, timeout=20, **kw)
    if r.status_code >= 400:
        err = r.json()            # {"error":"…","code":"…","requestId":"…","details"?}
        raise RuntimeError(err["code"])   # 429→等下一分钟；503 memory_engine_unavailable→退避重试
    return r.json()["data"]

call("GET", "/")                                         # 看 scopes / capabilities（statementForget 是否可用）
call("PUT", "/settings", json={"learningPaused": False}) # 首次见到 P043 时建档（幂等）；否则 /remember 会 404

# 记住（患者原话，逐句；messageId 用小茵对话里的消息 id，重发即幂等查进度）
call("POST", "/remember", json={"statement": "我术后三个月还在用尿垫，一天两片",
     "source": {"client": "superline", "sessionId": "chat-P043-20261118", "messageId": "m-1029",
                "saidAt": "2026-11-18T09:12:00+08:00"}})
# -> {"pending":{"state":"pending",…}}；约 12 s 后引擎写出文件

# 回忆
call("POST", "/recall", json={"query": "尿失禁 盆底训练", "limit": 10, "scope": "conversation", "methods": "none"})

# 列表（「我的记忆」页）：/records 拿完整 evidence（含 externalSource.messageId，用来连回原句和日期）
recs = call("GET", "/records", params={"pageSize": 200})
# 或 /dashboard（看板：records/forgotten/recentChanges，quotes 里的 quote 恒为空）

# 忘记一条 / 恢复
r0 = recs[0]
call("POST", f"/records/{r0['id']}/forget", json={"expectedVersion": r0["version"]})
items = call("GET", "/forgotten")["items"]
call("POST", items[0]["restore"]["path"].removeprefix("/api/agent-memory/v1"),
     json={"expectedVersion": items[0]["restore"]["expectedVersion"]})

# 提交一段对话（整段 → 待确认候选 → 确认后只抽患者原话）
ep = call("POST", "/episodes", json={"sessionId": "chat-P043-20261118",
          "messages": [{"role": "user", "text": "…"}, {"role": "assistant", "text": "…"}]})
call("POST", ep["confirm"]["path"].removeprefix("/api/agent-memory/v1"),
     json={"expectedRevision": ep["confirm"]["expectedRevision"]})   # 重复调用即查 admission.state

# 患者撤回同意时：整个人删除
call("DELETE", "/subject")
```

建议：日常写入用 `/remember`（原话 + 来源），`/episodes` 只在需要批量补录时用；Super-Line 自己存 `messageId → 原句/日期`，以及自己的 subject 清单（平台无列举接口）。

### (3) 专用平台账号登录并读前沿

```python
import requests
B = "https://82.156.128.153"
s = requests.Session()                      # 不设 Origin/Referer
d = s.post(f"{B}/api/auth/login", json={"username": "superline-reader", "password": PW}).json()["data"]
csrf = d["csrfToken"]                       # 仅写操作需要：s.headers["X-Open-Science-CSRF"] = csrf
me = s.get(f"{B}/api/me").json()["data"]
assert me["features"]["frontier"]           # false → 模块关或账号不在前沿人群
s.get(f"{B}/api/frontier/tags", params={"q": "前列腺"})                     # 确认线上可用标签
for p in ({"tag": "prostatic-neoplasms"}, {"tag": "urinary-incontinence"},
          {"specialty": "urology"}, {"q": "盆底 凯格尔"}, {"q": "雄激素剥夺"}):
    page = s.get(f"{B}/api/frontier/items",
                 params={"view": "all", "window": "7d", "limit": 50, **p}).json()["data"]
    # page["items"][i]: id,title,titleZh,summary,url,publishedAt,tags,specialties,lang …；nextCursor 翻页
s.get(f"{B}/api/frontier/items/{page['items'][0]['id']}")                   # 详情（abstract/abstractZh/enrichment）
s.get(f"{B}/api/frontier/dailies")                                          # 日报归档 → /dailies/YYYY-MM-DD
```

会话 7 天到期不续期：收到 `401 unauthorized` 就重新登录。相关性打分和面向患者的白话改写放在 Super-Line 侧。

### (4) 为一位患者跑一次招募匹配并收判定

```
login → csrf（同上），以下非 GET 都带 X-Open-Science-CSRF
GET  /api/me                                   -> features.vcr 必须为 true
POST /api/projects {"name":"superline-match-P043"}                         -> pid
POST /api/runtime/sessions   (X-Open-Science-Project: pid)                -> sid（429 runtime_limit_exceeded → 5 s 后重试）
PUT  /api/research-sessions/<sid> {"mode":"open-domain"}
GET  /api/patient-matching?projectId=<pid>     # 轮询到 state=="effective"；failed/rolled-back/长期 uninstalled 时：
POST /api/patient-matching?projectId=<pid> {"action":"install","releaseId":<releases[0].releaseId>,"expectedRevision":<revision>}
     # 注意：插件可能要等首个普通 turn 之后、项目空闲时才生效（实测约 1 分 45 秒）；
     # 可先 dispatch 一条无害消息让运行时完成首个 turn，再轮询
POST /api/agent-runs/dispatch
  {"sessionId":sid,"dispatchId":"sl-P043-NCT0xxxxxxx-1","line":"answer",
   "text":"请用患者匹配评估下面这位患者是否符合试验 NCT0xxxxxxx 的入排标准。不要提问，缺失的事实列在结果里；最后调用 match_report（json）。\n患者摘要：68 岁男性，前列腺癌根治术后 3 个月，PSA …，未行 ADT，ECOG 未知，术后尿失禁…"}
  -> 202 {data:{id: runId, …}}      # 不要 automated:true
GET  /api/runs/<runId>/events  (SSE；或轮询 GET /api/agent-runs)
     # question/requested → POST /api/runs/<runId>/interactions/<eventId> {"decision":"answer","answer":"信息只有这些，请按缺失处理"}
     # run 终态后继续看同会话是否出现 dispatchId 以 pm_ 开头的续跑 run，直到没有为止
GET  /api/runtime/sessions/<sid>/transcript    # 找 match_report 输出里的 data.artifact
GET  <artifact> = /api/vcr/studies/<studyId>/matching/native/<taskId>/reports/<resultId>.json   # 逐条判定
GET  /api/vcr/studies/<studyId>/matching/judged   # 需要证据原句时
GET  /api/runs/<runId>/usage                    # 记账
```

一次一位患者、一个项目一个匹配；预期 15–40 分钟、CNY 2–3。只给同意了的患者跑（与实施方案的两级设计一致：大规模预筛在 Super-Line 侧做）。

## 待实测（只有真调用才能定的）

1. 生产 `OPEN_SCIENCE_OPERATOR_USERS` 里有谁、`…_INTERNAL_USERS` 是否为空：候选账号登录后 `GET /api/me` → `features.agentMemoryApi`。
2. 生产 `OPEN_SCIENCE_AUTH_MODE` 是否为 `local`（决定 `/api/auth/login`、`/register` 是否存在）、`SELF_REGISTRATION_ENABLED` 是否被关：`GET /api/auth/methods` 和一次注册。
3. `OPEN_SCIENCE_DATA_ANALYSIS_API_ENABLED` 是否开（决定非名单账号能否进入密钥页面）：`GET /api/agent-keys` 是 200 还是 503。
4. 记忆 API 能力：用新密钥 `GET /api/agent-memory/v1/` 看 `capabilities.explicitRemember / statementForget / forgottenList` 是否 available（`OPEN_SCIENCE_MEMORY_FORGET_TARGETS_ENABLED` 生产值未知）。
5. 新 subject 首写延迟与 `/remember` 到 `/records` 可见的真实时长（代码注释说约 12 s），以及引擎会把「术后漏尿」这类话写成什么 `kind`、是否改写措辞、是否误归 `people`（不可见）。
6. 前沿：`features.frontier`、`/api/frontier/status`、线上标签（`/tags?q=前列腺`、`?q=尿失禁`），是否已有泌尿/前列腺官方专区（`/zones?view=recommended&specialty=urology`），以及关键词检索在这几个主题上的噪声比例。
7. 患者匹配：`features.vcr`（VCR_AUDIENCE 是否 all）、`GET /api/patient-matching?projectId=` 的 releases 与默认安装是否成功、生产每账号运行时上限（注释说 2）、灵豆计费是否开启及新账号初始余额、transcript 中大段工具输出是否截断、artifact 路径能否稳定解析出 studyId。
8. 生产 TLS：`https://82.156.128.153` 的证书类型（决定 Python 端 CA 配置）。
9. 每 IP 600/分钟与每密钥 120/分钟在 Super-Line 实际流量下是否够用（多名患者并发回忆时）。
