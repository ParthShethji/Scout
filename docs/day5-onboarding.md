# Day 5 onboarding UI: new routes

All routes live under `/api/onboarding` (`marketplace/onboarding_api.py`). Errors follow the existing
onboarding routes: 404 unknown buyer or task, 409 refused (plain-string `detail`), 422 validation
(a list of `{loc, msg, type}` issues, never echoing submitted values).

## `GET /api/onboarding/{buyer_id}/suggestions?task_id=…`

Read-only "Save these preferences?" proposal for one task. Built from the task's events
(`party.private` plan, `task.line_sourced`) and the `deals` table; nothing is written.

- Evidence is a cake line whose deal is `AGREED`, `HELD`, `CONFIRMED` or `RELEASED` (refunds,
  disputes and timeouts are not evidence).
- `flavour:<value>`: the flavour of this task's cake was chosen in at least two deals across the
  buyer's tasks (`propose_preference_updates`) and is not already a favourite.
- `dietary:eggless` / `dietary:vegetarian`: this task's cake followed the rule but the profile does not.
- 404 when the task does not belong to this buyer.

```json
{"task_id": "party-…", "answered": false,
 "suggestions": [{"id": "flavour:chocolate", "attribute": "flavour", "value": "chocolate",
                  "evidence": ["deal-1", "deal-2"], "title": "Make chocolate your go-to cake flavour",
                  "message": "You chose chocolate twice"}]}
```

## `POST /api/onboarding/{buyer_id}/suggestions`

Body `{"task_id": "…", "ids": ["flavour:chocolate", "dietary:eggless"], "save": true}`;
`{"task_id": "…", "ids": [], "save": false}` is "Not now". One answer per task (409 after that).

- The client sends suggestion IDs only. Values are recomputed on the server, and unknown or
  stale IDs are refused (409), so a client cannot save arbitrary preferences.
- Saved suggestions are recorded in `onboarding.confirmed_suggestions` (with evidence and task ID)
  and applied to the answers the planner already reads: a flavour goes to the front of
  `taste.favourite_flavours`; a dietary rule is set in `about_you.dietary`. If step 1 has not been
  saved yet, the confirmed rule is still a hard constraint (`hard_constraints`) until step 1 is
  saved, which then becomes the single source of truth.
- The audit event `onboarding.suggestions_answered` carries only `{"saved": <count>}`.
- Response: `{"task_id", "answered": true, "saved": [ids], "suggestions": [], "state": <state view>}`.

## `POST /api/onboarding/{buyer_id}/delivery/use-saved`

Body `{"providers": ["zepto"]}` (or `"instamart"`). Saves step 3 with the saved-address reference the
buyer already chose in the linked basket, so the user never types an address reference. Requires a
basket link (409 otherwise) and a connected provider with a chosen address (409). Only opaque IDs are
stored. Returns the state view.

## State view additions

`GET /api/onboarding/{buyer_id}` (and every route returning the state view) now includes
`links`: public HashScan testnet links for the saved wallet account (`wallet_account`, or `null`),
Scout's payment collector (`payment_collector`) and the ERC-8004 identity registry
(`identity_registry`).

## Frontend

- `#/onboarding` opens the first unanswered step (or the summary); `#/onboarding/<step>` and
  `#/onboarding/summary` link directly. Mock data: `?mock=1` (`onboardingFixtures.ts`).
- The workspace shows a non-blocking setup banner until every step is answered and Scout can pay,
  a "Profile & guardrails" entry in the top bar, the "From your profile" chip, and the
  suggestions card on tasks at stage `done`.
- The basket access code typed in step 3 is sent once as a bearer header and not stored.
