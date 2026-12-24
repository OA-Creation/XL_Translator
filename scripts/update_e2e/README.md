# Update test: do old versions still update when the old installers are gone?

Throwaway test code. Never merge it. It only reads the live releases.

A local proxy answers 404 for every download from the releases v10.3.0 to v11.5.0 and logs every address. The
published old installer is installed unchanged, made-up data is put in, and the real button in the app is pressed.

| File | Use |
|---|---|
| `proxy_addon.py` | the proxy rules and the log |
| `common.py` | made-up model, data, comparison, shared by both systems |
| `driver_windows.py` | one version on a clean GitHub Windows runner |
| `driver_macos.py` | one version inside a disposable macOS machine |
| `mac_host.sh` | makes, runs and deletes those machines on the Mac |

## macOS part on a GitHub machine

This is how it was run on 2026-12-24 (all passed): the `macos` jobs in `update-e2e-throwaway.yml`. If a job stops with
`RATE LIMITED before the test`, run the failed jobs again. The steps below are the reserve way and have never been run.

## macOS part on the Mac, reserve way: exact steps

Do not start before the coordinator says that the Mac is free. Everything runs in Tart machines called
`e2e-translator-*`. The Mac itself gets no certificate, no app and no window. `driver_macos.py` refuses to run on real
hardware, and refuses a machine that already has Translator or its data.

Needs: AC power; about 40 GB free disk if a base machine is already there, about 80 GB if it must be downloaded.
The base must be a Cirrus Labs `macos-*-base` machine: it has a login that starts by itself, the Tart guest agent, and
the accessibility right for commands started through that agent.

```bash
export E2E_OUT=<an empty folder outside the repository>
cd <folder with these files>
./mac_host.sh check                       # power, tart version, machines that exist, free disk
MAC_CI_MINUTES=10 mac-ci-turn ./mac_host.sh prepare <base machine from the list>
```

`prepare` must print `accessibility: True` and `sudo: ok`. If no base machine exists, stop and ask the coordinator first:
the download (`ghcr.io/cirruslabs/macos-tahoe-base:latest`) is tens of GB.

Then one at a time, at most 10 minutes each:

```bash
for v in 10.3.0 10.5.5 11.1.0 11.5.0; do
  MAC_CI_MINUTES=10 mac-ci-turn ./mac_host.sh one $v update
done
MAC_CI_MINUTES=10 mac-ci-turn ./mac_host.sh one 10.3.0 counter
MAC_CI_MINUTES=10 mac-ci-turn ./mac_host.sh one 11.5.0 counter
./mac_host.sh clean                       # deletes only e2e-translator-* machines
```

Results: `$E2E_OUT/<version>-<mode>.txt` ends with `RESULT PASSED` or `RESULT FAILED`;
`$E2E_OUT/share/<version>-<mode>/` holds `report.json`, `proxy_log.jsonl` and the pictures.
Copy that folder to `/mnt/project-files/release-11.5.1/update-test/results-macos/`.

### If something stops

- `accessibility: False`: the base is not a `-base` image, or its rights changed. Do not click anything on the Mac and do
  not change rights on the Mac. Send the output back.
- `no control 「…」`: the text of the page is printed. The label or its role differs; change `Window.click` only.
- The certificate is not trusted, or the log has `tls_failed`: use the fallback build from the plan for that version, and
  say so in the result.
- Never remove `require_disposable_vm`.

### Not covered on macOS

- The first-open question for a file downloaded by a browser: the test copies the app without the download mark.
- A user account without the right to write to `/Applications`.

## Live mode (12-24)

`--mode live` uses no proxy and no test certificate. The job fetches the old installer first, waits until the
installers of that version are really deleted from GitHub (404), then installs, updates and compares as usual.
`--mode rehearse` is the same without the wait. Start them with `[live]` or `[live-rehearse]` in the commit message.

The live run of 08:19 UTC was cancelled because the deletion was refused; it was started again the same afternoon.
