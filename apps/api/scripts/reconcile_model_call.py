"""列出待核账请求，或按核账凭证确认一笔费用。"""
import argparse
import asyncio
from decimal import Decimal

from sqlalchemy import text

from jobcopilot_api.infra.db import get_sessionmaker, reset_engine
from jobcopilot_api.services.model_billing import reconcile


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--call-id", type=int)
    parser.add_argument("--cost", type=Decimal, help="核实后的金额，单位元。确认未消费时填写 0")
    parser.add_argument("--reference", help="对账凭证编号")
    args = parser.parse_args()
    try:
        if any(value is not None for value in vars(args).values()):
            if not args.call_id or args.cost is None or not args.reference:
                parser.error("确认费用需要同时提供 --call-id、--cost 和 --reference")
            await reconcile(args.call_id, args.cost, args.reference)
        async with get_sessionmaker()() as db:
            sql = """SELECT id,user_id,model,created_at,trace_id,metadata->>'provider_id' AS provider_id,
                reserved_cny,cost_cny,billing_status FROM llm_calls """
            if args.call_id:
                sql += "WHERE id=:id"
            else:
                sql += "WHERE billing_status IN ('review','pending') ORDER BY id"
            rows = await db.execute(text(sql), {"id": args.call_id} if args.call_id else {})
            for row in rows.mappings():
                print(dict(row))
    finally:
        await reset_engine()


if __name__ == "__main__":
    asyncio.run(main())
