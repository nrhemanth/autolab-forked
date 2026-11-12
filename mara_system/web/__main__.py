"""uv run python -m mara_system.web  [--host 127.0.0.1] [--port 8001]"""

import argparse

import uvicorn

parser = argparse.ArgumentParser(description="Mara manual web app (PL gantry, OT-2, Dobot)")
parser.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to allow other machines on the lab network")
parser.add_argument("--port", type=int, default=8001)
args = parser.parse_args()

print(f"Mara manual web app: http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}")
uvicorn.run("mara_system.web.server:app", host=args.host, port=args.port)
