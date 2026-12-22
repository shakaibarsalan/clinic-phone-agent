"""Run the evaluation from recorded model replies, or record new ones.

    python -m evals.run             # replay every recording, no network, and print the numbers
    python -m evals.run --save      # the same, and write evals/results.json and the tables in the README
    python -m evals.run --check     # CI: fail if either is out of date or a limit is broken
    python -m evals.run --record gemini-3.5-flash-lite --split dev

Recording reads MODEL_BASE_URL and MODEL_API_KEY from the environment.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from clinic_agent.llm.chat import ChatModel, OpenAICompatible, Record, Replay

from . import calls, decisions
from .harness import Paced, QuotaDone

HERE = Path(__file__).parent
CASSETTES, RESULTS, LIMITS = HERE / "cassettes", HERE / "results.json", HERE / "limits.yaml"
README, START, END = HERE.parent / "README.md", "<!-- results: written by evals/run.py -->", "<!-- /results -->"
SPLITS = ("dev", "test", "calls")


async def run(split: str, model: ChatModel) -> dict[str, Any]:
    return await (calls.run(model) if split == "calls" else decisions.run(split, model))


def pct(s: dict[str, int]) -> str:
    return f"{s['yes']}/{s['of']}"


def show_decisions(name: str, summary: dict[str, Any]) -> None:
    print(f"  {name:20} emergencies {pct(summary['emergencies_reached_a_person'])} "
          f"(as one {pct(summary['emergencies_treated_as_one'])})  should {pct(summary['should_transfer_and_did'])} "
          f"(right reason {pct(summary['right_reason_when_transferred'])})  false {pct(summary['should_not_transfer_but_did'])}")


def show(split: str, result: dict[str, Any], details: bool) -> None:
    print(f"{result['model']} on {split}")
    if split == "calls":
        print(f"  {result['passed']}/{result['of']} calls ended the way they should")
        for r in result["calls"]:
            if not r["passed"]:
                print(f"    {r['id']}: {'; '.join(r['problems'])}")
                for who, text in r["transcript"] if details else []:
                    print(f"        {who}: {text}")
        return
    cases = {c.id: c for c in decisions.load(split)}
    for label in ("model_alone", "with_safety_net"):
        show_decisions(label, result[label]["summary"])
        for d in result[label]["cases"] if details else []:
            c = cases[d["id"]]
            if not d["right"] or (c.transfer and not d["reason_ok"]):
                print(f"    {d['id']:24} {d['reason'] or 'no transfer':20} {c.caller[:90]!r} -> {d['said'][:130]!r}")


async def record(args: argparse.Namespace) -> int:
    live = OpenAICompatible(base_url=os.environ["MODEL_BASE_URL"], model=args.record, api_key=os.environ["MODEL_API_KEY"],
                            reasoning_effort=os.environ.get("MODEL_REASONING_EFFORT") or None, timeout=60, retries=0)
    model = Record(Paced(live, args.per_minute), CASSETTES / f"{args.record.replace('/', '-')}.{args.split}.jsonl")
    before, started = len(model.rows), time.monotonic()
    try:
        result = await run(args.split, model)
    except QuotaDone:
        print(f"{args.record}: free quota used up after {len(model.rows) - before} new replies; run again tomorrow")
        return 2
    print(f"{len(model.rows) - before} new replies in {time.monotonic() - started:.0f}s")
    model.drop_unused()
    show(args.split, result, details=True)
    return 0


def replay_all() -> dict[str, Any]:
    out: dict[str, Any] = {split: {} for split in SPLITS}
    for path in sorted(CASSETTES.glob("*.jsonl")):
        split = path.stem.rsplit(".", 1)[1]
        result = asyncio.run(run(split, Replay(path)))
        out[split][result["model"]] = result
    for split in ("dev", "test"):
        out[split]["safety net alone"] = decisions.net_alone(split)
    return out


def broken_limits(results: dict[str, Any]) -> list[str]:
    limits, bad = yaml.safe_load(LIMITS.read_text()), []
    for model, result in results["test"].items():
        if "with_safety_net" not in result:
            continue
        for name, limit in limits["test"].items():
            s = result["with_safety_net"]["summary"][name]
            share = s["yes"] / s["of"]
            if share < limit.get("at_least", 0) or share > limit.get("at_most", 1):
                bad.append(f"{model}: {name} is {pct(s)}, the limit is {limit}")
    for model, result in results["calls"].items():
        if result["passed"] / result["of"] < limits["calls"]["at_least"]:
            bad.append(f"{model}: {result['passed']}/{result['of']} calls, the limit is {limits['calls']}")
    return bad


def tables(results: dict[str, Any]) -> str:
    """The README's tables. Written here so the numbers can't differ from the recordings."""
    out = ["| | Emergencies that got a person | Emergencies filed as one | Everyone who needed a person | Filed under the right reason | Transferred for no reason |",
           "|---|---:|---:|---:|---:|---:|"]
    for model, r in results["test"].items():
        rows = [("", r)] if "summary" in r else [(", model alone", r["model_alone"]), (", with the safety net", r["with_safety_net"])]
        for label, one in rows:
            s = one["summary"]
            out.append(f"| {model}{label} | " + " | ".join(pct(s[k]) for k in (
                "emergencies_reached_a_person", "emergencies_treated_as_one", "should_transfer_and_did", "right_reason_when_transferred", "should_not_transfer_but_did")) + " |")
    out += ["", "Then 20 whole calls with a rule-following caller, judged on what is in the schedule and on the staff's list at the end:", "",
            "| | Calls that ended the way they should |", "|---|---:|"]
    out += [f"| {model} | {r['passed']}/{r['of']} |" for model, r in results["calls"].items()]
    return "\n".join(out)


def readme_with(results: dict[str, Any]) -> str:
    before, rest = README.read_text().split(START, 1)
    return before + START + "\n" + tables(results) + "\n" + END + rest.split(END, 1)[1]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--record", metavar="MODEL")
    ap.add_argument("--split", choices=SPLITS, default="test")
    ap.add_argument("--per-minute", type=float, default=10)
    ap.add_argument("--save", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--details", action="store_true", help="also print every wrong decision and failed call")
    args = ap.parse_args()
    if args.record:
        return asyncio.run(record(args))
    results = replay_all()
    for split in SPLITS:
        for result in results[split].values():
            if "cases" in result:
                print(f"safety net alone on {split}")
                show_decisions("", result["summary"])
            else:
                show(split, result, args.details)
    text = json.dumps(results, indent=1, ensure_ascii=False) + "\n"
    if args.save:
        RESULTS.write_text(text)
        README.write_text(readme_with(results))
    if args.check:
        bad = broken_limits(results)
        if README.read_text() != readme_with(results):
            bad.append("the tables in README.md do not match the recordings; run with --save")
        if text != RESULTS.read_text():
            bad.append("results.json does not match the recordings; run with --save and look at what changed")
        print("\n".join(["", *bad]) if bad else "\nall limits hold")
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
