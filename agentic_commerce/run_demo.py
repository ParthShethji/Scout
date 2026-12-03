import argparse
import asyncio
from pathlib import Path
from commerce.factory import build
from commerce.models import Request


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=["live", "smoke"], default="live")
    p.add_argument("--query", default="I want to buy a white refurbished iPhone 17 under INR 60000 in India")
    args = p.parse_args()
    root = Path(__file__).resolve().parent
    agent = build(root, mode=args.mode)
    try:
        outcome = await agent.run(Request(query=args.query))
        text = outcome.model_dump_json(indent=2)
        (root / "outputs").mkdir(exist_ok=True)
        (root / "outputs" / f"v4_{args.mode}_demo.json").write_text(text)
        print(text)
    finally:
        agent.graph.close()


if __name__ == "__main__": asyncio.run(main())
