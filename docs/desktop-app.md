# The Desktop App

`desktop/` is the Hertzforge desktop app: a Tauri 2 window that shows the shell (`ui/`), with the
control service and the analysis service started beside it. Nothing else needs installing: the app
carries its own Python. The browser setup (`scripts/dev.sh`, `?mock=1`) stays as it was and is for
development; `scripts/dev_app.sh` runs the app itself from the checkout (Trying a Change in the App).

## What the Installers Contain

| Part | Where it is in the app | What it is |
|---|---|---|
| The window | the app's executable (`hertzforge`) | Tauri 2; the shell from `ui/build`, served from inside the app |
| The control service | `sds-control`, beside the executable | the release build of `crates/sds-control` |
| The analysis service's Python | `python/` in the app's resources | CPython 3.13 from python-build-standalone, with the `hertzforge` package and its dependencies installed as published wheels |
| License texts | `LICENSE`, `THIRD_PARTY_NOTICES.md` in the resources | |

Built on an Apple silicon Mac (November 2, 2026): the app is 541 MB and its disk image 168 MB. The
Python runtime is 471 MB of that, mostly the solid-modeling kernel's wheel (225 MB), SciPy (66 MB),
pandas (37 MB) and netCDF4 (27 MB). The 55 MB of plate test data the app carried until November 5
is not in it: the example projects are downloads on hertzforge.com (`scripts/make_examples.py`
writes them).

The CI workflow `.github/workflows/desktop.yml` builds on every push to the desktop branch and on
demand: a `.dmg` each for macOS on Apple silicon and on Intel, an NSIS installer (`*-setup.exe`) for Windows x64, and
a `.deb` and an AppImage for Linux x64, as workflow artifacts kept for 14 days. It is not a required
check.

## Trying a Change in the App

`scripts/dev_app.sh` opens the app from the checkout without packaging it: the real window, menus
and file dialogs (Tauri's development mode), the shell from its development server, and both
services from the checkout. It builds the control service (release, only what changed), starts the
shell's development server on port 5191 unless one is already there, and runs `tauri dev` with
`HERTZFORGE_DEV_CONTROL` and `HERTZFORGE_DEV_PYTHON` naming the two services. Only a development
build reads those; a release build starts the services it carries, whatever the environment says.

```bash
scripts/dev_app.sh
```

A change saved under `ui/` shows in the window at once. A change to the Python package or to the
control service shows the next time it runs: quit the app and run it again, a matter of seconds once
the first run (a few minutes) has built everything. A change under `desktop/` rebuilds and restarts
the app by itself. The analysis service runs on the Python `python3` resolves to in the checkout,
which must have the package installed for development (`pip install -e .`); `HERTZFORGE_DEV_PYTHON`
names another. The script resolves a pyenv shim to the interpreter itself, since the app starts the
service from another folder, where the shim would choose another Python.

A build folder named in `CARGO_TARGET_DIR` must itself be named `target` (`~/builds/sds/target`,
not `~/builds/sds`): on macOS and Linux Tauri takes the app for a development build only when it
runs from `target/debug`, and from anywhere else it looks for an installed app's resources and
stops at start with "The app's own folders could not be found". The script refuses any other name
before it builds.

On a Mac, `scripts/make_dev_launcher.sh` makes "Hertzforge Dev" in `~/Applications` (or in the
folder it is given), a launcher for the Dock or Spotlight that runs `scripts/dev_app.sh` from this
checkout in a Terminal window, which shows the build and the services' output; quitting the app ends
it. Its icon is the app's with an orange DEV band, so it is not mistaken for an installed Hertzforge.
It is an AppleScript applet compiled with `osacompile`, its icon drawn with Swift, which the Xcode
command line tools the Rust build needs already provide. Run it again after moving the checkout.

```bash
scripts/make_dev_launcher.sh
```

## Building It Locally

You need the Rust toolchain `rust-toolchain.toml` names, Node.js (LTS), `curl`, and on Linux the
libraries Tauri builds against (the workflow's apt line lists them). Then, from the repository root:

```bash
CARGO_TARGET_DIR=<a build folder> desktop/packaging/build.sh
```

It builds the shell, the control service (release), the Python runtime
(`desktop/packaging/bundle_python.sh`) and then the app and its installers with the Tauri command
line (`desktop/package.json`). The installers land in `<build folder>/release/bundle/`; on macOS
`--bundles app,dmg` makes only the app and the disk image. `HERTZFORGE_KEEP_PYTHON=1` reuses the
runtime staged by an earlier build, which saves the download.

The desktop crate is a Cargo workspace of its own, so the controller's `cargo test --workspace` and
`cargo clippy` do not compile the window toolkit. Its own checks:

```bash
npm --prefix desktop ci && npm --prefix desktop run icons   # the icons, from desktop/icon.png
cargo clippy --manifest-path desktop/Cargo.toml --all-targets --locked -- -D warnings
cargo test --manifest-path desktop/Cargo.toml --locked
cargo deny --manifest-path desktop/Cargo.toml --config desktop/deny.toml check
```

## The Python It Carries

The analysis service runs on a relocatable CPython from python-build-standalone, with the package
and its dependencies installed into it as published wheels, started as
`python -I -B -m hertzforge serve`: the same command a developer runs, isolated from any Python the
computer has (`-I`), and never writing bytecode into the installed app (`-B`; the runtime's bytecode
is compiled at build time, checked by hash). The interpreter build is named in `bundle_python.sh`
and checked against its release's checksums.

The other route, a PyInstaller freeze, was not taken: PyInstaller's
bootloader is GPL-2.0 with an exception for the programs it starts, which would need a ruling under
this project's license policy, and a freeze adds its own analysis and hooks to keep working. Both
routes carry the same wheels, so the size is about the same either way.

Measured on an Apple silicon Mac: the analysis service from the bundled runtime listens 1.2 s after
it starts (its heavy imports load first), and the app, opened from a fresh copy, had both services
listening 3.8 s after it was opened and its window up at 4.0 s.

## The Sparse Solver

The modal solve factors its matrices with the fastest solver the machine has
(`core/sparse_solve.py`): Apple's Accelerate on a Mac, Intel's PARDISO through oneMKL on x86-64
Windows and Linux (`pypardiso`, a dependency there), and SuperLU anywhere else. Intel's libraries are proprietary, the one exception to the permissive rule
(`THIRD_PARTY_NOTICES.md`). The bundle keeps only the libraries PARDISO loads, threaded through TBB,
and `bundle_python.sh` runs `hertzforge check-solver` on the bundled runtime before it is packed,
so a build that fell back to SuperLU fails rather than ships. CI runs the same check on every
runner. A Windows model of 193,627 bricks that took 70 minutes through SuperLU
took four through PARDISO. The sizes the trimming leaves in Hertzforge's installers are not
measured yet.

## How the Shell Finds the Services

The app starts both services with `--port 0`, so the operating system picks a free loopback port
(127.0.0.1 only), and reads each service's "listening on ws://127.0.0.1:<port>/" line from its log.
It then opens the window at the shell's own address with the two addresses in the query
(`?analysis=ws://...&control=ws://...`), which is how the shell already reads them in a browser
(`ui/src/lib/app/config.ts`). A display page opened in a window of its own copies the query, so it
reaches the same services. The window's content security policy allows connections to the app
itself and to loopback only.

## Stopping a Run When the App Quits

A killed control service can leave an NI output holding its last sample, so the app never kills it.
Each service's standard input is a pipe the app holds and never writes to; each service is started
with `--watch-stdin`.

- **Quitting** (closing the main window, or Quit in the menu): if a Random test or a simulation is
  live, the app asks first ("Stop the Test and Quit?", with the test named), and Keep Running
  leaves everything as it was. Then the app closes both pipes. The control service refuses anything
  that could start or raise a drive, ends the run with its controlled stop (the drive ramps down
  over the test's shutdown ramp, the same path as the Stop button; never an abort), and exits once
  the run has ended. The window shows the ramp-down meanwhile. The app waits for the control
  service to exit before it exits itself. After five minutes it exits anyway and leaves the service
  to finish its stop on its own; it still does not kill it.
- **If the app dies** (a crash, or the operating system ending it), the operating system closes the
  pipes, and the control service does the same as above on its own. On macOS the Dock's Quit and
  logging out end the app this way, without the question.
- The run's outcome is `safe_stop`, and its message says the control service was shut down.
- The control service does the same on Ctrl-C, SIGTERM or SIGHUP (and on Windows on Ctrl-Break or a
  closed console), so stopping `scripts/dev.sh` during a run also takes the controlled stop
  (`schema/PROTOCOL.md`, "Shutting Down").

The analysis service drives nothing. It exits when its pipe closes, and the app ends it if it has
not exited ten seconds after.

Logs of each launch are kept (the last ten): on macOS in `~/Library/Logs/org.hertzforge.app/`, with
`app.log`, `control.log` and `analysis.log`. The analysis service's cache is in the app's cache
folder (`~/Library/Caches/org.hertzforge.app/` on macOS). Where the control service keeps runs is
below (Run Folders).

## Run Folders

Every control run leaves a run folder in the data folder (`docs/run-folder.md`).

- **The data folder** is shown in the Configure view: its path, where it comes from and whether a
  run's record can be written there. The app starts both services with it in
  `HERTZFORGE_DATA_ROOT`: a folder chosen with Change Folder, else the variable as the app was
  started with it, else `Hertzforge_Data` in the home folder. The choice is kept in the app's
  settings file (`settings.json` in its configuration folder, `~/Library/Application
  Support/org.hertzforge.app/` on macOS) and takes effect at the next start; until then the panel
  says which folder the next start uses. It is refused while a run is live (the app asks the
  control service about every module's run) and when the folder cannot be written,
  with the reason. Existing runs are never moved or deleted; Use Default goes back. The control
  service still refuses an arm whose record cannot be written, naming the path and the reason. In
  a browser the folder is read from the analysis service (`runs.data_folder`) and shown only.
- **Show Folder** opens the run's folder in the file manager (selected in its parent on macOS and
  Windows), wherever a run is named.
- **Delete Run** is the analysis service's (`runs.delete`); see `docs/run-folder.md`.
- **Opening a run from the file manager.** A plain folder cannot be associated with an app on
  Windows or Linux, so a run opens through its `run.json`. On macOS the app is listed under Open
  With for JSON files, as an alternate viewer that never becomes the default
  (`tauri.macos.conf.json`); on Windows and Linux, Open With and the app chosen by hand pass the
  file as an argument. Either way the shell opens it as Open in Analysis does. A `.hforge` file is
  associated with the app on every system (`bundle.fileAssociations`) and opens the same way.
- **Large run files on Windows.** Arrays of 64 MB or more are mapped from the file rather than
  read (`io/native.py`), everywhere but Windows, where a mapped file cannot be replaced by the next
  save. A run's converted file is mapped there too: while it is mapped, a save over it is refused
  with a pointer to save under a new name, and the file is left as it was.

## Unsigned Builds

A build from `build.sh` alone is not signed on any system, and the Linux installers are never signed.
The Mac images and the Windows installer CI makes for a release are signed (see Signing on the
Runners). What a user sees of an unsigned build:

- **macOS.** An unsigned build is signed ad hoc (no developer identity), which Apple silicon requires
  before it will start an app at all. A downloaded copy is refused the first time it is opened, with a
  warning that it could not be verified; the user allows it once under System Settings, Privacy &
  Security, Open Anyway (on older macOS versions, Open from the Finder's context menu does the same).
  The images CI makes are signed and notarized, so this does not apply to them.
- **Windows.** SmartScreen warns about an unrecognized app; More info, then Run anyway, installs it.
  A signed installer names its publisher instead; SmartScreen may still warn about a newly signed
  release until enough people have run it. The installer is per user, with no administrator prompt. The app uses the system's WebView2
  runtime, present on Windows 11 and current Windows 10; where it is missing, the installer
  downloads it, which needs a network that one time.
- **Linux.** Nothing is signed; the AppImage needs to be made executable.

On the developer's Mac, `desktop/packaging/sign_macos.sh` signs every binary in
the app with the hardened runtime (`entitlements.plist`), notarizes and staples the app, then makes,
signs and notarizes the disk image. It finds
its credentials: the "Developer ID Application" identity in the keychain, and for notarization the
app-specific password in the login-keychain item `vd-notary-password` (or the notarytool profile
`vd-notary`). The team is the one the identity's name ends with. After a build:

```bash
desktop/packaging/sign_macos.sh "$CARGO_TARGET_DIR/release/bundle/macos/Hertzforge.app" Hertzforge.dmg
```

The first run, on November 3, 2026, signed and notarized the app and its image on the first try, and
Gatekeeper assessed both as "Notarized Developer ID". The signed app started both services, and its
bundled Python, under the hardened runtime with `entitlements.plist`, imported NumPy, SciPy,
pandas, netCDF4, h5py and the CAD kernel and computed a PSD from the plate data. The signed app is not
yet tried as a copy downloaded on another Mac.

## Signing on the Runners

The desktop workflow builds the macOS images on GitHub's runners, one for Apple silicon and one for
Intel, signs and notarizes them with `sign_macos.sh`, and fails if Apple has not accepted both the app
and the image. Pushing a tag `v*` also publishes a GitHub release with the two images, the Windows and
Linux installers, and their `SHA256SUMS` on it, once every one of them has built, and then starts
`release.yml`. A run started by hand on main builds the same images as a test and leaves them as
artifacts for 14 days. A push to `feature/desktop-app` on a maintainer's fork still builds the images,
unsigned, because a fork has no certificate. Linux stays unsigned; its installers are on the release
beside the Mac images and the Windows installer.

The Windows installer is signed with Azure Artifact Signing, Microsoft's hosted signing service. The
certificate is issued to the maintainer whose identity the service validated, and that name is the
publisher Windows shows. The `windows` job builds the app with `build.sh --no-bundle`, signs in to
Azure, and then `desktop/packaging/bundle_windows.sh --sign` packages it. That script fetches
Microsoft's signing client (the dlib that `signtool` hands each file to) and gives Tauri a sign
command, so `tauri bundle` signs the app, the control service, every `.exe` and `.dll` of the bundled
Python that is not already signed, NSIS's plugins, the uninstaller and the installer. Every signature
is SHA-256 with an RFC 3161 timestamp from `http://timestamp.acs.microsoft.com`: the service's
certificates last three days, and the timestamp keeps a signature valid after its certificate
expires. `desktop/packaging/verify_windows.ps1 -Require` then unpacks the installer with 7-Zip and
fails the job unless the installer and every `.exe` and `.dll` in it carry a valid, timestamped
signature as Windows reads it. The job summary gives the count by signer, so the signatures a
release uses are on record. An unsigned build runs the same script without `-Require`, as a report.
The Windows build makes no update archive, so there is no updater signature to keep in step with
the signed installer.

The job signs in through OIDC, with no stored password: a user-assigned managed identity trusts a
federated credential whose subject is
`repo:Hertzforge@350875727/Hertzforge@1441280229:environment:release` (the repository uses GitHub's
ID-based subjects), so only a job of this repository in the `release` environment can sign in as
it. Its one role is Artifact Signing Certificate Profile Signer on the signing account. The
account, its endpoint and the certificate profile are named in the workflow, since none of them
grants anything. A tag's build fails when the identity is not set; any other build without it,
including a fork's, makes an unsigned installer and says so in the job summary.

The credentials are secrets of the `release` environment, which admits only `v*` tags and main, so a
workflow on another branch cannot read them. An admin of the repository can change that rule. The
maintainer who owns the certificate sets them from their own terminal; no agent handles them:

- `MACOS_CERTIFICATE`: the Developer ID Application certificate with its private key, exported from
  Keychain Access as a `.p12` with a password, in base64;
- `MACOS_CERTIFICATE_PASSWORD`: that password;
- `NOTARY_APPLE_ID` and `NOTARY_PASSWORD`: the Apple ID and an app-specific password made for the
  runners alone, so it can be revoked without touching the one on the developer's Mac;
- `NOTARY_TEAM_ID`: the team the certificate belongs to;
- `AZURE_CLIENT_ID`, `AZURE_TENANT_ID` and `AZURE_SUBSCRIPTION_ID`: the managed identity the
  Windows job signs in as, its directory, and the subscription that holds the signing account. They
  name the identity and grant nothing by themselves.

`desktop/packaging/ci_signing.sh` puts the certificate in a keychain of the job's own, and the runner is
thrown away after the job.

## The Local Proof

The `e2e` feature (never in a shipped build) runs a script in the app's window that drives the shell
through its test ids, and answers the quit question, which nothing can click:

```bash
CARGO_TARGET_DIR=<a build folder> desktop/packaging/build.sh --e2e --bundles app
python scripts/make_examples.py <a folder> --only plate-random-run free-plate
HERTZFORGE_E2E_SCRIPT=desktop/packaging/e2e/random_run.js HERTZFORGE_E2E_ANSWER=stop \
  HERTZFORGE_E2E_FILES="<a folder>/plate-random-run.hforge:<a folder>/free-plate.hforge" \
  "<a build folder>/release/bundle/macos/Hertzforge.app/Contents/MacOS/hertzforge"
```

`desktop/packaging/e2e/random_run.js` checks both services connected and nothing loaded from the
network; drops the two example projects on the window (`HERTZFORGE_E2E_FILES`, separated as PATH
is) and shows the run's PSDs and then the model's modes in Analysis; runs Random on the
simulator, chosen in Configure, to completion from Acquire & Control; opens a display page in a
window of its own; then
starts a second run and quits while it drives. Each step is written to the app's log, and the control
service's log says how the run ended. `desktop/packaging/e2e/drop_files.js` checks that the shell
sees Tauri's API and that a drop on the window (sent as the `tauri://drag-drop` event the window
emits for one) reaches the analysis service by its path. Build the app again without `--e2e` before
handing it on.

## Releasing

A release is a version merged to `main`. `scripts/release.sh X.Y.Z notes.md` sets the version in
every file that states it (`scripts/bump_version.py`), opens the pull request "Version X.Y.Z" with
the notes as its body and asks GitHub to merge it once its required checks have passed and it is
approved; a maintainer can merge it from GitHub sooner, as soon as the checks have passed. The merge
is the release, and nothing after it needs a maintainer's computer.

On every push to `main` the tag workflow (`.github/workflows/tag.yml`) reads the version the commit
carries. `tools/release_decision.py` holds the rule: only `main` of this repository releases; a
version whose tag `v<version>` exists is released already, so a push that leaves the version alone
does nothing; a version with no tag is released when it is `X.Y.Z` with no leading zeros and after
the newest release, and is refused otherwise, which fails the run. `scripts/release.sh` and
`scripts/bump_version.py` refuse such a version by the same rule before the pull request is opened. For a version to release, the workflow makes the
annotated tag `v<version>` on the commit and starts the desktop workflow on it by name, since a tag
made with a workflow's own token starts no workflow. The tag carries no maintainer's signature; what
a user installs is signed further on, the Mac apps with the Developer ID certificate, the Windows
installer through Azure Artifact Signing, and the update archives with the updater's key. The `release tags` ruleset lets anyone with write access create a
`v*` tag and only the maintainers move or delete one, so a release's tag is made once and stays. A
maintainer who pushes a tag `v<version>` by hand starts the same build.

The desktop workflow builds, signs and
notarizes both Mac images, builds and signs the Windows installer, builds the Linux installers,
renames them
`Hertzforge-macOS-AppleSilicon.dmg`, `Hertzforge-macOS-Intel.dmg`, `Hertzforge-Windows-x64-setup.exe`,
`Hertzforge-Linux-x64.AppImage` and `Hertzforge-Linux-x64.deb`, and publishes the release with them, their
`SHA256SUMS` and, when the updater key is set, the update archives and `latest.json`. It waits for
every installer, so a failed one publishes nothing. It then starts `release.yml` on the tag, which
tests the Python package and publishes it to PyPI. A release made with a workflow's own token starts
no other workflow, which is why the desktop workflow starts it by name. The site's Download section
links the images through `releases/latest/download/<name>`, which GitHub answers with the newest
published release's asset of that name, so the page needs no change per release; its script fills
the version, date and sizes from the GitHub API when the visitor's browser can reach it.

The tag workflow's `follow` job sees all of this through (`scripts/release.sh --follow <version>`).
It watches the desktop run and reruns its failed jobs, twice at most, waits for the PyPI upload, and
checks that the release is published with its 11 assets and that PyPI serves the version. A desktop
run that still fails stops it there, unless the release is published all the same: the release
waits for the installers, and a failed check of the app's own code does not hold it back. Its run
on `main` passes only when the release is out. `scripts/release.sh --check <version>` makes that
last check from any computer that has `gh` and `curl`. When the run fails after the tag is made,
"Re-run failed jobs" on it follows the build again, starting the desktop workflow if no run of it
exists; a release that is already published is never built a second time. When it fails before the
tag is made, run the tag workflow by hand on `main`.

## Updates

Check for Updates, in the shell's command palette, asks the Tauri updater: it reads the latest
release's `latest.json`, says through a native dialog whether a newer version is published, and on
Install downloads that release's `Hertzforge-macOS-<Arch>.app.tar.gz`, verifies it against the
public key in `desktop/tauri.conf.json` (`plugins.updater.pubkey`), replaces the app and relaunches.
From Install to the relaunch the shell shows a bar over the window: the megabytes downloaded of the
archive's size, then installing, then relaunching.
Only when asked, never at startup. The archive is the signed, stapled app
the same run notarized, tarred after signing and signed again with the updater's key by
`tauri signer sign`; `desktop/packaging/updater_manifest.py` writes the manifest beside it.

The updater's key pair is made once by the maintainer, from their own terminal, and no agent handles
the private half:

```bash
npm --prefix desktop exec -- tauri signer generate -w ~/.tauri/hertzforge.key
```

The public key it prints goes in `desktop/tauri.conf.json` as `plugins.updater.pubkey`; the private
key's file contents and its password go in the `release` environment as
`TAURI_SIGNING_PRIVATE_KEY` and `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`. Until they are set, a release
carries images and no update archive, and Check for Updates says no update is published. An app can
only update to a release made after its own, so the first release with the key set is the one every
later app updates from.

## Not Done Yet

- The Windows and Linux installers are built by CI and have not been installed and run.
- The file associations are configured and not yet tried from an installed app on any system. On
  Windows and Linux, opening a file while the app runs starts a second copy of the app with
  services of its own (there is no single-instance handling yet). On Linux the `.hforge` type is
  named by a MIME type no package declares yet.
- On macOS the File menu has Open, Import, Save and Save As; on Windows and Linux, which have no menu
  bar yet, those are buttons in the top bar. They use the native dialogs. Files dropped on the
  window, or pasted, are imported into the open project by their paths, as Import does; a `.hforge`
  or `.vdyn` project or a run's `run.json` opens in its place instead, after asking when that loses
  unsaved changes, and a `.mat` or HDF5 file opens only into a project that holds nothing yet
  (`capabilities/main.json` grants the main window its events and the two dialogs; the display
  windows get nothing).
- Windows on Arm.
- Updates on Windows and Linux: the updater is wired for the macOS app only.
