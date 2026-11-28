# Philips TV Remote

<img src="web/icons/icon-512.png" width="128" alt="Philips TV Remote icon">

Control a Philips smart TV from an **iPhone or Android phone**, with a phone remote laid out like the Nedis TVRC45PHBK / Philips remote. Written for the **Philips 55PUS7009/12 (Titan OS, 2024)**; it should also work with other Titan OS TVs and with Philips Android TVs that expose the JointSpace v6 API.

## How it works

```
phone (Safari / Chrome)  ──Wi-Fi──▶  Mac running philips_remote.py  ──Wi-Fi──▶  Philips TV
   remote page :8765                  bridge (Python, no installs)              JointSpace :1926, DIAL :56789
```

A web page on GitHub Pages cannot talk to a TV directly: browsers block secure pages from calling devices on the home network, and the TV does not allow cross-site requests. So a small bridge runs on a Mac on the same Wi-Fi. It serves the remote page to the phone and passes each button press to the TV.

- **Remote keys** and **typing into the TV** go over the TV's local JointSpace v6 API (`https://<tv>:1926/6/input/key`, `/6/input/textentry`), after a one-time PIN pairing with HTTP digest authentication.
- **Netflix, Prime Video and YouTube** are opened with DIAL (`http://<tv>:56789/apps/...`), which Titan OS allows without pairing.
- **Power**: the bridge first asks the TV for its power state. If it is on, the Standby key switches it off. If it is in quick standby, the bridge asks it to switch on (`/6/powerstate`) and also sends Wake-on-LAN. If the TV has left the network (deep standby), a Wake-on-LAN burst goes to the MAC address read during pairing (or typed in Settings), which needs *Switch on with Wi-Fi (WoWLAN)* enabled on the TV.

Everything stays on your home network; nothing is sent to the internet. The pairing password is saved in `~/.philips_tv_remote.json` (readable only by your user).

## Setup (5 minutes)

1. **Download** this repository (green *Code* button → *Download ZIP*) and unzip it, for example into `Documents/Philips-TV-App`.
2. **Start the bridge**: double-click **`Start TV Remote.command`**. A Terminal window shows an address like `http://192.168.1.23:8765`. Keep the window open.
   - First time only: macOS may ask to allow Terminal to *find devices on your local network* → **Allow**, and to *accept incoming network connections* for Python → **Allow**. If macOS blocks the `.command` file, right-click it → **Open**.
   - The Mac's built-in Python 3 is used; nothing needs installing. If macOS offers to install the *command line developer tools*, accept.
3. **On the phone** (same Wi-Fi), open that address in Safari (iPhone) or Chrome (Android).
4. **Find the TV**: the TV must be on. Tap *Search the network*, or type the TV's IP address (TV: Settings → Network → View network settings) and tap *Use*.
5. **Pair**: tap *Start pairing*; a 4-digit PIN appears on the TV. Type it and tap *Pair*. This is needed only once.
6. **Add to home screen**: iPhone: Share → *Add to Home Screen*. Android: Chrome ⋮ → *Add to Home screen*. It then opens full-screen like an app.

To start the bridge automatically, add `Start TV Remote.command` under System Settings → General → Login Items. Giving the Mac a fixed address in your router keeps the home-screen link valid.

## Buttons

| Nedis/Philips button | Sent to the TV | Notes |
|---|---|---|
| Power | `Standby` (or Wake-on-LAN) | |
| Sources | `Source` | opens the input list on the TV |
| 0–9, Subtitle, Text | `Digit0`–`Digit9`, `Subtitle`, `Teletext` | |
| Vol +/−, Mute, Ch ∧/∨ | `VolumeUp/Down`, `Mute`, `ChannelStepUp/Down` | volume, channel and arrows repeat while held |
| Smart TV | `Online` | |
| Netflix, Prime Video, YouTube | DIAL launch | YouTube replaces Rakuten TV, which Titan OS does not expose for remote launch |
| Home, Options, Back, Exit | `Home`, `Options`, `Back`, `WatchTV` | |
| Arrows, OK | `CursorUp/Down/Left/Right`, `Confirm` | |
| Info, Settings, Search, Format | `Info`, `Adjust`, `Find`, `Viewmode` | |
| ⏪ ⏯ ⏹ ⏩ | `Rewind`, `PlayPause`, `Stop`, `FastForward` | |
| Red, Green, Yellow, Blue | `RedColour`, `GreenColour`, `YellowColour`, `BlueColour` | |
| Text box | `/6/input/textentry` | types into the TV's focused search field |

Not included: **Ambilight** (the 55PUS7009 has no Ambilight), **List** and **TV Guide** (no documented JointSpace key; the TV silently ignores unknown key names, so guessed names would look like they work but do nothing).

## Troubleshooting

| Symptom | Fix |
|---|---|
| Phone shows "Cannot reach the bridge" | The Mac is asleep, the Terminal window was closed, or the phone is on another network (guest Wi-Fi, mobile data). |
| "No Philips JointSpace API answered" | Switch the TV fully on, check its IP address, and make sure it is not in *Screen mirroring* mode (the TV leaves the network then). |
| "The TV rejected the stored pairing" | Pair again (e.g. after a factory reset or software update). |
| Power switches the TV off but not on | On the TV turn on Settings → Wireless and networks → *Switch on with Wi-Fi (WoWLAN)*, and check that Settings in the remote shows the TV's MAC address (copy it from the TV's network settings if empty). The power button asks the TV for its state: if it is still on the network it is told to switch on, otherwise a Wake-on-LAN burst is sent. |
| Some key does nothing | The TV accepted it but has no function for it in the current screen. |

## Development and tests

```
python3 tests/test_bridge.py     # 36 end-to-end checks against a simulated TV
```

The tests run entirely in memory: a simulated Philips TV (`tests/fake_tv.py`) enforces the real pairing signature (HMAC-SHA1 with the Philips shared key), digest authentication with nonce rotation, and DIAL's Origin rule. The digest code is also checked against the worked example in RFC 2617. The protocol follows the open-source Home Assistant library [ha-philipsjs](https://github.com/danielperna84/ha-philipsjs) and published notes on Titan OS TVs. It has not yet been run against a physical 55PUS7009; please report what works.

Not affiliated with Philips, TP Vision or Nedis.
