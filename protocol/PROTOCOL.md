# VM agent protocol, version 1

One set of operations, two encodings: HTTP and stream frames. Both the MCP server and the VM agent implement this file.

| Operation | HTTP | Stream |
|---|---|---|
| health | `GET /health` | `op: "health"` |
| exec | `POST /exec` | `op: "exec"` |
| put | `PUT /files?path=...` | `op: "put"` |
| get | `GET /files?path=...` | `op: "get"` |
| copy | `POST /files/copy` | `op: "copy"` |
| desktop | `GET /desktop` | `op: "desktop"` |
| close | `POST /desktop/close` | `op: "close"` |

Which channel uses what:

- **Network**: HTTP or HTTPS.
- **Serial port, named pipe, Unix socket, TCP serial port, vsock** (later Hyper-V sockets):
  stream frames, spoken directly by the MCP server and the agent. There is no bridge program.
- **Guest tools** (PowerShell Direct, vmrun, VBoxManage guestcontrol, QEMU guest agent): the
  one-shot command below, which carries one HTTP request and response in files.
- **Shared folder**: only for put and pull. The data passes through the folder and `copy` moves it
  to or from the real path; the request itself uses one of the channels above.

## Operations (same for both encodings)

- **health** returns JSON `{"status": "ok", ...}`. The agent adds `version`, `os`, `arch`, `hostname` and
  `hypervisor` (strings, possibly empty), which the host shows the LLM; a host must not require them.
  `"desktop": true` means the agent can run programs on a signed-in user's desktop (see
  [Desktop helper](#desktop-helper-windows)). Send `session`, `desktop` or `close` only to an agent
  that reports it: an older agent ignores an unknown field and would run the command in the service.
- **exec** takes JSON `{"command": str, "cwd": str|null, "timeout_s": number}` and returns JSON
  `{"exit_code": int|null, "stdout": str, "stderr": str, "timed_out": bool, "truncated": bool}`.
  - The command runs in the default shell: `/bin/sh -c` on Linux, `cmd.exe /d /s /c` on Windows.
  - Bytes that are not valid UTF-8 are replaced, not refused.
  - A command that fails is still status 200. `exit_code` is null if it was killed on timeout.
  - Optional `"open_windows": [str]`, only on a timeout: the visible windows of the command's
    processes just before the kill, each as `program.exe: title`, then its text and `[Buttons]` in the
    dialog's own order (a task dialog gives only its title and buttons). A Windows agent that runs
    as a service has an invisible desktop, so a dialog there (a "cannot find" box, an installer
    without `/quiet`) waits for an answer until the timeout. Absent when there are none, and on Linux.
  - Optional `"interpreter": str` (python3, bash, powershell...): `command` is then source code, run
    from a temporary file that the agent deletes afterwards.
  - `timeout_s` defaults to 60. Over the agent's maximum (3600 by default) is 400.
  - Optional `"session"`: where the command runs. Absent or `"service"`: in the agent's own account,
    as above. `"desktop"`: in the session of the one signed-in user, through the desktop helper; 409
    if nobody or more than one user is signed in. A number: that Windows session id, as `desktop`
    lists it.
  - Optional `"detach": true`, only with a desktop session: for a program that stays open. The
    command's output goes to `NUL`. The agent answers when one of its processes shows a window, when
    it exits, or at `timeout_s`, whichever is first, and reaching `timeout_s` does not kill it. If it
    is still running, the answer adds `"handle": str` (never given twice), `"pid": int` and
    `"windows": [str]` in the `open_windows` format, possibly empty; `exit_code` is null and
    `timed_out` false. A program that has exited is answered as without `detach`. A console
    program shares the command's hidden console, so it needs `start "" program` for a window.
- **put** takes raw bytes and returns JSON `{"bytes": int, "sha256": hex}`. Write to a temporary
  file beside the target and rename it when complete, so an interrupted put leaves nothing behind.
  The parent folder must exist, otherwise 404.
  Optional flag `executable`, off by default: `&executable=true` in the HTTP query, or
  `"executable": true` in the `seq` 0 stream header. On Linux it adds the execute permission wherever
  the file is readable, and the put fails with 403 if that cannot be done. Windows ignores it.
- **get** returns raw bytes. In HTTP the `X-Content-SHA256` header carries the hex digest.
- **copy** takes JSON `{"src": str, "dst": str}`, both paths inside the guest, and returns JSON
  `{"bytes": int, "sha256": hex}`. It overwrites `dst`, in the same way as put. It takes the
  optional `"executable": true` too.
- **desktop** takes no body and returns JSON
  `{"sessions": [{"id": int, "user": str, "state": str, "helper": bool, "programs": [...]}]}`:
  the Windows sessions that have a signed-in user, whether someone is looking at them (`state` is
  `active` or `disconnected`), and whether a helper runs there. A program started in a disconnected
  session runs, but nobody sees it until the user reconnects. Each program is
  `{"handle": str, "pid": int, "command": str, "windows": [str]}`, for the detached programs that
  still run. It never starts a helper.
- **close** takes JSON `{"handle": str|null, "grace_s": number}` and ends detached programs: the
  one with that handle, or with `null` all of them, after which every helper exits.
  - First it asks: each visible top-level window of the program's processes gets `WM_CLOSE`, as if
    its X were clicked. Whatever still runs after `grace_s` (default 5, at most 60; 0 skips asking)
    is killed with the rest of its job.
  - Returns `{"programs": [{"handle": str, "how": str, "exit_code": int|null, "windows": [str]}]}`,
    and with `null` possibly `"errors": [str]`, one per session whose helper could not close
    everything; the other sessions are closed all the same.
    `how` is `exited` (it closed when asked), `killed`, or `gone` (it had already exited). `windows`
    lists, in the `open_windows` format, what was still open when it was killed, such as a "save
    changes?" prompt.
  - If a helper does not answer within `grace_s` + 10 seconds, the agent ends its task (see
    [Lifetime](#lifetime)), which ends every helper, and lists every program it knew of as `killed`.
    A host that disconnects or gives up first ends nothing.
  - An unknown handle is 404.
- All paths must be absolute, otherwise 400.
- A JSON body (exec, copy, close) may be at most 4 MiB, otherwise 413. A program's source code sent
  with `interpreter` counts, so a larger one goes in with put.
- A file in an answer is never larger than the agent's `max_file_bytes` (1 GiB unless its config
  says otherwise), and a command's result holds at most `max_output_bytes` (1 MiB) of each stream,
  which JSON can make up to six times as long. A host sets limits of its own and stops reading at
  them: the agent is in the guest, and the guest is not trusted.
- **Errors** use HTTP status numbers in both encodings, with JSON `{"error": str}`:
  400 bad request, 401 bad token, 403 permission denied, 404 no such file or handle,
  409 no such desktop (nobody signed in, several users and no session id, or the helper did not
  start), 413 too large, 429 too many commands at once, 500 anything else, 501 no desktop on this
  guest (Linux, or the helper task is not installed). An unknown operation, or an HTTP method and
  path that name none, is 400.
- The token goes with every request: `Authorization: Bearer <token>` in HTTP, `token` in a stream.
  Never log it and never put it in an error.

## Stream frames

All integers are unsigned 32-bit big-endian.

```
"VMA1" | header_len | body_len | header (UTF-8 JSON) | body (raw bytes) | crc32
```

`crc32` is the zlib/PNG CRC-32 of everything between the magic and the crc (both lengths, header,
body). `header_len` is at most 16384 and `body_len` at most 65536.

Request frame header:

```json
{"v": 1, "id": "9f2c...", "op": "put", "token": "...", "path": "/tmp/a.bin", "seq": 0, "more": true}
```

- `id` is random per request. `path` is only for put and get.
- `op`, `token`, `path` and `executable` are on the first frame (`seq` 0) only.
- Body: the JSON for exec, copy and close, file bytes for put, empty for health, get and desktop.
- Send a frame in writes of at most 16 KiB. One 64 KiB write did not get through a tested vsock
  device. The host splits every stream write this way, and the agent does on Linux.

Frames carry no total length. So an agent that cannot send all of a file, because it cannot be read or got
shorter meanwhile, never sends a frame with `more: false`, and the host times out.

A frame with `more: true` never has an empty body, in either direction. A host treats one in an
answer as an error: empty frames could otherwise go on without end and never reach its size limit.

Response frame header (the body is exactly what the HTTP response body would be):

```json
{"v": 1, "id": "9f2c...", "status": 200, "seq": 0, "more": false}
```

Ack frame header, with an empty body:

```json
{"v": 1, "id": "9f2c...", "ack": 0}
```

## Stream rules

1. **Large bodies** are split over frames with `seq` 0, 1, 2... and `more: true` on all but the last.

   **The sender sizes each frame to the speed of the line.** A frame has to arrive within the 30 seconds
   of rule 7, and a full one takes 68 seconds at 9600 baud. So the first body is at most 4096 bytes. Each
   later one is at most what the fastest frame so far would carry in 5 seconds, from the start of sending
   it to its ack, but never less than 4096 nor more than 65536. Receivers accept any size. A sender that
   always fills its frames, as the server and the agent did up to 0.2.1, needs about 38400 baud for a
   body of more than one frame. Requests to the desktop helper may always be full frames, because its
   pipe is never slow.
2. **Acks.** The receiver acks every frame that has `more: true`; the sender waits for that ack
   before the next frame. This is the flow control, so a slow serial port is never overrun.
   The last frame is not acked: the response answers a request, and nothing answers a response.
3. **Early errors.** The agent may send an error response instead of an ack. The host then stops
   sending. Check the token on `seq` 0, before accepting any data and before rule 4: a request with
   a bad token gets 401 and changes nothing, so the request in progress goes on.
4. **One request at a time** per channel. A `seq` 0 request with a new `id` means the host gave up
   or restarted: drop any half-received request (delete its temporary file) or half-sent response,
   and kill the running command.
5. **Stale frames.** Ignore frames whose `id` is not the current one. A serial port left in terminal
   mode echoes what it is sent, so the host ignores frames that have `op`, and the agent frames that
   have `status`.
6. **Resync.** Skip bytes until the magic. On an oversized length, bad CRC or bad JSON, step past
   that magic and search again in the bytes already read. If a frame is incomplete and no byte arrives
   for 15 seconds, treat it as bad in the same way.
7. **Ack timeout** is 30 seconds; then drop the transfer. Nothing is resent, because an exec must
   not run twice.

   Both limits are long because a virtual serial port can pause. VirtualBox 7.2 on a Windows host with
   Hyper-V delivered everything it was sent to a Linux guest, but in bursts, with silences of up to
   7.5 seconds in the middle of a frame. Waiting longer costs nothing until bytes really are lost.
8. The host waits `timeout_s` + 15 seconds for an exec response. The agent drops a put whose host
   sends nothing for 30 seconds between frames, with 400.
9. A closed channel (pipe client gone) is normal. The agent goes back to waiting for a request.

## Vsock

For Linux guests on KVM/QEMU. The agent listens on a vsock port, 8765 by convention, and the host
connects to (guest CID, port). Each connection is one channel with the stream frames above; up to 32
can be open at once. The agent closes a connection from any CID but the host's (2) without reading it.
It also closes a connection that has sent no request with the right token within 10 seconds of
connecting. A host therefore connects when it has a request to send, not before.

Any user of the host can open these connections, so the 32 must not be theirs to keep. When 32 are
open and one more arrives, the agent closes the one that has waited longest without sending the
token, and takes the new one. Only when all 32 have sent the token is the new one refused. A
connection that has sent the token is never closed to make room.

What this does not stop: a program on the host that opens connections faster than the host sends
its first request can get the host's new connection closed before that request is read. The request
then did not run. The host cannot tell that from any other lost connection, and reports it as one.

## Desktop helper (Windows)

The Windows agent is the service `vm-agent`, running as LocalService (or LocalSystem, with
`-FullControl`) in session 0, whose desktop nobody sees. To show a program to a signed-in user, the service has a second
copy of itself, the helper, run in that user's session as that user, and passes it the requests that
name a desktop session. `docs/hyperv.md` has the tests the design is based on.

It is off unless installed, because it lets whoever holds the agent's token act as any user who signs
in. The helper runs without elevation, but on Windows Server the built-in Administrator has no UAC
filtering, so a helper in that account is a full administrator.

### Start

`install.ps1 -Desktop` registers the task `\vmmcp-desktop-helper`, in the root folder:

- Action `"<install folder>\vm-agent.exe" desktop-helper`, with no other arguments.
- Principal: the group `BUILTIN\Users` (S-1-5-32-545), logon type 4 (group), run level limited. It
  runs only in a session where a member is signed in, as that member, active or disconnected.
- No time limit. Multiple instances: parallel. "Ignore new" applies to the whole task, not to each
  session, so a helper in one session would block the start in another. The service keeps to one
  helper per session itself (see the hello).
- Security descriptor `D:(A;;FA;;;BA)(A;;FA;;;SY)(A;;GRGX;;;<service SID>)`: administrators and
  SYSTEM own it, and the agent's service may read, run and end it, nothing more. The service SID is
  `NT SERVICE\vm-agent`, which `install.ps1` turns on with `sc sidtype vm-agent unrestricted`. It is
  not LocalService: other services run as that account, and could start helpers for themselves. For
  the same reason only the service SID, not LocalService, may read the agent's folder and token.

`health` reports `"desktop": true` when the agent finds this task. On a request for a session that
has no helper:

1. The agent lists the sessions and their users (`WTSEnumerateSessions`, `WTSQuerySessionInformation`).
   It never takes the user's session from `WTSGetActiveConsoleSessionId`: in a Hyper-V enhanced
   session or over Remote Desktop the user is not on the console, and that call names an empty one.
   No signed-in user, or several and no session id: 409.
2. It starts the task in that one session with the Task Scheduler API (the agent runs it through
   PowerShell's `Schedule.Service` object):
   `IRegisteredTask::RunEx(params=null, flags=TASK_RUN_USE_SESSION_ID (4), sessionID=N, user=null)`.
   Never `schtasks /run` or `Run`, which start a helper in every session with a signed-in member.
   `RunEx` fails with `E_INVALIDARG` (0x80070057) for a session without a user and
   `ERROR_FILE_NOT_FOUND` (0x80070002) for a session that does not exist: both are 409.
3. It waits up to 15 seconds for that session's hello on the pipe; otherwise 409.

A start with nobody signed in reports success and does nothing: the task stays ready and no instance
is queued for a later sign-in. That is why step 1 comes first.

### Pipe

- The service creates `\\.\pipe\vmmcp-desktop` when it starts, with `FILE_FLAG_FIRST_PIPE_INSTANCE`
  and `PIPE_REJECT_REMOTE_CLIENTS`. Its access list is `D:P(A;;GA;;;OW)(A;;0x12018b;;;IU)`:
  the owner (the service's account) may do anything; INTERACTIVE (S-1-5-4) may read
  and write (`FILE_GENERIC_READ | FILE_WRITE_DATA | FILE_WRITE_ATTRIBUTES`) but not create an instance
  of its own, since `GENERIC_WRITE` would include `FILE_CREATE_PIPE_INSTANCE`. The helper opens the
  pipe with exactly those rights. The descriptor names the service's own account as owner (`O:` and
  its SID): without it, LocalSystem's objects belong to Administrators. If the name is taken,
  someone else holds it: the agent logs that and works without a desktop (`health` omits `desktop`).
- The helper connects as a client. Before it sends anything, it checks that the pipe's owner is
  LocalService (S-1-5-19) or LocalSystem (S-1-5-18), that its server runs in session 0
  (`GetNamedPipeServerSessionId`), and that its server is the running `vm-agent` service:
  `GetNamedPipeServerProcessId` must equal the process id that the service manager gives for it
  (`QueryServiceStatusEx`, which any signed-in user may call). The owner alone would not do, since
  many services share those accounts. Otherwise it exits.
- Stream frames as in [Stream frames](#stream-frames) and the stream rules, without the token: both
  ends know each other from the system. The bearer token never reaches the helper.
- **Hello.** The helper's first frame is a request with `op: "hello"` and the body
  `{"session": int, "user": str, "pid": int, "version": str}`. Once it has read that frame (Windows
  refuses to impersonate a pipe client before any data is read), the service impersonates the client
  (`ImpersonateNamedPipeClient`) and checks `GetNamedPipeClientSessionId`. It refuses with 403, then
  closes, unless the client's token has that user and session, the session is not 0, the version
  equals its own, and no other helper (another `pid`) is connected for that session, except one that
  is exiting after a `close` of everything, which the new one replaces. Otherwise it
  answers 200 with `{"idle_s": number, "max_timeout_s": number, "max_output_bytes": int, "max_execs":
  int}`: the helper has no config file and takes the service's limits.
- After the hello, the service sends requests (`exec`, `desktop`, `close`) and the helper answers
  them, one at a time per connection.
- The helper keeps one idle connection. When a request arrives on it, the helper opens another, with
  its own hello, before it runs the request, so a `close` can arrive while a command runs. At most
  `max_execs` + 1 connections. The service may drop a connection to abandon a request; the helper then
  kills that request's command and opens a new connection.
- Handles are the helper's own numbers. The service gives the host `<session>-<tag>-<number>`, such
  as `2-5f0c1a9e-1`, and passes the number back to that session's helper. The tag is random for each
  helper, because the next helper numbers from 1 again: an old handle is then 404, never another
  program.

### Running

- Windows gives the helper, a console program, a console window when the task starts it. The helper
  hides and frees it at once: nobody reads it, and closing it would end the helper and its programs.
- `exec` runs as without a session, with the user's environment and, when `cwd` is null, the user's
  profile folder. An `interpreter` file goes in the user's temporary folder.
- Every command gets its own job object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, and the helper
  holds its handle. A detached program lives as long as any process of its job runs. Without
  `detach`, whatever the command leaves running is ended when it returns: `start "" notepad` needs
  `detach`.
- Its windows are found as for `open_windows`. In a user's session `IsWindowVisible` works too.
- A program that hands its work to a process outside the job escapes it: a Store app such as the
  Windows 11 Calculator, or one that passes its file to a copy that already runs. Its job empties
  before a window shows, so `detach` answers as for a command that ended, and no handle reaches that
  window.

### Lifetime

Nothing the helper started outlives it, and the helper never outlives the service:

- `close` with `null`: the helper closes its programs as described, answers, and exits, opening no
  more connections. The service counts it as gone from then on, so the next request starts a new
  helper at once, and the next hello for that session is the new helper's.
- Idle: no program and no request for 600 seconds: it exits.
- The pipe breaks, because the service stopped or restarted: it exits. The kill-on-close jobs end
  its programs.
- The user signs out: Windows ends the helper and its jobs with it. The service sees the pipe close
  and forgets that session's programs. The agent itself cannot sign anyone out (`logoff` as
  LocalService is access denied), and must not try.
- A helper that does not answer: the agent runs `schtasks /end /tn \vmmcp-desktop-helper`, which the
  descriptor allows. It ends the helpers of every session, and their jobs take their programs.

### Not tested yet

- Ending one session's helper through its `IRunningTask::Stop`, which would spare the other sessions.
- Two users active at the same time: in the tests, one of the two sessions was disconnected.

## One-shot command (guest tools)

```
vm-agent oneshot -in REQ -out RESP [-rm-in] [-b64] [-config FILE]
```

- REQ holds one complete raw HTTP/1.1 request, with `Content-Length` and the bearer token. RESP gets
  one raw HTTP/1.1 response. With `-b64` both files are base64.
- With `-rm-in`, which hosts always pass, REQ is deleted even if it cannot be parsed, because it holds
  the token: as soon as it is read, or for a request over 8 MiB (a large put) when it is answered.
- `-config` defaults to the path the installer uses, so hosts leave it out.
- RESP is written under a temporary name (`.vm-agent-*.tmp`) and renamed. The host deletes it.
- The host names REQ and RESP `vmmcp-` and random hex digits, with `.req` and `.resp`; parts of a
  request that it joins in the guest are `REQ.p00000` and so on. A host that gave up, after a
  timeout or a cancelled call, never comes back for its answer. So before it reads REQ, the agent
  deletes from the folders of REQ and RESP every file that is more than a day old and named
  `vmmcp-*.req`, `vmmcp-*.req.p*`, `vmmcp-*.resp` or `.vm-agent-*.tmp`. It deletes files only, never
  links or folders.
- Exit code 0 whenever RESP was written, including for an HTTP error status.

## Serial port settings

Raw mode, 8 data bits, no parity, 1 stop bit, no echo, no flow control, 115200 baud (virtual ports
ignore the speed). No login console (`getty`) may use the same port.

With no flow control, bytes that arrive while the guest's input buffer is full are lost, and the frame
with them fails its CRC. A Windows agent asks for a 1 MiB input buffer (`SetupComm`): with the default,
a Windows Server 2025 guest on Hyper-V dropped bytes in every 1 MiB put. Bytes can also be lost before
they reach the guest: in tests on a busy Hyper-V host, about 4,000 bytes of some 1 MiB puts never did.

## Test vector

A health request with header `{"v":1,"id":"01","op":"health","token":"t","seq":0,"more":false}`
and an empty body is this frame, in hex:

```
564d413100000040000000007b2276223a312c226964223a223031222c226f70
223a226865616c7468222c22746f6b656e223a2274222c22736571223a302c22
6d6f7265223a66616c73657d97502b10
```
