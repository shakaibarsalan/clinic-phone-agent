"""A small in-memory FHIR R4 server: enough for scheduling, nothing more.

It exists so tests and the evaluation run offline. It supports the searches
the agent uses, reads, and transactions with version checks (ifMatch). The same
contract tests also run against a real HAPI FHIR server in CI, which is what
keeps this one honest.

    python -m demo.fhir_server        # http://localhost:8090/fhir
"""

from __future__ import annotations

import asyncio
import copy
import itertools
from datetime import date, datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from demo.data import DemoData


class Conflict(Exception):
    pass


class Memory:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self._ids = itertools.count(1001)

    def put(self, resource: dict[str, Any], if_match: str | None = None) -> dict[str, Any]:
        key = (resource["resourceType"], resource["id"])
        current = self.rows.get(key)
        version = int(current["meta"]["versionId"]) if current else 0
        if if_match is not None and if_match != f'W/"{version}"':
            raise Conflict(f"{key[0]}/{key[1]} is at version {version}")
        stored = copy.deepcopy(resource)
        stored["meta"] = {"versionId": str(version + 1)}
        self.rows[key] = stored
        return stored

    def transaction(self, bundle: dict[str, Any]) -> list[dict[str, Any]]:
        """All or nothing."""
        before = dict(self.rows)
        out = []
        try:
            for entry in bundle["entry"]:
                resource, req = copy.deepcopy(entry["resource"]), entry["request"]
                if req["method"] == "POST":
                    resource["id"] = str(next(self._ids))
                stored = self.put(resource, req.get("ifMatch"))
                ref = f"{stored['resourceType']}/{stored['id']}/_history/{stored['meta']['versionId']}"
                out.append({"response": {"status": "201 Created" if req["method"] == "POST" else "200 OK", "location": ref}})
        except Conflict:
            self.rows = before
            raise
        return out


def _codes(resource: dict[str, Any]) -> set[str]:
    return {f"{c['system']}|{c['code']}" for t in resource.get("serviceType", []) for c in t["coding"]}


def _in_range(value: str, conditions: list[str]) -> bool:
    at = datetime.fromisoformat(value)
    for cond in conditions:
        op, bound = cond[:2], datetime.fromisoformat(cond[2:])
        if op == "ge" and not at >= bound or op == "lt" and not at < bound:
            return False
    return True


def create_fhir_server(data: DemoData | None = None) -> FastAPI:
    app = FastAPI()
    app.state.memory = Memory()
    # Test knobs: seconds to wait, an HTTP status to fail with, accept writes but lose them.
    app.state.faults = {"delay": 0.0, "status": None, "lose_writes": False}
    if data:
        app.state.memory.transaction(data.fhir_bundle())

    @app.middleware("http")
    async def faults(request: Request, call_next):
        f = app.state.faults
        if f["delay"]:
            await asyncio.sleep(f["delay"])
        if f["status"]:
            return JSONResponse({"resourceType": "OperationOutcome"}, status_code=f["status"])
        return await call_next(request)

    def bundle(rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {"resourceType": "Bundle", "type": "searchset", "total": len(rows), "entry": [{"resource": r} for r in rows]}

    @app.get("/fhir/{kind}")
    async def search(kind: str, request: Request):
        q = request.query_params
        rows = [r for (k, _), r in app.state.memory.rows.items() if k == kind]
        if kind == "Patient" and "birthdate" in q:
            rows = [r for r in rows if date.fromisoformat(r["birthDate"]) == date.fromisoformat(q["birthdate"])]
        if "status" in q:
            rows = [r for r in rows if r["status"] in q["status"].split(",")]
        if "service-type" in q:
            rows = [r for r in rows if q["service-type"] in _codes(r)]
        if "start" in q:
            rows = [r for r in rows if _in_range(r["start"], q.getlist("start"))]
        if "date" in q:
            rows = [r for r in rows if _in_range(r["start"], q.getlist("date"))]
        if "patient" in q:
            rows = [r for r in rows if any(p["actor"]["reference"] == q["patient"] for p in r["participant"])]
        if q.get("_sort") in ("start", "date"):
            rows.sort(key=lambda r: datetime.fromisoformat(r["start"]))
        return bundle(rows[: int(q.get("_count", 100))])

    @app.get("/fhir/{kind}/{rid}")
    async def read(kind: str, rid: str):
        row = app.state.memory.rows.get((kind, rid))
        return row if row else JSONResponse({"resourceType": "OperationOutcome"}, status_code=404)

    @app.post("/fhir")
    async def transaction(request: Request):
        body = await request.json()
        if app.state.faults["lose_writes"]:
            return {"resourceType": "Bundle", "type": "transaction-response", "entry": [
                {"response": {"status": "201 Created", "location": f"{e['resource']['resourceType']}/{e['resource'].get('id', '9')}/_history/1"}}
                for e in body["entry"]]}
        try:
            entries = app.state.memory.transaction(body)
        except Conflict as exc:
            return JSONResponse({"resourceType": "OperationOutcome", "issue": [{"diagnostics": str(exc)}]}, status_code=409)
        return {"resourceType": "Bundle", "type": "transaction-response", "entry": entries}

    return app
