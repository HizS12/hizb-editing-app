---
name: ugc-edit
description: Edit UGC / talking-head clips from inbox/ into finished short-form videos (cuts, captions, hook, 9:16, music). Use when the user says /ugc-edit, "edit my video", "cut this clip", "make ad variants", or drops footage in inbox/.
---

Edit the user's UGC footage with the local pipeline.

1. Find the clips: if the user named one, use it; otherwise list `inbox/` (mp4, mov, m4v, mkv,
   webm) and edit each one that has no matching file in `out/` yet.
2. For each clip, hand the work to the `ugc-editor` subagent (Agent tool,
   `subagent_type: "ugc-editor"`), passing the clip path and any instructions the user gave
   (platform, length, hook idea, music file, ad variants). Run several clips in parallel when
   there's more than one.
3. When the agents finish, give the user a short table: clip → output file, old → new length,
   hook used. Mention anything that needs their judgment (a product name the transcript got
   wrong, a hook alternative).

Usage examples:
- `/ugc-edit` — edit everything new in inbox/
- `/ugc-edit inbox/serum_review.mov 20s ad, 3 hook variants`
- `/ugc-edit inbox/unboxing.mp4 tiktok, fast pacing, music assets/music/lofi.mp3`
