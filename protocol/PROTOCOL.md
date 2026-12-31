# VM agent protocol, version 1

One set of operations, two encodings: HTTP and stream frames. Both the MCP server and the VM agent implement this file.

| Operation | HTTP | Stream |
|---|---|---|
| health | `GET /health` | `op: "health"` |
| exec | `POST /exec` | `op: "exec"` |
| put | `PUT /files?path=...` | `op: "put"` |
| get | `GET /files?path=...` | `op: "get"` |
| copy | `POST /files/copy` | `op: "copy"` |

Which channel uses what:

- **Network**: HTTP or HTTPS.
- **Serial port, named pipe, Unix socket, TCP serial port, vsock** (later Hyper-V sockets):
  stream frames, spoken directly by the MCP server and the agent. There is no bridge program.
- **Guest tools** (PowerShell Direct, vmrun, VBoxManage guestcontrol, QEMU guest agent): the
  one-shot command below, which carries one HTTP request and response in files.
- **Shared folder**: only for put and pull. The data passes through the folder and `copy` moves it
  to or from the real path; the request itself uses one of the channels above.

## Operations (same for both encodings)

- **health** returns JSON `{"status": "ok", ...}`. Extra fields are allowed (`version`, `os`).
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
- All paths must be absolute, otherwise 400.
- **Errors** use HTTP status numbers in both encodings, with JSON `{"error": str}`:
  400 bad request, 401 bad token, 403 permission denied, 404 no such file,
  413 too large, 429 too many commands at once, 500 anything else.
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
- `op`, `token` and `path` are on the first frame (`seq` 0) only.
- Body: the JSON for exec and copy, file bytes for put, empty for health and get.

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
2. **Acks.** The receiver acks every frame that has `more: true`; the sender waits for that ack
   before the next frame. This is the flow control, so a slow serial port is never overrun.
   The last frame is not acked: the response answers a request, and nothing answers a response.
3. **Early errors.** The agent may send an error response instead of an ack. The host then stops
   sending. Check the token on `seq` 0, before accepting any data.
4. **One request at a time** per channel. A `seq` 0 request with a new `id` means the host gave up
   or restarted: drop any half-received request (delete its temporary file) or half-sent response,
   and kill the running command.
5. **Stale frames.** Ignore frames whose `id` is not the current one. The host also ignores frames
   that have `op`, because a serial port left in terminal mode echoes its own requests.
6. **Resync.** Skip bytes until the magic. On an oversized length, bad CRC or bad JSON, step past
   that magic and search again in the bytes already read. If a frame is incomplete and no byte arrives
   for 2 seconds, treat it as bad in the same way.
7. **Ack timeout** is 10 seconds; then drop the transfer. Nothing is resent, because an exec must
   not run twice.
8. The host waits `timeout_s` + 15 seconds for an exec response.
9. A closed channel (pipe client gone) is normal. The agent goes back to waiting for a request.

## Vsock

For Linux guests on KVM/QEMU. The agent listens on a vsock port, 8765 by convention, and the host
connects to (guest CID, port). Each connection is one channel with the stream frames above; several can
be open at once. The agent closes a connection from any CID but the host's (2) without reading it.
Send a frame in writes of at most 16 KiB, because one 64 KiB write did not get through a tested device.

## One-shot command (guest tools)

```
vm-agent oneshot -in REQ -out RESP -rm-in [-b64]
```

- REQ holds one complete raw HTTP/1.1 request, with `Content-Length` and the bearer token. RESP gets
  one raw HTTP/1.1 response. With `-b64` both files are base64.
- REQ is deleted as soon as it is read, even if it cannot be parsed, because it holds the token.
- RESP is written under a temporary name and renamed. The host deletes it.
- Exit code 0 whenever RESP was written, including for an HTTP error status.

## Serial port settings

Raw mode, 8 data bits, no parity, 1 stop bit, no echo, no flow control, 115200 baud (virtual ports
ignore the speed). No login console (`getty`) may use the same port.

With no flow control, bytes that arrive while the guest's input buffer is full are lost, and the frame
with them fails its CRC. A Windows agent asks for a 1 MiB input buffer (`SetupComm`): with the default,
a Windows Server 2025 guest on Hyper-V dropped bytes in every 1 MiB put.

## Test vector

A health request with header `{"v":1,"id":"01","op":"health","token":"t","seq":0,"more":false}`
and an empty body is this frame, in hex:

```
564d413100000040000000007b2276223a312c226964223a223031222c226f70
223a226865616c7468222c22746f6b656e223a2274222c22736571223a302c22
6d6f7265223a66616c73657d97502b10
```
