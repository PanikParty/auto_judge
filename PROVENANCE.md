# Import provenance

Imported on 2026-12-09 as the baseline for this repository.

Source folder on the original host (`g9`): `/tmp/auto_judge/`

Files in that folder:

- `judgebot.zip` — 46,593 bytes
  SHA-256: `eb11acf0d3084838b1623fea9621290bafcb105a3252550a4ad762cab19a824d`
- `DESIGN.md` — 7,671 bytes
  SHA-256: `bc546fb528b513a92921584515cefb281e8d4975d35ecbe50ebd05fd86351062`

The archive passed ZIP integrity verification. The repository's `DESIGN.md` is
byte-identical to the standalone source file and to the copy inside the archive.
The archive was extracted at the repository root, so the Python package remains
`judgebot` under `src/judgebot/`.

At import time, direct SSH access to `g9` was unavailable. A matching local
staging copy was used and checksum-verified against the values above. The
original archive and standalone design document are preserved outside this
repository on the importing host.

Baseline verification:

- 37 tests passed on Python 3.11.15.
- Offline simulation with 40 users completed with exit code 0.
- Simulation created 78 sessions and 253 turns; all 253 turns were graded with
  zero grading failures.
- These simulation results exercise the pipeline. They do not validate the
  quality of the deterministic fake judge as a real evaluation metric.
