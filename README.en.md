# PhotoCheck

PhotoCheck checks photos locally for sensitive text, barcodes, QR codes, faces
and sensitive metadata. Review the findings and the exported copy before sharing.
A passed result only covers the current plan and the available probes.

## Download for Windows

[Get v1.0-demo](https://github.com/YouLiA000/PhotoCheck/releases/tag/v1.0-demo),
published on 2026-11-22. The ZIP was built from `5be1264`. The tag points to
`e5dc5d0` after documentation and audit updates. Compare the file hash with the
[R-05 release record](docs/R05发布记录_2026-11-22.md) before opening the ZIP.

```powershell
Get-FileHash .\PhotoCheck_App_win64_20261122-230252.zip -Algorithm SHA256
```

Extract the entire archive into an empty writable folder. Use a short ASCII path
for this older release. Run `Check.bat` and then `Start.bat`. Keep the console
open while using the local web app. No Python installation is required.

## Current source

The source adds static WebP and BMP export to PNG, multi-image review, manual
box editing, ZIP downloads and a stricter offline self-check. These changes
postdate the downloadable demo. Use `setup.ps1` and `run_app.ps1` for development.

The finding list covers phone and ID numbers, email addresses, and common
Chinese labels for names, addresses, shipments, WeChat and QQ accounts,
payment cards, numeric verification codes and passwords. Check unlabeled text,
long addresses and handwriting manually. Lower-confidence items start unchecked
and remain visible unless selected. Card numbers, passwords, verification codes,
faces and code regions always use solid masks when selected. Passwords may
contain semicolons, vertical bars or QQ. Inspect both ends of the box when
the boundary is uncertain. Check spaces and line breaks manually.

A short Chinese name next to a mobile number, an address split across rows,
or a separate copy of a name or number elsewhere on the page may be flagged
for review. These suggestions start unchecked. Select each copy you want to
hide. Once a label is covered, a second scan may lose the context for a copy.

Chinese and English travel labels help locate passenger names, ticket numbers,
travel orders, booking references and room numbers. Check every printed copy
and code separately. The same workflow recognizes labeled passport, driving
licence and student numbers, plus common mainland Chinese licence plates
readable by OCR. Ticket and booking identifiers, document numbers and student
IDs always use solid masks when selected. Check oblique plates, unlabeled
values and machine-readable lines manually.

For medical and insurance forms, review patient, policyholder and insured names
separately. Selected medical record, visit, social security, health insurance
and policy numbers use solid masks. A matching standalone number elsewhere
on the same page may appear unchecked. Check repeats and values in adjacent
cells individually. Inspect clinical notes, prescriptions, signatures and
stamps manually. Add boxes for any details you want to hide.

The scanner can straighten some tilted linear barcodes and box the bars in
the original image. Check the full symbol and its printed number separately. A matching number
can still be read if only one box is covered. With OpenCV alone the app can
flag some stripe patterns but cannot decode linear codes. A new sensitive
field from this extension or a code found outside the plan during the final
scan blocks delivery. Check the dashed boxes and regenerate the copy.

Purple dashed boxes mark possible code regions that look like separate
lines of text. Zoom in on the detection view. Add a manual mask and regenerate
if a code is present. Otherwise, confirm the review before saving.

Use the review controls above the image to step through uncertain findings,
retained items or regions flagged by rechecks. These filters leave decisions
unchanged. Click a box to locate it. The detection, preview and comparison
views share zoom and position. The slider divides the visible area. Inspect
long digit strings manually, as two numbers may be read as one.

In a batch, move to the next unconfirmed photo without approving the current
one. Returning restores the view, filter and slider for that image. If a file
changes, regenerate the copy with your edits intact. For an expired analysis,
confirm before starting detection again and resetting that image's edits.
If the local service no longer has the record or its cleanup receipt, it asks
again before proceeding. Continuing does not confirm that old temporary files
were deleted. If a file is still in use, close the program using it and retry.

The app checks the same export for individual downloads, folder access and
ZIP inclusion. A result marked `confirm` requires review of retained content,
uncertain checks, transparency or unexpected findings. Review previews are
limited to 1600 pixels on the longest side and use PNG for images with an
alpha channel or JPEG otherwise. Saving returns the actual export. A blocked
result offers diagnostic reports only. Regeneration invalidates earlier links.
Changing or removing the image or either report invalidates the set.

Automatic checks view transparent images on white. Turn on the dark background
to look for light text, symbols and codes. This changes the display only.
Add solid boxes over missed details. Fully transparent pixels lose their
hidden colours. Partially transparent pixels keep their colours and can look
different on other backgrounds. An export with any transparency needs
confirmation, including when added to a ZIP.

PNG solid masks are checked pixel by pixel through their padded edges.
JPEGs with solid masks use 4:4:4 chroma sampling at quality 92 to reduce
colour bleed and may be larger. The app checks coverage before compression
and the interior after compression. Extra trailing data or a mismatch
between the encoded bytes and the written file stops export.

If a selected photo fails verification, the app withholds the entire ZIP
and marks that row. Other approvals stay in place. Regenerating a copy
keeps the selection and manual boxes. When a detection record expires,
the app asks before clearing that photo's record and resetting its edits.
Review the new result before adding it back to the ZIP.
The app moves focus to the affected photo. The queue and edits live only
in the current tab. Browsers may suppress the confirmation requested on
reload or close. Save your copies before ending the batch.

Use Tab and Enter to choose a sample or open the file picker. Space toggles
the focused finding. In manual mode, add a solid box to the visible area.
With the canvas focused, use arrows to move it or Shift + arrows to resize
from the bottom right. Hold Ctrl for ten-pixel steps. PageUp and PageDown
cycle through boxes. Delete removes the selected box and Esc cancels a drag
or exits manual mode. Undo and redo restore the selection without restoring
an old approval. Narrow windows stack the image and review controls.

The finding list shows metadata categories without values or custom tag names.
The report compares detected source categories with a fresh ExifTool scan of
the export. An empty result covers only the checks performed. Missing evidence
or an incomplete scan prevents delivery. An ExifTool warning still stops the
operation. The app identifies the affected step without displaying the raw
diagnostic. A per-photo checklist helps review
visible names, addresses, handwriting, screen edges, small text and missed
codes. Its marks stay in the tab and do not change redactions or approvals.

Save copies outside the temporary work folder. Generated files, including
blocked results, can still be read from the local disk. Records expire after
24 hours. The app attempts cleanup at startup and hourly while running.
To remove a record sooner, use the cleanup control and retry if files are busy.
The hourly sweep also retries previously requested record removals. Uploads
are received one at a time. Retry an interrupted upload by selecting the file
again. A valid export can be downloaded again without running detection.
Image downloads, previews and ZIPs are checked before transmission. Response
buffers over 8 MiB use a system temporary file, closed on completion or a
detected disconnect. Closing a tab does not guarantee immediate cleanup.

```powershell
python tools\build_app.py --verify-only
python tools\build_app.py
```

The first command discards the temporary build. The second keeps verified
artifacts under `dist/PhotoCheck_App_win64_<timestamp>/`. Both check the
vendor snapshot and run the application tests. They validate the ZIP, then
exercise Check.bat, local upload, report downloads, the batch ZIP and cleanup
from a fresh extraction under a Windows path containing Chinese characters.
Use a clean Git checkout and place the complete ExifTool bundle under
`tools/exiftool/` for a release build.

`python tools/verify_package.py <archive.zip>` checks the adjacent
`.zip.sha256`, file list and build metadata without running the program.
Use `--sha256 <trusted-digest>` to compare against a published digest.

## Environment

- Python 3.11
- Pillow 10.4.0
- piexif 1.1.3
- jsonschema 4.26.0
- opencv-contrib-python 4.10.0.84
- NumPy 1.26.4
- External ExifTool 13.61
- Tesseract 5.5.3 + `chi_sim` for R-04 cross-checking

ExifTool 13.61 archive:

```text
https://exiftool.org/exiftool-13.61_64.zip
SHA256 = AB75B37515385A753AA60A58F68FFFFE1FF81E43B319DF9540978FB19E0580E5
```

ExifTool is a required external prerequisite for both metadata detection and
export verification. Run the preflight before using PhotoCheck:

```powershell
python photocheck/scripts/check_environment.py
```

Install the full runtime into an isolated Python 3.11 environment:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/bootstrap_env.ps1 `
  -PythonPath C:\Python311\Python311\python.exe `
  -VenvPath "D:\Program Files\PhotoCheck\venv" `
  -InstallDev
```

The bootstrap normalizes OpenCV to `opencv-contrib-python==4.10.0.84` after
dependency resolution and then runs the environment preflight.

For development, put the executable and its support directory in
`tools/exiftool/` or set `PHOTOCHECK_EXIFTOOL`. Portable packages include
`runtime/exiftool/exiftool.exe`.

## Tests

From the repository root with Python 3.11, the development dependencies and
Node.js installed, run the daily suite.

```powershell
python tools\smoke.py
```

The Python suites, JavaScript tests, dev evaluation and app checks run in
separate processes. Use `--quick` for vendor, environment and sample checks only.
There are 43 synthetic dev images, including 38 labelled examples.
Daily runs exclude all 23 sealed images. Skipped and deselected tests do not
count as passes. Reserve `--approved-sealed` and the full audit for approved
W8, W20 or pre-submission runs.

Audit a newly delivered A package:

```powershell
python photocheck/scripts/check_a_delivery.py <A-delivery-directory>
```

Run the integrated A smoke test:

```powershell
python photocheck/scripts/smoke_a_engine.py photocheck/detectors/a_engine/express_001.png
```

For a separate source archive, run the following script. It excludes `.git`,
caches and local outputs, and requires `docs/功能规格卡_v1.4.md`.

```powershell
powershell -ExecutionPolicy Bypass -File scripts/build_release.ps1
```

## Documentation

- [Functional specification v1.4](docs/功能规格卡_v1.4.md)
- [System flow v3](docs/PhotoCheck系统流程图_v3.html)
- [Integrated status and next steps](docs/HANDOFF.md)
- [External review verification and fixes, 2026-11-14](docs/外部审查核实与修复_2026-11-14.md)
- [C full-package audit and 43-image run](docs/C全量包接入与43图联调_2026-11-08.md)
- [A integration status and next steps](docs/A交付整合与下一步_2026-11-02.md)
- [Forward implementation plan 2026-11-06](docs/后续推进计划_2026-11-06.md)
- [K-14 offline verification record](docs/K14离线验证记录_2026-11-06.md)
- [K-14 acceptance-machine evidence steps](docs/K14验收机器断网取证清单_2026-11-06.md)
- [A synchronization checklist](docs/A同步修复清单_2026-11-06.md)
- [C integration checklist](docs/C最小界面对接清单_2026-11-06.md)
- [C task verification and B votes](docs/C任务核实与三人表决_B意见_2026-11-07.md)
- [B integration package for A](docs/发给A_B集成测试包清单_2026-11-06.md)
- [Package usage details](photocheck/README.md)

## Privacy boundary

PhotoCheck removes all source metadata before export and embeds only a newly
generated standard sRGB ICC profile. It does not claim that an exported image is
absolutely safe or that a same-detector recheck proves human unreadability.
