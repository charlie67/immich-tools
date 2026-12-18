# Immich Auto Stacker

Finds photos that belong together in your Immich library, shows you what it would stack, and stacks them when you apply, or on a schedule.

- **Exposure brackets**: 3, 5 or 9 frames (configurable) shot back to back at different exposures. The RAW frames go into one stack and the JPEG frames into another. The middle exposure is the cover photo.
- **RAW + JPEG pairs**: `DSC01234.ARW` + `DSC01234.JPG` shot at the same moment become one stack. JPEG is the cover by default.
- **Overrides existing stacks**: when a detected group conflicts with existing stacks (for example, old RAW+JPEG pair stacks inside what is really a bracket), those stacks are removed first and the group is stacked properly. Stacks that already match are left alone. The preview shows every stack it would remove and any photo that would end up unstacked.

Nothing changes in Immich until you click **Apply**, unless you turn on scheduled runs in "apply automatically" mode.

## Setup

1. In Immich go to **Account Settings → API Keys** and create a key. Give it these permissions: `asset.read`, `asset.view`, `stack.read`, `stack.create`, `stack.update` and `stack.delete` (or `all`). Optionally `user.read`, so the header shows which account is connected.
2. Run the image from GitHub Container Registry. It's built for amd64 and arm64.

   **Docker Compose:** copy `.env.example` to `.env`, fill in `IMMICH_URL` and `IMMICH_API_KEY`, then:
   ```sh
   docker compose pull && docker compose up -d
   ```
   **Plain Docker** (or Portainer, Unraid and so on, using the same variables):
   ```sh
   docker run -d --name immich_autostack --restart unless-stopped -p 8765:8765 \
     -e IMMICH_URL=https://immich.example.com -e IMMICH_API_KEY=your-key \
     -v ./data:/data ghcr.io/charlie67/immich-tools:latest
   ```
3. Open http://localhost:8765.

If Immich runs in the same compose project, `http://immich-server:2283` works as `IMMICH_URL`. To build the image yourself instead, run `docker compose up -d --build`.

### Persistent data

Everything the tool remembers is kept in `/data` inside the container. Mount a volume there (the compose file uses `./data`):

| File | Contents |
|---|---|
| `settings.json` | Settings saved from the UI |
| `state.json` | Ignored groups, forced stacks, run history, last scheduled run |
| `plan.json.gz` | The last scan, so the Review tab survives restarts and upgrades |

If `/data` isn't writable, the container stops at startup with a message saying so.

### Environment variables

| Variable | Default | |
|---|---|---|
| `IMMICH_URL` | `http://immich-server:2283` | Immich server address (with or without `/api`) |
| `IMMICH_API_KEY` | | **Required** |
| `IMMICH_EXTERNAL_URL` | `IMMICH_URL` | Address your browser uses for Immich, for "open in Immich" links |
| `UI_USERNAME`, `UI_PASSWORD` | | Protect the UI with basic auth |
| `DATA_DIR` | `/data` | Where persistent data is stored |
| `PORT` | `8765` | Port the UI listens on inside the container |

**Every setting on the Settings page can also be set with an environment variable**, named after the setting in capitals: `SCHEDULE_ENABLED`, `SCHEDULE_INTERVAL_MINUTES`, `SCHEDULE_MODE`, `LOOKBACK_DAYS`, `ENABLE_BRACKETS`, `ENABLE_PAIRS`, `OVERRIDE_EXISTING`, `RAW_EXTENSIONS`, `JPEG_EXTENSIONS`, `BRACKET_SIZES`, `BRACKET_MAX_GAP_SECONDS`, `BRACKET_MIN_EV_SPREAD`, `BRACKET_ORDER`, `BRACKET_CAMERAS`, `BRACKET_PRIMARY`, `PAIR_MAX_TIME_DIFF_SECONDS` and `PAIR_PRIMARY` (see `.env.example` for allowed values). A setting given by environment variable wins over the UI and shows as read-only there. Remove the variable to manage it from the UI again. An empty variable counts as not set. An invalid value stops the container at startup with an error naming the variable.

### Without Docker

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
IMMICH_URL=http://your-immich:2283 IMMICH_API_KEY=... .venv/bin/uvicorn autostack.app:app --host 0.0.0.0 --port 8765
```

## Using it

1. **Review**: choose a scan window (in days, 0 = whole library) and click **Scan now**. Groups are listed with thumbnails, the cover photo (★), exposure details and what will happen:
   - *New stack*: none of the photos are stacked yet.
   - *Replace existing*: existing stacks conflict and will be removed first. Photos from those stacks that end up unstacked are listed.
   - *Change cover*: already stacked correctly, but with a different cover photo.
   - *Already stacked*: nothing to do.
2. Tick groups (or **Select all that need action**) and click **Apply**. A confirmation shows exactly what will change.
3. **Ignore** a group to stop it from ever being stacked, including by the schedule. Undo this on the **Overrides** tab.
4. Sort the list by date (newest or oldest first), number of photos, action, type, camera or filename. Your choice is remembered.
5. Sequences that start like a bracket but don't fit appear under "didn't match a bracket". Tick the ones you want, untick any stray frames, and click **Force-stack**. They become *Forced* groups, pre-selected for Apply. Forced stacks are remembered, so later scans and the schedule keep them together instead of splitting them into pairs. Remove one on the **Overrides** tab.

**Schedule** (Settings tab): run every N minutes, either applying changes automatically or only scanning so you can review the plan in the UI. Scheduled runs scan the last *Scan window* days.

## How detection works

**Brackets.** Taking photos close together is required but is never enough on its own. Within each format (RAW and JPEG separately), photos from the same camera at the same focal length are split into runs wherever two frames are more than *Max seconds between frames* (default 1 s) apart. A run is stacked only when it divides exactly into brackets of the configured sizes, and each bracket:
- follows the camera's auto-bracketing order: base exposure, darker, brighter, darker still, brighter still… (exposure is worked out from shutter speed, aperture and ISO, because Immich doesn't store exposure compensation). Step sizes aren't required to match exactly, because EXIF stores rounded values and Program-mode brackets can look 0.5 EV off;
- has all-different exposures spanning at least *Min EV range*;
- optionally, comes from one of the cameras in *Only these cameras*.

Runs that start like a bracket but don't fit are reported instead of guessed at. *Frame order: any* falls back to "any order, evenly spaced", which is looser.

**Pairs.** RAW and JPEG files with the same name (any case) from the same camera, taken within *Max time difference*. Photos already used in brackets are not paired.

## Notes

- Stacking only groups photos. No photo is deleted or modified, and you can unstack anything in Immich.
- Anyone who can reach the UI can stack and unstack your photos. Set `UI_USERNAME`/`UI_PASSWORD` if it's reachable beyond your own machine.
- Needs an Immich version that has the `/api/stacks` endpoints (added in late 2024). Tested against the current API shape using the bundled mock.

## Releases

Both workflows run on a **self-hosted runner with the label `docker`**. `.github/workflows/docker.yml` It runs the tests (inside a Docker build, so the runner needs no Python), then builds a multi-arch image and pushes it to `ghcr.io/<owner>/<repo>`:
- **Every push to `main` is tagged automatically** by `.github/workflows/auto-tag.yml` with the next version: `v0.1.0`, `v0.1.1`, `v0.1.2`… Put `[minor]` or `[major]` in a commit message to bump that part instead (`v0.2.0`, `v1.0.0`), or push a tag like `v2.0.0` by hand to jump ahead. The image is then built for that tag as `:latest`, `:0.1.2`, `:0.1` and `:sha-<commit>`.
- Pull requests are built and tested, not pushed.

Runner requirements: Linux with Docker that the runner user can use (for example, in the `docker` group). Docker must be able to start privileged containers, because building the arm64 image uses QEMU, which `docker/setup-qemu-action` installs. If the runner itself runs in a container, mount the host's Docker socket into it. Register it under **Settings → Actions → Runners → New self-hosted runner** and add the label `docker`. Pull requests from forks are skipped, so outside code never runs on your machine.

The first push creates the package as private. To pull it without logging in, make it public under the repository's **Packages → Package settings**.

## Development

```sh
.venv/bin/python -m unittest discover -s tests -t .          # unit tests
.venv/bin/uvicorn tests.mock_immich:app --port 2299          # fake Immich with sample brackets/pairs/stacks
IMMICH_URL=http://127.0.0.1:2299 IMMICH_API_KEY=x DATA_DIR=/tmp/as .venv/bin/uvicorn autostack.app:app --port 8765
```
