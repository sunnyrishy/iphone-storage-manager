# Offload

See what is filling your iPhone, copy the big files to your laptop over a USB cable, check every copy, then delete them from the phone.

![Offload showing a treemap of the phone's storage](docs/screenshot.png)

## Why there is a helper

Browsers cannot read an iPhone over USB. iOS does not expose the phone to web pages, and Safari and Chrome both lack the USB access it would take. So Offload has two parts:

- **The helper** runs on your laptop. It talks to the iPhone over USB (Apple's file service, through [pymobiledevice3](https://github.com/doronz88/pymobiledevice3)) and listens only on `127.0.0.1`.
- **The web app** is plain HTML and JavaScript. The helper serves it at `http://127.0.0.1:8765`, and the same files are hosted on Vercel. Either one controls the same helper.

Nothing leaves your laptop. The hosted page is just a static page that talks to the helper running on your own machine.

## Use it

1. Plug in your iPhone, unlock it, and tap **Trust** if asked.
2. Start the helper.
   - Mac or Linux: `git clone https://github.com/sunnyrishy/iphone-storage-manager && cd iphone-storage-manager && ./start.sh`. On a Mac you can also double-click `start.command`.
   - Windows: install Python 3 and iTunes (or Apple Devices from the Microsoft Store), then double-click `start.bat`.
3. Your browser opens the app. It reads the phone, then shows a map of everything it can see.
4. Click blocks or tick rows to select. Click a photo, video or recording (or the play button on its block) to preview it straight from the phone, with no copy needed. Then choose:
   - **Move to laptop**: copies each file, verifies it, then deletes it from the iPhone.
   - **Copy to laptop**: copies and verifies, deletes nothing.
   - **Delete from iPhone**: deletes without copying. You must type `DELETE`.

No iPhone handy? `./start.sh --mock` runs a demo phone with sample files.

## What it can and cannot see

Apple's USB file service only reaches the phone's media area: camera roll files (`/DCIM`), voice recordings, downloads, books. It cannot see:

- app data (WhatsApp, Instagram, games), apps themselves, or iOS and system data
- anything that needs a jailbreak

Those show up as one lump labelled "apps and system" in the storage bar. To shrink them, use Settings > General > iPhone Storage on the phone.

## Safety rules built in

- A file is deleted only after the copy matches the original: size, then a SHA-1 check (computed by the phone itself, or by reading the file back if the phone cannot).
- Interrupted or failed copies are never deleted from the phone. Re-running resumes: files already on the laptop and verified are skipped.
- Deleting is limited to media folders. System folders (like `PhotoData`) are read-only here.
- The helper rejects odd paths, checks the `Host` header, and requires a connection code that only your laptop knows. Other websites cannot drive it.
- It refuses to start a transfer if the laptop does not have room.

## Heads up about Photos

Deleting photo files directly removes them without going through Recently Deleted. The Photos app may show blank tiles until it refreshes. If iCloud Photos is on, the photos remain in iCloud and may download again. If you rely on iCloud Photos, free space by turning on Optimize iPhone Storage instead, and use Offload for videos and other files.

## Troubleshooting

- **"Tap Trust on your iPhone"**: unlock the phone and accept the prompt, enter your passcode.
- **No iPhone found on Windows**: install iTunes or Apple Devices so the USB driver is present.
- **Hosted page cannot find the helper**: Safari blocks pages on the web from reaching `localhost`. Use `http://127.0.0.1:8765`, or Chrome or Firefox. Chrome may ask to allow access to devices on your network. Allow it.
- **A video will not play in the preview**: iPhone videos usually use HEVC, which some browsers cannot play. Microsoft Edge (with the free HEVC Video Extensions from the Microsoft Store) and Safari can. Otherwise copy the file to the laptop and open it in a video player.
- **iOS 17 or newer**: file access works over a normal USB cable with no extra setup.

## Develop

```
python3 tests/test_api.py      # end-to-end tests against the demo phone
python3 helper/server.py --mock
```

The helper is `helper/server.py` (HTTP API and jobs) and `helper/backends.py` (iPhone and demo phone). The UI is in `web/` with no build step.
