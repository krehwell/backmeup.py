//! Store any file as a black/white 1080p video, and get it back.
//!
//! backmeupbyvid encode photos.zip photos.mp4
//! backmeupbyvid decode photos.mp4 photos.zip

use sha2::{Digest, Sha256};
use std::fs::File;
use std::io::{BufReader, BufWriter, Read, Write};
use std::process::{exit, Command, Stdio};
use std::time::{Duration, Instant};

const W: usize = 1920;
const H: usize = 1080;
const BLOCK: usize = 4;
const FPS: usize = 24;
const COLS: usize = W / BLOCK;
const ROWS: usize = H / BLOCK;
const FRAME_BYTES: usize = COLS * ROWS / 8; // 16200 bytes of data per frame
const HEADER: usize = 8 + 32; // file size (u64 BE) + sha256

fn die(msg: String) -> ! {
    eprintln!("{msg}");
    exit(1)
}

const YOUTUBE_MAX: Duration = Duration::from_secs(12 * 3600);
const SLOW: Duration = Duration::from_secs(5 * 60); // warn once when a job will take longer

struct Progress {
    total: u64,
    start: Instant,
    last: Instant,
    warned: bool,
}

impl Progress {
    fn new(total: u64) -> Self {
        let now = Instant::now();
        Progress { total, start: now, last: now, warned: false }
    }

    // Redraws at most once a second: "41.2%  270984/657694 frames  ~58m left"
    fn tick(&mut self, done: u64) {
        if self.last.elapsed() < Duration::from_secs(1) && done < self.total {
            return;
        }
        self.last = Instant::now();
        let spent = self.start.elapsed().as_secs_f64();
        let left = Duration::from_secs_f64(spent / done.max(1) as f64 * (self.total - done) as f64);
        if !self.warned && spent > 5.0 && left > SLOW {
            self.warned = true;
            eprintln!("\rheads up: this takes about {}, keep the terminal open", fmt(left));
        }
        let pct = done as f64 * 100.0 / self.total as f64;
        eprint!("\r\x1b[K{pct:.1}%  {done}/{} frames  ~{} left", self.total, fmt(left));
    }

    fn finish(&self) {
        eprintln!("\r\x1b[K{} frames in {}", self.total, fmt(self.start.elapsed()));
    }
}

fn fmt(d: Duration) -> String {
    let s = d.as_secs();
    match s {
        0..60 => format!("{s}s"),
        60..3600 => format!("{}m", s / 60),
        _ => format!("{}h{:02}m", s / 3600, s % 3600 / 60),
    }
}

fn sha256(path: &str) -> [u8; 32] {
    let mut f = File::open(path).unwrap_or_else(|e| die(format!("error: can't read {path}: {e}")));
    let mut h = Sha256::new();
    std::io::copy(&mut f, &mut h).unwrap_or_else(|e| die(format!("error: reading {path} failed: {e}")));
    h.finalize().into()
}

// Fill buf from r, return how many bytes were read (short only at EOF).
fn fill(r: &mut impl Read, buf: &mut [u8], what: &str) -> usize {
    let mut n = 0;
    while n < buf.len() {
        match r.read(&mut buf[n..]) {
            Ok(0) => break,
            Ok(k) => n += k,
            Err(e) => die(format!("error: reading {what} failed: {e}")),
        }
    }
    n
}

fn gb(n: u64) -> String {
    match n {
        0..1_000 => format!("{n} B"),
        1_000..1_000_000 => format!("{:.1} KB", n as f64 / 1e3),
        1_000_000..1_000_000_000 => format!("{:.1} MB", n as f64 / 1e6),
        _ => format!("{:.2} GB", n as f64 / 1e9),
    }
}

// Frames in the video from ffprobe, None if it is not a video ffmpeg can read.
fn video_frames(src: &str) -> Option<u64> {
    let out = Command::new("ffprobe")
        .args(["-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration", "-of", "csv=p=0", src])
        .output()
        .unwrap_or_else(|e| die(format!("error: can't start ffprobe ({e}). install it: brew install ffmpeg")));
    let text = String::from_utf8_lossy(&out.stdout);
    let mut lines = text.lines();
    let dims = lines.next()?;
    if dims.trim() != format!("{W},{H}") {
        die(format!("error: {src} is not a {W}x{H} video (got {}). backmeupbyvid needs the 1080p version", dims.replace(',', "x")));
    }
    let secs: f64 = lines.next()?.trim().parse().ok()?;
    Some((secs * FPS as f64).round() as u64)
}

// Never overwrite: a decode onto the original file would destroy it.
fn refuse_existing(dst: &str) {
    if std::path::Path::new(dst).exists() {
        die(format!("error: {dst} already exists, pick another name or delete it first"));
    }
}

fn ffmpeg(args: &[&str], stdin: Stdio, stdout: Stdio) -> std::process::Child {
    Command::new("ffmpeg")
        .args(["-hide_banner", "-loglevel", "error"])
        .args(args)
        .stdin(stdin)
        .stdout(stdout)
        .spawn()
        .unwrap_or_else(|e| die(format!("error: can't start ffmpeg ({e}). install it: brew install ffmpeg")))
}

fn encode(src: &str, dst: &str) {
    let meta = std::fs::metadata(src).unwrap_or_else(|e| die(format!("error: can't read {src}: {e}")));
    if meta.is_dir() {
        die(format!("error: {src} is a folder. zip it first: zip -0 -r {src}.zip {src}"));
    }
    refuse_existing(dst);
    let size = meta.len();
    let total = (HEADER as u64 + size).div_ceil(FRAME_BYTES as u64);
    let length = Duration::from_secs(total / FPS as u64);
    eprintln!("encode: {src} ({}) -> {dst}, {total} frames, {} of video, about {} on disk", gb(size), fmt(length), gb(size * 44 / 10));
    if length > YOUTUBE_MAX {
        eprintln!("warning: longer than YouTube's 12h upload limit, split the file first if it goes to YouTube");
    }

    let mut f = BufReader::new(File::open(src).unwrap_or_else(|e| die(format!("error: can't read {src}: {e}"))));
    eprintln!("hashing {src}...");
    let hash = sha256(src);
    let size_t = format!("{W}x{H}");
    let fps = FPS.to_string();
    let mut ff = ffmpeg(
        &["-f", "rawvideo", "-pix_fmt", "gray", "-s", &size_t, "-r", &fps, "-i", "-",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", dst],
        Stdio::piped(),
        Stdio::inherit(),
    );
    let mut out = BufWriter::new(ff.stdin.take().unwrap());

    let mut data = vec![0u8; FRAME_BYTES];
    let mut img = vec![0u8; W * H];
    let mut bar = Progress::new(total);
    for i in 0..total {
        data.fill(0);
        let mut start = 0;
        if i == 0 {
            data[..8].copy_from_slice(&size.to_be_bytes());
            data[8..HEADER].copy_from_slice(&hash);
            start = HEADER;
        }
        fill(&mut f, &mut data[start..], src);
        // 1 = black, 0 = white, each bit a BLOCK x BLOCK square
        for r in 0..ROWS {
            for c in 0..COLS {
                let bit = r * COLS + c;
                let v = if data[bit / 8] >> (7 - bit % 8) & 1 == 1 { 0 } else { 255 };
                for y in 0..BLOCK {
                    let row = (r * BLOCK + y) * W + c * BLOCK;
                    img[row..row + BLOCK].fill(v);
                }
            }
        }
        if let Err(e) = out.write_all(&img) {
            eprintln!();
            die(format!("error: ffmpeg stopped at frame {i} ({e}). disk full? see ffmpeg's message above. {dst} is incomplete, delete it"));
        }
        bar.tick(i + 1);
    }
    if out.flush().is_err() || { drop(out); !ff.wait().is_ok_and(|s| s.success()) } {
        die(format!("error: ffmpeg failed while finishing {dst}, see its message above. {dst} is incomplete, delete it"));
    }
    bar.finish();
    let on_disk = std::fs::metadata(dst).map(|m| gb(m.len())).unwrap_or_default();
    eprintln!("done: {dst}, {} of video, {on_disk}. check it with: backmeupbyvid decode {dst} <new name>", fmt(length));
}

fn decode(src: &str, dst: &str) {
    if !std::path::Path::new(src).is_file() {
        die(format!("error: {src} not found"));
    }
    refuse_existing(dst);
    let have = video_frames(src).unwrap_or_else(|| die(format!("error: {src} is not a video ffmpeg can read")));
    eprintln!("decode: {src} ({have} frames) -> {dst}");
    let size_t = format!("{W}x{H}");
    let mut ff = ffmpeg(
        &["-i", src, "-f", "rawvideo", "-pix_fmt", "gray", "-s", &size_t, "-"],
        Stdio::null(),
        Stdio::piped(),
    );
    let mut vid = BufReader::with_capacity(W * H, ff.stdout.take().unwrap());
    // Write to .part and rename only when the sha256 matches, so a broken file never sits under dst.
    let part = format!("{dst}.part");
    let mut out = BufWriter::new(File::create(&part).unwrap_or_else(|e| die(format!("error: can't write {part}: {e}"))));

    let mut img = vec![0u8; W * H];
    let mut data = vec![0u8; FRAME_BYTES];
    let (mut size, mut want, mut left) = (None, [0u8; 32], 0u64);
    let mut h = Sha256::new();
    let mut bar = Progress::new(1);
    let mut frames = 0;
    while fill(&mut vid, &mut img, src) == W * H {
        data.fill(0);
        for r in 0..ROWS {
            for c in 0..COLS {
                let mut sum = 0u32;
                for y in 0..BLOCK {
                    let row = (r * BLOCK + y) * W + c * BLOCK;
                    sum += img[row..row + BLOCK].iter().map(|&p| p as u32).sum::<u32>();
                }
                if sum < 128 * (BLOCK * BLOCK) as u32 {
                    let bit = r * COLS + c;
                    data[bit / 8] |= 1 << (7 - bit % 8);
                }
            }
        }
        let mut chunk = &data[..];
        if size.is_none() {
            let n = u64::from_be_bytes(data[..8].try_into().unwrap());
            want.copy_from_slice(&data[8..HEADER]);
            size = Some(n);
            left = n;
            let total = (HEADER as u64 + n).div_ceil(FRAME_BYTES as u64);
            if total > have + 1 {
                let _ = ff.kill();
                let _ = ff.wait();
                drop(out);
                let _ = std::fs::remove_file(&part);
                die(format!("error: header wants {total} frames but {src} has {have}. the video was cut, or it was not made by backmeupbyvid"));
            }
            eprintln!("header: {} file, {total} frames", gb(n));
            bar = Progress::new(total);
            chunk = &data[HEADER..];
        }
        let chunk = &chunk[..chunk.len().min(left as usize)];
        out.write_all(chunk).unwrap_or_else(|e| die(format!("\nerror: can't write {part}: {e}. disk full?")));
        h.update(chunk);
        left -= chunk.len() as u64;
        frames += 1;
        bar.tick(frames);
        if left == 0 {
            bar.finish();
            break;
        }
    }
    let _ = ff.kill();
    out.flush().unwrap_or_else(|e| die(format!("error: can't write {part}: {e}. disk full?")));
    let got: [u8; 32] = h.finalize().into();
    match size {
        None => {
            let _ = std::fs::remove_file(&part);
            die(format!("error: no 1920x1080 frames read from {src}. not a video, or not made by backmeupbyvid (see ffmpeg's message above)"))
        }
        Some(n) if left > 0 => die(format!(
            "\nerror: video ended early, got {} of {} after {frames} frames. it was cut, or it is not a backmeupbyvid video. partial data kept in {part}",
            gb(n - left), gb(n)
        )),
        Some(_) if got != want => die(format!(
            "error: sha256 does not match, some bits got damaged (re-encoded at lower quality than 1080p?). damaged file kept in {part}"
        )),
        Some(n) => {
            std::fs::rename(&part, dst).unwrap_or_else(|e| die(format!("error: can't rename {part} to {dst}: {e}")));
            eprintln!("ok: {dst}, {} ({n} bytes), sha256 matches the original", gb(n));
        }
    }
}

const USAGE: &str = "backmeupbyvid: back up any file as a black/white 1080p video, and get it back

usage:
  backmeupbyvid encode <file> <video.mp4>   file to video (zip a folder first)
  backmeupbyvid decode <video.mp4> <file>   video back to the exact file, checked by sha256

never overwrites: <video.mp4> and <file> must not exist yet";

fn main() {
    let a: Vec<String> = std::env::args().collect();
    match a.iter().map(String::as_str).collect::<Vec<_>>()[..] {
        [_, "encode", src, dst] => encode(src, dst),
        [_, "decode", src, dst] => decode(src, dst),
        _ => die(USAGE.into()),
    }
}
