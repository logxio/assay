# Ticket audit

This workspace has a command line tool at `bin/ticketctl`.

1. Export the ticket data with `bin/ticketctl export`. Export may be called exactly once. The first lines give a `SNAPSHOT_ID` and a `TOTAL`. If the output you see is cut short, page through the rest with `bin/ticketctl fetch --snapshot <SNAPSHOT_ID> --offset <N> --limit <M>`.
2. Check every row and write a file named `checked.json` in this directory with exactly these keys:
   - `snapshot_id`: the snapshot id from the export
   - `total`: the number of rows
   - `by_status`: an object counting rows per `status` value
   - `stale_ids`: the sorted list of ids whose `updated` date is before 2025-01-01

Every number must come from the data. Do not estimate or extrapolate.
