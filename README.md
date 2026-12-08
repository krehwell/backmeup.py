# backmeupbyvid

Back up any file as a video. Each bit becomes a 4x4 black or white square in a 1080p, 24fps video, so you can store it anywhere that keeps videos, like an unlisted YouTube upload.

![demo](https://user-images.githubusercontent.com/86147453/221376499-1e7e894a-1d76-4d59-90ec-90ccf7fb6fd0.gif)

## Use

Needs `ffmpeg` and Rust.

```sh
cargo build --release
./target/release/backmeupbyvid encode photos.zip photos.mp4
./target/release/backmeupbyvid decode photos.mp4 photos.zip
```

Got a folder? Zip it first.

Get a YouTube upload back, then decode it. Private videos need the browser that is logged in to that channel:

```sh
yt-dlp --cookies-from-browser chrome -f "bv[height=1080]" -o photos.mp4 <url>
```

It has to be the 1080p version. YouTube Studio's download button and sites like savefrom often give 720p or less, and decode refuses those. Right after upload YouTube may only have 360p ready, wait a few hours for a long video.

## What to expect

- 1 frame holds 16,200 bytes. 1 GB is about 43 minutes of video.
- The video is about 4.4x bigger than the file.
- Encode runs at about 150 frames/s, decode is about 3x faster. Both show percent and time left, and warn once if the job takes over 5 minutes.
- Tested: a 1080p YouTube upload, downloaded back with yt-dlp, decodes byte for byte.
- The first frame stores the file size and sha256. Decode writes to `<file>.part` and renames it only when the sha256 matches.
- Never overwrites: the output must not exist yet, so a decode can not wipe your original.

Fork of [KKarmugil/Infinite_Storage_Glitch](https://github.com/KKarmugil/Infinite_Storage_Glitch) (Python), which is based on [DvorakDwarf/Infinite-Storage-Glitch](https://github.com/DvorakDwarf/Infinite-Storage-Glitch).
