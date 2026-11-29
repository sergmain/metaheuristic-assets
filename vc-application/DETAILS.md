# vc-application - DETAILS

Applying to venture funds from MH: the fund's application form surveyed, then filled from Variables. YC is the
first fund; every fund-specific part is one adapter, one Function descriptor and one wrapper `.mhsc`.

| DAHF flow | what it is for, in business terms | `.mhsc` | state |
|---|---|---|---|
| VC form survey | know every input field of a fund's application form, and the inputs an apply flow for that fund declares | `vc-form-survey-yc-synthetic-1.0` (YC), over `vc-form-survey.mhscp` - section A | `synthetic` experiment |
| VC apply | fill and save a fund's application from the run's input Variables - never submit it | `vc-apply-yc-1.0` (YC) - section B | production - in `source-codes-production/`; a run is production when its `production` input is exactly `true` (E4, ExecContext #7436) |
| VC update | submit an update to a fund's application that is already submitted, from the run's input Variables - never a first submit | `vc-update-yc-1.0` (YC) - section C | production - in `source-codes-production/`; a run is production when its `production` input is exactly `true` (E5, ExecContext #11495) |

Payload `vc-application/payload/fn-vc-form-survey` (shared by every fund and every flow) · Functions per fund:
`mh.asset.vc-form-survey-yc_1.0` (`functions/fn-vc-form-survey-yc`, `vc_form_survey.py`),
`mh.asset.vc-apply-yc_1.0` (`functions/fn-vc-apply-yc`, `vc_apply.py`) and `mh.asset.vc-update-yc_1.0`
(`functions/fn-vc-update-yc`, `vc_update.py`), each with Vault entry `VC_YC_AUTH`.

**Adding a fund** - nothing in the shared graph or the core changes:

1. `payload/fn-vc-form-survey/src/vc_fund_<fund>.py` - `FUND`, `may_send(method, url)`, `survey(session, login,
   password, form_url, log)` returning `{host, path, html}` of the signed-in form page, and optionally its own
   `extract_fields(props)`; registered in `vc_form_survey.ADAPTERS`; unit tests in `tests/test_vc_fund_<fund>.py`.
2. `functions/fn-vc-form-survey-<fund>/mh-function.yaml` - code `mh.asset.vc-form-survey-<fund>_1.0`, the same
   payload, `api.keyCode` = the fund's Vault entry (a descriptor carries exactly one key).
3. `source-codes/vc-form-survey-<fund>-synthetic-1.0.mhsc` - `def fund`, `def survey_fn`, `include "vc-form-survey"`.

---

## A. VC form survey - `vc-form-survey-yc-synthetic-1.0`

### 1. Purpose

Sign in to a fund's application site with the founder's account and read the application form: every input field
it defines - key, label, type, whether it is required, its choices and limits - and, from that, the `variables { }`
block an apply flow for the fund declares, one input per field. It is the synthetic-mode step that defines the apply
flow; it never writes to the fund's site.

**Business frame (DAHF §H.5), derived from the request - no question was needed:**

- **Objective:** the YC application at the url the human gave can be filled from MH - for this task, in synthetic
  mode: every input field of the form is known, and the global input Variables of the apply flow are defined from it.
  Further funds follow the same path.
- **Success:** a synthetic ExecContext reaches FINISHED having signed in with `VC_YC_AUTH`; `formFields` lists every
  input field the form defines (F2), and `applyVariables` declares exactly one input per listed field (F5).
- **Invariants:** nothing is written to the application (F3); the credential appears nowhere (F4); no applicant
  content is copied into a Variable (F6); synthetic mode end to end - nothing durable is written anywhere; MH and RG
  untouched; extensible - nothing YC-specific in the shared graph or the generic core.
- **Done:** the field list and the defined apply inputs, read back by value from the run's Variables, beside the
  ExecContext id.

### 2. The graph

One process, `survey` -> `${survey_fn}` (`mh.asset.vc-form-survey-yc_1.0` for YC), `tries 1`, `timeout 180`. The
order that matters is inside the Function:

1. **The secret handoff comes first** - the Processor's `accept()` waits 10 seconds.
2. **Everything resolvable is resolved before the fund's site is called** - the adapter, the inputs, both output
   declarations, the shape of the credential.
3. **The adapter signs in when the site asks for it, then fetches the form page.** For YC: `GET` the form url (YC
   redirects to its SSO), `POST /start_sign_in`, `POST /sign_in`, `GET` the redirect, `GET` the form - see
   `vc_fund_yc.py` for the protocol as YC's own client speaks it.
4. **The page is read by the core (`vc_page.py`), whatever carries the form:** the state a JS framework embeds
   (Inertia attribute or script, react-rails, react_on_rails, Next.js, `window.REACT_COMPONENTS.push(...)` - YC's apply
   site - any JSON script) and the server-rendered form controls. Fields come from the embedded state when it
   defines any - the adapter's `extract_fields` first (YC: one field per entry of the AppForm's `active_question_groups`,
   its group as the section), else the generic one: a
   dict with a label and an identity is a field, a dict with fields beneath it is a section, a dict inside `options` /
   `choices` is a choice - else from the form controls, else none. The page's structure (names, counts and
   string-blanked script sketches only) is recorded either way.
5. **Both outputs are written**, and every field is printed as `variable <- key (type, required)`. No field found
   is not a failure of the Task: the outputs carry the page's structure for the next experiment.

`tries 1`: a sign-in that failed is not repeated; another attempt only moves the site toward a captcha.

### 3. The run-data contract

| variable | dir | meaning | permitted values |
|---|---|---|---|
| `formUrl` | in | the application's page | for YC an https url on `apply.ycombinator.com`, e.g. `https://apply.ycombinator.com/apps/<id>/edit` |
| `production` | in, nullable | read and reported only; a survey writes nothing durable in either mode | JSON `null` at launch |
| `formFields` | out | the inventory, JSON: `fund`, `form` {host, path, embedding, component, version}, `source` (`props`, `html-form` or `none`), `fieldCount`, `candidates` (fields found per source), `fields` [{key, label, type, required, options, limits, help, section, path, variable}], `propsSkeleton` (or null), `pageStructure` | - |
| `applyVariables` | out | the apply flow's `variables { }` block: one `<- <variable>` per field, `?` unless the form marks the field required, the label as a comment above it | - |

- **Credential:** Vault entry `VC_YC_AUTH`, the plain `login:password` of the founder's YC account (an e-mail or a YC
  username, a colon, the password - which may contain colons). Declared as `api.keyCode` of the YC descriptor and
  handed over on the loopback secret channel; never a Variable.
- **Company:** launch where the Vault holding `VC_YC_AUTH` - or the management company's (uniqueId 1), whose keys have
  priority - is UNLOCKED. Imports land in company 2.
- **Launch:** `mh_create_exec_context_with_variables`, `production` passed as JSON `null`.
- ⚠️ **What needs a person:** YC may answer a sign-in with a reCAPTCHA, a two-factor code or an e-mailed new-device
  code. Each ends the run with `SignInNeedsPerson` naming which one.

#### The YC apply inputs

Defined by E5 (ExecContext #5406, `applyVariables`): the global input Variables of a YC apply flow, one per question of
the application at 2026-10-27, `yc` + the field name in PascalCase. Required (no `?`): `ycVideoS3Key`, `ycName`,
`ycDescribe`, `ycFutureBatchName`; every other input is nullable.

| group | inputs |
|---|---|
| Founders | `ycFounderBios?` (no label: the founders' own profiles, a form of their own), `ycMeet?`, `ycOthers2?`, `ycCofounder?` |
| Founder Video | `ycVideo?`, `ycVideoS3Key` (an upload) |
| Company | `ycName`, `ycDescribe`, `ycUrl?`, `ycDemo?`, `ycDemoS3Key?` (an upload), `ycProductLink?`, `ycProductCreds?`, `ycMake?`, `ycWhere?`, `ycWherewhy?` |
| Progress | `ycHowfar?`, `ycWorked?`, `ycTechstack?`, `ycCodingAgentSession?` (an upload), `ycStage?`, `ycUsernums?`, `ycWhenbeta?`, `ycRevenue?`, `ycRevenueamount?`, `ycRevenuesource?`, `ycGrowthrate?`, `ycSince?`, `ycAcc?` |
| Idea | `ycExp?`, `ycGet?`, `ycMoney?`, `ycIdeas?` |
| Equity | `ycIncyet?`, `ycInctype?`, `ycIncpercent?`, `ycPercent2?`, `ycInvestyet?`, `ycIncinvest?`, `ycInvestamount?`, `ycBank?`, `ycBurn?`, `ycRunway?`, `ycCurrentlyraising?`, `ycRaisingdetails?` |
| Curious | `ycWhyapply?`, `ycHowhear?`, `ycReferralCode?` |
| Batch Preference | `ycBatchPreference?`, `ycFutureBatchName`, `ycFutureBatchWhy?` |

- ⚠️ `ycFutureBatchName` is required on the page but asked only when a future batch is chosen: an apply flow for the
  upcoming batch declares it `?` - the page's flag is per question, not per path through the form (E6).
- ⚠️ Types and choices are not known yet (E6): which inputs are a choice (`ycHowfar`, `ycIncyet`, `ycBatchPreference`,
  ...) and what values they accept is in the bundle's code.
- `production` (nullable) joins these in the apply flow's own `.mhsc`, as in every `.mhsc`.

#### How YC saves an application (read in `apply-*.js`, 2026-10-30, no credential)

- One GraphQL mutation on `apply.ycombinator.com/graphql`: `UPDATE_APP($uuid, $input: UpdateAppInput!, $reloadApp)` ->
  `updateApp { success persisted errors app {...} }`.
- **A save is a partial patch.** The page's `Lw(...)` puts into `input.questions` only the questions whose value differs
  from the loaded baseline (JSON comparison per field) - so one field per save is what the page itself does, and nothing
  has to be re-posted. Only a submit (`submitOnSave: 1`) sends every question; an autosave carries `autosave: 1` and
  no `applicantsAttributes`; a regular save carries `applicantsAttributes` (co-founder invites by e-mail).
- Values: `revenueamount` is sent JSON-stringified; `url` and `productLink` are normalized by the page (`jl(...)`)
  before sending; every other question as its value.
- Not through `updateApp`: `videoS3Key` / `demoS3Key` - a multipart upload, `CREATE_APP_VIDEO` -> `SIGN_APP_VIDEO_PART`
  -> `COMPLETE_APP_VIDEO` (100 MB, `video/*`); `founderBios` - each founder's profile, `UPDATE_BIO` / `SHOW_BIO`.
- The current answers: query `SHOW_APP($appUuid)` -> `app.questions`, `agentFilledQuestions`.

### 4. Durable side effects

None in MH: no meta storage, no project; the run leaves its two output Variables. On YC: a signed-in session (YC may
e-mail the account about a new sign-in). Nothing in the application changes.

### 5. Fitness criteria

| # | criterion | hardness | type | how it is observed |
|---|---|---|---|---|
| F1 | the sign-in completes without a person: the run reads the form page on `apply.ycombinator.com`, not YC's `SignIn` page | hard | D | the Task console (`form page: <component> at apply.ycombinator.com/...`) and `formFields.form` |
| F2 | `formFields` lists every input field of the form, each once, each with a key and a label | hard | D | `formFields.fields` read in full, against the field definitions visible in `formFields.propsSkeleton` - every definition there is in `fields`, and nothing in `fields` is a section or a choice |
| F3 | nothing is written to the application: every request is a GET, except POSTs to `account.ycombinator.com` `/start_sign_in` and `/sign_in` | hard | D | the Task console - one line per request and per redirect; and in code, `vc_fund_yc.may_send` asked by the session before every request and redirect (`test_may_send_never_writes_to_the_application`, `test_refused_request_never_reaches_the_server`) |
| F4 | the credential appears in no console line and no Variable | hard | D | in code: the password is passed only into the `/sign_in` body; no `print` takes it; `split_credential` messages never carry the value (tests); the console prints paths without queries |
| F5 | `applyVariables` declares exactly one input per field of `formFields`, names unique, `?` exactly where `required` is not `true` | hard | D | `applyVariables` read in full against `formFields.fields[].variable` / `.required` |
| F6 | no applicant content is copied into a Variable | soft | D | `formFields` read in full: `fields` carries definitions only; `propsSkeleton` shows other strings as `str:<length>` (tests: `test_skeleton_*`) |

### 6. Corrections

- **2026-10-27, E1, ExecContext #5156, Task #326554 (ERROR, exit 1, payload `362f738`).** Console, one line per
  request: `GET apply.../edit` -> 302 -> `account.ycombinator.com/` 200 (`SignIn`), `POST /start_sign_in` 200,
  `POST /sign_in` 200 (`signed in`), `GET apply.../edit` 200 - then `the page carries no Inertia data-page attribute`.
  The sign-in - E1's riskiest assumption - held: no reCAPTCHA, no two-factor code, no e-mailed code; the only POSTs
  were the two sign-in calls (F3). What failed is the assumption that the apply site embeds its page the way the SSO
  does. Learned: the form page is read without assuming its framework (`vc_page.py`), and its structure is recorded
  whenever no field is found. The full console is in `mh_task.function_exec_results` - the MCP excerpt stops after
  the first request.
- **2026-10-27, while writing E2's tests.** A `<textarea>` inside a `<label>` made the typed text part of the label -
  applicant content into `formFields` (F6). `test_html_fields_never_carry_what_was_typed` now covers it, and the
  parser skips textarea content.
- **2026-10-27, E2, ExecContext #5286, Task #339656 (OK, payload `aa1946b`).** `formFields` (Variable #249980, read in
  full): signed in, form page `apply.ycombinator.com/apps/.../edit` of 46,035 bytes; `source` none, 0 fields; no
  embedded framework state, 0 forms, 0 controls; 9 inline scripts; 4 hash-like element ids; scripts
  `bookface-static.ycombinator.com/vite/assets/apply-NOt1hKGv.js`, `apply_chat_tailwind-*.js`, Google Maps. Learned,
  from the public bundle read from outside: it mounts every entry of `window.REACT_COMPONENTS` ({divId, component,
  props}) - the hash ids are the divIds, the inline scripts the pushes; the application form shows a question only
  when the server's `questionLabels` prop has a label for it; answers are `app.questions[fieldName]`; types and
  validation are in the bundle's code. A Task that ends OK keeps no console in `mh_task.function_exec_results` - the
  output Variables are the evidence. The Desktop `metaheuristic` connection was down for this run: it was launched
  and read over the Dispatcher's own MCP endpoint `/rest/v1/mcp`, called from the box (MH's REST has no route that
  initializes an ExecContext's source-level inputs).
- **2026-10-27, E3, ExecContext #5295, Task OK (payload `dbdbe1c`).** `formFields` (Variable #250389, 2,571 bytes, read
  in full - the MCP read's default budget truncates at 1,024 bytes, so it was re-read with `maxBytes`): 0 fields,
  `embedding` null. `inlineScriptSketches` showed why: three `window.REACT_COMPONENTS.push({ divId: "~", component: "~",
  props: {...} })` scripts (435, 8,372 and 180 bytes) - the wrapper's keys are bare, so it is not JSON, and only its
  `props` value is. Learned: read the wrapper as JS and its props as JSON (`vc_page.react_component_pushes`).
- **2026-10-27, E4, ExecContext #5319, both Tasks OK (payload `1b9b0c1`).** Launched from this chat as "E2" while the
  E3/E4 work above was pushed from another one, so it ran E4's payload; launched and read over HTTP from the box -
  `/rest/v1/mcp` for the launch, `GET /rest/v1/dispatcher/source-code/exec-context/{ec}/download-variable/{id}` for
  the outputs (Variable content of this home is on disk: psql `lo_get` returns nothing). `formFields` (Variable
  #251437, 17,823 bytes, read in full): `embedding` `react-components` - `components/Header`, `components/AppForm`,
  `components/Footer` - and 0 fields; `applyVariables` (#251438) an empty block. The AppForm props carry no
  `questionLabels`: they are `active_question_groups`, `app_uuid`, `future_batch_names`, `update_kind`, `user_hnid`,
  and `active_question_groups` is `{group: {fieldName: {prompt: {q, required, subtitle?, placeholder?} | null}}}` -
  51 entries in 8 groups (Founders 4, Founder Video 2, Company 10, Progress 13, Idea 4, Equity 12, Curious 3, Batch
  Preference 3); 50 prompts carry `q` and `required`, 8 a `subtitle`, 3 a `placeholder`; `founderBios`' prompt is
  null. `apply-*.js` (`AppForm` = `({user_hnid, active_question_groups, update_kind, app_uuid, future_batch_names})`)
  builds its labels from `prompt.q`; answers arrive later over GraphQL (`/graphql`). Learned: the question
  definitions ARE in the server's props, under the snake-case name - CT `test_yc_active_question_groups.py` (Green-1
  `[]`, Red, Green-3), tests 96/96.
- **2026-10-27, E5, ExecContext #5406, both Tasks OK (payload `c54075e`).** `formFields` (Variable #258293, 38,550 bytes)
  and `applyVariables` (#258294, 104 lines) read in full. `source` `props`, `fieldCount` 51, `candidates` {props 51,
  html-form 0}. Checked against the page independently of the extraction: the 51 (group, fieldName) entries of
  `propsSkeleton...active_question_groups` equal the fields' (section, key), same order, keys unique (F2); 51 `<-`
  lines, names unique and in field order, `?` exactly where `required` is not `true` (F5); `app_uuid` and `user_hnid`
  stay `str:<length>` (F6). Seven labels differ from the skeleton's `q` only because the skeleton cuts at 160
  characters - each is a prefix match; `percent2`'s label is cut at the 300-character label cap. Two limits of the
  definition, both in the bundle's code rather than the props (E6): no field has a type - three are uploads
  (`videoS3Key`, `demoS3Key`, `codingAgentSession`); and `required` is per question, not per path through the form -
  `futureBatchName` is required on the page but asked only when a future batch is chosen.

### 7. Experiments

| id | hypothesis | answers | SourceCode | riskiest assumption | verdict |
|---|---|---|---|---|---|
| E1 | the request taken literally: sign in to YC over plain HTTP the way YC's own SSO client does, read the form page's Inertia props, extract the fields generically, emit the apply inputs | - | `vc-form-survey-yc-synthetic-1.0` (payload `362f738`) | YC lets a plain HTTP client sign in with the password alone - no reCAPTCHA, no two-factor code, no e-mailed new-device code; the cheapest run that shows it is this run | REJECTED - ExecContext #5156: the sign-in held (F1's sign-in half, F3), but the signed-in form page has no Inertia `data-page` |
| E2 | read the form page whatever carries it: every standard embedded state, then the server-rendered form controls; record the page's structure when neither yields a field | E1, ExecContext #5156: the apply page is not Inertia | `vc-form-survey-yc-synthetic-1.0` (payload `aa1946b`) | the form's definition reaches the server's HTML at all - in an embedded state or as form controls - rather than being fetched by the page's JavaScript after load | REJECTED - ExecContext #5286: Task OK, 0 fields; no standard embedding, 0 forms, 0 controls; 9 inline scripts and the bundle `apply-NOt1hKGv.js` |
| E3 | the edit page's inline scripts push `{divId, component, props}` onto `window.REACT_COMPONENTS`, and the props carry `questionLabels` - the set of questions the form shows (`hideQuestionsWithoutLabels`), fieldName -> {q, subtitle, placeholder}; the YC adapter reads the fields from it | E2, ExecContext #5286, and the public bundle `apply-NOt1hKGv.js` read from outside | `vc-form-survey-yc-synthetic-1.0` (payload `dbdbe1c`) | the inline scripts pass the props as JSON (a literal or `JSON.parse` of a string) - the sketches in `pageStructure.inlineScriptSketches` show the shape if not | REJECTED - ExecContext #5295: the pushes are there (3), but the wrapper is a JS literal with bare keys - `push({ divId: "~", component: "~", props: {JSON} })` - so nothing was read; 0 fields |
| E4 | E3 with the wrapper read as JS: `component` from its string literal, `props` from the balanced JSON object after `props:` | E3, ExecContext #5295: `inlineScriptSketches` | `vc-form-survey-yc-synthetic-1.0` (payload `1b9b0c1`) | the props of the 8,372-byte push carry `questionLabels` | REJECTED - ExecContext #5319: the three pushes are read (`react-components`), but no prop is named `questionLabels`; the definitions are under the AppForm's `active_question_groups`; 0 fields |
| E5 | one field per entry of the AppForm's `active_question_groups`: key = the field name, label = `prompt.q`, required = `prompt.required`, help = `subtitle` or `placeholder`, section = the group | E4, ExecContext #5319: `propsSkeleton` | `vc-form-survey-yc-synthetic-1.0` (payload `c54075e`) | the 51 entries are the whole form - no question is added by the bundle without a server entry | CHAMPION - ExecContext #5406: 51 fields from `props`, the page's 51 entries in the same order (F2), 51 inputs, `?` exactly where `required` is not true (F5), F1/F6 hold; types unknown - E6 |
| E6 | if the field set is right but types, required flags and choices are needed: read them from the bundle's code - each field component is called with a `fieldName` literal (125 in `apply-*.js`) and its options / validation schema | E3/E4, once the set holds: `questionLabels` carries no types | - | the bundle's minified calls keep `fieldName` and `options` as literals next to the component they render | OPEN |
| E7 | if YC demands a captcha for a plain HTTP client: a real browser (Edge, installed on the Processor's box) driven over its debugging protocol | E1's riskiest assumption - not observed in E1-E4 | - | the captcha is not demanded of a real browser; an e-mailed code would still need a person | OPEN |

Measured alike: no numeric metric; F1-F6 are pass/fail.

### 8. Production readiness

`vc-form-survey-yc-synthetic-1.0` carries `synthetic` in its name: never production ready (§0.21). The survey reads
only; a production apply flow that wants it as a pre-flight check (has the form changed?) gets its own candidate.

---

## B. VC apply - `vc-apply-yc-1.0`

**Adding a fund's apply** - the generic core (`vc_apply.py`) does not change: the fund's adapter gains `may_send_apply`,
`form_context(html)`, `read_answers`, `write_answers`, `READ_OPS` / `WRITE_OPS`, `NOT_WRITABLE`, `CHOICES`, `LIMITS`;
a descriptor `functions/fn-vc-apply-<fund>/mh-function.yaml` (`vc_apply.py`, the fund's Vault entry); and the fund's
own `vc-apply-<fund>-1.0.mhsc`, declaring the inputs that fund's survey defined. The inputs are fund-specific, which
is why there is no shared `.mhscp` for the apply.

### 1. Purpose

Fill a fund's application with the founder's answers: sign in with the founder's account, read what the application
holds, and save every answer the run brings that differs - the way the fund's own page saves, with the previous value
of every replaced answer kept in the run's output. The application is filled, never submitted: submitting is the
founder's act on the fund's site.

**Business frame (DAHF §H.5), derived from the request of 2026-11-02 - no question was needed:**

- **Objective:** the founder's YC application (`apply.ycombinator.com/apps/9121f32e-.../edit`) holds the founder's
  answers for the product NRVV - a continuation of the previous (RG) application - written for an LLM reader:
  precise, complete, no persuasion technique, nothing the founder did not state or the repositories do not show.
- **Success:** a production ExecContext of `vc-apply-yc-1.0` saves every answer that differs; YC answers `success`
  with no errors; the read-back holds every sent value (A3); no question outside the patch changed (A4).
- **Invariants:** the application is not submitted (A5); the founder's profile (`bio/aebc3402-.../edit`, filled by the
  founder) is not touched (A6); the credential appears nowhere (A7); an answer whose facts are not known stays as YC
  holds it - its input is null (A8).
- **Done:** the ExecContext id, the saved questions read back by value, and the questions left to the founder.

### 2. The graph

One process, `apply` -> `mh.asset.vc-apply-yc_1.0`, `tries 1`, `timeout 240`. The order inside the Function:

1. **The secret handoff first** (the Processor's `accept()` waits 10 seconds).
2. **The inputs and the three outputs resolved** before the fund's site is called; the answers are the non-null
   `yc*` inputs.
3. **Sign-in and the form page** - the survey's own `survey()` of the adapter, under `may_send_apply`.
4. **The form context** from the page: CSRF token, `app_uuid`, `update_kind`, the question keys.
5. **Every answer checked against the form before anything is written** - a question the form does not have, an
   upload or profile, a choice outside its values, `describe` over 50 characters: one refusal ends the run, nothing is
   written in part.
6. **SHOW_APP** - the application's status and answers -> `currentAnswers`; the differing answers -> `applyPatch`.
7. **Production only:** a submitted or not editable application is refused; one `UPDATE_APP` with the patch as an
   autosave; SHOW_APP again; the sent values and every other question compared -> `applyResult`.

`tries 1`: a save whose outcome is unknown is not sent twice, and a failed sign-in is not repeated.

### 3. The run-data contract

| variable | dir | meaning | permitted values |
|---|---|---|---|
| `formUrl` | in | the application's page | an https url on `apply.ycombinator.com`, `.../apps/<id>/edit` |
| `production` | in, nullable | exactly `true`: save; anything else (JSON `null` at a synthetic launch): read and compute only | `true` or `null` |
| `yc<Question>` x 51 | in, nullable | the answer the question is to hold; null leaves it as YC holds it; the empty string clears it | text; `ycStage` `1` / `2`; `ycRevenue`, `ycIncyet`, `ycInvestyet`, `ycCurrentlyraising` `yes` / `no`; `ycBatchPreference` `current` / `future`; `ycDescribe` at most 50 characters; `ycVideo`, `ycDemo` (no AppQuestions fields - E1), `ycVideoS3Key`, `ycDemoS3Key`, `ycCodingAgentSession`, `ycFounderBios`, `ycRevenueamount` always null |
| `currentAnswers` | out | JSON: `status` (submitted, editable, batch, video key, ...) and `questions`, as read before any write | - |
| `applyPatch` | out | JSON: `mode`, `answersGiven`, `differing`, `alreadyHeld`, `patch`, `heldBefore` (the value each patched question held) | - |
| `applyResult` | out | JSON: synthetic `{sent: false, wouldSend}`; production `{sent, savedQuestions, success, persisted, errors, readBackMismatches, othersChanged, submittedAfter, heldAfter}` | - |

- **Credential, company, launch:** as section A part 3 - `VC_YC_AUTH`, a company whose Vault (or the management
  company's) holds it, `mh_create_exec_context_with_variables` with every input in the map.
- **What the page shows only on a path** (apply-*.js): `meet` with more than one founder; `inctype` / `incpercent` when
  `incyet` is `yes`, `percent2` when `no`; `incinvest`, `investamount`, `bank`, `burn`, `runway` when `investyet` is
  `yes`; `raisingdetails` when `currentlyraising` is `yes`; `usernums` when `stage` is `2`, `whenbeta` when `1`;
  `revenueamount`, `revenuesource`, `growthrate` when `revenue` is `yes`; `futureBatchName` / `futureBatchWhy` when
  `batchPreference` is `future`. An answer to a question its path hides is saved but not shown - give none.

### 4. Durable side effects

Synthetic: none in MH but the three output Variables; on YC a signed-in session. Production: the application's saved
answers change for exactly the questions in `applyPatch.patch`; their previous values are `applyPatch.heldBefore`.
Nothing is submitted; the founders' profiles and the uploads are not touched.

### 5. Fitness criteria

| # | criterion | hardness | type | how it is observed |
|---|---|---|---|---|
| A1 | the sign-in completes without a person and the AppForm's context is read | hard | D | the console line `form: apply.ycombinator.com/apps/.../edit, questions: <n>` |
| A2 | a synthetic run sends no write | hard | D | `applyResult.sent` false; in code `graphql_body` allows `UPDATE_APP` only in production (`test_graphql_body_allows_the_write_only_when_the_run_allows_it`) |
| A3 | a production save is confirmed: `success` true, no `errors`, every sent question reads back its sent value | hard | D | `applyResult` read in full |
| A4 | no question outside the patch changed | hard | D | `applyResult.othersChanged` empty |
| A5 | the application is not submitted | hard | D | `applyResult.submittedAfter` false; in code `update_input` carries no `submitOnSave` (test) |
| A6 | the founders' profiles and the uploads are not touched | hard | D | in code: no `UPDATE_BIO` / upload operation is listed in `READ_OPS` / `WRITE_OPS`; `check_answers` refuses those inputs (tests) |
| A7 | the credential appears in no console line and no Variable | hard | D | as section A F4: the same sign-in code |
| A8 | every answer states only what the founder stated or the repositories show, precisely, for an LLM reader | hard | P | the founder reads `applyPatch.patch` (and the report of the run) |

### 6. Corrections

- **2026-11-02, the import.** `971.060`: the deployed Dispatcher parses `cleaningPolicy` as one enum value and refused
  `ASSETS, FULL_AFTER_ONE_WEEK` (MH `HEAD` reads it as a comma-separated String since `4129dfec7`, which the deployed
  build predates). Both vc-application descriptors carry the line as a comment until the redeploy (`77b8509`, `08f333c`);
  the import then answered OK and listed SourceCode #257 `vc-apply-yc-1.0` valid.
- **2026-11-02, E1, ExecContext #7433, Task #487467 (ERROR, exit 1, payload `08f333c`).** Console: the sign-in as in
  section A (`/start_sign_in` 200, `/sign_in` 200), the form page 200, `form: ... questions: 51, updateKind: None`,
  `POST apply.ycombinator.com/graphql` HTTP 200 with the page's CSRF token, then `SHOW_APP: GraphQL errors: Field 'video'
  doesn't exist on type 'AppQuestions'; Field 'demo' doesn't exist on type 'AppQuestions'`. Learned: the form's prompts
  are not all AppQuestions fields - `video` (the YouTube url) and `demo` (the demo url) are listed by the server but
  stored nowhere the App exposes, and the edit page renders neither. The read now selects only the fields the page's
  `AppQuestionsFragment` declares (`vc_fund_yc.APP_QUESTIONS`), and an answer to any other question is refused as not
  writable - CT `test_the_read_selects_only_fields_app_questions_declares` (Green-1 `video`/`demo` selected, Red,
  Green-3), tests 118/118.
- **2026-11-02, E2, ExecContext #7434, both Tasks OK (payload `37686c9`).** `currentAnswers` (#374693) and `applyResult`
  (#374695) read in full: the application `9121f32e-...` is `unsubmitted`, `editable`, batch `w2027` (W27, Winter 2027,
  `currentBatch` true), no video uploaded, `agentFilledQuestions` empty; every question null but the form's defaults
  `stage` `1` and `revenue` `no` - YC copied nothing from the previous (RG) application. `applyResult` `{sent: false,
  wouldSend: []}` (A2). The read of E1's riskiest assumption holds: the signed-in session is authorized for the App.
- **2026-11-02, E3, ExecContext #7435, both Tasks OK (payload `37686c9`).** 18 answers given, none refused; `applyPatch`
  (#374750): 16 differing, `stage` and `revenue` already held; `make` read from the middle of the patch - the text
  arrived as sent, line breaks included. Nothing sent (A2). The answers left null are the facts the founder has not
  stated (equity breakdown, investment, fundraising, location after YC and why, beta date, cofounder search,
  accelerators, why YC, how he heard of it, urls, referral code) and the uploads.
- **2026-11-02, E4, ExecContext #7436, both Tasks OK, production (payload `37686c9`, SourceCode in
  `source-codes-production/` since `fd6b817`).** The same 18 answers, `production` `true`. `applyResult` (#374807) read
  in full: `sent` true, 16 `savedQuestions` (others2, name, describe, make, where, howfar, worked, techstack, since, exp,
  get, money, ideas, incyet, inctype, batchPreference), `success` true, `persisted` true, `errors` [],
  `readBackMismatches` [] (A3), `othersChanged` [] (A4), `submittedAfter` false (A5). Learned: the page's autosave form
  (`autosave: 1`, the changed questions only) persists into `app.questions`; a second SHOW_APP in the same session
  returns exactly the sent text, line breaks included.
- **2026-11-06, the founder's correction: no `source-codes-production/`.** In DAHF every `.mhsc` declares the optional
  source-level input `production`, and a run is production exactly when that input is `true`: production is a property
  of the run, not a place in the bundle. `vc-apply-yc-1.0` already worked that way - `<- production?` in its variables
  and its process, and `vc_apply.is_production` takes exactly `"true"` - so E3 (#7435) and E4 (#7436) ran the same
  SourceCode #257 and differed only in that input. The move of 2026-11-02 (`68eb913`; reported then as `fd6b817`, before
  the branch was rewritten) followed DAHF §0.21, which prescribes the directory and says only a `.mhsc` in it is launched
  in production mode. The `.mhsc` is back in `source-codes/`, byte for byte (same uid, same registration), and
  `mh-bundle.yaml` no longer declares the directory.
- **2026-11-06, later the same day: the founder keeps the two directories.** Both rules hold together: every `.mhsc`
  declares `<- production?` and a run is production exactly when it is `true` (§0.15), AND a released `.mhsc` lives in
  `source-codes-production/` (§0.21). The founder's reasons: (1) in MH's standard UI the STARTED ExecContexts of a
  production `.mhsc` are visible by filtering; (2) with git delivery at `HEAD`, a release of a `.mhsc` stays in
  `source-codes-production/` while its next version is developed in `source-codes/`. `vc-apply-yc-1.0.mhsc` is back in
  `source-codes-production/`, byte for byte (same uid, SourceCode #257), and `mh-bundle.yaml` declares the directory
  again. Observed while deciding (MH `SourceCodeImpl`: `id`, `version`, `companyId`, `uid`, `createdOn`, `valid`,
  `latch`, `scType`, `params` - no path): MH does not know which directory a SourceCode came from, so a production
  `.mhsc` is told apart in MH by its uid alone - the next version under development needs a uid of its own (§0.19).

### 7. Experiments

| id | hypothesis | answers | SourceCode | riskiest assumption | verdict |
|---|---|---|---|---|---|
| E1 | read the application over YC's GraphQL the way its page does - POST `/graphql`, the session's cookies, the page's CSRF token - with no answers given: the read and an empty patch | - (section A's E5: the form, and the save path read in `apply-*.js`) | `vc-apply-yc-1.0`, `production` null (payload `08f333c`) | `/graphql` answers a plain HTTP client with the signed-in session and the page's token, and SHOW_APP accepts this run's own selection | REJECTED - ExecContext #7433: `/graphql` answered HTTP 200 to the signed-in session, but SHOW_APP refused the selection - `video` and `demo` are no AppQuestions fields |
| E2 | E1 with the selection limited to the fields AppQuestions declares | E1, ExecContext #7433: `Field 'video' / 'demo' doesn't exist on type 'AppQuestions'` | `vc-apply-yc-1.0`, `production` null (payload `37686c9`) | the 46 remaining fields are all AppQuestions fields, and the session is authorized for the App (GraphQL validates before it authorizes, so E1's 200 does not show it) | BEATEN by E3 - ExecContext #7434: the App read in full (unsubmitted, editable, W27), A1 and A2 held |
| E3 | E2 with the founder's answers: every answer passes the form's checks and the patch is computed against what YC holds | E2, ExecContext #7434: every question unanswered but the defaults | `vc-apply-yc-1.0`, `production` null (payload `37686c9`) | the answers fit the form's values and limits | CHAMPION - ExecContext #7435: 18 answers, none refused, 16 differing, 2 held; nothing sent |
| E4 | production: the patch saved as the page's autosave saves it (`autosave: 1`), then read back | E3, ExecContext #7435 | `vc-apply-yc-1.0`, `production` true | an autosave persists the answers into `app.questions` (`persisted` true), as a regular save would | CHAMPION - ExecContext #7436: 16 questions saved, `success` and `persisted` true, read back exactly, nothing else changed, not submitted |

### 8. Production readiness

| condition (§0.21 and the flow's own) | state |
|---|---|
| 1. a production mode at all: a production run writes where the business reads | met - read from the graph and `vc_apply.py`: it writes the application named by the input `formUrl`, never a target of its own |
| 2. the success criteria and invariants hold by observed values in a synthetic run - the CHAMPION | met - E3, ExecContext #7435: A1, A2 held; the patch computed against the application's own answers |
| 3. every part has its production counterpart: the Vault holding `VC_YC_AUTH`; no SourceCode bound | met for the key - section A's runs (#5156 ... #5406) took `VC_YC_AUTH` from the management Vault; re-checked before every launch |
| 4. no `synthetic` in the name, no `prod` / `dev` / `test` | met - `vc-apply-yc-1.0` |
| 5. A2, A5, A6, A7 hold in code (unit tests) | met - `tests/test_vc_apply.py`, 118 of 118 |

**Evaluated production ready on 2026-11-02, every condition met; in `source-codes-production/` (§0.21).** A run is
production when its `production` input is exactly `true` - as in E4 (#7436), on the founder's request of 2026-11-02 ("now i
need you to start production applying"), the production decision in as many words.

---

## C. VC update - `vc-update-yc-1.0`

**Adding a fund's update** - the core (`vc_update.py`, over `vc_apply.py`'s generic core) does not change: the fund's
adapter gains `update_kinds(html)`, `read_all_answers`, `update_questions`, `update_submit_input`, `update_refusal` and
`submit_update`; a descriptor `functions/fn-vc-update-<fund>/mh-function.yaml` (`vc_update.py`, the fund's Vault entry);
and the fund's own `vc-update-<fund>-1.0.mhsc`, declaring the inputs that fund's survey defined.

### 1. Purpose

Change a fund's application after it was submitted: sign in with the founder's account, open the update form of one
update kind, read what the application holds, and submit an update with every answer the run brings that differs -
the way the fund's own page submits one. Why a flow of its own: after a submit YC keeps only some questions editable,
each behind an update kind, and a change is an update - a distinct act YC records ("Update submitted") - not an
autosave of a draft. The apply refuses a submitted application; the update refuses one that is not submitted.

**Business frame (DAHF §H.5), derived from the request of 2026-11-20 - no question was needed:**

- **Objective:** the founder's submitted W27 application carries what changed since the submit, in the questions YC
  still lets change - written for an LLM reader, as the application itself.
- **Success:** a production ExecContext of `vc-update-yc-1.0` submits one update; YC answers `success` with no errors;
  the read-back holds every sent value (U3); no question outside the patch changed (U4).
- **Invariants:** never a first submit (U5); the applicants, the founders' profiles and the uploads are not touched
  (U6); the credential appears nowhere (U7); an answer whose facts are not known stays as YC holds it - its input is
  null.
- **Done:** the ExecContext id, the questions the update changed, read back by value, and what YC does not let change.

### 2. The graph

One process, `update` -> `mh.asset.vc-update-yc_1.0`, `tries 1`, `timeout 240`. The order inside the Function:

1. **The secret handoff first** (the Processor's `accept()` waits 10 seconds).
2. **The inputs and the three outputs resolved** before the fund's site is called; the answers are the non-null
   `yc*` inputs.
3. **Sign-in and the page at `formUrl`** - the survey's own `survey()` of the adapter, under `may_send_apply`. The page
   that only chooses an update kind refuses the run, naming the kinds (`update_kinds`).
4. **The form context** of the kind's page: CSRF token, `app_uuid`, `update_kind`, the kind's question keys.
5. **SHOW_APP over every AppQuestions field** (`read_all_answers`) -> `currentAnswers`, with the form's kind and keys.
6. **Every answer checked against the kind's form** - a question the form does not offer, an upload or profile, a choice
   outside its values: refused, after the read and before anything is written -> `updatePatch` (`refused`, `patch`,
   `heldBefore`, `refusal`, `updateInput` - the exact input a production run sends).
7. **Production only:** an application not submitted, neither editable nor fully editable, or a form with no
   `update_kind`, is refused; one `UPDATE_APP` with the update input; SHOW_APP over every field again; the sent values
   and every other question compared -> `updateResult`.

`tries 1`: an update whose outcome is unknown is not submitted twice, and a failed sign-in is not repeated.

### 3. The run-data contract

| variable | dir | meaning | permitted values |
|---|---|---|---|
| `formUrl` | in | the update form of one kind | an https url on `apply.ycombinator.com`, `.../apps/<id>/edit/<kind>` - for this application `progress`, `fundraise`, `cofounder`, `video` or `demo` (E2) |
| `production` | in, nullable | exactly `true`: submit the update; anything else (JSON `null` at a synthetic launch): read and compute only | `true` or `null` |
| `yc<Question>` x 51 | in, nullable | as section B part 3; an answer must be a question of the kind's form | as section B part 3 |
| `currentAnswers` | out | JSON: `form` {`updateKind`, `formKeys`}, `status` and `questions` (every AppQuestions field), as read before any write | - |
| `updatePatch` | out | JSON: `mode`, `updateKind`, `refused`, `answersGiven`, `differing`, `alreadyHeld`, `patch`, `heldBefore`, `refusal`, `updateInput` | - |
| `updateResult` | out | JSON: synthetic `{sent: false, wouldSend, refusal}`; production `{sent, updateKind, savedQuestions, success, persisted, errors, readBackMismatches, othersChanged, submittedAfter, statusAfter, heldAfter}` | - |

- **Credential, company, launch:** as section A part 3 - `VC_YC_AUTH`, a company whose Vault (or the management
  company's) holds it, `mh_create_exec_context_with_variables` with every input in the map. SourceCode #469.
- **What the update sends** (YC's "Submit update", `l_` in `apply-ByPkvzu_.js`, the same builder as `Lw` of
  2026-10-27): one `UPDATE_APP` whose input carries every question of the kind's form (minus `videoS3Key` /
  `demoS3Key`), `submitOnSave: 1` and `updateKind`. Two deliberate differences from the page, so that nothing the run
  does not bring changes: no `applicantsAttributes` (the page restates the applicants that have an e-mail), and every
  question not patched sent as YC holds it, not normalized again (the page re-normalizes `url` / `productLink`);
  `revenueamount` JSON-stringified, as the page does.

### 4. Durable side effects

Synthetic: none in MH but the three output Variables; on YC a signed-in session. Production: one update recorded by YC
on the application; its saved answers change for exactly the questions in `updatePatch.patch`, whose previous values are
`updatePatch.heldBefore`. The application stays submitted; the applicants, the founders' profiles and the uploads are not
touched. An update cannot be withdrawn from here.

### 5. Fitness criteria

| # | criterion | hardness | type | how it is observed |
|---|---|---|---|---|
| U1 | the sign-in completes without a person and the kind's form context is read | hard | D | `currentAnswers.form` - `updateKind` and `formKeys` |
| U2 | a synthetic run sends no write | hard | D | `updateResult.sent` false; in code `graphql_body` allows `UPDATE_APP` only in production (`test_the_update_write_is_sent_only_when_the_run_allows_it`) |
| U3 | a production update is confirmed: `success` true, no `errors`, every sent question reads back its sent value | hard | D | `updateResult` read in full |
| U4 | no question outside the patch changed - over every AppQuestions field, not only the kind's | hard | D | `updateResult.othersChanged` empty |
| U5 | never a first submit: the application was submitted before, and the input carries the form's `updateKind` | hard | D | in code `update_refusal` and `update_submit_input` refuse otherwise (tests) |
| U6 | the applicants, the founders' profiles and the uploads are not touched | hard | D | in code: no `applicantsAttributes`; uploads and profiles are never in the questions (tests) |
| U7 | the credential appears in no console line and no Variable | hard | D | as section A F4: the same sign-in code |
| U8 | every answer states only what the founder stated or the repositories and run records show, precisely, for an LLM reader | hard | P | the founder reads `updatePatch.patch` |

### 6. Corrections

- **2026-11-20, E1, ExecContext #11491, Task #623872 (ERROR, exit 1, payload `1cbe879`), `formUrl` `.../edit`.** The
  sign-in held as in section A; the page at `/edit` answered HTTP 200, then `the form page carries no
  active_question_groups`. Learned from the survey (E2): a submitted application's `/edit` is not a form.
- **2026-11-20, E2, the survey `vc-form-survey-yc-synthetic-1.0` (SourceCode #256), ExecContext #11492, both Tasks OK,
  `formUrl` `.../edit`.** `formFields` (#515401) read in full: `embedding` `inertia` - YC's apply pages are Inertia now
  (they were `window.REACT_COMPONENTS` pushes on 2026-10-27) -, component `apply/ChooseUpdateKind`, props
  `visible_update_kinds` {progress: Progress Update, fundraise: Fundraising Update, cofounder: Team Update, video:
  Founder Video Update, demo: Demo Video Update} and `app_uuid`; 0 fields; script `apply-ByPkvzu_.js`. That public
  bundle, read from outside: each kind links `/apps/<uuid>/edit/<kind>`, an AppForm with `update_kind` = the kind; its
  submit builder `l_` equals `Lw` of 2026-10-27. Learned: the update's `formUrl` is the kind's page; the choosing page
  now refuses the run naming the kinds (`update_kinds`, tests 133/133, payload `adbb33e`). No kind offers the Idea
  section (`get`, `ideas`, `exp`, `money`) or the Company section beyond the product links: after a submit those
  answers stay as submitted.
- **2026-11-20, E3, ExecContext #11493, both Tasks OK (payload `adbb33e`), `formUrl` `.../edit/progress`, no answers.**
  `currentAnswers` (#515456) read in full: `updateKind` `progress`; 13 form keys - `demoS3Key`, `productLink`,
  `productCreds`, `howfar`, `worked`, `techstack`, `stage`, `usernums`, `whenbeta`, `revenue`, `revenueamount`,
  `revenuesource`, `growthrate`; the application `submitted`, `editable` true, `fullEditable` false, status `submitted`;
  `refusal` null. The Inertia AppForm is read by `form_context` unchanged (`embedded_state`).
- **2026-11-20, E4, ExecContext #11494, both Tasks OK, synthetic, answers `howfar` and `techstack`.** `updatePatch`
  (#515513) read in full: none refused, both differing; `updateInput` - the 12 questions of the form a read selects,
  `submitOnSave` 1, `updateKind` `progress`; the two answers byte for byte, every other question as held. Nothing sent
  (U2).
- **2026-11-20, E5, ExecContext #11495, both Tasks OK, production (SourceCode #469 in `source-codes-production/` since
  `bc0c196`).** The same answers, `production` `true`. `updateResult` (#515570) read in full: `sent` true,
  `savedQuestions` howfar, techstack, `success` true, `persisted` true, `errors` [], `readBackMismatches` [] (U3),
  `othersChanged` [] over every AppQuestions field (U4), `submittedAfter` true, `statusAfter` `submitted`.
- **2026-11-28, E6, ExecContext #16135, both Tasks OK, synthetic - a second update of the same kind, answers `howfar` and
  `techstack`.** `currentAnswers` (#600822): the form unchanged since E3 (`progress`, the same 13 keys), the application
  `submitted` and `editable`; YC held E5's `howfar` byte for byte. `updatePatch` (#600823): none refused, `howfar`
  differing, `techstack` already held; the input as in E4. Nothing sent (U2).
- **2026-11-28, E7, ExecContext #16136, both Tasks OK, production.** `updateResult` (#600880) read in full: `sent` true,
  `savedQuestions` howfar, `success` and `persisted` true, `errors` [], `readBackMismatches` [] (U3), `othersChanged` []
  (U4), `submittedAfter` true, `statusAfter` `submitted`. Learned: a submitted application takes a second update of the
  same kind, and the flow needs no change for it.
- **2026-11-28, E8 #16137 (synthetic) and E9 #16138 (production) - the founder's revert of E7: `howfar` back to E5's
  text.** E8: YC held E7's text, 1 differing (`howfar`), nothing sent. E9 `updateResult` (#600992): `sent` true, `success`
  and `persisted` true, `errors` [], `readBackMismatches` [], `othersChanged` [], `submittedAfter` true, `statusAfter`
  `submitted`. An update is not withdrawn: a revert is one more update with the earlier text.

### 7. Experiments

| id | hypothesis | answers | SourceCode | riskiest assumption | verdict |
|---|---|---|---|---|---|
| E1 | a submitted application's `/edit` is the AppForm with an `update_kind`, its `active_question_groups` the questions YC still lets change; read it and the application, no answers | - (the 2026-10-27 bundle: `update_kind` titles, "Submit an update" linking `/apps/<uuid>/edit`) | `vc-update-yc-1.0`, `production` null (payload `1cbe879`) | the page at `/edit` is a form | REJECTED - ExecContext #11491: no `active_question_groups` on the page |
| E2 | the survey records what `/edit` of a submitted application is | E1, ExecContext #11491 | `vc-form-survey-yc-synthetic-1.0` | the page is still read by the survey's core | CHAMPION (a read) - ExecContext #11492: Inertia `apply/ChooseUpdateKind` with five kinds, each at `/edit/<kind>` |
| E3 | the kind's page `/edit/progress` is the AppForm of that kind; read it and the application, no answers | E2, ExecContext #11492, and `apply-ByPkvzu_.js` | `vc-update-yc-1.0`, `production` null (payload `adbb33e`) | `form_context` reads the Inertia AppForm | BEATEN by E4 - ExecContext #11493: `progress`, 13 keys, submitted and editable, no refusal |
| E4 | E3 with the founder's answers: every answer is a question of the kind's form, and the update input is computed against what YC holds | E3, ExecContext #11493 | `vc-update-yc-1.0`, `production` null | the answers fit the kind's form | CHAMPION - ExecContext #11494: none refused, 2 differing, the input as the page builds it; nothing sent |
| E5 | production: the update submitted as the page's "Submit update" does, then read back | E4, ExecContext #11494 | `vc-update-yc-1.0`, `production` true | YC accepts the button's input without `applicantsAttributes` and keeps the changed answers in `app.questions` | CHAMPION - ExecContext #11495: `success` and `persisted` true, read back exactly, nothing else changed, still submitted |
| E6 | a second update of the same kind, synthetic: the form and the held answers read again, the input computed | E5, ExecContext #11495 | `vc-update-yc-1.0`, `production` null | the kind's form is unchanged and still offered after one update | CHAMPION - ExecContext #16135: the same form, E5's text held, 1 differing; nothing sent |
| E7 | production: the second update submitted, then read back | E6, ExecContext #16135 | `vc-update-yc-1.0`, `production` true | YC accepts another update of a kind already updated | CHAMPION - ExecContext #16136: `success` and `persisted` true, read back exactly, nothing else changed, still submitted |
| E8, E9 | the revert of E7 - E5's text as a third update, synthetic then production | E7, ExecContext #16136 | `vc-update-yc-1.0`, `production` null, then true | - (E6 / E7 again) | CHAMPION - ExecContext #16138: E5's text read back exactly, nothing else changed, still submitted |

### 8. Production readiness

| condition (§0.21 and the flow's own) | state |
|---|---|
| 1. a production mode at all: a production run writes where the business reads | met - it updates the application named by the input `formUrl`, never a target of its own |
| 2. the success criteria and invariants hold by observed values in a synthetic run - the CHAMPION | met - E4, ExecContext #11494: U1, U2 held; the update input computed against the application's own answers |
| 3. every part has its production counterpart: the Vault holding `VC_YC_AUTH`; no SourceCode bound | met - the management Vault UNLOCKED, re-checked before every launch |
| 4. no `synthetic` in the name, no `prod` / `dev` / `test` | met - `vc-update-yc-1.0` |
| 5. U2, U5, U6, U7 hold in code (unit tests) | met - `tests/test_vc_update.py`, the suite 133 of 133 |

**Evaluated production ready on 2026-11-20, every condition met; in `source-codes-production/` (§0.21) since
`bc0c196`.** A run is production when its `production` input is exactly `true` - as in E5 (#11495), on the founder's
request of 2026-11-20 ("update form"), the production decision in as many words.
