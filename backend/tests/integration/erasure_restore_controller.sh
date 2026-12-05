#!/usr/bin/env bash
set -euo pipefail
umask 077

scratch=/scratch
source_url="postgresql://postgres@db/postgres"
restore_url="postgresql://postgres@restore-db/postgres"

wait_for_file() {
    local marker="$1"; local deadline=$((SECONDS + 300))
    until [[ -f "$scratch/$marker" ]]; do
        if (( SECONDS >= deadline )); then
            echo "Timed out waiting for recovery test marker: $marker" >&2
            return 1
        fi
        sleep 0.25
    done
}

wait_for_file seeded
pg_dump --format=custom --no-owner --file="$scratch/postgres.dump" "$source_url"
sha256sum "$scratch/postgres.dump" > "$scratch/postgres.dump.sha256"
touch "$scratch/snapshot_ready"

wait_for_file source_erasure_done
receipt_id="$(cat "$scratch/receipt_id")"
if [[ ! "$receipt_id" =~ ^[0-9a-fA-F-]{36}$ ]]; then
    echo "Refusing invalid synthetic receipt identifier" >&2
    exit 1
fi

IFS=$'\t' read -r found_id user_id tenant_id deleted_at status store_counts < <(
    psql "$source_url" -X -qAt -F $'\t' -v receipt_id="$receipt_id" -f - <<'SQL'
SELECT id::text,user_id::text,tenant_id,deleted_at::text,status,store_counts::text
FROM public.memory_deletion_receipts WHERE id = :'receipt_id'::uuid;
SQL
)
if [[ "$found_id" != "$receipt_id" || "$user_id" != "81818181-3333-4333-8333-333333333333" || "$tenant_id" != "*" || "$status" != "completed" || -z "$store_counts" ]]; then
    echo "Persisted erasure receipt did not match the synthetic acceptance contract" >&2
    exit 1
fi

sha256sum -c "$scratch/postgres.dump.sha256"
pg_restore --single-transaction --no-owner --dbname="$restore_url" "$scratch/postgres.dump"
psql "$restore_url" -X -v ON_ERROR_STOP=1 -v receipt_id="$found_id" \
    -v user_id="$user_id" -v tenant_id="$tenant_id" -v deleted_at="$deleted_at" \
    -v status="$status" -v store_counts="$store_counts" -f - <<'SQL'
INSERT INTO public.memory_deletion_receipts
  (id,user_id,tenant_id,deleted_at,status,store_counts)
VALUES (:'receipt_id'::uuid,:'user_id'::uuid,:'tenant_id',:'deleted_at'::timestamptz,:'status',:'store_counts'::jsonb);
SQL

# Why here: the fence migration needs memory_deletion_receipts (it exists only
# after pg_restore) and PostgREST must reload its schema cache after it, so it
# is applied between the receipt import and the NOTIFY. The source DB never
# gets it: the fence belongs to the restore target only.
psql "$restore_url" -X -v ON_ERROR_STOP=1 -f /fixture/restore_serving_fence.sql
psql "$restore_url" -X -v ON_ERROR_STOP=1 -f /fixture/restore_replay_marker_integrity.sql
psql "$restore_url" -X -v ON_ERROR_STOP=1 -f /fixture/restore_fence_inventory_guard.sql
psql "$restore_url" -X -v ON_ERROR_STOP=1 -f /fixture/restore_replay_marker_fence_epoch.sql
psql "$restore_url" -X -v ON_ERROR_STOP=1 -c "NOTIFY pgrst, 'reload schema'"
copied_count="$(psql "$restore_url" -X -qAt -v receipt_id="$found_id" -f - <<'SQL'
SELECT count(*) FROM public.memory_deletion_receipts
WHERE id = :'receipt_id'::uuid AND status = 'completed';
SQL
)"
if [[ "$copied_count" != "1" ]]; then
    echo "Restored target does not contain the copied completed receipt" >&2
    exit 1
fi
touch "$scratch/restored_receipt_ready"

wait_for_file replay_done
