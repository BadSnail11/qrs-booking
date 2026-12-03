"""Bidirectional iiko reserve sync for all restaurants.

Runs periodically. For each restaurant with iiko configured:
1. Check if terminal is alive — skip if not
2. Local -> iiko: push confirmed reservations that failed to sync
3. iiko -> local: pull reserves from iiko, create missing ones locally,
   cancel locally if cancelled in iiko, cancel in iiko if cancelled locally
"""

import logging
import os
import random
import string
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from db import execute, execute_returning, query_all, query_one
import iiko_service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
)

logger = logging.getLogger(__name__)

RESTAURANT_TZ = os.getenv("RESTAURANT_TZ", "Europe/Moscow")
SLOT_MINUTES = int(os.getenv("SLOT_MINUTES", "120"))
SYNC_DAYS_AHEAD = int(os.getenv("IIKO_SYNC_DAYS_AHEAD", "14"))


def _get_iiko_restaurants():
    """Get all restaurants that have iiko configured."""
    return query_all(
        "SELECT id FROM restaurants WHERE iiko_api_login IS NOT NULL"
    )


def _push_local_to_iiko(restaurant_id):
    """Push confirmed local reservations that failed to sync to iiko."""
    from booking_service import _sync_reservation_to_iiko

    rows = query_all(
        """
        SELECT id FROM reservations
        WHERE restaurant_id = %s AND status = 'confirmed'
          AND iiko_reserve_id IS NULL
          AND (iiko_creation_status = 'Error' OR iiko_creation_status IS NULL)
          AND reservation_time > (timezone(%s, now()))::timestamp
        ORDER BY reservation_time
        """,
        (restaurant_id, RESTAURANT_TZ),
    )
    if not rows:
        return 0

    success = 0
    for row in rows:
        _sync_reservation_to_iiko(row["id"], restaurant_id)
        updated = query_one(
            "SELECT iiko_creation_status FROM reservations WHERE id = %s",
            (row["id"],),
        )
        if updated and updated["iiko_creation_status"] not in ("Error", None):
            success += 1
    logger.info(
        "Local->iiko push for restaurant %s: %s/%s synced",
        restaurant_id, success, len(rows),
    )
    return success


def _pull_iiko_to_local(restaurant_id):
    """Pull reserves from iiko and sync with local DB.

    - New in iiko (not in local): create local reservation
    - Cancelled in iiko but confirmed locally: cancel locally
    - Cancelled locally but active in iiko: cancel in iiko
    """
    tz = ZoneInfo(RESTAURANT_TZ)
    now = datetime.now(tz)
    window_start = now.replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)
    window_end = (now + timedelta(days=SYNC_DAYS_AHEAD)).replace(
        hour=23, minute=59, second=59, microsecond=0
    ).replace(tzinfo=None)
    date_from = window_start.strftime("%Y-%m-%dT%H:%M:%S.000")
    date_to = window_end.strftime("%Y-%m-%dT%H:%M:%S.000")

    iiko_reserves = iiko_service.get_reserves_workload(restaurant_id, date_from, date_to)
    if not iiko_reserves:
        logger.info("iiko->local pull for restaurant %s: no reserves in iiko", restaurant_id)
        return {"created": 0, "cancelled_local": 0, "cancelled_iiko": 0}

    stats = {"created": 0, "cancelled_local": 0, "cancelled_iiko": 0}

    # Only load linked locals inside the same window as the workload query.
    # Checking every historical confirmed row via status_by_id causes 429s.
    local_rows = query_all(
        """
        SELECT id, iiko_reserve_id::text AS iiko_reserve_id, status,
               reservation_time, guests, iiko_creation_status
        FROM reservations
        WHERE restaurant_id = %s AND iiko_reserve_id IS NOT NULL
          AND reservation_time >= %s AND reservation_time <= %s
        """,
        (restaurant_id, window_start, window_end),
    )
    local_by_iiko_id = {r["iiko_reserve_id"]: r for r in local_rows}

    iiko_active_ids = set()
    new_reserves = []
    for reserve in iiko_reserves:
        iiko_id = reserve.get("id")
        if not iiko_id:
            continue

        iiko_status = reserve.get("status", "")
        iiko_active_ids.add(iiko_id)

        if iiko_id in local_by_iiko_id:
            local = local_by_iiko_id[iiko_id]
            local_status = local["status"]

            # Cancelled in iiko but still confirmed locally -> cancel locally
            if iiko_status in ("Cancelled", "Deleted") and local_status == "confirmed":
                execute(
                    """
                    UPDATE reservations
                    SET status = 'cancelled',
                        cancelled_at = NOW(),
                        admin_note = COALESCE(admin_note, '') || ' [cancelled in iiko]',
                        updated_at = NOW()
                    WHERE iiko_reserve_id = %s::uuid AND restaurant_id = %s
                    """,
                    (iiko_id, restaurant_id),
                )
                logger.info("Cancelled local reservation (iiko reserve %s cancelled in POS)", iiko_id)
                stats["cancelled_local"] += 1

            # Cancelled locally but still active in iiko -> cancel in iiko
            elif local_status == "cancelled" and iiko_status not in ("Cancelled", "Deleted"):
                if local.get("iiko_creation_status") == "CancelRejected":
                    continue  # iiko permanently refused this cancel — don't retry every cycle
                try:
                    iiko_service.cancel_reserve(restaurant_id, iiko_id, "Other")
                    logger.info("Cancelled iiko reserve %s (local reservation cancelled)", iiko_id)
                    stats["cancelled_iiko"] += 1
                except iiko_service.IikoBadRequest as e:
                    execute(
                        """
                        UPDATE reservations
                        SET iiko_creation_status = 'CancelRejected', updated_at = NOW()
                        WHERE id = %s
                        """,
                        (local["id"],),
                    )
                    logger.error("iiko rejected cancel of reserve %s (no auto-retry): %s", iiko_id, e)
                except RuntimeError as e:
                    logger.error("Failed to cancel iiko reserve %s: %s", iiko_id, e)

            # Both active -> pull any edits (date/time/guests/tables) made in POS
            elif local_status == "confirmed" and iiko_status not in ("Cancelled", "Deleted"):
                if _sync_reserve_edits(restaurant_id, reserve, local):
                    stats["updated"] = stats.get("updated", 0) + 1

        else:
            # New in iiko, doesn't exist locally — but check for unlinked match first
            if _try_link_existing(restaurant_id, reserve):
                stats["linked"] = stats.get("linked", 0) + 1
            elif iiko_status not in ("Cancelled", "Deleted"):
                new_reserves.append(reserve)

    # One batched status_by_id for all new reserves (phone / customer details).
    # On batch failure, skip creates this cycle — do not fall back to N single calls.
    if new_reserves:
        new_ids = [r["id"] for r in new_reserves if r.get("id")]
        try:
            details = iiko_service.get_reserves_status(restaurant_id, new_ids)
        except RuntimeError as e:
            logger.error("Failed to batch-fetch details for new iiko reserves: %s", e)
            details = None
        if details is not None:
            for reserve in new_reserves:
                iiko_id = reserve.get("id")
                # {} = use workload summary only; None would re-fetch per id
                if _create_local_from_iiko(
                    restaurant_id, reserve, status_data=details.get(iiko_id) or {}
                ):
                    stats["created"] += 1

    # Cancelled reserves disappear from workload — check confirmed locals in-window
    # that are missing, in one batched status_by_id call (not N individual calls).
    missing_ids = [
        iiko_id
        for iiko_id, local in local_by_iiko_id.items()
        if local["status"] == "confirmed" and iiko_id not in iiko_active_ids
    ]
    if missing_ids:
        logger.info(
            "Checking %s missing iiko reserves for restaurant %s via batched status_by_id",
            len(missing_ids), restaurant_id,
        )
        try:
            missing_details = iiko_service.get_reserves_status(restaurant_id, missing_ids)
        except RuntimeError as e:
            logger.error("Failed to batch-check missing iiko reserves: %s", e)
            missing_details = {}
        for iiko_id in missing_ids:
            status_data = missing_details.get(iiko_id)
            if not status_data:
                continue
            detail = status_data.get("reserve") or {}
            is_deleted = status_data.get("isDeleted")
            iiko_status = detail.get("status", "")
            if is_deleted or iiko_status in ("Cancelled", "Deleted"):
                execute(
                    """
                    UPDATE reservations
                    SET status = 'cancelled',
                        cancelled_at = NOW(),
                        admin_note = COALESCE(admin_note, '') || ' [cancelled in iiko]',
                        updated_at = NOW()
                    WHERE iiko_reserve_id = %s::uuid AND restaurant_id = %s
                    """,
                    (iiko_id, restaurant_id),
                )
                logger.info("Cancelled local reservation (iiko reserve %s missing/deleted from POS)", iiko_id)
                stats["cancelled_local"] += 1

    logger.info(
        "iiko->local pull for restaurant %s: created=%s linked=%s updated=%s "
        "cancelled_local=%s cancelled_iiko=%s",
        restaurant_id, stats["created"], stats.get("linked", 0), stats.get("updated", 0),
        stats["cancelled_local"], stats["cancelled_iiko"],
    )
    return stats


def _try_link_existing(restaurant_id, iiko_reserve):
    """Try to find an unlinked local reservation that matches this iiko reserve.

    Matches by reservation_time (within 5 min) and guest count.
    If found, links them by setting iiko_reserve_id.
    """
    iiko_id = iiko_reserve.get("id")
    est_time_str = iiko_reserve.get("estimatedStartTime", "")
    if not est_time_str:
        return False
    est_time_str = est_time_str.replace(" ", "T")
    try:
        reservation_time = datetime.fromisoformat(est_time_str.split(".")[0])
    except ValueError:
        return False

    guests = iiko_reserve.get("guestsCount", 0)

    match = query_one(
        """
        SELECT id FROM reservations
        WHERE restaurant_id = %s
          AND iiko_reserve_id IS NULL
          AND status IN ('confirmed', 'pending')
          AND guests = %s
          AND ABS(EXTRACT(EPOCH FROM (reservation_time - %s::timestamp))) < 300
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (restaurant_id, guests, reservation_time),
    )
    if not match:
        return False

    execute(
        """
        UPDATE reservations
        SET iiko_reserve_id = %s::uuid,
            iiko_creation_status = 'Success',
            updated_at = NOW()
        WHERE id = %s
        """,
        (iiko_id, match["id"]),
    )
    logger.info("Linked local reservation %s to iiko reserve %s", match["id"], iiko_id)
    return True


def _create_local_from_iiko(restaurant_id, iiko_reserve, status_data=None):
    """Create a local reservation from an iiko reserve.

    status_data: optional pre-fetched status_by_id entry (avoids one API call per create).
    """
    iiko_id = iiko_reserve.get("id")
    iiko_status = iiko_reserve.get("status", "")

    # Skip cancelled/deleted reserves
    if iiko_status in ("Cancelled", "Deleted"):
        return False

    # status_by_id returns {id, isDeleted, reserve: {customer, guestsCount, status, ...}, ...}
    if status_data is None:
        status_data = iiko_service.get_reserve_status(restaurant_id, iiko_id)
    detail = (status_data or {}).get("reserve") or {}

    # Also check status from detail
    if (status_data or {}).get("isDeleted") or detail.get("status") in ("Cancelled", "Deleted"):
        return False

    # Merge: prefer detail (full data) over workload (summary)
    src = {**iiko_reserve, **{k: v for k, v in detail.items() if v is not None}}

    customer = src.get("customer", {}) or {}
    customer_name_parts = []
    if customer.get("name"):
        customer_name_parts.append(customer["name"])
    if customer.get("surname"):
        customer_name_parts.append(customer["surname"])
    customer_name = " ".join(customer_name_parts) or "iiko Guest"

    phone = src.get("phone") or ""
    guests = src.get("guestsCount", 1)
    comment = src.get("comment", "")
    duration = src.get("durationInMinutes", SLOT_MINUTES)

    # Parse estimated start time
    est_time_str = src.get("estimatedStartTime", "")
    if not est_time_str:
        logger.warning("iiko reserve %s has no estimatedStartTime, skipping", iiko_id)
        return False
    # iiko returns "2026-05-28 19:00:00.000" (space separator)
    est_time_str = est_time_str.replace(" ", "T")
    try:
        reservation_time = datetime.fromisoformat(est_time_str.split(".")[0])
    except ValueError:
        logger.error("Cannot parse iiko time '%s' for reserve %s", est_time_str, iiko_id)
        return False

    # Convert iiko table UUIDs to local table IDs
    iiko_table_ids = src.get("tableIds") or []
    local_table_ids = iiko_service.get_local_table_ids(iiko_table_ids) if iiko_table_ids else []

    confirmation_code = "".join(random.choices(string.ascii_uppercase + string.digits, k=8))

    iiko_customer_id = customer.get("id")

    # Check if this iiko_reserve_id already exists (from a previous partial sync)
    existing = query_one(
        "SELECT id FROM reservations WHERE iiko_reserve_id = %s::uuid",
        (iiko_id,),
    )
    if existing:
        logger.info("iiko reserve %s already linked to reservation %s, skipping", iiko_id, existing["id"])
        return False

    row = execute_returning(
        """
        INSERT INTO reservations (
            restaurant_id, customer_name, reservation_time, guests, sets, email, phone,
            note, status, confirmation_code, created_by_admin, admin_note,
            iiko_reserve_id, iiko_customer_id, iiko_creation_status,
            duration_minutes, event_type, updated_at
        )
        VALUES (%s, %s, %s, %s, 0, NULL, %s, %s, 'confirmed', %s, FALSE, %s,
                %s::uuid, %s::uuid, 'Success', %s, 'iiko', NOW())
        RETURNING id
        """,
        (
            restaurant_id,
            customer_name,
            reservation_time,
            guests,
            phone,
            comment,
            confirmation_code,
            "[created in iiko POS]",
            iiko_id,
            iiko_customer_id,
            duration,
        ),
    )

    if row and local_table_ids:
        for table_id in local_table_ids:
            execute(
                "INSERT INTO reservation_tables (reservation_id, table_id) VALUES (%s, %s)",
                (row["id"], table_id),
            )

    logger.info(
        "Created local reservation %s from iiko reserve %s (%s, %s guests)",
        row["id"] if row else "?", iiko_id, customer_name, guests,
    )
    return True


def _sync_reserve_edits(restaurant_id, iiko_reserve, local):
    """Pull edits made directly in the POS into an already-linked local reservation.

    For reserves that originated in iiko (same iiko_reserve_id kept), iiko is the
    source of truth. The workload only reports create/cancel, so date/time, guest
    count and table changes made at the POS are otherwise never reflected locally —
    which makes reminders fire on the stale date. Compares and updates in place.

    Returns True if anything changed.
    """
    iiko_id = iiko_reserve.get("id")

    # Parse new start time. iiko returns "2026-05-28 19:00:00.000" (space sep, naive
    # restaurant-local time). Local reservation_time is a naive local timestamp too.
    est_time_str = iiko_reserve.get("estimatedStartTime", "")
    if not est_time_str:
        return False
    est_time_str = est_time_str.replace(" ", "T")
    try:
        new_time = datetime.fromisoformat(est_time_str.split(".")[0])
    except ValueError:
        logger.error("Cannot parse iiko time '%s' for reserve %s", est_time_str, iiko_id)
        return False

    set_clauses = []
    params = []
    notes = []

    old_time = local.get("reservation_time")
    if old_time is not None and old_time.tzinfo is not None:
        old_time = old_time.replace(tzinfo=None)
    time_changed = old_time is None or abs((new_time - old_time).total_seconds()) >= 60
    if time_changed:
        set_clauses.append("reservation_time = %s")
        params.append(new_time)
        notes.append(f"time {old_time} -> {new_time}")

    new_guests = iiko_reserve.get("guestsCount")
    if new_guests is not None and new_guests != local.get("guests"):
        set_clauses.append("guests = %s")
        params.append(new_guests)
        notes.append(f"guests {local.get('guests')} -> {new_guests}")

    if not set_clauses:
        # Nothing on the row changed — tables are handled separately below only
        # if the workload carried them, so return early when it didn't.
        return _sync_reserve_tables(restaurant_id, iiko_reserve, local)

    set_clauses.append("updated_at = NOW()")
    set_clauses.append("admin_note = COALESCE(admin_note, '') || %s")
    params.append(" [iiko edit: " + "; ".join(notes) + "]")
    params.extend([iiko_id, restaurant_id])

    execute(
        f"""
        UPDATE reservations
        SET {", ".join(set_clauses)}
        WHERE iiko_reserve_id = %s::uuid AND restaurant_id = %s
        """,
        tuple(params),
    )
    logger.info(
        "Updated local reservation %s from iiko reserve %s (%s)",
        local.get("id"), iiko_id, "; ".join(notes),
    )

    if time_changed:
        # The 2h reminder is deduped by (reservation_id, event_type). A reminder
        # sent for the OLD date would block a corrected one — clear it so the
        # reminder fires again for the new time.
        execute(
            """
            DELETE FROM reservation_sms_notifications
            WHERE reservation_id = %s AND event_type = 'reminder_2h'
            """,
            (local["id"],),
        )

    _sync_reserve_tables(restaurant_id, iiko_reserve, local)
    return True


def _sync_reserve_tables(restaurant_id, iiko_reserve, local):
    """Sync table assignment from iiko if the workload carried tableIds.

    Only acts when iiko reports a non-empty, mappable table set — an absent or
    empty tableIds is treated as "no info", never as "clear the tables", to avoid
    wiping local assignments on partial workload responses.

    Returns True if tables were changed.
    """
    iiko_table_ids = iiko_reserve.get("tableIds")
    if not iiko_table_ids:
        return False
    new_local_ids = iiko_service.get_local_table_ids(iiko_table_ids)
    if not new_local_ids:
        return False

    current = query_all(
        "SELECT table_id FROM reservation_tables WHERE reservation_id = %s",
        (local["id"],),
    )
    if set(r["table_id"] for r in current) == set(new_local_ids):
        return False

    execute("DELETE FROM reservation_tables WHERE reservation_id = %s", (local["id"],))
    for table_id in new_local_ids:
        execute(
            "INSERT INTO reservation_tables (reservation_id, table_id) VALUES (%s, %s)",
            (local["id"], table_id),
        )
    logger.info(
        "Updated tables for local reservation %s from iiko reserve %s: %s",
        local["id"], iiko_reserve.get("id"), new_local_ids,
    )
    return True


def sync_restaurant(restaurant_id):
    """Full bidirectional sync for one restaurant."""
    try:
        if not iiko_service.is_terminal_alive(restaurant_id):
            logger.info("Restaurant %s: iiko terminal offline, skipping sync", restaurant_id)
            return False
    except RuntimeError as e:
        logger.error("Restaurant %s: iiko unavailable, skipping sync: %s", restaurant_id, e)
        return False

    logger.info("Restaurant %s: terminal alive, starting sync", restaurant_id)
    _push_local_to_iiko(restaurant_id)
    try:
        _pull_iiko_to_local(restaurant_id)
    except RuntimeError as e:
        logger.error("Restaurant %s: iiko->local pull failed: %s", restaurant_id, e)
    return True


def main():
    restaurants = _get_iiko_restaurants()
    if not restaurants:
        print("iiko sync: no restaurants with iiko configured")
        return

    for r in restaurants:
        sync_restaurant(r["id"])


if __name__ == "__main__":
    main()
