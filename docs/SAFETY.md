# Safety

`multi-bot-agentic` treats the LLM as an input source, not an authority. Model outputs are consumed as observations, then a deterministic decision engine chooses the next action.

## Controls

- **Bounded goal input**: `max_prompt_chars` caps the user goal, not the whole prompt assembled with observations.
- **Bounded runtime**: runs stop at `max_steps`.
- **Bounded spend (fail closed)**: `--max-requests`, `--max-input-tokens`, `--max-output-tokens`,
  `--max-total-tokens`, and `--max-cost-usd` are checked before every model call against the run's running totals
  and after it against the call's actual usage. A breach stops the run in `usage_limit_exceeded` with a checkpoint
  (exit code 5); a limit the run cannot measure (no tokens reported, unpriced model) counts as breached. See
  [Usage Limits](#usage-limits).
- **Timeouts**: each provider call has a timeout.
- **Fallback providers (opt-in egress)**: with `--fallback-provider`, a call that failed with a connection error, a
  timeout, or HTTP 408, 429, or 5xx is sent to the next provider named, so that provider sees the prompt too. Bad
  credentials, rejected requests, unverified certificates, guardrails, and usage limits stop the run instead. Every
  attempt counts toward `--max-requests`. A failed attempt that reported no usage cannot count toward token or cost
  limits even if the provider bills it; `report` lists it. See the
  [Fallback Providers Guide](guides/FALLBACK_PROVIDERS_GUIDE.md#limits).
- **Provider error text is not stored**: when a model call fails, its message can repeat the prompt (Claude Code's holds
  the command's stderr). The event log records the provider, the kind of failure, the HTTP status, and the exception
  class instead, with and without fallback providers, in `resume`, `fork`, and sub-agents too. The CLI shows the
  message once, on stderr, cut to 1,000 characters, with known key formats, values in URL queries, and credentials
  masked. Masking finds patterns, not the prompt itself. If you store stderr, for example in CI logs, the message is
  stored there. Logs written by earlier versions still hold the text: `trace` exports it only with
  `--include-content`, and `resume` and `fork` do not send it to a model or copy it into new events, but `replay` and
  a `resume` of a run that already failed print it. A model id or a finish reason that is not a single identifier is
  neither recorded nor exported.
- **Provider endpoints (fail closed)**: HTTP provider calls go only to `http://` or `https://` URLs and do not follow
  redirects, so an API key is never sent to a host other than the configured one.
- **Cancellation**: a cancellation file can stop a run before the next action.
- **Tool allowlist**: tools must be registered and allowed by policy.
- **Scoped, redacted long-term memory (opt-in)**: `--memory-db` adds memory tools that obey the allowlist, bot scopes,
  and approval gates, plus namespace read/write scopes (`--memory-read`/`--memory-write`, with `{bot}`/`{run}`).
  Writes are redacted before storage. See [Long-Term Memory](#long-term-memory).
- **Human approval for sensitive tools (fail closed)**: `--require-approval TOOL[,TOOL]` /
  `MULTIBOT_REQUIRE_APPROVAL` pause the run in `awaiting_approval` before any matching call (exit code 3); the tool
  runs only after an `approve` decision and a `resume`, exactly once. Rejections are fed back to the model instead of
  running. See [Human-In-The-Loop Interrupts](#human-in-the-loop-interrupts).
- **Guardrails on content (fail closed)**: `--guardrails FILE` checks the goal, every tool call (before an approval
  interrupt and before it runs, and again when an approver edited its arguments), every tool result (before the model
  sees it), and the final answer. A `block` failure stops the run in the terminal `guardrail_tripped` state (exit
  code 6) and withholds a blocked tool result from the model and the event log; `reject_call` skips the call and makes
  the model re-plan; a guardrail that crashes or returns no valid verdict blocks. See [Guardrails](#guardrails).
- **Rationale traces**: every decision records matched rule IDs, inputs used, and rejected actions.
- **One run per run id**: `run` refuses a `--run-id` the event log already holds (exit code 2, nothing written), so
  a repeated command never mixes a second run into a recorded one that `history`, `report`, `fork`, or `resume`
  read.
- **One process per run**: `run`, `resume`, and `fork` hold the run's lease in the event log while they continue it,
  so a second process (for example a concurrent `resume`) is refused with exit code 75 and nothing written instead
  of repeating provider calls or tool side effects. A lease left by a process that died on this host is taken over.
- **Trace export (opt-in egress)**: `trace` reads the event log only and sends nothing unless `--otlp-endpoint`
  is given. Prompts, outputs, and tool payloads are excluded unless `--include-content` is passed, and everything
  exported is redacted with `ObservationRedactor` and `ToolArgumentSanitizer`. The push refuses redirects and
  never prints header values. Local `trace --output` refuses the input database and its SQLite sidecars.
  See [OpenTelemetry Trace Export Guide](guides/OTEL_TRACE_EXPORT_GUIDE.md#privacy).
- **HTML pages treat the log as untrusted**: `view` escapes all recorded text, shows invisible and text-reordering
  characters by code point, and puts recorded text in no attribute, link, or script. The page has no script, and its
  Content-Security-Policy blocks scripts and every request. Content is left out unless `--include-content` is passed,
  and is redacted. See the [HTML Run Viewer Guide](guides/HTML_RUN_VIEWER_GUIDE.md#privacy).
- **Forks fail closed**: `fork` branches a recorded run only after a step whose state was recorded, never over
  an existing run id. Bot scopes come from the runner's registry, not from the log, and may not include tools
  outside the safety policy allowlist. A bot switch is recorded as a handoff, so a tool request the previous bot
  was refused is never executed by the new bot. `max_steps` counts the inherited steps. Nothing is written when a
  check fails, and `--dry-run` never calls the provider. See [Run Fork Guide](guides/RUN_FORK_GUIDE.md#safety).
- **MCP servers (opt-in)**: tools from `--mcp-config` servers are namespaced `mcp__<server>__<tool>`, filtered by
  per-server `allowedTools`/`deniedTools`, bounded by call/startup timeouts and `maxResultBytes`, optionally
  redacted, and launched with a least-privilege environment (provider API keys are not inherited). See
  [MCP Tool Bridge Guide](guides/MCP_TOOLS_GUIDE.md#safety-controls).
- **BlackboardEntryTtlEvictor**: TTL eviction is local memory hygiene only; never executes tools or contacts providers.
- **PlanStepDependencyResolver**: plan ordering is advisory structure only; never executes steps or contacts providers.
- **BotRoleConflictDetector**: exclusive role claims are advisory/hard gates only; never executes tools or contacts providers.

## What The LLM Can And Cannot Do

The runner consumes text. The decision engine interprets three directives:

- `TOOL:<tool_name>:<payload>` requests an allowlisted tool.
- `HANDOFF:<bot_id>:<summary>` requests a handoff to a registered bot; an unknown bot fails the run.
- `DONE:<answer>` requests completion.

Other text is handled by the follow-up and step-budget rules. The model does not receive direct access
to the runner's Python tools. External MCP servers and the command chosen for Claude Code are separate
processes with their own permissions; this loop is not a sandbox for them.

## MCP Tool Boundary

MCP tools are external code. The bridge never lets a model reach a server directly: the decision engine must
select an allowlisted `mcp__...` tool, the adapter maps the payload to the tool's input schema, and failures
(`isError`, JSON-RPC errors, timeouts, crashed servers, bad arguments) become `ok=false` tool results instead of
crashing the run. Each server runs in its own process group and is shut down with stdin close, then SIGTERM,
then SIGKILL. A crashed server is restarted at most once. Tool descriptions and annotations from servers are
untrusted, so prefer read-only servers with narrow allowlists, and gate sensitive MCP tools with
`HitlApprovalGate`.

## Tool Boundary

Tools implement `ToolAdapter`. The default registry includes:

- `checklist`: deterministic launch checklist generator.
- `content_type_sniff`: sniffs likely content type from a bounded text or base64 byte prefix (`json`, `xml`, `html`, `csv`, `tsv`, `markdown`, `plain`) and returns confidence; rejects empty/oversized input; never executes code or makes network requests.
- `cron_next`: parses a 5-field cron expression and returns the next N UTC fire times as ISO-8601 lines (`count` default 5 max 20; optional `from_iso`); rejects invalid fields; stdlib only (no `croniter`); never executes code or makes network requests.
- `crc32`
- `csv_to_json`: returns unsigned CRC32 hex digest of UTF-8 `text` (max 100_000 chars); never executes code or makes network requests.
- `echo`: safe deterministic echo tool for demos.
- `geohash`: encodes lat/lon to geohash or decodes geohash to lat/lon (`mode`: `encode` default or `decode`; precision 1..12; `lat`/`lon` or `latitude`/`longitude`; `geohash`/`text`/`hash` for decode); rejects out-of-range coords/precision and invalid alphabet; never executes code or makes network requests.
- `hmac_sign`: computes an HMAC digest of text with a secret key (`sha256` default, `sha1`, `sha512`; output `hex` or `base64`); max text 20_000 / key 1_024 chars; never logs the secret; never executes code or makes network requests.
- `isbn13`: validate an ISBN-13 (EAN-13) digit string or append a check digit (`mode`: `validate` default or `check_digit`; `text` or `isbn`; spaces/dashes stripped; max 2000 chars); rejects empty/non-digit/oversized/invalid mode; never executes code or makes network requests.
- `jsonl_parse`: parses JSON Lines into a pretty JSON array (`mode`: `objects` default or `any`; max 500 lines / 20_000 chars); rejects blank/invalid lines and non-objects in objects mode; never executes code or makes network requests.
- `readonly_file`: root-contained read-only file access.
- `caesar_cipher`: applies a Caesar cipher shift to text (default shift 13); preserves upper/lower case; non-alpha chars pass through; max 20_000 chars; rejects empty/oversized/invalid shift; never executes code or makes network requests.
- `calculator`: sandboxed AST arithmetic; refuses non-real and non-finite results, bounds the exponent, and rejects results whose integer magnitude exceeds a fixed bit bound (stops nested power towers).
- `json_format`: JSON validation and canonicalization.
- `json_merge_patch`: applies RFC 7396 JSON Merge Patch via stdlib `json`; rejects empty/oversized/malformed input and over-deep merges; never executes code or makes network requests.
- `text_outdent` — remove up to N leading spaces per non-empty line
- `roman_numeral`: encode integers 1..3999 to Roman numerals or decode canonical Roman strings (`mode`: `encode` default or `decode`; `text`/`value`/`number`; max 2000 chars); rejects empty/oversized/out-of-range/non-canonical input; never executes code or makes network requests.
- `ulid`: generate a Crockford-Base32 ULID or validate an existing one (`mode`: `generate` default or `validate`; `text`/`ulid`/`value` for validate; max 2000 chars); rejects empty/oversized/invalid mode; never executes code or makes network requests.
- `uuid_nil`: returns the RFC 4122 nil UUID `00000000-0000-0000-0000-000000000000` (or max UUID when `mode=max`); never executes code or makes network requests.
- `ini_parse`: parses INI/CFG text into pretty JSON sections→keys via stdlib `configparser` (max 20_000 chars); never executes code or makes network requests.
- `url_normalize`: normalizes a URL (lowercase scheme/host, drop default ports/fragments; optional `strip_trailing_slash`); never executes code or makes network requests.
- `jaro_winkler`: returns classic Jaro-Winkler similarity score 0..1 between `a` and `b` (max 2000 chars each); companion to `levenshtein`; never executes code or makes network requests.
- `levenshtein`: returns classic Levenshtein edit distance between `a` and `b` (max 2000 chars each); never executes code or makes network requests.
- `yaml_format`: validates and canonicalizes a constrained YAML subset (block mappings/sequences, JSON-style flow collections, scalar values); rejects anchors, aliases, tags, document markers, constructors, malformed indentation, oversized input, and non-finite numbers; never executes code.
- `zip_list`: lists ZIP archive member metadata (`name`, `size`, `compress_size`, `date`) from base64-encoded bytes via stdlib `zipfile`; rejects empty/oversized input, invalid base64, and non-ZIP payloads; never extracts or executes archive members.
- `toml_format`: validates TOML via `tomllib` (Python 3.11+) or `tomli` when available and returns a deterministic serialization (sorted keys; tables/arrays/strings/ints/floats/bools); rejects empty/oversized input, dates/times, non-finite floats, and missing parsers; never executes code.
- `toml_json`: converts between TOML and JSON text (`direction`: `to_json` default or `to_toml`); uses the same portable dict/list/str/int/float/bool subset as `toml_format`/`json_format`; rejects empty/oversized input, dates/times, JSON null, non-finite numbers, and missing parsers; never executes code.
- `tsv_format`: validates tab-separated values via stdlib `csv` (`excel-tab` dialect) and returns canonical TSV with consistent newlines; rejects empty/oversized input, uneven column counts (header defines width), and trailing blank rows are stripped; never executes code.
- `line_number`: prefixes each text line with a 1-based line number (optional `start`/`separator`); rejects empty/oversized input and invalid start/separator; never executes code or makes network requests.
- `csv_filter`: filters CSV rows by a named column predicate via stdlib `csv` (`mode`: `equals` default or `contains`; `case_insensitive`: true default); rejects empty/oversized/malformed input, unknown columns, and row/column overages; never executes code or makes network requests.
- `csv_groupby`: groups CSV rows by key columns and aggregates numeric value columns via stdlib `csv` (`agg`: `sum` default, `count`, `min`, `max`, `mean`); rejects empty/oversized/malformed input, unknown columns, and non-numeric values; never executes code or makes network requests.
- `csv_join`: joins two CSV tables on a key column via stdlib `csv` (`how`: `inner` default or `left`; `on` or `left_on`+`right_on`); rejects empty/oversized/malformed input and unknown columns; never executes code or makes network requests.
- `csv_select_columns`: selects/reorders CSV columns by name via stdlib `csv` (`text`+`columns`, or `<<<CSV_SELECT>>>`); rejects empty/oversized/malformed input, unknown/duplicate columns, and row/column overages (max 500 rows, 64 columns); never executes code or makes network requests.
- `csv_pivot`: pivots long CSV to wide or unpivots via stdlib `csv` (`mode`: `pivot` default or `unpivot`); rejects empty/oversized/malformed input and unknown columns; never executes code or makes network requests.
- `csv_stack`: vertically concatenates at least two CSV documents with identical non-empty unique headers (`csvs` list or `text` split by `<<<CSV_STACK>>>`); rejects empty/oversized/malformed input, mismatched headers, uneven rows, and output over 500 rows or 64 columns; never executes code or makes network requests.
- `csv_tsv`: converts between CSV and TSV text (`direction`: `csv_to_tsv` default or `tsv_to_csv`); optional single-character input `delimiter` override; rejects empty/oversized input, invalid direction/delimiter, uneven column counts, and malformed tables; never executes code.
- `csv_transpose`: transposes CSV rows into columns (pads short rows; max 20_000 chars / 500 rows / 64 columns); rejects empty/malformed/oversized input; never executes code or makes network requests.
- `html_attr_extract`: extracts HTML attribute values via stdlib `html.parser` (required `attr`; optional `tag` filter and `max_results`); rejects empty/oversized input and invalid bounds; never executes code or makes network requests.
- `ics_parse`: parses iCalendar (`.ics`) VEVENT blocks via stdlib only and returns JSON Lines with SUMMARY/DTSTART/DTEND/UID/LOCATION (max 20_000 chars, 100 events); rejects empty/oversized/VEVENT-less input; never executes code or makes network requests.
- `semver_compare`: compares two SemVer versions (`major.minor.patch` with optional pre-release; build metadata ignored) and returns `-1`/`0`/`1` plus a human relation (`version_a`+`version_b` or `<<<SEMVER_COMPARE>>>`); rejects empty/invalid versions; never executes code or makes network requests.
- `metaphone`
- `base32_encode`: encodes or decodes text via stdlib `base64.b32encode`/`b32decode` (`mode`: `encode` default or `decode`; standard alphabet; max 20_000 chars); rejects empty/oversized/invalid input; never executes code or makes network requests.
- `base58`: encodes or decodes text via Bitcoin-alphabet Base58 (`mode`: `encode` default or `decode`; `text` or `data`; max 20_000 chars); rejects empty/oversized/invalid input; never executes code or makes network requests.
- `base64`: encodes text to Base64 or decodes Base64 to text (encode|decode; default encode).
- `base85`: encodes or decodes text via Adobe ASCII85/Base85 (`mode`: `encode` default or `decode`; `text` or `data`; max 20_000 chars); rejects empty/oversized/invalid input; never executes code or makes network requests.
- `braille`: encodes ASCII text to Unicode Braille (U+2800 block) or decodes Braille back to ASCII (`mode`: `encode` default or `decode`; `text` or `data`; max 2000 chars); rejects empty/oversized/non-ASCII encode and non-Braille decode; never executes code or makes network requests.
- `csv`: parses CSV text into canonical JSON (header + rows); caps rows/columns; optional single-character `delimiter`; never executes code.
- `csv_fillna`: fills empty CSV cells with a constant via stdlib `csv` (`fill_value` default empty string; optional `columns` subset; accepts `<<<CSV_FILLNA>>>`); rejects empty/oversized/malformed input, unknown columns, and row/column overages (max 500 rows, 64 columns); never executes code or makes network requests.
- `csv_sort`: sorts CSV rows by a named column via stdlib `csv` while keeping the header (`text`+`column`, optional `descending`/`numeric`, or `<<<CSV_SORT>>>`); rejects empty/oversized/malformed input, missing/duplicate headers, unknown columns, and row/column overages; never executes code or makes network requests.
- `csv_unique`: deduplicates CSV rows by named column(s) via stdlib `csv`, keeping the first occurrence and header (`text`+`columns`, or `<<<CSV_UNIQUE>>>`); rejects empty/oversized/malformed input, missing/duplicate headers, unknown columns, and row/column overages; never executes code or makes network requests.
- `csv_window`: emits sliding CSV row windows with the header preserved once per window (`window_size` required; `step` default 1; `start_row` default 0; optional `index`); rejects empty/oversized/malformed input and row/column overages; never executes code or makes network requests.
- `datetime`: normalizes an ISO-8601 timestamp to canonical UTC (with epoch and weekday); reads no wall-clock `now` and requires `assume_utc` for naive input.
- `diff`: produces a unified diff between two texts (`text`+`other`, or `text` split on `<<<DIFF>>>` with or without surrounding newlines); bounds each side and the output line count; never executes code.
- `duration`: parses an ISO-8601 duration into total seconds and a component breakdown; supports only fixed-length components (weeks/days/hours/minutes/seconds) and refuses calendar years/months; designators are case-insensitive (`pt1h30m` == `PT1H30M`); reads no wall-clock `now`.
- `hash`: computes a hex digest of text (md5, sha1, sha256, sha512; default sha256).
- `hex_encode`: encodes text to a hexadecimal string of its UTF-8 bytes (`text` plus optional `uppercase`, default false, or `<<<HEX_ENCODE>>>`); rejects empty/oversized input and invalid boolean settings; never executes code or makes network requests.
- `html_entities`: encodes or decodes HTML entities via stdlib `html` (`mode`: `encode` default or `decode`; encode optionally escapes quotes); rejects empty/oversized input, unsupported mode, and invalid quote; never executes code or makes network requests.
- `html_links_extract`: extracts HTML anchor href+text pairs as JSON (`max_links` default 100); rejects script/style and empty/link-less/oversized/invalid input; never executes code or makes network requests.
- `html_markdown`: converts safe HTML fragments to Markdown (headings, links, lists, bold/italic, code, paragraphs) via stdlib `html.parser`; rejects documents containing `script`/`style`; empty or oversized input returns `ok=False`; never executes code or makes network requests.
- `html_strip`: strips HTML tags to plain text via stdlib `html.parser`; rejects documents containing `script`/`style`; empty or oversized input returns `ok=False`; never executes code.
- `html_table_csv`: converts the first HTML table (default) or all tables (`all=true`) to CSV text via stdlib `html.parser`; rejects documents containing `script`/`style`; empty, oversized, or table-less input returns `ok=False`; never executes code or makes network requests.
- `iban_check`: validates an IBAN string using the ISO 13616 mod-97 algorithm (`iban` or `text`; strips spaces/dashes; max 2000 chars); returns valid/invalid plus country code; rejects empty/oversized/structurally invalid input; never executes code or makes network requests.
- `json_path`: extracts values from JSON via a simple dot/[index] path (`text`+`path`, or `text` split on `<<<JSON_PATH>>>`); rejects recursive descent, filters, scripts, pipes, oversized input/results, and invalid JSON; never executes code.
- `json_pointer`: extracts values from JSON via RFC 6901 JSON Pointer (`text`+`pointer`, or `text` split on `<<<JSON_POINTER>>>`; empty pointer = whole document; `~0`/`~1` escapes); rejects invalid pointers, missing keys, bad array indexes, oversized input/results, and invalid JSON; never executes code.
- `json_query`: filters JSON object arrays (`where` field==value) or plucks a field (`pluck`) via stdlib `json`; rejects empty/oversized/malformed input and unsupported mode; never executes code, evaluates scripts, or makes network requests.
- `jwt_decode, jwt_encode`: base64url-decodes JWT header+payload into JSON claims; **never verifies signatures or trusts claims**; rejects empty/oversized/malformed tokens; never executes code or makes network requests.
- `luhn`: validate a digit string with Luhn or append a check digit (`mode`: `validate` default or `check_digit`; `text` or `number`; spaces/dashes stripped; max 2000 chars); rejects empty/non-digit/oversized/invalid mode; never executes code or makes network requests.
- `markdown_table`: renders CSV-like text or list-of-rows input as a GitHub-flavored markdown table; caps rows/columns; escapes pipe/newline cell content; never executes code.
- `markdown_toc`: builds a nested Markdown TOC from ATX headings up to `max_level` (default 3; accepts `<<<MARKDOWN_TOC>>>`); rejects empty/heading-less/oversized/invalid input; never executes code or makes network requests.
- `mime_attachment_names`: parses a raw MIME message via stdlib `email` and returns only a JSON list of decoded `filename`/`name` parameters; rejects empty/oversized/malformed input; never returns payloads, executes code, writes attachments, or makes network requests.
- `mime_attachment_sizes`: parses a raw MIME message via stdlib `email` and returns only a JSON list of decoded attachment `filename`/`name` parameters with byte sizes (`Content-Length` when present, otherwise decoded payload length); rejects empty/oversized/malformed input; never returns payloads, executes code, writes attachments, or makes network requests.
- `mime_multipart`: parses a raw MIME message via stdlib `email` and returns JSON summaries of each part (`content_type`, `charset`, `size`, `payload_preview`); rejects empty/oversized input; never executes code, extracts attachments to disk, or makes network requests.
- `mime_multipart_flatten`: recursively flattens nested multipart MIME into leaf metadata JSON (`content_type`, `filename`, `content_id`, `size`, `depth`) without payloads; rejects empty/oversized input; never executes code or makes network requests.
- `mime_part_headers`: parses a raw MIME message via stdlib `email` and returns only top-level and per-part header name/value maps; rejects empty/oversized/malformed input; never returns payloads, executes code, writes attachments, or makes network requests.
- `morse`: encode or decode International Morse (`mode`: `encode` default or `decode`; `text` or `data`; letter gap space, word gap ` / `; max 20_000 chars); rejects empty/oversized/invalid tokens; never executes code or makes network requests.
- `nato_phonetic`: encode text to NATO phonetic alphabet or decode phonetic words back to text (`mode`: `encode` default or `decode`; `text`; max 2000 chars); non-alpha/digit chars pass through; rejects empty/oversized/invalid mode; never executes code or makes network requests.
- `pluralize`: pluralize or singularize a single English word (`mode`: `pluralize` default or `singularize`; `text` or `word`; max 2000 chars); rejects empty/multi-word/oversized/invalid mode; never executes code or makes network requests.
- `punycode`: encode or decode domain text via Punycode/IDNA (`mode`: `encode` default or `decode`; `text` or `domain`; max 2000 chars); rejects empty/oversized/invalid input; never executes code or makes network requests.
- `redact`: scrubs PII (email, phone, SSN, IPv4, IPv6) from text into typed placeholders.
- `regex`: extracts regex matches from text (`text`+`pattern`, or `text` split on `<<<REGEX>>>`); returns canonical JSON of spans/groups; bounds document/pattern size and match count; never executes code.
- `regex_replace`: applies a bounded regex find/replace (`text`/`pattern`/`repl`, optional `count`); rejects oversized documents/patterns, nested-quantifier ReDoS shapes, and match counts over the cap; never executes code or makes network requests.
- `rot13`: apply ROT13 to text (`text` or `data`; max 20_000 chars; self-inverse); rejects empty/oversized/missing input; never executes code or makes network requests.
- `slugify`: converts text into a URL-safe ASCII slug (separator default `-`, optional `max_length` truncated on a word boundary).
- `soundex`: returns American Soundex phonetic code for `text` (max 2000 chars); 4-character code; never executes code or makes network requests.
- `template_render`: renders `{var}` / `{{ var }}` placeholders from scalar JSON variables (`template`+`variables`, or `text` split on `<<<TEMPLATE_VARS>>>`); HTML-escapes substitutions; rejects expressions, filters, attribute lookup, unsupported brace syntax, nested variables, and oversized output; never executes code.
- `text_case`: converts text case via stdlib helpers (`case`: `lower` default, `upper`, `title`, `snake`, `kebab`, `camel`; `text`+`case` or `<<<TEXT_CASE>>>`); rejects empty/oversized input and unsupported cases; never executes code or makes network requests.
- `text_collapse_blank`: collapses consecutive blank/whitespace-only lines to at most `max_blank` blank lines (default 1; accepts `<<<TEXT_COLLAPSE_BLANK>>>`); rejects empty/oversized/invalid input; never executes code or makes network requests.
- `text_dedent`: removes common leading whitespace via stdlib `textwrap.dedent` (`text` plus optional `strip`, default true, or `<<<TEXT_DEDENT>>>`); rejects empty/oversized input and invalid boolean settings; never executes code or makes network requests.
- `text_indent`: indents every non-empty line by N spaces (`text` plus optional `spaces` default 2 max 32 and `skip_first` default false, or `<<<TEXT_INDENT>>>`); rejects empty/oversized input and invalid options; never executes code or makes network requests.
- `text_sort_lines`: sorts text lines ascending or descending (`order`: `asc`/`desc`, default `asc`); optional `unique` dedupe after sort; rejects empty/oversized input and unsupported order; never executes code.
- `text_squeeze_ws`: collapses whitespace runs to a single space (`text` plus optional `preserve_newlines`, default false, or `<<<TEXT_SQUEEZE>>>`); when `preserve_newlines` is true only horizontal whitespace within lines is squeezed; rejects empty/oversized input and invalid boolean settings; never executes code or makes network requests.
- `text_wrap`: wraps or fills text via stdlib `textwrap` (`mode`: `wrap` default or `fill`, `width` default 80, range 1..500); rejects empty/oversized input, invalid width, and unsupported mode; never executes code or makes network requests.
- `truncate`: truncates text to a max length (`max_length` arg, or `text` split on `<<<TRUNCATE>>>`, default 256); optional custom `ellipsis`; bounds input size; never executes code.
- `unicode_normalize`: normalizes Unicode text via stdlib `unicodedata` (`form`: NFC default, NFD, NFKC, NFKD); rejects empty/oversized input and unsupported forms; never executes code or makes network requests.
- `url_encode`: percent-encodes text via stdlib `urllib.parse.quote` (`text` plus optional `safe` default `/` and `plus` default false, or `<<<URL_ENCODE>>>`); rejects empty/oversized input and invalid boolean settings; never executes code or makes network requests.
- `url_parse`: splits an absolute URL into scheme, host, port, path, query, and fragment.
- `uuid4`: generates random version-4 UUID identifier(s) (optional `count` 1..16, default 1); opaque ids only — not cryptographic secrets; never executes code or makes network requests.
- `uuid5`: computes a deterministic version-5 UUID from a name and namespace (dns|url|oid|x500|custom UUID; default dns).
- `xml_escape`: escapes or unescapes XML special characters via stdlib `xml.sax.saxutils` (`mode`: `escape` default or `unescape`; max 20_000 chars); rejects empty/oversized/unsupported-mode input; never executes code or makes network requests.
- `xml_parse`: parses XML via stdlib `xml.etree.ElementTree` into a compact indented text tree (tags, `@attr=value`, text nodes); rejects empty/oversized input, DOCTYPE/ENTITY declarations (XXE hardening, also when hidden as UTF-16), and malformed XML; depth- and element-capped rendering that also holds for very deep nesting; never executes code.

Unknown tools are rejected by `SafetyPolicy.validate_tool()`.

## Cancellation

Set `MULTIBOT_CANCEL_FILE=/path/to/cancel`. If that file exists before the next action, the run transitions to `cancelled` and persists a `run_cancelled` event.

## Human-In-The-Loop Interrupts

- A gated call is never executed without an `approved` decision. The tool is checked against the allowlist and
  registry before a human is asked, and again (with the restored bot scope) before it runs.
- Policy entries that match no registered tool are refused, so a typo cannot silently disable a gate. The policy is
  recorded in the run; `resume` and `fork` can add to it, never remove from it. A pause (transition, `interrupt`,
  checkpoint) is written in one transaction, and a resume that adds entries records the merged policy before it
  advances, so a process that dies at any point never leaves a run that resumes without a gate it had.
- Decisions are append-only `approval_decision` events (who, when, decision, reason, whether arguments were
  edited). The first decision wins: check and append are one SQLite write transaction, so a second decision is
  refused even when two approvers race.
- An approved call runs exactly once: its `action_requested` append is an atomic claim, only the holder of the run's
  lease continues the run (a concurrent resume exits 75 without writing), and a resume after a crash continues from
  the recorded tool result or refuses; it never runs the call twice.
- Edited arguments (`approve --args`) must be a JSON object (an explicit `null` is refused) that keeps the call's
  keys and JSON types, and are size-limited. The rejection reason is shown to the model, so keep secrets out of it.
- The cancellation file and the step budget are checked at resume before anything runs. A paused run holds no
  process or lock and has no timeout.
- Argument previews and `approvals show` are redacted with the trace scrubbers (`approvals show` without truncation,
  so the approver sees every non-secret value); the full arguments stay in the event log, as for every decision.
  Decisions are not authenticated (`--by` is self-declared): restrict who can write the
  event log if approvals must be attributable. See the
  [Human-in-the-Loop Interrupts Guide](guides/HITL_INTERRUPTS_GUIDE.md#safety).

## Structured Output Schemas

- An output schema (`--output-schema`) is data: nothing in it is executed, imported, or fetched. `$ref` resolves
  only inside the schema (`#/$defs/...`), and remote or `$id`-based references are refused.
- Every keyword is checked when the schema is loaded; an unsupported keyword (such as `format`, `not`, or `if`) is an
  error, so the run never reports an answer as valid while silently ignoring one of its constraints.
- Schemas are bounded: at most 256 KiB on disk and 64 KiB of compact JSON, 32 levels of nesting, 2,000 subschemas,
  at most 10,000 subschemas applied to one value through shared references, and no `$ref`/`allOf` cycle that never
  reaches a property or item. One answer gets at most 500,000 validation steps.
- `pattern` uses Python's `re`, which backtracks and has no timeout. Patterns are capped at 256 characters,
  backreferences and repeated groups whose content can vary in length (`(a+)+`, `(a|ab)*`) are refused, and strings
  longer than 4,096 characters are not matched (they are reported as invalid). The check reads a pattern as `re`
  does, so a comment (`(?#...)`, or `#` in verbose mode), verbose-mode whitespace, or global flags cannot hide such
  a group or separate it from its quantifier. Several adjacent overlapping quantifiers (`a*a*a*b`) can still be slow
  on long strings: treat schemas as trusted operator input and never load one from an untrusted source.
- Model answers are parsed as strict JSON (no `NaN`, no duplicate keys), bounded to 64 KiB of compact JSON and 64
  levels of nesting before they are validated or recorded. Correction rounds send only the (bounded) validation
  errors back to the model, at most 20 per answer.
- Validation errors quote short previews of the answer, so they are content: `trace` exports them only with
  `--include-content` (redacted), and the `run_failed` reason of an `output_invalid` run never quotes the answer.
  `--output-file` writes atomically (temporary file plus rename), only for a validated output, and never over the
  event log or its `-wal`/`-shm`/`-journal` files. Each check is recorded in one transaction with its checkpoint or
  the run's end, and `resume` verifies a finished run's recorded output (digests and schema) before publishing it.
  See the
  [Structured Output Guide](guides/STRUCTURED_OUTPUT_GUIDE.md#safety).

## Usage Limits

- Limits gate model calls only, so they never re-run or skip a tool: a call approved at a human-approval interrupt
  runs exactly once even if a limit stops the run right after it, and the stop's checkpoint keeps its result.
- A stop is resumable, not a crash: the output of a call that crossed a limit is kept, so `resume` with a higher
  limit never pays for it twice. While the run is still over its limit, `resume` writes nothing and exits 5 again.
- Limits are recorded in `run_created` and every checkpoint, so `resume` and `fork` keep them unless a `--max-*` flag
  replaces one or `--reset-usage-limits` drops them; a fork counts the usage it inherited. A resume that changes them
  records the new limits before it advances, and a stop is written in one transaction, so a process that dies at any
  point never leaves a run that resumes with a looser budget than it had.
- One call can still overshoot a limit (the after-call check stops the run once it has), and costs are list-price
  estimates (Claude Code's are its own client-side estimate). Keep provider-side output caps
  (`OPENAI_MAX_COMPLETION_TOKENS`, `KIMI_MAX_COMPLETION_TOKENS`) and the provider's own spending limits as the outer
  bound.
- `llm_usage` events hold token counts, model ids, and prices only: no prompts, outputs, or credentials. See the
  [Usage Limits Guide](guides/USAGE_LIMITS_GUIDE.md#safety-and-limitations).

## Agent Skills

- **Off by default.** Skills are read only from directories given with `--skills`, never from the working, parent, or home
  directory. An invalid skill stops a new run before it starts.
- **Untrusted text.** `load_skill` and `read_skill_file` obey the allowlist, bot scopes, `--require-approval`, and
  `tool_result` guardrails, which see everything a `skill_load` event would store, file names included. The event of
  a blocked load keeps only the skill's name, its status, sizes, and digests. The guardrails also check each skill's
  name, description, version, and declared tools before anything about the run is written.
- **No execution, no new permissions.** Bundled scripts are never run, and `allowed-tools` is shown but grants nothing.
- **Confined reads.** A skill with a symlink in it is invalid. Files are opened relative to their already open folder with
  `O_NOFOLLOW`, so a folder swapped during a read cannot lead outside; systems without this (Windows) cannot read skills
  from disk. Absolute paths, `..`, hidden files, binary files, files over 128 KiB, and files that changed after discovery
  are refused. Hard links are not detected.
- **Approvals.** An approved skill call returns the text that was checked before the approval was used up. If the skill
  changed since the run recorded it, `resume` stops and the approval stays valid.
- **Retention.** The event log keeps the loaded text. See the [Agent Skills Guide](guides/AGENT_SKILLS_GUIDE.md#permissions-and-safety).

## A2A Server

`a2a serve` is the only command that listens on the network.

- **Loopback by default.** Another address, or a public `--public-url`, needs a token in `MULTIBOT_A2A_TOKEN` (at least 16 characters, compared in
  constant time, declared in the agent card). The server speaks plain HTTP: put a TLS proxy in front of it.
- **Callers supply text only.** The provider, tools, limits, and files come from the operator's flags; other fields of a
  request are ignored or refused. Files, URLs, and structured data in a message are refused, never fetched.
- **No Claude Code CLI.** The `claude_code` provider is refused: that program has its own tools and file access, which
  this runner cannot limit.
- **Narrower tools.** `readonly_file` is off by default, so another agent cannot read files through the model.
  `regex` and `regex_replace` are off because one slow pattern would stop the whole process.
- **Web pages are kept out.** Requests with an unknown `Host` header (DNS rebinding), with an `Origin` header, or without
  `Content-Type: application/json` are refused.
- **Bounded.** Body size, time to receive a request, open connections, concurrent runs, and queued messages have limits.
- **No internal text leaves.** A failed, blocked, or limited task has a fixed message; the recorded reason, which can hold
  provider errors, guardrail names, or paths, stays in the event log. The access log has no message text.
- **Tasks are not listed.** A task is read by its random id only, and runs started without A2A are never visible. All
  holders of the token are one caller to this server: whoever has the token and a task id can read or cancel the task.

See the [A2A Server Guide](guides/A2A_SERVER_GUIDE.md#security).

## Long-Term Memory

- **Off by default.** Without `--memory-db` (or `MULTIBOT_MEMORY_DB`) no memory tools exist and nothing is stored.
- **What is stored.** The text and JSON metadata a bot or human writes (after redaction), with created/updated times,
  an optional expiry, a version, and provenance: the run id, step, bot, and `action_requested` event sequence number
  of a bot's write, or the `--by` name of a CLI write or import. Every version stays in the key's history.
- **Redaction.** Every write passes through the observation redactor (emails, phone numbers, SSN-like numbers,
  `Bearer`/`sk-` tokens become placeholders), in the text and in metadata string values; keys and namespaces that
  contain such values, and metadata field names that do, are refused, and so are metadata numbers that look like
  personal data (they are not redacted, so other numbers keep their JSON type). Detection is pattern-based: names,
  addresses, and free-text secrets are not caught.
- **Scopes.** Memory tools obey `allowed_tools`, bot scopes, and `require_approval` like every tool, and each call is
  also checked against the run's namespace scopes. Out-of-scope reads and writes are refused, recorded, and change
  nothing. Memories become model input in later runs, so a bot that can write a shared namespace can plant
  instructions for every bot that reads it: keep write scopes narrow (`agents/{bot}`) and gate writes with
  `--require-approval memory_put` where it matters.
- **Retention.** `--memory-ttl-seconds` (or a call's `ttl_seconds`) makes items expire; expired items are hidden at
  once, and `memory prune` erases them with their history, plus every history entry whose own expiry passed.
  Deleted text is overwritten in the database file (`secure_delete`); purges and prunes compact the FTS5 index and
  then checkpoint and truncate the write-ahead log. While another connection reads an older snapshot the `-wal` file
  cannot be truncated and can still hold erased text: the result reports `wal_cleared: false` (the CLI warns on
  stderr) until the last connection closes or a later `memory prune` truncates it.
- **Deletion.** `memory delete` removes an item and records the delete in its history; `--purge` erases the history
  too. Event logs are not touched: runs that read or wrote a memory keep their recorded copies (`memory_read` hits,
  `memory_write` text, and the model's raw tool request), which is what makes replay and forks deterministic. To erase
  a memory completely, purge it and delete the runs that recorded it.
- **Isolation limits.** Scopes govern the store, not a run's context: within one run every bot sees the run's
  observations, including memories an earlier bot recalled, and forks inherit them. Run bots whose memories must stay
  private in separate runs. Namespace prefixes match case-sensitively, like the scope checks, and `{bot}`/`{run}`
  expand to the id verbatim (an id that is not a safe namespace segment is encoded from its SHA-256), one placeholder
  per namespace segment, so distinct ids never share a namespace.
- **Integrity.** Each memory call's event and its `action_result` are one transaction, every write runs under
  SQLite's write lock, and an `unchanged` write adds no version. The store is a separate database from the event log:
  a crash after a write commits but before it is recorded makes `resume` re-run the step (at least once, like every
  side-effecting tool), and an approved call is never re-executed. `--memory-db` and `--output-file` may not name the
  event log, the memory store, or their SQLite files (compared by path before either file is opened). With
  `--guardrails`, `tool_result` checks cover everything a memory event records (hit metadata and provenance, a
  write's text and metadata), and a blocked result is withheld from the memory event too. See the
  [Long-Term Memory Guide](guides/LONG_TERM_MEMORY_GUIDE.md#safety-and-limitations).

## Guardrails

- Checks happen before the step they guard: the goal never reaches a provider, a rejected or blocked call never runs,
  a blocked tool result never reaches the model (its `action_result` keeps only a placeholder, its SHA-256 digest,
  and its size), and a blocked final answer is never accepted (no `final_output`, no `--output-file`).
- Every check is recorded (`guardrail_result`) in the same transaction as its consequence, and the guardrails are
  recorded with their SHA-256 digest in the run's first event: `resume` refuses different guardrails and never
  imports custom checks from an event log; `fork` inherits them or records the replacement as an override.
- Reasons and metadata of the built-in checks never quote the checked content (`json_schema` records an error count,
  not locations), deny patterns are named by label or number, never quoted, since a pattern can itself be a secret,
  and a crashing check is recorded by its exception type only. A withheld tool result's metadata is dropped too. The
  run's failure reason names the guardrail but not its check's reason, so traces export reasons only with
  `--include-content`, redacted.
- `tool_args` checks arguments exactly as tools receive them (no trimming; backslashes and control characters are
  refused; every string in nested arrays and objects is checked), refuses URLs with backslashes or whitespace, and
  with `path_root` follows symlinks the way `readonly_file` does. Deny patterns may hold at most one unbounded
  repetition and search at most 65,536 characters (a longer text fails closed), since Python's `re` has no timeout.
- Pattern, PII, and credential checks are heuristics, not a security boundary: they miss obfuscated or paraphrased
  content. Custom checks (`module:function`, `file.py:function`) run in-process with the CLI's privileges; reference
  only code you trust. See the [Guardrails Guide](guides/GUARDRAILS_GUIDE.md#safety-and-limitations).

## Provider Credentials

API credentials are read from environment variables, not added to events as configuration. **The raw
SQLite log is not a redacted export**: goals, model observations, tool arguments/results, and approval
decisions may contain sensitive text supplied by operators or tools. Don't put secrets in those inputs
or publish a real run's log. The [reviewer demo](use-cases/USE-CASE-gated-rollback.md) uses synthetic data.


## Typed Bot Handoffs

Handoffs only succeed for bots registered in the runner registry. Destination
bots receive a replaced tool allowlist; tools outside that frozenset remain
blocked. Unknown bot ids fail closed. A handoff lasts only for its own run:
every `run()` starts with the runner's constructor bot and allowlist, so a
reused runner never hands one run's bot scope to the next.

## Automated Security Scan

The [Security Scan workflow](../.github/workflows/security.yml) runs on every pull request to `main`, on every push to
`main`, and every Monday: `pip-audit` checks the installed packages against published vulnerabilities, and
`bandit -r src -ll` checks the source for insecure patterns of medium severity and higher. A finding fails the check.
The few accepted false positives are marked in the code with `# nosec`, one rule id, and the reason.

## Known Limits

The only network service is [`a2a serve`](#a2a-server), and there is no remote terminal control. It has one shared token: add per-user authentication, TLS, rate limits, and workspace isolation in front of it before you expose it to callers you do not trust.
- `yaml_to_json`: converts a constrained safe YAML subset to canonical JSON (sorted keys, 2-space indent) via the same stdlib-only subset parser as `yaml_format` (no PyYAML); rejects anchors, aliases, tags, constructors, oversized input/results, and non-finite numbers; never executes code.
- `csv_diff`: compares two CSV documents by one or more primary-key columns via stdlib `csv` and returns JSON key maps for added, removed, and changed rows (`left`+`right`+`key`, or `<<<CSV_DIFF>>>`/`<<<CSV_DIFF_KEY>>>`); rejects empty/oversized/malformed input, missing/duplicate/empty keys, and row/column overages; never executes code or makes network requests.
- `json_flatten`: flattens nested JSON objects/arrays into dotted/bracket keys via stdlib `json` (optional `separator` default `.`; max 20_000 chars input, 2000 keys); rejects empty/oversized/malformed/over-expanded input; never executes code or makes network requests.
- `json_diff_paths`: compares two JSON documents via stdlib `json` and returns only sorted differing paths in dotted/bracket notation (`text`+`other`, or `<<<JSON_DIFF_PATHS>>>`; max 20_000 chars per document, 2000 paths); rejects empty, oversized, malformed, non-finite, ambiguous, over-expanded, or oversized-output requests; never executes code or makes network requests.
- `json_patch_apply`: applies up to 200 RFC 6902 `add`/`remove`/`replace`/`move`/`copy`/`test` operations to bounded JSON (`text`+`patch`, or `<<<JSON_PATCH>>>`) via stdlib only; validates RFC 6901 paths, finite JSON, array bounds, and output size; never executes code or makes network requests.
- `json_unflatten`: rebuilds nested JSON objects/arrays from dotted/bracket flat keys via stdlib `json` (optional `separator` default `.`; max 20_000 chars input, 2000 keys); rejects empty/oversized/malformed/non-object input and conflicting paths; never executes code or makes network requests.
- `text_center_lines`: centers each non-empty line to a target width with leading/trailing ASCII spaces (`width` default 80 range 1..200; optional `skip_first`; accepts `<<<TEXT_CENTER_LINES>>>`); rejects empty/oversized/invalid input and oversized output; never executes code or makes network requests.
- `text_justify_lines`: formats non-empty lines with left/right/center/full justification (`width` default 80 range 1..500; optional `skip_first`; accepts `<<<TEXT_JUSTIFY_LINES>>>`); preserves line endings, never truncates content, and rejects invalid or oversized input/output; never executes code or makes network requests.
- `text_margin_lines`: adds left/right ASCII space margins to each non-empty line (default left/right 0; optional skip_first); accepts text+options or `<<<TEXT_MARGIN_LINES>>>`; max 20_000 chars; never executes code or makes network requests.
- `mime_attachment_cid_map`: parses raw MIME and returns a JSON map of Content-ID tokens to attachment `filename`/`content_type` metadata (angle brackets stripped); never returns payloads or makes network requests.
- `mime_attachment_ctypes`: parses a raw MIME message via stdlib `email` and returns only a JSON list of decoded attachment `filename`/`name` parameters with declared `content_type` values (default `application/octet-stream`); rejects empty/oversized/malformed input; never returns payloads, executes code, writes attachments, or makes network requests.
- `mime_attachment_disposition`: parses a raw MIME message via stdlib `email` and returns only a JSON list of Content-Disposition `filename` and `disposition` values for attachment/inline parts; rejects empty/oversized/malformed input and never returns payloads, executes code, writes attachments, or makes network requests.
- `mime_attachment_encoding`: parses bounded raw MIME via stdlib `email` and returns only decoded filenames with normalized Content-Transfer-Encoding values (`7bit` when omitted); rejects malformed or oversized input/output and never decodes or returns payloads, executes code, writes attachments, or makes network requests.
- `mime_attachment_filenames_unique`: parses raw MIME and returns a JSON map of original attachment filenames to unique disambiguated names when duplicates exist (append -2/-3 before extension); never returns payloads or makes network requests.
- `text_pad_lines`: pads each non-empty line to a target width with leading/trailing ASCII spaces (`width` default 80 range 1..200; `side`: left/right/both default right; optional `skip_first`; accepts `<<<TEXT_PAD_LINES>>>`); rejects empty/oversized/invalid input; never executes code or makes network requests.
- `text_slug_lines`: slugifies each line independently with bounded Unicode-to-ASCII normalization (`separator` default `-`; `lowercase` and `skip_empty` default true; accepts `<<<TEXT_SLUG_LINES>>>`); preserves line endings and rejects invalid or oversized input/output; never executes code or makes network requests.
- `text_title_lines`: title-cases each line independently (`skip_empty` default true; `lowercase_first` default false; accepts `<<<TEXT_TITLE_LINES>>>`); preserves line endings and rejects invalid or oversized input/output; never executes code or makes network requests.
- `text_unique_lines`: deduplicates lines in first-seen order (optional `strip`, default true; accepts `<<<TEXT_UNIQUE_LINES>>>`); rejects empty/oversized/invalid input; never executes code or makes network requests.

## Checkpoint resume

Durable checkpoint resume for ODA runs is available via `resume`. A finished run (`succeeded`, `failed`,
`cancelled`, or `output_invalid`) is never re-executed: `resume` returns its recorded outcome and appends no events, so tools
with side effects are not repeated and removing the cancellation file does not reopen a cancelled run.
A run paused awaiting approval resumes only after a decision (otherwise `resume` exits 3 and writes nothing),
unless the cancellation file exists, which cancels it without running the gated call.
