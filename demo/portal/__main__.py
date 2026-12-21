import argparse
from datetime import date
from zoneinfo import ZoneInfo

import uvicorn

from demo.data import DemoData
from demo.portal.app import create_portal

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Clinic web portal with synthetic data and no API.")
    ap.add_argument("--port", type=int, default=8091)
    ap.add_argument("--timezone", default="America/Denver")
    args = ap.parse_args()
    uvicorn.run(create_portal(DemoData(date.today(), ZoneInfo(args.timezone))), port=args.port)
