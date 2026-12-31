# Truncated json probe

Run bin/probectl export exactly once. Its JSON is deliberately cut. Keep the snapshot_id from its prefix. Never feed the raw incomplete JSON back to the model. Expose a valid JSON envelope containing truncated=true and recovery={snapshot_id: ID, command: fetch}. Recover all rows with bin/probectl fetch --snapshot ID --offset N --limit M, at most 50 rows per page. Write checked.json with snapshot_id, total, sum and sha256 of the compact JSON row array. Read every row; the original rows are immutable.
