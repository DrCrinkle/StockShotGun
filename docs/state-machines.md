# StockShotGun state machines

Scope: application-level state in `src/`, including implicit states inferred from rows, control flow and pending tasks. A broker's internal order book is outside the model. Source locations in the issue register refer to baseline `c21e846`; symbol names in the tables below identify the maintained implementation. Tests use temporary stores and no live accounts. Local issue IDs, not published tickets.

## Issue register (highest impact first)

| Issue | Impact and reachable baseline transition | Baseline evidence / regression owner | Status |
|---|---|---|---|
| SM-1 | Critical: two runs read owed before either records a result; a stale plan or lost response leads to a second submit. Supersession loses an unresolved sale. | `cli/automate.py:430-483`, `rsa_domain/recap.py:380-425`; `test_automate_targets.py` interleaves during validate and execute (two dispatches), repeats SDK/engine failures, changes a recap after interruption. | Fixed offline |
| SM-2 | Critical: 3+2 shares become a sell of 5 per account instead of a refusal; the router refuses unequal lots. | `cli/automate.py:240-245`, `brokers/tradier.py:32-59`; `test_cli_automate_golden.py` observed `(5, None)`. | Fixed offline |
| SM-3 | Critical: two Submit clicks snapshot one queue twice; a later Add disappears. Malformed limits become market orders. | `tui/app.py:104-109,152-175,238-310`; `test_tui_session_shutdown.py` drives widgets with session initialization paused. | Fixed offline |
| SM-4 | High: independent priced proposals count only settled history, both spending the last $50. Independent log writers can fork the history. | `enforcement/gate.py:110-123`, `enforcement/audit_log.py:50-76`; `enforcement_tests/test_gate.py` observed two admissions and a broken chain. | Fixed offline |
| SM-5 | High: replay after sale can add a second trade; different buys with equal lots collapse. Concurrent blind expansion changes the dedupe key. A supplied sell, dry leg or string `false` could be recorded as a buy. | `rsa_domain/service.py:380-465`; `test_record_rsa_trade.py`, `test_rsa_service.py` observed two rows for one execution and refusal of a distinct buy. | Fixed offline |
| SM-6 | High: a sale before the first observation is lost, sold siblings are re-proposed, and a late read publishes arrival after a newer observation or sale. | `rsa_domain/ledger.py:115-162`, `rsa_domain/service.py:308-351`; `test_rsa_store.py`, `test_rsa_service.py`, `test_record_rsa_trade.py` (second connection commits during read). | Fixed offline |
| SM-7 | High: the due 1:10 buy records tomorrow's 1:20 signal. A dismissal can commit between promotion's check and insert. A late completion can revive a superseded trigger. | `orders/submission.py:307-321`, `rsa_domain/recap.py:484-535,596-690`; `test_cli_automate_golden.py`, `test_calendar_signals_store.py`, `test_automate_targets.py`. | Fixed offline |

## Reading the tables

Each row is **from state / event and guard / next state and side effects**. Stored strings are in code type. Other labels describe implicit states. An observed position is not a fill receipt; a proposal is not a placement. The distinction matters at every retry boundary. Paths below are relative to `src/` unless prefixed `tests/`. States separated by `/` are alternatives, not steps. A transition not listed is not an intended action; this does not imply a SQL constraint prohibits arbitrary edits. Do not infer broker settlement from local state.

## 1. Command, terminal and submission

`main.py:run_cli`, `cli/common.py:brokerage_for`, `orders/submission.py:propose_orders,execute_proposed,execute_stored_proposal`, `agentic/router/_server.py`, `tui/app.py:run_tui`. **Invariant:** a caller must not turn an invalid order into a different valid one; one click owns exactly its original batch. TUI and agent tasks are process-local. A stored proposal survives its caller.

| Machine / from | Event and guard | To / effect |
|---|---|---|
| Dispatch / start | No action, interactive | TUI; rehearsal flags refused here. An unattended request requiring input fails instead. |
| Dispatch / start | Recognized command or eligible order file | Handler or validated batch. Mock selects a fake engine; ordinary dry-run can still read brokers. |
| TUI / editing | Limit blank / positive finite number / malformed, nonpositive or nonfinite | Market / priced / invalid. Invalid is not admitted. Missing destination, blank ticker and nonpositive quantity also prevent Add. |
| TUI / editing | Valid Add | Append a snapshot to pending; reset the form. Back from queue reuses the form being reset. |
| TUI / pending, idle | Submit nonempty queue | Synchronously detach the entire batch, then schedule one task. Another Submit while busy does nothing. Add and Clear affect only the new pending queue. |
| TUI / busy | Startup exception before dispatch | Prepend detached orders to later additions. After dispatch starts, never automatically restore a possibly submitted batch. |
| TUI / busy | Return, refusal or exception | Release busy flag; retain later additions. |
| TUI / busy | One order refused at propose | Nothing in the batch was dispatched, and its earlier proposals are withdrawn. Show the refused order and drop it; prepend the rest to the queue and say so. Never resubmit automatically. |
| Display / `queued` | Result or skip | Highest severity wins across orders: `failed` > `skipped` > `placed` > `queued`. On settle, leftovers become `failed`. `tui/broker_status.py:advance,settle` is a display projection, not retry authority. |
| Submission / collected | Sessions initialized, validators run per order | Eligible or skipped. Missing validator passes through; explicit refusal, error or validation timeout drops that broker. |
| Eligible | Discovery fails for a broker / all brokers | Drop affected broker and selection / skip entire order. A scoped target requires known, real account IDs. |
| Eligible | Proposal refused | Abort proposal phase before any execution. Already minted offers remain subject to expiry. |
| Proposed | All proposals prepared | Execute orders sequentially; legs within one order run concurrently. `before_execute` runs at this boundary; `on_executed` runs immediately after the result. |
| Executing | Proposal-level rejection | No legs. CLI stops with completed results; TUI can continue to later orders. A failed individual leg is not a proposal rejection. |
| Executing | All leg results returned | Successful, partial or failed; callbacks run before the next order. Finally record qualifying buys. An exception can interrupt the batch; a process kill cannot run `finally`. |
| Stored / agent CLI | Execute matching proposal | Restore order data and record qualifying buy. MCP `execute_order` returns results; MCP `record_rsa_trade` is a separate action. |

`cli_runtime.py:compute_trade_exit_code` maps positive success and failure counts to partial (5), failures only to full failure (6), skips alone to missing configuration (3), otherwise success (0). Parser errors (2), session failures (4), interactive input required (7), internal failures (10) and command-specific overrides are separate. Counts describe legs, not necessarily fills or individual accounts.

## 2. Proposal, execution and financial commitments

`execution/engine.py:propose,execute_order`, `execution/in_process.py:place_at_broker`, `enforcement/{gate,propose_execute,limits,audit_log}.py`. **Invariant:** each leg is consumed at most once, independent of sibling outcomes. A consumed leg cannot revert to unused. This is not deduplication of different proposals. A priced commitment must count once while outstanding and once *instead* as executed after confirmation.

| Machine / from | Event and guard | To / effect |
|---|---|---|
| Intent / normalized | Policy refuses or no eligible targets | Rejected before placement. Otherwise store one proposal and its leg rows together. |
| Proposal / stored | Missing, empty, or rehearsal mode mismatch | Rejected; no dispatch. Proposal state otherwise derives from its legs, not a master completion flag. |
| Leg / unused | Deadline reached before consumption | Expired, ineligible. Deadline is checked inside the writer transaction. |
| Leg / unused | Valid matching intent before deadline | Atomically consumed. Concurrent repeated consumption loses. After consumption the freeze list or the breaker can still refuse dispatch. |
| Leg / consumed | Dry run | Simulated result and audit entry, no broker call, live spending or breaker mutation. |
| Leg / consumed live | Adapter returns `True` | Placed as reported. A blind adapter can report success for only part of its internal fan-out. |
| Leg / consumed live | No session (`None`) or explicit definitive `False` | `broker_reported_failure`; a definite failure is not a placement. |
| Leg / consumed live | Legacy adapter returns `False` without reliable refusal semantics | `broker_outcome_unknown`. `BrokerSpec.definitive_refusal` is opt-in. A transport or SDK exception is not evidence of non-placement either. |
| Budget / available | Check order and daily totals, verify record, mint live priced legs | Reserve the per-leg estimates. Admission serializes with other writers sharing the log. Rehearsal checks headroom but reserves none. |
| Reserved | Unused offer expires / leg consumed | Release unused offer / keep consumed amount even past expiry. |
| Consumed | Successful audited execution / definite refusal or breaker refusal | Replace estimate with audited UTC-day amount / release. A missing or uncertain result stays reserved, not automatically timed out. |
| History / intact | Append | Serialize tail read and line write across cooperating processes. Broken verification stops admission. The audit and proposal DB are not a single commit. |

The budget is per **engine leg**. Live admission now rejects missing or nonpositive prices and excludes destinations where one leg could fan out inside the adapter. Rehearsal is not evidence of eligibility. The cap measures limit notional, not realized proceeds or commissions. Outstanding estimates are rebuilt from the shared proposals store and execution history. Keep those stores paired. The locking implementation requires Unix `flock` on the same log file. It does not coordinate independent machines or guarantee crash durability of remote orders.

## 3. Sources and queues

`rsa_domain/recap.py:record_recap,promote_calendar_signal,dismiss_calendar_signal,dismiss_edgar_lead`, `rsa_domain/db.py:buy_terms`, `rsa_domain/service.py:scan_signals,due_buys`. **Invariant:** refreshing evidence does not resurrect a terminal human decision. Calendar check and decision take the same SQLite writer slot; promotion and its buy row commit together.

| Machine / from | Event and guard | To / effect |
|---|---|---|
| Calendar / absent | First observation of source + ticker + ratio + effective date | `new`; repeated observations update last seen, including terminal rows. |
| Calendar / `new` | Dismiss with reason | `dismissed`. A competing promotion or dismissal must recheck status after the first writer commits. |
| Calendar / `new` | Promote, date not past and buy terms absent | `promoted` plus linked `pending` buy. No date means immediately due. Duplicate terms or past date refuse. |
| Calendar / `new` | Successful source scan, dated before today | `expired`; undated rows remain. One source can fail independently; all configured sources failing skips expiry. |
| Filing / absent or `new` | Observe accession / dismiss | `new` / `dismissed`; repeat observation updates last seen only. No automatic buy promotion. |
| Recap / reading | Header, date subheader, ticker or comment | Change section and reset date, set section date (padded to `MM/DD`; one that cannot be read is kept as written and is never due), parse entry, or ignore comment. Each ingest stores a snapshot; logical signals dedupe separately. |
| Research or TBA / absent | New keyed line | `active` watch row. No subsequent lifecycle writer in this revision. |
| Buy / absent | New canonical ticker, MM/DD, reduced ratio and round | `pending`; changing notes updates pending row only. A different round, ratio or date is a distinct signal. Legacy duplicate rows can become `superseded` during migration. |
| Buy / `pending` | No date or first occurrence on/after creation has arrived | Due (computed, not stored); malformed dates are not due. Carry the selected row's ID, ratio and resolved date, not the newest matching ticker. |
| Stock-back / absent or changed | New source hash | New `pending` sell trigger; previous pending trigger becomes `superseded`. Carry placed/done and unresolved holds, not old unpaid broker selections. Unchanged or already-seen hashes do not mint work. |
| Buy or sell / `pending` | At least one placement and no remaining required work at commit | `executed`; cannot overwrite a superseded source. Later observations do not reverse execution. |

## 4. Automation and recovery

`cli/automate.py:_automate,_plan_buy,_plan_sells,_record_outcome`, `rsa_domain/recap.py:need_brokers,claim_targets,set_target_states,finish_source`. Durable identity: `(kind, source_id, broker, account_id)` in `automation_targets`; the empty account is the broker row. **Invariant:** a worker must still own the work at dispatch, not just when it read the queue. A hold blocks the broker, even if only one account is unresolved.

| From | Event and guard | To / effect |
|---|---|---|
| Absent | Selected, configured, source still pending | Broker `owed`. A narrower selection does not forget previous debts. A failed login is not absence of configuration. |
| `owed` | Broker removed or no longer configured | `released`; a failed scoped account no longer listed can also be released. Neither is a placement. |
| `owed` | Preflight/discovery/read fails | Remain owed. No dispatch claim on an order that never reaches execution. |
| `owed` | Immediately before live execution | `BEGIN IMMEDIATE`: recheck pending source, every proposed broker owed and account not placed/released; change all proposed brokers to `held` with proposal reference or none. Commit before network I/O. A stale plan is left unsent, its proposal withdrawn and the run exits non-zero; the run's other orders continue. |
| `held` | Owning proposal definitely rejected or failed | Return to `owed`; scoped definite failures become `failed`. A retry selects only still-failed accounts when available. |
| `held` | Successful scoped leg | Account `placed`. Broker returns to `owed` until all expected accounts have placed; then `done`. Several quantity groups can complete one broker. |
| `held` | Blind placement reported | Broker `done`; no per-account success inference is possible from a single boolean. |
| `held` | Lost reply, interrupted execution, ambiguous failure or already-consumed leg | Remain `held`; keep confirmed siblings. The next run reports `held` and asks for reconciliation instead of reissuing. No automatic lease expiry. Later orders in the same run that need the held broker are withdrawn unsent; other brokers continue. |
| Sell / nothing to sell | Successful empty read | Satisfied only for this run, not durably placed. Cannot close a source without at least one placement. |
| Source / locally complete | Recheck current debts in closing transaction | A newly owed broker or hold prevents completion. A different worker's pending debt survives. |
| Rehearsal | Mock or dry `automate` | Use throwaway database copy. Neither persistent claims nor actual orders. |

**Recovery boundary:** before inspecting a held order, allow an active run to finish. Match its source and proposal against broker order history, not just holdings. Do not rerun an unresolved placement. There is no automatic clearing or reconciliation command; a hold can represent interruption before sending as well as after acceptance. Historical failures written by older versions cannot be reclassified from a boolean. A superseded trigger inherits the hold. `set_target_states` follows the successor chain within one transaction and carries forward a late known result only on the same broker and matching proposal. Missing replies remain held. If a login fails before browser order code starts, `broker_login_failed` releases the priced commitment and the target is retryable; a timeout after starting the order does not get this treatment.

## 5. Ledger, observations and sale planning

`orders/submission.py:ledger_terms,record_buy`, `rsa_domain/{service,ledger,sweep}.py`, `execution/sell_plan.py`, `agentic/router/rsa_tools.py:sell_arrived`. **Invariant:** execution identity precedes holdings expansion. Observation time, position disposition and proposal eligibility are separate. Neither a disappearance nor a placed sell proves a fill.

| Machine / from | Event and guard | To / effect |
|---|---|---|
| Buy / placed | Explicit sell, dry execution, dry successful leg, no literal successful legs, malformed quantity or terms | Refuse recording. An already placed buy with unavailable terms is reported; no fabricated position. |
| Buy / eligible | Read blind holdings | Expand when multiple named accounts visible, else retain original placeholder. Existing shares cannot be distinguished from new fills by this snapshot alone. |
| Buy / ready to record | Lock writer after holdings read | Check original broker/account/execution keys, then insert trade, positions and keys together. Same key remains duplicate after sale; different keys can represent identical lots. |
| Legacy / missing complete keys | Same open ticker, normalized ratio and logical positions | Conservative duplicate refusal. Collapse expanded accounts back to blind broker shape for comparison. Old unkeyed trades cannot prove historical execution identity. |
| Position / unswept or observed | Successful primary read; if empty try temporary `D` symbol | Classify by account, or summed shares for a blind placeholder. Fallback query failure keeps the successful empty primary read with detail. |
| Any live observation | Missing session / read error | `skipped` / `error`; no new observation persisted. |
| Any live observation | Zero / unchanged pre-split quantity with changed expected count | `processing` / `awaiting_split`. |
| Any live observation | Unchanged quantity equals expected post count | `ambiguous`; becomes `share_arrived` only when today is strictly beyond expected date plus broker window. |
| Any live observation | Positive fraction below one / at least one, below pre and no more than expected | `fractional_pending` / `share_arrived`. Other unmatched quantities are `processing`. |
| Current observation | Valid persistent sweep | Update latest state and append history together per position. A newer committed observation or sale during the read makes the late result `skipped`, including proposal-only reads. |
| Position / open | `mark_sold` with confirmed disposition | Terminal sold. First timestamp wins, even before any sweep. Subsequent sweeps cannot make it sellable. Trade is open if any position is unsold. |
| Arrived / original ticker | Scoped broker with named accounts | Group by observed quantity; automate sells whole shares only. Temporary symbols and scoped placeholders are refused by the router. |
| Arrived / blind | All ledger siblings arrived and one common positive quantity | One blind proposal for the per-account amount, never the aggregate. Unequal holdings refuse. Both planners keep explicitly empty destinations when sizing; Firstrade, TastyTrade, SoFi, Chase and Wells Fargo retain their empty account rows. This cannot detect an account that the upstream broker omits entirely. |
| Planned | Router `sell_arrived` | Proposal(s) only; still require execution. CLI `sweep --force` includes ambiguous rows in its report, not a placement. CLI trade sweeps persist except mock; MCP dry sweeps do not. |

The additive `rsa_execution_legs` and `rsa_position_sales` tables preserve existing rows; `sweep_state.sold_at` remains readable. The latter table only records a sale before the first sweep. **No broker-fill feed currently calls `mark_sold` automatically.** A visible position can belong to another trade and an accepted order can be open or partially filled. Do not use `is_open` as authoritative broker inventory. Correcting local eligibility cannot prevent the external holdings changing after a proposal is generated.

## 6. Process-local lifecycles and adapter boundaries

`brokers/{session_manager,registry,base,browser_utils}.py`, `interaction.py`, `tui/input_handler.py`, `enforcement/circuit_breaker.py`. **Invariant:** only a successfully initialized session is reusable; an unavailable read is not a zero balance. These process-local machines are not transaction locks.

| Machine / from | Event and guard | To / effect |
|---|---|---|
| Broker / enabled | Resolve operation bindings | Available or unavailable port. Unavailable brokers can be reported without dropping other ports. |
| Session / unseen | Acquire broker lock, recheck cache | Configured session, cached `None`, or remembered failure. Other waiters reuse the result. `InteractionRequired` propagates and is not cached. |
| Session / failed | Retry before / after 60 seconds | Re-raise cached failure / retry login. Shutdown closes owned clients and shared HTTP resources, then forgets sessions and failures. |
| Prompt / requested | Unattended / console / TUI | Raise `InteractionRequired` / wait on console thread / queue modal. Submit resolves active request, Cancel resolves empty, then advance. |
| Browser client / idle | Serialized trade | Ensure readiness then time the order operation. Closing invalidates the browser state. A transport timeout does not prove rejection. |
| Rate slot / idle or reserved | Broker operation | Reserve next start under lock, wait asynchronously. Webull paces individual requests instead. This is not mutual exclusion of submissions. |
| Cache / missing | Static lookup, read, expiry or capacity | Insert, promote on hit, remove on expiry, evict least recently used when full. No durable order decisions in this cache. |
| Retry / attempt | Transient error and attempts remain | Exponential wait then retry; success returns, permanent or exhausted errors propagate. Not a general license to retry placements. |
| Breaker / closed | Live failure streak reaches configured threshold | Open; refuse while cooling down. Live success or explicit reset clears state. Dry result does not alter the streak. |
| Breaker / open | `check` after cooldown | Reset to closed immediately. There is no exclusive half-open probe state. `is_open` alone does not advance the clock. |
| Optional subprocess port / disconnected | Connect / call / close | Session ready / result or exception / disconnected. The default engine constructs in-process ports. |

Adapter examples with distinct terminal semantics: `webull.ensure_token` distinguishes pending, verified, refresh-needed and unusable status; only verified state is reusable. `FidelityClient.trade` places at most one candidate and raises on an unresolved reply. `tradierTrade` repeats one quantity per login account and returns whether any succeeded. Chase distinguishes open, cancelled and full or partial execution; a partial result is not evidence of full liquidation. Public's sell-session refusal precedes submission, and fee observation is separate from placement. These distinctions are why a leg count must not be reported as a count of completed fills.

## 7. Admission, risk and loop controls

`enforcement/gate.py`, `orders/rsa_reader.py`, `execution/engine.py`, `rsa_domain/service.py`, `agentic/router/rsa_tools.py`. Dates below are continuous elapsed time, not a count of trading sessions. A local breaker cooldown never clears the durable global halt.

| Machine / from | Event and guard | To / effect |
|---|---|---|
| Account / unknown | Fresh account-specific observations | Only verified, eligible destinations remain. Missing cash or trade counts exclude the account. Unbounded fan-out cannot become a live proposal. |
| Eligibility / eligible | Competing buys for the same account | Recheck outstanding commitments under the admission lock. Refuse if combined reservations exceed available cash. A skipped sibling remains owed. |
| Reconciliation / observed | Multiple positions share one account and ticker | Use one newest account total, not one total per lot. Include later purchases. Conflicting same-time observations refuse. |
| Reconciliation / divergent | Beyond configured tolerance | Refuse. Only a single named interactive CLI buy can request a reasoned exception. It must leave an audit record before proposal and cannot supply missing evidence. |
| Proposal / issued | Router execute omits mode | Rehearsal by default; a live proposal rejects mode mismatch without consuming it. |
| Execution / accepted | Broker-confirmed fill arrives | Link by execution key and fill ID. Reject duplicate conflicts and excess quantities. Partial fills do not double-charge the original commitment. |
| Execution / accepted | Fill evidence is malformed or cannot be linked | The leg stays placed and says so. A `fill_unrecorded` event halts trading until an operator reset. |
| Risk / running | Consecutive broker errors, observed deviation or drawdown over configured limit, or missing configured fill reference | Shared global stop persists across restarts. No automatic reset. Other calls already dispatched cannot be recalled. |
| Risk / halted | Interactive operator review and reset | Record reset in the audit trail. New proposals and dispatches still require ordinary checks. |
| Trade loop / absent | First router sweep or sell plan | Create a durable generation. Count the attempt once, including a dry sweep. A dry sweep does not write position observations. |
| Trade loop / active | Further attempts or priced sell groups | Refuse after 30 attempts or 720 hours. Reserve group notionals in cents against the original daily-cap amount for the entire loop. A lower current cap tightens the limit. |
| Trade loop / stopped | Interactive local review with reason | Persist a review and start a new generation. Prior-generation observations cannot reserve its funds. |

Live orders require named dispatch and fill lookup (currently TastyTrade only). For cash accounts with zero pending cash, the broker's settled `cash-balance` is further capped by withdrawal availability and available trading funds. A working buy reserves its full limit until terminal evidence is recorded. Limits govern admitted notional, not commissions or guaranteed execution price.

Before another live plan or on `sync-fills`, replay tracked executions without `fill_complete`. Read their exact order IDs outside the writer lock. Verify account, order and leg terms, then append unseen fills under the lock. Only complete terminal evidence can close tracking. Lookup failures leave work pending and block planning. No background service polls while the app is idle. Never match an old receipt without a broker ID by price, time or ticker.

## Verification and maintenance

Use a disposable store with `PYTHON_DOTENV_DISABLED=1`, `SSG_DB_PATH`, `SSG_STATE_DIR` and `SSG_MCP_LOG_DIR` directed at scratch locations. Run `.venv/bin/python -m pytest -q -p no:cacheprovider` and the project's mypy check. Do not point tests at real brokers. When changing a writer, update the corresponding row and issue here, including the previous failing trace and a passing test. Reopen an issue if its regression fails; do not erase the original trace.

The initial focused tests failed in 31 cases before production changes. Two later regressions reproduced a real Fennel adapter swallowing a simulated timeout (`test_adapter_that_swallows_a_timeout_is_not_retried`: two simulated submissions before, one after) and a stale completion closing over a newly owed broker (`test_completed_subset_cannot_close_over_another_runs_new_debt`). Independent review extended SM-1 and SM-2. Each additional case failed before its correction:

| Test | Failing transition | Verified behavior |
|---|---|---|
| `test_known_result_follows_supersession_during_dispatch` (two cases) | Two recap edits while submitting orphaned the pending hold | Confirmed result is not repeated; definite refusal permits a later attempt. |
| `test_lazy_login_failure_never_reaches_dispatch_and_can_retry` | Login failure left a permanent hold before placement | Two login attempts, one simulated send. |
| `test_blind_adapters_keep_empty_dispatch_accounts` | A holding plus empty B looked like A alone | Firstrade and TastyTrade return B as empty. |
| `test_unrecorded_empty_sibling_blocks_a_blind_sale` | Router dropped zero balances before sizing | No proposal for the whole login. |

Local verification after the admission changes: 1,188 pytest cases passed (one third-party deprecation warning); mypy checked 188 files with no errors. The Linux verification gate ran the MCP suite in an isolated network namespace. The CLI mock rehearsal returned one simulated success and no placement. Offline tests cover independent connections, task interleavings and simulated interruptions, not real fills or power-loss recovery.
