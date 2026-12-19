# First-grab policy (QUAL-01)

`[General] freeze_downloaded = 1` is the startup default. Set it to `0` while Medusa is stopped to restore legacy profile upgrades. No quality masks or episode records are migrated.

- Among eligible results, prefer 720p, then 1080p, then other allowed qualities. Keep both resolutions enabled on the series. Within a tier the usual scoring still applies. Medusa does not wait for future releases.
- Pending snatches reserve the episode. They can still import into an empty library slot. Once a file exists, neither history, PROPER, a forced search nor a changed profile authorizes an automatic replacement. Mixed packs that would replace an episode are skipped. Only missing wanted episodes can trigger group fallback.
- A blocked import is postponed, not marked as a bad download. Review and remove the redundant staging copy or deliberately import it. This does not cancel existing client downloads or repair stale snatch records.

## One-off replacement

Stage only the approved file in a dedicated directory. In Medusa container paths, submit `POST /api/v2/postprocess` with JSON such as:

```json
{"proc_dir":"/stage/approved-only","resource":"Show.S01E01.1080p.mkv","proc_type":"manual","process_method":"copy","is_priority":true,"force":true,"delete_on":false}
```

`is_priority` authorizes replacement for **this job**, not the series. Never point a priority job at a shared inbox. `force` alone only bypasses processing history. The existing MCP `force_replace` sends `force` alone, so agents must use the API for this override. Archived episodes and normal file safety checks still apply. Verify the resulting file and episode status after queue completion; admission is not proof of installation.
