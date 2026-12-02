# Photo cleanup

A local Python tool that finds duplicate and near-duplicate photos in nested folders, writes a review report, and can move the extras into a folder named `Delete`.

It is built for a large library (on the order of 100,000 photos) on one computer. The catalog is a SQLite file next to this project. No database server is required, and no photo leaves the machine. Files that are not photos are flagged and left where they are.

Three kinds of matches are grouped:

| Kind | How it is detected | What is kept |
| --- | --- | --- |
| Exact copy | Same file bytes (SHA-256) | One copy |
| Resize or recompress | Perceptual hash within the trust distance (default 4) | Highest resolution, then largest file |
| Burst or small change | Perceptual hash within the near distance (default 10) and capture times within 3 minutes | Highest resolution, then largest file |

Exact copies and very close fingerprints can be moved after you spot-check a sample. Bursts stay in the library until you look at the HTML report and run a separate move.

## Limitations

Read this before the first real move.

* **Closed eyes are not detected.** Frames of the same scene are grouped by how similar the whole picture looks. The kept file is the highest resolution, then the largest file. Sharpness is only a tie-break after those two. A blink can be the file that stays.
* **The fingerprint describes the whole frame.** A face that fills a small part of the photo can change (blink, turn, step sideways) while the hash stays close. Two different photos of the same wall, sunset, or document can also land close together. The automatic pass only moves photos within trust distance 4 of the kept photo. Anything looser is on the review page. Read that page.
* **Every nested folder is scanned.** A photo in `D:/Photos/2020/Trip/IMG_0001.jpg` is included. When it is moved, that same relative path is kept under `Delete`, so it becomes `D:/Delete/2020/Trip/IMG_0001.jpg`.
* **Files that are not photos are flagged, not moved.** Text, RAW, XMP, and anything else without a supported image or video extension is listed in `photoclean_report/non_images.csv` and on the review page. Those files stay in the library. Names that start with `.` (for example `.DS_Store`) are omitted from that list.
* **Video files have their own list.** `.mp4`, `.mov`, `.avi`, `.mkv`, `.wmv`, `.webm`, and the other common video extensions are written to `photoclean_report/videos.csv` and a separate card on the review page. They stay in the library. They are not fingerprinted and they are not moved.
* **Camera RAW files are flagged and left in place.** CR2, NEF, ARW, DNG, RAF, and other raw formats are not opened. A RAW+JPEG pair stays as the RAW file plus whatever decision is made about the JPEG.
* **Hidden folders and folder links are skipped.** Folder names that start with `.` are skipped, along with `$Recycle.Bin`, `System Volume Information`, and `@eaDir`. The walker does not follow directory symlinks or Windows junctions (folder links). A junction that points back at a parent folder would otherwise make the scan walk forever with no further output. The scan prints the path of each linked folder it skips. If your photos live behind a junction, such as a Camera Roll link, run the scan on the real folder.
* **These image types are read:** `.jpg`, `.jpeg`, `.jpe`, `.jfif`, `.png`, `.webp`, `.gif`, `.bmp`, `.tif`, `.tiff`, `.heic`, `.heif`, `.avif`. GIF uses the first frame. HEIC needs `pillow-heif`. AVIF opens only when Pillow has an AVIF plugin. A file that fails to open is recorded and is not moved.
* **Burst grouping uses the EXIF capture time** (`DateTimeOriginal`, otherwise `DateTime`). The clock is read as local time, with no timezone. Photos with no EXIF time are still matched as exact copies and as close fingerprints. They join a burst only if you rerun grouping with `--use-mtime` / `USE_MTIME=1`, and only when that modified time still means when the picture was taken. A single timestamp shared by more than 200 files is treated as a bulk copy and is not used to form bursts.
* **Photos taken far apart** are grouped when the fingerprint distance is at most the global threshold (default 6). A photo in that group is moved by the trusted pass only when its distance to the kept photo is at most the trust distance (default 4). A looser match stays on the review page.
* **One library per catalog.** Pointing the same `photoclean.sqlite` at a second folder is refused. Use another `--db` for another folder.
* **Moved photos go to a folder named `Delete`.** For a library at `D:/Photos`, the default folder is `D:/Delete`. It must sit outside the photo folder. A `Delete` folder inside the library is refused, so a later scan cannot pick the moved files up as new photos.
* **A move is not a permanent delete.** `restore` puts those photos back as long as the `Delete` folder and the catalog still exist. Removing the `Delete` folder yourself is permanent.
* **The program asks before it moves anything.** It prints the total number of photos, then waits until you type `YES`. Any other answer leaves every file where it is.
* **Moving to another drive needs free space** equal to the files being moved. A `Delete` folder on the same drive is a rename.
* **Apply refuses to run** if photos were added, changed, or removed after the last grouping. Run `make cluster` (or `make run`) again so the kept file is chosen from the files that are still there.
* **A group can be large.** A long burst of similar frames can chain into one group. The report calls out groups of 30 or more. If a group mixes different scenes, lower the near threshold and regroup. Regrouping does not rescan the files.
* **Runtime.** Fingerprinting is the slow step. On a laptop, 125,000 JPEGs often takes one to three hours, depending on the disk and CPU. The first line is `photo_cleanup starting...`, then a count every few seconds while the folders are walked (`scanned N files`) and every 100 photos while fingerprints are computed. A long pause after `Loading image libraries...` is the workers importing their libraries. You can stop the scan and start the same command again. Photos that are already fingerprinted are skipped. Grouping after that usually takes minutes. If the count never advances and the last line is `Scanning nested folders`, the walk is stuck inside one folder: a Windows junction used to loop forever; those links are now skipped and named on screen.
* **One damaged photo cannot freeze the run.** The progress bar used to wait for photos in order. A file that never finished (a broken JPEG, a HEIC the decoder cannot leave, a cloud file that will not download) held the bar at that percent forever. After 20 seconds the path is printed (`still reading ...`). After 60 seconds that photo is left in place, recorded as unreadable, and the bar moves on. A later run skips it. `--retry-errors` tries those files again.
* **Windows paths.** Deep folders are opened with the `\\?\` long-path prefix. If a scan still stops in a very deep tree, turn on Win32 long paths in Windows. In `make`, write paths with forward slashes (`D:/Photos`). A backslash is an escape character in Make.

## Dependencies

* Python 3.10 or newer (`py -3` on Windows, `python3` on macOS and Linux)
* GNU Make, for the Makefile. On Windows, run it from [Git Bash](https://gitforwindows.org/) (Git for Windows). The `py -3` commands below work in Command Prompt without Make.
* Packages in `requirements.txt`:
  * `Pillow` — open and resize images
  * `imagehash` — 64-bit perceptual hash (this also installs NumPy, SciPy, and PyWavelets)
  * `numpy` — fingerprint comparisons
  * `tqdm` — progress bar
  * `pillow-heif` — iPhone HEIC/HEIF. If this package fails to install, comment out that line and run again. JPEG, PNG, WEBP, TIFF, GIF, and BMP still work. HEIC files will be recorded as unreadable.

The catalog is SQLite, via the standard-library `sqlite3` module. Postgres is not required.

## Install

From this project folder:

```bash
make install
```

That creates `.venv` and installs `requirements.txt`. Later targets run `make install` themselves when the virtualenv is missing or `requirements.txt` has changed.

Without Make:

```bat
py -3 -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

macOS or Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Check that the package imports:

```bash
make compile
make test
```

`make compile` byte-compiles the package and stops on a syntax error. `make test` installs dependencies, compiles, and runs the unit tests. The tests generate tiny images in a temporary folder. They do not read your photo library.

## How to run

Do a sample first. Two thousand photos is enough to see whether the trusted groups look right.

```bash
make trial LIBRARY=D:/Photos
```

Or, without Make:

```bat
.venv\Scripts\python -m photo_cleanup run D:\Photos --limit 2000
```

This writes:

* `photoclean.sqlite` — the catalog
* `photoclean_report/index.html` — review page for bursts and other looser matches, plus a sample of the groups the trusted pass will move
* `photoclean_report/decisions.csv` — every keep/remove row
* `photoclean_report/thumbs/` — small previews for the review page
* `photoclean_report/non_images.csv` — every file that is not a photo and not a video
* `photoclean_report/videos.csv` — every video file; these stay in the library

Open the report:

```bash
make open-report
```

The originals are still in `D:/Photos`. Nothing has been moved.

When the sample at the bottom of the report looks like real duplicates, scan the rest of the library. Omit `--limit` / use `make run`. The second run skips files that are already fingerprinted.

```bash
make run LIBRARY=D:/Photos
```

Spot-check the report again, including the non-image list. Then move photos. The command prints the total and waits for you to type `YES`.

Trusted pass (exact copies, lower-resolution copies, and fingerprints within distance 4 of the kept photo). For `D:/Photos` the files land in `D:/Delete`, with their subfolders preserved:

```bash
make apply-trusted
```

Review pass (bursts and other near-duplicates on the HTML page), after the page looks right:

```bash
make apply-review
```

To use a different folder, set `DELETE_DIR`. The folder you pass is used as-is, so name it `Delete` if you want that name:

```bash
make apply-trusted DELETE_DIR=E:/Delete
```

Typing anything other than `YES` moves nothing.

Put `Delete` on the same drive as the photos, and outside the library. A manifest, `_photoclean_manifest.csv`, is written inside `Delete`.

Put everything back. This also prints the total and waits for `YES`:

```bash
make restore
```

Restore skips a file if the original path is already occupied. After you are satisfied, remove the `Delete` folder yourself.

Without Make, the same steps are:

```bat
.venv\Scripts\python -m photo_cleanup run D:\Photos
.venv\Scripts\python -m photo_cleanup apply --include trusted
.venv\Scripts\python -m photo_cleanup apply --include review
.venv\Scripts\python -m photo_cleanup restore
```

Each `apply` and `restore` shows the number of photos and moves them only after you type `YES`.

## Makefile targets

| Target | What it does |
| --- | --- |
| `make` or `make help` | List targets. Does not scan or move photos. |
| `make install` | Create `.venv` and install dependencies. |
| `make compile` | Byte-compile the package. |
| `make test` / `make check` | Compile and run unit tests. |
| `make trial LIBRARY=...` | Scan, group, and report. Default limit is 2000 photos. |
| `make run LIBRARY=...` | Scan the whole library, group, and report. Does not move files. |
| `make cluster` | Regroup fingerprints already stored. Does not rescan. |
| `make plan TRUST=2` | Relabel groups with a new trust distance and rebuild the report. |
| `make report` | Rebuild the HTML report and CSV. |
| `make open-report` | Open `photoclean_report/index.html`. |
| `make stats` | Print counts. |
| `make similar IMAGE=...` | List catalog photos within a distance of one image. Optional `THRESHOLD=8`. |
| `make query SQL='...'` | Run one read-only SQL statement. |
| `make apply-trusted` | Show the total, then move exact and very close duplicates into `Delete` after you type `YES`. |
| `make apply-review` | Show the total, then move near-duplicates after you type `YES`. |
| `make restore` | Show the total, then move photos back from `Delete` after you type `YES`. |
| `make reset-catalog CONFIRM=yes` | Delete the SQLite file and the report folder. Photos stay where they are. |
| `make clean` | Remove `__pycache__`. |
| `make distclean` | Remove `__pycache__` and `.venv`. |

Variables you can add to any scan or group target:

| Variable | Meaning | Default |
| --- | --- | --- |
| `LIBRARY` | Photo folder | required for `trial` and `run` |
| `DB` | SQLite catalog path | `photoclean.sqlite` |
| `DELETE_DIR` | Folder that receives moved photos | a folder named `Delete` next to the library |
| `LIMIT` | Stop after this many photos | 2000 for `trial`, no limit for `run` |
| `WORKERS` | Parallel fingerprint processes | up to 4 |
| `GLOBAL` | Max distance for matches at any time | 6 |
| `NEAR` | Max distance for photos taken close together | 10 |
| `TRUST` | Max distance to the kept photo for the automatic move | 4 |
| `TIME_WINDOW` | Burst window, in seconds | 180 |
| `USE_MTIME=1` | Use file modified time when EXIF time is missing | off |
| `EXTRA` | Extra arguments passed through to the tool | empty |

Example, stricter automatic pass and a wider burst window, still without moving files:

```bash
make run LIBRARY=D:/Photos TRUST=2 NEAR=12 TIME_WINDOW=300
```

Changing `TRUST` after a scan does not require a rescan:

```bash
make plan TRUST=2
```

Changing `GLOBAL`, `NEAR`, or `TIME_WINDOW` needs a regroup, which is still much faster than reading the files again:

```bash
make cluster NEAR=8
make report
```

## Commands

The module is `photo_cleanup`. From the activated virtualenv:

```bash
python -m photo_cleanup run D:/Photos --limit 2000
python -m photo_cleanup index D:/Photos
python -m photo_cleanup cluster
python -m photo_cleanup plan --trust-distance 2
python -m photo_cleanup report
python -m photo_cleanup stats
python -m photo_cleanup similar --image D:/Photos/IMG_0001.jpg --threshold 8
python -m photo_cleanup query "SELECT reason, COUNT(*) FROM decisions GROUP BY reason"
python -m photo_cleanup apply --include trusted
python -m photo_cleanup apply --include review
python -m photo_cleanup restore
```

`run` is index, then cluster, then report. `index` alone does not refresh groups. A later `apply` is refused until `cluster` or `run` has grouped the current files. `apply` and `restore` print the number of photos and wait until you type `YES`.

Pass `--delete-dir D:/Delete` when the default folder next to the library is not the one you want.

Useful flags:

* `--workers 4` — parallel fingerprinting. More workers help on an SSD and can slow a spinning disk.
* `--retry-errors` — open files that failed last time. Use this after installing `pillow-heif`.
* `--use-mtime` — burst-group on file modified time when EXIF is missing.
* `--no-thumbs` — write the report without preview images.
* `--db path` — catalog location. The report folder is named from that file (`photoclean.sqlite` → `photoclean_report/`).

## What the distances mean

The perceptual hash is 64 bits. Distance is the number of bits that differ.

| Distance | Practical meaning |
| --- | --- |
| 0 | Same picture after the hash's resize, including many exact resizes |
| 1–4 | Recompress, mild resize, or a very small change. Default trusted/automatic range |
| 5–6 | Still grouped across all dates, and held for the review page |
| 7–10 | Grouped only when the capture times are within the time window (default 180 seconds) |
| above 10 | Left as separate photos |

`global-threshold` cannot be set above 16, and `near-threshold` cannot be set above 24. Those caps avoid an accidental setting that would merge unrelated photos.

If the trusted sample shows two different scenes in one group, lower the trust distance (`make plan TRUST=2`) before `apply-trusted`. If bursts are split, raise the near threshold (`make cluster NEAR=12`). If a whole outing landed in one group, lower it (`make cluster NEAR=8`).

## Query the catalog

After grouping, each duplicate set has a `cluster_id`. Singletons have none.

```bash
make stats
make similar IMAGE=D:/Photos/IMG_0001.jpg THRESHOLD=8
make query SQL="SELECT cluster_id, COUNT(*) AS n FROM images WHERE cluster_id IS NOT NULL GROUP BY cluster_id ORDER BY n DESC LIMIT 20"
```

The same database opens in [DB Browser for SQLite](https://sqlitebrowser.org/). Useful statements:

```sql
SELECT reason, COUNT(*) FROM decisions WHERE action = 'quarantine' GROUP BY reason;

SELECT path, extension, file_size, kind FROM flagged_files ORDER BY kind, path;

SELECT path, width, height, file_size
FROM images
WHERE cluster_id = 42
ORDER BY width * height DESC;
```

In the catalog, `action = 'quarantine'` means the photo is scheduled to move into the `Delete` folder. `flagged_files` holds two lists: `kind = 'other'` is the non-image list, and `kind = 'video'` is the video list. Neither list is moved.

`decisions.reason` is one of:

| Reason | Pass |
| --- | --- |
| `exact_duplicate` | trusted |
| `lower_resolution` | trusted |
| `similar_duplicate` | trusted |
| `near_duplicate` | review |
| `keeper` | the file that stays |

## Project layout

```
photo_cleanup/     command-line tool
tests/             unit tests, using generated images
requirements.txt   Python dependencies
Makefile           install, scan, test, and moves into Delete
photoclean.sqlite  created on first scan (not in git)
photoclean_report/ created with the report (not in git)
```

## Starting over

To throw away the catalog and the report, and leave every photo where it is:

```bash
make reset-catalog CONFIRM=yes
```

To remove the virtualenv as well:

```bash
make distclean
```
