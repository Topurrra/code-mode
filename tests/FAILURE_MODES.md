# Failure modes and invariants

Written before the code. The unit cases in `test_pure_logic.py` and the
scenarios in `e2e.py` come from this list, not from reading the implementation.
Each item has an ID that the tests quote.

## Invariants (asserted end to end, on the real CLI)

- **I1** An execution has exactly one `start` and at most one `end`. A pass
  ends in exactly one of completed, paused, error.
- **I2** A call whose decision is "ask" has no side effect before an approval
  for its sequence number is in the log.
- **I3** Replaying a completed execution from its log, with no live calls,
  gives the same result hash.
- **I4** A tool result reaches the caller only if the code returns or prints
  it, and the returned payload respects the output budget.
- **I5** The sandbox process does not see the host's environment variables.
- **I6** Nothing the code prints, including JSON-looking lines and raw
  descriptor writes, breaks the protocol.
- **I7** Exit codes are 0 completed, 1 failed, 2 usage or config, 3 paused,
  4 verification mismatch, 5 not found.
- **I8** After any failure the next command works.
- **I9** An approved call runs exactly once, and calls recorded before the
  pause do not run again.

## Schema to signature (`schema_sig.py`)

- **S1** The schema is missing, `None`, a boolean or a list. Must not raise.
- **S2** `type` is a list such as `["string", "null"]`.
- **S3** There is no `type` but there are `properties`.
- **S4** A name is in `required` but not in `properties`.
- **S5** Required parameters must come before optional ones, each group in
  schema order.
- **S6** A property name is not a Python identifier (`weird-name`, `2fa`,
  `has space`) or is a keyword (`class`, `from`). The signature must not show
  it as a bare parameter.
- **S7** `enum` with mixed types, with quotes inside strings, or with many
  values.
- **S8** Nested arrays, and arrays with no `items`.
- **S9** `anyOf` or `oneOf`, with duplicates and with null; `allOf`.
- **S10** `$ref` into `$defs` or `definitions`; a ref whose target is missing;
  a schema that refers to itself.
- **S11** A schema nested far deeper than any sane tool. Must terminate with
  bounded output.
- **S12** A tool with a very large number of parameters. The compact form must
  stay short.
- **S13** `const`.
- **S14** `type` is not a string, or is a name JSON Schema does not define.
- **S15** `additionalProperties` carrying a type.
- **S16** No output schema.

## Tool name sanitizing (`catalog.py`)

- **N1** Dashes, dots, slashes, spaces.
- **N2** A leading digit.
- **N3** A Python keyword.
- **N4** Empty, or nothing but symbols.
- **N5** Two names that collide after sanitizing. Both must stay callable and
  the outcome must not depend on listing order.
- **N6** Leading underscores and dunder names, which would shadow attributes
  of the proxy object.
- **N7** A sanitized name must always be a valid identifier.

## Policy (`policy.py`)

- **L1** A path matches allow and deny: deny wins. Ask and allow: ask wins.
- **L2** Nothing matches: the default applies, and the default is "ask" when
  the config does not set one.
- **L3** Matching must be case-sensitive on every platform.
- **L4** `*` crosses the dot between connector and tool.
- **L5** A misspelt mode, default or decision is a config error, never a
  silent allow.
- **L6** A pattern that is not a string is a config error.
- **L7** An unbalanced `[` in a pattern must not raise.
- **L8** Observe mode computes the same decision and marks it not enforced.
- **L9** A rule is written with the server's spelling of a tool name
  (`files.delete-file`) and the program uses the sanitized one
  (`files.delete_file`). The rule must apply under both spellings.
- **L10** A paused call is approved after the policy changed to deny it.
  Deny must win over the approval, and the outcome must say the policy
  changed.
- **L11** A rule with argument patterns matches only when every named
  argument is present and matches: nested paths, list indexes, values that
  are not strings, a missing argument, an index out of range.
- **L12** A rule object with an unknown key, no tool, or patterns that are
  not strings is a config error.
- **L13** `approve`, or `run --interactive`, is started by a process with no
  terminal on stdin, which is what an agent's shell tool is. It must be
  refused unless the config allows it, and nothing pending may run.
- **L14** A paused execution is approved long after it paused. Past the
  time-to-live the approval is refused unless the person insists.
- **L15** The decision shown by `describe()` is for the tool alone. When a
  rule for that tool looks at arguments, the output must say so.
- **L16** `approve` is started with the null device on stdin: `< NUL`,
  `< /dev/null` in a POSIX-style shell, or a shell tool that gives its
  commands no input. On Windows `isatty()` is true for every character
  device, and the null device is one, so the process passes for a person at
  a keyboard. It must be refused like a pipe. The other side: a real
  terminal must still be accepted, or nobody can approve.
- **L17** A program makes many gated calls one after another, and a person
  approves in advance (`approve --same-tool`, `approve --all-remaining`) so
  that it does not pause at each. Every way this could let more through
  than the person agreed to:
  - `--same-tool` must cover later calls to the tools approved now and no
    other tool; `--all-remaining` every later call the policy asks about;
  - neither may cover a call a deny rule forbids;
  - neither may reach another execution, not even the same program run
    again;
  - both end when an approval would (`approval.ttl_s`), after which the
    next call pauses;
  - both need a terminal like any approval, and there is no way to give
    one from a program or through the MCP server;
  - a project must be able to narrow them (`approval.standing`:
    `same-tool`, `off`), and what it does not allow is refused before
    anything runs;
  - the log must still answer "who allowed this call" for each call: a
    call that runs under an approval in advance gets an approval entry of
    its own, before it runs, that names the person and the approval;
  - the outcome must say what was approved in advance, by whom, until
    when, and how many calls ran under it, so that the next person to
    approve something for the execution sees it.

## Output budgets (`truncate.py`)

- **T1** Text at or under the budget comes back unchanged and unflagged.
- **T2** A budget of zero, a negative budget, or one smaller than the marker.
  Must not raise or loop, and the output stays bounded.
- **T3** A dict or list over budget. The result must be flagged and must not
  be a cut-off string passed off as the value.
- **T4** The marker says how much was dropped.
- **T5** Head-and-tail log truncation keeps both ends.
- **T6** Lengths exactly at the budget and one over.
- **T7** The bounded log buffer under a flood: memory stays bounded and the
  dropped count is right.

## Fingerprints (`jsonutil.py`)

- **F1** Key order must not change a fingerprint.
- **F2** Different arguments, a different name or a different kind must change
  it.
- **F3** NaN and infinities are refused rather than hashed.
- **F4** Non-ASCII text hashes the same on every platform.

## Configuration (`config.py`)

- **G1** An unknown top-level key, or an unknown key inside a section.
- **G2** A connector name that is not an identifier or is reserved.
- **G3** An unknown connector type.
- **G4** A limit that is zero, negative, or not a number.
- **G5** `${VAR}` where the variable is not set.
- **G6** A config file that is not valid JSON, or is not an object.
- **G7** `executor.command` without the `{bootstrap}` placeholder.

## What a program is given (`sandbox_runner.py`, `truncate.py`, `runtime.py`)

- **H1** `search()` finds more entries than it returns. The list must carry
  the total, and a caller who reads only the outcome must be able to see that
  the list stops short.
- **H2** A program treats the dict from `describe()` as text: prints it,
  slices it.
- **H3** `grep`, `tail`, `head` and `summarize` are given empty text, `None`,
  a list of lines, CRLF text, a pattern that matches nothing, more matches
  than the limit, context ranges that overlap, a line far longer than the
  width.
- **H4** `shape()` is given deep, wide and odd values: the depth and key caps,
  an empty list, a tuple, a value JSON cannot hold. The host's copy
  (`shape_of`) and the sandbox's must agree.
- **H5** `repeat()`: some runs raise, `ok` raises, the result says
  `"ok": false`, `until_fail` stops early, `keep` is smaller than the
  failures, `n` is zero. The counts must add up, and every run must be a
  recorded call so the execution replays.
- **H6** `call(..., on_error="return")` when the call fails, when it works,
  and with a misspelt mode.
- **H7** Program arguments: a value that is JSON, plain text, text with `=` in
  it, a repeated name; `--args-json` that is not an object; and a paused
  execution, which must resume with the arguments it started with.
- **H8** A program fails after doing its work. Its top-level variables must
  be recoverable: values JSON cannot hold are skipped, the smallest are kept
  when the budget is short, the API's own names are left out, and the
  outcome shows shapes, never the values.
- **H9** The program ends with a block whose last statement is a bare value.
  The null result must come with a warning; a block that ends in a call must
  not warn. Since H19 such a block is a loop or a `finally`: an `if`,
  `with` or `try` gives the value of its branch.
- **H10** A string literal was broken by a shell (a real line break inside
  the quotes), or a Windows path started a `\U` escape. The error must say
  what probably happened and what to do.
- **H11** The host process dies while the program is in a loop that makes no
  request. The sandbox process must exit too.
- **H12** `--select` with a path that does not exist, a list index, a value
  over the output budget, and a result that is not there because the
  execution failed.
- **H13** "What does this one server offer?" `search()` with a namespace
  must return only that namespace's entries: all of them for an empty
  query, in the server's order, with the policy of each and the honest
  total; the matching ones for a query. `helpers` lists the project's helper
  functions. A namespace that does not exist is an error that names the
  ones that do. A search with no namespace must be recorded exactly as it
  was before the parameter existed, or an execution paused under the older
  runtime would no longer resume.
- **H14** One option under two names: `call(..., on_error="return")` and
  `parallel(..., return_errors=True)` mean the same, and a program that
  writes the first spelling on `parallel()` gets a `TypeError`. `parallel()`
  must take `on_error` with the same two values and the same complaint
  about a misspelt one; the older spelling must keep working; the two given
  together and disagreeing must be an error, not a silent choice.
- **H15** A program opens a file of the project by a relative path. It runs
  in an empty folder of its own, so the file is not there, and the error
  says only "No such file". The program must be able to learn where the
  project is (`project_root`), in a helper too; the failure must say what
  happened and what to write instead; and the value must be the one the
  execution started with on every later pass, or a resumed program would
  see another folder than the one it was approved for.
- **H16** A listing shows one line of each description, cut at 160
  characters. A caller that builds something from the list (a prompt, a
  table of tools) needs the whole text and would ask once per tool. On
  request (`search --full`) the listing must carry whole descriptions, with
  the same limit and the same marker as `describe`; without the request it
  must stay as short as it was.
- **H20** A program gets an error with no hint: a tool name that does not
  exist (the close names are only inside the message), or a tool that
  refused its arguments or reported a failure with nothing to act on. The
  program (and the agent behind it) follows a hint when there is one. An
  unknown tool must carry the close names in the hint, with the message as
  it was; a failed call with no hint of its own must get one that gives the
  tool's signature and says that `describe()` shows the schema. A failure
  that has a hint keeps it, and a policy denial or a timeout gets nothing
  added.
- **H21** Most tools publish no result schema, and a program guesses the
  names in a result and loses the run. After a call of such a tool succeeds,
  `describe()` must show the shape of its last result, as keys and types
  only, with a note that it was seen in an earlier call and is not a
  promise. The shape is taken after credentials were removed, holds no
  content, stays small however big the result was, and one tool's shape never
  replaces another's. A tool that has an `outputSchema` shows its schema and
  no shape; a tool that never ran shows neither. A cache folder that cannot
  be written must not fail the call. A paused program that is resumed must
  get the answers it got on its first pass, also when a call in between
  changed the remembered shape: `describe()` is read from the log, and
  `verify` must still hold. Forgetting the cached tool lists
  (`doctor --refresh`) must forget the shapes too.
- **H17** A value given with `--arg` looks like JSON (`1`, `false`, `1.10`,
  `[..]`) and is read as JSON. A program that expected the text
  (`args['dry'] == '1'`, `f"v{args['v']}"`, `args['tag'].startswith(..)`,
  `json.loads(args['l'])`) went wrong, `== '1'` silently. Making `--arg`
  text instead changes old programs silently the other way (`n * 2` gives
  `'33'`, a loop runs over characters, a tool gets `"3"`), so `--arg` stays
  JSON. A number from `--arg` must stay that number in every numeric use
  (arithmetic, order, `range`, truth, hash, a key, a tool argument, state,
  the result), and keep the text as typed for every use of text: `==` with
  text, `str`, an f-string, `len`, an index, a loop, `+` with text, a method
  of text. The first time the text side gives an answer a number would
  not, the program gets one warning for that name that names `--arg-text`.
  `true`, `false` and `null` must stay the real `True`, `False` and `None`
  (`is False`, `isinstance(.., bool)`, `shape()`): a bool cannot be
  subclassed, and compatibility wins. Read from `--arg` they come with a
  note, every run, that `== "false"` is not true and how to say which is
  meant; from `--arg-json` they do not. Lists, objects and text are what
  they were. `json.loads` on a value already read fails with
  a hint, and only that failure. `--arg-text` always gives text, and
  `--arg-json` refuses JSON that does not parse. The text is recorded next
  to the typed `args` (`args_text`), so a resumed, verified, reused or
  detached execution sees the same values; an execution recorded before the
  field resumes as it did.
- **H18** `return` at the top level of a program. `compile` refuses it, so
  the agent's natural way to end early was a SyntaxError. It must end the
  program with its value (bare `return`: null) from any depth of top-level
  code (inside `if`, `for`, `with`, `try`), run the `finally` blocks on its
  way out, not be caught by any handler of the program (`except Exception`,
  `except BaseException`, a bare `except`), leave a `return` inside a
  function alone, and pass `run --check`. The names it uses inside must not
  show among the variables of a failed program. A `with` block is left the
  way an exception leaves it: `__exit__` is told of an exception, and one
  that swallows every exception would swallow the return.
- **H19** The program ends with an `if`, `with` or `try` whose branch ends
  in a value. The result must be the value of the branch that ran (null for
  a branch that ends in something else, or when no branch ran), also for
  such a block nested in one, and a replayed pass must give the same. A
  program that ends in a loop, or with a value in a `finally` block, still
  gets null, with the warning of H9.

## Calls: time limits, queues, large results, reuse (`engine.py`, `config.py`)

- **C1** Two tools need different time limits, a quick one and a long one. A
  limit set for one tool must apply to that tool only; the first matching
  pattern wins; a connector's own limit applies when no pattern matches.
- **C2** A server that handles one request at a time is sent several calls
  in one batch. With `max_concurrency` 1 they must run one after another,
  and the clock of a queued call must not run while it waits.
- **C3** A call is ended by the program's time limit, not by its own. The
  error must name the right limit, and a program that handles it must get
  the chance to return what it already has.
- **C4** One call in a batch times out while the others finish in time. The
  others' results must reach the program.
- **C5** A tool result is larger than the size limit. The call fails, but
  the result must be saved, and the error must say where and that the call
  ran.
- **C6** One batch holds more calls than the call limit. It must be refused
  as a single recorded step, not expanded into an entry per call.
- **C7** A program fails late, is fixed, and is run again with `--reuse`.
  Steps that match the earlier execution must not run again; the first step
  that differs and everything after it must run live; a step that failed
  earlier must run again; a result must not be handed out for a tool the
  policy now denies; the earlier execution may not exist.
- **C8** `--check` on a program with a syntax error, on one that names a
  missing tool (by attribute, by `call`, in a `parallel` list), and on a
  tuple that only looks like a tool path. No tool may be called and nothing
  may be recorded.
- **C9** A connector's credential appears in a tool result or in an error
  message. It must be replaced before the value is recorded or reaches the
  program. A short value must not be treated as a credential.
- **C10** The `config` command must not print a literal value from a
  connector's `env`; a `${NAME}` reference is not the secret and is shown.
- **C11** The sandbox's loader reads its one line through a buffer. A second
  frame that is already in the pipe is read into that buffer and never
  reaches the runner, and the host waits for an answer that cannot come. No
  frame may be sent before the sandbox has said it is ready. Found on Linux,
  where both frames arrive together; `--check` did this.

## Long runs (`runtime.py`, `records.py`, `procutil.py`, `cli.py`)

- **R1** A program runs longer than the caller's shell lets a command run.
  Started detached, the command must return at once with the id, and the
  program must keep running after that command has exited.
- **R2** `get` on a running execution must show where it is: the calls that
  finished, the call in flight and for how long, and what the program has
  printed so far.
- **R3** `wait` with less time than the run needs returns "running" and
  exit 6; with enough time it returns the outcome and the usual exit code;
  on an execution that has finished it returns at once.
- **R4** `cancel` from another process stops a running execution: the
  outcome is Cancelled, what ran stays applied and what had not started does
  not run. On a paused execution it rejects; on a finished one it is refused.
- **R5** The process running an execution is killed outright (a shell
  timeout). The execution must not say "running" for ever: the next `get`
  reports Interrupted and how to continue, and the dead process's lock must
  not block the commands that follow.
- **R6** A detached worker exits before it takes the execution. The
  execution must end as Interrupted with the worker's own output, not sit
  in "starting".
- **R7** The log is read while a writer is in the middle of a line, or after
  one died there. A half last line is ignored; a damaged line in the middle
  is an error that names the file.
- **R8** Two processes find the lock of a dead process at the same moment.
  Only one may end up holding the lock; a lock whose owner is alive is never
  cleared.
- **R9** A program prints far more than the live-output budget while it
  runs. What is persisted during the run must stay bounded.
- **R10** A foreground run is interrupted from the keyboard. The execution
  must end as Interrupted, not stay "running".
- **R11** A process has exited and nobody collected it (in a container with
  no init process this lasts as long as the container). It still has an id
  and still accepts a signal. It must count as gone, or a lock it held
  would be held for ever. Found on Linux, in a container.
- **R12** A program runs for ten minutes, and the caller's shell cuts every
  command at about two. `wait ID --until-done` has no time limit of its own,
  so the caller can run it as one background command; while it waits it must
  say that it is alive (one short line on stderr every `--every` seconds:
  how long, how many calls are done, the call in flight), and stdout stays
  what `wait` prints, once, at the end. Ctrl-C leaves the execution running.
  A plain `wait` that runs out of time must name `--until-done` in its hint,
  or the caller writes a loop.
- **R13** `wait` is asked for one part of the outcome, or for several
  (`--select a --select b`, or `a,b`). One path keeps the shape it has on
  `get` (`select`, `value`); several give `select` as a list and `values` by
  path. A run started with `--detach` and `--select` has nothing to select
  yet; the outcome must say so and name the command that will work. A key
  of a result may itself hold a comma: a path that names such a key must
  still name it, as it did before a comma could separate paths.
- **R14** `get --select` on an execution that is still running. What exists
  (the output so far, progress, the calls, the arguments, the code) is
  returned. What does not exist yet (`result`, `variables`) must not look
  like an empty value or a wrong path, and must not be an error either,
  because callers poll with it: the answer is the running outcome (no
  `select`, the usual exit code), with a hint in front that says when it will
  exist and what to read meanwhile.
- **R15** A program keeps a flag in `state`; a later run finds it set,
  calls no tool and returns the old result at once, which looks like a
  success. When a program completes with no tool call although `state` was
  not empty when it started, the outcome says so. It must not say it when a
  tool was called, nor when `state` was empty.

## MCP servers as they really are (`connectors/`, `catalog.py`)

- **M1** A server takes longer to start than the default allows. A
  connector's own `startup_timeout_s` must cover it; without one the error
  must name that setting.
- **M2** A server prints lines that are not protocol messages to stdout and
  ends its lines with CRLF. Calls must still work.
- **M3** A server exits in the middle of a call. That call fails and shows
  the server's stderr; the next call must find a new server process; an
  answer or an end-of-stream from the old process must not reach a request
  sent to the new one.
- **M4** A tool returns plain text, JSON as text, the text `42`, two text
  blocks, an image. Each must give a predictable value, and
  `parse_json_text: false` must keep text as text.
- **M5** A tool's schema and description are hundreds of kilobytes.
  `describe()` must still answer within the size of one value and say that
  the schema was shortened; the steps of shortening must end.
- **M6** A server echoes its credential back: in a result, as a key, in an
  error message. None of them may reach the program, the outcome or the log.
- **M7** A long call reports progress. A watcher must be able to see the
  last report while the call is still running.
- **M8** The gateway gives up on a call. The server must be told, so that it
  can stop the work.
- **M9** A server ignores the end of its input. After the run neither it nor
  a process it started may be left running.
- **M10** Three tool names of one server become the same identifier. All
  three must be callable and each must reach its own tool.
- **M11** A batch reaches several servers, one slow to start and one that
  never starts. They must be started side by side, and the one that fails
  must not cost the others their results.
- **M12** Streamable HTTP: a JSON answer; an event-stream answer with
  progress before the result; the session id and the protocol version on
  later requests; a session the server has forgotten; a URL that is a web
  page; credentials that are missing; a call over its time limit; the
  session ended when the run ends.
- **M13** HTTP+SSE: the endpoint event; data spread over several lines;
  comment lines; an event with no data; a stream that ends in the middle of
  an event; a server that never names its endpoint.
- **M14** The tool list of a server is cached on disk. A later run must not
  start the server just to list its tools; editing the server's script must
  drop the cached list at once; a tool the cached list does not have must be
  looked up on the server before it is called unknown; an entry past its
  time limit, or with the cache turned off, is not used.
- **M15** A command is run from a folder below the project root, with no
  `--config`. The config must be found above, and the servers' relative
  paths and the data directory must then be read from the root. With
  `--config` (or `CODEMODE_CONFIG`) a relative path is read from the current
  directory first, as it always was, and from the folder of the config when it
  is not found there: a server's `cwd` and the file parts of its command, a
  `commands` connector's `cwd`, an OpenAPI `spec` file, the helpers folder and
  a guidance file; one that is in both places is read from the current
  folder. A file that is in neither place must be reported with both folders
  it looked in. The search must stop at the repository root and at the home
  folder.
- **M16** In a process that serves many executions, a server's script is
  edited between two of them. The second must talk to the new code.
- **M17** A stdio server needs variables of the host that the base list
  does not hold. Without `inherit_env` it must not get them: the whole host
  environment holds every credential the host has. With a name or a glob in
  `inherit_env` it gets exactly those, and `true` gives all. Names compare
  the way the platform compares them: a pattern written in another case
  matches on Windows and does not elsewhere. A value of the wrong shape is a
  config error. The same code serves the commands connector.
- **M18** A variable reached a server or a command through `inherit_env`,
  under a name that says it holds a credential, and is echoed back. It must
  be removed from the result like one named in `env`. A variable of the base
  list is never treated as one, whatever it is called.
- **M19** `inherit_env` names a family of variables (`MYTOOL_*`) and one of
  them must not reach the server: it changes what the server prints, or it
  is a credential the server has no use for. A name or a glob after `!`
  must be left out whatever else matches it, a variable of the base list
  included; `["*", "!NAME"]` is everything but that one; the order of the
  entries must not matter; `!` with nothing after it is a config error.
- **M20** A stdio server answers one request at a time, and a long call (a
  build, a test suite) holds it for minutes while reads and commits wait.
  With `processes` above 1 a short call must run on another copy while the
  long one runs, measured by what the servers record, not by the clock of
  the caller; without the setting the same two calls must not overlap.
  Copies start only when every copy started so far is busy: looking up the
  tools (`doctor`, `init`, a search) starts one. N calls plus one: the last
  waits for a free copy, and its time limit starts when it gets one;
  `max_concurrency` set too is the smaller of the two. A copy that crashes
  mid-call while another is busy fails that call only: the other call keeps
  its result and the next call to the crashed copy starts it again. A
  credential echoed back by the second copy is removed like one from the
  first. When the gateway gives up on a call, the cancel must reach the copy
  that has it. After the run no copy may be left running. A value of
  `processes` that is not a whole number from 1 to 8 is a config error.
  The gateway frees a call's place when it gives up on it, while its copy
  may still be busy: a later call then passes the queue and finds no free
  copy. It must not wait for ever and start once nobody wants it (in
  `serve`, after its execution has ended): it waits as long as its own time
  limit, then fails as a timeout that says no copy was free and that it
  never started, and the tool never runs. A copy whose last call timed out
  may still be at work on it (with the default `on_abandon`, a server that
  ignores the cancel goes on): the next call must go to another idle copy
  or a new one, measured by which server recorded it and when, and only
  when there is neither to that copy; once a call on it gets an answer it
  is trusted again.
- **M21** Some tools of a server must never overlap (two builds in one
  folder), while the others may. `serial` names them by glob, under either
  spelling of the name (the program's or the server's own). Two calls of
  tools it names must not overlap, measured by the server, even when there
  are free copies; a call waiting for its turn holds no place in the
  connector's queue, so the connector's other tools pass meanwhile; its
  time limit starts when it starts; a program that runs out of time while
  one waits is told it never started and why. A pattern that is not a
  non-empty string is a config error. The gateway gives up on a serial call
  that is still running (the tool ignores its time limit): its turn must
  last until the connector's call has returned, or the next serial call
  starts beside it, measured by what the tool saw running when it started.
  A serial call given up on while it still waits for its turn, or for its
  place in the queue, must not keep the turn; on every path the turn is
  given back once. What it does not promise, and must say: the lock is one
  per connector in one process, so it holds within one execution (and one
  `serve` process), not between two separate runs; and a server that goes
  on working after its call timed out is only known to have stopped with
  `on_abandon: "restart"`.
- **M22** The pure parts: which copy takes a call (the first idle one in
  order whose last call did not time out, then a new one while there are
  fewer than N, then an idle one whose last call timed out, else wait); how many
  calls of a connector may run at once (`max_concurrency`, `processes`,
  both, neither); whether a tool is named by `serial` (either spelling,
  globs, an empty list).
- **M23** The gateway gives up on a call (its time limit, a cancelled
  execution) and the server ignores "cancelled": it keeps working, and a
  server that takes one request at a time makes the next caller wait behind
  work nobody wants. With `"on_abandon": "restart"` the server gets a short
  grace time to end the call; then it must be stopped with everything it
  started, the abandoned call's error must say so, and the next call must
  reach a new server, not queue behind the old one. Without the setting,
  nothing changes: the server is told and kept. Any other value is a config
  error. In a process that serves several executions, each has a step 3:
  cancelling step 3 of one execution must find that execution's request
  and no other, or "restart" would stop a server that is busy for another
  execution. The watch may only ever stop the server process the request
  was sent to.
- **M24** A server starts a build through a wrapper that exits at once.
  Stopping the server must stop the build too, although its parent is gone:
  on Windows, `taskkill /T` follows parent ids and does not reach it, so
  each server is put in a job object of its own. A server already in a job
  that allows no nesting is left as it was. The other side must hold too:
  a server that exits by itself (politely, at the end of a run) leaves what
  it started running, an app a tool opened for the user, say, on Windows as
  on POSIX. The job is ended only where the server is stopped, never when
  the runtime exits, and its handle is let go once the server is gone.
  Stopping a server (a watch thread) and closing it may happen at once:
  exactly one of them may close the handle, since a handle closed twice
  may close an unrelated one that got the same number.

## A project's commands as tools (`connectors/commands.py`)

- **K1** A command uses a parameter that is not declared; a conditional part
  is malformed; a parameter has an unknown type, or a default that does not
  fit its type; the tools object is empty; the program to run is itself a
  parameter, which would make the tool run anything. All are config errors
  at load.
- **K2** A value holds spaces, quotes, `;`, `&&` or starts with a dash: it
  must stay one argument. A list parameter becomes one argument per item. A
  conditional part appears only when its parameter was given. Doubled braces
  are literal braces.
- **K3** A call has an argument that is not declared, lacks a required one,
  or gives a value of the wrong type or outside the enum. It must fail
  before anything runs, and say what the tool takes.
- **K4** The caller sets environment variables. The names the project
  allowed pass; any other is refused before anything runs. Variables of the
  host are not passed unless the project says so.
- **K5** A command prints more than the output budget, or more than fits in
  memory. Both ends must be kept, the sizes must be the real ones, the cut
  must be marked, and the whole output must be in a file.
- **K6** A command runs past its time limit after starting a child. Both
  must be stopped, and the result must say so and keep the output so far.
- **K7** The program is not on PATH. The failure must say what to check.
- **K8** A command exits with a code other than zero: `ok` is false and the
  code and output are there. A tool may declare other codes as fine.
- **K9** Output that is not UTF-8, and CRLF line ends.
- **K10** The output of a command holds a credential from the connector's
  environment. It must not reach the program.

## An HTTP API as tools (`connectors/openapi.py`)

- **A1** A policy rule is written over tool names, and for an HTTP API the
  thing to decide on is the method. The name of every tool must start with
  its method (`get_`, `post_`, `delete_`), so `api.get_*` is every GET and
  nothing else. Two routes whose names come out the same (`/a-b`, `/a_b`)
  must both be callable and each must reach its own route; the root path
  must have a name.
- **A2** A document is written by somebody else: a parameter given once for
  a path and again for one operation (the operation's wins); a parameter, a
  body or a schema that is a `$ref`; a schema that refers to itself; a
  reference into another file. Each must give a tool that can be listed and
  called, and a schema that ends. A body whose references reach hundreds of
  schemas must stay under a size, and say which schemas are not shown.
- **A3** A path value that would change the route: `a/b`, `x?y=1`, `#`, a
  space, `..`, `.`, an empty text. It must reach the API as one segment, or
  be refused before anything is sent: a rule that allows one route must not
  let a value reach another.
- **A4** Query values: a list (repeated, or joined when the document says
  so), a boolean, an object, a value with `&` and `=` in it. A query value
  the config sets for every request (an API key) must not be a parameter,
  and a caller must not be able to replace it.
- **A5** Headers. A header the document declares is sent. `Authorization`,
  `Accept`, `Content-Type` and every header the config sets are not
  parameters: a program must not be able to replace the credential. A value
  with a line break in it is refused.
- **A6** Bodies: JSON, a form, plain text. A body the connector cannot send
  (multipart, bytes): the tool must say so in its description, and a call
  must fail before anything is sent. A required body that is missing.
- **A7** An argument the tool does not take, or a required one that is
  missing. It must fail before anything is sent and list the parameters.
- **A8** Answers: JSON; none (204); text; bytes that are not text (described,
  not returned); an answer larger than the limit (the call fails and says
  the size; memory stays bounded however much the API sends).
- **A9** The API answers with an error status. The program must get the
  status, the route and the start of the body, marked when it was cut; 401
  and 403 must say how to set a header; an error or a timeout after a write
  must say that the write may have happened.
- **A10** The API answers with a redirect. It must not be followed: the
  headers hold the credential, and the address comes from an answer. The
  failure must name the address.
- **A11** Where requests go. `base_url` in the config wins. Otherwise the
  first server of the document, with its variables filled in; a relative
  one is read from the address the document came from. A document in a file
  that names no full address must be an error that names `base_url`. A
  document fetched from one host that names another host for the API must
  be refused until the config names that host: requests carry the
  credential. A path that does not start with a slash is not an operation
  (joined to the address it could name another host). The connector's
  headers must not be sent with the request for the document itself.
- **A12** The document cannot be used: the file is not there; it is YAML;
  it is Swagger 2.0; it has no paths; the address answers with an error.
  Each must be a failure of that one namespace that says what to do, and
  the other namespaces must keep working. A config that names no document,
  or writes a user name or a password into an address (an address is quoted
  in messages), is a config error.
- **A13** The API echoes the credential back, from a header or from a query
  value of the config. It must not reach the program.
- **A14** The tool list is cached on disk. Editing the document's file must
  drop the cached list at once.
- **A15** A program reads, then writes. The write is asked about, and after
  approval the read must not be sent to the API a second time.

## Project helpers (`helpers.py`, `sandbox_runner.py`, `runtime.py`)

- **P1** A helper calls a tool the policy denies, or one it asks about. The
  call must be decided exactly as if the program had made it: denied, or
  paused with nothing run.
- **P2** A helper file does not parse. Programs that do not use it must
  still run; one that uses it gets an error that names the file and the
  line; `search()` lists the file as broken instead of leaving it out.
- **P3** A helper file is edited while an execution is paused. The resumed
  pass must run the helpers the first pass ran.
- **P4** A file name that cannot be a module name; a file that starts with
  an underscore (private to the project: not loaded); a helpers folder that
  does not exist; helpers larger than the size limit.
- **P5** Helpers use each other and `state`, and `from helpers import name`
  works.
- **P6** `search()` and `describe()` list helper functions with their
  parameters and the first line of their docstring. They are read, never
  run, on the host.
- **P8** A project has helpers and its agents write the same thing again as
  a script, because nothing told them. The instructions for the agents
  must list the helper functions, with their parameters and the first line
  of their docstrings, before the project's own text. With no helpers the
  block is as it was; a long list stops and says how many more there are; a
  helper file that does not parse, or a folder that is not there, must not
  cost the agent its instructions.
- **P7** A program asks for a helper module that does not exist. The error
  lists the ones that do.

## Setting a project up, and keeping it tidy (`project.py`, `records.py`, `sessions.py`)

- **U1** A server list in each client's shape (`mcpServers`, `servers`):
  entries with a command and arguments, with a URL (`http`, `sse`, no type),
  disabled entries, entries that are not objects; a file that is not JSON
  or has no list.
- **U2** A literal credential in a server's `env` or `headers`. It must
  never be copied into the config or printed; the config gets a reference
  and the person is told which variable to export. A reference stays a
  reference; one with a default loses the default; an editor's input
  reference becomes a variable. A credential under a name that says nothing
  (a password inside a URL, a token with a known prefix, a long opaque
  string) is caught by its value; a path, a URL without a password and a
  list of words are not.
- **U3** Server names that are not identifiers, that are names the sandbox
  uses, or that become the same name after cleaning. The runtime's own
  server in the list must not become a connector.
- **U4** The starting policy: tools a server marks read-only are allowed by
  name; a server that marks nothing is allowed by reading verbs; a tool
  marked destructive is listed under ask; deletes are denied; the default
  is ask.
- **U5** `init` where a config exists (refused without `--force`); with no
  server list and no repository (an error that says what to do); with no
  server list in a repository (a commands starter).
- **U6** `.gitignore`: entries are added once; an existing file keeps its
  line endings; nothing is written outside a repository.
- **U7** `doctor`: a server that is down fails its check with a hint; a rule
  that matches no tool is reported, a deny rule most loudly; a rule for a
  namespace that could not be listed is not called dead; `default: allow`
  and approvals without a terminal are warnings.
- **U8** A project that has never used the runtime is set up with the
  documented commands and nothing else: init, doctor, a first program, a
  write that pauses, an approval that needs a person.
- **U9** `prune`: old finished executions go, with their side files; one
  that a live process is running stays; a paused one goes only for its age;
  `--dry-run` removes nothing; a helper snapshot still in use stays; the
  count limit keeps the newest.
- **U10** Several agents on one data folder: `last` is the caller's own
  execution; two programs finishing at the same moment in one session lose
  none of each other's keys.
- **U11** The instructions for agents show only commands that exist, and
  the adoption guide carries the same text.
- **U12** A project keeps tool configs and scratch files in folders of its
  own. `init --out FILE` must write the config there, creating the folder,
  and put nothing in the project root; the commands it prints must name
  that config; `.gitignore` must get the folders the project really uses
  (the data folder from `--home`, the programs folder from `work_dir`) and
  no entry for a folder outside the project; the instructions must name the
  same folders. With nothing set, every one of these is as it was. A
  `work_dir` that is not a folder name is a config error.
- **U13** A project has things to tell its agents that the runtime cannot
  know. `guidance` in the config, a text or a file, must reach both places
  an agent reads: the description of the `execute` tool and the
  instructions, in both forms. A file is read when it is needed, so an edit
  shows without a restart. A text over `limits.max_guidance_chars` is cut
  and says how much is missing and where the whole of it is. A file that
  cannot be read fails `instructions` and `doctor`; the tool description
  says so instead of failing, because an agent that reads nothing else must
  not lose the tool over it. With no guidance both texts are exactly as
  before. A value that is neither a text nor `{"file": ...}` is a config
  error.
- **U14** `init --out` tells the person to name the config on every command.
  Under a command of the project's own that finds the config by itself
  (`CODEMODE_COMMAND` with no `{options}`) that is wrong advice: there is
  nothing to pass, and the commands `init` prints carry no `--config`. The
  note must not be printed there. Where the command does take the options
  (`{options}`), and with no such command, it must still be.

## Entry points, command hints, odd files (`main.py`, `launcher.py`, `textio.py`, `cli.py`)

- **E1** The interpreter is started in isolated mode (`python -I main.py`),
  which leaves the script's folder off `sys.path`. The package must still
  import.
- **E2** A hint names a command for a human to run. Pasted as printed, from
  another folder, it must reach the same execution: it has to repeat the
  launcher, `--config` and `--home` of the process that printed it.
- **E3** A config or a program file starts with a byte-order mark (UTF-8 from
  an editor, UTF-16 from a shell redirect), or has CRLF line endings.
- **E4** `run` is given no program and stdin is a pipe that stays open and
  empty. It must fail in bounded time instead of waiting for ever.
- **E5** A usage error with `--json` on the command line must still be one
  JSON object on stdout.
- **E6** `python -m codemode_runtime`, the package's `__main__.py` run as a
  script, and the installed `codemode` entry point must all be the same CLI.
- **E7** The host runs under the oldest Python it supports (3.9) and the
  sandbox under 3.8. A library call that a later Python added works
  everywhere else and fails only there (found: `init` could not write the
  config, because of an argument that file writing gained in 3.10). No
  check on a newer Python can see this: the check is the suites themselves,
  run under those two interpreters. `docs/VERIFICATION.md` says how.
- **E8** The runtime is started through a command of the project's own: a
  wrapper script, a task runner, a tool that ships a copy. A hint that names
  the interpreter and the script is then a command nobody types, and may
  not work. With `CODEMODE_COMMAND` set, every hint, `--help` and the
  instructions print that command. `{options}` in it is where `--config`
  and `--home` go; without it nothing is added, because such a command
  chooses them itself. Unset, empty or blank, nothing changes. The
  runtime's own server may then be in the project's server list under that
  command (`mytool code serve`): `init` must leave it out as it does under
  its own name, wherever the command is installed and whatever its
  extension, or a program could reach the runtime through itself.
- **E9** The caller has the name or the path of the log file, not the id
  (`ls .codemode/executions` shows `ex_X.jsonl`). Everywhere an execution is
  named, `ex_X.jsonl` and a path ending in it, with either kind of slash,
  must mean `ex_X`. Anything else that does not match keeps the same error.
- **E10** The console or the pipe has a legacy code page (`PYTHONIOENCODING=cp1252`)
  and a result, a log, an argument or an error message holds text that code
  page cannot encode (Georgian, for one). No command may fail on it, whether
  it prints JSON or text, a whole outcome or one `--select` value, on stdout
  or on stderr. What the stream cannot hold is written as backslash escapes.

## Fault scenarios (`e2e.py`, from the chaos list)

- **X1** The code loops forever.
- **X2** A tool stalls past its call timeout.
- **X3** The code floods stdout.
- **X4** The code writes straight to file descriptors 1 and 2.
- **X5** The sandbox process exits without finishing (`os._exit`).
- **X6** The executor prints garbage instead of frames.
- **X7** The executor never answers.
- **X8** A tool returns a value over the size limit.
- **X9** The code makes more calls than the limit.
- **X10** The code is not valid Python, or uses `return` or `await` at top
  level.
- **X11** The result is not JSON-serializable.
- **X12** The code changes its behaviour between the paused pass and the
  resumed pass (replay divergence).
- **X13** A second pass is started on an execution that is already running.
- **X14** An MCP server that fails to start, or a tool call the server rejects.
- **X15** An MCP client cancels a running execution.
- **X16** The model endpoint returns an error, or a tool call with malformed
  arguments.

## Performance & token-efficiency extensions (`test_pure_logic.py`, `test_isolated.py`)

- **P20** A pre-warmed sandbox standby process must never leak state, variables, or
  workdirs across executions, and closing the executor must terminate any parked
  standby process cleanly on Windows and POSIX.
- **P21** An HTTP/1.1 keep-alive connection pool must reuse open sockets across
  requests to the same origin, recover cleanly when the server closes an idle
  keep-alive socket before a subsequent request, and never automatically follow
  3xx redirects.
- **P22** Large `state` keys (>8 KB) omitted from the initial `run` frame must be
  preserved when untouched, loaded deterministically through a recorded `state_get`
  frame on first access, and pass `verify()` replay identically.
- **P23** Batch `describe([...])` and `search(..., describe=True)` must replay
  deterministically without re-reading changed schemas, and compact tool stubs
  must omit raw `inputSchema` boilerplate while keeping signature, params, and
  `lastResultShape`.
- **P24** The optional local idle-timeout daemon must reject unauthenticated
  requests, serve `run` / `search` / `describe` / `check` across calls, and exit
  cleanly on `stop` or idle timeout while removing its info file.
- **P25** The HTTP/1.1 keep-alive connection pool must retry a dropped stale
  socket only for safe, idempotent methods (`GET`, `HEAD`, `OPTIONS`) and never
  replay `POST` or `DELETE` writes onto a second connection.
- **P26** `mcp-http` (including when `HTTP(S)_PROXY` bypasses the pool) and
  `mcp-sse` must never automatically follow 3xx redirects or forward configured
  `Authorization` headers to a redirect target.
- **P27** Once the CLI has written a request to the local daemon socket, a
  dropped connection, timeout, or oversized response must raise
  `DaemonDeliveryError` instead of falling back to an in-process execution that
  could run a write twice, and editing the config file must invalidate an
  already-running daemon on the next call.
- **P28** `sandbox_runner.py` in `check` mode (`"check": True`) must inspect
  the AST and return `done` without executing the program body.
- **P29** `commands` connector array parameters must accept `"items"` (type
  `string`, `integer`, or `number` and optional `enum`), validate array items
  at config load and call time, and preserve the declared `items` schema in
  `list_tools()`.
- **P30** `"serial": true` on a `commands` tool must serialize calls to that
  tool within `parallel()` without blocking unrelated tools on the same
  connector, and grandchild process output must still be captured cleanly.
- **P31** `limits.max_result_chars` must treat `0` as unlimited (never cutting
  results) and `-1` as cut everything (budget `0`), while rejecting `< -1`.
- **P32** Tool `examples` (and `input_examples`) on `commands` and catalog entries
  must be validated at config load and surfaced by `describe()` (both full and
  compact).
- **P33** `catalog(namespace=None)` in the sandbox must return compact metadata
  for programmatic filtering, raise `UnknownTool` for bad namespaces, and
  replay deterministically under `verify()`.
- **P34** `mcp.expose_direct` must expose matching tools directly alongside
  `execute` on `McpServer` (without exposing `approve`), route every direct call
  through the same policy gateway and execution log, and still enforce
  `deny`/`ask` rules.
- **P35** `lastArgsExample` in `ToolListCache` must redact secrets (by explicit
  connector secrets, key name, or value pattern), cap long values/lists, and
  appear in `describe()` when no static `examples` exist.
- **P36** Multi-standby `executor.warm_pool_size` must park up to `N` ready
  standby sandboxes concurrently and kill all of them cleanly on `close()`.
- **P37** `compact_results: true` must losslessly encode homogeneous lists of
  dicts as `{"$cols": [...], "$rows": [...]}` when shorter than the row list,
  while `compact_results: false` (default) and `--full` keep raw values.
- **P38** Per-executor `max_frame_bytes` must scale with `limits.max_value_bytes`
  (covering parked warm standbys), and `describe_many` must flag `_truncated`
  when targets exceed `MAX_SEARCH_RESULTS`.
- **P39** `llm_agent._chat` must block 3xx redirects without forwarding
  `Authorization`, and `McpSseConnector` must refuse cross-origin `endpoint`
  events.
- **P40** `HttpConnectionPool` must detect and discard already-closed idle
  keep-alive sockets before reusing them for non-idempotent methods (`POST`,
  `DELETE`).
- **P41** `daemon_stop` must refuse to stop a daemon while an op is actively
  running (unless `force=True`), and `start_daemon` must fail safely instead of
  killing a busy daemon when config changed.
