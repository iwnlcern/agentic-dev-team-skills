relay reference, generated from the engine's field, value and error tables

Fields
KIND: required, on any kind
TO: required, on any kind
CC: optional, on any kind
PARENT: optional, on any kind
ANSWERS: repeatable, on any kind
BUNDLE: optional, on any kind
VERDICT: optional, on DESIGN-REVIEW, LIVE-VERIFY, MERGE-GATE, PLAN-REVIEW, REVIEW
NEEDS: required, on any kind
REPO: optional, on any kind
SUBJECT: required, on any kind
REF: repeatable, on any kind
FINDING: repeatable, on DESIGN-REVIEW, MERGE-GATE, PLAN-REVIEW, REVIEW
FIXES: repeatable, on REVIEW-FOLD
RESOLVE: repeatable, on any kind

Values
KIND values: AUDIT, DESIGN, DESIGN-REVIEW, IMPL, LIVE-VERIFY, MERGE-GATE, PLAN, PLAN-REVIEW, QUESTION, RECONCILE, REVIEW, REVIEW-FOLD, SITREP
NEEDS values: act, answer, none, review
VERDICT values on DESIGN-REVIEW: approve, human-decision-required, must-revise, reject-narrow
VERDICT values on LIVE-VERIFY: deployed-not-live-verified, failed-live-verification, live-verified, merged-not-deployed
VERDICT values on MERGE-GATE: human-decision-required, merge-blocked, merge-ready
VERDICT values on PLAN-REVIEW: approve, human-decision-required, must-revise, reject-narrow
VERDICT values on REVIEW: approve, human-decision-required, must-revise, reject-narrow
FINDING kinds: DESIGN-REVIEW, MERGE-GATE, PLAN-REVIEW, REVIEW
FINDING severities: advisory, blocking
RESOLVE outcomes: fix-accepted, fix-refused, withdrawn

Codes
E-ADDRESS [integrity]
  cause: line {line}: {field} address {value} is refused: {reason}
  remedy: write each address as <team>.<role>, <team>.<role>@<project> or operator, in lowercase, once across TO and CC
  explanation: addresses follow one grammar and are never case-folded
E-ADDRESS, variant alias [integrity]
  cause: line {line}: {field} address {value} is refused: {reason}
  remedy: write the role word {canonical}
E-ADMISSION-COMMIT [integrity]
  cause: the store did not complete this admission's commit; nothing from this draft was stored
  remedy: submit this draft again
  explanation: a commit the store did not complete is rolled back, and the refusal written after it makes that rollback permanent, so the draft is refused as a whole
E-ADMISSION-HOOK [integrity]
  cause: the admission hook {hook} failed with {kind}; nothing from this draft was stored
  remedy: report it to the orchestrator; the draft can be submitted again once the hook is fixed
  explanation: admission and the hook's records commit together, so a failed hook refuses the whole draft rather than storing a relay without them
E-ADMISSION-HOOK, variant ended-transaction [integrity]
  cause: the admission hook {hook} ended the transaction; nothing from this draft was stored
  remedy: report it to the orchestrator; the draft can be submitted again once the hook is fixed
E-ADMISSION-UNKNOWN [integrity]
  cause: this draft was not stored, and whether what the admission hook {hook} reserved was released is not yet known
  remedy: resubmit this draft unchanged, under its original submission key, and not as a new draft or under a new key: if it was stored you receive its original receipt, and otherwise it is admitted once; if that is refused with authority.reservation-unresolved, the engine start's settlement has not committed yet, so resubmit once that refusal clears
  explanation: a draft resubmitted unchanged under its key returns a stored relay's receipt before anything is recorded again, or is admitted once; a reservation not released now is released by that admission or settled at the next engine start, which tells the operator
E-ADMISSION-UNKNOWN, variant commit-unconfirmed [integrity]
  cause: whether this draft was stored is not yet known: the store did not confirm its commit
  remedy: resubmit this draft unchanged, under its original submission key, and not as a new draft or under a new key: if it was stored you receive its original receipt, and otherwise it is admitted once; if that is refused with authority.reservation-unresolved, the engine start's settlement has not committed yet, so resubmit once that refusal clears
E-ANSWERS-NOT-ADDRESSED [integrity]
  cause: line {line}: ANSWERS {value} was not sent to you (TO or CC)
  remedy: list only relays sent to you; a relay you wrote is not one you answer
  explanation: a reply answers only relays its seat was sent
E-ANSWERS-REPEATED [integrity]
  cause: line {line}: ANSWERS {value} is this reply's PARENT or is named on an earlier ANSWERS line
  remedy: name each answered relay once, and the parent only in PARENT
  explanation: each relay a reply answers is named once
E-ANSWERS-UNKNOWN [integrity]
  cause: line {line}: ANSWERS {value} names no relay in this project
  remedy: name a handle or UUID of a relay in this project that was sent to you
  explanation: ANSWERS names relays of the sender's own project
E-ANSWERS-UNKNOWN, variant foreign [integrity]
  cause: line {line}: ANSWERS {value} names no relay you received from that project
  remedy: name a relay you received from that project, or a relay of this project that was sent to you
E-ANSWERS-UNOPENED [integrity]
  cause: line {line}: ANSWERS {value} has not been opened by you
  remedy: read the relay, then send the reply again
  explanation: a seat's reply answers only relays it has read
E-AUTHORITY-API-MERGE-REFUSED [command]
  cause: a seat may not write a protected branch through the API
  remedy: use the pinned PR merge
  explanation: protected branches change only by a pinned merge
E-AUTHORITY-CHECK-UNAVAILABLE [command]
  cause: the permission query could not evaluate this effect
  remedy: report the permission-check fault to the operator before acting
  explanation: an unavailable check grants no permission and must be investigated
E-AUTHORITY-CHECKOUT-UNREGISTERED [command]
  cause: this checkout is not registered with the engine
  remedy: register the checkout, or remove its hooks
  explanation: only the operator registers a checkout, with adt checkout register --project NAME --repository NAME from their own terminal, or removes its hooks with adt checkout unregister
E-AUTHORITY-CROSS-PROJECT-COMMIT [command]
  cause: this session is a seat of another project
  remedy: commit from a seat of this project
  explanation: a seat commits only in its own project's checkouts
E-AUTHORITY-CROSS-PROJECT-DENIED [command]
  cause: the operator did not allow this relay to reach the other project
  remedy: ask the operator, or send it to a seat of your own project
  explanation: a relay to another project waits until the operator answers it, and a deny ends that relay only
E-AUTHORITY-DESIGN-CHANGED [command]
  cause: the working design differs from its bound approved bytes or cannot be read
  remedy: re-request design review of the current copy, then ask the pair Planner for a fresh go
  explanation: a plan approval cannot substitute for the qualifying design decision
E-AUTHORITY-FINDINGS-OPEN [command]
  cause: the bundle has an open blocking finding
  remedy: resolve the finding, then merge
  explanation: a merge waits until no blocking finding is open, except those a waiver listed
E-AUTHORITY-HEAD-MOVED [command]
  cause: the pull request's head is not the head this merge was claimed and approved at
  remedy: claim the merge again at the new head
  explanation: a go-ahead covers one head
E-AUTHORITY-HOOK-BYPASS [command]
  cause: a seat may not skip the kit's hooks for a command
  remedy: run the command without the bypass
  explanation: the hooks check every seat's commit and push
E-AUTHORITY-HOOK-DISABLE [command]
  cause: this would switch the kit's hooks off for every session that works here later
  remedy: if you mean to, do it from your own terminal, which the hooks never check
  explanation: the hooks check every agent's commits, pushes and merges, so only the operator's terminal changes them
E-AUTHORITY-KEY-FILE-READ [command]
  cause: an agent session may not read this key file
  remedy: give the key's path to the command that signs, which reads the key itself; never open the file
  explanation: a key's contents never enter an agent's conversation, and no agent reads the operator's or another seat's key
E-AUTHORITY-LINEAGE-INCOMPLETE [command]
  cause: the IMPL lineage lacks a permitted issuer or an unobjected approved plan or design lock
  remedy: ask the pair Planner to repair the named lineage and issue a fresh go
  explanation: the permission query reads the admitted lineage and its locked bytes
E-AUTHORITY-MERGE-FLAG-REFUSED [command]
  cause: --auto and --admin merges are refused
  remedy: merge without the flag, under your merge slip
  explanation: a flagged merge lands at a time or head no slip checked
E-AUTHORITY-MERGE-HEAD-UNPINNED [command]
  cause: this merge does not pin the pull request's head
  remedy: merge with the head your merge slip names
  explanation: a merge slip allows one head
E-AUTHORITY-MERGE-TARGET-UNMEASURED [command]
  cause: the merge hook could not read the pull request's target branch
  remedy: try the merge again; if it repeats, ask the operator
  explanation: a merge is checked against the branch it lands on, read at the merge
E-AUTHORITY-NO-BUNDLE [command]
  cause: this relay's chain has no bundle, so no approval or go-ahead is recorded on it
  remedy: ask your planner to file the plan again with NEEDS review and a new BUNDLE beside its PARENT, then review or act on that plan
  explanation: a reply to imported history stays outside every bundle until a plan opens one
E-AUTHORITY-NOT-ISSUER [command]
  cause: this principal may not issue or revoke the requested slip
  remedy: ask the operator, an open project orchestrator, or the permitted issuer of an open team to act
  explanation: issuing needs a permitted issuer; revoking needs the operator or an open issuing authority
E-AUTHORITY-OPERATOR-ENDPOINT [command]
  cause: only the operator answers the kit's questions and records prompts
  remedy: ask the operator; they answer from their own page or terminal
  explanation: an agent cannot answer for the operator
E-AUTHORITY-OPERATOR-ONLY [command]
  cause: this command is the operator's alone
  remedy: ask the operator to run it from their own terminal
  explanation: stopping, starting, updating or installing the engine, registering or unregistering a checkout, unseating a session, claiming a seat from a session that is already one, and opening the next team decide what every agent may do
E-AUTHORITY-OPERATOR-PENDING [command]
  cause: this merge waits for the operator's go-ahead
  remedy: wait for the operator's answer in the queue
  explanation: merges into the release branch, every merge during a restore hold, every merge of a pull request claimed before a restore, and every merge whose claim has no reviewer who can answer, need the operator
E-AUTHORITY-PLAN-CHANGED [command]
  cause: the working plan differs from its bound approved bytes or cannot be read
  remedy: re-request review of the current plan, then ask the pair Planner for a fresh go
  explanation: a later plain approve does not replace a decided plan lock
E-AUTHORITY-PROJECT-STOPPED [command]
  cause: this project is stopped
  remedy: start the project, then commit again
  explanation: while a project is stopped no agent of it commits, whatever its role
E-AUTHORITY-PROTECTED-REF-PUSH [command]
  cause: a seat may not push to a protected branch
  remedy: merge through the pinned PR merge
  explanation: protected branches change only by a pinned merge
E-AUTHORITY-RELEASE-NEEDS-OPERATOR [command]
  cause: this pull request targets the release branch, which only the operator's go-ahead merges
  remedy: ask the operator for a go-ahead on this pull request
  explanation: the orchestrator's own merge slip never merges into the release branch
E-AUTHORITY-RESERVATION-UNRESOLVED [command]
  cause: an earlier approval change for project {project} is not resolved
  remedy: ask the operator to finish settlement before trying again
  explanation: approval changes stop until the pending outcome has been settled
E-AUTHORITY-RESTORE-HELD [command]
  cause: a restore holds this project, so no planner's go-ahead is issued
  remedy: ask the operator to end the restore hold at their terminal, then ask your planner for a new go-ahead
  explanation: a restore cancels every go-ahead and approval, and only the operator ends its hold
E-AUTHORITY-SESSION-NOT-CURRENT [command]
  cause: this session no longer holds its seat
  remedy: sign this session in as its seat, or commit from the seat's current session
  explanation: the reason names why: a newer sign-in, the operator's unseat, a sign-in that never committed, a replaced occupant, a stood-down seat, a closed team, or a project that could not be read
E-AUTHORITY-SLIP-INVALID [command]
  cause: the recorded slip is unusable for this seat, repository, branch or state
  remedy: ask the named decider to issue a live slip for the current commit context
  explanation: a recorded slip grants only its own seat, repository and bound bundle
E-AUTHORITY-SLIP-MISSING [command]
  cause: this seat has no implement slip for the requested effect
  remedy: ask the pair Planner for an IMPL naming this implementer and its approved lineage
  explanation: a complete lineage alone does not record a slip; the act answer names the missing issuance condition
E-AUTHORITY-STORE-REVERTED [command]
  cause: the approval records for project {project} no longer match their current state
  remedy: ask the operator to check the project before trying again
  explanation: approval changes stop when the current project records cannot be confirmed
E-AUTHORITY-TARGET-MOVED [command]
  cause: the pull request's target branch is not the one claimed
  remedy: the pull request's target changed after its claim, and a claim at the same head keeps the target it recorded; push a new commit to the pull request and claim its new head
  explanation: a go-ahead covers one target
E-AUTHORITY-VERIFICATION-OBJECTED [command]
  cause: the recorded reviewer answered the verification other than approve
  remedy: ask the pair Planner to resolve the objection, or the operator when a human decision is required
  explanation: an unresolved human-decision-required verdict is unblocked by the operator
E-AUTHORITY-VERIFICATION-PENDING [command]
  cause: a bound approval claim has not been independently verified or waived
  remedy: ask the recorded reviewer to verify; with no reviewer, the operator can waive a design or plan claim's verification from the queue
  explanation: admitting an approval records its claim even when no reviewer can receive a request
E-BODY-SIZE [integrity]
  cause: the body is {size} bytes; the limit is {limit}
  remedy: put long material in an evidence file and point to it with REF
  explanation: sizes are checked before any parse; the body is at most 64 KiB
E-BUNDLE-LIVENESS-RESERVED [integrity]
  cause: line {line}: the parent is in the bundle reserved for liveness notices
  remedy: reply without that PARENT or open your own bundle
  explanation: only the engine may file a relay in the reserved liveness bundle
E-BUNDLE-NAME-TAKEN [integrity]
  cause: line {line}: bundle {value} already exists in this project
  remedy: choose a fresh BUNDLE name and submit using the normal submission-key rules
  explanation: a live PLAN opening a bundle under imported history needs a fresh project-scoped bundle name
E-BUNDLE-PARENT-HAS-BUNDLE [integrity]
  cause: line {line}: parent {value} already has a bundle
  remedy: remove BUNDLE to inherit the parent's bundle
  explanation: a live PLAN with NEEDS review can open a bundle only under an unbundled imported parent
E-BUNDLE-PARENT-NOT-IMPORTED [integrity]
  cause: line {line}: parent {value} has no committed import provenance
  remedy: remove BUNDLE or name a selectable imported relay
  explanation: the selected parent needs committed import provenance to open a new bundle
E-CARRIER-FIELD [command]
  cause: the carrier is a framed record, but not a version 1 ruling carrier
  remedy: export the ruling again with relay export-ruling and adopt the new file unchanged
  explanation: a ruling carrier holds exactly the fields relay export-ruling writes
E-CARRIER-INVALID [command]
  cause: the carrier is not a framed record; it may be truncated or edited
  remedy: export the ruling again with relay export-ruling and adopt the new file unchanged
  explanation: a ruling carrier is a framed record whose digest matches its bytes
E-CARRIER-INVALID, variant field [command]
  cause: the carrier's {field} cannot be used: {reason}
  remedy: export the ruling again with relay export-ruling and adopt the new file unchanged
E-CARRIER-INVALID, variant target [command]
  cause: the carried ruling supersedes {path}, which this root does not hold
  remedy: adopt the carrier in the root that holds the superseded relay, or ask the exporter which root that is
E-CONTEXT-BUDGET [wire]
  cause: context page exceeded the byte budget
  remedy: a single record entry or accounting disagreement exceeded the per-page byte budget
  explanation: context pagination refuses pages that exceed the byte budget
E-DAEMON-DOWN [client]
  cause: no live designated writer owns this root
  remedy: Hand-relay this escalation to the eligible starter: master-planner if a master tier exists (never the orchestrator session), else orchestrator-planner, else the operator. This escalation is the sole exception to daemon admission.
  explanation: mutating work requires the root's live designated writer
E-DAEMON-STOPPING [wire]
  cause: daemon is draining its stop barrier
  remedy: retry after restart; replay semantics make the retry safe
  explanation: the stop barrier refuses work arriving after its cutoff
E-DELIVERY-INTERVAL-MARGIN [policy]
  cause: the delivery interval must stay at least one minute under the doorbell-off threshold
  remedy: lower delivery_interval_seconds first, or raise doorbell_off_minutes first, so that the interval is at most the threshold in seconds less 60
  explanation: a held relay must ring before the doorbell-off notice can count it
E-DRAFT-SHAPE [integrity]
  cause: the draft has a line the engine refuses
  remedy: run relay lint on the draft; it names the line and the fix
  explanation: a draft is refused before admission when one of its lines would be read two ways: a line break other than a newline or carriage return, or a cycle, supersession or grant verdict line outside the header block
E-DRAFT-SHAPE, variant boot-field [integrity]
  cause: the boot relay for this registration would carry a refused line shape in its {field} line
  remedy: the line is built from the registration's inputs and the root's stored commissioning record; re-register with a dispatch reference on one line that shows no cycle or supersession key with a colon, or ask the operator to re-commission the root with a commissioning path on one line that shows none
E-DRAFT-SHAPE, variant late-control [integrity]
  cause: line {line}: {key} is outside the header block (lines {first} to {last}), where the engine never reads it
  remedy: move the line into the header block, or quote it in code; to mention the key, put it and its colon in inline code
E-DRAFT-SHAPE, variant late-control-in-block [integrity]
  cause: line {line}: {key} appears in the header block's text (lines {first} to {last}) but is not that line's own header, so the engine never reads it as {key}
  remedy: to mention the key in the header block, put it and its colon in inline code
E-DRAFT-SHAPE, variant late-verdict [integrity]
  cause: line {line}: {key} is outside this grant's header block (lines {first} to {last}), so authority reads the grant as carrying no verdict
  remedy: move the line into the header block, where any value but an exact positive word denies the grant; or remove it; or quote it in code; to mention the key, put it and its colon in inline code
E-DRAFT-SHAPE, variant late-verdict-in-block [integrity]
  cause: line {line}: {key} appears in this grant's header block text (lines {first} to {last}) but is not that line's own header, so authority never reads it as a verdict
  remedy: to mention the key in the header block, put it and its colon in inline code
E-DRAFT-SHAPE, variant separator [integrity]
  cause: line {line}, column {column}: {codepoint} {name} is a line break to some readers and ordinary text to others
  remedy: use a newline there, or write the character as text, for example {codepoint}
E-DRAFT-UTF8 [integrity]
  cause: the draft is not UTF-8 text: an invalid byte sequence starts at byte offset {offset} (the first byte is offset 0), in the body
  remedy: save the draft as UTF-8
  explanation: a draft, header and body alike, is UTF-8 text
E-DRAFT-UTF8, variant header [integrity]
  cause: the draft is not UTF-8 text: an invalid byte sequence starts at byte offset {offset} (the first byte is offset 0), on header line {line}
  remedy: save the draft as UTF-8
E-ENVELOPE [integrity]
  cause: submitted envelope does not match server-derived bytes
  remedy: rebuild the envelope from the unchanged draft
  explanation: the server-derived envelope and submitted envelope must agree
E-ENVELOPE, variant edge-resolution [integrity]
  cause: admits_against did not resolve to exactly one existing relay under the root
  remedy: field: admits_against; expected: a single root-relative path resolving to exactly one existing relay; existing targets: {targets}
E-FIELD-ENUM [integrity]
  cause: line {line}: {field} value {value} is not allowed; allowed: {allowed}
  remedy: use an allowed value for the field
  explanation: fields with a closed set or a fixed form refuse any other value
E-FIELD-FORBIDDEN [integrity]
  cause: line {line}: {field} is not allowed here: {rule}
  remedy: remove the line, or change KIND or NEEDS so the field applies
  explanation: some fields belong only to certain kinds, or only to replies
E-FIELD-FORBIDDEN, variant bundle [integrity]
  cause: line {line}: {field} is not allowed here: {rule}
  remedy: remove BUNDLE to inherit the parent's bundle
E-FIELD-LENGTH [integrity]
  cause: line {line}: {field} is {length} characters; the limit is {limit}
  remedy: shorten the value and put detail in the body
  explanation: length limits count characters, not bytes
E-FIELD-REQUIRED [integrity]
  cause: the draft has no {field} line: {rule}
  remedy: add the missing line
  explanation: required fields depend on KIND and NEEDS
E-FIELD-SHAPE [integrity]
  cause: line {line}: {field} value {value} does not have the form {form}
  remedy: write the value in the field's form
  explanation: fields with a fixed form refuse any other spelling
E-FILE-MISSING [client]
  cause: the file {path} cannot be read: {reason}
  remedy: pass the path of an existing regular file you can read; a --from-file list is UTF-8 text
  explanation: a file argument names an existing regular file, read without following a FIFO, and a carrier is never read through a symlink
E-FINDING-NO-CHECK [integrity]
  cause: line {line}: the finding cites REF line {cited}, and the header has {count} REF lines
  remedy: add a REF line naming the executed check's output and cite its number (1 for the first REF line), or mark the finding advisory
  explanation: a blocking finding cites the REF line that records its executed check
E-FINDING-NO-CHECK, variant advisory [integrity]
  cause: line {line}: the finding starts with the number {cited}, read as a REF line, and the header has {count} REF lines
  remedy: cite an existing REF line by its number (1 for the first), or start the summary with a word
E-FINDING-NO-CHECK, variant foreign [integrity]
  cause: line {line}: the finding's check, REF line {cited}, names relay {value} from another project; a finding's check is a local path, a Git-pinned file, or a relay of this project
  remedy: cite a REF line naming a local path or a Git-pinned file; an advisory finding may instead cite a relay of this project
E-FINDING-NO-CHECK, variant relay [integrity]
  cause: line {line}: the finding's check, REF line {cited}, names relay {value}; a blocking finding's check is a local path or a Git-pinned file
  remedy: add a REF line naming the executed check's output and cite its number (1 for the first REF line), or mark the finding advisory
E-FINDING-UNKNOWN [integrity]
  cause: line {line}: {field} names finding {value}, which this project does not have
  remedy: use the finding handle F<n> shown on the review relay that raised it
  explanation: FIXES and RESOLVE name findings raised in the same project
E-FRAMING [wire]
  cause: unparseable frame: {reason}
  remedy: send one complete frame: 4-byte big-endian length prefix + UTF-8 JSON
  explanation: wire input must be one complete length-prefixed UTF-8 JSON frame
E-HEADER [integrity]
  cause: required relay header missing or invalid: {field}
  remedy: supply every required submission header
  explanation: submission requires the complete relay header contract
E-HEADER-BOM [integrity]
  cause: line {line} starts with a UTF-8 byte-order mark
  remedy: save the draft as UTF-8 without a byte-order mark
  explanation: the first header line starts at the first byte
E-HEADER-CONTROL [integrity]
  cause: line {line}, column {column}: {codepoint} is a control, line-separator or bidirectional-control character
  remedy: remove the character; the header allows tab and no other control character
  explanation: a header value is one line of printable text
E-HEADER-CRLF [integrity]
  cause: line {line} ends with a carriage return
  remedy: save the draft with LF line endings
  explanation: header lines end with a line feed alone
E-HEADER-DUPLICATE [integrity]
  cause: line {line}: {field} appears again; it takes one value
  remedy: keep one line for each single-valued field
  explanation: KIND, TO, CC, PARENT, BUNDLE, VERDICT, NEEDS and SUBJECT take one line each
E-HEADER-EMPTY [integrity]
  cause: line {line}: {key} has no value
  remedy: give the field a value, or remove the line
  explanation: a header line always carries a value
E-HEADER-GRAMMAR [integrity]
  cause: line {line}: {value} is not a header line of the form KEY: value (capital ASCII letters and underscores, a colon, one space, a value with no space at either end)
  remedy: rewrite the line as KEY: value with one space after the colon and no space at either end of the value, or end the header block with an empty line before it
  explanation: every line from the first line to the first empty line is a header line
E-HEADER-SIZE [integrity]
  cause: the header block is {size} bytes; the limit is {limit}
  remedy: move detail from the header into the body
  explanation: sizes are checked before any parse; the header block is at most 8 KiB
E-HEADER-SIZE, variant unterminated [integrity]
  cause: no empty line ends the header block within its first {limit} bytes
  remedy: end the header with one empty line; if the header itself is that long, move detail into the body
E-HEADER-TITLE-LINE [integrity]
  cause: line {line} is a title line; a v3 draft starts with header lines
  remedy: delete the title line and put its text in SUBJECT
  explanation: the subject line replaces the v2 title line
E-HEADER-TITLE-LINE, variant late [integrity]
  cause: line {line} starts with #, so no empty line separates the header from the body
  remedy: put one empty line between the last header line and the body
E-HEADER-UNKNOWN-KEY [integrity]
  cause: line {line}: {key} is not a v3 header field
  remedy: use only the fields the v3 header defines; write anything else in the body
  explanation: a header field exists only when a program reads its value
E-ID-COLLISION [policy]
  cause: dispatch id is not reusable in this run scope
  remedy: use a new id, or rerun with --admits-against <root-relative path of the relay currently holding this id>
  explanation: dispatch ids are reusable only inside their current open id scope
E-KEY-MISMATCH [policy]
  cause: registration tag does not name the current seat occupancy
  remedy: re-register or run from the occupying session
  explanation: the registration tag must identify the current seat occupancy
E-NO-ROOT [client]
  cause: no relay root at or above {directory}
  remedy: pass --root with the relay root's path
  explanation: a command run without --root looks for the nearest directory at or above the working directory holding .engine/ with its relay record
E-NO-ROOT, variant unstarted [client]
  cause: {directory} holds .engine/ but no relay record
  remedy: if {directory} is not the relay root, pass --root with the relay root's path. If it is, its daemon has never been started. Hand-relay this escalation to the eligible starter: master-planner if a master tier exists (never the orchestrator session), else orchestrator-planner, else the operator. This escalation is the sole exception to daemon admission.
E-OUTPUT-EXISTS [command]
  cause: {path} already exists
  remedy: name a path that does not exist, or ask for the file to be overwritten
  explanation: a clean copy never replaces a file unless asked
E-OUTPUT-OWNERSHIP [command]
  cause: {path} is not overwritten: the copy cannot keep its {reason}
  remedy: remove the file or write the copy elsewhere
  explanation: a copy never takes over a file another user or group owns
E-PARENT-NOT-GRANT [integrity]
  cause: line {line}: PARENT {value} is not your native implementation dispatch
  remedy: name a native implementation dispatch with a registered repository and only your seat in TO
  explanation: an authenticated implementation report requires a native dispatch addressed only to its implementer
E-PARENT-NOT-MEMBER [integrity]
  cause: line {line}: PARENT {value} was neither addressed to you (TO or CC) nor written by you
  remedy: name a relay addressed to you or written by you; if the grant you need is not among them, ask for it again and name the answer
  explanation: a reply joins only a lineage its seat took part in
E-PARENT-UNKNOWN [integrity]
  cause: line {line}: PARENT {value} names no relay in this project
  remedy: name a handle or UUID of a relay in this project; adt inbox lists the relays sent to you
  explanation: PARENT names a relay of the sender's own project
E-PARENT-UNKNOWN, variant foreign [integrity]
  cause: line {line}: PARENT {value} names no relay you received from that project
  remedy: name a relay you received from that project, or a relay of this project
E-PARENT-WRONG-KIND [integrity]
  cause: line {line}: PARENT {value} is not an IMPL with NEEDS act
  remedy: name the implementation dispatch as PARENT
  explanation: an authenticated implementation report joins the lineage of an implementation dispatch
E-PATH-ESCAPE [policy]
  cause: draft path is outside the canonical root
  remedy: use the canonical drafts location
  explanation: draft reads stay beneath the canonical root without following links
E-PATH-ESCAPE, variant not-found [policy]
  cause: the {field} path {rel} does not exist beneath the root
  remedy: author the {field} beneath the root and pass its root-relative path; an absolute path must lie inside the root
E-PATH-ESCAPE, variant relay-not-found [policy]
  cause: no filed relay is {target} under the root {root}
  remedy: pass the relay's root-relative path or its seq number
E-QUESTION-ADDRESS [integrity]
  cause: line {line}: a QUESTION goes to operator alone, and TO is {value}
  remedy: address the QUESTION to operator alone; to ask a seat, use another kind with NEEDS: answer
  explanation: QUESTION is reserved for decision items in the operator's queue
E-REF-AMBIGUOUS [integrity]
  cause: REF {value} is ambiguous: an entry named {literal} also exists at commit {commit}
  remedy: rename the entry whose name ends in a line suffix, or cite another file
  explanation: a path ending in #L<n> could name a file or a line range, so both existing is refused
E-REF-GIT-ENVIRONMENT [client]
  cause: REF {value} was not checked: the engine's environment holds {count} GIT_ variables, among them {name}, which change what Git answers
  remedy: start the engine with no GIT_ variables in its environment
  explanation: references resolve against the repository alone, so a variable that selects or configures Git is refused
E-REF-RANGE [integrity]
  cause: REF {value} cites lines {start} to {end}; the file has {count} lines at commit {commit}
  remedy: cite lines inside the file at that revision
  explanation: a line range is checked against the file at the cited revision
E-REF-SPELLING [integrity]
  cause: REF {value} is not a reference spelling: {reason}
  remedy: write #<n>, #<n>@<project>, a lowercase UUID, <repo>@<rev>:<path>[#L<a>[-L<b>]] or file:<absolute or ~/ path>, exactly as it re-renders
  explanation: a reference is accepted only when its parsed parts re-render to the same text
E-REF-TIMEOUT [command]
  cause: REF {value} was not checked: a Git query reached its time limit
  remedy: retry the submit; if it repeats, the machine is busy or the repository is large for the limit
  explanation: Git queries run under a time limit; reaching it says nothing about the reference
E-REF-UNRESOLVED [integrity]
  cause: REF {value} does not resolve: {reason}
  remedy: commit the file, or correct the repository, revision or path
  explanation: every reference target is checked when the relay is submitted
E-REF-UNRESOLVED, variant foreign [integrity]
  cause: REF {value} names no relay this seat has received from that project
  remedy: cite a relay of that project that this seat has received, or remove the REF
E-REF-UNRESOLVED, variant relay [integrity]
  cause: REF {value} does not resolve: {reason}
  remedy: correct the relay handle or project name, or cite a relay that has been filed
E-REPLAY-MISMATCH [integrity]
  cause: submission id was replayed with changed content
  remedy: retry the original bytes or allocate a new submission id
  explanation: one submission id must always carry one content identity
E-REPO-UNKNOWN [integrity]
  cause: line {line}: REPO {value} names no repository of this project
  remedy: name a repository this project has registered, by its name; a path or a URL is not a name
  explanation: REPO names the repository a go-ahead is for, among the sender's own project's repositories
E-REQUEST-NOT-SENT [client]
  cause: the service did not receive the full request in time, so nothing was applied
  remedy: run the command again
  explanation: the deadline passed before the request was fully sent
E-REQUEST-UNANSWERED [client]
  cause: the request was sent but no readable answer came, so its outcome is unknown
  remedy: before retrying, check whether it took effect; sending the same draft again replays it rather than filing it twice
  explanation: after the request was fully sent, no readable answer arrived before the deadline or the connection ended, so its outcome is unknown
E-RESOLVE-NOT-RAISER [integrity]
  cause: line {line}: finding {value} was raised by another seat, and you do not hold the orchestrator-planner role
  remedy: ask the seat that raised the finding, or the orchestrator planner, to resolve it
  explanation: only the raiser or an orchestrator planner resolves a finding
E-RESOLVE-STATE [integrity]
  cause: line {line}: {field} {transition} does not apply to finding {value}, whose status is {status}
  remedy: FIXES follows open; fix-accepted and fix-refused follow fixed; withdrawn follows open or fixed
  explanation: a finding moves from open to fixed, then to fix-accepted, back to open on fix-refused, or to withdrawn
E-ROOT-NOT-FOUND [client]
  cause: no relay root at or above {directory}, the --root given: {reason}
  remedy: pass --root with a relay root's path: the directory that holds .engine/
  explanation: --root names a relay root or a directory inside one
E-SCHEMA-MISMATCH [integrity]
  cause: the store file holds {found}
  remedy: point the engine at an empty file, or at a store that this engine version created
  explanation: the engine creates its tables only in an empty file and opens only a store of its own schema version and table definitions
E-SENDER-NOT-CURRENT [policy]
  cause: the sender's seat binding is not current ({reason}); nothing from this draft was stored
  remedy: sign in again with the seat's current key and session, then submit the same draft again
  explanation: a served submit is admitted only while the sender's key, seat and session are current; key_replaced, seat_stood_down and session_not_current name what changed
E-SETTING-OPERATOR-ONLY [policy]
  cause: only the operator may change project settings
  remedy: ask the operator to make this setting change
  explanation: the setting step accepts only the operator principal supplied by the authenticated caller
E-SETTING-UNKNOWN [command]
  cause: the setting key is not registered
  remedy: use doorbell_off_minutes (int from 1 to 1440), or delivery_interval_seconds (int from 0 to 600)
  explanation: project settings accept only the two registered keys
E-SETTING-VALUE [command]
  cause: the setting value has the wrong type or is outside its range
  remedy: use doorbell_off_minutes (int from 1 to 1440), or delivery_interval_seconds (int from 0 to 600); bool is not an int for this setting
  explanation: doorbell_off_minutes requires an integer from 1 to 1440, and delivery_interval_seconds requires an integer from 0 to 600
E-SNAPSHOT-NO-BYTES [command]
  cause: snapshot {handle} holds no bytes: {reason}
  remedy: read the artifact at the recorded digest from where it lives, such as Git at the cited commit
  explanation: a file over 1 MiB is recorded by digest only, and a Git snapshot is read from Git
E-SNAPSHOT-NO-REF [integrity]
  cause: line {line}: this approve of review request #{handle} references none of the artifacts the request snapshotted
  remedy: add a REF line for each artifact you approve, naming the file or Git path the request named
  explanation: an approve names the artifacts it locks
E-SNAPSHOT-NOT-TEXT [command]
  cause: snapshot {handle} is not UTF-8 text
  remedy: write clean copies of both snapshots and compare them with a tool that reads bytes
  explanation: a line difference is computed only between UTF-8 texts
E-SNAPSHOT-NOT-TO [integrity]
  cause: line {line}: only a TO addressee of review request #{handle} may approve it
  remedy: ask a TO addressee of the request to approve it, or reply with another verdict
  explanation: an approve that locks a snapshot comes from a seat the request asked for review
E-SNAPSHOT-NOT-TO, variant stamp [integrity]
  cause: only a TO addressee of review request #{handle} may stamp it
  remedy: ask a TO addressee of the request to approve it, or reply with another verdict
E-SNAPSHOT-STALE [integrity]
  cause: line {line}: {value} changed after review request #{handle} snapshotted it
  remedy: request review of the current copy, then approve that request
  explanation: an approve locks the copy the review request saw, so the artifact must be unchanged when the approve is submitted
E-SNAPSHOT-STALE, variant stamp [integrity]
  cause: {value} changed after review request #{handle} snapshotted it
  remedy: request review of the current copy, then approve that request
E-SQL-VERSION [client]
  cause: the embedded SQL library is version {found}; the engine needs {minimum} or newer
  remedy: run the engine with a Python whose embedded SQL library is at least the minimum named in the cause
  explanation: the engine's tables are strict tables, which need SQL library 3.37.0 or newer
E-STAMP-COMMIT [integrity]
  cause: the store did not complete this stamp's commit, and nothing from it was stored
  remedy: try again with the same request key, request and note
  explanation: the failed stamp was rolled back before its refusal was recorded
E-STAMP-HOOK [integrity]
  cause: the stamp hook {hook} failed with {kind}; nothing from this stamp was stored
  remedy: report the hook fault to the orchestrator before trying again
  explanation: the stamp and the hook's records commit together
E-STAMP-HOOK, variant ended-transaction [integrity]
  cause: the stamp hook {hook} ended the transaction; nothing from this stamp was stored
  remedy: report the hook fault to the orchestrator before trying again
E-STAMP-KEY-REUSED [client]
  cause: this request key was used for another stamp
  remedy: retry the original request and note with this key or use a new key for a different stamp
  explanation: a key identifies one approval from the same seat, including the request and note
E-STAMP-NO-SNAPSHOT [command]
  cause: the review request has no snapshot to stamp
  remedy: approve the request with a review relay instead
  explanation: a stamp approves the artifact copies recorded with a review request
E-STAMP-NOT-REQUEST [command]
  cause: the relay is not a design or plan review request in this project
  remedy: name a design or plan review request by its handle or relay id
  explanation: a stamp records approval of a design or plan that asks for review
E-STAMP-NOTE [command]
  cause: the stamp needs a note of 1 to 200 visible characters on one line
  remedy: give a short note with ordinary spaces and no hidden characters
  explanation: the note is stored with the approval and shown in the notice
E-STAMP-REPEATED [policy]
  cause: this seat already stamped the review request
  remedy: read the existing approval notice
  explanation: each approver may record one stamp for a given request
E-STAMP-UNKNOWN [integrity]
  cause: the stamp was not stored, and whether its hook's reservation was released is not yet known
  remedy: it is safe to stamp again with the same request key, request and note
  explanation: the retry returns the stored stamp if it exists or tries once to record it
E-STAMP-UNKNOWN, variant commit-unconfirmed [integrity]
  cause: whether the stamp was stored is not yet known
  remedy: it is safe to stamp again with the same request key, request and note
E-STORAGE [integrity]
  cause: the run record could not complete the operation
  remedy: ask the operator to inspect diagnostics and retry after repair
  explanation: the run record could not durably complete the requested operation
E-STORE-BUSY [integrity]
  cause: the store was busy and this attempt could not finish; this attempt committed nothing
  remedy: send the same draft again with the same submission key
  explanation: a busy store stops an attempt before it commits, and an earlier attempt under the same key is answered by its receipt, so sending the same draft again is safe
E-SUBMISSION-KEY-REUSED [integrity]
  cause: this sender party already used the submission key for different draft bytes
  remedy: retry the original bytes with this key, or use a new key for a new submission
  explanation: a sender party and submission key identify one exact full input and its original admission receipt
E-SUPERSEDED [policy]
  cause: the admission target has an applied supersession
  remedy: re-read the superseding ruling and admit against current authority
  explanation: admission cannot target authority replaced by an applied ruling
E-SYSTEM-REVIEW-REFUSED [command]
  cause: the system review request cannot be filed: {reason}
  remedy: use a plain seat context and an open writer transaction, and name one reviewer and an existing local bundle
  explanation: a system review request joins an existing bundle within the caller's writer transaction
E-VERSION-MISMATCH [policy]
  cause: client identity (kit {client_kit}, fingerprint {client_fp}, install {client_install}) does not match daemon identity (kit {daemon_kit}, fingerprint {daemon_fp}, install {daemon_install})
  remedy: {remedy}
  explanation: record operations require matching valid client and daemon identities
E-WIRE-ARGS [wire]
  cause: args schema violation for {op}: {detail}
  remedy: match the op's exact args schema
  explanation: wire operation arguments must match the operation schema
E-WIRE-OP [wire]
  cause: unknown op {rejected_op}
  remedy: use an op from the daemon op table
  explanation: wire requests name one operation from the daemon table
E-WIRE-VERSION [wire]
  cause: unsupported protocol version {rejected_version}
  remedy: send v:2
  explanation: wire requests use protocol version two
commission-conflict [command]
  cause: a different commissioning record already exists
  remedy: use the existing record or a distinct child run
  explanation: one child run has one canonical commissioning record
commission-late [command]
  cause: the child run already has application state
  remedy: commission before the child run accepts work
  explanation: commissioning must precede child application state
no-top-seat [command]
  cause: no top seat is recorded on this root
  remedy: have the eligible starter run daemon start --seat <address> on this root
  explanation: declarations require the current key of an explicitly designated top seat
run-id-invalid [command]
  cause: the run id does not match the filename-safe grammar
  remedy: use one to sixty-four filename-safe characters
  explanation: run ids use the filename-safe bounded grammar
run-id-mismatch [command]
  cause: the supplied run id differs from the root run id
  remedy: use the root's immutable run id
  explanation: the root's established run id is immutable
run-id-uninitialized [command]
  cause: the root has no established run id
  remedy: start the designated writer with a valid run id
  explanation: a fresh root must establish its run id before adoption
seat-occupied [registration]
  cause: the seat already has a current occupancy
  remedy: use explicit replacement or another seat
  explanation: one seat has one current occupancy until explicit replacement
