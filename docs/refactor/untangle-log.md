# Untangle StockShotGun — decision log

Goal: /untangle-codebase, with Comments + Tests passes (Taylor chose both, 2026-11-17).
Branch: `refactor/untangle` off `ae62ae3`. Baseline: 707 passed, 5 subtests.
Dep graph tool: `bun scratchpad/depgraph.ts . [--modules]`.

## Baseline package graph (2026-11-17)

```
agentic -> brokers(2) enforcement(1) execution(3)
brokers -> cli_runtime(2) tui(3)          <- stable imports volatile UI
cli -> automation_recap(4) brokers(15) cli_runtime(7) enforcement(4) execution(2) rsa_store(2) signals(3) sweep(1) sweep_persistence(1)
enforcement -> cli_runtime(1)
execution -> automation_recap(1) brokers(6) enforcement(2) rsa_store(1) signals(4) sweep(1)
main -> brokers(5) cli(7) cli_runtime(1) setup(1) tui(2)
rsa_store -> sweep(1)
sweep_persistence -> rsa_store(1) sweep(1)
tui -> brokers(9) cli(1) cli_runtime(1) enforcement(1) order_processor(1)
```

## Problems (step 2)

### Audit 1 — API brokers (received 11:50; claims unverified until fixed)
- HIDDEN trade result tri-state: `None` = no creds AND some failures (public.py:170-180, webull.py:844); in_process.py:427 records non-False as placed → failed Public/Webull leg recorded "placed" (BUG candidate).
- HIDDEN blind brokers loop accounts internally, collapse to success_count>0; dead `failure_count` vars (tradier:33, tastytrade:36, public:192, firstrade:54, fennel:121, schwab:36, bbae:33).
- HIDDEN double rate-limit: in_process.py:259,:381 + every broker fn → extra full sleep per leg.
- HIDDEN 26-copy preamble (rate-limit, lazy session_manager import, get_session, "no creds, skipping" print, return None).
- HIDDEN per-broker session getters hand-roll _initialized/sessions protocol + hardcode session_key (registry session_key always name.lower()); NEEDLESS reach into manager privates (also tests test_fennel.py:34-51, test_fidelity.py:209-307).
- SPECIAL SELF_LOCKING_BROKERS={"Robinhood"} session_manager.py:22,81 + robinhood.py:512; `_get_env` cache only used by Robinhood.
- HIDDEN registry env_vars vs real reads (TASTY_CLIENT_ID unused; WEBULL_PROFILES → `if broker_name=="Webull"` patches cli/common.py:71, main.py:204).
- HIDDEN base.py:51-65 BROKER_LIMITS parallel table, silent 10/s default.
- SURPLUS BrokerConfig projection (base.py:165-205); RATE_LIMIT_DELAY/WINDOW, RetryableError, RateLimiter/APICache re-exports, APICache.clear, initialize_all_sessions dead.
- SPECIAL retry_operation retries everything; robinhood max_attempts=1 passthrough.
- NEEDLESS base.py _login_broker/_get_broker_holdings BBAE-only → move to bbae.py; they cause base→tui, base→cli_runtime.
- NEEDLESS brokers→tui (base:243, firstrade:260, sofi:398,439) for prompts; brokers→cli_runtime (base:22, session_manager:14) for exit code 7; cycle brokers→tui.config→brokers. SPECIAL firstrade.py:258 swallows NON_INTERACTIVE CliRuntimeError.
- NEEDLESS session_manager.shutdown assumes {"client"} shape of browser brokers.
- HIDDEN session payload shape not a protocol; session_manager_accounts duck-types dict+"account_ids".
- HIDDEN stale "only Fennel" comments registry.py:58-60,75-77, in_process.py:337-341,385-388.
- SURPLUS blind fan-out branches robinhood.py:273-294, fennel.py:116-131 (only tests).
- NEEDLESS broker_functions_map resolves trade fn only for membership test (cli/common.py:63, main.py:428).
- HIDDEN TradeFn/HoldingsFn/ValidateFn copied registry.py:307 + in_process.py:40.
- HIDDEN Position dict hand-built 9x, diverged (raw vs float, cost_basis per-share vs total, empty = None/{}/{acct:[]}, case-sensitive filter in tradier/tastytrade/bbae).
- HIDDEN webull `profile:account` key convention known by main.py:104, holdings_view.py:32.
- HIDDEN validate error truncation 11 copies + engine.py:1370.
- HIDDEN firstrade sub-$1 rewrite copied trade vs validate and diverged (sell LIMIT only in trade).
- HIDDEN order construction copied trade/validate in tastytrade, schwab, bbae; auth headers rebuilt 10x.
- SPECIAL public 401 refresh-retry ineffective, triplicated.
- HIDDEN tokens dir resolved vs cwd in most modules; base.PROJECT_ROOT only used by robinhood.
- HIDDEN load_dotenv at base import → env-read order dependency.
- NEEDLESS lazy imports of session_manager/rate_limiter (cycle vestige); relative vs absolute import mix.
- SURPLUS bbae _NAME/_SESSION_KEY; webull dead profile fallbacks (244,304,492,675,225,669).
- NEEDLESS main.py:240 imports webull._load_token.
- HIDDEN per-account outcome only on stdout prints; broker_event used only by browser brokers.
- COMMENT restating: base ~8, session_manager ~6, tradier ~12, public ~28, fennel 3, firstrade 2, tastytrade 2, schwab 2.
- (see audit 2 below for RSA)

### Audit 5 — RSA domain (received 11:51; code-read only)
- HIDDEN two sweeps diverged: engine.run_sweep 463-632 vs sweep.py:194-311 + cli/sweep.py:239-260 (engine lacks {ticker}D fallback, serial fetch, ignores position account_id, allows per-position pre_qty).
- HIDDEN 4 holdings-qty extractors (sweep._normalize_holdings/_sum_position_quantity, engine._coerce_qty 190-216, engine._accounts_holding 302-351, cli/sweep._sum_holdings_quantity 53-67). INFERRED BUG: _coerce_qty returns 0 for real {acct:[{symbol,quantity}]} shape → run_sweep all PROCESSING. VERIFY.
- HIDDEN store path 3 ways: DEFAULT_RSA_STORE_PATH==DEFAULT_AUTOMATION_STORE_PATH (engine 46-47), two engine fields 378-379, main.py:560 literal --db-path default bypassing SSG_DB_PATH.
- HIDDEN one SQLite file, two store classes each with own connect/CREATE; FK pragma only in RsaStore.
- HIDDEN ratio parsing 5x (sweep.py:120, nasdaq 31/45-58, finra 39/42-57, recap 194, 256); reverse check 2x.
- HIDDEN 3 MM/DD date resolvers (recap 96-137, cli/common 273-307, cli/sweep 41-50); lossy ISO→MM/DD in promote_calendar_signal.
- HIDDEN scan orchestration copied cli/signals.py:30-106 vs engine 717-756.
- HIDDEN trade/position serialization 3x (sweep_persistence 9-39, engine 423-461, cli/status 17-36); persist copied; status_summary copied+diverged (sweep 160-175 vs engine 565-584).
- HIDDEN classify→profile→resolve call order known by callers; UNKNOWN_PROFILE lookup 4x; stale details text after ambiguity resolve (sweep.py:362/388).
- HIDDEN account placeholders "", "primary", "---", "default"; persist drops unmatched silently.
- HIDDEN mark_sold never called in prod → trades never close; re-buy refused as duplicate (engine 1235). BUG candidate.
- HIDDEN CLI automate uses legacy 2-tier parse_chat_recap/record_recap; engine recap_ingest 4-tier → divergence.
- HIDDEN Protocol copies of SplitFiling/CalendarSignal in automation_recap 291-317.
- HIDDEN create_trade/add_position commit separately → non-atomic record_rsa_trade.
- HIDDEN CONTEXT.md/ADR 0002 drift (lazy discovery vs buy-time positions; stored statuses).
- HIDDEN backfill script depends on audit-log + execute_order shapes, fans out by today's holdings.
- HIDDEN BROKER_PROFILES (no Fidelity), BROKER_ALIAS_MAP, mock samples cli/sweep 76-89 — per-broker tables outside registry.
- NEEDLESS rsa_store/sweep_persistence import sweep just for SweepStatus; cli/automate imports cli/sweep privates; cli/common.resolve_split_ratio raw SQL 328-351; cli/sweep mutates args 179-187; mock fixture in prod handler 70-92; finra imports nasdaq DTO; automation_recap = parser + 8-table store of 2 concerns; engine hosts ~11 RSA methods; BrokerSplitProfile judgment fields belong in skill.
- SURPLUS parse_chat_recap wrapper; research/tba getters+promote unused in prod; _today_mmdd; AutomationRecapStore.db_path; signals/__init__ re-exports; engine 448-455 key guards; 602-605 can't-fail; 479 re-import; sweep_broker re-parses ratio; `if not parts` x4; getattr automation_store_path; sweep_persistence shallow; fractional_intermediate/round_up_expected unread; backfill script one-off (keep unless verified).
- SPECIAL IntegrityError pass dedupe + 3 dedupe idioms; D-suffix failure swallowed as SUCCESS; unparseable qty→0; auth detection by exception substring; traceback outside except; sweep.py:296/301 zip misattribution BUG; clearing=="apex" literal; in-band {"_error"} sentinel; except Exception around parse_ratio; resolve_split_ratio swallows DB errors; edgar retry legit.
- ROOT: (1) no RSA service layer — CLI and engine both reimplement; (2) no typed holdings contract at broker port; (3) one DB across 2-3 stores + 3 path sources; (4) per-broker data outside registry; (5) no SplitRatio/date value objects; (6) AccountId unmodeled; (7) lifecycle transitions unwired. Proposed rsa/ package: model, db, ledger, recap, sweep (pure), sources/, service.

### Audit 4 — CLI/main/TUI/setup (received 11:52; some live-probed)
- HIDDEN BUG(verified by agent) `stockshotgun` shim discards main() return → exit 0 always; unused `import os`.
- HIDDEN main.py:58-73 known_actions copy missing webull-token/fidelity-login → command:null.
- HIDDEN BUG(verified) batch refusal set batch.py:145 + run_cli order → `fidelity-login --from-file` runs batch.
- HIDDEN --account policy in 3 places (_ACCOUNT_AWARE_ACTIONS, parser, _reject_unhonored_account).
- HIDDEN _add_shared_cli_args adds per-command flags to all subcommands (accepted & dropped).
- HIDDEN --db-path literal default vs SSG_DB_PATH → split DB (same as audit 5).
- HIDDEN capture_rsa_trade only trade+batch; automate + TUI buys never write ledger.
- HIDDEN 5 orchestration copies (trade 119-358, batch 175-406, automate 202-450, tui app 38-178, 478-547, 619-688), diverged on 6 behaviours.
- HIDDEN trade.py inline copy of extract_discovery_skips; 5 validate_functions dict copies; 6 invalid-broker loops; default broker set 2x; _missing_env_vars vs _credentials_present + Webull special 2x.
- HIDDEN except Exception around initialize_selected_sessions mislabels exit 7 as AUTH failure (5 sites).
- HIDDEN cli_response_fn 3 copies, summary 2, skipped-list 6, DRY RUN string 5.
- HIDDEN holdings formatter main.py:100-145 vs tui/holdings_view.py:25-70 diverged.
- HIDDEN tui config.PALETTE unused vs inline palette (missing "header"); RESPONSE_BOX_HEIGHT unused.
- HIDDEN setup.py all_brokers 258-330 second env-var table, drifted (CELL_PHONE_LAST_FOUR unread); .env cwd-relative vs PROJECT_ROOT; .env rewrite erases non-broker vars (DATA LOSS risk).
- HIDDEN TUI status machine "authing"/"timed-out" never set; status stuck "queued"; on_broker_status_update no callers.
- NEEDLESS 9 module-level broker_functions_map() calls; main imports tui eagerly; non-interactive policy as tui module global + builtins.input patch; main health reaches webull._load_token; tui/broker_auth reaches sofi/chase/wf privates; resolve_split_ratio raw SQL; app.py urwid private monkeypatch while widgets.AsyncioEventLoop unused; tui imports robin_stocks; batch _validate_batch_orders unused `parser`; main imports _private names.
- SURPLUS gate_error_to_exit_code const 2; reset_engine unused; tui/session_cache unused+wrong; current_broker never set → order_processor.py dead; MemoryEfficientResponseStorage, MAX_RESPONSE_HISTORY, ResponseBox.set_height, AsyncioEventLoop, BROKER_FUNC_CONFIG dead; app.py:743 reimport; setup non_interactive branch unreachable; repeated set_defaults; has_trade/has_holdings always true; print_holdings async no await.
- SPECIAL Webull ifs (main 204,438-445,479-492; common 71); BROWSER_AUTH_BROKERS + if chain; setup "optional" substring; TastyTrade if; SSG_ legacy fallback; setup unknown broker → SUCCESS; automate dry-run uses default_qty; automate holdings failure swallowed; except ImportError on in-repo module; resolve_split_ratio swallows; tui _progress swallow; spinner loop; toggle found by label; holdings uses first broker only.
- ROOT: (1) no command table; (2) no shared execution service above engine; (3) per-broker capabilities not on BrokerSpec; (4) config has no owner; (5) eager registry resolution; (6) interaction port in UI package; (7) error contracts unstated; (8) TUI dead weight.

### Audit 2 — browser brokers (received 11:52)
- HIDDEN None=skip recorded as ok (sofi:633, chase:1124, wf:1175, fidelity:1676).
- HIDDEN ambiguous outcomes returned False (sofi 597, chase 1051/866 timeout, wf 1081/696); only Fidelity has FidelityOrderAmbiguous.
- HIDDEN holdings None for both empty and failure (sofi 796/801, chase 787/1115, wf 680/1166) → _coerce_qty 0 shares hazard.
- HIDDEN env DRY_RUN in chase 916 / wf 1042 returns True on live engine call.
- HIDDEN sofi/chase/wf fan out accounts internally; fidelity accounts[:1] scaffolding.
- SURPLUS double rate limit in browser wrappers.
- HIDDEN fidelity "configured" = jar OR env vs health env_vars.
- HIDDEN chase/wf: identical __aenter__/__aexit__/_ensure_authenticated, trade() shell, module wrappers, session builders (unused username/password keys); human-wait > 120s trade timeout; cleanup drift; account cache drift; logging account ids/balances (SECURITY).
- SURPLUS chase dead helpers 722-844 (_find_button, _mds_*, _wait_for_hash).
- HIDDEN chase selectors duplicated in JS fallback; JS value set reimplements fill_field.
- SPECIAL chase fixed sleeps; double traceback; synthetic CASH row; break on first account error.
- SPECIAL BUG wf:987 split("\\n") literal → preview error detection dead.
- HIDDEN wf 4 logged-in predicates (AND/OR); overview URL 3x/2 variants; fabricated Default Account; swallowed excepts; fallback selectors only on raise; magic values; 10 sleeps; phone_suffix unused; docstring wrong 692.
- HIDDEN sofi/fidelity cookie flatteners 2x; jar persistence repeated, chmod only fidelity; sofi hardcoded UA vs impersonate; header builders 2x; _cached_cookies never invalidated; cookie None filter only in holdings; 3 auth predicates (298 unbackstopped); apexAccountId vs accountId; market→limit ±0.01 copied sofi/wf.
- NEEDLESS sofi imports tui; tui/broker_auth privates; getters mutate session_manager privates.
- SPECIAL sofi swallow 279; sleeps 305/453; CSRF cookie names; traceback prints; 37 bare prints.
- SURPLUS fidelity _mint_conf_num, _is_authenticated_url, list_accounts, fidelityGetOrderStatus (test only), dict-harvest seam, unused session keys, accounts[:1] loop scaffolding.
- HIDDEN fidelity _order_outcome copies _confirm_*; 2 harvesters diverged (no lock, no chmod); save_ctx overwrites trade token (BUG: positions re-harvest drops trade_csrf_token); docstrings contradict (no re-harvest after POST false; confNum ours false); trade_token validates 3x/order; reload-cookies convention; ctx null check; get_quote swallows; _account_ids_override getattr; "F" twice; fidelityValidate all-optional for TUI.
- SURPLUS browser_utils DEFAULT_USER_AGENT dead; BROWSER_PATH helium default; poll_for_condition / wait_for_ready_state swallow & silent timeout; HEADLESS 4 readers/2 defaults; ~15 select-first copies.
- scripts/fidelity_* copy fidelity.py; preview_probe + trade_capture research spikes done.
- ROOT: typed result; engine fan-out; BrowserBrokerClient base; JarStore; operator prompt port; HEADLESS/DRY_RUN resolved once; rate-limit+configured in one layer; fidelity consolidation.

### Audit 3 — execution/enforcement/agentic (received 11:52)
- VERIFIED BY ME (code read engine.py:190-216): _coerce_qty returns 0.0 on {acct:[{symbol,quantity}]}. Callers: run_sweep (539) and reconciliation prefetch (138) → MCP sweep always PROCESSING, sell_arrived never sells, reconciliation always observed=0.
- VERIFIED BY ME in_process.py:427: only `False` fails; None → ok.
- HIDDEN expand_blind_account_legs → sell_arrived real ids → in_process guard rejects non-primary on non-scoped spec → expanded positions unsellable.
- HIDDEN USD estimate 4 places; market order ref_price 0 → per-order cap passes $0, usd_amount None skipped by daily cap → market orders bypass both caps (SAFETY BUG).
- HIDDEN "primary" placeholder 7+ sites; engine.py:143 observed qty only under "primary".
- HIDDEN account_scoped_trade from registry.get in engine 1488 vs spec in in_process.
- HIDDEN BrokerMCPSpec copies BrokerSpec; validate_fn resolved never read while 5 adapters build validate_functions.
- HIDDEN _CREDENTIAL_KEY_STEMS + sanitize_holdings vs telemetry._redact copies.
- HIDDEN execute_order dicts built 6x + PlaceResult↔dict 3x; no typed ExecutionResult (ADR claims one).
- HIDDEN sell_arrived second propose path (skips discovery/untargetable/prefetch).
- HIDDEN rsa_store_path vs automation_store_path; 4 state-location env vars, relative defaults.
- HIDDEN _env_float/_env_int copies; SMOKE flag 2x; Null provider constants 2x; production provider permissive → filter_eligible_accounts no-op.
- HIDDEN --force-reconcile message for nonexistent flag; stored_qty_by_account/force_reconcile never passed.
- HIDDEN agentic/cli exit policy vs ExitCode; GateError default vs gate_error_to_exit_code.
- HIDDEN subprocess mode breaker/audit per process (latent); _extract_dict {} on error.
- HIDDEN many stale docstrings (Fennel-only, v0.1, ADR 0006 ExecutionResult/isolation).
- NEEDLESS engine hosts signals/EDGAR CRUD (634-894) + RSA ledger/sweep (415-632, 896-1278); enforcement.errors imports cli_runtime; isinstance prefetch special; breaker._states private; UI strings in core; logged_tool "router.*" names; PlaceResult in in_process not ports; GateDecision dual meaning; 3 error channels; agentic/cli is a CLI in transport pkg.
- SURPLUS router/_server re-exports, _base re-exports, run_smoke, agentic/_telemetry shim, Router aliases, BrokerMCPServer alias, gate_order passthrough, _cmd_dry_run dup, BrokerPort single impl (Subprocess test-only), fill_qty/fill_price, logged_tool(broker=), _initialized, force_reset, current_broker, engine 479, agentic/brokers/* untracked dirs.
- SPECIAL load_all_broker_specs swallow; _discover_accounts drops; prefetch discards; _error sentinel; unknown status continue; progress_fn swallow; telemetry swallow; ImportError→primary; env parse silent default; threshold or env 0 bug; audit tail skip; "all" sentinel; trade_result is False; type: ignore; dry-run token optional; PDT 4.
- ROOT: god-class engine; no canonical holdings model; account identity magic string + capabilities not on port; no typed result/error; migration scaffolding left; USD limits computed by callers; ad-hoc env config; enforcement→cli + sync provider.

### Audit 1 root causes
- ROOT CAUSES: (1) no typed result contract; (2) account fan-out inside brokers not engine; (3) session lifecycle reimplemented per broker; (4) preamble copied, engine repeats rate limit; (5) BrokerSpec missing fields (rate_limit, alt creds, capabilities, tokens dir); (6) brokers depend on UI for prompts → inject prompt callable raising InteractionRequired.

### Audit 6 — tests (received 11:55)
- INTERNALS ~23 files import via shims (agentic.router.Router, agentic._base.BrokerMCPServer); agentic/_telemetry test-only shim; _base re-exports _default_single_account for one test; _server gate_order re-export dead.
- INTERNALS/SEAM goldens patch module globals get_engine/session_manager/BROKER_FUNCTIONS (~64); private handler entry points; SEAMs: _run_signals fetchers, agentic.cli run(router=), engine fetcher fields, telemetry reset/configure, from_all_brokers(core=,provider=), fidelity_interactive_login(headless).
- INTERNALS test_account_blind_expansion grafts private method, pins _coerce_qty quirk; propose golden patches gate_order signature; private _discover_accounts, breaker._states; tui_broker_auth mocks client privates; broker private helpers.
- STATIC text freezes: test_f5_v03_wiring, test_main_py_gating, test_f5_v04_router_execution (dead symbols + counts), test_cli.py:175 literal, test_tui_broker_auth TuiUsesTheSharedListTest, inspect.getsource closures. KEEP: test_execution_layering, test_credential_boundary, test_plugin_package, registry SDK isolation.
- DUP 5 stub engines (**kwargs, no signature check); loop tested 4x; scan tested 2x; tool registration 5x; harness boilerplate (_fake_spec 9x, EnforcementCore 26x, Router 25x, _run 10x, sys.path 23x).
- CANTFAIL test_parity_with_broker_config, test_keys_match_spec_names; MIRROR test_enabled_subset_of_all; automate golden :306 asserts own mock; tui_broker_auth :56; fidelity :74; telemetry :175; preflight_integration fake validators never called; test_sweep:49 stale 12-broker list (Fidelity gap); hardcoded inventories (router :300, tui_broker_auth :30, broker_mcp :290, flag_scope UNHONORED); webull _recompute mirrors _sign; robinhood _ORDER_RETRY_ATTEMPTS; importorskip stale; sleep-based TTL test; conftest blocks finra/edgar not nasdaq.
- conftest: sub-conftests redundant → verify.sh mypy clash; no pytest config; pytest-asyncio unused.
- No coverage: cli/sweep, tui (except submit), setup, bbae/firstrade/schwab/tastytrade/tradier trade/holdings.

## Fixes (step 3) — redesign from first principles

Requirements the design never accounted for (read off the special cases): a broker leg can be placed/not placed/ambiguous/skipped; "no holdings" ≠ "couldn't read holdings"; logins sometimes need a human but the process may be unattended; some brokers have alternative credential sets, interactive auth, browser sessions; RSA is its own domain with one database; several surfaces (CLI, TUI, MCP, agent CLI) submit the same orders.

- **R1 Broker contract (`brokers/contract.py`)**: `TradeOutcome{status: placed|not_placed|ambiguous|skipped, reason}`, `Position(symbol, quantity, cost_basis, current_value)`, `Holdings = dict[account_id, list[Position]]`; holdings failure raises `BrokerError`. InProcessBroker normalises legacy returns at one point; brokers migrate to return the types. Solves: None-as-placed, False-for-ambiguous, holdings-None-as-0, 4 qty extractors + _coerce_qty bug (sweep PROCESSING forever, reconciliation inert), Position divergences, validate None-means-pass, dead failure_count, truncation copies, `_error` sentinel, webull profile:key convention (account key is opaque, display split owned by one formatter).
- **R2 Engine adapter owns the call preamble**: InProcessBroker rate-limits once, fetches session, returns SKIPPED when absent; broker fns lose the 26-copy preamble. Solves double rate-limit, skip-print drift, lazy-import vestiges. Holdings for CLI/TUI go through engine (one path).
- **R3 Session manager owns lifecycle**: `get_session` does lock + init-once + None; broker getters become `login(session_manager)` returning payload or None. Solves hand-rolled _initialized protocol, SELF_LOCKING_BROKERS, `_get_env`, private reach-ins, hardcoded session keys.
- **R4 BrokerSpec carries every per-broker fact**: rate_limit, credential alternatives (required + optional + alt sets), interactive_auth kind, sweep processing window/clearing, aliases. Delete BrokerConfig, BROKER_LIMITS, setup `all_brokers`, BROWSER_AUTH_BROKERS, Webull/TastyTrade/Fidelity/SoFi `if name ==` chains, BROKER_ALIAS_MAP, BrokerMCPSpec copy; engine resolves validate fns itself (5 validate_functions copies go); one "configured" predicate.
- **R5 Interaction port (`interaction.py`, below brokers/cli/tui)**: async `ask(text, secret=False)`; mode set once per process; unattended → raises `InteractionRequired`; CLI maps to exit 7; TUI installs its modal. Removes brokers→tui, brokers→cli_runtime, builtins.input patch, firstrade swallowing exit 7. `GateError` gets its own reason, exit mapping lives in cli → removes enforcement→cli_runtime.
- **R6 One config owner (`settings.py`)**: project root, .env path, tokens dir, db path (SSG_DB_PATH + CLI default), state/log dirs, HEADLESS. Fixes split DB under SSG_DB_PATH, cwd-relative tokens/.env, setup erasing non-broker vars (preserve unknown lines).
- **R7 `rsa/` package with one service**: model (SweepStatus, SplitRatio, placeholder account), db (one connection/schema), ledger (RsaStore), recap (parser+store), signals sources, sweep (pure classify + fan-out), service (record_trade, sweep_trade, scan_sources, ingest_recap, status). Engine RSA/signal methods delegate; CLI sweep/signals/status/automate call the service. Solves two sweeps, two scans, 3 serialisations, 2 persist loops, 5 ratio parsers, store-path duplicates, execution→rsa/signals imports, automate 2-tier divergence, cli/common raw SQL.
- **R8 One order-submission flow for all surfaces** (`cli/common.submit_orders` or engine-level): init sessions → validate → propose all → execute → typed result → ledger capture for every buy. trade/batch/automate/TUI become renderers. Plus a **command table** in main.py (name→handler, own args, honors_account, accepts_from_file). Inline main.py commands move to cli/. Solves 5 orchestration copies, ledger gaps, known_actions drift, --from-file hijack, accepted-and-dropped flags, shim exit code.
- **R9 Delete migration scaffolding & dead code** (aliases, shims, order_processor, dead TUI state/widgets/config, dead broker helpers, BrokerPort-only-for-tests?, gate_order passthrough...). Tests repointed to canonical names.
- **R10 Browser brokers**: shared `BrowserBrokerClient` base (chase/wf) + one cookie-jar store; fidelity consolidation (one harvester, merging ctx writer). Fix wf literal "\\n" split as part of it.
- **Out of scope for silent change (needs Taylor)**: market orders bypass $ caps (ref_price 0) — consolidating the estimate is structural, but requiring a quote changes trading policy. mark_sold never written by sell path. Account fan-out inside blind brokers vs engine (live-only verifiable).

Execution order (each phase: tests green + commit): P1 R9 dead code → P2 R6 → P3 R5 → P4 R4 → P5 R3+R2 → P6 R1 → P7 R7 → P8 R8 → P9 R10 → P10 comments → P11 tests → P12 verify loop.

## Progress
- P1a ✅ dead code in tui/brokers/browser brokers/cli/agentic (commit after ae62ae3). Kept `CircuitBreaker.force_reset`: ISA ISC-43 names an operator reset; the command that calls it is missing, not the primitive.
- Note: untracked `src/agentic/brokers/*/__pycache__` and `src/logs/*.json` are local junk (not in git); deletion was permission-denied, left for Taylor.
- P1b ✅ back-compat aliases/shims removed (Router, BrokerMCPServer, agentic/_telemetry, re-exports); deleted text-freeze test_static_cli_uses_router.
- P1c ✅ gate_error_to_exit_code → GateError.exit_code; small dead code.
- P2 ✅ settings.py owns .env/tokens/store/state/log paths, project-root anchored. engine.store_path single field. CLI --db-path defers to SSG_DB_PATH. setup preserves unknown .env keys (set_key). Parity: only --db-path help text differs.
  - Deferred to P8: buy path's ledger write uses engine.store_path, ignoring an explicit --db-path on buy/sell (submission flow will carry the context).
  - HEADLESS readers (4, two defaults) deferred to P9 (browser brokers).
- P3 ✅ interaction.py port. brokers→tui, brokers→cli_runtime, enforcement→cli_runtime, tui→cli_runtime edges gone. Exit-7 regression test added (fails on old code). MCP servers unattended (behaviour change, safety). GateError(Exception).
- P4 ✅ BrokerSpec owns: rate_limit (BROKER_LIMITS gone, unknown name fails loudly), credentials + alternatives (BrokerConfig gone, Webull credential ifs gone), setup prompts (setup table gone; CELL_PHONE_LAST_FOUR dropped; SSG_ fallback dropped), authenticate hook (BROWSER_AUTH_BROKERS + TUI if-chain + private reach-ins gone), health hook (main.py Webull branch gone). WELLSFARGO_PHONE_SUFFIX no longer prompted (never read; param removed in P9).
  - Kept per advisor: sweep BROKER_PROFILES + recap aliases stay in the RSA domain (P7), with a registry-completeness test.
- P5 ✅ R3: manager owns session lifecycle (getters = plain login). R2: registry wrapper = session lookup + skip + one rate-limit slot; 26 preambles + 35 limiter calls gone; broker fns take session first.
  - BUG FIXED: None (skipped / bailed) was recorded as placed and fed RSA ledger capture.
  - Spec now matches code: TASTY_CLIENT_ID optional; Fidelity configured by jar (fidelityHealth).
  - Remaining R1 work: holdings Position contract + _coerce_qty; ambiguous outcomes (Chase/WF timeout after submit returns False).
- P6 ✅ R1 holdings: brokers/holdings.py reader; _coerce_qty bug fixed (MCP run_sweep/sell_arrived now see real shares); holdings {} vs raise contract across 13 brokers; Chase/WF swallowed errors now raise.
  - OPEN (Taylor): reconciliation gate has no stored-qty source; prefetch removed (outcome unchanged: never fires). Wire ledger qty or delete gate. ISA ISC-41 claims functional.
  - Remaining: ambiguous trade outcomes (Chase/WF post-submit timeout → False) — only Fidelity raises; sweep.py/cli/sweep helpers still own parsers (R7).
- P6b ✅ Chase/WF trade wrappers no longer turn exceptions (incl. post-submit timeout) into False.
  - Not changed (live-only verifiable): Chase client returns False for an order left OPEN; WF returns False on "no clear success confirmation"; SoFi returns False on an exception mid-POST. Each is an ambiguous outcome reported as not-placed.
- P7a ✅ RSA modules moved into src/rsa_domain/ (ledger, sweep, sweep_persistence, recap, signals); docs paths updated. Name avoids PyPI `rsa`.
- P9 (part) ✅ WF "\\n" split bug; WF login predicates one marker set; BrowserBrokerClient base (Chase/WF); WF account cache cleared with browser; phone_suffix dead param gone; Fidelity ctx writers merge (trade token no longer dropped); one HEADLESS reader; jars chmod 600 everywhere.
  - Left (live-only): SoFi hardcoded Windows UA on curl_cffi impersonate; Fidelity two harvesters / trade_token validation 3x per order; Chase/WF fixed sleeps; sofi 37 prints.
- P8a ✅ launcher passes exit codes; --from-file checked first and allowed only with buy/sell (fidelity-login/webull-token --from-file ran a batch); parse-error envelope derives action names from the parser.
- P8 misc ✅ enforcement.limits.leg_usd (6 copies); execution/redaction.py (2 copies of credential stems); settings.env_number (3 copies; breaker `threshold or env` zero bug); PlaceResult moved to ports.py.
- P7b ⏳ delegated (Opus, isolated worktree): one rsa_domain service for sweep/scan/recap/ledger/status; engine + CLI become adapters.
- P8b: see entry below.

## OPEN for Taylor
1. Reconciliation gate: no caller supplies a stored ledger quantity, so it can never fire (prefetch removed, outcome unchanged). Wire RSA ledger qty into it, or delete the gate and ISC-41?
2. Market orders are valued at a $0 reference price, so they never count toward SSG_MAX_ORDER_USD / SSG_MAX_DAILY_USD. Require a quote for market orders (would reject when no quote)?
3. RsaStore.mark_sold is never called by the sell path, so every RSA trade stays open and an identical re-buy after a completed sell is refused as a duplicate. Mark sold on a filled sell_arrived execution?
- P7b ✅ merged (12 agent commits + merge): rsa_domain/service.py (RsaService) owns sweep (ledger + ad hoc), signal scan, recap ingest, trade recording, status, split terms; ratio.py + dates.py single parsers; store owns split-terms SQL; automate ingests all 4 tiers; one sweep core (sweep_persistence.py deleted); record_trade transactional. 768 tests.
  - Parity: mock sweep now gives every broker 1 share (old hand-kept mock table gone); automate ingestion reports new_research/new_tba.
  - OPEN (agent): sell_arrived proposes only legs held under the trade ticker; D-symbol arrivals listed under not_proposed (selling as {ticker}D would bypass a freeze on {ticker}). Taylor's call.
  - Left: failed D query reads as success with a note; run_sweep does a 2nd holdings call per zero-share broker (browser brokers launch twice); auth failure still detected by substring.
- P10 (part) ✅ comments pass (Sonnet): brokers/, enforcement/, execution/ (except engine.py), agentic/, rsa_domain/, settings, interaction, setup. ~280 restating comments removed; stale docstrings fixed (no-credentials None lines, account-scoped history, gate_order callers, Robinhood session shape). Verified diff is comment/docstring only; 768 passed. Remaining for comments: engine.py, cli/, tui/, main.py after P8b.
  - Also ambiguous-as-not-placed: bbaeTrade catches every exception and returns False (joins SoFi/Chase OPEN/WF no-confirmation).
- P8b ✅ (Opus, isolated worktree) one order-submission flow, `cli/submission.py`: sessions → pre-flight → propose every order → execute → RSA ledger for each placed buy → typed `Submission`. trade/batch/automate/TUI only build `Order`s and render; `cli.common.submit` is the CLI adapter (gate refusal exit 2, execute-time rejection exit 6 with completed results). The surfaces differ in one stated policy, `stop_on_rejection` (CLI stops, TUI continues).
  - Engine owns validate fns (`ExecutionEngine.validators`); 5 `validate_functions` maps gone. `engine.read_holdings` public (the flow's ledger write uses it).
  - 9 import-time `broker_functions_map()` snapshots gone; broker fns resolve at the call site; one `check_brokers` (enabled; setup/health pass every registered broker); `main` imports the TUI lazily (subprocess test).
  - TUI statuses from outcomes (`tui/broker_status.py`, pure); never-set authing/timed-out states, spinner task, retry-timed-out button, `on_broker_status_update` removed.
  - `--account`: one table drives the subparser declarations and the guard; `main` is the single guard call site.
  - Tests: one `tests/engine_fake.FakeEngine` (signature-parity test vs the real engine) injected via `Brokerage`; goldens rewritten onto it against the old code first, then the code moved under them. Text-freeze tests (f5_v03, f5_v04, main_py_gating, two getsource tests) replaced by one invariant: only `cli/submission.py` calls `propose_order`/`execute_order`. Autouse `SSG_DB_PATH` per test (a buy test had written to the default store).
  - Bug fixes: ledger capture for automate + TUI buys; buy/sell ledger goes to `--db-path`; automate `--dry-run` sells read real holdings (was `--default-qty`); trade ticker upper-cased like batch.
  - Finding: the trade zero-leg discovery guard could not fire: with every broker dropped at discovery the real gate raises "no eligible accounts after settled-cash/PDT filtering" at propose (exit 2), so the discovery reasons are lost behind a settled-cash message. Pinned against a real engine; guard deleted.
  - Ledger rows are written after the execute loop (in `finally`), under split terms read before the first execute: between executes they aged the remaining 300s proposals and lost the ratio once automate marked the signal.
  - Output changes (data keys unchanged): progress lines are one vocabulary for every surface (`executing proposal …`, `✓ Broker: placed`, `✗ Broker: reason - detail`, `[discovery] ⚠ … skipped for BUY 1 T: …`, `[preflight] ⚠ …`), without the old `[batch]`/`[automate]` prefixes, and trade's JSON `messages` now carries them (and preflight lines); all-preflight-failed envelopes carry those lines in `messages` (was `[]`); gate-refusal error text is `Order rejected by enforcement gate (…)` with one `details` shape for trade/batch/automate (adds `order_count`/`price`, drops automate's `automation`); execute-rejection `details` gain `completed_results`/`completed_orders` on trade too; batch summary title `Total Results` (was `Batch Results`), automate now prints the summary in text mode; trade text header is one line; TUI status states are queued/placed/failed/skipped.
  - OPEN (Taylor): CLI aborts a run at the first execute-time rejection, TUI continues past it. Kept as an explicit flag; unify or keep?
- Note (2026-11-18): the entries above name paths and names that later moved. `cli/submission.py` is now `orders/submission.py` (bd9a9dd); `render_execution_result` lives there, not in `cli/common.py`. The `_run_*` handlers and `_raise_parser_error` are now public (`run_sweep`, `run_signals`, `run_status`, `run_batch`, `run_automate`, `raise_parser_error`).
- Round 3 ✅ (Opus, isolated worktree; third independent audit). Agent CLI joined the one submission flow (`propose_orders` / `execute_stored_proposal` / `submit_orders`; ledger write on execute; `cli_runtime` exit codes; errors are not refusals). Dry-run legs no longer reset the circuit breaker. Pre-flight reasons normalized only in the engine; one progress sink. `OrderOutcome` keeps the typed `ExecutionResult`. Per-command CLI flags declared only by their commands. One holdings display (`brokers.holdings.account_display` / `position_display`). Automate's signal queue through `RsaService`. Test-only store methods deleted (tests seed via `harness.seed_trade`). Robinhood output redirect is a `BrokerSpec.redirect_output` hook (TUI imports no SDK). `"all"` broker sentinel, `validate_leg_for_execute`, Fidelity research probes deleted. Backfill script repaired.
- Round 4 ✅ (Opus, isolated worktree; fourth independent audit).
  - BUG FIXED (oversell): `automate` sized a stock-back sell as the broker total across every account and sent it with no account, so the engine fanned an account-scoped broker (Robinhood, Fennel) out to every account with the total on each leg, accounts holding none included. Holdings become per-account sell legs in one place, `execution.sell_plan.scoped_sell_legs`, used by `automate` and by `plan_sell` (`sell_arrived`). A trigger is marked executed only once every named account placed (was: once the broker placed any leg). Pinned through a real engine as well as the fake: holdings account ids are the ids discovery accepts.
  - Blind brokers unchanged: one blind sell of the broker total (OPEN, below).
  - Sessions: `orders.shared_engine` is the one door (`init_live_sessions` / `shutdown_sessions`) for CLI, agent CLI, TUI and main. `run_tui` awaits `shutdown_sessions` in its own loop before closing it; the fresh-`asyncio.run` fallback and main's loop-free `cleanup()` net are gone (`shutdown_sessions` forgets the sessions it closed).
  - Chase / Wells Fargo holdings: pure row parsers (`chase.parse_position`, `wellsfargo.parse_holdings_table`). An unreadable dollar field reads None and keeps the row; an unreadable quantity raises (was: the whole row dropped silently either way).
  - One way to count an order run: `Submission.results()`. `tally` and `aggregate_execution_results` deleted; `render_execution_result` refuses a rejected execution (its 0/0/0 read as SUCCESS). An execute-rejection's `completed_results.skipped` now counts the completed orders' skips (was always 0).
  - `holdings` (CLI and TUI) reads every selected broker, one at a time (only the first was read). Read per broker through `engine.read_holdings`, not `engine.get_holdings`: the latter stringifies exceptions, so an unattended login would lose exit 7, and it logs brokers in concurrently. JSON: one `--broker` keeps the envelope it always had (`data.broker` + that broker's holdings); several give `data.brokers` + `data.holdings` keyed by broker (additive: several brokers were never read before).
  - `main`: the TUI opens on `not (args.action or args.from_file)`; the root `set_defaults(quantity, ticker, price, force)` is gone.
  - `cli/sweep.run_sweep` takes `brokerage: Brokerage | None` (the `read_holdings` test seam is gone); `FakeEngine` scripts a failed read as an Exception.
  - Left (live-only): the Chase/Wells Fargo parsers are tested on crafted rows; a Wells Fargo row naming a symbol with no quantity cell now raises where it was skipped, unverified against a live page.
  - OPEN (Taylor): a blind broker's stock-back sell is one order of its total, which its trade fn places in every account; with unequal accounts that oversells the smaller ones. `sell_arrived` refuses that case (`plan_sell`); `automate` still sells it. Route automate's blind half through the same refusal?
- Round 5 ✅ (Opus, isolated worktree; fifth independent audit: `automate` could re-place or double-place live orders, all pre-existing).
  - ROOT: `automate` judged a source (buy signal, sell trigger) complete against the targets of the orders it happened to build that run, held only in memory. Anything that narrowed an order out of its sight broke it one of two ways: a buy narrowed by pre-flight, discovery or an unconfigured broker stayed pending and was re-bought at every broker next run (placed ones included); a sell narrowed by an unreadable holdings read or a blind-keyed row closed with shares unsold.
  - FIX (one mechanism for both): `automation_targets` in the RSA store (schema in `rsa_domain/db.py`, read and written only through `RsaService`). Broker rows (`account_id ''`) say what a source needs: `owed` / `done` / `released`. Account rows, only at account-scoped brokers, say which accounts `placed` / `failed`. A placed account or done broker never moves back. Each order's outcome is written right after it executes (`on_executed`), before the next one runs.
  - Rules: a source needs every configured broker any run selected for it; `--broker` narrows what a run attempts, never what is needed (a narrower run neither re-sends nor closes). A run sends only to owed brokers; at a scoped broker a buy goes only to its failed accounts and a sell skips accounts that already sold. Granularity comes from `spec.account_scoped_trade`, never from a leg's account id (blind Public legs may carry ids). Executed = every needed broker done or released, and something placed (a broker, or one scoped account). A sell broker read with nothing left to sell counts as done for that run only, never persisted: shares may still arrive.
  - What closes a source owed by a broker that is not configured: it is never owed in the first place (need = selected AND configured). A broker already owed that has since become unconfigured is `released` with a message (`⚠ TSLA buy #1: released Tradier, which is no longer configured`); release is final for that source. A source with no configured broker at all stays pending and says so every run.
  - "Configured" is decided before orders are built (`Brokerage.configured`, default every broker; live `orders.shared_engine.configured_brokers`): a session or a failed login counts as configured (a login failure is transient and stays owed); a None session is not configured; `InteractionRequired` propagates (exit 7). Afterwards an unconfigured broker is indistinguishable from a transient failure (a blind one is a failed leg, a scoped one a discovery skip).
  - Double sell: ingest supersedes the ticker's pending trigger (`status 'superseded'`, `superseded_by`) when a changed stock-back line adds a new one, and copies its `done` brokers and `placed` accounts onto the successor (owed ones do not carry: the new line names its own brokers). A detail seen before (A→B→A→B) adds nothing and supersedes nothing, so the ticker never ends with no pending trigger. Existing stores: on open, the newest pending trigger per ticker stays pending and older ones are superseded, then a unique partial index (`ticker WHERE status='pending'`) holds the rule. Idempotent; migration test builds the pre-round-5 table from frozen schema text in `tests/harness.py`, not from `db.py`.
  - Dry runs: `--dry-run` / `--mock-brokers` ingested the recap into the real store (and with supersession at ingest would have retired a live trigger). A rehearsal now runs against a throwaway copy (`RsaService.rehearsal()`, sqlite backup), so it ingests, plans and sizes like a live run and leaves the store byte-for-byte unchanged.
  - Output (additive): the automate envelope always carries `messages` (the no-order path had none, so the "still owed" and "holdings lookup failed" lines vanished in JSON on exactly the retry path) and gains `still_owed` (`[{kind, id, ticker, brokers}]`); the no-order envelope also gains `executed_*`. New lines: `⚠ Not configured, left out: …`, `still owed at X (not selected this run)`, `released X`, `no configured broker`. An invalid `--broker` is refused before the recap is ingested (it was ingested first).
  - Surplus: `health`'s `session_initialized` removed (JSON envelope key change). `health` never logs in, so `session_manager.peek` was None on every live run, and `--mock-brokers` forced it True. No other consumer.
  - A scoped broker that reports named accounts AND shares under no account stays owed after the named accounts sell (it was marked done, closing the trigger with the unnamed shares unsold).
  - A buy retry at a scoped broker names its failed accounts, which buys never did before this round; if the broker no longer lists one, the engine refuses the order before anything executes, and did so every run after (reproduced through a real engine). The refused order's named accounts are now `released` (message: `released Robinhood:R2, which the broker no longer lists`); that run still exits 2, the next proceeds. A sell skips released accounts too. Releasing gives up every account that order named, possibly one still listed: never placing beats a run that cannot proceed. `cli.common.submit` now chains its error to the `OrderRefused` (which names the order), not the bare cause.
  - The trigger migration returns as soon as its index exists, so read-only commands (`status`) no longer take a write lock on every open.
  - Tests: `tests/test_automate_targets.py` (18) and `tests/test_sell_trigger_store.py` (3). All 21 fail against `affe53e`'s `src` (checked out over the finished tree; two of them because `configured_brokers` did not exist). Existing automate goldens unchanged and green. 917 → 938.
  - OPEN (Taylor): a failed leg stays owed and is retried next run, as before. A leg can fail after the broker took the order: a post-submit raise (`broker_sdk_failure`, which a failed login also produces, so the two cannot be told apart from the leg) or a `False` from the ten brokers that catch an exception mid-place. A retry of such a leg can re-place it. Only placed legs are guaranteed never to be re-sent. Hold `broker_sdk_failure` legs for reconciliation instead of retrying (needs a distinct login-failure reason and an operator release)?
  - OPEN (Taylor): a source owed forever by a configured broker (holdings never readable, shares only ever reported under no account) stays pending and is reported every run; there is no operator command to give one target up. Add `automate release <kind> <id> <broker>`?
  - OPEN (kept): the crash window ADR 0006 names (a fill, then a crash before its outcome is written) is narrower per target but not closed.
  - Left (known, not changed): after a stock-back line flips back (A→B→A→B) the pending trigger keeps A's broker list while the recap says B (its trigger exists, so nothing is added). A scoped buy is done once every leg placed, so an account the gate skipped at propose gets no leg and is never owed (as before).
- Round 6 ✅ (Opus, isolated worktree; sixth independent audit: two more ways `automate` could buy twice or give up an owed account, both pre-existing).
  - BUG FIXED (account selection outliving its broker): `propose_orders` passed `order.accounts` unnarrowed beside `brokers=outcome.validated`, so a scoped broker dropped at pre-flight left its selection naming a broker outside the order, and the engine refused the whole order (`AccountTargetError`, "not in this order's broker set"). The engine did the same for a broker that sat out account discovery. Two effects: a plain `buy --broker Robinhood --broker Public --account Robinhood:R1` exited INVALID_ARGS when Robinhood failed pre-flight (nothing placed at Public); and `automate` read every `AccountTargetError` as "account no longer listed", released accounts the broker still listed, and the buy later closed with them never bought (a sell closed with Robinhood's shares unsold). Fix: the selection is narrowed to the validated brokers (`propose_orders`) and to the discovered ones (`engine.propose`); a dropped broker is reported skipped and stays owed the normal way. An account discovery did not list is its own error, `UnknownAccountError(AccountTargetError)`, carrying every such account per broker; `automate` releases only on it and only those accounts (round 5 released every account the refused order named, still-listed ones included). The broker-outside-the-order check now runs before the account check, so a selection with both refuses as the broker error and releases nothing.
  - BUG FIXED (second buy from a notes edit): buy signals were keyed on the raw recap line, so a recap that edited only a line's notes inserted a second pending signal and `automate` bought again. A signal is now its terms (ticker, target_date, ratio, round_num; NULL matches NULL): ingest finds the signal with those terms, updates a pending one's notes, and adds nothing when the terms exist in any status (an executed signal's notes are left as they were). New rows get a term-based `signal_key`; old rows keep their raw-line keys, since identity is the terms, not the key. `promote_calendar_signal` checks the same terms and refuses (ValueError, which the router reports as `ok: false`) when a signal already has them; it queued a second buy before. `new_buy_signals` still counts inserts only.
  - Migration (`db.py`, `_one_pending_buy_per_terms`, own marker index, reads only once done; the round-5 trigger step is unchanged and runs first): per set of terms, if any signal is settled (executed), every pending one is superseded by the oldest settled one (this cancels a queued duplicate of a buy already made, which is what ingest now does for that line); otherwise the oldest pending is kept and the rest superseded onto it (`status 'superseded'`, `superseded_by`), their `automation_targets` rows carried at their strongest state (placed/done over failed/owed over released), failed account rows included, so the keeper neither buys again where a duplicate placed nor marks a broker done with an owed account unbought. Executed rows are never changed (two executed duplicates, the end state of the double buy, both stay). Then a partial unique index on `(UPPER(ticker), IFNULL(target_date,''), IFNULL(ratio,''), IFNULL(round_num,'')) WHERE status='pending'`. Test fixture: `harness.pre_round6_store`, frozen schema text as round 5 left a store.
  - SURPLUS removed: `_record_outcome`'s `is_blind` branch at a scoped broker (recorded a blind leg as a placement under account `''`). Discovery never gives a scoped broker the blind placeholder (`AccountDiscoveryError`), so it was unreachable live; such a leg now raises before any target state is written.
  - Output: `buy_signals` status counts can include `superseded`. An `UnknownAccountError` message lists every broker with unlisted accounts, `; `-joined.
  - Tests: `tests/test_buy_signal_store.py` (8), `tests/test_automate_targets.py` +6 (the sixth audit's three-run pre-flight probe, the discovery probe for buy and sell, release-only-unlisted, two-recap notes edit, blind leg; its real-engine helper now builds Robinhood plus an optional Public), `tests/test_cli_trade_golden.py` +2 (real engine: the pre-flight buy case, and a selection naming a broker the order never had is still refused as the plain error), `tests/test_account_scoped_guards.py` +2. Every new test but the outside-the-order refusal fails against `d4895db`'s `src` (the guards file at import); that one pins the old refusal so the narrowing cannot widen (it drops only brokers pre-flight skipped, never a broker the order lacks). 938 → 956.
  - Left (known, not changed): an automate sell is one order per broker, so a scoped broker whose holdings read works but whose account discovery fails in the same run leaves that order with no target; the gate refuses it ("no eligible accounts") and the whole run stops before anything executes, every run until discovery recovers. Nothing is released and nothing re-places. A recap buy line with a round and a promoted calendar signal (never a round) for the same split are different terms and both buy (as before). `target_date` has no year, so the same terms a year later are the same signal (as before for an identical line).
