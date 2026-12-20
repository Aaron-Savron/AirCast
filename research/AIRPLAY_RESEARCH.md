# AirPlay on the Bedroom TV: version, endpoints, auth, experiments

Researched 2026-12-19. TV facts were read live from the TV (read-only). Protocol facts come from public
reverse-engineering sources (links at the end); they are not Apple documentation.

## The receiver

| | |
|---|---|
| Device | Element E550AE50C "Bedroom" (on the home LAN), Comcast RDK (Xumo) |
| AirPlay SDK | 3.6.0.72 (Apple's licensed SDK for third-party TVs) |
| AirTunes / srcvers | 377.40.00, protocol 1.1, firmware XUSPTC11MWR_8.3p24s1_PROD (Jun 16 2026) |
| Video player | "Apple App Engine" web player, hls.js 4.2.2, FairPlay lib 13.0.5, SharePlay + interstitials |
| Display | 1080p panel (4K60 in), SDR / HDR10 / Dolby Vision, mirroring max 30 fps |
| features | 0x38bcf46007f8ad0, bits 4 6 7 9 11 15-22 33 34 38 40-43 46-49 51 55-57 |
| statusFlags | 0x244 = bits 2, 6, 9 (9 = PIN on first pairing) |
| TXT | acl=0 at=0x1 rsf=0x3 flags=0x244 (no RAOP record) |

Key bits: 7 screen mirroring, 9 audio, 15-17 metadata (artwork / progress / text), 33 video play queue,
38/43/46/48/51 HomeKit-style pairing (system, access control, transient, unified MFi), 41 PTP,
42 multi-codec mirroring (HEVC), **49 AirPlay Video V2**. Missing: 0 (legacy video), 1 (photos), 27 (legacy pairing).

## The "other endpoint": native video (AirPlay Video V2)

This TV is V2-only, which is why `/play` is 404. A Mac sends a video URL like this
(pyatv PR #2941, mirrorbridge PR #3), all on one pair-verified RTSP connection:

1. pair-verify -> SETUP (session, no streams) -> connect event channel
2. RECORD, then POST /feedback every 2 s
3. SETUP `{"streams":[{"type":130,"controlType":1,"channelID":"<deviceid>-RCS-2","clientUUID":"<UUID>","clientTypeUUID":"A6B27562-B43A-4F2D-B75F-82391E250194"}]}` -> `streamID`
4. POST /command, header `X-Apple-StreamID: <streamID>`, body bplist `{"params":{"data": <bplist command>}}`:
   - `{"type":"insertPlayQueueItem","item":{"uuid","Content-Location": URL,"mediaType":"file"|"streaming","Start-Position":CMTime,...}}`
   - `{"type":"setProperty","property":"actionAtItemEnd","value":1}`
   - `{"type":"setRate","rate":1.0}` (0.0 = pause), seek / `playbackInfo` requests with `kind:"request"`
5. The TV reports state back as POST /command on the event channel (answer 200).

The TV fetches the URL itself (needs HTTP Range support), so local files would be served from the PC.
Benefits over mirroring: native decoding (no re-encode), proper pause/seek, the TV handles A/V sync, likely 5.1.

## Endpoints

| Endpoint | Auth | Notes |
|---|---|---|
| GET /info (+ bplist `{qualifier:["txtAirPlay"]}`) | none | capabilities; qualifier adds raw TXT record. **Verified on this TV.** |
| POST /pair-pin-start | none | shows the PIN on screen (pops up over whatever is playing) |
| POST /pair-setup / /pair-verify | none | HAP SRP-6a M1-M6 / Curve25519+Ed25519; transient = flag 0x10, PIN 3939 |
| POST /pair-list / -add / -remove | encrypted, admin | HAP TLV methods 5 / 3 / 4 |
| POST /configure | HomeKit | access control; undocumented |
| POST /auth-setup | PV | MFi auth (unified into pair-setup here, bit 51) |
| /fp-setup | PV | FairPlay: **404 on this TV** |
| SETUP / RECORD / TEARDOWN / FLUSH(BUFFERED) / SETRATEANCHORTIME | PV | stream types 96 realtime audio, 103 buffered audio, 110 mirroring, 130 remote control / video queue |
| GET_PARAMETER / SET_PARAMETER | PV | volume (dB), DMAP metadata, JPEG artwork, progress |
| POST /feedback, /audioMode, /command | PV | keepalive / audio mode / play-queue commands |
| /play, /scrub, /rate, /playback-info, /photo, /slideshows, /stream | V1 only | **404 on this TV** |

## Authentication types

- Legacy RSA challenge (AirPort era), legacy pairing (bit 27, not here), FairPlay SAP (`/fp-setup`, not here)
- **HAP pairing** (what we use): PIN pair-setup once -> saved keys -> pair-verify each session.
  `X-Apple-HKP`: 3 = normal pairing, 4 = transient (others only in one receiver's comments)
- Transient pairing (bit 48): no saved keys, fixed PIN 3939, session-only
- HomeKit admin pairing (bit 46): lets an admin controller list/add/remove other controllers

## Experiments (mark: interrupts the movie?)

| Experiment | Interrupts? |
|---|---|
| Read /info, TXT, capabilities | no |
| Pair-verify only + `/pair-list` (see which controllers are paired, e.g. our AirCast key) | probably not (unverified) |
| Native video via the type-130 play queue (above) | **yes**: replaces what is on screen |
| Audio session + now-playing text / artwork / progress / volume via SET_PARAMETER | **yes** |
| Transient pairing (pair without a stored key) | probably not, but shows nothing useful alone |
| `/pair-pin-start` | no, but pops a PIN over the movie |

## Sources

- https://github.com/postlund/pyatv/issues/2393, https://github.com/postlund/pyatv/pull/2941, https://github.com/postlund/pyatv/pull/2846
- https://github.com/draczer01/mirrorbridge/pull/3
- https://pyatv.dev/documentation/protocols/
- https://openairplay.github.io/airplay-spec/ (features, status flags, HKP pairing)
- https://github.com/openairplay/airplay2-receiver
- https://github.com/FDH2/UxPlay
