#!/usr/bin/env python
"""Make approved playbooks searchable again after the move to Postgres.

Playbooks live as files in data/skills/{org_id}/; their search entries used to
live in ChromaDB. Migration 0006 starts with an empty search table, so run
this once after upgrading. It is safe to run again at any time.

    python -m scripts.reindex_skills            # dry run, lists the playbooks
    python -m scripts.reindex_skills --apply    # writes the search entries
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import SKILLS_DIR
from app.skill_store import embed_approved_skill, list_skills


def reindex(apply: bool) -> int:
    total = 0
    for org_id in sorted(os.listdir(SKILLS_DIR)):
        if not os.path.isdir(os.path.join(SKILLS_DIR, org_id)):
            continue
        for skill in list_skills(org_id=org_id, only_approved=True):
            if apply:
                embed_approved_skill(org_id, skill["id"])
            print(f"{org_id}: {'indexed' if apply else 'would index'} {skill['title']}")
            total += 1
    return total


def main():
    parser = argparse.ArgumentParser(description="Rebuild search entries for approved playbooks")
    parser.add_argument("--apply", action="store_true", help="Write changes (default: dry run)")
    args = parser.parse_args()

    total = reindex(apply=args.apply)
    print(f"\n{total} approved playbook(s).")
    if not args.apply and total:
        print("Dry run only. Re-run with --apply to write.")


if __name__ == "__main__":
    main()
