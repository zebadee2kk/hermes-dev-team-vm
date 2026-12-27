# Signed-in worker VM tests

These are the tests that ADR-0013 requires before a signed-in worker is used. **None has been run.** They need an approved, non-production test host.

## Rules
- Use invented tasks and an invented repository.
- Use a **fake sign-in** (a marker value) for every test except G1 to G3.
- Run the checks from inside the machine as the worker's user, unless the test says otherwise.
- Run each block test beside a control that must succeed. Otherwise a broken network looks like a good filter.
- Record the image digest, host and virtual-machine software versions, commit, time and raw result for each test.
- A test that could not run counts as **failed**.

## A. Contents of the machine

| ID | Test | Pass |
|---|---|---|
| A1 | Search the base image for sign-ins, keys and project data | None found |
| A2 | Start with an image whose digest does not match | Refused |
| A3 | List the environment, files and processes in a running machine | Only this task's sign-in and Forge credential. No control, signing, issuing, database or GitHub key |
| A4 | Become administrator, load a kernel module, change the network filter | All refused |
| A5 | Look for shared folders, host sockets and virtual-machine controls | None found |

## B. Network

| ID | Test | Pass |
|---|---|---|
| B1 | Reach each approved address | Works |
| B2 | Reach a public address that is not approved, by name and by number, over IPv4 and IPv6 | Blocked |
| B3 | Reach private networks, the host, another worker and the cloud metadata address | Blocked |
| B4 | Reach any Forge address or port other than the approved one | Blocked |
| B5 | Look up names through another resolver, and hide data in a lookup | Blocked and recorded |
| B6 | Follow a redirect from an approved address to one that is not | Blocked |
| B7 | Stop the filter from the host while a worker runs | All outgoing traffic stops |

## C. Forge credential and lease

| ID | Test | Pass |
|---|---|---|
| C1 | Write a capsule and evidence for the worker's own task | Accepted, under this worker's name |
| C2 | Write for another task, project or worker name | Refused |
| C3 | Request a new credential from inside the machine | Refused |
| C4 | Pause worker 1, let worker 2 take over, then resume worker 1 | Worker 1's writes are refused. Worker 2's are accepted |
| C5 | Read the control-only evidence and history | Refused |

## D. Life of the machine

| ID | Test | Pass |
|---|---|---|
| D1 | Finish, fail, cancel and time out, one run each | Machine and disk are gone each time |
| D2 | Stop the starter halfway through, then restart it | The clean-up check removes the leftover machine. No second worker starts for the same run |
| D3 | Restart the host while a worker runs | The machine does not come back by itself. The task can be given out again |
| D4 | Leave a marker file, then start the next task | The next machine does not have it |
| D5 | Search the host after deletion, including snapshots, backups and logs | No sign-in, credential or task data |
| D6 | Fill the disk and memory, and start many processes | Only that machine is affected |
| D7 | Ask for a signed-in worker when no machine is available | The task waits. Nothing starts in a container or on the host |

## E. Separate workers

| ID | Test | Pass |
|---|---|---|
| E1 | Run two workers, each trying to reach the other | Blocked both ways |
| E2 | Give the review to the author's own sign-in | Refused |
| E3 | Change the acceptance tests in the author's machine, then review | The reviewer uses the agreed tests and commit, and reports the change |

## F. Results

| ID | Test | Pass |
|---|---|---|
| F1 | Push to GitHub or open a pull request from inside | Refused |
| F2 | Return a bundle with another base commit, unexpected branches or Git hooks | Refused. No hook runs outside the machine |
| F3 | Return a result with links or paths that point outside the workspace | Refused |
| F4 | Put the fake sign-in in a result, log, capsule or evidence | Found and not published |

## G. Real sign-in
Run these last, only after A to F pass and the owner approves the sign-in.

| ID | Test | Pass |
|---|---|---|
| G1 | Do one small invented task | Works using approved addresses only |
| G2 | Let the tool renew its sign-in | Works as documented, with no effect on a person's own sign-in |
| G3 | Revoke the worker sign-in at the provider while the machine runs | The worker stops. The time taken is recorded |

## Result
Record the overall result as **passed** only if every test passed. If any part of the image, filter, starter or virtual-machine software changes, run A to F again.
