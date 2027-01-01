# How the Windows desktop helper was worked out

The design is "Desktop helper" in [`protocol/PROTOCOL.md`](../protocol/PROTOCOL.md#desktop-helper-windows);
this page is the evidence behind it. Every step ran on the Windows Server 2025 guest of the
[Hyper-V setup](hyperv.md#3-windows-guest), on 2026-12-31.

## A helper in the user's session

A LocalService service cannot start a process in another session, but it can start a scheduled task
that does. Tested on the Server Core guest with Administrator signed in through Virtual Machine Connection (enhanced session, session 2):

1. As Administrator, register a task with principal group `BUILTIN\Users`, no elevation, and the
   security descriptor `D:(A;;FA;;;BA)(A;;FA;;;SY)(A;;GRGX;;;LS)`, so LocalService may read and run
   it and nothing more. `RegisterTaskDefinition` with logon type 4 (group) takes the descriptor.
2. From the agent, as LocalService: `schtasks /run /tn \vmmcp-desktop-test` succeeded.
3. The task ran as `VMMCP-WIN\Administrator` in session 2 and its Notepad appeared on that screen.
4. LocalService could not end that Notepad directly (`taskkill`: access denied), so the task now
   runs a wrapper in the session. The wrapper starts the program inside a job object with
   `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, so the program dies with the wrapper however the wrapper
   ends. The wrapper sits where only administrators can change it; LocalService may write only a
   `stop` file in a control folder, and read the wrapper's status file there.
5. Polite close: the agent wrote `stop`; the wrapper sent the program `WM_CLOSE` (`CloseMainWindow`,
   killing the job if it is still there after 5 s), and Notepad closed within a second.
6. Hard close: the agent ran `schtasks /end /tn \vmmcp-desktop-test`, which the same descriptor
   allows. Task Scheduler killed the wrapper and the job took Notepad with it.

## Probing the open points

The design built on this uses a pipe in place of the stop and status files, and is now built as
`vm-agent desktop-helper` and `install.ps1 -Desktop`. Its open points were first tested with a probe
task (same principal and descriptor) that logs its user and session and connects to a test pipe that
the agent created as LocalService, allowing only LocalService and INTERACTIVE:

7. LocalService lists sessions and their users: `query session`, `WTSEnumerateSessions` and
   `WTSQuerySessionInformation` all worked. `WTSGetActiveConsoleSessionId` returned 1, the empty
   console, while the user was in session 2 over the enhanced session.
8. Pipe, with Administrator and then a standard user `vmmcp-std` as the client: both read the pipe's
   owner (S-1-5-19), the server's session (0) and process id. The service read the client's session
   and impersonated it as that user, but only after reading data from the pipe; before, Windows
   refuses. The probe confirmed that the built-in Administrator's token is elevated.
9. Two users (vmmcp-std active on the console, Administrator disconnected): one `schtasks /run` of a
   parallel task started an instance in both sessions. With "ignore new", one start ran in one session
   only, and a start for the other was ignored while it ran: the policy is per task.
   `RunEx(..., TASK_RUN_USE_SESSION_ID, N)` from LocalService started exactly one instance in session
   N. A session without a user gave `E_INVALIDARG`; a session that does not exist,
   `ERROR_FILE_NOT_FOUND`.
10. Nobody signed in: `schtasks /run` and `RunEx` without a session reported success and did
    nothing; the task stayed ready with no queued instance. `logoff 2` as LocalService: access denied.

## The built helper

The built helper was then tried through the MCP server's own code, with Administrator signed in over
the enhanced session (session 3), first with the agent as LocalService and then as LocalSystem:

11. The first desktop command started the helper and answered in about a second, as that user, in
    their profile folder. A hidden `ping` that a command left running without `detach` was gone once
    the command returned. A detached `ping` with no window got a handle at its 3-second timeout and
    kept running; a detached Notepad got a handle in 0.2 s with its window named. `close` with a
    grace period closed Notepad (exited, code 0); with none, it killed the ping. An unknown handle
    gave 404. Close-all ended the helper, and the next request started it again.
12. The first LocalSystem try failed with 409: a pipe that LocalSystem creates belongs to
    Administrators (`O:BA`), not SYSTEM, so the helper refused it. The agent now names its own
    account as the pipe's owner, and with that, step 11 passed the same way as LocalSystem.

## After review

A review before pushing found that the helper and the token trusted the LocalService account, which
many Windows services share, and a few close and restart bugs. After the fixes (dev8), on the same
guest:

13. The service runs with its own SID (`SERVICE_SID_TYPE: UNRESTRICTED`); the token and logs belong
    to `NT SERVICE\vm-agent`, and the task grants run rights only to that SID. A scheduled task running
    as LocalService could read neither the token (`TOKEN-DENIED`) nor start the helper
    (`TASK-DENIED`). Before, it could do both. Updating a task kept its old descriptor until
    `install.ps1` set it explicitly.
14. Step 11 again, as LocalSystem and as LocalService. The helper's console window was gone (its
    window title `N/A`). `start "" powershell` with `detach` showed its window and closed politely. A
    request right after close-all started a new helper in under a second, and the first helper's
    handle `3-<tag>-1` was 404 although the new helper also had a program 1.
