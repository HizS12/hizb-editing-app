# Use the UGC Editor from your phone

## Permanent link (use this one)
**https://hizb-editing-app.vercel.app** - add it to your home screen once; it never changes.
The first time, open the full link from http://localhost:8765/pair (it has your key after `#k=`);
after that the app remembers you.

How it works: the app's screens live on Vercel (project `hizb-editing-app`, team Nodalli's projects).
The editing runs on this laptop. Every time the laptop's tunnel link changes it reports the new one
to Vercel (`app/tunnel.py`, secret in `app/register_secret.txt`), and the app looks it up. If the
laptop is off, the app shows "Your laptop is offline" and reconnects by itself.
After changing `app/static/*`, publish the screens again with `deploy-vercel.ps1`.

---
The sections below describe the older direct-link setup (still works as a fallback).

Upload from your camera roll → your laptop edits it (Claude picks the cuts + hook, captions,
9:16) → watch it and save it back to your phone. Takes ~1 minute per clip.

## 1. Start the app on the laptop
Double-click **`Start UGC Phone App.cmd`** in this folder. Leave that window open (minimized is
fine). If Windows asks whether Python can use the network, click **Allow** (private networks).

## 2. Public link — works on eduroam / any network (one-time, free, nothing on the phone)
University and hotel Wi-Fi (eduroam etc.) block phones from reaching laptops directly. The app
gets around that with a free Cloudflare tunnel. Install it once by running this in PowerShell
in this folder:
```
Invoke-WebRequest https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe -OutFile tools\bin\cloudflared.exe
```
Then restart the app (close its window, double-click `Start UGC Phone App.cmd`). The pairing page
shows an **"Any network"** QR code a few seconds later.

- The link changes every time the app restarts → re-scan the QR code at http://localhost:8765/pair.
- Big videos upload in 10 MB pieces and retry automatically on a bad connection.
- The link is public, but nothing works without the secret key built into the QR code.

## 2b. Alternative: Tailscale (link never changes)
Without this it only works when your phone is on the same Wi-Fi as the laptop, and the
"Save to phone" button downloads to Files instead of Photos.

1. Laptop: install Tailscale from https://tailscale.com/download/windows and sign in.
2. Phone: install the **Tailscale** app (App Store / Play Store), sign in with the **same
   account**, and turn it on.
3. Laptop: open PowerShell and run (one time — it keeps working after restarts):
   ```
   & "C:\Program Files\Tailscale\tailscale.exe" serve --bg 8765
   ```
   It may print a link to approve HTTPS for your tailnet — open it and approve.

## 3. Pair your phone
On the laptop open **http://localhost:8765/pair** — it shows QR codes. Scan the
**Tailscale** one with your phone camera (or the Wi-Fi one if you skipped step 2).

Then add it to your home screen so it opens like an app:
- **iPhone (Safari):** Share button → **Add to Home Screen**.
- **Android (Chrome):** ⋮ menu → **Add to Home screen** / **Install app**.

## Using it
1. Open **UGC Editor** → **Choose a video** → pick from your gallery.
2. Pick a style (Auto / TikTok / UGC ad / Testimonial), add notes if you want
   ("under 20s", "product is called GlowDrops"), tap **Edit this video**.
3. Keep the screen open until the upload finishes; after that you can close the app.
4. When it says **Ready**: watch it, read what was cut and why, then **Save to phone**
   (iPhone: tap **Save Video** in the share sheet). Not happy? **Redo** with notes.

## Copy another video's edit
1. Choose your raw video, then tap the **＋ Copy a video** style.
2. **Choose the example video** (a viral TikTok, a competitor's ad — save it to your camera roll
   first) and optionally give the style a name.
3. Tap **Copy that edit onto my video**. The laptop first studies the example (hook, beat-by-beat
   structure, cut rhythm, punch-in zooms, caption font/size/colours, text overlays) — you'll see
   that breakdown as its own card — then recuts your clip the same way, with the overlays rewritten
   for your product.
4. The example is saved as a 📋 style chip, so next time just pick that chip — no re-upload.

What it can't copy: footage you didn't film (b-roll, product close-ups) and the example's music.
The breakdown card lists the shots to film if you want an even closer match.

## Brand logos
When you say a brand ("open up TikTok", "Drop Magic", "Shopify"…) its logo pops up at the upper right
for ~1.5 s (switch with the **Logos** toggle). Big platforms are built in; other brands you mention
are fetched from their own website. To use your own logo (or fix a wrong one): **Brand logos** card at
the bottom of the app → pick the image, type the name (+ other ways you say it) → **Add logo**.

## Keep the laptop available
- The app stops the laptop from going to sleep while the window is open, but **closing the
  lid** still sleeps it by default. Settings → System → Power → *Lid close action* →
  "Do nothing" when plugged in, if you want to keep the lid closed.
- Plug it in for long sessions.

## Troubleshooting
- **"Upload failed — is the laptop on and reachable?"** → laptop asleep, app window closed,
  or Tailscale off on the phone.
- **Asked for an access key** → re-scan the QR code at http://localhost:8765/pair.
- **Lost phone / want to revoke access** → delete `app\secret.txt` and restart the app; then
  pair again.
- Logs for each edit: `work\jobs\<id>.log`.
