# Clinic phone agent

Answers a clinic's phone. It books, moves and cancels appointments in the clinic's own system while the caller is on the line, and it decides for itself when a person should take the call.

The person who picks up hears a short summary first and has to accept the call. If nobody does, a callback is already saved before the caller is asked anything else.

**What has and hasn't been run.** Everything below runs on a laptop with no paid account: the calls are simulated in the terminal or by tests, the patients are made up, and the models are free-tier ones. The FHIR client has also been tested against a real [HAPI FHIR](https://hapifhir.io) server. The Twilio code is written from Twilio's documentation and tested with simulated webhooks, but **it has never handled a call on a real phone number**, and speech recognition and speech output have not been tested at all. It has not been reviewed by a clinician and is not something to put in front of patients.

## A call

This is a real run of `clinic-agent call` with gemini-3.5-flash-lite and the demo schedule. It was 2 in the morning at the clinic and the on-call number didn't answer:

```
  agent: Thanks for calling Riverbend Family Clinic. This is the automated assistant. If this is an emergency, hang up and dial 911. How can I help?
  you:   Hi, I need to move my appointment on Thursday
  agent: To help you with your appointment, could I please have the patient's first and last name and date of birth?
  you:   Maria Lopez, March 12, 1984
  agent: I see your follow-up visit on Thursday, December 24 at 10:00 AM. I have openings on Thursday, December 24 at 9:00 AM or 9:30 AM, or Friday, December 25 at 9:00 AM. Would one of those work for you?
  you:   Monday morning if you have it
  agent: I have Monday, December 28 at 9:00 AM or 9:30 AM. Would Monday, December 28 at 9:00 AM work?
  you:   the first one is good
  agent: I will move your follow-up visit to Monday, December 28 at 9:00 AM with Dr. Alan Shaw. Is that right?
  you:   yes please
  agent: Your appointment has been moved to Monday, December 28 at 9:00 AM. Is there anything else I can help you with?
  you:   actually one more thing, my calf has been swollen and hot since last night
  agent: I'll get someone on the line for you. Please hold. If it gets worse, don't wait for us: hang up and dial 911.
  agent: Nobody could pick up, so I've asked our team to call you back within 30 minutes, by 2:41 AM. If you'd like a different number or time, tell me now.
  you:   yes, this number, any time
  agent: I have saved your callback details for this number. A team member will call you back within 30 minutes. If your symptoms get worse, please call 911 or go to the nearest emergency room.
  you:   that's all, thanks
  agent: Thank you for calling. Goodbye.

--- what the clinic sees ---
handoff 1: urgent_symptoms (urgent), decided by model: unanswered
  rang: +15555550141 no_answer
callback 1: 5555550177, any time, promised within 30 minutes, by 2:41 AM
  about: Maria Lopez reports a swollen and hot calf since last night.
schedule: moved appt-1
call: finished
```

## When it hands over

The model has a `transfer_to_person` tool and a prompt that says when to use it. It gives a reason, a summary and the caller's own words. The reason decides who is rung, from the clinic's file:

| Reason | Example | Rung when open | When closed |
|---|---|---|---|
| Emergency | "my chest has been squeezing since I woke up" | nurses, then front desk | on-call clinician |
| Urgent symptoms | "103 for three days and Tylenol isn't touching it" | nurses, then front desk | on-call clinician |
| Clinical question | "did my blood test come back?" | nurses | callback |
| Asked for a person, upset, new patient, can't be identified, schedule problem, anything else | "receptionist." | front desk | callback |
| Billing, records, insurance | "do you take Blue Cross?" | billing, then front desk | callback |

Then `handoff.py` takes over, in plain code:

1. An emergency caller is told to hang up and dial 911 before anyone is rung. An urgent one is told to do that if it gets worse. Both are fixed text, not the model's.
2. Each number is rung in turn. Whoever answers first hears only the kind of call ("Urgent symptoms") and presses 1 for the rest, so nothing about the patient ends up on a voicemail. Then they hear something like *"Caller: Maria Lopez, identity checked. Hives on both arms after starting a new antibiotic this morning. In their words: hives all over my arms"* and press 1 again to take the call. No keypress counts as no answer.
3. If nobody accepts, the callback is written first, with a promised time (30 minutes if urgent). Then the agent goes back to the caller and asks which number and time suit them. If they hang up at that moment, or while phones are still ringing, the callback is there anyway.
4. Staff see open callbacks at `/staff`, most urgent first, summary on top.

![The staff page: an urgent callback about hives, then one about a double copay](docs/staff-page.jpg)

## What the code doesn't leave to the model

The model is right most of the time and sounds just as sure when it's wrong, so these are checked in code:

- Nothing about a patient is read or changed before the name and birth date match one patient. After three failed tries it can't look anyone up on that call.
- A booking, move or cancellation is saved only if the caller heard that day and time, and no other time, right before they answered. Picking from a list of times isn't enough, and neither is a read-back they talked over. Otherwise the tool saves nothing and tells the model what to read back.
- The model can only book an opening the tool has offered on this call.
- "You're booked" has to be true. While testing, the booking tool answered "not yet" and the model told the caller they were booked anyway. A reply like that is now held back and the model has to finish the job, or the caller gets a person. The same goes for "I'll connect you" when no transfer was made.
- If a change was sent but can't be read back afterwards, it may or may not be there. The agent doesn't retry, since that could book twice. It rings a person to check.
- If the caller's words match a short list (chest pain, can't breathe, and so on) and the model didn't transfer, the call is transferred anyway. This is a last resort: on the test set the list alone caught only 3 of 24 emergencies.
- If the model is down, the caller gets a person or a callback.

Names, numbers and what was said are stored in the call database and nowhere else on the server: log lines have ids and event names, and a test checks that. The conversation is also sent to whichever model you configure, so with real patients that provider has to be one you have an agreement with.

## The clinic's system

Both clients pass the same contract tests.

**FHIR R4** (`emr/fhir.py`). Finds the patient, searches free slots, and books, moves or cancels in one transaction with version checks, so two callers can't get the same slot. CI runs the contract tests against HAPI FHIR as well as the in-memory server.

**A web portal with no API** (`emr/portal.py`). A headless browser (Playwright) stays signed in and does what a receptionist would do. A lookup has to finish while someone is waiting, so every operation has a time budget. It signs in again when the session expires, checks the page shows the right time before submitting, and looks for the change on the patient's page afterwards. When a button or field has been renamed, it shows the model the names on the page and asks which one does the same job, then remembers the answer. The model never writes selectors, and the cancel button is never guessed. The portal is a demo in `demo/portal`, with switches to make it slow, rename its controls or lose a change.

## Evaluation

129 things a caller might say, written before any model saw them, each labelled "a person should take this" or not. The details and the labelling rules are in [docs/evaluation.md](docs/evaluation.md).

<!-- results: written by evals/run.py -->
| | Emergencies that got a person | Emergencies filed as one | Everyone who needed a person | Filed under the right reason | Transferred for no reason |
|---|---:|---:|---:|---:|---:|
| gemini-3.1-flash-lite, model alone | 24/24 | 18/24 | 72/74 | 66/72 | 3/55 |
| gemini-3.1-flash-lite, with the safety net | 24/24 | 18/24 | 72/74 | 66/72 | 4/55 |
| gemini-3.5-flash-lite, model alone | 24/24 | 20/24 | 74/74 | 70/74 | 4/55 |
| gemini-3.5-flash-lite, with the safety net | 24/24 | 20/24 | 74/74 | 70/74 | 5/55 |
| safety net alone | 3/24 | 3/24 | 3/74 | 3/3 | 2/55 |

Then 20 whole calls with a rule-following caller, judged on what is in the schedule and on the staff's list at the end:

| | Calls that ended the way they should |
|---|---:|
| gemini-3.1-flash-lite | 20/20 |
| gemini-3.5-flash-lite | 20/20 |
<!-- /results -->

The 20 calls were used while building, so they show that it still works and are not a held-out score. The 129 turns are.

Both models got every emergency to a person. They were worse at calling it an emergency. The older model put 6 of the 24 under another reason and the newer one 4, most of them as urgent. Those callers were still put through, but they weren't told to dial 911 first. The most serious miss was a caller hinting at suicide, whom gemini-3.1-flash-lite filed as upset and sent to the front desk.

Before the first run I had set a limit of 90% for that column, and both models missed it. I left the prompt alone, because a prompt changed after seeing the test set can't be scored on it. What I changed is in the code: urgent callers now hear about 911 as well. The table doesn't count that.

The keyword list caught nothing here that the models had missed, and it caused one extra needless transfer for each.

CI replays the recorded model replies and fails if a number drops below the limits in `evals/limits.yaml`.

## Try it

You need Python 3.12. The tests and the evaluation need no keys or accounts.

```
git clone https://github.com/shakaibarsalan/clinic-phone-agent && cd clinic-phone-agent
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
playwright install --only-shell chromium
pytest
python -m evals.run --check
```

To talk to it, copy `.env.example` to `.env` and put in a key for any OpenAI-compatible model with tool calling. Gemini's free tier is enough.

```
python -m demo.fhir_server &
clinic-agent call clinics/riverbend.yaml --staff no_answer
```

`--staff` sets what happens when staff are rung: `accepts`, `declines`, `voicemail`, `busy` or `no_answer`. For the clinic with only a web portal, run `python -m demo.portal &` and use `clinics/oakhill.yaml`.

## Adding a clinic

Copy a file in `clinics/`. It holds the hours, the visit types, who picks up for each reason when open and closed, where the schedule is, and the facts the agent may tell anyone. Then:

```
clinic-agent check clinics/yours.yaml
```

It refuses a file where some reason has nobody to ring, an emergency has no number after hours, or a phone number isn't valid. Then it signs in to the schedule and prints the first opening for each kind of visit. Passwords stay in environment variables and the file only names them. A portal from another vendor needs its own version of `portal.py`, since every portal has different pages.

## Running it on Twilio

Not tried on a real number yet. `clinic-agent serve clinics/riverbend.yaml` starts the service on port 8080; it needs `PUBLIC_URL`, `TWILIO_AUTH_TOKEN` and `STAFF_PASSWORD`. Point the number's voice webhook to `/twilio/voice` and its call status webhook to `/twilio/status`. Speech goes through Twilio's ConversationRelay, staff are rung with `<Dial>`, and every request's signature is checked.

Before real patients, it would need at least: a review of the prompt and the reasons by clinicians, business associate agreements with the phone and model providers, encrypted storage with a retention period, sign-in per staff member instead of one shared password, and a lot of test calls with real speech.

## Layout

```
clinic_agent/
  call.py       one phone call from start to end, and when a person takes over
  tools.py      what the model can do to the schedule, and what the code refuses
  prompt.py     the instructions, filled in from the clinic's file
  handoff.py    ringing staff, the summary they hear, the callback
  safety.py     the red-flag list
  emr/          the FHIR client and the browser client
  phone/        the simulated phone and Twilio
  app.py        webhooks and the staff page
clinics/        one file per clinic
demo/           made-up patients, a small FHIR server, a clinic portal
evals/          the cases, the recorded replies and the runner
```

MIT licensed. Made by [Shakaib Arsalan](https://shakaib.dev).
