# ESP32 firmware provenance

The ESP32 battery-monitor firmware, PC logger and notes were written by the
APS380 teammate who owns the sensing board. They were shared with the team
through the project's shared folder on 2026-11-25, for use on the APS380 bench.
The files carry no license header and no personal data. Authorship stays with the
teammate. Changes made on the software side are kept separate from the originals.

## Byte-identical originals

`.gitattributes` marks these files `-text` so Git never converts their line
endings and stores the exact bytes. Their SHA-256 hashes match the received files:

| File in this repository | Original file name | SHA-256 |
|---|---|---|
| `teammate_original/APS380FW_teammate_original.ino` | `APS380FW (1).ino` (latest teammate revision, 2026-11-25) | `a01b66dd4e6f4110f134e0369f156d8dca772a017211c4d9b7333d6b7d41c05b` |
| `teammate_original/SERIAL_PROTOCOL.md` | `SERIAL_PROTOCOL.md` | `f82977584ffa6fe93777cdc5abb648854c9ec5f6f83488bbf15ae07691a7aff4` |
| `teammate_original/decisions.txt` | `decisions.txt` | `3da91abc69e21a8cb0458d3a993d8ea1b2c96656ff44384b0c961f3c489fff56` |
| `PCLogger.py` | `PCLogger.py` | `045b9ab996be4c92eaed2f981367c008ac42be625aa6328dc459bc6e9cff024d` |

The only change is the file name of the `.ino`: the space and `(1)` were removed.
An earlier teammate revision (`APS380FW.ino`) was superseded the same day by
`APS380FW (1).ino` and is not included.

## Modified copy

`APS380FW.ino` in this folder is `APS380FW_teammate_original.ino` with the
APS380 bench changes listed in [README.md](README.md). Review them with:

```
git diff --no-index firmware/esp32/teammate_original/APS380FW_teammate_original.ino firmware/esp32/APS380FW.ino
```

Known issue in the original logger: `PCLogger.py` writes a 17-column CSV header,
but this firmware sends 18 data columns (19 CSV fields with `pc_time`), so its
CSV header is misaligned. `bench/esp32/esp32_monitor.py` maps columns by the
`HDR` line instead. `PCLogger.py` is left unchanged.
