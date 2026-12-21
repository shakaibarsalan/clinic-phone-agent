import argparse
from datetime import date
from zoneinfo import ZoneInfo

import uvicorn

from demo.data import DemoData
from demo.fhir_server.app import create_fhir_server

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="In-memory FHIR server with synthetic data.")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--timezone", default="America/Chicago")
    args = ap.parse_args()
    uvicorn.run(create_fhir_server(DemoData(date.today(), ZoneInfo(args.timezone))), port=args.port)
