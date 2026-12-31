# kingoAssistant

Android voice scheduler backed by a small HomeVoice HTTP server.

The Android app records Korean voice commands, sends WAV audio to the server,
shows AI-proposed schedule changes, and lets the user accept or reject those
changes before they are applied. Text commands use the same schedule pipeline as
voice commands.

## Current Production Endpoint

```text
https://eruin.mooo.com/voice
```

The Android default server URL is:

```text
https://eruin.mooo.com/voice
```

The public nginx route proxies `/voice/` to the Docker service listening on
`127.0.0.1:8001` on the host.

## Repository Layout

```text
app/                         Android app
server/home_voice_server.py  HTTP API, schedule store, STT, AI command shaping
server/docker-compose.yml    Production Docker service definition
server/Dockerfile            Runtime image for the HomeVoice server
server/test_home_voice_server.py
tools/                       Wake-word sample/model helpers
```

Notable local-only files are ignored by git:

```text
local.properties
server/.env
server/123.txt
server/state/
server/logs/
server/recordings/
native/third_party/
voice/
```

## Android App

Package:

```text
com.example.homeassistantvoice
```

Main features:

- Chat, calendar, task, and settings panes.
- One-tap microphone recording and upload.
- Home-screen microphone widget service.
- Pending proposal review band.
- Swipe-to-delete calendar events and tasks.
- Optional TTS response playback.
- Reminder notifications for scheduled events.

The app stores these settings in shared preferences:

```text
server_url
api_key
alarm_minutes
tts_enabled
```

Build output:

```text
app/build/outputs/apk/debug/app-debug.apk
```

This checkout does not include a Gradle wrapper. Build with an installed Gradle
or the Android Studio bundled Gradle setup, using Java 17 and Android SDK 35.

## Server

The server stores schedule state in:

```text
server/state/schedule.json
```

State shape:

```text
calendars.calendar_1
calendars.calendar_2
tasks
proposals
chat_history
updated_at
```

Command flow:

1. Android uploads a 16 kHz mono WAV to `/stt-command`.
2. Docker sends the WAV to a resident `whisper.cpp` server. Direct launches
   use the local Whisper CLI by default.
3. The transcribed text and recent schedule context are sent to the external
   KingoGPT solver mounted at `/app/kingoGPT/kingogpt_api_solver.py`.
4. The solver returns structured JSON such as `propose_add_event`,
   `propose_add_task`, `query_events`, or `question`.
5. Create/delete actions are queued as proposals.
6. The app accepts, rejects, or accepts all proposals.

If the solver is unavailable or returns unusable output, the server falls back
to a conservative local classifier.

## API

Every endpoint, including health, requires:

```text
Authorization: Bearer <HOME_VOICE_API_KEY>
```

Health endpoint:

```text
GET /health
```

Endpoints:

```text
GET    /schedule
POST   /command
POST   /stt-command
POST   /proposal/accept
POST   /proposal/reject
POST   /proposal/accept-all
POST   /event
POST   /task
DELETE /event/{id}
DELETE /task/{id}
```

Text command request:

```json
{"command":"내일 오후 3시에 회의 추가해줘"}
```

Proposal request:

```json
{"proposal_id":"p-20260605123000-abcdef"}
```

WAV upload uses multipart form field:

```text
audio
```

Raw uploads may use `Content-Type: audio/wav` (or `audio/x-wav`). Audio must
be a nonempty, complete 16 kHz mono 16-bit PCM WAV. The total audio request,
including multipart framing, is limited to 10 MiB. Other POST bodies are
limited to 64 KiB and require `Content-Type: application/json` with a JSON
object; `/command` also accepts UTF-8 `text/plain`. All POST requests need a
single valid `Content-Length`; chunked uploads are unsupported. Body uploads
have a 15-second deadline.

Invalid input returns `400`, unsupported media types `415`, and oversized
requests `413`. STT failure returns `502`, STT timeout `504`, and audio with
no recognized speech `422`, without adding schedule history or proposals.
Only one voice/text command runs at a time because the AI solver shares a
session; overlapping commands return `503` and may be retried. Schedule reads
and manual edits remain available. AI failures keep the local fallback and
report `kingogpt_error`; AI create/delete responses always require proposal
approval.

## Production Deploy

### Antislop reply detection

The server detects stock LLM wording in the finalized assistant reply for both
`/command` and `/stt-command`, before returning `response` for Android TTS.
Set these environment variables (also forwarded by Docker Compose):

| Variable | Default | Behavior |
| --- | --- | --- |
| `ANTISLOP_MODE` | `detect` | `off`, `detect`, or `enforce` |
| `ANTISLOP_THRESHOLD` | `50` | Finite nonnegative weighted hits per 1,000 words; enforcement uses strictly greater than |

`detect` preserves the reply and adds an `antislop` JSON annotation containing
matches, original character offsets, weights, word count and `slop_index`.
Numeric summaries are also available through the Python logger at INFO level;
reply contents and matched phrases are not logged. `off` skips list loading,
scoring, annotations and regeneration, including threshold parsing.

`enforce` makes at most one request to rewrite only the reply's message, with
an instruction listing the matched text to avoid. It accepts a nonblank valid
message only if its score improves, and retains the original on failure,
timeout, invalid output or a non-improvement. Actions, titles, dates and other
structured fields cannot be changed by this rewrite. The final message is saved
once in history and proposals; `ai_raw` keeps the initial model output.

The device/command lock is released before finalization. A separate solver
reservation serializes the shared session throughout the rewrite, so overlapping
commands still return `503`, and health/manual schedule routes remain available.
There is no extra timeout window: the rewrite uses only what remains of the
initial solver's `--kingogpt-timeout + 30s` subprocess budget, and is skipped
when less than one second remains. STT timeout behavior is unchanged.

The detector is stdlib-only and scans all literal patterns together. Vendored
English words, phrases, regexes, license and source revision are under
`server/antislop_data/`; see its README to add a Korean data pack. English lists
usually score Korean replies zero and can flag ordinary English words. This is
a local detection/rewrite heuristic. Antislop's inference-time backtracking
sampler requires control over token generation, which the external LLM API does
not expose; it is not used here.

Run the offline detector benchmark with `python3 server/benchmark_antislop.py`.

Expected host paths:

```text
/home/eruin/project/home_voice_server
/home/eruin/project/kingoGPT
/srv/storage/home_voice_recordings
```

The HomeVoice compose service mounts the app repository at:

```text
/app/home_voice_server
```

and mounts the external KingoGPT checkout at:

```text
/app/kingoGPT
```

Deploy or restart on the server:

```bash
ssh eruin@192.168.0.3
cd /home/eruin/project/home_voice_server/server
docker compose up -d --build
docker compose logs -f home-voice-server
```

Verify:

```bash
curl -H "Authorization: Bearer ${HOME_VOICE_API_KEY}" https://eruin.mooo.com/voice/health
docker compose -f /home/eruin/project/home_voice_server/server/docker-compose.yml ps
```

## Required Secrets

Create `/home/eruin/project/home_voice_server/server/.env` on the server:

```text
HOME_VOICE_API_KEY=replace-me  # antislop: ignore -- Documented placeholder; supply a private deployment key.
```

Use a strong random key containing printable ASCII without spaces. A missing
or whitespace-only key is fatal even on loopback. Update health probes to send
the key. Docker Compose reads `server/.env`; direct Python launches require
exporting the variable in the process environment (Python does not load `.env`).

The default direct launch also requires a readable Whisper model and an
executable Whisper CLI. Use `--model` and `--whisper-exe` for custom paths, or
set `HOME_VOICE_WHISPER_URL` (equivalent to `--whisper-url`) to a private
`whisper-server` HTTP inference endpoint. Both timeout options must be positive.
Corrupt schedule JSON stops startup: preserve the
file and restore a valid backup rather than deleting personal schedule data.
Schedule saves use atomic file replacement and roll back failed changes in
memory. Run only one server process per schedule file and solver profile.

The KingoGPT token cache is provided by the external checkout:

```text
/home/eruin/project/kingoGPT/state/kingogpt_token_cache.json
```

The container runs with:

```text
KINGOGPT_NO_AUTO_REFRESH=1
```

Refresh the KingoGPT token on the host if server responses report missing,
expired, or unauthorized KingoGPT credentials.

## Whisper

Install `whisper.cpp` under:

```text
native/third_party/whisper.cpp
```

Expected Linux defaults:

```text
native/third_party/whisper.cpp/build/bin/whisper-cli
native/third_party/whisper.cpp/build/bin/whisper-server
native/third_party/whisper.cpp/models/ggml-small.bin
```

Docker Compose loads `ggml-small.bin` once in `home-voice-whisper` and waits
for its health check before starting HomeVoice. Whisper's HTTP port is reachable
only on the private Compose network.

Example setup:

```bash
cd ~/home_voice_server/native/third_party
git clone --depth 1 https://github.com/ggerganov/whisper.cpp.git
cd whisper.cpp
make -j8
./models/download-ggml-model.sh small
```

## Tests

Server tests:

```bash
python3 -m unittest discover -s server -v
```

Tests use only the Python standard library, local loopback HTTP, generated
audio, and fake subprocesses; no models, credentials, or external services
are needed.

```powershell
py -m unittest server/test_home_voice_server.py
```

Android build requires Gradle and the Android SDK:

```powershell
gradle assembleDebug
```

## Privacy

Do not commit API keys, `.env` files, KingoGPT token/config/profile data,
recordings, logs, Whisper model binaries, native build outputs, or APK build
artifacts.

## Code antislop

Run `python3 tools/code_antislop.py .` from the repository root; add `--json`
for structured findings. Diagnostics use `file:line:rule:message`; secret
messages contain only the kind, never the literal. Exit status is 1 for error
findings (secrets and stub bodies), 0 for warnings alone or a clean scan, and 2
for invalid arguments/configuration. Python checks use only the standard library;
config and documentation also receive secret checks.

Tune patterns, severities, and path exclusions in `tools/antislop_rules.json`
(or supply `--config FILE`). An inline `# antislop: ignore -- reason` suppresses
findings on that line; put hook suppressions on the function declaration.
Abstract methods and Protocol hooks, license comment blocks, generated/vendor
paths, and the deliberately failing fixtures are excluded by default. The checks
are conservative heuristics, not a proof of correctness or absence of secrets.
Run checker fixtures with `python3 -m unittest discover -s tests -v`.

## 이 서버의 공용 GPU 음성 연결

2026-11-01부터 이 호스트의 사용자 서비스에는 `WHISPER_EXE=/home/eruin/project/voice-gpu/whisper-cli-gpu`가 설정되어 있습니다. 기존 CLI 인자를 받아 공용 Whisper large-v3 전체 모델 CUDA 서비스로 전사합니다. 서버의 CPU Whisper 빌드를 다시 로드하지 않습니다. `home-voice-server.service`는 기존대로 꺼져 있으며, 시작하면 준비된 `voice-gpu.service`를 먼저 시작합니다. Android 음성 합성은 기기에서 수행합니다. 운영 및 검증 기록은 `/home/eruin/project/voice-gpu/README.md`를 확인하세요.
