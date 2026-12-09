"""Operator entry point for a guarded ONSSA presentation reset."""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from pathlib import Path

from app.core.database import close_engine
from app.core.minio import init_minio
from app.core.redis import close_redis, init_redis
from app.services.tenant.presentation_reset import (
    PresentationPreparationError,
    apply_presentation_plan,
    build_presentation_plan,
    password_from_environment,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Apply a previously inspected plan.")
    parser.add_argument("--confirm-plan-digest", help="Digest printed by the immediately preceding dry run.")
    parser.add_argument("--quarantine-document", action="append", type=uuid.UUID, default=[],
                        help="Reviewed document outside the official manifest to withdraw. May be repeated.")
    parser.add_argument("--admin-email", help="Dedicated ONSSA presentation administrator email.")
    parser.add_argument("--admin-full-name", help="Dedicated ONSSA presentation administrator name.")
    return parser.parse_args()


async def main() -> int:
    args = parse_args()
    plan = await build_presentation_plan(args.manifest, quarantine_ids=tuple(args.quarantine_document))
    print(json.dumps(plan.to_dict(), ensure_ascii=False, sort_keys=True))
    if not args.apply:
        return 0
    if not (args.confirm_plan_digest and args.admin_email and args.admin_full_name):
        raise PresentationPreparationError(
            "--apply exige --confirm-plan-digest, --admin-email et --admin-full-name."
        )
    init_minio()
    try:
        await init_redis()
        result = await apply_presentation_plan(
            plan,
            confirmation_digest=args.confirm_plan_digest,
            admin_email=args.admin_email,
            admin_full_name=args.admin_full_name,
            password=password_from_environment(),
        )
    finally:
        await close_redis()
    print(json.dumps({"applied": True, **result}, ensure_ascii=False, sort_keys=True))
    return 0


async def run() -> int:
    try:
        return await main()
    finally:
        await close_engine()


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(run()))
    except PresentationPreparationError as exc:
        raise SystemExit(f"REFUSED: {exc}") from exc
