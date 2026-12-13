# Party Jukebox

Guests open a web page on their phones, pick a name and add songs. The jukebox shuffles them into a
fair queue and plays them on your WiiM. Only the host can edit the queue.

## 1. Set the options (Configuration tab)

The minimum you need:

| Option | What to put |
|---|---|
| **Admin password** | Any password. You'll use it to log in as the host. |
| **Speaker connection** | Leave as `homeassistant`. |
| **Media player entity** | Your WiiM's entity, e.g. `media_player.wiim_pro`. |

To find the entity, go to **Settings → Devices & services → Entities** and search for "wiim".
If the WiiM isn't in Home Assistant yet, add it first: **Settings → Devices & services → Add integration → LinkPlay**.
WiiM devices usually show up there automatically as "discovered".

You can also skip Home Assistant and talk to the WiiM directly. Set Speaker connection to `wiim` and put the WiiM's IP address
in **WiiM IP address**. You can find the IP in the WiiM Home app.

Click **Save**, then **Start** on the Info tab. Check the **Log** tab: it should end with `Application startup complete`.

## 2. Open it

Click **Open Web UI**, or go to `http://<your-home-assistant-ip>:8000` from any phone on your Wi-Fi.
This is the address guests use. A QR code of it on the fridge works well. Guests don't need a Home Assistant account.

To log in as the host, enter your name, tap **I'm the host** and enter the admin password.
You'll then see the pause, skip and volume controls, and buttons to edit the queue.

## 3. Add music

**Local files.** Put music in Home Assistant's `media/music` folder. Then press **Rescan local library** on the host page.
Ways to copy files in:
* **Media** in the sidebar → `My media` → create a `music` folder → upload.
* The **Samba share** add-on: copy into `\\homeassistant\media\music` from your computer.

Folders laid out as `Artist/Album/track.mp3` work best when files have no tags.
To use a different folder, change **Music folder**. Anything under `/media` or `/share` works.

**Spotify (optional, needs Spotify Premium).**
1. Go to <https://developer.spotify.com/dashboard> → **Create app**.
   * Redirect URI: `http://127.0.0.1:8000/spotify/callback`
   * Tick **Web API**, then save.
2. Copy the app's **Client ID** and **Client secret** into the add-on options. Then save and restart the add-on.
3. On the jukebox host page, press **Connect Spotify** and approve.
   Spotify then sends you to a `127.0.0.1` page that won't load. That's expected.
   **Copy that page's full address** from the address bar and paste it into the box on the host page. Then press **Finish**.
   You only do this once.
4. On your phone, open Spotify and play something on the WiiM once, so Spotify knows about it.
   Then press **Show Spotify devices** on the host page. Put the WiiM's name in **Spotify device name**, then save and restart.

**Spotify playlists.** As the host, open the **Playlists** tab under *Add a track* to see your Spotify playlists.
Tap **Songs** to pick from one, or **Add all** to add the whole playlist. Each song is still shuffled into the queue on
its own, under the normal rules: they count as tracks you've added, so the later ones rank lower. Press ↺ next to your
name in the guest list to reset your count. Songs already in the queue are skipped.
If you connected Spotify before version 1.5, press **Disconnect** and then **Connect Spotify** again once, so the
jukebox is allowed to read your playlists. Spotify only shares the songs of playlists you made or collaborate on; others are marked *not yours*. To use one, open it in the Spotify app, tap ⋯ → **Add to other playlist** → **New playlist**, and add your copy instead.

## Searching

Guests search **All** (Spotify and the local library together), or just **Spotify** or **Local**.
The **Match** buttons narrow a search to song names, artists or albums. Results show 💿 Local or Spotify, plus
"played 20 min ago" for songs that have already played.

## Artist pictures and music videos on the screen

During each song the now-playing screen fades in pictures of the artist and, where one is listed, the song's music
video (muted, started at the same point as the song). From 15 seconds in, each one shows for about 18 seconds and
then gives way to the normal screen for 12; with 20 seconds of the song left they fade away so everyone can see
what's next. Pictures come from TheAudioDB (community "fanart") and Deezer; video links from TheAudioDB.
Not every artist has pictures, and some videos aren't allowed to play outside YouTube: those are skipped.
For more pictures, add a free **fanart.tv API key** in the options (sign up at fanart.tv, then open the API page
of your profile); well-known artists often have 10 or more. Each song starts at a different picture, so long
sets don't repeat the same few. For more videos, add a **YouTube API key** in the options. Turn the whole thing off with
**Artist pictures and videos on the screen**. The tablet needs internet access for these.

## Name and theme

Under *Host controls* → **Name & theme**, rename the jukebox (shown in the header and on the now-playing screen)
and pick a theme: Neon night, Cyberpunk, Hawaiian or Christmas. The change shows on every phone and screen within a few seconds.

## Mixing Spotify and local music: use Music Assistant (recommended)

Out of the box, Spotify tracks reach the WiiM through Spotify Connect, and local tracks through Home Assistant.
Each time the queue switches between them, the WiiM has to switch inputs. That can be unreliable.

**Music Assistant** fixes this. Every track, from either source, goes to the WiiM as one stream from one place.
The jukebox still handles guests, fairness and the queue, then hands each track to Music Assistant to play.

1. **Install Music Assistant.** Go to **Settings → Add-ons → Add-on Store**, search for **Music Assistant Server**,
   then click **Install** and **Start**.
2. **Set it up.** Open its web UI. Then go to **Settings → Providers**:
   * **Music providers:** add **Spotify** and log in with the Spotify account you use for the jukebox (Premium).
     Local files don't need a provider: the jukebox sends them to Music Assistant itself.
   * **Player providers:** add a player provider your WiiM supports. **DLNA/UPnP** or **AirPlay** usually works,
     or a WiiM/LinkPlay provider if your version has one. Check the WiiM appears under **Players** in Music Assistant.
   * Optional: turn **Don't stop the music** off for the WiiM. It's a switch on the player's *queue*, not in its settings:
     select the WiiM, open the full player and its queue, then look in the queue's ⋮ menu.
     You don't have to. If Music Assistant slips in a song of its own, the jukebox notices and moves straight on to
     the next jukebox track.
3. **Connect it to Home Assistant.** Go to **Settings → Devices & services**. Music Assistant is usually shown as
   *discovered*; click **Add**. This creates a media player for the WiiM that belongs to **Music Assistant**.
   It's a different entity from the LinkPlay one, often ending in `_2`.
4. **Point the jukebox at it.** In this add-on's Configuration tab:
   * set **Speaker connection** to `music_assistant`;
   * set **Media player entity** to the Music Assistant WiiM entity from step 3.

   Save and restart the add-on.

The jukebox's own **Connect Spotify** is still needed: guests' Spotify searches go through it.
The device picker isn't needed in this mode, because Music Assistant chooses the speaker.

## Spotify only, straight to the WiiM (no Music Assistant)

Set **Speaker connection** to `spotify_connect` and restart. Spotify then plays directly on the WiiM with Spotify
Connect, like choosing it from the Spotify app, and Music Assistant isn't involved. Local music is hidden from
guests and the music folder isn't scanned, so the WiiM never has to switch between sources. Any local songs still in
the queue are skipped. **Media player entity** isn't needed, but set **Spotify device name** (or pick the WiiM under
**Show Spotify devices** on the host page). Gapless playback doesn't apply in this mode.

**Several WiiMs together:** group them in the WiiM Home app. While a speaker is playing, the jukebox sends each new
song to whatever is already playing (the group), instead of to the one named in **Spotify device name**, so the group
stays together. It only names that speaker when nothing is playing, for example the first song of the night.

## How the fairness works

* **Importance.** Each guest's 1st track counts 100%. Their 2nd counts 50%, 3rd 33%, 4th 25%, and so on.
* **Shuffled in.** A new track lands in a random spot in the queue. Lower importance pushes it towards the back.
* **Play next.** A guest's first "play next" request always wins. After that the odds drop to 50%, 33%, 25%…
* The host can reorder or remove anything, skip, pause, reset a guest's counts, or ban someone.
* **Shuffle all** (Host controls) re-deals the whole queue. Guests' songs are placed by their importance, so
  first picks still tend to come early. The host's own songs (for example a whole playlist) all get the same very
  low weight, so they come out in a truly random order, mostly behind the guests' songs. Songs that won
  "play next" stay on top.

Change **Importance decay** or **Play-next decay** to make the rules gentler (e.g. `0.5`) or stricter (e.g. `2`).
Set either to `0` to turn that rule off.

## Saving the party's playlist

When the music has stopped for **Party end minutes** (default 30: paused, stopped, or out of songs), the jukebox
saves everything that played that night. You can also press **Save playlist now** under *Host controls*.

* A **private Spotify playlist** named after the party and the date is made in the connected account, with the
  Spotify songs in the order they played. If you connected Spotify before version 1.9, press **Disconnect** and
  then **Connect Spotify** again once, so the jukebox is allowed to make playlists.
* A **.csv** (song, artist, album, who added it, when it played) and an **.m3u** are written to
  `/share/party_jukebox/` (reach it with the Samba or File editor add-on).
* Past parties are listed under *Host controls*, with a Spotify link and a download button.

Songs the host skipped are left out, and fewer than 5 songs don't count as a party for the automatic save.
Set **Party end minutes** to `0` to save only when you press the button.

## Troubleshooting

* **"Too many requests … QUOTA_EXCEEDED" from Spotify.** Spotify limits how many requests an app in Development
  Mode may make, counted across your Spotify developer account. When it's used up, Spotify refuses everything for a
  while (it doesn't say how long), and a new Client ID doesn't help. The jukebox stops asking, keeps the next song at the
  top of the queue, and tries again every 10 minutes. It starts by itself once Spotify answers. Since 1.9.3 it asks
  Spotify about 6 times per song (once a minute, then near the end) and not at all while paused.

* **The host page shows "didn't start on the speaker".**
  For local files, the WiiM couldn't fetch the file. Set **Jukebox address** to `http://<your-HA-ip>:8000` and restart.
  For Spotify, check the device name, and play something on the WiiM from the Spotify app once.
* **Guests can't open the page.** Make sure their phones are on the same Wi-Fi as Home Assistant. Check that port 8000
  hasn't been changed on the add-on's Configuration tab, under Network.
* **"Music Assistant's Spotify is busy" / MA logs "limit of 1 concurrent source streams".** MA's Spotify engine
  (Soloist) plays one song at a time as your account's only stream. If the Spotify app was playing on a phone, or a
  song was still finishing, it can't start the next one yet. The jukebox keeps the song at the top of the queue, tries
  again every 15 seconds, and plays local songs in the meantime. Make sure nothing else plays on that Spotify account.
* **Songs fail or repeat at the changeover with Music Assistant.** Turn off **Gapless playback** in the add-on
  options and restart the add-on. The next song is then only sent once the current one has finished, which
  leaves a second or two of silence but avoids asking Spotify for two songs at once.
* **The page still looks old after an update.** Reload it once. From 1.5 on, the page always checks for a new version.
* **Someone lost their name** (e.g. they switched phones). On the host page, press 🗑 next to them in the guest list.
  That frees the name.

Only use this on your home network. Don't forward port 8000 to the internet.
