# Flix

A Netflix-style front end for the movies and series already on your disk. Pick something, and it plays in VLC.

A single Python file using only the standard library. Built for Linux.

![icon](flix.svg)

## What it does

- **Library**: scans a folder of downloads. Messy release names become clean titles (`Some.Movie.1999.1080p.BluRay.x264-GRP` shows as "Some Movie (1999)"). Episodes (`S01E02`, `S02E01E02`) are grouped into series and seasons.
- **Thumbnails**: frames grabbed with ffmpeg. A `poster.jpg`, `folder.jpg` or `cover.jpg` in the folder is used instead.
- **Picks up where you left off**: remembers your position in every movie and episode. Resume starts at the right second, a finished episode moves you on to the next, and a newly downloaded season continues where the last one ended.
- **New downloads appear by themselves** within seconds, once they're fully downloaded. Torrents still downloading (even ones already at full size) stay hidden.
- **Subtitles**:
  - English tracks inside the video are switched on.
  - Missing subtitles are downloaded with [subliminal](https://github.com/Diaoul/subliminal).
  - Downloaded subtitles are synced to the audio with [ffsubsync](https://github.com/smacke/ffsubsync).
  - Subtitles that arrive mid-playback are loaded into VLC live.
- **Episode names and plots** from [TVmaze](https://www.tvmaze.com). No API key needed.
- **Binge-friendly**: playing an episode queues the rest of the show. Open Flix and press Enter to resume.

Flix only listens on `127.0.0.1`, and requests from other websites are refused.

## Requirements

- Python 3.10+
- VLC, ffmpeg (with ffprobe)
- Chrome, Chromium or Brave, optional: Flix opens as its own app (its own window and taskbar entry, which you can pin), using a separate browser profile in `~/.cache/flix/window`. Without one it uses your default browser.
- Optional, for downloading and syncing subtitles:

  ```sh
  uv tool install subliminal==2.8.0
  uv tool install ffsubsync==0.5.1
  ```

  TV subtitles work without an account. Movie subtitles need a free [OpenSubtitles.com](https://www.opensubtitles.com) account (confirm the email), saved in `~/.config/subliminal/subliminal.toml`:

  ```toml
  [provider.opensubtitlescom]
  username = "you"
  password = "..."
  ```

## Install

```sh
mkdir -p ~/.local/share/flix ~/.local/bin
cp flix.py flix.svg ~/.local/share/flix/
ln -sf ~/.local/share/flix/flix.py ~/.local/bin/flix

# app menu + desktop shortcut
cat > ~/.local/share/applications/flix.desktop <<DESKTOP
[Desktop Entry]
Type=Application
Name=Flix
Comment=Browse your movies and series, play in VLC
Exec=$HOME/.local/bin/flix
Icon=$HOME/.local/share/flix/flix.svg
Terminal=false
Categories=AudioVideo;Video;Player;
StartupWMClass=Flix
DESKTOP
cp ~/.local/share/applications/flix.desktop ~/Desktop/ && chmod +x ~/Desktop/flix.desktop
```

## Use

```sh
flix                    # library at ~/Downloads/Movies
flix ~/Videos /mnt/media  # or any folders
flix --test             # self-check
pkill -f bin/flix       # stop it
```

Started from a terminal, it moves to the background. Running it again while it's up just opens another window.

To change the port (4242) or VLC's control port (4243), edit the constants at the top of `flix.py`.

Watch history, thumbnails and episode info live in `~/.cache/flix/`. Downloaded subtitles are saved next to each video as `<video>.en.srt`.

## License

MIT. See [LICENSE](LICENSE).
