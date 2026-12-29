"""Atomic reference isolation, including pre-ID profile records."""

from __future__ import annotations

import time

from .gallery_pools import check_insert_capacity


def canonical(store, ids):
    unique = {}
    for ref in ids:
        entry = store.get_sticker(ref) or store.get_sticker_by_sha256(ref)
        unique[entry.sticker_id if entry else ref] = None
    return list(unique)


def update_profile(service, key, profile, *, restore=True):
    store = service.store
    with store.pending_transaction() as db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        old = store.get_character(key)
        before = canonical(store, old.references) if old else []
        if profile:
            profile.references = canonical(store, profile.references)
            for sid in profile.references:
                service.resolve_reference_path(sid)
            store.upsert_character(profile)
        elif not store.delete_character(key):
            return False
        owners = {}
        for other in store.list_characters():
            if other.isolate_references:
                for sid in canonical(store, other.references):
                    owners.setdefault(sid, other.key)
        for sid in dict.fromkeys(before + (profile.references if profile else [])):
            entry = store.get_sticker(sid)
            if not entry or entry.scope_mode not in {"public", "reference"}:
                continue
            if sid in owners:
                db.execute("INSERT OR IGNORE INTO isolated_references VALUES (?,?,?)", (sid, entry.scope_mode, entry.character))
                entry.scope_mode = "reference"
                if not entry.character or entry.character == key:
                    entry.character = owners[sid]
            else:
                saved = db.execute("SELECT previous_scope,previous_character FROM isolated_references WHERE sticker_id=?", (sid,)).fetchone()
                # Legacy references have no reliable record of previous visibility.
                if not saved:
                    continue
                db.execute("DELETE FROM isolated_references WHERE sticker_id=?", (sid,))
                if not restore or entry.scope_mode != "reference":
                    continue
                entry.scope_mode, entry.character = saved
                check_insert_capacity(db, entry, service._cfg(), previous="reference")
            entry.updated_at = time.time()
            store.upsert_sticker(entry)
        return True
